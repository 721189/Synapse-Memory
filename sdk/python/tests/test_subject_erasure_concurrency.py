"""Concurrency and transaction-boundary tests for durable subject erasure."""
import threading
import time
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from synapse_memory.compliance.erasure_receipt import (
    ErasureReceiptSigner,
    verify_signed_receipt,
)
from synapse_memory.compliance.erasure_service import SubjectErasureService
from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring
from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.sqlite_db import SQLiteMemoryStore
from synapse_memory.core.run_trace_store import RunConflictError, RunTraceStore
from synapse_memory.runtime import RunEventType, RunStatus


def _setup_store(tmp_path):
    store = SQLiteMemoryStore(
        str(tmp_path / "erasure-concurrency.sqlite3"),
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
        fail_closed=True,
    )
    keyring = SubjectReferenceKeyring(
        {"v1": b"subject-reference-key-material-32b"},
        "v1",
        tombstone_key=b"stable-tombstone-key-material-32bytes",
    )
    signer = ErasureReceiptSigner("test-key", Ed25519PrivateKey.generate())
    return store, keyring, signer, SubjectErasureService(store, keyring, signer)


def _memory(memory_id, tenant_id, subject_ref, tombstone_ref):
    return {
        "id": memory_id,
        "tenant_id": tenant_id,
        "subject_ref": subject_ref,
        "tombstone_ref": tombstone_ref,
        "content": "synthetic memory for concurrency testing",
        "category": "fact",
        "confidence": 0.9,
        "created_at": 100.0,
        "last_accessed_at": 100.0,
        "access_count": 0,
        "token_cost": 10,
        "embedding": [0.1, 0.2],
        "feedback_multiplier": 1.0,
    }


def test_concurrent_insert_cannot_resurrect_subject_during_erasure(tmp_path, monkeypatch):
    store, keyring, signer, service = _setup_store(tmp_path)
    subject_id = "synthetic-subject-race"
    subject_ref = keyring.derive("tenant-a", subject_id)
    tombstone_ref = keyring.derive_tombstone_ref("tenant-a", subject_id)
    store.insert_memory(_memory("before-erasure", "tenant-a", subject_ref, tombstone_ref))

    transaction_paused = threading.Event()
    release_transaction = threading.Event()
    insert_started = threading.Event()
    outcomes = {}

    original_scrub = service._scrub_trace_evidence

    def pause_inside_erasure(cur, tenant_id, memory_ids, subject_refs):
        transaction_paused.set()
        if not release_transaction.wait(timeout=10):
            raise RuntimeError("test_transaction_release_timeout")
        return original_scrub(cur, tenant_id, memory_ids, subject_refs)

    monkeypatch.setattr(service, "_scrub_trace_evidence", pause_inside_erasure)

    def erase():
        try:
            outcomes["erase"] = service.erase_subject("tenant-a", subject_id)
        except Exception as exc:  # pragma: no cover - assertion reports unexpected error
            outcomes["erase_error"] = exc

    def insert():
        insert_started.set()
        try:
            store.insert_memory(
                _memory("after-erasure", "tenant-a", subject_ref, tombstone_ref)
            )
            outcomes["insert"] = "accepted"
        except Exception as exc:
            outcomes["insert_error"] = exc

    erasure_thread = threading.Thread(target=erase)
    erasure_thread.start()
    assert transaction_paused.wait(timeout=5), "erasure did not reach its transaction boundary"

    insert_thread = threading.Thread(target=insert)
    insert_thread.start()
    assert insert_started.wait(timeout=5)
    # Give the writer time to contend for SQLite's write reservation while
    # erasure still owns BEGIN IMMEDIATE.
    time.sleep(0.1)
    release_transaction.set()

    erasure_thread.join(timeout=10)
    insert_thread.join(timeout=10)
    try:
        assert not erasure_thread.is_alive()
        assert not insert_thread.is_alive()
        assert "erase_error" not in outcomes
        assert outcomes["erase"]["status"] == "COMPLETED"
        assert isinstance(outcomes.get("insert_error"), RuntimeError)
        assert str(outcomes["insert_error"]) == "subject_erased"
        assert store.count_memories("tenant-a") == 0

        with store._get_connection() as conn:
            tombstone = conn.execute(
                "SELECT receipt_hash FROM subject_erasure_tombstones "
                "WHERE tenant_id = ? AND tombstone_ref = ?",
                ("tenant-a", tombstone_ref),
            ).fetchone()
        assert tombstone is not None
        assert tombstone[0] == outcomes["erase"]["receipt_hash"]
        verify_signed_receipt(
            outcomes["erase"]["receipt"], signer._private_key.public_key()
        )
    finally:
        release_transaction.set()
        erasure_thread.join(timeout=1)
        insert_thread.join(timeout=1)
        store.close()


