"""Offline node registration tests; ML imports and hardware discovery are isolated."""

import asyncio
import importlib.util
import json
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from core.models.schemas import (
    HardwareSpecs,
    NodeCapabilities,
    NodeStatus,
    NodeType,
    TrainingRound,
)
from core.nodes.api.endpoints.info import get_node_info_endpoint
from core.nodes.api.endpoints.training import get_training_endpoints
from core.registry.node_registry import NodeRegistry

HARDWARE = dict(cpu_cores=4, ram_gb=8, storage_gb=512, network_speed_mbps=100)


def _load_node_module(monkeypatch, kind):
    # Load actual node source under a private name, without caching fake ML
    # dependencies in production modules or masking other tests' imports.
    torch = ModuleType("torch")
    torch.cuda = SimpleNamespace(is_available=lambda: False)
    torch.nn = ModuleType("torch.nn")
    transformers = ModuleType("transformers")
    transformers.AutoTokenizer = Mock()
    transformers.AutoModelForCausalLM = Mock()
    for loader in (transformers.AutoTokenizer, transformers.AutoModelForCausalLM):
        loader.from_pretrained.side_effect = AssertionError(
            "Model loading is forbidden"
        )
    federation = ModuleType("core.training.federated_learning")
    federation.fl_manager = Mock()
    federation.FederatedUpdate = object
    hardware = ModuleType("core.utils.hardware_detection")
    hardware.HardwareDetector = SimpleNamespace(
        get_hardware_specs_for_node=Mock(return_value=HARDWARE.copy())
    )
    for name, module in {
        "torch": torch,
        "torch.nn": torch.nn,
        "transformers": transformers,
        "core.training.federated_learning": federation,
        "core.utils.hardware_detection": hardware,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(
        shutil, "disk_usage", Mock(return_value=SimpleNamespace(total=50 * 1024**3))
    )
    path = (
        Path(__file__).resolve().parents[1]
        / "core"
        / "nodes"
        / kind
        / "node.py"
    )
    spec = importlib.util.spec_from_file_location(f"_registration_{kind}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    api = SimpleNamespace(
        mount_to_app=Mock(),
        start=AsyncMock(),
        stop=AsyncMock(),
        emit_event=AsyncMock(),
        event_emitter=SimpleNamespace(emit_gateway_status=AsyncMock()),
    )
    monkeypatch.setattr(module, "NodeAPIRouter", Mock(return_value=api))
    return module


@pytest.fixture(params=["inference", "proxy", "training"])
def node(request, monkeypatch):
    module = _load_node_module(monkeypatch, request.param)
    cls = getattr(module, f"{request.param.title()}Node")
    instance = cls(
        node_id="node-18",
        wallet_address="node-wallet",
        gateway_url="http://gateway.invalid",
    )
    if request.param == "proxy":
        instance.available_models = list(instance.api_configs)
    instance.is_ready = True
    return instance


@pytest.fixture
def inference_module(monkeypatch):
    return _load_node_module(monkeypatch, "inference")


def test_node_lifespan_starts_and_stops_api(node):
    with TestClient(node.app):
        node.node_api.start.assert_awaited_once()
        assert node.node_api.stop.await_count == 0
    node.node_api.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_capabilities_json_round_trip(node):
    caps = await node.get_node_capabilities()
    # Include optional placement/training metadata and a non-UTC timezone.
    now = datetime(2026, 12, 20, 12, tzinfo=timezone(timedelta(hours=4)))
    caps.registered_at = now
    caps.last_seen = now
    caps.geographical_location = "Armenia"
    caps.training_capabilities = {"nested": {"optional": None}, "when": now}
    payload = json.loads(json.dumps(caps.model_dump(mode="json")))
    restored = NodeCapabilities.model_validate(payload)
    assert restored.registered_at == caps.registered_at
    assert restored.last_seen == caps.last_seen
    assert payload["registered_at"] == "2026-12-20T12:00:00+04:00"
    assert payload["node_type"] == caps.node_type.value
    assert payload["hardware"] == caps.hardware.model_dump()
    assert payload["pricing"] == caps.pricing.model_dump()
    assert payload["network_provider"] is None
    assert payload["geographical_location"] == "Armenia"
    assert payload["training_capabilities"] == {
        "nested": {"optional": None},
        "when": "2026-12-20T12:00:00+04:00",
    }
    assert set(payload) == set(NodeCapabilities.model_fields)
    assert payload["supported_models"] == caps.supported_models
    assert payload["hardware"]["storage_gb"] == (
        50 if caps.node_type == NodeType.PROXY else 512
    )


@pytest.fixture
def transport(monkeypatch):
    """Enforce aiohttp's JSON serialization at the HTTP boundary, without sockets."""
    state = SimpleNamespace(
        status=200, error=None, payload=None, url=None, closed=False, released=False
    )

    class Response:
        async def __aenter__(self):
            if state.error:
                raise state.error
            return SimpleNamespace(status=state.status)

        async def __aexit__(self, *args):
            state.released = True

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            state.closed = True

        def post(self, url, **kwargs):
            # This is deliberately real serialization, not a model_dump mock.
            state.payload = json.loads(json.dumps(kwargs["json"]))
            state.url = url
            return Response()

    monkeypatch.setattr("aiohttp.ClientSession", Session)
    return state


@pytest.mark.asyncio
async def test_register_with_gateway(node, transport):
    await node.register_with_gateway()
    assert node.gateway_connected
    assert transport.url == "http://gateway.invalid/nodes/register"
    caps = NodeCapabilities.model_validate(transport.payload)
    assert caps.node_id == node.node_id
    assert caps.wallet_address == node.wallet_address
    assert caps.node_type == node.node_type
    assert transport.payload["status"] == "online"
    assert transport.payload["hardware"]["storage_gb"] == (
        50 if node.node_type == NodeType.PROXY else 512
    )
    assert transport.closed and transport.released
    if node.node_type == NodeType.INFERENCE:
        assert node.registered_with_gateway
        node.node_api.event_emitter.emit_gateway_status.assert_awaited_once_with(True)
    else:
        assert (
            node.node_api.emit_event.await_args.kwargs["event_type"]
            == "gateway_connected"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["http", "connection", "timeout"])
async def test_register_failure(node, transport, failure, caplog):
    import aiohttp

    transport.status = 503
    if failure == "connection":
        transport.error = aiohttp.ClientConnectionError("offline failure")
    elif failure == "timeout":
        transport.error = asyncio.TimeoutError("offline timeout")
    node.gateway_connected = True
    await node.register_with_gateway()
    assert not node.gateway_connected
    assert transport.url == "http://gateway.invalid/nodes/register"
    assert transport.closed
    assert "failed" in caplog.text.lower()


def _make_inference(module, monkeypatch, **kwargs):
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    monkeypatch.delenv("ADVERTISE_HOST", raising=False)
    for key, value in kwargs.pop("env", {}).items():
        monkeypatch.setenv(key, value)
    kwargs.setdefault("node_id", "node-66")
    kwargs.setdefault("wallet_address", "node-wallet")
    kwargs.setdefault("gateway_url", "http://gateway.invalid")
    node = module.InferenceNode(**kwargs)
    node.is_ready = True
    return node


@pytest.mark.asyncio
async def test_inference_endpoint_defaults_to_reachable_address(inference_module, monkeypatch):
    node = _make_inference(inference_module, monkeypatch)
    assert node.host == "0.0.0.0"
    caps = await node.get_node_capabilities()
    assert caps.endpoint_url == f"http://127.0.0.1:{node.port}"


@pytest.mark.parametrize(
    "kwargs,expected",
    [
        ({}, "http://127.0.0.1:8100"),
        ({"host": "10.0.0.5"}, "http://10.0.0.5:8100"),
        ({"port": 9000}, "http://127.0.0.1:9000"),
        ({"public_url": "https://node.example.com/"}, "https://node.example.com"),
        ({"advertise_host": "node.internal"}, "http://node.internal:8100"),
        ({"env": {"PUBLIC_URL": "https://env.example.com/"}}, "https://env.example.com"),
        ({"env": {"ADVERTISE_HOST": "env.internal"}}, "http://env.internal:8100"),
        (
            {"advertise_host": "node.internal", "env": {"PUBLIC_URL": "https://env.example.com"}},
            "https://env.example.com",
        ),
    ],
)
def test_inference_advertised_endpoint(inference_module, monkeypatch, kwargs, expected):
    instance = _make_inference(inference_module, monkeypatch, **kwargs)
    assert instance.endpoint_url == expected


@pytest.mark.parametrize(
    "kwargs,match",
    [
        ({"public_url": "ftp://node.example.com"}, "public_url"),
        ({"public_url": "node.example.com"}, "public_url"),
        ({"advertise_host": "0.0.0.0"}, "advertise_host"),
        ({"env": {"ADVERTISE_HOST": "::"}}, "advertise_host"),
    ],
)
def test_inference_rejects_unreachable_advertised_address(
    inference_module, monkeypatch, kwargs, match
):
    with pytest.raises(ValueError, match=match):
        _make_inference(inference_module, monkeypatch, **kwargs)


@pytest.mark.asyncio
async def test_initialize_does_not_register(inference_module, monkeypatch):
    node = _make_inference(inference_module, monkeypatch)
    tokenizer = SimpleNamespace(pad_token=None, eos_token="</s>")
    model = SimpleNamespace(eval=Mock())
    model.to = Mock(return_value=model)
    monkeypatch.setattr(
        inference_module,
        "AutoTokenizer",
        SimpleNamespace(from_pretrained=Mock(return_value=tokenizer)),
    )
    monkeypatch.setattr(
        inference_module,
        "AutoModelForCausalLM",
        SimpleNamespace(from_pretrained=Mock(return_value=model)),
    )
    node.is_ready = False
    register = AsyncMock()
    monkeypatch.setattr(node, "register_with_gateway", register)

    await node.initialize()

    assert node.is_ready
    register.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_registers_only_after_server_is_listening(inference_module, monkeypatch):
    node = _make_inference(inference_module, monkeypatch)
    events = []
    servers = []

    class FakeServer:
        def __init__(self, config):
            self.config = config
            self.started = False
            self.should_exit = False
            servers.append(self)

        async def serve(self):
            events.append("listening")
            await asyncio.sleep(0)
            self.started = True
            while not self.should_exit:
                await asyncio.sleep(0.01)

    async def fake_register():
        events.append(("register", servers[0].started))

    monkeypatch.setattr(inference_module.uvicorn, "Server", FakeServer)
    monkeypatch.setattr(node, "register_with_gateway", fake_register)

    task = asyncio.create_task(node.run())
    for _ in range(200):
        if any(isinstance(event, tuple) for event in events):
            break
        await asyncio.sleep(0.01)

    assert events == ["listening", ("register", True)]
    servers[0].should_exit = True
    await asyncio.wait_for(task, timeout=2)


@pytest.mark.asyncio
async def test_run_surfaces_startup_failure_without_registering(
    inference_module, monkeypatch
):
    node = _make_inference(inference_module, monkeypatch)

    class FailingServer:
        def __init__(self, config):
            self.started = False
            self.should_exit = False

        async def serve(self):
            raise RuntimeError("address already in use")

    register = AsyncMock()
    monkeypatch.setattr(inference_module.uvicorn, "Server", FailingServer)
    monkeypatch.setattr(node, "register_with_gateway", register)

    with pytest.raises(RuntimeError, match="address already in use"):
        await node.run()
    register.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["http://0.0.0.0:8100", "http://[::]:8100"])
