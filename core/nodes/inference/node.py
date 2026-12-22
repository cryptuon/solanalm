"""
Inference Node Implementation

Serves local LLM inference requests and handles registration with the gateway.
"""

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional, Dict, Any
from urllib.parse import urlsplit
import torch
from transformers import AutoTokenizer, AutoModelForCausalLM
from fastapi import FastAPI, HTTPException
import uvicorn
import aiohttp

from core.config.settings import PricingSettings
from core.payments.pricing import NodeInferenceRequest, inference_cost
from core.models.schemas import (
    InferenceRequest,
    InferenceResponse,
    NodeCapabilities,
    NodeType,
    NodeStatus,
    HardwareSpecs,
    PricingConfig
)
from core.nodes.api import NodeAPIRouter

logger = logging.getLogger(__name__)

# A server can bind to a wildcard address, but a peer cannot connect to it.
_WILDCARD_HOSTS = {"", "0.0.0.0", "::", "[::]"}


class InferenceNode:
    """Local inference node that serves LLM requests"""

    def __init__(
        self,
        node_id: str,
        wallet_address: str,
        gateway_url: str,
        model_name: str = "microsoft/DialoGPT-small",  # Lightweight model for testing
        host: str = "0.0.0.0",
        port: int = 8100,
        public_url: Optional[str] = None,
        advertise_host: Optional[str] = None,
        max_inference_tokens: int = 100,
        price_per_request: Optional[float] = None,
        price_per_token: Optional[float] = None,
    ):
        self.node_id = node_id
        self.wallet_address = wallet_address
        self.gateway_url = gateway_url
        self.model_name = model_name
        self.host = host
        self.port = port
        self.max_inference_tokens = max_inference_tokens
        settings = PricingSettings()
        self.pricing_config: PricingConfig = settings.pricing(price_per_request, price_per_token)

        # Address registered with the gateway. The bind host above may be a
        # wildcard, which is not a reachable endpoint for the gateway.
        self.public_url = (public_url or os.getenv("PUBLIC_URL") or "").rstrip("/") or None
        if self.public_url:
            parsed = urlsplit(self.public_url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise ValueError(
                    f"public_url must be an http(s) URL with a host, got {self.public_url!r}"
                )
        advertise = advertise_host or os.getenv("ADVERTISE_HOST") or ""
        if advertise in _WILDCARD_HOSTS and advertise:
            raise ValueError(
                f"advertise_host must be a reachable host, not {advertise!r}; "
                "the gateway cannot connect to a wildcard address"
            )
        self.advertise_host = advertise or None

        # Model components
        self.tokenizer: Optional[Any] = None
        self.model: Optional[Any] = None
        self.device = "cuda" if torch.cuda.is_available() else "cpu"

        # Only max_concurrent_requests generations may run at once; requests
        # beyond that are rejected so the gateway can route them elsewhere.
        self.max_concurrent_requests = 1
        self._inference_slots = asyncio.Semaphore(self.max_concurrent_requests)

        # Status
        self.is_ready = False
        self.is_paused = False
        self.gateway_connected = False
        self.registered_with_gateway = False
        self.start_time = datetime.now(timezone.utc)
        self.node_type = NodeType.INFERENCE
        self.stats = {
            "requests_served": 0,
            "total_tokens_generated": 0,
            "total_processing_time": 0.0,
            "errors": 0
        }

        # Initialize Node API Router for dashboard
        self.node_api = NodeAPIRouter(self)

        # FastAPI app; its lifespan drives the router's background tasks.
        @asynccontextmanager
        async def lifespan(app: FastAPI):
            await self.node_api.start()
            try:
                yield
            finally:
                await self.node_api.stop()

        self.app = FastAPI(
            title=f"SolanaLM Inference Node {node_id}",
            lifespan=lifespan,
        )
        self._setup_routes()
        self.node_api.mount_to_app(self.app)

    @property
    def endpoint_url(self) -> str:
        """Reachable URL advertised to the gateway during registration."""
        if self.public_url:
            return self.public_url
        host = self.advertise_host or self.host
        if host in _WILDCARD_HOSTS:
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.port}"

    def _setup_routes(self):
        """Setup FastAPI routes"""

        @self.app.get("/health")
        async def health_check():
            return {
                "status": "healthy" if self.is_ready else "loading",
                "model": self.model_name,
                "device": self.device,
                "stats": self.stats
            }

        @self.app.post("/inference", response_model=InferenceResponse)
        async def inference_endpoint(request: NodeInferenceRequest):
            return await self.process_inference(request)

        @self.app.get("/capabilities")
        async def get_capabilities():
            return await self.get_node_capabilities()

    def _load_model(self):
        """Blocking tokenizer/model load; run it in a worker thread."""
        tokenizer = AutoTokenizer.from_pretrained(self.model_name)
        model = AutoModelForCausalLM.from_pretrained(self.model_name)

        # Add padding token if it doesn't exist
        if tokenizer.pad_token is None:
            tokenizer.pad_token = tokenizer.eos_token

        # Move model to device
        model = model.to(self.device)
        model.eval()
        return tokenizer, model

    async def initialize(self):
        """Initialize the node and load the model"""
        logger.info(f"Initializing inference node {self.node_id}")

        try:
            # Load tokenizer and model off the event loop so /health stays reachable
            logger.info(f"Loading model: {self.model_name}")
            self.tokenizer, self.model = await asyncio.to_thread(self._load_model)

            self.is_ready = True
            logger.info(f"Model loaded successfully on {self.device}")

        except Exception as e:
            logger.error(f"Failed to initialize inference node: {e}")
            raise

    async def process_inference(self, request: InferenceRequest) -> InferenceResponse:
        """Process an inference request"""
        if not self.is_ready:
            raise HTTPException(status_code=503, detail="Node not ready")

        if self.is_paused:
            raise HTTPException(status_code=503, detail="Node is paused")

        # Do not queue past max_concurrent_requests: reject immediately so the
        # gateway can retry on another node.
        if self._inference_slots.locked():
            raise HTTPException(
                status_code=503,
                detail="Node is at capacity",
                headers={"Retry-After": "1"},
            )
        await self._inference_slots.acquire()
        try:
            return await self._process_inference(request)
        finally:
            self._inference_slots.release()

    def _generate(self, prompt: str, max_new_tokens: int, temperature: float, top_p: float):
        """Blocking tokenizer/model generation; run it in a worker thread."""
        # Tokenize input
        inputs = self.tokenizer(
            prompt,
            return_tensors="pt",
            padding=True,
            truncation=True,
            max_length=512
        ).to(self.device)
        prompt_tokens = len(inputs.input_ids[0])

        # Generate response
        with torch.no_grad():
            outputs = self.model.generate(
                inputs.input_ids,
                max_new_tokens=max_new_tokens,
                temperature=temperature,
                top_p=top_p,
                do_sample=True,
                pad_token_id=self.tokenizer.eos_token_id
            )

        # Decode response
        generated_text = self.tokenizer.decode(
            outputs[0], skip_special_tokens=True
        )
        tokens_generated = len(outputs[0]) - len(inputs.input_ids[0])
        return prompt_tokens, tokens_generated, generated_text

    async def _process_inference(self, request: InferenceRequest) -> InferenceResponse:
        """Run one admitted inference request (a concurrency slot is held)."""
        pricing = self.pricing_config
        start_time = time.time()
        prompt_tokens = 0

        try:
            # Run the blocking model work off the event loop
            prompt_tokens, tokens_generated, generated_text = await asyncio.to_thread(
                self._generate,
                request.prompt,
                min(request.max_tokens, self.max_inference_tokens),
                request.temperature,
                request.top_p,
            )

            # Extract only the new tokens (remove input prompt)
            if generated_text.startswith(request.prompt):
                response_text = generated_text[len(request.prompt):].strip()
            else:
                response_text = generated_text.strip()

            processing_time = time.time() - start_time

            # Update stats
            self.stats["requests_served"] += 1
            self.stats["total_tokens_generated"] += tokens_generated
            self.stats["total_processing_time"] += processing_time

            cost_sol = inference_cost(request, pricing, tokens_generated)

            # Record request with NodeAPIRouter for dashboard
            await self.node_api.record_request(
                request_id=request.request_id,
                model=self.model_name,
                prompt_tokens=prompt_tokens,
                completion_tokens=tokens_generated,
                processing_time=processing_time,
                cost_sol=cost_sol,
                success=True,
            )

            # Record earning
            await self.node_api.record_earning(
                amount_sol=cost_sol,
                payment_type="inference",
                request_id=request.request_id,
            )

            return InferenceResponse(
                request_id=request.request_id,
                model=self.model_name,
                response=response_text,
                processing_time=processing_time,
                tokens_generated=tokens_generated,
                cost_sol=cost_sol,
                node_id=self.node_id
            )

        except Exception as e:
            self.stats["errors"] += 1
            logger.error(f"Inference processing failed: {e}")

            # Record failed request
            await self.node_api.record_request(
                request_id=request.request_id,
                model=self.model_name,
                prompt_tokens=prompt_tokens,
                completion_tokens=0,
                processing_time=time.time() - start_time,
                cost_sol=0.0,
                success=False,
                error_message=str(e),
            )

            raise HTTPException(status_code=500, detail=str(e))

    async def get_node_capabilities(self) -> NodeCapabilities:
        """Get current node capabilities"""
        # Auto-detect hardware specs
        try:
            from core.utils.hardware_detection import HardwareDetector
            hardware_specs = HardwareDetector.get_hardware_specs_for_node()

            hardware = HardwareSpecs(
                gpu_model=hardware_specs.get("gpu_model"),
                gpu_memory_gb=hardware_specs.get("gpu_memory_gb", 0),
                cpu_cores=hardware_specs.get("cpu_cores", 4),
                ram_gb=hardware_specs.get("ram_gb", 8),
                storage_gb=hardware_specs.get("storage_gb", 100),
                network_speed_mbps=hardware_specs.get("network_speed_mbps", 100)
            )
        except ImportError:
            # Fallback if hardware detection is not available
            hardware = HardwareSpecs(
                gpu_model=torch.cuda.get_device_name(0) if torch.cuda.is_available() else None,
                gpu_memory_gb=torch.cuda.get_device_properties(0).total_memory // (1024**3) if torch.cuda.is_available() else 0,
                cpu_cores=4,
                ram_gb=8,
                storage_gb=100,
                network_speed_mbps=100
            )

        return NodeCapabilities(
            node_id=self.node_id,
            node_type=NodeType.INFERENCE,
            wallet_address=self.wallet_address,
            endpoint_url=self.endpoint_url,
            hardware=hardware,
            pricing=self.pricing_config,
            supported_models=[self.model_name],
            max_concurrent_requests=self.max_concurrent_requests,
            status=NodeStatus.ONLINE if self.is_ready else NodeStatus.OFFLINE,
            total_requests_served=self.stats["requests_served"],
            success_rate=self._calculate_success_rate()
        )

    def _calculate_success_rate(self) -> float:
        """Calculate success rate based on stats"""
        total_requests = self.stats["requests_served"] + self.stats["errors"]
        if total_requests == 0:
            return 1.0
        return self.stats["requests_served"] / total_requests

    async def register_with_gateway(self):
        """Register this node with the gateway"""
        try:
            capabilities = await self.get_node_capabilities()

            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{self.gateway_url}/nodes/register",
                    json=capabilities.model_dump(mode="json")
                ) as response:
                    if response.status == 200:
                        logger.info(f"Successfully registered with gateway")
                        self.gateway_connected = True
                        self.registered_with_gateway = True
                        await self.node_api.event_emitter.emit_gateway_status(True)
                    else:
                        logger.error(f"Gateway registration failed: {response.status}")
                        self.gateway_connected = False

        except Exception as e:
            logger.error(f"Failed to register with gateway: {e}")
            self.gateway_connected = False
            await self.node_api.event_emitter.emit_gateway_status(False)

    async def run(self):
        """Start the server, then register once it is accepting connections."""
        logger.info(f"Starting inference node on {self.host}:{self.port}")

        config = uvicorn.Config(
            app=self.app,
            host=self.host,
            port=self.port,
            log_level="info"
        )
        server = uvicorn.Server(config)
        serve_task = asyncio.create_task(server.serve())
        try:
            while not server.started:
                if serve_task.done():
                    # Startup failed (e.g. port in use); surface that error.
                    await serve_task
                    return
                await asyncio.sleep(0.05)

            # The gateway checks /health during registration, so the listener
            # must be bound before we announce the endpoint.
            await self.register_with_gateway()
            await serve_task
        finally:
            server.should_exit = True
            await asyncio.gather(serve_task, return_exceptions=True)