@pytest.mark.parametrize("include_subject_ref", [True, False])
def test_stale_trace_evidence_cannot_be_appended_after_erasure(tmp_path, include_subject_ref):
    store, keyring, signer, service = _setup_store(tmp_path)
    subject_id = "synthetic-subject-stale-trace"
    subject_ref = keyring.derive("tenant-a", subject_id)
    tombstone_ref = keyring.derive_tombstone_ref("tenant-a", subject_id)
    store.insert_memory(_memory("erased-before-trace", "tenant-a", subject_ref, tombstone_ref))
    traces = RunTraceStore(store, require_subject_attribution=True)
    traces.create_run("tenant-a", "stale-trace-run")
    traces.append_event("tenant-a", "stale-trace-run", {
        "schema_version": 1,
        "event_id": "stale-trace-start",
        "run_id": "stale-trace-run",
        "event_type": RunEventType.RUN_STARTED.value,
        "timestamp": 100.0,
        "run_status": RunStatus.RUNNING.value,
    })

    result = service.erase_subject("tenant-a", subject_id)
    assert result["status"] == "COMPLETED"

    stale_retrieval = {
        "schema_version": 1,
        "event_id": "stale-retrieval-after-erasure",
        "run_id": "stale-trace-run",
        "event_type": RunEventType.MEMORY_RETRIEVAL.value,
        "timestamp": 101.0,
        "run_status": RunStatus.RUNNING.value,
        "retrieval_id": "stale-retrieval",
        "memory_evidence": [{
            "memory_id": "erased-before-trace",
            **({"subject_ref": subject_ref} if include_subject_ref else {}),
            "rank": 1,
        }],
    }
    try:
        with pytest.raises(RunConflictError, match="missing memory or mismatched subject"):
            traces.append_event("tenant-a", "stale-trace-run", stale_retrieval)
        events = traces.list_events("tenant-a", "stale-trace-run")
        assert all(event["event_type"] != RunEventType.MEMORY_RETRIEVAL.value for event in events)
    finally:
        store.close()


def test_tombstone_and_memory_deletion_roll_back_if_tombstone_insert_fails(tmp_path):
    store, keyring, signer, service = _setup_store(tmp_path)
    subject_id = "synthetic-subject-rollback"
    subject_ref = keyring.derive("tenant-a", subject_id)
    tombstone_ref = keyring.derive_tombstone_ref("tenant-a", subject_id)
    store.insert_memory(_memory("rollback-memory", "tenant-a", subject_ref, tombstone_ref))

    try:
        with store._get_connection() as conn:
            conn.execute(
                """
                CREATE TRIGGER reject_test_tombstone
                BEFORE INSERT ON subject_erasure_tombstones
                BEGIN
                    SELECT RAISE(ABORT, 'injected tombstone write failure');
                END;
                """
            )
            conn.commit()

        result = service.erase_subject("tenant-a", subject_id)

        assert result["status"] == "PARTIAL"
        verify_signed_receipt(result["receipt"], signer._private_key.public_key())
        assert result["receipt"]["payload"]["error_codes"] == ["operation_failed"]
        assert store.count_memories("tenant-a") == 1

        with store._get_connection() as conn:
            tombstones = conn.execute(
                "SELECT COUNT(*) FROM subject_erasure_tombstones "
                "WHERE tenant_id = ? AND tombstone_ref = ?",
                ("tenant-a", tombstone_ref),
            ).fetchone()[0]
            receipts = conn.execute(
                "SELECT payload_json FROM erasure_receipts WHERE tenant_id = ?",
                ("tenant-a",),
            ).fetchall()

        assert tombstones == 0
        assert len(receipts) == 1
        assert '"status":"PARTIAL"' in receipts[0][0]
    finally:
        store.close()


def test_erasure_tombstone_is_tenant_scoped(tmp_path):
    store, keyring, signer, service = _setup_store(tmp_path)
    subject_id = "synthetic-subject-tenant-isolation"
    ref_a = keyring.derive("tenant-a", subject_id)
    ref_b = keyring.derive("tenant-b", subject_id)
    tombstone_a = keyring.derive_tombstone_ref("tenant-a", subject_id)
    tombstone_b = keyring.derive_tombstone_ref("tenant-b", subject_id)
    store.insert_memory(_memory("tenant-a-memory", "tenant-a", ref_a, tombstone_a))
    store.insert_memory(_memory("tenant-b-memory", "tenant-b", ref_b, tombstone_b))

    try:
        result = service.erase_subject("tenant-a", subject_id)
        assert result["status"] == "COMPLETED"
        assert store.count_memories("tenant-a") == 0
        assert store.count_memories("tenant-b") == 1
        with pytest.raises(RuntimeError, match="subject_erased"):
            store.insert_memory(
                _memory("tenant-a-replay", "tenant-a", ref_a, tombstone_a)
            )
        store.insert_memory(
            _memory("tenant-b-new", "tenant-b", ref_b, tombstone_b)
        )
        assert store.count_memories("tenant-b") == 2
    finally:
        store.close()
