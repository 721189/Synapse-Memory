"""Strict validation for external encryption-key providers."""

import base64
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from synapse_memory.core.encryption import _kms_loader_aws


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