async def main():
    """Main function to run an inference node"""
    import sys
    import argparse

    parser = argparse.ArgumentParser(description="Run SolanaLM Inference Node")
    parser.add_argument("--node-id", required=True, help="Unique node identifier")
    parser.add_argument("--wallet", required=True, help="Solana wallet address")
    parser.add_argument("--gateway", default="http://localhost:8001", help="Gateway URL")
    parser.add_argument("--model", default="microsoft/DialoGPT-small", help="Model to serve")
    parser.add_argument("--port", type=int, default=8100, help="Port to run on")
    parser.add_argument(
        "--public-url",
        default=None,
        help="Full public URL advertised to the gateway (overrides PUBLIC_URL)",
    )
    parser.add_argument(
        "--advertise-host",
        default=None,
        help="Host advertised to the gateway (overrides ADVERTISE_HOST)",
    )

    parser.add_argument("--price-per-request", type=float, help="Base fee in SOL")
    parser.add_argument("--price-per-token", type=float, help="SOL per completion token")
    args = parser.parse_args()

    # Create and initialize node
    node = InferenceNode(
        node_id=args.node_id,
        wallet_address=args.wallet,
        gateway_url=args.gateway,
        price_per_request=args.price_per_request,
        price_per_token=args.price_per_token,
        model_name=args.model,
        port=args.port,
        public_url=args.public_url,
        advertise_host=args.advertise_host,
    )

    try:
        await node.initialize()
        await node.run()
    except KeyboardInterrupt:
        logger.info("Shutting down inference node...")
    except Exception as e:
        logger.error(f"Node failed: {e}")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
