import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

import core.nodes.inference.enhanced_node as enhanced_node
from core.models.schemas import InferenceRequest, InferenceResponse


@pytest.mark.asyncio
async def test_ollama_backend_returns_valid_inference_response():
    with patch(
        "core.nodes.inference.enhanced_node.aiohttp.ClientSession.post"
    ) as mock_post:
        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.json = AsyncMock(
            return_value={"response": "Ollama test response"}
        )
        mock_post.return_value.__aenter__.return_value = mock_response

        node = enhanced_node.EnhancedInferenceNode(
            node_id="test-node",
            wallet_address="test-wallet",
            gateway_url="http://localhost:8001",
            backend=enhanced_node.ModelBackend.OLLAMA,
            model_name="llama2",
            api_url="http://localhost:11434",
        )
        await node.initialize()

        request = InferenceRequest(
            prompt="Test prompt",
            max_tokens=50,
            temperature=0.7,
            model="llama2",
            wallet_address="test-wallet",
        )

        response = await node.process_inference(request)

    assert isinstance(response, InferenceResponse)
    assert response.request_id == request.request_id
    assert response.response == "Ollama test response"
    assert response.cost_sol == pytest.approx(
        0.001 + len(response.response.split()) * 0.0001
    )


def test_ollama_backend_initializes_without_torch(monkeypatch):
    monkeypatch.setattr(enhanced_node, "HAS_TRANSFORMERS", False)
    monkeypatch.delattr(enhanced_node, "torch", raising=False)

    node = enhanced_node.EnhancedInferenceNode(
        node_id="test-node",
        wallet_address="test-wallet",
        gateway_url="http://localhost:8001",
        backend=enhanced_node.ModelBackend.OLLAMA,
        model_name="llama2",
    )

    assert node.device == "cpu"


@pytest.fixture
def compatible_node():
    return enhanced_node.EnhancedInferenceNode(
        node_id="upstream",
        wallet_address="node-wallet",
        gateway_url="http://gateway",
        backend="openai_compatible",
        model_name="local",
        base_url="http://engine/v1/",
        api_key="test-key",
    )


@pytest.fixture
def upstream(monkeypatch):
    handler = AsyncMock()
    handler.return_value = httpx.Response(200, json={"data": [{"id": "local"}]})
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", transport.handle_async_request
    )
    return handler


@pytest.mark.asyncio
async def test_missing_model_prevents_startup(compatible_node, upstream):
    upstream.return_value = httpx.Response(200, json={"data": []})
    with pytest.raises(ValueError, match="local"):
        await compatible_node.initialize()
    assert not compatible_node.is_ready


@pytest.mark.asyncio
async def test_compatible_prompt_requires_usage(compatible_node, upstream):
    await compatible_node.initialize()
    upstream.return_value = httpx.Response(
        200, json={"choices": [{"message": {"content": "one word"}}]}
    )
    request = InferenceRequest(
        model="local", prompt="hello", wallet_address="wallet", stop="END"
    )
    with pytest.raises(HTTPException) as error:
        await compatible_node.process_inference(request)
    assert error.value.status_code == 502
    payload = json.loads(upstream.call_args.args[0].content)
    assert payload["messages"] == [{"role": "user", "content": "hello"}]
    assert payload["stop"] == "END"
    assert compatible_node.requests_served == 0


@pytest.mark.asyncio
async def test_compatible_gateway_round_trip(compatible_node, upstream, monkeypatch):
    from core.gateway import openai_compat, server
    from core.registry.node_registry import NodeRegistry
    from core.utils.hardware_detection import HardwareDetector

    registry = NodeRegistry()
    monkeypatch.setattr(server, "node_registry", registry)
    monkeypatch.setattr(openai_compat, "node_registry", registry)
    monkeypatch.setattr(openai_compat, "payment_client", AsyncMock())
    monkeypatch.setattr(
        registry, "_validate_node_endpoint", AsyncMock(return_value=True)
    )
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    monkeypatch.setattr(
        HardwareDetector,
        "get_hardware_specs_for_node",
        lambda: dict(cpu_cores=4, ram_gb=8, storage_gb=100, network_speed_mbps=100),
    )
    await compatible_node.initialize()
    probe = upstream.call_args.args[0]
    assert (probe.method, str(probe.url)) == ("GET", "http://engine/v1/models")
    assert probe.headers["authorization"] == "Bearer test-key"

    usage = {"prompt_tokens": 37, "completion_tokens": 12, "total_tokens": 49}
    messages = [
        {"role": "system", "content": "Be brief"},
        {"role": "user", "content": "Hi"},
    ]

    async def route(request):
        if request.url.host == "gateway":
            assert request.url.path == "/nodes/register"
            assert "authorization" not in request.headers
            return await httpx.ASGITransport(app=server.app).handle_async_request(
                request
            )
        assert (request.method, str(request.url)) == (
            "POST",
            "http://engine/v1/chat/completions",
        )
        assert request.headers["authorization"] == "Bearer test-key"
        body = json.loads(request.content)
        assert body["messages"] == messages
        assert body["model"] == "local"
        assert body["temperature"] == 0
        assert body["max_tokens"] == 16
        assert body["stop"] == ["END"]
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Hi!"}}], "usage": usage}
        )

    upstream.side_effect = route
    await compatible_node.register_with_gateway()
    assert registry.nodes["upstream"].endpoint_url == "http://127.0.0.1:8100"

    # Bridge the registry's aiohttp call to the node's ASGI app.
    @asynccontextmanager
    async def forward(session, url, *, json, timeout):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=compatible_node.app)
        ) as client:
            result = await client.post(url, json=json)
        result.raise_for_status()
        # Gateway-routed requests report the prepaid ceiling: max_tokens=16, not the 12 used.
        assert result.json()["cost_sol"] == pytest.approx(0.001 + 16 * 0.0001)
        yield MagicMock(status=200, json=AsyncMock(return_value=result.json()))

    with patch("aiohttp.ClientSession.post", forward):
        result = await openai_compat.create_chat_completion(
            openai_compat.ChatCompletionRequest(
                model="local",
                messages=messages,
                temperature=0,
                max_tokens=16,
                stop=["END"],
            ),
            authorization=None,
        )
    assert result.usage.model_dump() == usage
    assert result.choices[0].message.content == "Hi!"
    assert compatible_node.total_tokens_generated == 12
