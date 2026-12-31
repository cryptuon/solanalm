"""Offline pricing across the gateway, registry and node HTTP boundaries."""

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import httpx
import pytest

from core.gateway import server
from core.models.schemas import InferenceRequest, NodeCapabilities, PricingConfig
from core.nodes.inference.node import InferenceNode
from core.nodes.proxy.node import ProxyNode
from core.payments.pricing import quote
from core.registry.node_registry import NodeRegistry
from core.utils.hardware_detection import HardwareDetector


def test_decimal_quote():
    pricing = PricingConfig(per_request=0.1, per_token=0.2)
    assert quote(pricing, 3) == Decimal("0.7")
    with pytest.raises(ValueError):
        quote(pricing, -1)


@pytest.mark.asyncio
async def test_gateway_ceiling_and_live_update(monkeypatch):
    monkeypatch.setenv("NODE_ADMIN_TOKEN", "test-operator")
    monkeypatch.setenv("PRICE_PER_REQUEST", "0.002")
    monkeypatch.setenv("PRICE_PER_TOKEN", "0.0001")
    monkeypatch.setattr(
        HardwareDetector,
        "get_hardware_specs_for_node",
        lambda: {"storage_gb": 100},
    )
    node = InferenceNode("test", "wallet", "http://gateway", model_name="stub")
    node.is_ready = True
    monkeypatch.setattr(node, "_generate", lambda *args: (1, 2, "answer"))
    registry = NodeRegistry()
    registry._validate_node_endpoint = AsyncMock(return_value=True)
    monkeypatch.setattr(server, "node_registry", registry)
    payments = AsyncMock()
    monkeypatch.setattr(server, "payment_client", payments)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=node.app), base_url="http://node"
    ) as client:

        @asynccontextmanager
        async def post(session, url, *, json, **kwargs):
            if url.endswith("/nodes/register"):
                await registry.register_node(NodeCapabilities.model_validate(json))
                yield aiohttp_response(200, {})
            else:
                assert url.endswith("/inference")
                response = await client.post("/inference", json=json)
                yield aiohttp_response(response.status_code, response.json())

        monkeypatch.setattr(aiohttp.ClientSession, "post", post)
        await node.register_with_gateway()
        advertised = registry.nodes["test"].pricing
        assert advertised.per_request == 0.002

        async def update_after_charge(**kwargs):
            # The next rate takes effect before the paid request reaches the node.
            response = await client.post(
                "/api/v1/node/control/update-pricing",
                headers={"Authorization": "Bearer test-operator"},
                json={"per_token": 0.003},
            )
            assert response.status_code == 200

        payments.process_payment.side_effect = update_after_charge
        for expected in (Decimal("0.003"), Decimal("0.032")):
            pricing = registry.nodes["test"].pricing
            request = InferenceRequest(
                model="stub", prompt="hi", wallet_address="payer", max_tokens=10
            )
            result = await server.inference_request(request)

            assert quote(pricing, request.max_tokens) == expected
            assert payments.process_payment.await_args.kwargs["amount"] == expected
            assert result.tokens_generated == 2
            assert Decimal(str(result.cost_sol)) == expected
            payments.process_payment.side_effect = None

        assert registry.node_metrics["test"]["total_requests"] == 2


def aiohttp_response(status, body):
    return SimpleNamespace(status=status, json=AsyncMock(return_value=body))


@pytest.mark.asyncio
async def test_proxy_advertises_operator_price(monkeypatch):
    monkeypatch.setenv("SOL_USD_RATE", "100")
    monkeypatch.setenv("PROXY_MARKUP", "3")
    monkeypatch.setenv("PRICE_PER_TOKEN", "0.004")
    node = ProxyNode("proxy", "wallet", "http://gateway", price_per_request=0.02)
    node.is_ready = True
    node._call_openai_api = AsyncMock(
        return_value={"response": "ok", "tokens_generated": 2, "api_cost_usd": 0.1}
    )
    pricing = (await node.get_node_capabilities()).pricing
    assert pricing.per_request == 0.02
    assert pricing.per_token == 0.004
    request = InferenceRequest(
        model="openai-gpt-3.5", prompt="hi", wallet_address="payer"
    )
    response = await node.process_inference(request)
    assert response.cost_sol == 0.028
    assert node.stats["marked_up_api_costs_sol"] == pytest.approx(0.003)