async def test_register_rejects_wildcard_endpoint(endpoint, monkeypatch):
    registry = NodeRegistry()
    session = Mock(side_effect=AssertionError("must not probe a wildcard address"))
    monkeypatch.setattr("aiohttp.ClientSession", session)
    caps = NodeCapabilities(
        node_type=NodeType.INFERENCE,
        wallet_address="wallet",
        endpoint_url=endpoint,
        supported_models=["model"],
        hardware=HARDWARE,
        pricing=dict(per_request=0.001, per_token=0.0001),
    )

    with pytest.raises(ValueError, match="wildcard"):
        await registry.register_node(caps)

    assert registry.nodes == {}
    session.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["node.invalid:8100", "ftp://node.invalid"])
async def test_register_rejects_non_http_endpoint(endpoint, monkeypatch):
    registry = NodeRegistry()
    session = Mock(side_effect=AssertionError("must not probe an invalid URL"))
    monkeypatch.setattr("aiohttp.ClientSession", session)
    caps = NodeCapabilities(
        node_type=NodeType.INFERENCE,
        wallet_address="wallet",
        endpoint_url=endpoint,
        supported_models=["model"],
        hardware=HARDWARE,
        pricing=dict(per_request=0.001, per_token=0.0001),
    )

    with pytest.raises(ValueError, match="http"):
        await registry.register_node(caps)

    assert registry.nodes == {}
    session.assert_not_called()


