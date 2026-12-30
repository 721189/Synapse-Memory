import pytest
from fastapi import HTTPException

import synapse_memory.api.fastapi_server as server
from synapse_memory.compliance.erasure_receipt import ErasureReceiptSigner
from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring


def _patch_action_audit_callback(monkeypatch, calls):
    """Capture route-level audit intent without opening a real database."""
    def factory(request, principal, tenant_id, action, resource, audit_status):
        def write(_connection, outcome):
            status_value = audit_status(outcome) if callable(audit_status) else audit_status
            calls.append({
                "actor_key_id": principal.key_id,
                "tenant_id": tenant_id,
                "action": action,
                "resource": resource,
                "status": status_value,
            })
        return write

    monkeypatch.setattr(server, "_transactional_action_audit_callback", factory)


def _keyring():
    return SubjectReferenceKeyring(
        {"v1": b"subject-reference-key-material-32b"},
        "v1",
        tombstone_key=b"stable-tombstone-key-material-32bytes",
    )




def test_destructive_action_audit_uses_route_template_and_generic_resource(monkeypatch):
    from types import SimpleNamespace

    db_path = "/tmp/synapse-shared-audit-test.db"

    class RecordingSecurityManager:
        _is_postgres = False

        def __init__(self):
            self.calls = []
            self.db_path = db_path

        def log_audit_action(self, **kwargs):
            self.calls.append(kwargs)
            return True

    audit = RecordingSecurityManager()
    monkeypatch.setattr(server, "ACTIVE_BACKEND", "sqlite")
    monkeypatch.setattr(server, "store", SimpleNamespace(db_path=db_path))
    monkeypatch.setattr(server, "security_manager", audit)

    concrete_id = "mem-secret-123"
    request = SimpleNamespace(
        scope={"route": SimpleNamespace(path="/api/memories/{memory_id}")},
        url=SimpleNamespace(path=f"/api/memories/{concrete_id}"),
        client=SimpleNamespace(host="127.0.0.1"),
    )
    principal = SimpleNamespace(key_id="key-test")
    connection = object()

    callback = server._transactional_action_audit_callback(
        request,
        principal,
        "tenant-test",
        "MEMORY_ROW_DELETE",
        "memory",
        "SUCCESS",
    )
    callback(connection, True)

    assert len(audit.calls) == 1
    recorded = audit.calls[0]
    assert recorded["route"] == "/api/memories/{memory_id}"
    assert recorded["resource"] == "memory"
    assert recorded["connection"] is connection
    assert recorded["transaction_managed"] is True
    assert concrete_id not in repr(recorded)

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


def test_explicit_false_manager_flag_cannot_disable_strict_deployment_policy(monkeypatch):
    from synapse_memory.core.memory_manager import MemoryManager

    monkeypatch.setenv("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION", "true")
    manager = MemoryManager(
        store=None,
        embedder=None,
        require_subject_attribution=False,
    )
    assert manager.require_subject_attribution is True


@pytest.mark.parametrize("value", ["", "0", "false", "no", "off"])
def test_strict_attribution_boolean_parser_accepts_false_values(monkeypatch, value):
    from synapse_memory.core.runtime_config import parse_bool_env

    monkeypatch.setenv("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION", value)
    assert parse_bool_env("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION") is False


@pytest.mark.parametrize("value", ["1", "true", "yes", "on"])
def test_strict_attribution_boolean_parser_accepts_true_values(monkeypatch, value):
    from synapse_memory.core.runtime_config import parse_bool_env

    monkeypatch.setenv("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION", value)
    assert parse_bool_env("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION") is True


def test_strict_attribution_boolean_parser_rejects_typos(monkeypatch):
    from synapse_memory.core.runtime_config import parse_bool_env
    from synapse_memory.core.memory_manager import MemoryManager

    monkeypatch.setenv("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION", "treu")
    with pytest.raises(RuntimeError, match="must be a boolean value"):
        parse_bool_env("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION")
    with pytest.raises(RuntimeError, match="must be a boolean value"):
        MemoryManager(store=None, embedder=None)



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



