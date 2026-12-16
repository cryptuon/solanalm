"""Tests for treasury key storage (no network, no real keys)."""

import logging
import os
import stat

import pytest
from solders.keypair import Keypair

from core.payments.key_storage import EnvironmentKeyStorage, FileKeyStorage


@pytest.mark.asyncio
async def test_env_storage_never_logs_secret_key(caplog):
    keypair = Keypair()
    storage = EnvironmentKeyStorage(env_var="SOLANALM_TEST_TREASURY_KEY")

    with caplog.at_level(logging.DEBUG):
        await storage.save_keypair(keypair)

    secret_b58 = str(keypair)  # solders renders the 64-byte secret as base58
    assert secret_b58 not in caplog.text
    assert str(keypair.pubkey()) in caplog.text


@pytest.mark.asyncio
async def test_file_storage_round_trip_is_owner_only(tmp_path):
    path = tmp_path / "keys" / "treasury.json"
    keypair = Keypair()
    storage = FileKeyStorage(str(path))

    await storage.save_keypair(keypair)

    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    loaded = await storage.load_keypair()
    assert loaded.pubkey() == keypair.pubkey()


@pytest.mark.asyncio
async def test_file_storage_tightens_existing_file_permissions(tmp_path):
    path = tmp_path / "treasury.json"
    path.write_text("[]")
    os.chmod(path, 0o644)

    await FileKeyStorage(str(path)).save_keypair(Keypair())

    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_encrypted_file_round_trip(tmp_path):
    path = tmp_path / "treasury.enc"
    keypair = Keypair()

    await FileKeyStorage(str(path), password="correct horse").save_keypair(keypair)

    assert path.read_text().startswith("encrypted:")
    loaded = await FileKeyStorage(str(path), password="correct horse").load_keypair()
    assert loaded.pubkey() == keypair.pubkey()


@pytest.mark.asyncio
@pytest.mark.parametrize("password", ["correct horse", ""])
async def test_v2_random_salts_and_exact_round_trip(tmp_path, password):
    import base64

    path = tmp_path / "treasury.enc"
    keypair = Keypair()
    storage = FileKeyStorage(str(path), password=password)
    await storage.save_keypair(keypair)
    first = path.read_text().split(":")
    await storage.save_keypair(keypair)
    second = path.read_text().split(":")
    assert first[:2] == second[:2] == ["encrypted", "v2"]
    assert len(base64.b64decode(first[2], validate=True)) == 16
    assert len(base64.b64decode(second[2], validate=True)) == 16
    assert first[2] != second[2]
    assert first[3] != second[3]
    assert (await storage.load_keypair()).to_bytes() == keypair.to_bytes()
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.fixture
def legacy_keyfile():
    import base64
    import json
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    keypair = Keypair.from_seed(bytes(range(32)))
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=32,
        salt=b"solanalm_treasury_salt", iterations=100000,
    )
    key = base64.urlsafe_b64encode(kdf.derive(b"legacy password"))
    token = Fernet(key).encrypt(json.dumps(list(keypair.to_bytes())).encode())
    return keypair, "encrypted:" + base64.b64encode(token).decode()


@pytest.mark.asyncio
async def test_legacy_read_preserves_file_and_explicit_save_migrates(tmp_path, legacy_keyfile):
    keypair, content = legacy_keyfile
    path = tmp_path / "treasury.enc"
    path.write_text(content)
    storage = FileKeyStorage(str(path), password="legacy password")
    loaded = await storage.load_keypair()
    assert loaded.to_bytes() == keypair.to_bytes()
    assert path.read_text() == content
    await storage.save_keypair(loaded)
    assert path.read_text().startswith("encrypted:v2:")
    assert (await storage.load_keypair()).to_bytes() == keypair.to_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_wrong_password_does_not_leak_secrets(tmp_path, legacy_keyfile, caplog, legacy):
    import json
    from core.payments.exceptions import KeyStorageError

    keypair, content = legacy_keyfile
    path = tmp_path / "treasury.enc"
    if legacy:
        path.write_text(content)
    else:
        await FileKeyStorage(str(path), password="legacy password").save_keypair(keypair)
    with pytest.raises(KeyStorageError) as error:
        await FileKeyStorage(str(path), password="wrong password").load_keypair()
    for secret in (str(keypair), json.dumps(list(keypair.to_bytes())), "wrong password", "legacy password"):
        assert secret not in str(error.value)
        assert secret not in caplog.text
    assert error.value.__suppress_context__


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [
    "encrypted:v2", "encrypted:v2:", "encrypted:v2:AA==:AA==:extra",
    "encrypted:v2:!!!!:AA==", "encrypted:v2:AA==:AA==",
    "encrypted:v2:AAAAAAAAAAAAAAAAAAAAAA==:!!!!",
    "encrypted:v2:AAAAAAAAAAAAAAAAAAAAAA==:AA==",
    "encrypted:v3:AAAAAAAAAAAAAAAAAAAAAA==:AA==",
    "encrypted:!!!!", "encrypted:",
])
async def test_malformed_encrypted_files_fail_closed(tmp_path, content):
    from core.payments.exceptions import KeyStorageError

    path = tmp_path / "treasury.enc"
    path.write_text(content)
    with pytest.raises(KeyStorageError):
        await FileKeyStorage(str(path), password="password").load_keypair()
    assert path.read_text() == content