@pytest.mark.parametrize("node_type", list(NodeType))
@pytest.mark.parametrize("storage", [0, 1, 50, 99, 100])
def test_capabilities_storage_validation(node_type, storage):
    data = dict(
        node_type=node_type,
        wallet_address="wallet",
        endpoint_url="http://node.invalid",
        supported_models=["model"],
        hardware={**HARDWARE, "storage_gb": storage},
        pricing=dict(per_request=0.001, per_token=0.0001),
    )
    minimum = 1 if node_type == NodeType.PROXY else 100
    if storage < minimum:
        with pytest.raises(ValidationError):
            NodeCapabilities.model_validate(data)
    else:
        caps = NodeCapabilities.model_validate(data)
        assert NodeCapabilities.model_validate(caps.model_dump(mode="json")) == caps


@pytest.mark.parametrize(
    "field,value",
    [("storage_gb", -1), ("cpu_cores", 0), ("ram_gb", 3), ("network_speed_mbps", 9)],
)
def test_invalid_hardware(field, value):
    with pytest.raises(ValidationError):
        HardwareSpecs(**{**HARDWARE, field: value})


@pytest.mark.asyncio
@pytest.mark.parametrize("node", ["proxy"], indirect=True)
@pytest.mark.parametrize("capacity", [2, 50, 250])
async def test_proxy_reports_measured_storage(node, monkeypatch, capacity):
    usage = Mock(return_value=SimpleNamespace(total=capacity * 1024**3 + 100))
    monkeypatch.setattr(shutil, "disk_usage", usage)
    caps = await node.get_node_capabilities()
    assert caps.hardware.storage_gb == capacity
    usage.assert_called_once_with(str(Path.cwd()))


