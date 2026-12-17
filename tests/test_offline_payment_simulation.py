"""Payment lifecycle regression tests, without the offline_rpc fixture."""

import asyncio
import secrets
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from solders.keypair import Keypair
from solana.rpc.async_api import AsyncClient

from core.config.settings import NetworkEnvironment, SolanaLMConfig
from core.payments import solana_client, wallet_manager
from core.payments.exceptions import KeyStorageError, NetworkError
from core.payments.key_storage import FileKeyStorage

UNREACHABLE_RPC = "http://127.0.0.1:1"


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SOLANALM_ENVIRONMENT", "development")
    monkeypatch.setenv("SOLANA_NETWORK", "devnet")
    monkeypatch.setenv("SOLANA_RPC_URL", UNREACHABLE_RPC)
    monkeypatch.delenv("SOLANA_AUTO_AIRDROP", raising=False)
    for name in (
        "TREASURY_PRIVATE_KEY",
        "TREASURY_KEYFILE_PASSWORD",
        "JWT_SECRET_KEY_FILE",
        "ADMIN_API_KEY_FILE",
        "TREASURY_KEYFILE_PATH_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TREASURY_KEYFILE_PATH", str(tmp_path / "treasury.json"))
    monkeypatch.setenv("JWT_SECRET_KEY", secrets.token_hex(32))
    monkeypatch.setenv("ADMIN_API_KEY", secrets.token_hex(32))


@pytest.fixture(autouse=True)
def network_guard(monkeypatch):
    """Keep real RPC clients; fail at HTTP dispatch and socket connection."""
    send = AsyncMock(side_effect=AssertionError("Forbidden HTTP request"))
    monkeypatch.setattr(httpx.AsyncClient, "send", send)

    def forbidden_connect(*args, **kwargs):
        raise AssertionError("Forbidden socket connection")

    monkeypatch.setattr(socket.socket, "connect", forbidden_connect)
    yield send
    send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_airdrop", ["false", "true"])
async def test_simulated_client_uses_no_rpc(
    monkeypatch, tmp_path, auto_airdrop, caplog
):
    monkeypatch.setenv("SOLANA_AUTO_AIRDROP", auto_airdrop)
    connectivity = AsyncMock(side_effect=AssertionError("Forbidden connectivity check"))
    monkeypatch.setattr(AsyncClient, "is_connected", connectivity)
    client = solana_client.SolanaPaymentClient(
        rpc_url=UNREACHABLE_RPC, simulate_payments=True
    )
    try:
        assert await client.initialize() is None
        assert client._initialized
        manager = client.wallet_manager
        assert manager._initialized and manager.simulate_payments
        assert manager.treasury_keypair is not None
        assert (tmp_path / "treasury.json").exists()
        key = manager.treasury_keypair
        await client.initialize()
        assert manager.treasury_keypair is key
        connectivity.assert_not_awaited()

        sender, receiver = str(Keypair().pubkey()), str(Keypair().pubkey())
        result = await client.process_payment(sender, receiver, 0.001)
        assert result.status == "confirmed"
        assert result.amount_sol == 0.001
        assert client.payment_history[result.transaction_signature] == result
        rewards = await client.distribute_training_rewards(
            {receiver: 0.1}, "offline-round"
        )
        assert rewards[receiver].amount_sol == 0.1
        assert str(key) not in caplog.text
        sessions = [client.client._provider.session, manager.client._provider.session]
    finally:
        await client.close()
    assert not client._initialized and not manager._initialized
    assert all(session.is_closed for session in sessions)
    await client.close()


