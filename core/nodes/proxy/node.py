"""
Proxy Node Implementation

Proxies requests to external LLM APIs (OpenAI, Anthropic, etc.) while handling
Solana payments and maintaining the same interface as inference nodes.
"""

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List
import aiohttp
import yaml
from fastapi import FastAPI, HTTPException
import uvicorn
import os
import shutil

from core.config.settings import ProxyPricingSettings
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
from core.config.settings import get_settings
from core.nodes.api import NodeAPIRouter

logger = logging.getLogger(__name__)

SUPPORTED_PROXY_PROVIDERS = ("openai", "anthropic")
DEFAULT_PROXY_MODELS_FILE = Path(__file__).resolve().parents[3] / "config" / "proxy_models.example.yaml"
PROXY_MODEL_REQUIRED_KEYS = ("provider", "model", "api_key_env", "endpoint", "cost_per_token")


def load_proxy_models(path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Load proxy model definitions from YAML.

    Uses ``path`` when given, otherwise PROXY_MODELS_FILE, otherwise the
    documented example file.
    """
    config_path = Path(path or get_settings().proxy_models_file or DEFAULT_PROXY_MODELS_FILE)
    try:
        with config_path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as exc:
        raise ValueError(f"Proxy model config {config_path} is not valid YAML: {exc}") from exc

    if not data:
        raise ValueError(f"Proxy model config {config_path} is empty")
    if not isinstance(data, dict):
        raise ValueError(f"Proxy model config {config_path} must be a mapping of model names")

    models: Dict[str, Dict[str, Any]] = {}
    for name, entry in data.items():
        if not isinstance(entry, dict):
            raise ValueError(f"Proxy model {name!r} in {config_path} must be a mapping")
        provider = entry.get("provider")
        if provider not in SUPPORTED_PROXY_PROVIDERS:
            raise ValueError(
                f"Proxy model {name!r} has unknown provider {provider!r}; "
                f"expected one of: {', '.join(SUPPORTED_PROXY_PROVIDERS)}"
            )
        missing = [key for key in PROXY_MODEL_REQUIRED_KEYS if key not in entry]
        if missing:
            raise ValueError(
                f"Proxy model {name!r} is missing required keys: {', '.join(missing)}"
            )
        models[name] = entry
    return models


class ProxyNode:
    """Proxy node that forwards requests to external LLM APIs"""

    def __init__(
        self,
        node_id: str,
        wallet_address: str,
        gateway_url: str,
        host: str = "0.0.0.0",
        port: int = 8200,
        *,
        openai_endpoint: Optional[str] = None,
        anthropic_endpoint: Optional[str] = None,
        upstream_timeout: float = 60,
        stream_upstream: bool = False,
        price_per_request: Optional[float] = None,
        price_per_token: Optional[float] = None,
    ):
        self.node_id = node_id
        self.wallet_address = wallet_address
        self.gateway_url = gateway_url
        self.host = host
        self.port = port
        self.upstream_timeout = upstream_timeout
        self.stream_upstream = stream_upstream
        settings = ProxyPricingSettings()
        self.pricing_config: PricingConfig = settings.pricing(price_per_request, price_per_token)

        self.sol_usd_rate = settings.sol_usd_rate
        self.proxy_markup = settings.proxy_markup

        # API configurations
        self.api_configs = load_proxy_models()
        # Optional per-provider endpoint overrides (e.g. a local simllm in tests).
        endpoint_overrides = {"openai": openai_endpoint, "anthropic": anthropic_endpoint}
        for config in self.api_configs.values():
            override = endpoint_overrides.get(config["provider"])
            if override:
                config["endpoint"] = override

        # Status
        self.is_ready = False
        self.is_paused = False
        self.gateway_connected = False
        self.registered_with_gateway = False
        self.start_time = datetime.now(timezone.utc)
        self.node_type = NodeType.PROXY
        self.available_models: List[str] = []

        self.stats = {
            "requests_served": 0,
            "total_tokens_generated": 0,
            "total_processing_time": 0.0,
            "errors": 0,
            "api_costs_usd": 0.0,
            "marked_up_api_costs_sol": 0.0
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
            title=f"SolanaLM Proxy Node {node_id}",
            lifespan=lifespan,
        )
        self._setup_routes()
        self.node_api.mount_to_app(self.app)

    def _setup_routes(self):
        """Setup FastAPI routes"""

        @self.app.get("/health")
        async def health_check():
            return {
                "status": "healthy" if self.is_ready else "initializing",
                "supported_models": list(self.api_configs.keys()),
                "stats": self.stats
            }

        @self.app.post("/inference", response_model=InferenceResponse)
        async def inference_endpoint(request: NodeInferenceRequest):
            return await self.process_inference(request)

        @self.app.get("/capabilities")
        async def get_capabilities():
            return await self.get_node_capabilities()

    async def initialize(self):
        """Initialize the proxy node"""
        logger.info(f"Initializing proxy node {self.node_id}")

        # Verify API keys are available
        available_models = []
        for model_name, config in self.api_configs.items():
            api_key = os.getenv(config["api_key_env"])
            if api_key:
                available_models.append(model_name)
                logger.info(f"API key found for {config['provider']}")
            else:
                logger.warning(f"No API key found for {config['provider']} ({config['api_key_env']})")

        if not available_models:
            logger.error("No API keys found! Set environment variables for API access.")
            # Continue anyway for demonstration purposes
            available_models = list(self.api_configs.keys())

        self.available_models = available_models
        self.is_ready = True
        logger.info(f"Proxy node initialized with models: {available_models}")

        # Register with gateway
        await self.register_with_gateway()

    async def process_inference(self, request: InferenceRequest) -> InferenceResponse:
        """Process an inference request by proxying to external API"""
        if not self.is_ready:
            raise HTTPException(status_code=503, detail="Node not ready")

        if self.is_paused:
            raise HTTPException(status_code=503, detail="Node is paused")

        if request.model not in self.api_configs:
            raise HTTPException(status_code=400, detail=f"Unsupported model: {request.model}")

        start_time = time.time()
        pricing = self.pricing_config
        config = self.api_configs[request.model]
        request_id = request.request_id or str(uuid.uuid4())

        try:
            # Route to appropriate provider
            if config["provider"] == "openai":
                response_data = await self._call_openai_api(request, config)
            elif config["provider"] == "anthropic":
                response_data = await self._call_anthropic_api(request, config)
            else:
                raise HTTPException(status_code=500, detail=f"Unknown provider: {config['provider']}")

            processing_time = time.time() - start_time

            # Extract response details
            response_text = response_data["response"]
            tokens_generated = response_data["tokens_generated"]
            api_cost_usd = response_data["api_cost_usd"]

            # Update stats
            self.stats["requests_served"] += 1
            self.stats["total_tokens_generated"] += tokens_generated
            self.stats["total_processing_time"] += processing_time
            self.stats["api_costs_usd"] += api_cost_usd

            # Provider costs are for operator accounting only.
            if self.sol_usd_rate is not None:
                self.stats["marked_up_api_costs_sol"] += api_cost_usd * self.proxy_markup / self.sol_usd_rate
            cost_sol = inference_cost(request, pricing, tokens_generated)

            # Record request via node_api
            await self.node_api.record_request(
                request_id=request_id,
                model=request.model,
                prompt_tokens=len(request.prompt.split()),  # Rough estimate
                completion_tokens=tokens_generated,
                processing_time=processing_time,
                cost_sol=cost_sol,
                success=True
            )

            # Record earning
            await self.node_api.record_earning(
                amount_sol=cost_sol,
                payment_type="inference",
                request_id=request_id
            )

            return InferenceResponse(
                request_id=request_id,
                model=request.model,
                response=response_text,
                processing_time=processing_time,
                tokens_generated=tokens_generated,
                cost_sol=cost_sol,
                node_id=self.node_id
            )

        except HTTPException:
            raise
        except Exception as e:
            self.stats["errors"] += 1
            logger.error(f"Proxy inference failed: {e}")

            # Record failed request
            await self.node_api.record_request(
                request_id=request_id,
                model=request.model,
                prompt_tokens=len(request.prompt.split()),
                completion_tokens=0,
                processing_time=time.time() - start_time,
                cost_sol=0,
                success=False,
                error_message=str(e)
            )

            if isinstance(e, TimeoutError):
                raise HTTPException(status_code=504, detail="Provider timed out") from e
            if isinstance(e, aiohttp.ClientResponseError) and e.status == 429:
                raise HTTPException(
                    status_code=429, detail="Provider rate limited"
                ) from e
            raise HTTPException(
                status_code=502, detail="Provider request failed"
            ) from e

    async def _call_openai_api(self, request: InferenceRequest, config: Dict[str, Any]) -> Dict[str, Any]:
        """Call OpenAI API"""
        api_key = os.getenv(config["api_key_env"])
        if not api_key:
            raise HTTPException(status_code=503, detail="OpenAI API key not available")

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "model": config["model"],
            "messages": [
                {"role": "user", "content": request.prompt}
            ],
            "max_tokens": request.max_tokens,
            "temperature": request.temperature,
            "top_p": request.top_p
        }

        return await self._provider_response(config, headers, payload)

    async def _call_anthropic_api(self, request: InferenceRequest, config: Dict[str, Any]) -> Dict[str, Any]:
        """Call Anthropic API"""
        api_key = os.getenv(config["api_key_env"])
        if not api_key:
            raise HTTPException(status_code=503, detail="Anthropic API key not available")

        headers = {
            "x-api-key": api_key,
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01"
        }

        payload = {
            "model": config["model"],
            "max_tokens": request.max_tokens,
            "temperature": request.temperature,
            "messages": [
                {"role": "user", "content": request.prompt}
            ]
        }

        return await self._provider_response(config, headers, payload)

    async def _provider_response(
        self, config: Dict[str, Any], headers: Dict[str, str], payload: Dict[str, Any]
    ) -> Dict[str, Any]:
        openai = config["provider"] == "openai"
        if self.stream_upstream:
            payload["stream"] = True
            if openai:
                payload["stream_options"] = {"include_usage": True}

        async with aiohttp.ClientSession() as session:
            async with session.post(
                config["endpoint"],
                headers=headers,
                json=payload,
                timeout=self.upstream_timeout,
            ) as response:
                response.raise_for_status()
                if self.stream_upstream:
                    text, tokens = await self._read_stream(response, openai)
                else:
                    data = await response.json()
                    if openai:
                        text = data["choices"][0]["message"]["content"]
                        tokens = data["usage"]["completion_tokens"]
                    else:
                        text = data["content"][0]["text"]
                        tokens = data["usage"]["output_tokens"]

        return {
            "response": text,
            "tokens_generated": tokens,
            "api_cost_usd": tokens * config["cost_per_token"],
        }

    @staticmethod
    async def _read_stream(
        response: aiohttp.ClientResponse, openai: bool
    ) -> tuple[str, int]:
        """Assemble provider SSE into the node's single, billable inference result."""
        parts = []
        tokens = None
        finished = False
        async for line in response.content:
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if openai and data == b"[DONE]":
                break
            event = json.loads(data)
            if openai:
                for choice in event["choices"]:
                    parts.append(choice["delta"].get("content") or "")
                    finished = choice.get("finish_reason") is not None
                if event.get("usage"):
                    tokens = event["usage"]["completion_tokens"]
            elif event["type"] == "content_block_delta":
                parts.append(event["delta"]["text"])
            elif event["type"] == "message_delta":
                tokens = event["usage"]["output_tokens"]
                finished = event["delta"].get("stop_reason") is not None
            elif event["type"] == "message_stop":
                break
            elif event["type"] == "error":
                raise ValueError("Provider stream error")
        else:
            raise ValueError("Missing end of provider stream")

        if not finished or tokens is None:
            raise ValueError("Incomplete provider stream")
        return "".join(parts), tokens

    async def get_node_capabilities(self) -> NodeCapabilities:
        """Get proxy node capabilities"""
        hardware = HardwareSpecs(
            cpu_cores=2,
            ram_gb=4,
            # Report actual capacity of the node's working filesystem. Unlike
            # model-hosting nodes, proxies do not need storage for model weights.
            storage_gb=shutil.disk_usage(os.getcwd()).total // (1024**3),
            network_speed_mbps=1000  # High bandwidth for API calls
        )

        return NodeCapabilities(
            node_id=self.node_id,
            node_type=NodeType.PROXY,
            wallet_address=self.wallet_address,
            endpoint_url=f"http://{self.host}:{self.port}",
            hardware=hardware,
            pricing=self.pricing_config,
            supported_models=self.available_models or list(self.api_configs),
            max_concurrent_requests=10,  # Can handle more concurrent API calls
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
        """Register this proxy node with the gateway"""
        try:
            capabilities = await self.get_node_capabilities()

            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"{self.gateway_url}/nodes/register",
                    json=capabilities.model_dump(mode="json")
                ) as response:
                    if response.status == 200:
                        self.gateway_connected = True
                        self.registered_with_gateway = True
                        logger.info("Successfully registered proxy node with gateway")
                        await self.node_api.emit_event(
                            event_type="gateway_connected",
                            title="Gateway Connected",
                            description=f"Connected to gateway at {self.gateway_url}",
                            severity="info"
                        )
                    else:
                        self.gateway_connected = False
                        logger.error(f"Gateway registration failed: {response.status}")

        except Exception as e:
            self.gateway_connected = False
            logger.error(f"Failed to register with gateway: {e}")

    async def run(self):
        """Start the proxy node server"""
        logger.info(f"Starting proxy node on {self.host}:{self.port}")

        config = uvicorn.Config(
            app=self.app,
            host=self.host,
            port=self.port,
            log_level="info"
        )
        server = uvicorn.Server(config)
        await server.serve()


async def main():
    """Main function to run a proxy node"""
    import argparse

    parser = argparse.ArgumentParser(description="Run SolanaLM Proxy Node")
    parser.add_argument("--node-id", required=True, help="Unique node identifier")
    parser.add_argument("--wallet", required=True, help="Solana wallet address")
    parser.add_argument("--gateway", default="http://localhost:8001", help="Gateway URL")
    parser.add_argument("--port", type=int, default=8200, help="Port to run on")

    parser.add_argument("--price-per-request", type=float, help="Base fee in SOL")
    parser.add_argument("--price-per-token", type=float, help="SOL per completion token")
    args = parser.parse_args()

    # Create and initialize node
    node = ProxyNode(
        node_id=args.node_id,
        wallet_address=args.wallet,
        gateway_url=args.gateway,
        price_per_request=args.price_per_request,
        price_per_token=args.price_per_token,
        port=args.port
    )

    try:
        await node.initialize()
        await node.run()
    except KeyboardInterrupt:
        logger.info("Shutting down proxy node...")
    except Exception as e:
        logger.error(f"Proxy node failed: {e}")
        return 1


if __name__ == "__main__":
    asyncio.run(main())