@pytest.mark.asyncio
@pytest.mark.parametrize("node", ["proxy"], indirect=True)
async def test_proxy_storage_discovery_failure(node, monkeypatch, caplog):
    monkeypatch.setattr(
        shutil, "disk_usage", Mock(side_effect=OSError("disk unavailable"))
    )
    with pytest.raises(OSError, match="disk unavailable"):
        await node.get_node_capabilities()
    await node.register_with_gateway()
    assert not node.gateway_connected
    assert "Failed to register with gateway" in caplog.text


@pytest.mark.asyncio
async def test_capabilities_registry_compatibility(node, monkeypatch):
    registry = NodeRegistry()
    monkeypatch.setattr(
        registry, "_validate_node_endpoint", AsyncMock(return_value=True)
    )
    caps = NodeCapabilities.model_validate(
        (await node.get_node_capabilities()).model_dump(mode="json")
    )
    assert await registry.register_node(caps) == node.node_id
    selected = await registry.find_best_node(caps.supported_models[0], caps.node_type)
    assert selected.capabilities == caps
    assert selected.pricing == caps.pricing


@pytest.mark.asyncio
async def test_capabilities_info_endpoint(node):
    app = FastAPI()
    app.include_router(get_node_info_endpoint(node))
    with TestClient(app) as client:
        response = client.get("/capabilities")
    assert response.status_code == 200
    caps = NodeCapabilities.model_validate(response.json())
    assert caps.node_type == node.node_type
    assert caps.hardware.storage_gb == (50 if node.node_type == NodeType.PROXY else 512)


