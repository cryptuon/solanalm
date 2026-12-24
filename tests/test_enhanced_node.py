from unittest.mock import AsyncMock, MagicMock, patch

import pytest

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
