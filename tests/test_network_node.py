"""Offline transport regressions for the gateway's network node contract."""

from decimal import Decimal
import asyncio
import inspect
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aioresponses import aioresponses
from fastapi.testclient import TestClient

from core.gateway import openai_compat, server
from core.models.schemas import (
    InferenceRequest,
    InferenceResponse,
    NodeCapabilities,
    NodeType,
)
from core.registry.node_registry import NetworkNode, NodeRegistry

URL = "http://fake-node.invalid/inference"
REPLY = dict(
    request_id="request-17",
    model="test-model",
    response=" Node text ",
    processing_time=0.25,
    tokens_generated=3,
    cost_sol=0.001,
    node_id="node-17",
    usage=None,  # optional upstream token counts (OpenAI-compatible backends)
)
BAD_REPLIES = [
    {"body": "{secret-upstream-body"},
    {"payload": {"response": "secret-upstream-body"}},
    {"payload": {**REPLY, "tokens_generated": "secret-upstream-body"}},
    {"payload": []},
    {"body": "null"},
    {"payload": "secret-upstream-body"},
    {"body": ""},
    {"body": "secret-upstream-body", "content_type": "text/plain"},
    {"status": 503, "body": "secret-upstream-body"},
]


@pytest.fixture
def node():
    capabilities = NodeCapabilities(
        node_id="node-17",
        node_type=NodeType.INFERENCE,
        wallet_address="node-wallet",
        endpoint_url="http://fake-node.invalid",
        hardware=dict(cpu_cores=1, ram_gb=4, storage_gb=100, network_speed_mbps=10),
        pricing=dict(per_request=0.001, per_token=0.0001),
        supported_models=["test-model"],
    )
    registry = NodeRegistry()
    registry.nodes[capabilities.node_id] = capabilities
    registry.update_node_metrics = AsyncMock()
    return NetworkNode(capabilities, registry)


@pytest.fixture
def transport(monkeypatch):
    # Track real sessions as well as mocking HTTP: every outcome must close them.
    sessions = []
    session_class = aiohttp.ClientSession

    def create_session(*args, **kwargs):
        session = session_class(*args, **kwargs)
        sessions.append(session)
        return session

    monkeypatch.setattr(aiohttp, "ClientSession", create_session)
    with aioresponses() as mocked:
        # aioresponses 0.7.x predates aiohttp's required stream_writer argument.
        if "stream_writer" in inspect.signature(aiohttp.ClientResponse).parameters:

            class MockResponse(aiohttp.ClientResponse):
                def __init__(self, *args, **kwargs):
                    super().__init__(
                        *args, stream_writer=SimpleNamespace(output_size=0), **kwargs
                    )

            original_post = mocked.post

            def post(*args, **kwargs):
                return original_post(*args, response_class=MockResponse, **kwargs)

            mocked.post = post
        yield mocked
    assert sessions
    assert all(session.closed for session in sessions)


@pytest.fixture
def gateway(monkeypatch, node):
    # No lifespan execution: payment and background health checks stay offline.
    payment = AsyncMock()
    for module in (server, openai_compat):
        monkeypatch.setattr(module, "node_registry", node.registry)
        monkeypatch.setattr(module, "payment_client", payment)
    # Constructing without entering the context avoids running app startup.
    client = TestClient(server.app)
    yield client
    client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("timestamp", [None, "2026-12-20T12:00:00Z"])
async def test_typed_response(node, transport, timestamp):
    payload = dict(REPLY)
    if timestamp:
        payload["timestamp"] = timestamp
    transport.post(URL, payload=payload)
    result = await node.process_inference(
        InferenceRequest(
            model="test-model",
            prompt="hello",
            wallet_address="payer",
        )
    )
    assert isinstance(result, InferenceResponse)
    assert result.response == REPLY["response"]
    assert result.processing_time == 0.25
    assert result.tokens_generated == 3
    assert result.model_dump(exclude={"timestamp"}) == REPLY
    assert isinstance(result.timestamp, datetime)
    if timestamp:
        assert result.timestamp == datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_json_request(node, transport):
    transport.post(URL, payload=REPLY)
    request = InferenceRequest(
        model="test-model",
        prompt="hello",
        wallet_address="payer",
        metadata={
            "when": datetime(2026, 12, 20, tzinfo=timezone.utc),
            "type": NodeType.INFERENCE,
            "nested": node.pricing,
            "optional": None,
        },
    )
    await node.process_inference(request)
    call = next(iter(transport.requests.values()))[0]
    payload = call.kwargs["json"]
    json.dumps(payload)
    assert payload == request.model_dump(mode="json")
    assert payload["metadata"] == {
        "when": "2026-12-20T00:00:00Z",
        "type": "inference",
        "nested": node.pricing.model_dump(),
        "optional": None,
    }


