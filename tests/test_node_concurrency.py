"""Offline concurrency tests for inference nodes (issue #27).

A stub model sleeps like a real generation so we can prove that /health stays
responsive while the node is busy, and that requests past
max_concurrent_requests are rejected with 503 + Retry-After.
"""

import asyncio
import contextlib
import importlib.util
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]


class _FakeInputs:
    """Minimal tensor stand-in: input_ids[0] for node.py, size(1) for enhanced_node.py."""

    def __init__(self, token_ids):
        self.input_ids = [list(token_ids)]

    def to(self, device):
        return self

    def size(self, dim):
        if dim == 1:
            return len(self.input_ids[0])
        return len(self.input_ids)


class _FakeTokenizer:
    eos_token = "</s>"
    eos_token_id = 2
    pad_token = None

    def __init__(self, reply="stub reply"):
        self.prompt = ""
        self.reply = reply

    def __call__(self, prompt, **kwargs):
        self.prompt = prompt
        return _FakeInputs([1, 2, 3])

    def encode(self, prompt, return_tensors=None):
        self.prompt = prompt
        return _FakeInputs([1, 2, 3])

    def decode(self, tokens, skip_special_tokens=True):
        return f"{self.prompt} {self.reply}"


class _StubModel:
    """Model whose generate() blocks a worker thread like real inference."""

    def __init__(self, delay=0.0, started=None, output_tokens=(1, 2, 3, 4, 5)):
        self.delay = delay
        self.started = started
        self.output_tokens = list(output_tokens)
        self.calls = []
        self.thread_ids = []

    def generate(self, input_ids, **kwargs):
        self.calls.append({"input_ids": input_ids, **kwargs})
        self.thread_ids.append(threading.get_ident())
        if self.started is not None:
            self.started.set()
        time.sleep(self.delay)
        return [list(self.output_tokens)]

    def to(self, device):
        return self

    def eval(self):
        return None


def _install_ml_stubs(monkeypatch):
    torch = ModuleType("torch")
    torch.cuda = SimpleNamespace(is_available=lambda: False)
    torch.no_grad = contextlib.nullcontext

    transformers = ModuleType("transformers")
    transformers.AutoTokenizer = SimpleNamespace(
        from_pretrained=Mock(side_effect=AssertionError("model loading is forbidden"))
    )
    transformers.AutoModelForCausalLM = SimpleNamespace(
        from_pretrained=Mock(side_effect=AssertionError("model loading is forbidden"))
    )

    api = ModuleType("core.nodes.api")
    api.NodeAPIRouter = Mock()

    for name, module in {
        "torch": torch,
        "transformers": transformers,
        "core.nodes.api": api,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)


