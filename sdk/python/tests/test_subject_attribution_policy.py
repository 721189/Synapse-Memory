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



def test_strict_mode_rejects_unattributed_direct_manager_ingestion():
    from synapse_memory.core.memory_manager import MemoryManager

    manager = MemoryManager(
        store=None,
        embedder=None,
        require_subject_attribution=True,
    )
    with pytest.raises(ValueError, match="subject_ref and tombstone_ref are required"):
        manager.ingest_with_deduplication("synthetic unclassified data")


def test_manager_inherits_strict_policy_from_environment(monkeypatch):
    from synapse_memory.core.memory_manager import MemoryManager

    monkeypatch.setenv("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION", "true")
    manager = MemoryManager(store=None, embedder=None)
    assert manager.require_subject_attribution is True



def _unattributed_memory():
    return {
        "id": "mem_unattributed",
        "tenant_id": "tenant-test",
        "content": "synthetic test memory",
        "category": "fact",
        "confidence": 0.9,
        "created_at": 1.0,
        "token_cost": 4,
        "embedding": [0.1, 0.2],
    }


def test_strict_mode_rejects_unattributed_direct_sqlite_store_write(monkeypatch):
    from synapse_memory.core.sqlite_db import SQLiteMemoryStore

    monkeypatch.setenv("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION", "true")
    store = SQLiteMemoryStore(":memory:")
    try:
        with pytest.raises(ValueError, match="subject_ref and tombstone_ref are required"):
            store.insert_memory(_unattributed_memory())
        assert store.count_memories("tenant-test") == 0
    finally:
        store.close()


def test_strict_mode_rejects_unattributed_postgres_store_write_before_fallback(monkeypatch):
    from synapse_memory.core.pgvector_db import PGVectorMemoryStore

    monkeypatch.setenv("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION", "true")
    store = object.__new__(PGVectorMemoryStore)
    with pytest.raises(ValueError, match="subject_ref and tombstone_ref are required"):
        store.insert_memory(_unattributed_memory())


def test_sqlite_store_rejects_unversioned_subject_reference_with_valid_tombstone():
    from synapse_memory.core.sqlite_db import SQLiteMemoryStore

    store = SQLiteMemoryStore(":memory:")
    memory = _unattributed_memory()
    memory["subject_ref"] = "raw-user-id"
    memory["tombstone_ref"] = "t1:" + ("b" * 64)
    try:
        with pytest.raises(ValueError, match="subject_ref must be a versioned HMAC reference"):
            store.insert_memory(memory)
        assert store.count_memories("tenant-test") == 0
    finally:
        store.close()


def test_postgres_store_rejects_unversioned_subject_reference_before_fallback():
    from synapse_memory.core.pgvector_db import PGVectorMemoryStore

    store = object.__new__(PGVectorMemoryStore)
    memory = _unattributed_memory()
    memory["subject_ref"] = "raw-user-id"
    memory["tombstone_ref"] = "t1:" + ("b" * 64)
    with pytest.raises(ValueError, match="subject_ref must be a versioned HMAC reference"):
        store.insert_memory(memory)


def test_subject_identifier_validation_rejects_nul_and_oversized_utf8_values():
    from pydantic import ValidationError

    invalid_values = ("\x00", "é" * 513)
    model_inputs = (
        (server.IngestRequest, lambda value: {"content": "test", "subject_id": value}),
        (server.QueryRequest, lambda value: {"prompt": "test", "subject_id": value}),
        (server.SubjectErasureRequest, lambda value: {"subject_id": value}),
    )
    for model, build_input in model_inputs:
        for value in invalid_values:
            with pytest.raises(ValidationError, match="subject_id"):
                model(**build_input(value))