@pytest.mark.asyncio
async def test_truncated_ciphertext_and_missing_password(tmp_path):
    from core.payments.exceptions import KeyStorageError

    path = tmp_path / "treasury.enc"
    storage = FileKeyStorage(str(path), password="password")
    await storage.save_keypair(Keypair())
    content = path.read_text()
    with pytest.raises(KeyStorageError):
        await FileKeyStorage(str(path)).load_keypair()
    path.write_text(content[:-8])
    with pytest.raises(KeyStorageError):
        await storage.load_keypair()


@pytest.mark.asyncio
async def test_missing_cryptography_never_writes_plaintext(tmp_path, monkeypatch):
    import builtins
    from core.payments.exceptions import KeyStorageError

    path = tmp_path / "treasury.enc"
    storage = FileKeyStorage(str(path), password="password")
    keypair = Keypair()
    await storage.save_keypair(keypair)
    original = path.read_bytes()
    real_import = builtins.__import__

    def without_cryptography(name, *args, **kwargs):
        if name.startswith("cryptography"):
            raise ImportError("sensitive detail must not escape")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_cryptography)
    with pytest.raises(KeyStorageError, match="cryptography package is required"):
        await storage.save_keypair(keypair)
    assert path.read_bytes() == original
    with pytest.raises(KeyStorageError, match="Failed to decrypt keyfile"):
        await storage.load_keypair()
    path.unlink()
    with pytest.raises(KeyStorageError):
        await storage.save_keypair(keypair)
    assert not path.exists()
    plain = FileKeyStorage(str(path))
    await plain.save_keypair(keypair)
    assert (await plain.load_keypair()).to_bytes() == keypair.to_bytes()


def test_v2_uses_expected_kdf_parameters(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf import pbkdf2

    original = pbkdf2.PBKDF2HMAC
    calls = []

    def record_kdf(**kwargs):
        calls.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(pbkdf2, "PBKDF2HMAC", record_kdf)
    storage = FileKeyStorage(str(tmp_path / "unused"))
    encrypted = storage._encrypt("test content", "password")
    assert storage._decrypt(encrypted, "password") == "test content"
    assert len(calls) == 2
    for call in calls:
        assert isinstance(call["algorithm"], hashes.SHA256)
        assert call["length"] == 32
        assert call["iterations"] == 600000
        assert len(call["salt"]) == 16


@pytest.mark.asyncio
async def test_file_errors_suppress_sensitive_exception_details(tmp_path, monkeypatch):
    from core.payments.exceptions import KeyStorageError

    path = tmp_path / "treasury.json"
    path.write_text('["sensitive private data"]')
    storage = FileKeyStorage(str(path))
    with pytest.raises(KeyStorageError) as error:
        await storage.load_keypair()
    assert "sensitive private data" not in str(error.value)
    assert error.value.__suppress_context__

    def fail_open(*args, **kwargs):
        raise OSError("sensitive private data")

    monkeypatch.setattr(os, "open", fail_open)
    with pytest.raises(KeyStorageError) as error:
        await storage.save_keypair(Keypair())
    assert "sensitive private data" not in str(error.value)
    assert error.value.__suppress_context__
