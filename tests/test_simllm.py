"""Offline gateway -> registered proxy -> seeded simllm provider."""

import asyncio
import shutil
import socket
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
import uvicorn

from core.gateway import server
from core.nodes.proxy.node import ProxyNode
from core.payments.pricing import quote
from core.registry.node_registry import NodeRegistry


@pytest.fixture(scope="module")
def simllm(tmp_path_factory):
    binary = shutil.which("simllm")
    if not binary:
        pytest.skip("install simllm to exercise synthetic providers")

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        address = f"127.0.0.1:{sock.getsockname()[1]}"
    config = Path(__file__).parent / "fixtures" / "simllm.yaml"
    with subprocess.Popen(
        [binary, "serve", "--config", str(config), "--listen", address],
        cwd=tmp_path_factory.mktemp("simllm"),
    ) as process:
        try:
            with httpx.Client(trust_env=False, timeout=1) as client:
                deadline = time.monotonic() + 15
                while process.poll() is None and time.monotonic() < deadline:
                    try:
                        if client.get(f"http://{address}/health").is_success:
                            yield f"http://{address}"
                            return
                    except httpx.TransportError:
                        pass
                    time.sleep(0.05)
                pytest.fail(f"simllm did not start (exit code {process.poll()})")
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()


@pytest_asyncio.fixture
async def gateway(simllm, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fake")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")
    monkeypatch.setattr(server, "node_registry", NodeRegistry())
    monkeypatch.setattr(server, "payment_client", AsyncMock())

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        proxy = ProxyNode(
            "proxy",
            "node-wallet",
            "http://gateway",
            *sock.getsockname(),
            openai_endpoint=f"{simllm}/v1/chat/completions",
            anthropic_endpoint=f"{simllm}/v1/messages",
        )
        proxy.is_ready = True
        node = uvicorn.Server(uvicorn.Config(proxy.app, lifespan="off", ws="none"))
        task = asyncio.create_task(node.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not node.started:
                    if task.done():
                        await task
                        pytest.fail("proxy stopped during startup")
                    await asyncio.sleep(0.01)

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app), base_url="http://gateway"
            ) as client:
                caps = await proxy.get_node_capabilities()
                registered = await client.post(
                    "/nodes/register", json=caps.model_dump(mode="json")
                )
                assert registered.status_code == 200, registered.text
                yield client, proxy, server.payment_client.process_payment
        finally:
            node.should_exit = True
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["openai-gpt-4", "anthropic-claude"])
@pytest.mark.parametrize(
    "profile,stream,status",
    [
        ("fast", False, 200),
        ("fast", True, 200),
        ("limited", False, 429),
        ("failed", False, 502),
        ("slow", True, 504),
        ("aborted", True, 502),
    ],
)
async def test_simllm_inference(gateway, model, profile, stream, status):
    client, proxy, charge = gateway
    proxy.api_configs[model]["model"] = profile
    proxy.stream_upstream = stream
    if profile == "slow":
        proxy.upstream_timeout = 0.5

    response = await client.post(
        "/inference",
        json={"model": model, "prompt": "Hello", "wallet_address": "caller"},
    )
    assert response.status_code == status, response.text
    body = response.json()
    if status == 200:
        assert body["response"].strip()
        assert body["model"] == model
        assert body["node_id"] == proxy.node_id
        assert body["tokens_generated"] == 8
        charge.assert_awaited_once_with(
            from_wallet="caller",
            to_wallet=proxy.wallet_address,
            # The gateway prepays the ceiling for the default max_tokens (100).
            amount=quote((await proxy.get_node_capabilities()).pricing, 100),
            metadata={"request_id": body["request_id"]},
        )
    else:
        assert body["detail"]
        assert proxy.stats["errors"] == 1
        assert proxy.stats["requests_served"] == 0
        # The gateway charges before forwarding (core/gateway/serving.py), so a
        # failed upstream call is still charged once. Not charging failed requests
        # needs the payment-timing decision in discussions/1.
        charge.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.xfail(
    strict=True,
    reason="charge-before-forward: no-charge-on-failure waits on discussions/1",
)
async def test_simllm_failed_request_not_charged(gateway):
    client, proxy, charge = gateway
    proxy.api_configs["openai-gpt-4"]["model"] = "failed"

    response = await client.post(
        "/inference",
        json={"model": "openai-gpt-4", "prompt": "Hello", "wallet_address": "caller"},
    )
    assert response.status_code == 502
    charge.assert_not_called()
