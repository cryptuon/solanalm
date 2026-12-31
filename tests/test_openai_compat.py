"""
Tests for OpenAI-compatible API endpoints
"""

import pytest
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient

from core.gateway.server import app
from core.gateway.openai_compat import init_openai_compat_router
from core.models.schemas import (
    HardwareSpecs,
    InferenceResponse,
    NodeCapabilities,
    NodeType,
    PricingConfig,
)


@pytest.fixture
def mock_registry():
    """Mock node registry for testing"""
    registry = AsyncMock()

    # Mock available models
    mock_node = NodeCapabilities(
        node_id="test-node",
        node_type=NodeType.INFERENCE,
        wallet_address="test-wallet",
        endpoint_url="http://localhost:8100",
        hardware=HardwareSpecs(cpu_cores=4, ram_gb=8, storage_gb=100, network_speed_mbps=100),
        pricing=PricingConfig(per_request=0.001, per_token=0.0001),
        supported_models=["gpt-3.5-turbo", "test-model"]
    )

    registry.get_all_nodes.return_value = [mock_node]

    # Mock node finding
    mock_network_node = AsyncMock()
    mock_network_node.node_id = mock_node.node_id
    mock_network_node.pricing = mock_node.pricing
    mock_network_node.process_inference.return_value = InferenceResponse(
        request_id="test-request",
        model="test-model",
        response="Hello! How can I help you today?",
        tokens_generated=10,
        cost_sol=0.001,
        node_id="test-node",
        processing_time=0.5,
    )
    registry.find_best_node.return_value = mock_network_node

    return registry


@pytest.fixture
def mock_payment_client():
    """Mock payment client for testing"""
    return AsyncMock()


@pytest.fixture
def test_client(mock_registry, mock_payment_client):
    """Test client with mocked dependencies"""
    # Initialize the OpenAI compat router with mocks
    init_openai_compat_router(mock_registry, mock_payment_client)

    return TestClient(app)


@pytest.mark.parametrize(
    "path", ["/inference", "/v1/chat/completions", "/v1/completions"]
)
@pytest.mark.asyncio
async def test_shared_charging(path, mock_registry, offline_rpc, monkeypatch):
    from httpx import ASGITransport, AsyncClient
    from solders.pubkey import Pubkey

    from core.gateway import openai_compat, server, serving
    from core.payments.solana_client import SolanaPaymentClient

    payer = str(Pubkey.new_unique())
    node = mock_registry.find_best_node.return_value
    node.wallet_address = str(Pubkey.new_unique())

    # NetworkNode returns JSON. Check that payment has completed before forwarding.
    def reply(request):
        assert len(payment.payment_history) == 1
        return node.process_inference.return_value.model_dump(mode="json")

    node.process_inference.side_effect = reply
    payment = SolanaPaymentClient(simulate_payments=True)
    await payment.initialize()
    try:
        for module in (server, openai_compat):
            monkeypatch.setattr(module, "node_registry", mock_registry)
            monkeypatch.setattr(module, "payment_client", payment)

        body = {"model": "test-model", "prompt": "Hello"}
        if path == "/inference":
            body["wallet_address"] = payer
        elif path == "/v1/chat/completions":
            body = {
                "model": "test-model",
                "messages": [{"role": "user", "content": "Hello"}],
            }

        with patch.object(serving, "charge", wraps=serving.charge) as charge:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    path, json=body, headers={"Authorization": f"Bearer sk-{payer}"}
                )

            assert response.status_code == 200
            forwarded = node.process_inference.await_args.args[0]
            charge.assert_awaited_once()
            request, charged_node, charged_client = charge.await_args.args
            assert (charged_node, charged_client) == (node, payment)
            # The node receives the charged request plus the pricing snapshot.
            assert forwarded.request_id == request.request_id
            assert forwarded.pricing_snapshot == node.pricing
            (transaction,) = payment.payment_history.values()
            assert transaction.from_wallet == payer
            assert transaction.to_wallet == node.wallet_address
            assert transaction.amount_sol == pytest.approx(0.011)  # 0.001 + 0.0001 * 100
            mock_registry.update_node_metrics.assert_awaited_once_with(
                "test-node", request_count=1, success=True, latency=0.5
            )
    finally:
        await payment.close()


def test_chat_node_failure(test_client, mock_registry):
    node = mock_registry.find_best_node.return_value
    node.process_inference.side_effect = RuntimeError("internal node details")
    response = test_client.post(
        "/v1/chat/completions",
        json={"model": "test-model", "messages": [{"role": "user", "content": "Hi"}]},
    )

    assert response.status_code == 502
    assert "internal node details" not in response.text
    mock_registry.update_node_metrics.assert_awaited_once_with(
        "test-node", request_count=1, success=False
    )


