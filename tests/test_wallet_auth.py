"""Offline wallet sign-in tests with real Ed25519 signatures."""

import builtins
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

import base58
import pytest
from solders.keypair import Keypair

from core.security import authentication
from core.security.authentication import SecurityManager, UserRole


@pytest.fixture
def clock(monkeypatch):
    now = [1800000000.0]
    monkeypatch.setattr(authentication.time, "time", lambda: now[0])
    return now


@pytest.fixture
def manager(monkeypatch, clock):
    monkeypatch.setenv("WALLET_AUTH_DOMAIN", "gateway.example.com")
    return SecurityManager("test-secret")


@pytest.fixture
def wallet():
    return Keypair()


def sign(wallet, message):
    return str(wallet.sign_message(message.encode("utf-8")))


def authenticate(manager, wallet, message):
    return manager.authenticate_wallet(str(wallet.pubkey()), sign(wallet, message), message)


def test_valid_challenge_single_use_and_second_challenge(manager, wallet):
    address = str(wallet.pubkey())
    first = manager.generate_auth_challenge(address)
    assert first["message"].startswith(
        f"gateway.example.com wants you to sign in with your Solana account:\n{address}\n"
    )
    assert "Sign in to SolanaLM." in first["message"]
    issued = datetime.fromisoformat(first["message"].split("Issued At: ")[1].split("\n")[0])
    expiration = datetime.fromisoformat(first["message"].split("Expiration Time: ")[1])
    assert issued.tzinfo == timezone.utc
    assert (expiration - issued).total_seconds() == 300
    assert len(first["nonce"]) == 32
    user = authenticate(manager, wallet, first["message"])
    assert user is not None
    assert user.wallet_address == address
    assert user.role == UserRole.CLIENT
    assert manager.user_by_wallet[address] == user.user_id
    assert authenticate(manager, wallet, first["message"]) is None
    second = manager.generate_auth_challenge(address)
    assert second["nonce"] != first["nonce"]
    assert authenticate(manager, wallet, second["message"]) is user
    assert user.last_login is not None
    assert len(manager.users) == 1


@pytest.mark.parametrize("change", [
    lambda m: m.replace("gateway.example.com", "attacker.example.com"),
    lambda m: m.replace("Nonce: ", "Nonce: invented"),
    lambda m: "\n".join(line for line in m.split("\n") if not line.startswith("Nonce:")),
    lambda m: m + "\n" + next(line for line in m.split("\n") if line.startswith("Nonce:")),
    lambda m: m.replace("Issued At: ", "Issued At: invalid"),
    lambda m: "\n".join("Issued At: 2099-01-01T00:00:00Z" if line.startswith("Issued At:")
                         else line for line in m.split("\n")),
    lambda m: "\n".join(line for line in m.split("\n") if not line.startswith("Issued At:")),
    lambda m: m.replace("Expiration Time: ", "Expiration Time: invalid"),
    lambda m: m.replace("Sign in to SolanaLM.", "Approve another action."),
    lambda m: m + "\nUnexpected extra content",
    lambda m: m.replace("\n", "\r\n"),
    lambda m: "SolanaLM Authentication\nTimestamp: 1800000000\nNonce: invented",
])
def test_modified_challenges_rejected_without_registration(manager, wallet, change):
    challenge = manager.generate_auth_challenge(str(wallet.pubkey()))
    modified = change(challenge["message"])
    assert modified != challenge["message"]
    assert authenticate(manager, wallet, modified) is None
    assert not manager.users
    assert not manager.user_by_wallet
    # A rejected modification must not burn the original challenge.
    assert authenticate(manager, wallet, challenge["message"]) is not None


def test_unknown_challenge_from_another_manager(manager, wallet):
    other = SecurityManager("test-secret")
    challenge = other.generate_auth_challenge(str(wallet.pubkey()))
    assert authenticate(manager, wallet, challenge["message"]) is None
    assert not manager.users


def test_wallet_binding(manager, wallet):
    other = Keypair()
    challenge = manager.generate_auth_challenge(str(wallet.pubkey()))
    assert authenticate(manager, other, challenge["message"]) is None
    modified = challenge["message"].replace(str(wallet.pubkey()), str(other.pubkey()))
    assert authenticate(manager, other, modified) is None
    assert not manager.users


def test_domain_configuration_change_rejects_old_challenge(manager, wallet, monkeypatch):
    challenge = manager.generate_auth_challenge(str(wallet.pubkey()))
    monkeypatch.setattr(manager, "_wallet_auth_domain", "other.example.com")
    assert authenticate(manager, wallet, challenge["message"]) is None
    assert not manager.users


@pytest.mark.parametrize("offset", [-1, 300, 301])
def test_future_and_expired_challenges(manager, wallet, clock, offset):
    challenge = manager.generate_auth_challenge(str(wallet.pubkey()))
    clock[0] += offset
    assert authenticate(manager, wallet, challenge["message"]) is None
    assert not manager.users


@pytest.mark.parametrize("signature", ["0OIl!", "", "1", "1" * 89, None])
def test_malformed_signatures(manager, wallet, signature):
    challenge = manager.generate_auth_challenge(str(wallet.pubkey()))
    assert manager.authenticate_wallet(str(wallet.pubkey()), signature, challenge["message"]) is None
    assert not manager.users
    assert authenticate(manager, wallet, challenge["message"]) is not None


def test_invalid_signature_and_tampered_signed_bytes(manager, wallet):
    challenge = manager.generate_auth_challenge(str(wallet.pubkey()))
    message = challenge["message"]
    invalid = base58.b58encode(bytes(64)).decode()
    assert manager.authenticate_wallet(str(wallet.pubkey()), invalid, message) is None
    assert manager.authenticate_wallet(str(wallet.pubkey()), sign(Keypair(), message), message) is None
    assert manager.authenticate_wallet(str(wallet.pubkey()), sign(wallet, message + "x"), message) is None
    assert not manager.users
    assert authenticate(manager, wallet, message) is not None


