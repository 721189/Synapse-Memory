"""Strict validation for external encryption-key providers."""

import base64
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cryptography.fernet import Fernet

from synapse_memory.core.encryption import (
    FernetEncryptionProvider,
    _kms_loader_aws,
)
from synapse_memory.core.sqlite_db import SQLiteMemoryStore


def _install_kms_stub(monkeypatch, plaintext):
    kms = Mock()
    kms.decrypt.return_value = {"Plaintext": plaintext}
    client_factory = Mock(return_value=kms)
    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=client_factory))
    for name in ("SYNAPSE_KMS_REGION", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    return kms, client_factory


def test_aws_kms_loader_accepts_exact_32_byte_fernet_secret(monkeypatch):
    raw_key = bytes(range(32))
    kms, client_factory = _install_kms_stub(monkeypatch, raw_key)
    ciphertext = b"synthetic-kms-ciphertext"

    loaded = _kms_loader_aws(base64.b64encode(ciphertext).decode("ascii"))

    assert loaded == base64.urlsafe_b64encode(raw_key)
    client_factory.assert_called_once_with("kms")
    kms.decrypt.assert_called_once_with(CiphertextBlob=ciphertext)


@pytest.mark.parametrize("reference", ["", "   ", "%%%", "YW Jj", "!!!!"])
def test_aws_kms_loader_rejects_empty_or_malformed_ciphertext(monkeypatch, reference):
    kms, client_factory = _install_kms_stub(monkeypatch, b"x" * 32)

    with pytest.raises(RuntimeError, match="SYNAPSE_KMS_KEY_REF"):
        _kms_loader_aws(reference)

    client_factory.assert_not_called()
    kms.decrypt.assert_not_called()


@pytest.mark.parametrize("plaintext", [b"", b"x" * 31, b"x" * 33, b"x" * 64])
def test_aws_kms_loader_rejects_non_32_byte_plaintext(monkeypatch, plaintext):
    _install_kms_stub(monkeypatch, plaintext)
    reference = base64.b64encode(b"synthetic-kms-ciphertext").decode("ascii")

    with pytest.raises(RuntimeError, match="exactly 32 bytes"):
        _kms_loader_aws(reference)


@pytest.mark.parametrize("plaintext", [None, "not-bytes", 123])
def test_aws_kms_loader_rejects_non_byte_plaintext(monkeypatch, plaintext):
    _install_kms_stub(monkeypatch, plaintext)
    reference = base64.b64encode(b"synthetic-kms-ciphertext").decode("ascii")

    with pytest.raises(RuntimeError, match="exactly 32 bytes"):
        _kms_loader_aws(reference)


def test_ordered_keyring_decrypts_fallback_and_reencrypts_idempotently(monkeypatch, tmp_path):
    active_key = Fernet.generate_key()
    legacy_key = Fernet.generate_key()
    legacy_provider = FernetEncryptionProvider(key=legacy_key)

    monkeypatch.setenv(
        "SYNAPSE_ENCRYPTION_KEYS",
        f"{active_key.decode('ascii')},{legacy_key.decode('ascii')}",
    )
    monkeypatch.setenv("SYNAPSE_KEY_FILE", str(tmp_path / "unused-development-key"))

    provider = FernetEncryptionProvider()
    legacy_ciphertext = legacy_provider.encrypt("synthetic legacy memory")

    assert provider.decrypt(legacy_ciphertext) == "synthetic legacy memory"
    assert provider.key == active_key
    assert len(provider.key_fingerprints) == 2
    assert provider.active_key_fingerprint == provider.key_fingerprints[0]

    rotated, changed = provider.reencrypt(legacy_ciphertext)
    assert changed is True
    assert rotated != legacy_ciphertext
    assert Fernet(active_key).decrypt(rotated.encode("ascii")).decode("utf-8") == (
        "synthetic legacy memory"
    )
    with pytest.raises(ValueError, match="invalid key or payload"):
        legacy_provider.decrypt(rotated)

    retried, changed_again = provider.reencrypt(rotated)
    assert changed_again is False
    assert retried == rotated

    unknown_key_provider = FernetEncryptionProvider(key=Fernet.generate_key())
    unknown_ciphertext = unknown_key_provider.encrypt("unknown key material")
    with pytest.raises(ValueError, match="not readable"):
        provider.reencrypt(unknown_ciphertext)

    single_key_provider = FernetEncryptionProvider(key=active_key)
    with pytest.raises(ValueError, match="not readable"):
        single_key_provider.reencrypt(unknown_ciphertext)


def test_encryption_keyring_rejects_empty_duplicate_and_invalid_keys(monkeypatch):
    monkeypatch.setenv("SYNAPSE_ENCRYPTION_KEYS", "valid-looking,")
    with pytest.raises(RuntimeError, match="empty key entry"):
        FernetEncryptionProvider()

    key = Fernet.generate_key()
    with pytest.raises(ValueError, match="Duplicate keys"):
        FernetEncryptionProvider(keys=[key, key])

    with pytest.raises(ValueError, match="valid urlsafe-base64 Fernet key"):
        FernetEncryptionProvider(key=b"not-a-fernet-key")


def test_sqlite_default_store_uses_full_keyring_for_legacy_reads_and_new_writes(
    monkeypatch, tmp_path
):
    database_path = tmp_path / "keyring-compatibility.db"
    legacy_key = Fernet.generate_key()
    active_key = Fernet.generate_key()

    legacy_store = SQLiteMemoryStore(
        db_path=str(database_path),
        encryption_provider=FernetEncryptionProvider(key=legacy_key),
    )
    legacy_store.insert_memory(
        {
            "id": "legacy-keyring-row",
            "content": "synthetic legacy database content",
            "category": "private",
            "confidence": 1.0,
            "created_at": 100.0,
            "token_cost": 10,
            "embedding": [0.1, 0.2, 0.3],
        }
    )
    legacy_store.close()

    monkeypatch.setenv(
        "SYNAPSE_ENCRYPTION_KEYS",
        f"{active_key.decode('ascii')},{legacy_key.decode('ascii')}",
    )
    monkeypatch.setenv("SYNAPSE_KEY_FILE", str(tmp_path / "unused-development-key"))
    store = SQLiteMemoryStore(db_path=str(database_path))
    try:
        legacy_row = store.get_memory_by_id("legacy-keyring-row")
        assert legacy_row is not None
        assert legacy_row["content"] == "synthetic legacy database content"

        store.insert_memory(
            {
                "id": "active-keyring-row",
                "content": "synthetic active-key database content",
                "category": "private",
                "confidence": 1.0,
                "created_at": 101.0,
                "token_cost": 10,
                "embedding": [0.3, 0.2, 0.1],
            }
        )

        import sqlite3

        connection = sqlite3.connect(str(database_path))
        try:
            raw = connection.execute(
                "SELECT content FROM memories WHERE id = ?",
                ("active-keyring-row",),
            ).fetchone()[0]
        finally:
            connection.close()

        assert Fernet(active_key).decrypt(raw.encode("ascii")).decode("utf-8") == (
            "synthetic active-key database content"
        )
    finally:
        store.close()