def _load_module(monkeypatch, relative_path, name):
    _install_ml_stubs(monkeypatch)
    spec = importlib.util.spec_from_file_location(name, ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_inference_node(monkeypatch, **kwargs):
    module = _load_module(
        monkeypatch, "core/nodes/inference/node.py", "_concurrency_inference"
    )
    api = SimpleNamespace(
        mount_to_app=Mock(),
        record_request=AsyncMock(),
        record_earning=AsyncMock(),
        event_emitter=SimpleNamespace(emit_gateway_status=AsyncMock()),
    )
    monkeypatch.setattr(module, "NodeAPIRouter", Mock(return_value=api))
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    monkeypatch.delenv("ADVERTISE_HOST", raising=False)
    node = module.InferenceNode(
        node_id="node-27",
        wallet_address="node-wallet",
        gateway_url="http://gateway.invalid",
        model_name="stub-model",
        **kwargs,
    )
    node.tokenizer = _FakeTokenizer()
    node.model = _StubModel()
    node.is_ready = True
    return module, node, api


def _payload(prompt="hello", request_id="req-1", max_tokens=50):
    return {
        "request_id": request_id,
        "model": "stub-model",
        "prompt": prompt,
        "max_tokens": max_tokens,
        "temperature": 0.7,
        "top_p": 0.9,
        "wallet_address": "user-wallet",
    }


async def _wait_for(event, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not event.is_set():
        if time.monotonic() > deadline:
            raise AssertionError("backend never started")
        await asyncio.sleep(0.01)


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://node.test"
    )


@pytest.mark.asyncio
async def test_health_answers_while_inference_is_running(monkeypatch):
    _, node, _ = _make_inference_node(monkeypatch)
    started = threading.Event()
    node.model = _StubModel(delay=2.0, started=started)

    async with _client(node.app) as client:
        generation = asyncio.create_task(
            client.post("/inference", json=_payload())
        )
        await _wait_for(started)

        health_started = time.perf_counter()
        health = await client.get("/health")
        health_elapsed = time.perf_counter() - health_started

        assert health.status_code == 200
        assert health.json()["status"] == "healthy"
        assert health_elapsed < 0.2
        assert not generation.done()

        response = await asyncio.wait_for(generation, timeout=5)

    assert response.status_code == 200
    assert response.json()["response"] == "stub reply"


@pytest.mark.asyncio
async def test_second_concurrent_request_gets_503_with_retry_after(monkeypatch):
    _, node, api = _make_inference_node(monkeypatch)
    started = threading.Event()
    node.model = _StubModel(delay=0.5, started=started)

    async with _client(node.app) as client:
        first = asyncio.create_task(
            client.post("/inference", json=_payload("first", "req-1"))
        )
        await _wait_for(started)

        second = await client.post(
            "/inference", json=_payload("second", "req-2")
        )
        assert second.status_code == 503
        assert second.headers["retry-after"] == "1"
        assert second.json()["detail"]

        first_response = await asyncio.wait_for(first, timeout=5)
        assert first_response.status_code == 200

        # The slot is released once the first request finishes.
        node.model = _StubModel(delay=0.0)
        third = await client.post("/inference", json=_payload("third", "req-3"))
        assert third.status_code == 200

    assert node.stats["requests_served"] == 2
    assert node.stats["errors"] == 0
    assert api.record_request.await_count == 2


@pytest.mark.asyncio
async def test_single_request_behaviour_unchanged(monkeypatch):
    _, node, api = _make_inference_node(monkeypatch)
    node.model = _StubModel(delay=0.0)

    async with _client(node.app) as client:
        response = await client.post(
            "/inference", json=_payload(prompt="hello", max_tokens=250)
        )

    assert response.status_code == 200
    body = response.json()
    assert body["request_id"] == "req-1"
    assert body["model"] == "stub-model"
    assert body["response"] == "stub reply"
    assert body["tokens_generated"] == 2
    assert body["cost_sol"] == pytest.approx(0.001 + 2 * 0.0001)
    assert body["processing_time"] > 0
    assert node.stats["requests_served"] == 1
    assert node.stats["errors"] == 0
    assert api.record_request.await_args.kwargs["success"] is True

    call = node.model.calls[0]
    assert call["input_ids"] == [[1, 2, 3]]
    assert call["max_new_tokens"] == 100  # still capped at 100
    assert call["temperature"] == 0.7
    assert call["top_p"] == 0.9
    assert call["do_sample"] is True
    assert call["pad_token_id"] == _FakeTokenizer.eos_token_id
    # The model ran in a worker thread, not on the event loop thread.
    assert node.model.thread_ids[0] != threading.get_ident()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cap, requested, expected",
    [
        (250, 250, 250),
        (300, 150, 150),
        (300, 400, 300),
    ],
)
async def test_inference_token_cap_is_configurable(monkeypatch, cap, requested, expected):
    _, node, _ = _make_inference_node(monkeypatch, max_inference_tokens=cap)
    node.model = _StubModel(delay=0.0)

    async with _client(node.app) as client:
        response = await client.post("/inference", json=_payload(max_tokens=requested))

    assert response.status_code == 200
    assert node.model.calls[0]["max_new_tokens"] == expected