@pytest.mark.asyncio
async def test_wallet_offline_existing_encrypted_key_is_preserved(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("SOLANA_AUTO_AIRDROP", "true")
    path = tmp_path / "treasury.enc"
    storage = FileKeyStorage(str(path), password="test password")
    key = Keypair()
    await storage.save_keypair(key)
    original = path.read_bytes()
    manager = wallet_manager.WalletManager(
        UNREACHABLE_RPC, storage, simulate_payments=True
    )
    try:
        await manager.initialize()
        await manager.initialize()
        assert manager.treasury_keypair.to_bytes() == key.to_bytes()
        assert path.read_bytes() == original
    finally:
        await manager.close()
    await manager.initialize()
    assert path.read_bytes() == original
    await manager.close()


@pytest.fixture
def rpc_spies(monkeypatch):
    """Only real-mode tests replace RPC methods; unknown calls remain observable."""
    instances = []

    def factory(*args, **kwargs):
        rpc = AsyncMock(spec=AsyncClient)
        rpc.is_connected.return_value = True
        rpc.get_balance.return_value = SimpleNamespace(value=0)
        network = solana_client.get_settings().solana_network
        rpc.get_genesis_hash.return_value = SimpleNamespace(
            value={
                "devnet": "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG",
                "testnet": "4uhcVJyU9pJkvQyS88uRDiswHXSCkY3zQawwpjk2NsNY",
            }.get(network, "unknown")
        )
        rpc.request_airdrop.return_value = SimpleNamespace(value="test-signature")
        rpc.get_signature_statuses.return_value = SimpleNamespace(
            value=[
                SimpleNamespace(confirmation_status="confirmed", err=None),
            ]
        )
        instances.append(rpc)
        return rpc

    monkeypatch.setattr(solana_client, "AsyncClient", factory)
    monkeypatch.setattr(wallet_manager, "AsyncClient", factory)
    return instances


@pytest.mark.asyncio
async def test_default_initialization_does_not_fund(rpc_spies):
    manager = wallet_manager.WalletManager()
    await manager.initialize()
    rpc_spies[0].request_airdrop.assert_not_awaited()
    rpc_spies[0].get_signature_statuses.assert_not_awaited()
    await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "network,simulate,enabled,expected",
    [
        ("devnet", False, "true", True),
        ("testnet", False, "true", True),
        ("devnet", False, "false", False),
        ("devnet", True, "true", False),
        ("mainnet", False, "true", False),
        ("mainnet-beta", False, "true", False),
    ],
)
async def test_automatic_funding_policy(
    monkeypatch, rpc_spies, network, simulate, enabled, expected
):
    monkeypatch.setenv("SOLANA_NETWORK", network)
    monkeypatch.setenv("SOLANA_AUTO_AIRDROP", enabled)
    manager = wallet_manager.WalletManager(simulate_payments=simulate)
    await manager.initialize()
    rpc = rpc_spies[0]
    assert rpc.is_connected.await_count == (0 if simulate else 1)
    assert rpc.request_airdrop.await_count == int(expected)
    assert rpc.get_signature_statuses.await_count == int(expected)
    if expected:
        assert rpc.request_airdrop.call_args.args[1] == 2_000_000_000
    await manager.close()
    # Loading an existing key never automatically funds it, even when opted in.
    await manager.initialize()
    rpc_spies[1].request_airdrop.assert_not_awaited()
    await manager.close()


@pytest.mark.parametrize(
    "value,expected",
    [(None, False), ("false", False), ("0", False), ("true", True), ("1", True)],
)
def test_auto_airdrop_environment(monkeypatch, value, expected):
    if value is not None:
        monkeypatch.setenv("SOLANA_AUTO_AIRDROP", value)
    assert SolanaLMConfig().solana_auto_airdrop is expected