@pytest.mark.asyncio
async def test_capabilities_before_initialization(node):
    node.is_ready = False
    if node.node_type == NodeType.PROXY:
        node.available_models = []
    caps = await node.get_node_capabilities()
    assert caps.status.value == "offline"
    assert caps.supported_models


def test_fallback_pricing_serialization():
    from core.models.schemas import PricingConfig

    pricing = PricingConfig(per_request=0.1, per_token=0.01)
    app = FastAPI()
    app.include_router(get_node_info_endpoint(SimpleNamespace(pricing_config=pricing)))
    with TestClient(app) as client:
        assert client.get("/capabilities").json()["pricing"] == pricing.model_dump(
            mode="json"
        )


def test_configuration_export():
    from core.config.production_settings import ConfigManager, ProductionSettings

    manager = ConfigManager()
    manager.settings = ProductionSettings(
        _env_file=None, secret_key="test-only", api_keys=["test-only"]
    )
    exported = json.loads(manager.export_config("json"))
    assert exported["environment"] == "development"
    assert exported["secret_key"] == exported["api_keys"] == "[REDACTED]"
    assert (
        json.loads(manager.export_config("json", include_secrets=True))["secret_key"]
        == "test-only"
    )


def test_training_history_serialization():
    training_round = TrainingRound(
        round_id="round-18",
        model="model",
        participating_nodes=["node-18"],
        start_time=datetime(2026, 12, 20, tzinfo=timezone.utc),
        duration_minutes=1,
        reward_per_node=0.01,
    )
    app = FastAPI()
    app.include_router(
        get_training_endpoints(
            SimpleNamespace(
                training_history=[training_round, {"round_id": "dict-round"}]
            )
        )
    )
    with TestClient(app) as client:
        data = client.get("/training/rounds").json()
    assert data["rounds"] == [
        training_round.model_dump(mode="json"),
        {"round_id": "dict-round"},
    ]
    assert data["count"] == data["total"] == 2


# --- Health checks racing with registration changes (#79) ---


async def _wait_until(predicate, timeout=5):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out waiting for condition")
        await asyncio.sleep(0)


class _BlockingResponse:
    """Fake aiohttp response that completes only when the test releases it."""

    def __init__(self, release, status=200, error=None):
        self.release = release
        self.status = status
        self.error = error
        self.started = asyncio.Event()

    async def __aenter__(self):
        self.started.set()
        await self.release.wait()
        if self.error:
            raise self.error
        return self

    async def __aexit__(self, *args):
        return None


class _BlockingSession:
    """Fake aiohttp.ClientSession shared by every check started in a test."""

    def __init__(self, status=200, error=None):
        self.status = status
        self.error = error
        self.release = asyncio.Event()
        self.responses = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    def get(self, url, timeout=None):
        response = _BlockingResponse(self.release, self.status, self.error)
        self.responses.append(response)
        return response


async def _register_node(registry, monkeypatch, node_id="node-79"):
    monkeypatch.setattr(registry, "_validate_node_endpoint", AsyncMock(return_value=True))
    caps = NodeCapabilities(
        node_id=node_id,
        node_type=NodeType.INFERENCE,
        wallet_address="wallet",
        endpoint_url="http://node.invalid",
        supported_models=["model"],
        hardware=HARDWARE,
        pricing=dict(per_request=0.001, per_token=0.0001),
    )
    await registry.register_node(caps)
    return caps


@pytest.mark.asyncio
async def test_health_check_dropped_after_unregister(monkeypatch):
    registry = NodeRegistry()
    caps = await _register_node(registry, monkeypatch)
    session = _BlockingSession(status=200)
    monkeypatch.setattr("aiohttp.ClientSession", lambda: session)

    check = asyncio.create_task(registry._check_node_health(caps.node_id, caps))
    await _wait_until(lambda: bool(session.responses))
    await registry.unregister_node(caps.node_id)
    session.release.set()
    await check  # must complete without raising

    assert caps.node_id not in registry.nodes
    assert caps.node_id not in registry.node_metrics