ENDPOINTS = ["/inference", "/v1/chat/completions", "/v1/completions"]


def send(client, endpoint):
    payload = dict(
        request_id="request-17",
        model="test-model",
        prompt="hello",
        wallet_address="payer",
    )
    if endpoint == "/v1/chat/completions":
        payload["messages"] = [{"role": "user", "content": "hello"}]
    return client.post(
        endpoint, json=payload, headers={"Authorization": "Bearer payer"}
    )


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_gateway_success(gateway, transport, node, endpoint):
    transport.post(URL, payload=REPLY)
    result = send(gateway, endpoint)
    assert result.status_code == 200, result.text
    data = result.json()
    sent_payload = next(iter(transport.requests.values()))[0].kwargs["json"]
    assert sent_payload["wallet_address"] == "payer"
    node.registry.update_node_metrics.assert_awaited_once_with(
        "node-17", request_count=1, success=True, latency=0.25
    )
    server.payment_client.process_payment.assert_awaited_once_with(
        from_wallet="payer",
        to_wallet="node-wallet",
        # Prepaid ceiling: per_request + per_token * max_tokens (0.001 + 0.0001 * 100).
        amount=Decimal("0.0110"),
        metadata={"request_id": sent_payload["request_id"]},
    )
    if endpoint == "/inference":
        assert data == {**REPLY, "timestamp": data["timestamp"]}
        node.registry.update_node_metrics.assert_awaited_once_with(
            "node-17",
            request_count=1,
            success=True,
            latency=0.25,
        )
        server.payment_client.process_payment.assert_awaited_once_with(
            from_wallet="payer",
            to_wallet="node-wallet",
            amount=Decimal("0.0110"),
            metadata={"request_id": "request-17"},
        )
    else:
        choice = data["choices"][0]
        text = choice["message"]["content"] if "message" in choice else choice["text"]
        assert text == ("Node text" if "message" in choice else " Node text ")
        assert data["usage"]["completion_tokens"] == 3
        assert data["usage"]["total_tokens"] == data["usage"]["prompt_tokens"] + 3


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize("reply", BAD_REPLIES)
def test_gateway_bad_response(gateway, transport, node, endpoint, reply, caplog):
    transport.post(URL, **reply)
    result = send(gateway, endpoint)
    assert result.status_code == 502, result.text
    assert "node" in result.json()["detail"].lower()
    assert ("HTTP 503" if "status" in reply else "invalid") in result.json()["detail"]
    for sensitive in (
        "secret-upstream-body",
        "fake-node.invalid",
        "Traceback",
        "Authorization",
    ):
        assert sensitive not in result.text
        assert sensitive not in caplog.text
    node.registry.update_node_metrics.assert_awaited_once_with(
        "node-17", request_count=1, success=False
    )


@pytest.mark.parametrize("endpoint", ENDPOINTS)
@pytest.mark.parametrize(
    "error, status",
    [
        (aiohttp.ClientConnectionError("secret-upstream-body"), 502),
        (asyncio.TimeoutError("secret-upstream-body"), 504),
    ],
)
def test_gateway_transport_failure(gateway, transport, endpoint, error, status, caplog):
    transport.post(URL, exception=error)
    result = send(gateway, endpoint)
    assert result.status_code == status
    assert "secret-upstream-body" not in result.text + caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [asyncio.CancelledError(), RuntimeError("programming bug")]
)
async def test_unrelated_errors_propagate(node, transport, error):
    transport.post(URL, exception=error)
    with pytest.raises(type(error)):
        await node.process_inference(
            InferenceRequest(
                model="test-model",
                prompt="hello",
                wallet_address="payer",
            )
        )


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_programming_errors_remain_internal(gateway, transport, endpoint):
    transport.post(URL, exception=RuntimeError("programming bug"))
    assert send(gateway, endpoint).status_code == 502


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_no_available_node(gateway, node, endpoint):
    node.registry.nodes.clear()
    assert send(gateway, endpoint).status_code == 503
    server.payment_client.process_payment.assert_not_awaited()