def test_legacy_gdpr_delete_does_not_claim_subject_erasure(monkeypatch):
    from types import SimpleNamespace

    class FakeStore:
        def clear_memories(self, tenant_id, audit_callback=None):
            assert tenant_id == "tenant-test"
            if audit_callback is not None:
                audit_callback(object(), 7)
            return 7

    class FakeSecurityManager:
        def __init__(self):
            self.calls = []

        def log_audit_action(self, **kwargs):
            self.calls.append(kwargs)

    audit = FakeSecurityManager()
    _patch_action_audit_callback(monkeypatch, audit.calls)
    monkeypatch.setattr(server, "store", FakeStore())
    monkeypatch.setattr(server, "security_manager", audit)
    monkeypatch.setattr(server, "resolve_tenant", lambda principal, requested: "tenant-test")

    response = server.gdpr_delete(
        None,
        {},
        SimpleNamespace(key_id="test-key", tenant_id="tenant-test"),
    )
    data = response["data"]
    assert data["status"] == "MEMORIES_CLEARED"
    assert data["deleted_count"] == 7
    assert data["subject_erasure_completed"] is False
    assert data["trace_evidence_scrubbed"] is False
    assert data["reingestion_blocked"] is False
    assert data["signed_receipt_issued"] is False
    assert audit.calls[0]["action"] == "LEGACY_TENANT_MEMORY_CLEAR"



def test_strict_bulk_ingestion_preflights_all_items_before_writing(monkeypatch):
    from types import SimpleNamespace

    class FakeManager:
        def __init__(self):
            self.calls = []

        def ingest_with_deduplication(self, **kwargs):
            self.calls.append(kwargs)
            return "mem_unexpected", "CREATED", 1

    manager = FakeManager()
    monkeypatch.setattr(server, "REQUIRE_SUBJECT_ATTRIBUTION", True)
    monkeypatch.setattr(server, "resolve_tenant", lambda principal, requested: "tenant-test")
    monkeypatch.setattr(server, "manager", manager)
    payload = server.BulkIngestRequest(items=[
        {"content": "valid first item", "subject_id": "opaque-one"},
        {"content": "invalid later item"},
    ])
    with pytest.raises(HTTPException) as raised:
        server.bulk_ingest(None, payload, SimpleNamespace(key_id="test-key"))
    assert raised.value.status_code == 422
    assert "subject_id is required for every bulk item" in raised.value.detail
    assert manager.calls == []


def test_bulk_ingestion_derives_subject_refs_per_item(monkeypatch):
    from types import SimpleNamespace

    class FakeKeyring:
        def derive(self, tenant_id, subject_id):
            return f"v1:{tenant_id}:{subject_id}"

        def derive_tombstone_ref(self, tenant_id, subject_id):
            return f"t1:{tenant_id}:{subject_id}"

    class FakeManager:
        def __init__(self):
            self.calls = []

        def ingest_with_deduplication(self, **kwargs):
            self.calls.append(kwargs)
            return f"mem_{len(self.calls)}", "CREATED", 4

    manager = FakeManager()
    monkeypatch.setattr(server, "REQUIRE_SUBJECT_ATTRIBUTION", False)
    monkeypatch.setattr(server, "resolve_tenant", lambda principal, requested: "tenant-test")
    monkeypatch.setattr(server, "subject_ref_keyring", FakeKeyring())
    monkeypatch.setattr(server, "manager", manager)
    payload = server.BulkIngestRequest(items=[
        {"content": "subject one", "subject_id": "opaque-one"},
        {"content": "subject two", "subject_id": "opaque-two"},
    ])
    response = server.bulk_ingest(None, payload, SimpleNamespace(key_id="test-key"))
    assert response["data"]["ingested"] == 2
    assert [call["subject_ref"] for call in manager.calls] == [
        "v1:tenant-test:opaque-one",
        "v1:tenant-test:opaque-two",
    ]
    assert [call["tombstone_ref"] for call in manager.calls] == [
        "t1:tenant-test:opaque-one",
        "t1:tenant-test:opaque-two",
    ]



