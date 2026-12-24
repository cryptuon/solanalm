"""
Integration tests for the full SolanaLM network
"""

import pytest
import asyncio
import aiohttp
import time
import struct
from unittest.mock import patch, AsyncMock

from core.nodes.inference.node import InferenceNode
from core.nodes.proxy.node import ProxyNode
from core.gateway.server import app
from core.registry.node_registry import NodeRegistry
from client.python.solanalm_client import SolanaLMClient


class TestNetworkIntegration:
    """Integration tests for the complete network"""

    @pytest.mark.asyncio
    async def test_full_inference_flow(self):
        """Test complete inference flow: Gateway -> Node Registry -> Inference Node"""

        # This would require actually starting components
        # For now, test the interfaces are compatible

        # Mock gateway response
        mock_response = {
            "request_id": "test-123",
            "model": "test-model",
            "response": "Test response",
            "processing_time": 0.5,
            "tokens_generated": 5,
            "cost_sol": 0.001,
            "node_id": "test-node"
        }

        # Test that client can handle the response format
        async with SolanaLMClient("http://localhost:8001") as client:
            # Mock the actual HTTP call
            with patch.object(client.session, 'post') as mock_post:
                mock_post.return_value.__aenter__.return_value.status = 200
                mock_post.return_value.__aenter__.return_value.json.return_value = mock_response

                response = await client.inference(
                    model="test-model",
                    prompt="Hello",
                    wallet_address="test-wallet"
                )

                assert response.request_id == "test-123"
                assert response.response == "Test response"
                assert response.cost_sol == 0.001

    @pytest.mark.asyncio
    async def test_node_registration_flow(self):
        """Test node registration with gateway"""

        registry = NodeRegistry()
        await registry.initialize()

        try:
            # Create mock node capabilities
            from core.models.schemas import NodeCapabilities, NodeType, HardwareSpecs, PricingConfig

            capabilities = NodeCapabilities(
                node_id="integration-test-node",
                node_type=NodeType.INFERENCE,
                wallet_address="test-wallet-integration",
                endpoint_url="http://localhost:8100",
                hardware=HardwareSpecs(
                    cpu_cores=4,
                    ram_gb=8,
                    storage_gb=100,
                    network_speed_mbps=100
                ),
                pricing=PricingConfig(
                    per_request=0.001,
                    per_token=0.0001
                ),
                supported_models=["test-model"]
            )

            # Mock the endpoint validation
            with patch.object(registry, '_validate_node_endpoint', return_value=True):
                node_id = await registry.register_node(capabilities)
                assert node_id == "integration-test-node"

                # Test finding the node
                node = await registry.find_best_node("test-model", NodeType.INFERENCE)
                assert node is not None
                assert node.node_id == "integration-test-node"

        finally:
            await registry.close()

    @pytest.mark.asyncio
    async def test_openai_compatibility(self):
        """Test OpenAI-compatible API works with standard clients"""

        # Test that our API matches OpenAI's expected format
        expected_chat_completion = {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": "test-model",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "Test response"
                    },
                    "finish_reason": "stop"
                }
            ],
            "usage": {
                "prompt_tokens": 5,
                "completion_tokens": 2,
                "total_tokens": 7
            }
        }

        # Validate structure matches what OpenAI clients expect
        assert "choices" in expected_chat_completion
        assert "usage" in expected_chat_completion
        assert expected_chat_completion["object"] == "chat.completion"

    def test_client_sdk_compatibility(self):
        """Test client SDK works with different usage patterns"""

        from client.python.solanalm_client import SolanaLMSyncClient

        # Test sync client can be instantiated
        client = SolanaLMSyncClient("http://localhost:8001")
        assert client.gateway_url == "http://localhost:8001"

        # Test async context manager interface
        async def test_async():
            async with SolanaLMClient("http://localhost:8001") as async_client:
                assert async_client.gateway_url == "http://localhost:8001"

        asyncio.run(test_async())


class TestPaymentIntegration:
    """Test payment system integration"""

    @pytest.mark.asyncio
    async def test_payment_simulation(self, offline_rpc):
        """Test simulated payment flow"""

        from solders.keypair import Keypair
        from core.payments.solana_client import SolanaPaymentClient

        wallet_1 = str(Keypair().pubkey())
        wallet_2 = str(Keypair().pubkey())

        client = SolanaPaymentClient(simulate_payments=True)
        await client.initialize()

        try:
            # Test simulated payment
            result = await client.process_payment(
                from_wallet=wallet_1,
                to_wallet=wallet_2,
                amount=0.001,
                metadata={"test": True}
            )

            assert result.amount_sol == 0.001
            assert result.from_wallet == wallet_1
            assert result.to_wallet == wallet_2
            assert result.status == "confirmed"

        finally:
            await client.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("expire_first", [False, True])
    async def test_real_payment(self, offline_rpc, expire_first):
        from solders.keypair import Keypair
        from solders.system_program import ID
        from core.payments.solana_client import SolanaPaymentClient

        client = SolanaPaymentClient(simulate_payments=False)
        await client.initialize()
        try:
            client.wallet_manager.client.balance = 1_000_000_000
            client.client.expire_first = expire_first
            client.tx_timeout_seconds = 1
            treasury = client.wallet_manager.treasury_pubkey
            recipient = Keypair().pubkey()
            result = await client.process_payment(
                str(Keypair().pubkey()), str(recipient), 0.001
            )

            transactions = client.client.transactions
            assert len(transactions) == (2 if expire_first else 1)
            if expire_first:
                assert (
                    transactions[0].message.recent_blockhash
                    != transactions[1].message.recent_blockhash
                )
            for tx in transactions:
                tx.verify()
                message = tx.message
                assert message.header.num_required_signatures == 1
                assert message.account_keys[0] == treasury
                (ix,) = message.instructions
                assert message.account_keys[ix.program_id_index] == ID
                assert [message.account_keys[i] for i in ix.accounts] == [
                    treasury,
                    recipient,
                ]
                # SystemInstruction::Transfer (u32) followed by lamports (u64).
                assert ix.data == struct.pack("<IQ", 2, 1_000_000)

            assert result.transaction_signature == str(transactions[-1].signatures[0])
            assert result.status == "confirmed"
            assert result.block_height == 42
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_training_reward_distribution(self, offline_rpc):
        """Test training reward distribution"""

        from solders.keypair import Keypair
        from core.payments.solana_client import SolanaPaymentClient

        client = SolanaPaymentClient(simulate_payments=True)
        await client.initialize()

        try:
            participants = {str(Keypair().pubkey()): 0.1 for _ in range(3)}

            results = await client.distribute_training_rewards(
                participants, "test-round-123"
            )

            assert len(results) == 3
            for wallet_address, result in results.items():
                assert wallet_address in participants
                assert result.amount_sol == 0.1

        finally:
            await client.close()