class TestOpenAICompat:
    """Test OpenAI-compatible endpoints"""

    def test_list_models(self, test_client):
        """Test /v1/models endpoint"""
        response = test_client.get("/v1/models")

        assert response.status_code == 200
        data = response.json()

        assert data["object"] == "list"
        assert len(data["data"]) == 2
        assert any(model["id"] == "gpt-3.5-turbo" for model in data["data"])
        assert any(model["id"] == "test-model" for model in data["data"])

    def test_chat_completions(self, test_client):
        """Test /v1/chat/completions endpoint"""
        request_data = {
            "model": "gpt-3.5-turbo",
            "messages": [
                {"role": "user", "content": "Hello, how are you?"}
            ],
            "max_tokens": 50,
            "temperature": 0.7
        }

        response = test_client.post(
            "/v1/chat/completions",
            json=request_data,
            headers={"Authorization": "Bearer test-wallet-123"}
        )

        assert response.status_code == 200
        data = response.json()

        assert data["object"] == "chat.completion"
        assert data["model"] == "gpt-3.5-turbo"
        assert len(data["choices"]) == 1
        assert data["choices"][0]["message"]["role"] == "assistant"
        assert "usage" in data
        assert data["usage"]["completion_tokens"] == 10

    def test_chat_completions_no_auth(
        self, test_client, mock_payment_client, mock_registry
    ):
        from core.payments.exceptions import InvalidWalletAddressError

        mock_payment_client.process_payment.side_effect = InvalidWalletAddressError(
            "anonymous_wallet", "internal payment details"
        )
        response = test_client.post(
            "/v1/chat/completions",
            json={
                "model": "test-model",
                "messages": [{"role": "user", "content": "Hi"}],
            },
        )

        assert response.status_code == 400
        assert "internal payment details" not in response.text
        mock_registry.find_best_node.return_value.process_inference.assert_not_awaited()
        mock_registry.update_node_metrics.assert_not_awaited()

    def test_completions_legacy(self, test_client):
        """Test legacy /v1/completions endpoint"""
        request_data = {
            "model": "test-model",
            "prompt": "Once upon a time",
            "max_tokens": 20,
            "temperature": 0.5
        }

        response = test_client.post(
            "/v1/completions",
            json=request_data,
            headers={"Authorization": "Bearer sk-wallet456"}
        )

        assert response.status_code == 200
        data = response.json()

        assert data["object"] == "text_completion"
        assert data["model"] == "test-model"
        assert len(data["choices"]) == 1
        assert data["choices"][0]["text"] == "Hello! How can I help you today?"

    @pytest.mark.parametrize(
        "field, expected",
        [
            ("max_tokens", 50),
            ("max_completion_tokens", 50),
            (None, 100),
        ],
    )
    def test_chat_completion_forwards_requested_max_tokens(
        self, test_client, mock_registry, field, expected
    ):
        request_data = {
            "model": "test-model",
            "messages": [{"role": "user", "content": "Hello"}],
        }
        if field:
            request_data[field] = 50

        response = test_client.post(
            "/v1/chat/completions",
            json=request_data,
            headers={"Authorization": "Bearer sk-wallet456"},
        )

        assert response.status_code == 200
        request = mock_registry.find_best_node.return_value.process_inference.await_args.args[0]
        assert request.max_tokens == expected

    def test_health_check(self, test_client):
        """Test health check endpoint"""
        response = test_client.get("/v1/health")

        assert response.status_code == 200
        data = response.json()

        assert data["status"] == "healthy"
        assert data["api_version"] == "v1"
        assert data["compatibility"] == "openai"

    def test_invalid_model(self, test_client, mock_registry, mock_payment_client):
        """Test request with invalid model"""
        # Mock no nodes available for this model
        mock_registry.find_best_node.return_value = None

        request_data = {
            "model": "nonexistent-model",
            "messages": [
                {"role": "user", "content": "Test"}
            ]
        }

        response = test_client.post("/v1/chat/completions", json=request_data)

        mock_payment_client.process_payment.assert_not_awaited()
        assert response.status_code == 503
        assert "No available nodes" in response.json()["detail"]


class TestAuthExtraction:
    """Test wallet extraction from authorization headers"""

    def test_bearer_wallet_extraction(self, test_client):
        """Test various bearer token formats"""
        from core.gateway.openai_compat import extract_wallet_from_auth

        # Standard wallet address
        assert extract_wallet_from_auth("Bearer wallet123") == "wallet123"

        # OpenAI-style API key with wallet
        assert extract_wallet_from_auth("Bearer sk-wallet456") == "wallet456"

        # No authorization
        assert extract_wallet_from_auth("") == "anonymous_wallet"
        assert extract_wallet_from_auth(None) == "anonymous_wallet"

        # Invalid format
        assert extract_wallet_from_auth("Invalid format") == "anonymous_wallet"


class TestMessageConversion:
    """Test chat message to prompt conversion"""

    def test_message_to_prompt_conversion(self):
        """Test converting chat messages to single prompt"""
        from core.gateway.openai_compat import convert_messages_to_prompt, ChatMessage

        messages = [
            ChatMessage(role="system", content="You are a helpful assistant."),
            ChatMessage(role="user", content="Hello!"),
            ChatMessage(role="assistant", content="Hi there!"),
            ChatMessage(role="user", content="How are you?")
        ]

        prompt = convert_messages_to_prompt(messages)

        expected = (
            "System: You are a helpful assistant.\n"
            "User: Hello!\n"
            "Assistant: Hi there!\n"
            "User: How are you?\n"
            "Assistant:"
        )

        assert prompt == expected


@pytest.mark.asyncio
async def test_concurrent_requests():
    """Test handling multiple concurrent requests"""
    from core.gateway.openai_compat import router

    # This would test the actual async behavior
    # For now, just verify the router is properly configured
    assert router.prefix == "/v1"
    assert len(router.routes) > 0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
