"""Offline regressions for payment unit conversions and their call sites."""

from decimal import Decimal, localcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from hypothesis import example, given, settings, strategies as st

from core.payments.units import lamports_to_sol, sol_to_lamports


@pytest.mark.parametrize("amount, expected", [
    (1.5e-08, 15), (0.1 + 0.2, 300_000_000),
    ("0.000000001", 1), (Decimal("1.5"), 1_500_000_000), (0, 0),
    ("0.0000000005", 0), ("0.0000000015", 2),
    ("0.0000000025", 2), ("0.0000000035", 4),
    ("0.00000000050000001", 1), ("0.00000000149999999", 1),
    (1e-30, 0), ("1e40", 10**49),
    (Decimal("12345678901234567890.123456789"), 12345678901234567890123456789),
])
def test_sol_to_lamports(amount, expected):
    assert sol_to_lamports(amount) == expected


def test_float_truncation_regression():
    assert int(1.5e-08 * 1_000_000_000) == 14
    assert sol_to_lamports(1.5e-08) == 15


@pytest.mark.parametrize("amount", [
    -1, -1e-30, "-0.01", Decimal("-1"), float("nan"),
    float("inf"), float("-inf"), "NaN", "sNaN", "Infinity",
    "-Infinity", "invalid", "", Decimal("NaN"),
])
def test_invalid_sol(amount):
    with pytest.raises(ValueError):
        sol_to_lamports(amount)


@pytest.mark.parametrize("amount", [True, False, None, [], {}, object(), b"1"])
def test_unsupported_sol(amount):
    with pytest.raises(TypeError):
        sol_to_lamports(amount)


@pytest.mark.parametrize("n, expected", [
    (0, "0"), (1, "0.000000001"), (15, "0.000000015"),
    (10**15, "1000000"),
    (123456789012345678901234567890, "123456789012345678901.234567890"),
])
def test_lamports_to_sol(n, expected):
    result = lamports_to_sol(n)
    assert isinstance(result, Decimal)
    assert result == Decimal(expected)


@pytest.mark.parametrize("n", [True, False, 1.0, "1", Decimal(1), None])
def test_unsupported_lamports(n):
    with pytest.raises(TypeError):
        lamports_to_sol(n)


def test_negative_lamports():
    with pytest.raises(ValueError):
        lamports_to_sol(-1)


@settings(derandomize=True, max_examples=200)
@given(st.integers(min_value=0, max_value=10**15))
@example(0)
@example(1)
@example(15)
@example(10**15)
def test_round_trip(n):
    assert sol_to_lamports(lamports_to_sol(n)) == n


def test_context_independence():
    with localcontext() as context:
        context.prec = 2
        n = 123456789012345678901234567890
        assert sol_to_lamports(lamports_to_sol(n)) == n
        assert sol_to_lamports("0.00000000149999999") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("simulate", [True, False])
async def test_payment_dispatch_uses_exact_lamports(offline_rpc, simulate):
    from core.payments.solana_client import SolanaPaymentClient

    client = SolanaPaymentClient(simulate_payments=simulate)
    client._initialized = True
    result = SimpleNamespace(transaction_signature="test-signature")
    handler = AsyncMock(return_value=result)
    client._simulate_payment = handler
    client._execute_real_payment = handler
    address = "11111111111111111111111111111111"
    assert await client.process_payment(address, address, 1.5e-08) is result
    assert handler.call_args.args[2] == 15


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [0, 1e-30, -1, float("nan"), float("inf")])
async def test_payment_rejects_invalid_or_zero_lamports(offline_rpc, amount):
    from core.payments.solana_client import SolanaPaymentClient
    from core.payments.exceptions import SolanaPaymentError

    client = SolanaPaymentClient(simulate_payments=True)
    client._initialized = True
    client._simulate_payment = AsyncMock()
    address = "11111111111111111111111111111111"
    with pytest.raises(SolanaPaymentError):
        await client.process_payment(address, address, amount)
    client._simulate_payment.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("amount, expected", [
    (1.5e-08, 15), (3.0, 2_000_000_000),
])
async def test_airdrop_precision_and_cap(offline_rpc, amount, expected):
    from core.payments.wallet_manager import WalletManager
    from solders.keypair import Keypair

    wallet = WalletManager()
    wallet.network = "devnet"
    wallet.treasury_keypair = Keypair()
    wallet.client = AsyncMock()
    wallet.client.request_airdrop.return_value = SimpleNamespace(
        value="fake-signature"
    )
    wallet._wait_for_confirmation = AsyncMock(return_value=True)
    wallet.get_treasury_balance = AsyncMock(return_value=0.0)
    assert await wallet.request_airdrop(amount) == "fake-signature"
    assert wallet.client.request_airdrop.call_args.args[1] == expected


@pytest.mark.asyncio
async def test_simulated_result_retains_float_and_json(offline_rpc):
    from core.payments.solana_client import SolanaPaymentClient
    from solders.pubkey import Pubkey

    client = SolanaPaymentClient(simulate_payments=True)
    result = await client._simulate_payment(
        Pubkey.default(), Pubkey.default(), 15, {}
    )
    assert result.amount_sol == 1.5e-08
    assert isinstance(result.amount_sol, float)
    assert result.transaction_signature.startswith("sim_")
    assert '"amount_sol":' in result.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", [-1, float("nan"), float("inf")])
async def test_airdrop_invalid_amount_retains_failure_result(
    offline_rpc, amount
):
    from core.payments.wallet_manager import WalletManager
    from solders.keypair import Keypair

    wallet = WalletManager()
    wallet.network = "testnet"
    wallet.treasury_keypair = Keypair()
    wallet.client = AsyncMock()
    assert await wallet.request_airdrop(amount) is None
    wallet.client.request_airdrop.assert_not_called()


@pytest.mark.asyncio
async def test_airdrop_unavailable_on_mainnet(offline_rpc):
    from core.payments.wallet_manager import WalletManager

    wallet = WalletManager()
    wallet.network = "mainnet"
    wallet.client = AsyncMock()
    assert await wallet.request_airdrop(1.0) is None
    wallet.client.request_airdrop.assert_not_called()


@pytest.mark.asyncio
async def test_balance_float_boundaries(offline_rpc):
    from core.payments.solana_client import SolanaPaymentClient
    from core.payments.wallet_manager import WalletManager

    address = "11111111111111111111111111111111"
    for instance in (WalletManager(), SolanaPaymentClient()):
        instance.client = AsyncMock()
        instance.client.get_balance.return_value = SimpleNamespace(value=15)
        balance = await instance.get_balance(address)
        assert balance == 1.5e-08
        assert isinstance(balance, float)


@pytest.mark.asyncio
@pytest.mark.parametrize("balance, insufficient", [
    (0.3, False), (0.299999999, True),
])
async def test_balance_check_uses_decimal_fee(
    offline_rpc, balance, insufficient
):
    from core.payments.wallet_manager import WalletManager
    from core.payments.exceptions import InsufficientFundsError
    from solders.keypair import Keypair

    wallet = WalletManager()
    wallet.treasury_keypair = Keypair()
    wallet.get_treasury_balance = AsyncMock(return_value=balance)
    if insufficient:
        with pytest.raises(InsufficientFundsError) as exc:
            await wallet.ensure_sufficient_balance(0.299995)
        assert isinstance(exc.value.required, float)
        assert exc.value.required == 0.3
    else:
        await wallet.ensure_sufficient_balance(0.299995)