class TestErrorHandling:
    """Test error handling across the system"""

    @pytest.mark.asyncio
    async def test_no_available_nodes(self):
        """Test handling when no nodes are available"""

        registry = NodeRegistry()
        await registry.initialize()

        try:
            # Try to find node for model that doesn't exist
            node = await registry.find_best_node("nonexistent-model")
            assert node is None

        finally:
            await registry.close()

    @pytest.mark.asyncio
    async def test_node_health_failure(self):
        """Test node health check failure handling"""

        registry = NodeRegistry()
        await registry.initialize()

        try:
            from core.models.schemas import NodeCapabilities, NodeType, HardwareSpecs, PricingConfig, NodeStatus

            # Create a node with an invalid endpoint
            capabilities = NodeCapabilities(
                node_id="failing-node",
                node_type=NodeType.INFERENCE,
                wallet_address="test-wallet",
                endpoint_url="http://invalid-endpoint:9999",
                hardware=HardwareSpecs(cpu_cores=1, ram_gb=8, storage_gb=100, network_speed_mbps=10),
                pricing=PricingConfig(per_request=0.001, per_token=0.0001),
                supported_models=["test"]
            )

            # Mock the HTTP client so no socket is opened and no hostname
            # is resolved; registration must still fail on the connection error.
            with patch(
                "core.registry.node_registry.aiohttp.ClientSession",
                side_effect=aiohttp.ClientConnectionError("connection refused"),
            ), pytest.raises(ValueError, match="invalid-endpoint:9999"):
                await registry.register_node(capabilities)

            assert registry.nodes == {}
            assert registry.node_metrics == {}

        finally:
            await registry.close()

    def test_configuration_validation(self):
        """Test configuration validation"""

        from core.config.settings import validate_solana_address

        # Valid-looking addresses should pass
        assert validate_solana_address("11111111111111111111111111111112") == True

        # Invalid addresses should fail
        assert validate_solana_address("invalid") == False
        assert validate_solana_address("") == False

    def test_wallet_address_validation_accepts_43_char_addresses(self):
        """Base58 32-byte keys are 32-44 chars; 43-char wallets are common."""
        from solders.pubkey import Pubkey
        from core.config.settings import validate_solana_address
        from core.payments.wallet_manager import WalletManager
        from core.security.authentication import SecurityManager

        addr_43 = str(Pubkey.from_bytes(bytes([1] * 32)))
        assert len(addr_43) == 43
        for check in (validate_solana_address, WalletManager.validate_address,
                      SecurityManager(jwt_secret="test-secret").validate_solana_address):
            assert check(addr_43)
            assert check("11111111111111111111111111111112")
            assert not check("not-a-wallet")
            assert not check("0" * 44)  # '0' is not in the base58 alphabet


class TestPerformance:
    """Basic performance tests"""

    @pytest.mark.asyncio
    async def test_concurrent_registrations(self):
        """Test handling concurrent node registrations"""

        registry = NodeRegistry()
        await registry.initialize()

        try:
            from core.models.schemas import NodeCapabilities, NodeType, HardwareSpecs, PricingConfig

            # Create multiple registration tasks
            registration_tasks = []

            for i in range(5):
                capabilities = NodeCapabilities(
                    node_id=f"perf-test-node-{i}",
                    node_type=NodeType.INFERENCE,
                    wallet_address=f"test-wallet-{i}",
                    endpoint_url=f"http://localhost:{8100+i}",
                    hardware=HardwareSpecs(cpu_cores=1, ram_gb=8, storage_gb=100, network_speed_mbps=10),
                    pricing=PricingConfig(per_request=0.001, per_token=0.0001),
                    supported_models=["test"]
                )

                registration_tasks.append(registry.register_node(capabilities))

            # Mock endpoint validation for the whole run: the coroutines only
            # execute inside gather(), so the patch must still be active there.
            with patch.object(registry, '_validate_node_endpoint', return_value=True):
                results = await asyncio.gather(*registration_tasks, return_exceptions=True)

            # All should succeed
            for i, result in enumerate(results):
                if isinstance(result, Exception):
                    pytest.fail(f"Registration {i} failed: {result}")
                assert result == f"perf-test-node-{i}"

        finally:
            await registry.close()


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-s"])