@pytest.mark.parametrize("environment", ["development", "testnet", "mainnet"])
@pytest.mark.parametrize("override", [None, False, True])
def test_effective_simulation_mode(monkeypatch, environment, override):
    monkeypatch.setenv("SOLANALM_ENVIRONMENT", environment)
    expected = environment == "development" if override is None else override
    client = solana_client.SolanaPaymentClient(simulate_payments=override)
    manager = wallet_manager.WalletManager(simulate_payments=override)
    assert SolanaLMConfig().environment == NetworkEnvironment(environment)
    assert client.simulate_payments is expected
    assert manager.simulate_payments is expected
    assert SolanaLMConfig(environment=environment).environment.value == environment


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", [solana_client.SolanaPaymentClient, wallet_manager.WalletManager]
)
@pytest.mark.parametrize("failure", [False, OSError("RPC unavailable")])
async def test_real_connectivity_failure_cleans_up(rpc_spies, kind, failure):
    # Configure the spies after construction but before initialize creates them.
    original = AsyncMock(spec=AsyncClient)
    if failure is False:
        original.is_connected.return_value = False
    else:
        original.is_connected.side_effect = failure
    instance = kind(simulate_payments=False)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(solana_client, "AsyncClient", lambda *a, **kw: original)
        patch.setattr(wallet_manager, "AsyncClient", lambda *a, **kw: original)
        with pytest.raises(NetworkError):
            await instance.initialize()
    original.is_connected.assert_awaited_once()
    original.close.assert_awaited_once()
    assert not instance._initialized
    assert instance.client is None
    await instance.initialize()
    assert instance._initialized
    await instance.close()


@pytest.mark.asyncio
async def test_real_client_keeps_connectivity_and_balance_checks(
    rpc_spies, monkeypatch
):
    # Explicit real mode overrides development in the nested wallet too.
    client = solana_client.SolanaPaymentClient(simulate_payments=False)
    await client.initialize()
    assert not client.wallet_manager.simulate_payments
    assert len(rpc_spies) == 2
    for rpc in rpc_spies:
        rpc.is_connected.assert_awaited_once()
        rpc.request_airdrop.assert_not_awaited()
    rpc_spies[1].get_balance.assert_awaited_once()
    await client.close()
    for rpc in rpc_spies:
        rpc.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_storage_failure_closes_both_clients(monkeypatch, rpc_spies):
    storage = MagicMock()
    storage.exists = AsyncMock(side_effect=KeyStorageError("load", "test failure"))
    monkeypatch.setattr(wallet_manager, "get_key_storage", lambda: storage)
    client = solana_client.SolanaPaymentClient(simulate_payments=True)
    with pytest.raises(KeyStorageError):
        await client.initialize()
    assert not client._initialized
    for rpc in rpc_spies:
        rpc.close.assert_awaited_once()
    await client.close()


@pytest.mark.asyncio
async def test_cancelled_initialization_releases_clients(monkeypatch, rpc_spies):
    storage = MagicMock()
    storage.exists = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(wallet_manager, "get_key_storage", lambda: storage)
    client = solana_client.SolanaPaymentClient(simulate_payments=True)
    with pytest.raises(asyncio.CancelledError):
        await client.initialize()
    assert not client._initialized
    for rpc in rpc_spies:
        rpc.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identity",
    [
        "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d",  # Mainnet behind a devnet label.
        "unknown",
        OSError("Identity unavailable"),
    ],
)
async def test_auto_funding_requires_verified_cluster(monkeypatch, rpc_spies, identity):
    monkeypatch.setenv("SOLANA_AUTO_AIRDROP", "true")
    rpc = AsyncMock(spec=AsyncClient)
    rpc.is_connected.return_value = True
    if isinstance(identity, Exception):
        rpc.get_genesis_hash.side_effect = identity
    else:
        rpc.get_genesis_hash.return_value = SimpleNamespace(value=identity)
    monkeypatch.setattr(wallet_manager, "AsyncClient", lambda *a, **kw: rpc)
    manager = wallet_manager.WalletManager(simulate_payments=False)
    await manager.initialize()
    rpc.get_genesis_hash.assert_awaited_once()
    rpc.request_airdrop.assert_not_awaited()
    assert manager._initialized and manager.treasury_address
    await manager.close()
