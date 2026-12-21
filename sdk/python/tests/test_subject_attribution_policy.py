import pytest
from fastapi import HTTPException

import synapse_memory.api.fastapi_server as server
from synapse_memory.compliance.erasure_receipt import ErasureReceiptSigner
from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring


def _keyring():
    return SubjectReferenceKeyring(
        {"v1": b"subject-reference-key-material-32b"},
        "v1",
        tombstone_key=b"stable-tombstone-key-material-32bytes",
    )


def test_generic_mode_does_not_require_subject_or_signing_configuration():
    server._validate_subject_attribution_configuration(False, None, None)


def test_strict_mode_requires_subject_reference_and_tombstone_keys():
    with pytest.raises(RuntimeError, match="SYNAPSE_SUBJECT_REF_KEYS"):
        server._validate_subject_attribution_configuration(True, None, None)


def test_strict_mode_requires_receipt_signing_key():
    with pytest.raises(RuntimeError, match="SYNAPSE_ERASURE_SIGNING_KEY"):
        server._validate_subject_attribution_configuration(True, _keyring(), None)


def test_strict_mode_accepts_complete_erasure_configuration():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    signer = ErasureReceiptSigner(
        "test-key",
        Ed25519PrivateKey.generate(),
    )
    server._validate_subject_attribution_configuration(True, _keyring(), signer)


def test_strict_mode_rejects_api_ingestion_without_subject_id(monkeypatch):
    monkeypatch.setattr(server, "REQUIRE_SUBJECT_ATTRIBUTION", True)
    monkeypatch.setattr(server, "resolve_tenant", lambda principal, requested: "tenant-test")

    payload = server.IngestRequest(content="synthetic unclassified data")
    with pytest.raises(HTTPException) as raised:
        server.ingest_memory(None, payload, None)

    assert raised.value.status_code == 422
    assert "subject_id is required" in raised.value.detail