@pytest.mark.asyncio
async def test_stale_health_check_does_not_touch_replacement(monkeypatch):
    registry = NodeRegistry()
    old = await _register_node(registry, monkeypatch)
    session = _BlockingSession(status=200)
    monkeypatch.setattr("aiohttp.ClientSession", lambda: session)

    check = asyncio.create_task(registry._check_node_health(old.node_id, old))
    await _wait_until(lambda: bool(session.responses))

    replacement = await _register_node(registry, monkeypatch)
    replacement.status = NodeStatus.OFFLINE
    seen_before = replacement.last_seen
    session.release.set()
    await check

    assert registry.nodes[old.node_id] is replacement
    assert replacement.status == NodeStatus.OFFLINE
    assert replacement.last_seen == seen_before
    assert registry.node_metrics[old.node_id]["health_checks_passed"] == 0
    assert registry.node_metrics[old.node_id]["health_checks_failed"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_kwargs,expected_status,expected_counter",
    [
        ({"status": 200}, NodeStatus.ONLINE, "health_checks_passed"),
        ({"status": 503}, NodeStatus.OFFLINE, "health_checks_failed"),
        (
            {"error": "aiohttp.ClientConnectionError"},
            NodeStatus.OFFLINE,
            "health_checks_failed",
        ),
    ],
)
async def test_health_check_updates_unchanged_registration(
    monkeypatch, session_kwargs, expected_status, expected_counter
):
    import aiohttp

    registry = NodeRegistry()
    caps = await _register_node(registry, monkeypatch)
    if session_kwargs.get("error") == "aiohttp.ClientConnectionError":
        session_kwargs["error"] = aiohttp.ClientConnectionError("offline failure")
    session = _BlockingSession(**session_kwargs)
    monkeypatch.setattr("aiohttp.ClientSession", lambda: session)

    check = asyncio.create_task(registry._check_node_health(caps.node_id, caps))
    await _wait_until(lambda: bool(session.responses))
    session.release.set()
    await check

    other_counter = (
        "health_checks_failed"
        if expected_counter == "health_checks_passed"
        else "health_checks_passed"
    )
    metrics = registry.node_metrics[caps.node_id]
    assert caps.status == expected_status
    assert metrics[expected_counter] == 1
    assert metrics[other_counter] == 0


@pytest.mark.asyncio
async def test_health_check_batch_continues_when_registration_changes(monkeypatch):
    registry = NodeRegistry()
    await _register_node(registry, monkeypatch, node_id="node-a")
    caps_b = await _register_node(registry, monkeypatch, node_id="node-b")
    session = _BlockingSession(status=200)
    monkeypatch.setattr("aiohttp.ClientSession", lambda: session)

    batch = asyncio.create_task(registry._perform_health_checks())
    await _wait_until(lambda: len(session.responses) == 2)
    await registry.unregister_node("node-a")
    session.release.set()
    await batch  # must not raise

    assert "node-a" not in registry.nodes
    assert "node-a" not in registry.node_metrics
    assert caps_b.status == NodeStatus.ONLINE
    assert registry.node_metrics["node-b"]["health_checks_passed"] == 1


@pytest.mark.asyncio
async def test_network_average_response_time_uses_recorded_metrics(monkeypatch):
    registry = NodeRegistry()
    node_a = await _register_node(registry, monkeypatch, node_id="node-a")
    node_b = await _register_node(registry, monkeypatch, node_id="node-b")

    empty_stats = await registry.get_network_stats()
    assert empty_stats.average_response_time == 0.0

    await registry.update_node_metrics(node_a.node_id, 1, latency=1.0)
    await registry.update_node_metrics(node_a.node_id, 1, latency=1.0)
    await registry.update_node_metrics(node_b.node_id, 1, latency=4.0)

    stats = await registry.get_network_stats()
    assert node_a.total_requests_served == 0
    assert node_b.total_requests_served == 0
    assert stats.average_response_time == pytest.approx(2.0)
