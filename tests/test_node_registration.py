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

from core.models.schemas import HardwareSpecs, NodeCapabilities, NodeType, TrainingRound
from core.nodes.api.endpoints.info import get_node_info_endpoint
from core.nodes.api.endpoints.training import get_training_endpoints
from core.registry.node_registry import NodeRegistry

HARDWARE = dict(cpu_cores=4, ram_gb=8, storage_gb=512, network_speed_mbps=100)


@pytest.fixture(params=["inference", "proxy", "training"])
def node(request, monkeypatch):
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
        / request.param
        / "node.py"
    )
    spec = importlib.util.spec_from_file_location(
        f"_registration_{request.param}", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    api = SimpleNamespace(
        mount_to_app=Mock(),
        emit_event=AsyncMock(),
        event_emitter=SimpleNamespace(emit_gateway_status=AsyncMock()),
    )
    monkeypatch.setattr(module, "NodeAPIRouter", Mock(return_value=api))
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