@pytest.mark.parametrize("address", [None, 123, "", "not-a-wallet", "0" * 44])
def test_invalid_wallet_fails_safely(manager, address):
    assert manager.authenticate_wallet(address, "invalid", "invalid") is None
    with pytest.raises(ValueError):
        manager.generate_auth_challenge(address)
    assert not manager.users


@pytest.mark.parametrize("message", [None, 123, "", "x" * 2049])
def test_invalid_message_structure(manager, wallet, message):
    assert manager.authenticate_wallet(str(wallet.pubkey()), "1", message) is None
    assert not manager.users


@pytest.mark.parametrize("environment", ["development", "production"])
def test_missing_pynacl_fails_closed(manager, wallet, monkeypatch, environment, caplog):
    challenge = manager.generate_auth_challenge(str(wallet.pubkey()))
    signature = sign(wallet, challenge["message"])
    original_import = builtins.__import__

    def missing_nacl(name, *args, **kwargs):
        if name.startswith("nacl"):
            raise ImportError("untrusted sensitive detail")
        return original_import(name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setenv("SOLANALM_ENVIRONMENT", environment)
        patch.setattr(builtins, "__import__", missing_nacl)
        assert manager.authenticate_wallet(str(wallet.pubkey()), signature, challenge["message"]) is None
    assert not manager.users
    assert "untrusted sensitive detail" not in caplog.text
    assert str(wallet) not in caplog.text
    assert signature not in caplog.text
    assert authenticate(manager, wallet, challenge["message"]) is not None


def test_concurrent_replay_at_most_one_success(manager, wallet):
    challenge = manager.generate_auth_challenge(str(wallet.pubkey()))
    signature = sign(wallet, challenge["message"])
    barrier = Barrier(2)

    def attempt():
        barrier.wait(timeout=5)
        return manager.authenticate_wallet(str(wallet.pubkey()), signature, challenge["message"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sum(user is not None for user in results) == 1
    assert len(manager.users) == 1


def test_expired_cleanup_and_bounded_store(manager, wallet, clock, monkeypatch):
    monkeypatch.setattr(manager, "_wallet_challenge_limit", 2)
    first = manager.generate_auth_challenge(str(wallet.pubkey()))
    second = manager.generate_auth_challenge(str(wallet.pubkey()))
    with pytest.raises(ValueError, match="Too many"):
        manager.generate_auth_challenge(str(wallet.pubkey()))
    assert len(manager._wallet_challenges) == 2
    clock[0] += 300
    third = manager.generate_auth_challenge(str(wallet.pubkey()))
    assert set(manager._wallet_challenges) == {third["nonce"]}
    assert authenticate(manager, wallet, first["message"]) is None
    assert authenticate(manager, wallet, second["message"]) is None
    assert authenticate(manager, wallet, third["message"]) is not None


def test_authentication_cleans_expired_challenges(manager, wallet, clock):
    challenge = manager.generate_auth_challenge(str(wallet.pubkey()))
    clock[0] += 300
    assert authenticate(manager, wallet, challenge["message"]) is None
    assert not manager._wallet_challenges


@pytest.mark.parametrize("domain", [None, "", "https://example.com", "example.com/path",
                                    "example.com\nNonce: bad", "*.example.com", "Example.com",
                                    "example.com:0", "example.com:65536", "user@example.com"])
def test_missing_or_invalid_domain_fails_closed(monkeypatch, wallet, domain):
    if domain is None:
        monkeypatch.delenv("WALLET_AUTH_DOMAIN", raising=False)
    else:
        monkeypatch.setenv("WALLET_AUTH_DOMAIN", domain)
    manager = SecurityManager("test-secret")
    with pytest.raises(ValueError):
        manager.generate_auth_challenge(str(wallet.pubkey()))
    assert authenticate(manager, wallet, "invalid") is None
    assert not manager.users


def test_localhost_domain_with_port(monkeypatch, wallet):
    monkeypatch.setenv("WALLET_AUTH_DOMAIN", "localhost:8001")
    manager = SecurityManager("test-secret")
    challenge = manager.generate_auth_challenge(str(wallet.pubkey()))
    assert authenticate(manager, wallet, challenge["message"]) is not None


def test_inactive_wallet_stays_inactive(manager, wallet):
    challenge = manager.generate_auth_challenge(str(wallet.pubkey()))
    user = authenticate(manager, wallet, challenge["message"])
    user.is_active = False
    next_challenge = manager.generate_auth_challenge(str(wallet.pubkey()))
    assert authenticate(manager, wallet, next_challenge["message"]) is None
    assert len(manager.users) == 1



def test_expiry_during_real_signature_verification(manager, wallet, clock, monkeypatch):
    import nacl.signing

    challenge = manager.generate_auth_challenge(str(wallet.pubkey()))
    original_verify = nacl.signing.VerifyKey.verify

    def verify_then_expire(self, *args, **kwargs):
        result = original_verify(self, *args, **kwargs)
        clock[0] += 300
        return result

    monkeypatch.setattr(nacl.signing.VerifyKey, "verify", verify_then_expire)
    assert authenticate(manager, wallet, challenge["message"]) is None
    assert not manager.users


def test_existing_wallet_address_validation(manager):
    from solders.pubkey import Pubkey

    address = str(Pubkey.from_bytes(bytes([1] * 32)))
    assert len(address) == 43
    assert manager.validate_solana_address(address)
    assert manager.validate_solana_address("11111111111111111111111111111112")
    assert not manager.validate_solana_address(address + " ")