def test_node_config_token_cap_defaults_and_reads_env(monkeypatch):
    from core.config.settings import NodeConfig

    monkeypatch.setenv("NODE_ID", "node-86")
    monkeypatch.setenv("WALLET_ADDRESS", "node-wallet")
    monkeypatch.setenv("NODE_TYPE", "inference")
    monkeypatch.delenv("MAX_INFERENCE_TOKENS", raising=False)
    assert NodeConfig().max_inference_tokens == 100

    monkeypatch.setenv("MAX_INFERENCE_TOKENS", "300")
    assert NodeConfig().max_inference_tokens == 300


@pytest.mark.asyncio
async def test_health_answers_while_model_loads(monkeypatch):
    module, node, _ = _make_inference_node(monkeypatch)
    loading = threading.Event()
    release = threading.Event()
    threads = []

    def load_tokenizer(name):
        threads.append(threading.get_ident())
        loading.set()
        assert release.wait(timeout=5)
        return _FakeTokenizer()

    def load_model(name):
        threads.append(threading.get_ident())
        return _StubModel()

    monkeypatch.setattr(
        module,
        "AutoTokenizer",
        SimpleNamespace(from_pretrained=load_tokenizer),
    )
    monkeypatch.setattr(
        module,
        "AutoModelForCausalLM",
        SimpleNamespace(from_pretrained=load_model),
    )
    node.is_ready = False

    async with _client(node.app) as client:
        initialization = asyncio.create_task(node.initialize())
        await _wait_for(loading)

        health_started = time.perf_counter()
        health = await client.get("/health")
        health_elapsed = time.perf_counter() - health_started

        assert health.status_code == 200
        assert health.json()["status"] == "loading"
        assert health_elapsed < 0.2
        assert not initialization.done()

        release.set()
        await asyncio.wait_for(initialization, timeout=5)

    assert node.is_ready
    assert node.tokenizer is not None
    assert node.model is not None
    assert threads
    assert all(ident != threading.get_ident() for ident in threads)


@pytest.mark.asyncio
async def test_enhanced_node_llama_cpp_keeps_health_and_caps_concurrency(monkeypatch):
    module = _load_module(
        monkeypatch,
        "core/nodes/inference/enhanced_node.py",
        "_concurrency_enhanced",
    )
    node = module.EnhancedInferenceNode(
        node_id="node-27",
        wallet_address="node-wallet",
        gateway_url="http://gateway.invalid",
        backend=module.ModelBackend.LLAMA_CPP,
        model_name="stub-model",
        model_path="stub.gguf",
    )
    node.is_ready = True
    started = threading.Event()
    calls = []

    def llama_model(prompt, **kwargs):
        calls.append({"prompt": prompt, "thread": threading.get_ident(), **kwargs})
        started.set()
        time.sleep(0.5)
        return {"choices": [{"text": "stub reply"}]}

    node.llama_model = llama_model

    async with _client(node.app) as client:
        first = asyncio.create_task(
            client.post("/inference", json=_payload("first", "req-1"))
        )
        await _wait_for(started)

        health_started = time.perf_counter()
        health = await client.get("/health")
        health_elapsed = time.perf_counter() - health_started
        assert health.status_code == 200
        assert health.json()["status"] == "healthy"
        assert health_elapsed < 0.2

        second = await client.post("/inference", json=_payload("second", "req-2"))
        assert second.status_code == 503
        assert second.headers["retry-after"] == "1"

        first_response = await asyncio.wait_for(first, timeout=5)

    assert first_response.status_code == 200
    assert first_response.json()["response"] == "stub reply"
    assert len(calls) == 1
    assert calls[0]["prompt"] == "first"
    assert calls[0]["max_tokens"] == 50
    assert calls[0]["temperature"] == 0.7
    assert calls[0]["echo"] is False
    assert calls[0]["thread"] != threading.get_ident()
    assert node.requests_served == 1
    assert node.errors == 0