def test_single_memory_delete_discloses_memory_only_scope(monkeypatch):
    from types import SimpleNamespace

    class FakeStore:
        def __init__(self):
            self.calls = []

        def delete_memory(self, memory_id, tenant_id, audit_callback=None):
            self.calls.append((memory_id, tenant_id))
            if audit_callback is not None:
                audit_callback(object(), True)
            return True

    class FakeSecurityManager:
        def __init__(self):
            self.calls = []

        def log_audit_action(self, **kwargs):
            self.calls.append(kwargs)

    store = FakeStore()
    audit = FakeSecurityManager()
    _patch_action_audit_callback(monkeypatch, audit.calls)
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "security_manager", audit)
    monkeypatch.setattr(server, "resolve_tenant", lambda principal, requested: "tenant-test")

    response = server.delete_memory(
        None, "mem-test", None,
        SimpleNamespace(key_id="key-test", tenant_id="tenant-test"),
    )
    assert response["data"]["status"] == "DELETED"
    assert response["data"]["scope"] == "memory_row_only"
    assert response["data"]["subject_erasure_completed"] is False
    assert response["data"]["trace_evidence_scrubbed"] is False
    assert response["data"]["signed_receipt_issued"] is False
    assert store.calls == [("mem-test", "tenant-test")]
    assert audit.calls[0]["action"] == "MEMORY_ROW_DELETE"


def test_tenant_memory_clear_discloses_it_is_not_subject_erasure(monkeypatch):
    from types import SimpleNamespace

    class FakeStore:
        def clear_memories(self, tenant_id, audit_callback=None):
            assert tenant_id == "tenant-test"
            if audit_callback is not None:
                audit_callback(object(), 12)
            return 12

    class FakeSecurityManager:
        def __init__(self):
            self.calls = []

        def log_audit_action(self, **kwargs):
            self.calls.append(kwargs)

    audit = FakeSecurityManager()
    _patch_action_audit_callback(monkeypatch, audit.calls)
    monkeypatch.setattr(server, "store", FakeStore())
    monkeypatch.setattr(server, "security_manager", audit)
    monkeypatch.setattr(server, "resolve_tenant", lambda principal, requested: "tenant-test")

    response = server.clear_memories(
        None, {},
        SimpleNamespace(key_id="key-test", tenant_id="tenant-test"),
    )
    assert response["data"]["status"] == "CLEARED"
    assert response["data"]["deleted_count"] == 12
    assert response["data"]["scope"] == "tenant_memory_store_only"
    assert response["data"]["subject_erasure_completed"] is False
    assert response["data"]["trace_evidence_scrubbed"] is False
    assert response["data"]["reingestion_blocked"] is False
    assert response["data"]["signed_receipt_issued"] is False
    assert audit.calls[0]["status"] == "MEMORY_STORE_ONLY"


def test_agent_run_delete_discloses_trace_only_scope(monkeypatch):
    from types import SimpleNamespace

    class FakeTraceStore:
        def delete_run(self, tenant_id, run_id, audit_callback=None):
            assert tenant_id == "tenant-test"
            if audit_callback is not None:
                audit_callback(object(), True)
            return True

    _patch_action_audit_callback(monkeypatch, [])
    monkeypatch.setattr(server, "run_trace_store", FakeTraceStore())
    monkeypatch.setattr(server, "resolve_tenant", lambda principal, requested: "tenant-test")
    response = server.delete_agent_run(
        None, "run-test", None,
        SimpleNamespace(key_id="key-test", tenant_id="tenant-test"),
    )
    assert response["data"]["status"] == "DELETED"
    assert response["data"]["scope"] == "agent_run_trace_only"
    assert response["data"]["subject_erasure_completed"] is False
    assert response["data"]["signed_receipt_issued"] is False



