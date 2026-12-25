"""Offline regression coverage for the node operator security boundary."""

import secrets
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from core.nodes.api.collectors.log_collector import LogEntry
from core.nodes.api.router import NodeAPIRouter


@pytest.fixture
def operator(monkeypatch):
    token = secrets.token_urlsafe(32)
    monkeypatch.setenv("NODE_ADMIN_TOKEN", token)
    node = SimpleNamespace(
        is_paused=False,
        request_restart=AsyncMock(),
        training_history=[],
        pricing_config=SimpleNamespace(
            per_request=1, per_token=1, per_training_round=1, minimum_payment=1
        ),
    )
    app = FastAPI()
    api = NodeAPIRouter(node)
    api.mount_to_app(app, serve_frontend=False)
    return TestClient(app), api, node, {"Authorization": f"Bearer {token}"}, token


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "Bearer",
        "Bearer ",
        "Basic wrong",
        "Bearer wrong",
        "Bearer wrong extra",
        "Bearer  wrong",
    ],
)
def test_invalid_credentials_do_not_mutate(operator, header):
    client, api, node, _, _ = operator
    headers = {} if header is None else {"Authorization": header}
    response = client.post("/api/v1/node/control/pause", headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert not node.is_paused
    node.request_restart.assert_not_awaited()


def test_pause_and_resume(operator):
    client, _, node, headers, _ = operator
    assert client.post("/api/v1/node/control/pause", headers=headers).status_code == 200
    assert node.is_paused
    assert (
        client.post("/api/v1/node/control/resume", headers=headers).status_code == 200
    )
    assert not node.is_paused


def test_every_operator_route_requires_auth(operator):
    client, api, node, _, _ = operator
    before = vars(node.pricing_config).copy()
    for path, operations in client.app.openapi()["paths"].items():
        for method in operations:
            response = client.request(method, path, json={"per_request": 99})
            assert response.status_code == 401, (method, path)
    assert not node.is_paused
    assert vars(node.pricing_config) == before
    node.request_restart.assert_not_awaited()


@pytest.mark.parametrize(
    "field", ["per_request", "per_token", "per_training_round", "minimum_payment"]
)
@pytest.mark.parametrize("value", [-1, "NaN", "Infinity", "-Infinity"])
def test_invalid_pricing_is_atomic(operator, field, value):
    client, _, node, headers, _ = operator
    before = vars(node.pricing_config).copy()
    response = client.post(
        "/api/v1/node/control/update-pricing",
        headers=headers,
        json={"per_request": 2, field: value},
    )
    assert response.status_code == 422
    assert vars(node.pricing_config) == before


@pytest.mark.parametrize("value", [0, 0.25])
def test_valid_pricing(operator, value):
    client, _, node, headers, _ = operator
    values = dict.fromkeys(vars(node.pricing_config), value)
    assert (
        client.post(
            "/api/v1/node/control/update-pricing", headers=headers, json=values
        ).status_code
        == 200
    )
    assert vars(node.pricing_config) == values


@pytest.mark.parametrize(
    "environment", ["development", "testnet", "mainnet", "production"]
)
@pytest.mark.parametrize("token", [None, "", "   "])
def test_unconfigured_operator_fails_closed(monkeypatch, tmp_path, environment, token):
    monkeypatch.chdir(tmp_path)  # Ignore any local .env without reading it.
    monkeypatch.setenv("SOLANALM_ENVIRONMENT", environment)
    if token is None:
        monkeypatch.delenv("NODE_ADMIN_TOKEN", raising=False)
    else:
        monkeypatch.setenv("NODE_ADMIN_TOKEN", token)
    api = NodeAPIRouter(SimpleNamespace())
    assert not any("/control/" in route.path for route in api.router.routes)
    app = FastAPI()
    api.mount_to_app(app, serve_frontend=False)
    client = TestClient(app)
    assert client.post("/api/v1/node/control/pause").status_code == 401
    assert client.get("/api/v1/node/logs").status_code == 401
    with client.websocket_connect("/ws/v1/node") as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 1008
    assert api.ws_manager.connections == {}


@pytest.mark.parametrize(
    "message",
    [
        {},
        {"type": "auth"},
        {"type": "auth", "token": "wrong"},
        {"type": "subscribe", "channels": ["logs"]},
        [],
        None,
    ],
)
def test_websocket_rejects_without_registering(operator, message):
    client, api, _, _, _ = operator
    api.ws_manager.connect = AsyncMock(wraps=api.ws_manager.connect)
    with client.websocket_connect("/ws/v1/node") as ws:
        ws.send_json(message)
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 1008
    api.ws_manager.connect.assert_not_awaited()
    assert api.ws_manager.connections == {}
    assert not api.ws_manager.subscriptions


def test_websocket_timeout(operator, monkeypatch):
    monkeypatch.setattr("core.nodes.api.auth.AUTH_TIMEOUT_SECONDS", 0.01)
    client, api, _, _, _ = operator
    with client.websocket_connect("/ws/v1/node") as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 1008
    assert api.ws_manager.connections == {}


@pytest.mark.parametrize("binary", [True, False])
def test_websocket_malformed_frame(operator, binary):
    client, api, _, _, _ = operator
    with client.websocket_connect("/ws/v1/node") as ws:
        if binary:
            ws.send_bytes(b"invalid")
        else:
            ws.send_text("invalid json")
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 1008
    assert not api.ws_manager.connections


def test_websocket_authenticated_cleanup(operator):
    client, api, _, _, token = operator
    with client.websocket_connect("/ws/v1/node") as ws:
        assert not api.ws_manager.connections
        ws.send_json({"type": "auth", "token": token})
        assert ws.receive_json() == {"type": "authenticated"}
        ws.send_json({"type": "subscribe", "channels": ["logs"]})
        assert ws.receive_json()["type"] == "subscribed"
        assert api.ws_manager.get_connection_count() == 1
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"
    assert not api.ws_manager.connections
    assert not api.ws_manager.subscriptions


def test_routers_do_not_reuse_another_nodes_handlers(operator):
    client, _, node, headers, _ = operator
    other = NodeAPIRouter(SimpleNamespace(is_paused=False))
    app = FastAPI()
    other.mount_to_app(app, serve_frontend=False)
    TestClient(app).post("/api/v1/node/control/pause", headers=headers)
    assert not node.is_paused
    assert other.node.is_paused


def test_gateway_routes_keep_their_existing_behavior(operator, monkeypatch):
    client, _, _, _, _ = operator
    # Reuse the real lightweight proxy node's gateway route definitions without
    # constructing a node, invoking upstream APIs, or downloading models.
    import sys

    monkeypatch.setitem(sys.modules, "uvicorn", SimpleNamespace())
    from core.nodes.proxy.node import ProxyNode

    app = client.app
    node = SimpleNamespace(
        app=app,
        is_ready=False,
        model_name="test",
        device="cpu",
        node_id="test",
        available_models=[],
        stats={},
        api_configs={},
        wallet_address="test",
        gateway_connected=False,
        get_node_capabilities=AsyncMock(return_value={"node_id": "test"}),
    )
    ProxyNode._setup_routes(node)
    assert client.get("/health").status_code == 200
    assert client.get("/capabilities").status_code == 200
    assert client.post("/inference", json={}).status_code == 422


def test_token_is_not_in_config_repr(operator):
    from core.config.settings import NodeOperatorConfig

    assert operator[4] not in repr(NodeOperatorConfig())


def test_log_filtering_and_pagination(operator):
    client, api, _, headers, _ = operator
    base = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    entries = [
        LogEntry(
            timestamp=base.replace(minute=4),
            level="ERROR",
            source="core.nodes.inference",
            message="inference timeout after 30s",
        ),
        LogEntry(
            timestamp=base.replace(minute=1),
            level="INFO",
            source="core.nodes.inference",
            message="inference warmup done",
        ),
        LogEntry(
            timestamp=base.replace(minute=3),
            level="ERROR",
            source="core.gateway.server",
            message="inference backend unavailable",
        ),
        LogEntry(
            timestamp=base.replace(minute=2),
            level="ERROR",
            source="core.nodes.inference",
            message="model weights loaded",
        ),
        LogEntry(
            timestamp=base.replace(minute=0),
            level="ERROR",
            source="core.nodes.inference",
            message="inference request failed",
        ),
        LogEntry(
            timestamp=base.replace(minute=5),
            level="WARNING",
            source="core.nodes.inference",
            message="inference batch slow",
        ),
    ]
    api.log_collector.entries.extend(entries)
    params = {"level": "error", "source": "NODES", "search": "Inference"}

    first = client.get(
        "/api/v1/node/logs", headers=headers, params={**params, "limit": 1, "offset": 0}
    )
    assert first.status_code == 200
    body = first.json()
    assert body["count"] == 1
    assert body["limit"] == 1
    assert body["offset"] == 0
    assert [log["message"] for log in body["logs"]] == [
        "inference timeout after 30s"
    ]
    assert body["logs"][0]["level"] == "ERROR"
    assert body["logs"][0]["source"] == "core.nodes.inference"
    assert body["logs"][0]["timestamp"] == base.replace(minute=4).isoformat()

    second = client.get(
        "/api/v1/node/logs", headers=headers, params={**params, "limit": 1, "offset": 1}
    )
    body = second.json()
    assert body["count"] == 1
    assert body["offset"] == 1
    assert [log["message"] for log in body["logs"]] == [
        "inference request failed"
    ]

    empty = client.get(
        "/api/v1/node/logs", headers=headers, params={**params, "limit": 1, "offset": 2}
    )
    body = empty.json()
    assert body["count"] == 0
    assert body["limit"] == 1
    assert body["offset"] == 2
    assert body["logs"] == []


@pytest.fixture
def tui_client_module():
    # Load only the HTTP client, avoiding Textual and unrelated UI dependencies.
    import importlib.util
    import sys
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "core/tui/api/client.py"
    spec = importlib.util.spec_from_file_location("_operator_tui_client", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


@pytest.mark.asyncio
async def test_tui_http_credentials(tui_client_module, monkeypatch, caplog):
    from unittest.mock import MagicMock

    token = secrets.token_urlsafe(32)
    monkeypatch.setenv("NODE_ADMIN_TOKEN", token)
    client = tui_client_module.NodeAPIClient("https://node.test")
    response = SimpleNamespace(status=200, json=AsyncMock(return_value={}))
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    client.session = MagicMock()
    client.session.get.return_value = context
    client.session.post.return_value = context
    for method in [
        client.get_info,
        client.get_health,
        client.get_stats,
        client.get_hardware,
        client.get_logs,
        client.get_events,
        client.get_earnings_summary,
        client.get_training_current,
        client.pause_node,
        client.resume_node,
        client.restart_node,
    ]:
        await method()
    for mock in [client.session.get, client.session.post]:
        for call in mock.call_args_list:
            assert call.args[0].startswith("https://node.test/api/v1/node/")
            assert call.kwargs["headers"] == {"Authorization": f"Bearer {token}"}
            assert call.kwargs["allow_redirects"] is False
    response.status = 401
    assert await client.pause_node() is False
    assert "configure NODE_ADMIN_TOKEN" in caplog.text
    assert token not in caplog.text


@pytest.mark.asyncio
async def test_tui_websocket_protocol(tui_client_module):
    from unittest.mock import MagicMock

    token = secrets.token_urlsafe(32)
    client = tui_client_module.NodeAPIClient("https://node.test", admin_token=token)
    client._connected = True
    client._ws_handlers = {"logs": []}
    ws = MagicMock()
    ws.send_json = AsyncMock()
    ws.receive_json = AsyncMock(return_value={"type": "authenticated"})
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=ws)

    async def finish(*args):
        client._connected = False

    context.__aexit__ = finish
    client.session = MagicMock()
    client.session.ws_connect.return_value = context
    await client._ws_loop()
    assert ws.send_json.await_args_list[0].args[0] == {"type": "auth", "token": token}
    assert ws.send_json.await_args_list[1].args[0] == {
        "type": "subscribe",
        "channels": ["logs"],
    }
    client.session.ws_connect.assert_called_once_with("wss://node.test/ws/v1/node")


@pytest.mark.asyncio
async def test_confirm_pending_earning_transitions_record_once():
    from datetime import datetime, timezone

    from core.nodes.api.collectors.stats_collector import EarningsRecord, StatsCollector

    collector = StatsCollector(node=SimpleNamespace(stats={}))
    await collector.record_earning(
        EarningsRecord(
            timestamp=datetime.now(timezone.utc),
            amount_sol=1.5,
            transaction_signature="sig-1",
            status="pending",
        )
    )

    await collector.confirm_pending_earning("sig-1", 1.5)

    stats = collector.get_current_stats()
    assert stats["total_earnings_sol"] == 1.5
    assert stats["pending_earnings_sol"] == 0.0
    assert stats["last_payment_received"]
    history = collector.get_earnings_history()
    assert history[0]["status"] == "confirmed"
    assert history[0]["transaction_signature"] == "sig-1"
    summary = collector.get_earnings_summary()
    assert summary["total_earned"] == 1.5
    assert summary["pending"] == 0.0
    assert summary["transaction_count"] == 1

    # A repeated confirmation must not move the amount again.
    await collector.confirm_pending_earning("sig-1", 1.5)
    assert collector.get_current_stats()["total_earnings_sol"] == 1.5
    assert collector.get_current_stats()["pending_earnings_sol"] == 0.0
    assert collector.get_earnings_summary()["transaction_count"] == 1


@pytest.mark.asyncio
async def test_confirm_pending_earning_ignores_unknown_signature_and_amount():
    from datetime import datetime, timezone

    from core.nodes.api.collectors.stats_collector import EarningsRecord, StatsCollector

    collector = StatsCollector(node=SimpleNamespace(stats={}))
    await collector.record_earning(
        EarningsRecord(
            timestamp=datetime.now(timezone.utc),
            amount_sol=1.5,
            transaction_signature="sig-1",
            status="pending",
        )
    )

    await collector.confirm_pending_earning("sig-unknown", 1.5)
    await collector.confirm_pending_earning("sig-1", 2.0)

    stats = collector.get_current_stats()
    assert stats["pending_earnings_sol"] == 1.5
    assert stats["total_earnings_sol"] == 0.0
    assert stats["last_payment_received"] is None
    assert collector.get_earnings_history()[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_concurrent_confirmations_cannot_double_count():
    import asyncio
    from datetime import datetime, timezone

    from core.nodes.api.collectors.stats_collector import EarningsRecord, StatsCollector

    collector = StatsCollector(node=SimpleNamespace(stats={}))
    await collector.record_earning(
        EarningsRecord(
            timestamp=datetime.now(timezone.utc),
            amount_sol=1.5,
            transaction_signature="sig-1",
            status="pending",
        )
    )

    await asyncio.gather(
        *(collector.confirm_pending_earning("sig-1", 1.5) for _ in range(20))
    )

    stats = collector.get_current_stats()
    assert stats["total_earnings_sol"] == 1.5
    assert stats["pending_earnings_sol"] == 0.0
    assert collector.get_earnings_summary()["transaction_count"] == 1


@pytest.mark.asyncio
async def test_operator_earnings_endpoints_reflect_confirmation(operator):
    from datetime import datetime, timezone

    from core.nodes.api.collectors.stats_collector import EarningsRecord

    client, api, _, headers, _ = operator
    await api.stats_collector.record_earning(
        EarningsRecord(
            timestamp=datetime.now(timezone.utc),
            amount_sol=0.25,
            transaction_signature="sig-ops",
            status="pending",
        )
    )
    await api.stats_collector.confirm_pending_earning("sig-ops", 0.25)

    stats = client.get("/api/v1/node/stats", headers=headers)
    assert stats.status_code == 200
    assert stats.json()["total_earnings_sol"] == 0.25
    assert stats.json()["pending_earnings_sol"] == 0.0
    assert stats.json()["last_payment_received"]

    summary = client.get("/api/v1/node/stats/earnings/summary", headers=headers).json()
    assert summary["total_earned"] == 0.25
    assert summary["pending"] == 0.0
    assert summary["transaction_count"] == 1

    history = client.get("/api/v1/node/stats/earnings", headers=headers).json()
    assert history["earnings"][0]["status"] == "confirmed"
    assert history["earnings"][0]["transaction_signature"] == "sig-ops"
