"""Regression tests for #28: timezone-aware timestamps and FastAPI lifespans."""

from datetime import timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.models.schemas import InferenceResponse, PaymentResult
from core.monitoring.metrics_collector import Metric, MetricType
from core.registry.node_registry import NodeRegistry
from core.security.authentication import APIKey, RateLimitEntry, User, UserRole


def default_timestamps():
    return [
        InferenceResponse(
            request_id="req",
            model="model",
            response="ok",
            processing_time=0.1,
            tokens_generated=1,
            cost_sol=0.0,
            node_id="node",
        ).timestamp,
        PaymentResult(
            transaction_signature="sig",
            amount_sol=0.001,
            from_wallet="from",
            to_wallet="to",
            block_height=1,
        ).timestamp,
        Metric(name="metric", type=MetricType.GAUGE, value=1.0).timestamp,
        NodeRegistry().last_health_check,
        User(
            user_id="user",
            username="user",
            email="user@example.invalid",
            role=UserRole.NODE_OPERATOR,
        ).created_at,
        APIKey(
            key_id="key",
            key_hash="hash",
            user_id="user",
            name="key",
            permissions=[],
        ).created_at,
        RateLimitEntry().window_start,
    ]


def test_default_timestamps_are_timezone_aware():
    assert all(value.tzinfo == timezone.utc for value in default_timestamps())


@pytest.mark.asyncio
async def test_gateway_lifespan_initializes_and_closes_services(monkeypatch):
    from core.gateway import server

    events = []
    registry = SimpleNamespace(
        initialize=AsyncMock(side_effect=lambda: events.append("registry.init")),
        close=AsyncMock(side_effect=lambda: events.append("registry.close")),
    )
    payment = SimpleNamespace(
        initialize=AsyncMock(side_effect=lambda: events.append("payment.init")),
        close=AsyncMock(side_effect=lambda: events.append("payment.close")),
    )
    monkeypatch.setattr(server, "NodeRegistry", Mock(return_value=registry))
    monkeypatch.setattr(server, "SolanaPaymentClient", Mock(return_value=payment))
    monkeypatch.setattr(server, "init_openai_compat_router", Mock())
    monkeypatch.setattr(
        server, "PrivateInferenceGateway", Mock(return_value=SimpleNamespace())
    )
    monkeypatch.setattr(server, "node_registry", None)
    monkeypatch.setattr(server, "payment_client", None)
    monkeypatch.setattr(server, "private_gateway", None)

    async with server.lifespan(server.app):
        assert server.node_registry is registry
        assert server.payment_client is payment
        assert server.private_gateway is not None
        assert events == ["registry.init", "payment.init"]

    assert events == [
        "registry.init",
        "payment.init",
        "registry.close",
        "payment.close",
    ]
    assert server.app.router.on_startup == []
    assert server.app.router.on_shutdown == []
    assert server.app.router.lifespan_context is not None