def test_subject_erasure_audit_persists_receipt_hash_without_raw_subject_id(tmp_path, caplog):
    import json

    from synapse_memory.core.auth import SecurityManager

    manager = SecurityManager(
        db_path=str(tmp_path / "subject-erasure-audit.sqlite3"),
        fail_closed=True,
    )
    receipt_hash = "a" * 64
    try:
        persisted = manager.log_audit_action(
            actor_key_id="key-audit-test",
            tenant_id="tenant-audit-test",
            action="SUBJECT_ERASURE",
            resource="receipt-audit-test",
            status="COMPLETED",
            metadata={
                "receipt_hash": receipt_hash,
                "subject_id": "raw-subject-must-not-be-persisted",
            },
            route="/api/memories/erase-subject",
            client_ip="127.0.0.1",
            force_flush=True,
        )
        assert persisted is True
        rows = manager.get_audit_logs(limit=10, tenant_id="tenant-audit-test")
        assert len(rows) == 1
        assert rows[0]["action"] == "SUBJECT_ERASURE"
        assert rows[0]["outcome"] == "SUBJECT_ERASURE:COMPLETED:subject"
        assert "receipt-audit-test" not in rows[0]["outcome"]
        assert json.loads(rows[0]["metadata_json"]) == {"receipt_hash": receipt_hash}
        assert "raw-subject-must-not-be-persisted" not in rows[0]["metadata_json"]
        assert "raw-subject-must-not-be-persisted" not in caplog.text
    finally:
        manager.close()



def test_single_subject_ingestion_persists_key_binding_before_write(monkeypatch):
    from types import SimpleNamespace

    events = []

    class FakeManager:
        def verify_subject_key_binding(self, tenant_id):
            events.append(("verify", tenant_id))

        def ingest_with_deduplication(self, **kwargs):
            events.append(("write", kwargs["tenant_id"], kwargs["subject_ref"]))
            return "memory-key-binding", "CREATED", 1

    monkeypatch.setattr(server, "manager", FakeManager())
    monkeypatch.setattr(server, "erasure_service", object())
    monkeypatch.setattr(server, "subject_ref_keyring", _keyring())
    monkeypatch.setattr(server, "resolve_tenant", lambda principal, requested: "tenant-binding-test")
    monkeypatch.setattr(server, "can_assign_memory_trust", lambda principal, trust: True)

    payload = SimpleNamespace(
        content="synthetic subject-attributed memory",
        tenant_id=None,
        subject_id="subject-binding-test",
        trust_level="unverified",
        category="interaction",
        confidence=0.9,
        source_type="user",
        source_id=None,
        observed_at=None,
        valid_from=None,
        valid_until=None,
    )
    response = server.ingest_memory(None, payload, SimpleNamespace(key_id="test-key"))

    assert response["data"]["id"] == "memory-key-binding"
    assert events[0] == ("verify", "tenant-binding-test")
    assert events[1][0:2] == ("write", "tenant-binding-test")
    assert events[1][2].startswith("v1:")


def test_subject_write_key_binding_mismatch_is_fail_closed(monkeypatch):
    class FakeManager:
        def verify_subject_key_binding(self, tenant_id):
            assert tenant_id == "tenant-key-rotated"
            from synapse_memory.compliance.erasure_service import ErasureOperationError
            raise ErasureOperationError("tombstone_key_mismatch")

    monkeypatch.setattr(server, "manager", FakeManager())
    monkeypatch.setattr(server, "erasure_service", object())
    with pytest.raises(HTTPException) as raised:
        server._verify_subject_erasure_key_binding("tenant-key-rotated")
    assert raised.value.status_code == 503
    assert "Restore the original key" in raised.value.detail



def test_strict_memory_manager_requires_tombstone_key_continuity_verifier():
    from synapse_memory.core.memory_manager import MemoryManager

    manager = MemoryManager(
        store=None,
        embedder=None,
        require_subject_attribution=True,
    )
    with pytest.raises(ValueError, match="key continuity verifier is required"):
        manager.ingest_with_deduplication(
            content="synthetic attributed manager write",
            tenant_id="tenant-manager-key-guard",
            subject_ref="v1:" + ("a" * 64),
            tombstone_ref="t1:" + ("b" * 64),
        )



def test_memory_manager_caches_successful_tenant_key_binding_check():
    from synapse_memory.core.memory_manager import MemoryManager

    class FakeErasureService:
        def __init__(self):
            self.tenants = []

        def verify_tombstone_key_continuity(self, tenant_id):
            self.tenants.append(tenant_id)

    service = FakeErasureService()
    manager = MemoryManager(
        store=None,
        embedder=None,
        require_subject_attribution=True,
        subject_erasure_service=service,
    )
    manager.verify_subject_key_binding("tenant-cache-test")
    manager.verify_subject_key_binding("tenant-cache-test")
    assert service.tenants == ["tenant-cache-test"]


def test_memory_delete_endpoint_returns_conflict_for_subject_attributed_row(monkeypatch):
    from types import SimpleNamespace
    from synapse_memory.core.exceptions import SubjectErasureRequiredError

    class FakeStore:
        def delete_memory(self, memory_id, tenant_id, audit_callback=None):
            raise SubjectErasureRequiredError("internal guard detail")

    monkeypatch.setattr(server, "store", FakeStore())
    monkeypatch.setattr(server, "resolve_tenant", lambda principal, requested: "tenant-test")
    with pytest.raises(HTTPException) as raised:
        server.delete_memory(
            None, "mem-subject", None,
            SimpleNamespace(key_id="test-key", tenant_id="tenant-test"),
        )
    assert raised.value.status_code == 409
    assert "subject-erasure endpoint" in raised.value.detail
    assert "internal guard detail" not in raised.value.detail


def test_bulk_clear_endpoint_returns_conflict_for_subject_attributed_rows(monkeypatch):
    from types import SimpleNamespace
    from synapse_memory.core.exceptions import SubjectErasureRequiredError

    class FakeStore:
        def clear_memories(self, tenant_id, audit_callback=None):
            raise SubjectErasureRequiredError("internal guard detail")

    monkeypatch.setattr(server, "store", FakeStore())
    monkeypatch.setattr(server, "resolve_tenant", lambda principal, requested: "tenant-test")
    with pytest.raises(HTTPException) as raised:
        server.clear_memories(
            None, None,
            SimpleNamespace(key_id="test-key", tenant_id="tenant-test"),
        )
    assert raised.value.status_code == 409
    assert "subject-attributed records" in raised.value.detail
    assert "internal guard detail" not in raised.value.detail


def test_legacy_gdpr_clear_endpoint_returns_conflict_for_subject_attributed_rows(monkeypatch):
    from types import SimpleNamespace
    from synapse_memory.core.exceptions import SubjectErasureRequiredError

    class FakeStore:
        def clear_memories(self, tenant_id, audit_callback=None):
            raise SubjectErasureRequiredError("internal guard detail")

    monkeypatch.setattr(server, "store", FakeStore())
    monkeypatch.setattr(server, "resolve_tenant", lambda principal, requested: "tenant-test")
    with pytest.raises(HTTPException) as raised:
        server.gdpr_delete(
            None, {},
            SimpleNamespace(key_id="test-key", tenant_id="tenant-test"),
        )
    assert raised.value.status_code == 409
    assert "subject-attributed records" in raised.value.detail
    assert "internal guard detail" not in raised.value.detail


def test_capacity_pruning_preserves_subject_attributed_rows_for_erasure():
    from synapse_memory.core.memory_manager import MemoryManager

    class FakeStore:
        def get_all_memories(self, tenant_id=None, include_superseded=False):
            return [{
                "id": "subject-memory",
                "tenant_id": "tenant-test",
                "subject_ref": "v1:" + "a" * 64,
            }]

        def delete_memory(self, memory_id, tenant_id=None):
            raise AssertionError("capacity pruning must not hard-delete attributed rows")

    manager = MemoryManager(store=FakeStore(), embedder=None)
    manager.pruner.run_pruning = lambda memories: ["subject-memory"]
    assert manager.auto_prune_store(tenant_id="tenant-test") == 0
