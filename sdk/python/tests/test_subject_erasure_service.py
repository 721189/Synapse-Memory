import json
import pytest
from datetime import datetime, timezone

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from synapse_memory.compliance.erasure_receipt import (
    ErasureReceiptSigner,
    verify_signed_receipt,
)
from synapse_memory.compliance.erasure_service import SubjectErasureService
from synapse_memory.core.migrations_v21 import m21_memory_lineage_guard_sqlite
from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring
from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.run_trace_store import RunConflictError, RunTraceStore
from synapse_memory.core.sqlite_db import SQLiteMemoryStore
from synapse_memory.runtime import RunEventType, RunStatus


def _memory(memory_id, tenant_id, subject_ref, tombstone_ref):
    return {
        "id": memory_id,
        "tenant_id": tenant_id,
        "subject_ref": subject_ref,
        "tombstone_ref": tombstone_ref,
        "content": "synthetic memory for erasure testing",
        "category": "fact",
        "confidence": 0.9,
        "created_at": 100.0,
        "last_accessed_at": 100.0,
        "access_count": 0,
        "token_cost": 10,
        "embedding": [0.1, 0.2],
        "feedback_multiplier": 1.0,
    }


def _retrieval_trace(traces, tenant_id, run_id, memory_id, subject_ref=None):
    traces.create_run(tenant_id, run_id)
    traces.append_event(tenant_id, run_id, {
        "schema_version": 1,
        "event_id": "evt_started",
        "run_id": run_id,
        "event_type": RunEventType.RUN_STARTED.value,
        "timestamp": datetime.now(timezone.utc),
        "run_status": RunStatus.RUNNING.value,
    })
    traces.append_event(tenant_id, run_id, {
        "schema_version": 1,
        "event_id": "evt_retrieval",
        "run_id": run_id,
        "event_type": RunEventType.MEMORY_RETRIEVAL.value,
        "timestamp": datetime.now(timezone.utc),
        "run_status": RunStatus.RUNNING.value,
        "retrieval_id": "ret_erasure_test",
        "memory_evidence": [
            {
                "memory_id": memory_id, "rank": 1, "token_cost": 10, "packed": True,
                **({"subject_ref": subject_ref} if subject_ref is not None else {}),
            }
        ],
    })


def _service(store):
    keyring = SubjectReferenceKeyring({"v1": b"subject-ref-key-material-32bytes"}, "v1", tombstone_key=b"stable-tombstone-key-material-32bytes")
    signer = ErasureReceiptSigner("test-signing-key", Ed25519PrivateKey.generate())
    return keyring, signer, SubjectErasureService(store, keyring, signer)


def test_subject_reference_key_version_bytes_are_bound_and_immutable():
    from synapse_memory.compliance.erasure_service import ErasureOperationError

    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    original_keyring, signer, original_service = _service(store)
    subject_id = "subject-key-version-binding"
    subject_ref = original_keyring.derive("tenant-a", subject_id)
    tombstone_ref = original_keyring.derive_tombstone_ref("tenant-a", subject_id)
    try:
        original_service.verify_tombstone_key_continuity("tenant-a")
        store.insert_memory(
            _memory("mem_key_binding", "tenant-a", subject_ref, tombstone_ref)
        )

        replacement_keyring = SubjectReferenceKeyring(
            {"v1": b"replacement-subject-reference-key-32"},
            "v1",
            tombstone_key=b"stable-tombstone-key-material-32bytes",
        )
        replacement_service = SubjectErasureService(store, replacement_keyring, signer)
        with pytest.raises(ErasureOperationError) as raised:
            replacement_service.erase_subject("tenant-a", subject_id)
        assert raised.value.code == "subject_reference_key_mismatch"
        assert store.count_memories("tenant-a") == 1
        with store._get_connection() as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM erasure_receipts WHERE tenant_id = ?",
                ("tenant-a",),
            ).fetchone()[0] == 0
            fingerprint = conn.execute(
                "SELECT key_fingerprint FROM subject_ref_key_bindings "
                "WHERE tenant_id = ? AND key_version = ?",
                ("tenant-a", "v1"),
            ).fetchone()[0]
        assert fingerprint == original_keyring.derive_key_fingerprint("tenant-a", "v1")
        with store._get_connection() as conn:
            with pytest.raises(Exception, match="append-only"):
                conn.execute(
                    "UPDATE subject_ref_key_bindings SET key_fingerprint = ? "
                    "WHERE tenant_id = ? AND key_version = ?",
                    ("kf1:" + "0" * 64, "tenant-a", "v1"),
                )
            conn.rollback()
            with pytest.raises(Exception, match="append-only"):
                conn.execute(
                    "DELETE FROM subject_ref_key_bindings "
                    "WHERE tenant_id = ? AND key_version = ?",
                    ("tenant-a", "v1"),
                )
            conn.rollback()
    finally:
        store.close()


def test_subject_reference_key_rotation_adds_version_without_rebinding_old_key():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    original_keyring, signer, original_service = _service(store)
    subject_id = "subject-key-rotation"
    try:
        original_service.verify_tombstone_key_continuity("tenant-a")
        old_ref = original_keyring.derive("tenant-a", subject_id)
        tombstone_ref = original_keyring.derive_tombstone_ref("tenant-a", subject_id)
        store.insert_memory(_memory("mem_old_key", "tenant-a", old_ref, tombstone_ref))

        rotated_keyring = SubjectReferenceKeyring(
            {
                "v2": b"rotated-subject-reference-key-32b",
                "v1": b"subject-ref-key-material-32bytes",
            },
            "v2",
            tombstone_key=b"stable-tombstone-key-material-32bytes",
        )
        rotated_service = SubjectErasureService(store, rotated_keyring, signer)
        rotated_service.verify_tombstone_key_continuity("tenant-a")
        new_ref = rotated_keyring.derive("tenant-a", subject_id)
        store.insert_memory(_memory("mem_new_key", "tenant-a", new_ref, tombstone_ref))

        result = rotated_service.erase_subject("tenant-a", subject_id)
        assert result["status"] == "COMPLETED"
        assert store.count_memories("tenant-a") == 0
        with store._get_connection() as conn:
            rows = conn.execute(
                "SELECT key_version FROM subject_ref_key_bindings "
                "WHERE tenant_id = ? ORDER BY key_version",
                ("tenant-a",),
            ).fetchall()
        assert [row[0] for row in rows] == ["v1", "v2"]
    finally:
        store.close()



def test_completed_erasure_retry_survives_retiring_old_subject_reference_key():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    original_keyring, signer, original_service = _service(store)
    tenant_id = "tenant-retired-subject-key"
    subject_id = "subject-retired-subject-key"
    try:
        store.insert_memory(
            _memory(
                "mem_retired_subject_key",
                tenant_id,
                original_keyring.derive(tenant_id, subject_id),
                original_keyring.derive_tombstone_ref(tenant_id, subject_id),
            )
        )
        completed = original_service.erase_subject(tenant_id, subject_id)
        assert completed["status"] == "COMPLETED"

        # The old subject-reference key is removed only after its records and
        # in-scope trace evidence have been erased. The stable tombstone key and
        # historical receipt-signing public key remain available.
        rotated_keyring = SubjectReferenceKeyring(
            {"v2": b"rotated-subject-reference-key-32bytes"},
            "v2",
            tombstone_key=b"stable-tombstone-key-material-32bytes",
        )
        rotated_service = SubjectErasureService(store, rotated_keyring, signer)
        replay = rotated_service.erase_subject(tenant_id, subject_id)

        assert replay["status"] == "COMPLETED"
        assert replay["receipt_hash"] == completed["receipt_hash"]
        assert replay["receipt"]["payload"]["receipt_id"] == (
            completed["receipt"]["payload"]["receipt_id"]
        )
        with store._get_connection() as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM erasure_receipts WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()[0] == 1
            assert conn.execute(
                "SELECT COUNT(*) FROM subject_erasure_tombstones WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()[0] == 1
    finally:
        store.close()

def test_subject_erasure_scrubs_memory_lineage_and_proves_post_check():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    try:
        tenant_id = "tenant-lineage-erasure"
        subject_a = "subject-lineage-a"
        subject_b = "subject-lineage-b"
        ref_a = keyring.derive(tenant_id, subject_a)
        ref_b = keyring.derive(tenant_id, subject_b)
        tombstone_a = keyring.derive_tombstone_ref(tenant_id, subject_a)
        tombstone_b = keyring.derive_tombstone_ref(tenant_id, subject_b)
        service.verify_tombstone_key_continuity(tenant_id)
        store.insert_memory(_memory("mem_lineage_a", tenant_id, ref_a, tombstone_a))
        store.insert_memory(_memory("mem_lineage_b", tenant_id, ref_b, tombstone_b))

        # Simulate cross-subject lineage left by a pre-hardening release.
        with store._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("DROP TRIGGER IF EXISTS trg_synapse_memory_lineage_guard_insert")
            cur.execute("DROP TRIGGER IF EXISTS trg_synapse_memory_lineage_guard_update")
            cur.execute(
                "UPDATE memories SET supersedes = ?, superseded_by = ? WHERE id = ?",
                ("mem_lineage_a", "mem_lineage_a", "mem_lineage_b"),
            )
            # Reinstall the current migration after simulating pre-v21 persisted data.
            # The v21 backfill must clear the cross-subject pointers immediately.
            m21_memory_lineage_guard_sqlite(cur)
            conn.commit()

        legacy_survivor = store.get_memory_by_id("mem_lineage_b", tenant_id=tenant_id)
        assert legacy_survivor is not None
        assert legacy_survivor["supersedes"] is None
        assert legacy_survivor["superseded_by"] is None

        # Valid same-subject lineage is still counted in the signed erasure receipt.
        store.insert_memory({
            **_memory("mem_lineage_a2", tenant_id, ref_a, tombstone_a),
            "supersedes": "mem_lineage_a",
        })
        store.mark_superseded("mem_lineage_a", "mem_lineage_a2", tenant_id=tenant_id)

        result = service.erase_subject(tenant_id, subject_a)
        assert result["status"] == "COMPLETED"
        memory_target = next(
            target for target in result["receipt"]["payload"]["targets"]
            if target["target"] == "memory_store"
        )
        assert memory_target["lineage_references_removed"] == 2
        assert memory_target["remaining_lineage_references"] == 0
        survivor = store.get_memory_by_id("mem_lineage_b", tenant_id=tenant_id)
        assert survivor is not None
        assert survivor["supersedes"] is None
        assert survivor["superseded_by"] is None
    finally:
        store.close()


def test_subject_erasure_commits_memory_trace_cleanup_and_signed_receipt_atomically():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    traces = RunTraceStore(store)
    try:
        subject_ref = keyring.derive("tenant-a", "external-subject-1")
        tombstone_ref = keyring.derive_tombstone_ref("tenant-a", "external-subject-1")
        store.insert_memory(_memory("mem_to_erase", "tenant-a", subject_ref, tombstone_ref))
        _retrieval_trace(traces, "tenant-a", "run-erasure", "mem_to_erase")

        result = service.erase_subject("tenant-a", "external-subject-1")
        assert result["status"] == "COMPLETED"
        assert verify_signed_receipt(result["receipt"], signer._private_key.public_key())
        payload = result["receipt"]["payload"]
        assert payload["tenant_ref"] == keyring.derive_tenant_ref("tenant-a")
        assert payload["targets"][0]["deleted_count"] == 1
        assert payload["targets"][0]["remaining_count"] == 0
        assert payload["targets"][1]["evidence_removed"] == 1
        assert payload["targets"][1]["remaining_hits"] == 0
        assert store.count_memories("tenant-a") == 0

        with store._get_connection() as conn:
            row = conn.execute(
                "SELECT metadata_json FROM agent_run_events "
                "WHERE tenant_id = ? AND run_id = ? AND event_id = ?",
                ("tenant-a", "run-erasure", "evt_retrieval"),
            ).fetchone()
            receipt_count = conn.execute(
                "SELECT COUNT(*) FROM erasure_receipts WHERE tenant_id = ?",
                ("tenant-a",),
            ).fetchone()[0]
            tombstone_row = conn.execute(
                "SELECT receipt_hash FROM subject_erasure_tombstones "
                "WHERE tenant_id = ? AND tombstone_ref = ?",
                ("tenant-a", tombstone_ref),
            ).fetchone()
        assert json.loads(row[0])["memory_evidence"] == []
        assert receipt_count == 1
        assert tombstone_row[0] == result["receipt_hash"]
    finally:
        store.close()


def test_erasure_fails_closed_when_persisted_subject_key_version_is_missing():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    original_keyring, signer, _original_service = _service(store)
    subject_id = "subject-with-retired-reference-key"
    subject_ref = original_keyring.derive("tenant-a", subject_id)
    tombstone_ref = original_keyring.derive_tombstone_ref("tenant-a", subject_id)
    store.insert_memory(
        _memory("mem_old_key_version", "tenant-a", subject_ref, tombstone_ref)
    )

    rotated_keyring = SubjectReferenceKeyring(
        {"v2": b"rotated-subject-reference-key-32b"},
        "v2",
        tombstone_key=b"stable-tombstone-key-material-32bytes",
    )
    service = SubjectErasureService(store, rotated_keyring, signer)
    try:
        result = service.erase_subject("tenant-a", subject_id)
        assert result["status"] == "PARTIAL"
        assert result["receipt"]["payload"]["error_codes"] == [
            "subject_reference_key_version_missing"
        ]
        assert store.count_memories("tenant-a") == 1
        with store._get_connection() as conn:
            row = conn.execute(
                "SELECT tombstone_ref FROM subject_erasure_tombstones "
                "WHERE tenant_id = ? AND tombstone_ref = ?",
                ("tenant-a", tombstone_ref),
            ).fetchone()
        assert row is None
    finally:
        store.close()


def test_missing_tenant_chain_head_is_not_recreated_over_existing_erasure_history():
    from synapse_memory.compliance.erasure_service import ErasureOperationError

    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    tenant_id = "tenant-missing-chain-head"
    try:
        result = service.erase_subject(tenant_id, "subject-head-loss")
        assert result["status"] == "COMPLETED"
        with store._get_connection() as conn:
            conn.execute(
                "DELETE FROM erasure_receipt_heads WHERE tenant_id = ?",
                (tenant_id,),
            )
            conn.commit()

        with pytest.raises(ErasureOperationError) as raised:
            service.erase_subject(tenant_id, "subject-head-loss")
        assert raised.value.code == "tombstone_key_mismatch"
        with store._get_connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM erasure_receipts WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()[0]
            head_count = conn.execute(
                "SELECT COUNT(*) FROM erasure_receipt_heads WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()[0]
        assert count == 1
        assert head_count == 0
    finally:
        store.close()


def test_first_attributed_use_persists_tenant_tombstone_key_binding():
    from synapse_memory.compliance.erasure_service import ErasureOperationError

    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    tenant_id = "tenant-bind-before-erasure"
    try:
        service.verify_tombstone_key_continuity(tenant_id)
        with store._get_connection() as conn:
            row = conn.execute(
                "SELECT tenant_ref, last_receipt_hash FROM erasure_receipt_heads WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()
        assert tuple(row) == (keyring.derive_tenant_ref(tenant_id), None)

        replacement_keyring = SubjectReferenceKeyring(
            {"v1": b"subject-ref-key-material-32bytes"},
            "v1",
            tombstone_key=b"replacement-tombstone-key-material-32bytes",
        )
        replacement_service = SubjectErasureService(store, replacement_keyring, signer)
        with pytest.raises(ErasureOperationError) as raised:
            replacement_service.verify_tombstone_key_continuity(tenant_id)
        assert raised.value.code == "tombstone_key_mismatch"
    finally:
        store.close()


def test_replacement_tombstone_key_fails_closed_without_mixing_receipt_history():
    from synapse_memory.compliance.erasure_service import ErasureOperationError

    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    tenant_id = "tenant-stable-key"
    subject_id = "subject-stable-key"
    try:
        result = service.erase_subject(tenant_id, subject_id)
        assert result["status"] == "COMPLETED"
        service.verify_tombstone_key_continuity(tenant_id)

        replacement_keyring = SubjectReferenceKeyring(
            {"v1": b"subject-ref-key-material-32bytes"},
            "v1",
            tombstone_key=b"replacement-tombstone-key-material-32bytes",
        )
        replacement_service = SubjectErasureService(
            store, replacement_keyring, signer
        )
        with pytest.raises(ErasureOperationError) as raised:
            replacement_service.verify_tombstone_key_continuity(tenant_id)
        assert raised.value.code == "tombstone_key_mismatch"

        # The erasure API must not append a PARTIAL receipt under the replacement
        # key, which would fork the tenant's receipt identity across key epochs.
        with pytest.raises(ErasureOperationError) as raised:
            replacement_service.erase_subject(tenant_id, subject_id)
        assert raised.value.code == "tombstone_key_mismatch"
        with store._get_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM erasure_receipts WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()
        assert row[0] == 1
    finally:
        store.close()


def test_erasure_tombstone_blocks_reingestion_after_subject_key_rotation():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    try:
        subject_id = "subject-after-rotation"
        old_ref = keyring.derive("tenant-a", subject_id)
        tombstone_ref = keyring.derive_tombstone_ref("tenant-a", subject_id)
        store.insert_memory(_memory("mem-before-erase", "tenant-a", old_ref, tombstone_ref))

        rotated = SubjectReferenceKeyring(
            {"v1": b"subject-ref-key-material-32bytes", "v2": b"rotated-subject-ref-key-material-32bytes"},
            "v2",
            tombstone_key=b"stable-tombstone-key-material-32bytes",
        )
        rotated_service = SubjectErasureService(store, rotated, signer)
        result = rotated_service.erase_subject("tenant-a", subject_id)
        assert result["status"] == "COMPLETED"

        new_ref = rotated.derive("tenant-a", subject_id)
        assert new_ref != old_ref
        assert rotated.derive_tombstone_ref("tenant-a", subject_id) == tombstone_ref

        with pytest.raises(RuntimeError, match="subject_erased"):
            store.insert_memory(
                _memory("mem-after-erase", "tenant-a", new_ref, tombstone_ref)
            )
        assert store.count_memories("tenant-a") == 0
        with store._get_connection() as conn:
            tombstones = conn.execute(
                "SELECT COUNT(*) FROM subject_erasure_tombstones "
                "WHERE tenant_id = ? AND tombstone_ref = ?",
                ("tenant-a", tombstone_ref),
            ).fetchone()[0]
        assert tombstones == 1
    finally:
        store.close()


def test_receipts_form_a_per_tenant_hash_chain():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    try:
        ref_a = keyring.derive("tenant-a", "subject-a")
        ref_b = keyring.derive("tenant-a", "subject-b")
        store.insert_memory(_memory("mem-a", "tenant-a", ref_a, keyring.derive_tombstone_ref("tenant-a", "subject-a")))
        store.insert_memory(_memory("mem-b", "tenant-a", ref_b, keyring.derive_tombstone_ref("tenant-a", "subject-b")))

        first = service.erase_subject("tenant-a", "subject-a")["receipt"]
        second = service.erase_subject("tenant-a", "subject-b")["receipt"]
        assert first["payload"]["previous_receipt_hash"] is None
        assert second["payload"]["previous_receipt_hash"] == first["payload_sha256"]
        verify_signed_receipt(first, signer._private_key.public_key())
        verify_signed_receipt(
            second, signer._private_key.public_key(),
            expected_previous_hash=first["payload_sha256"],
        )
    finally:
        store.close()


def test_trace_metadata_failure_rolls_back_deletion_and_records_partial_receipt():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    traces = RunTraceStore(store)
    try:
        subject_ref = keyring.derive("tenant-a", "external-subject-2")
        tombstone_ref = keyring.derive_tombstone_ref("tenant-a", "external-subject-2")
        store.insert_memory(_memory("mem_keep_on_rollback", "tenant-a", subject_ref, tombstone_ref))
        _retrieval_trace(traces, "tenant-a", "run-corrupt", "mem_keep_on_rollback")
        with store._get_connection() as conn:
            conn.execute(
                "UPDATE agent_run_events SET metadata_json = ? "
                "WHERE tenant_id = ? AND run_id = ? AND event_id = ?",
                ("not-json", "tenant-a", "run-corrupt", "evt_retrieval"),
            )
            conn.commit()

        result = service.erase_subject("tenant-a", "external-subject-2")
        assert result["status"] == "PARTIAL"
        verify_signed_receipt(result["receipt"], signer._private_key.public_key())
        assert result["receipt"]["payload"]["error_codes"] == ["trace_metadata_invalid"]
        assert store.count_memories("tenant-a") == 1
        with store._get_connection() as conn:
            tombstones = conn.execute(
                "SELECT COUNT(*) FROM subject_erasure_tombstones "
                "WHERE tenant_id = ? AND tombstone_ref = ?",
                ("tenant-a", tombstone_ref),
            ).fetchone()[0]
        assert tombstones == 0
    finally:
        store.close()


def test_subject_erasure_scrubs_trace_after_memory_row_was_hard_deleted():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    traces = RunTraceStore(store)
    try:
        subject_id = "subject-with-predeleted-memory"
        subject_ref = keyring.derive("tenant-a", subject_id)
        tombstone_ref = keyring.derive_tombstone_ref("tenant-a", subject_id)
        store.insert_memory(_memory("mem_predeleted", "tenant-a", subject_ref, tombstone_ref))
        _retrieval_trace(
            traces, "tenant-a", "run-predeleted", "mem_predeleted",
            subject_ref=subject_ref,
        )

        # Reproduce the review finding: the memory is gone before the subject
        # erasure request, while its persisted trace evidence still exists.
        with store._get_connection() as conn:
            conn.execute(
                "DELETE FROM memories WHERE tenant_id = ? AND id = ?",
                ("tenant-a", "mem_predeleted"),
            )
            conn.commit()

        result = service.erase_subject("tenant-a", subject_id)
        assert result["status"] == "COMPLETED"
        assert verify_signed_receipt(result["receipt"], signer._private_key.public_key())
        trace_target = result["receipt"]["payload"]["targets"][1]
        assert trace_target["evidence_removed"] == 1
        assert trace_target["remaining_hits"] == 0
        assert result["receipt"]["payload"]["targets"][0]["deleted_count"] == 0

        with store._get_connection() as conn:
            row = conn.execute(
                "SELECT metadata_json FROM agent_run_events "
                "WHERE tenant_id = ? AND run_id = ? AND event_id = ?",
                ("tenant-a", "run-predeleted", "evt_retrieval"),
            ).fetchone()
        assert json.loads(row[0])["memory_evidence"] == []
    finally:
        store.close()


def test_erasure_enabled_trace_store_rejects_stale_evidence_without_strict_attribution():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    traces = RunTraceStore(store, validate_retrieval_evidence=True)
    try:
        subject_id = "subject-erased-with-nonstrict-ingestion"
        subject_ref = keyring.derive("tenant-a", subject_id)
        tombstone_ref = keyring.derive_tombstone_ref("tenant-a", subject_id)
        store.insert_memory(_memory("mem_nonstrict_erasure", "tenant-a", subject_ref, tombstone_ref))
        _retrieval_trace(traces, "tenant-a", "run-nonstrict-erasure", "mem_nonstrict_erasure")
        result = service.erase_subject("tenant-a", subject_id)
        assert result["status"] == "COMPLETED"

        # A post-erasure append cannot reintroduce a deleted ID, even when
        # strict subject attribution is not required for ordinary ingestion.
        traces.create_run("tenant-a", "run-stale-after-erasure")
        with pytest.raises(RunConflictError, match="missing memory"):
            traces.append_event("tenant-a", "run-stale-after-erasure", {
                "schema_version": 1,
                "event_id": "evt_stale_after_erasure",
                "run_id": "run-stale-after-erasure",
                "event_type": RunEventType.MEMORY_RETRIEVAL.value,
                "timestamp": datetime.now(timezone.utc),
                "run_status": RunStatus.RUNNING.value,
                "retrieval_id": "ret_stale_after_erasure",
                "memory_evidence": [
                    {"memory_id": "mem_nonstrict_erasure", "rank": 1}
                ],
            })
    finally:
        store.close()


@pytest.mark.parametrize("lineage_field", ["supersedes", "superseded_by"])
def test_erasure_enabled_trace_store_rejects_erased_lineage_references(lineage_field):
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, _signer, service = _service(store)
    traces = RunTraceStore(store, validate_retrieval_evidence=True)
    try:
        erased_subject = "subject-for-erased-lineage"
        erased_ref = keyring.derive("tenant-a", erased_subject)
        erased_tombstone = keyring.derive_tombstone_ref("tenant-a", erased_subject)
        store.insert_memory(
            _memory("mem_lineage_erased", "tenant-a", erased_ref, erased_tombstone)
        )

        surviving_subject = "subject-for-live-primary"
        surviving_ref = keyring.derive("tenant-a", surviving_subject)
        surviving_tombstone = keyring.derive_tombstone_ref("tenant-a", surviving_subject)
        store.insert_memory(
            _memory("mem_lineage_live", "tenant-a", surviving_ref, surviving_tombstone)
        )
        _retrieval_trace(traces, "tenant-a", "run-lineage-check", "mem_lineage_live", surviving_ref)

        result = service.erase_subject("tenant-a", erased_subject)
        assert result["status"] == "COMPLETED"

        with pytest.raises(RunConflictError, match="lineage target"):
            traces.append_event("tenant-a", "run-lineage-check", {
                "schema_version": 1,
                "event_id": "evt_stale_lineage",
                "run_id": "run-lineage-check",
                "event_type": RunEventType.MEMORY_RETRIEVAL.value,
                "timestamp": datetime.now(timezone.utc),
                "run_status": RunStatus.RUNNING.value,
                "retrieval_id": "ret_stale_lineage",
                "memory_evidence": [{
                    "memory_id": "mem_lineage_live",
                    "subject_ref": surviving_ref,
                    "rank": 1,
                    lineage_field: "mem_lineage_erased",
                }],
            })
        events = traces.list_events("tenant-a", "run-lineage-check")
        assert all(event["event_id"] != "evt_stale_lineage" for event in events)
    finally:
        store.close()


def test_legacy_orphan_trace_evidence_produces_partial_not_completed_receipt():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    traces = RunTraceStore(store)
    try:
        subject_id = "subject-with-legacy-orphan"
        subject_ref = keyring.derive("tenant-a", subject_id)
        tombstone_ref = keyring.derive_tombstone_ref("tenant-a", subject_id)
        store.insert_memory(_memory("mem_legacy_orphan", "tenant-a", subject_ref, tombstone_ref))
        # Simulate a pre-attribution trace: it has a memory ID but no subject_ref.
        _retrieval_trace(traces, "tenant-a", "run-legacy-orphan", "mem_legacy_orphan")
        with store._get_connection() as conn:
            conn.execute(
                "DELETE FROM memories WHERE tenant_id = ? AND id = ?",
                ("tenant-a", "mem_legacy_orphan"),
            )
            conn.commit()

        result = service.erase_subject("tenant-a", subject_id)
        assert result["status"] == "PARTIAL"
        assert verify_signed_receipt(result["receipt"], signer._private_key.public_key())
        assert result["receipt"]["payload"]["error_codes"] == [
            "trace_attribution_unverifiable"
        ]
    finally:
        store.close()


def test_erasure_storage_failure_suppresses_driver_exception_context():
    secret = "postgresql://" + ":".join(("private-user", "private-password")) + "@db.internal/private"

    class FailingCursor:
        def close(self):
            pass

    class FailingConnection:
        def cursor(self):
            return FailingCursor()

        def execute(self, _statement):
            raise RuntimeError(secret)

        def rollback(self):
            pass

    class Backend:
        db_path = ":memory:"

        def _get_connection(self):
            return FailingConnection()

    _keyring, _signer, service = _service(Backend())
    from synapse_memory.compliance.erasure_service import ErasureOperationError

    with pytest.raises(ErasureOperationError) as raised:
        service.verify_tombstone_key_continuity("tenant-a")

    assert raised.value.code == "storage_unavailable"
    assert str(raised.value) == "storage_unavailable"
    assert raised.value.__suppress_context__

def test_trace_evidence_is_scrubbed_before_subject_memory_hard_delete(monkeypatch):
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    traces = RunTraceStore(store)
    tenant_id = "tenant-erasure-order"
    subject_id = "subject-erasure-order"
    memory_id = "mem-erasure-order"
    try:
        subject_ref = keyring.derive(tenant_id, subject_id)
        tombstone_ref = keyring.derive_tombstone_ref(tenant_id, subject_id)
        store.insert_memory(_memory(memory_id, tenant_id, subject_ref, tombstone_ref))
        _retrieval_trace(traces, tenant_id, "run-erasure-order", memory_id)

        original_scrub = service._scrub_trace_evidence
        observed = {"called": False}

        def assert_memory_still_exists(cur, current_tenant, memory_ids, subject_refs):
            cur.execute(
                "SELECT id FROM memories WHERE tenant_id = ? AND id = ?",
                (tenant_id, memory_id),
            )
            assert cur.fetchone() is not None
            observed["called"] = True
            return original_scrub(cur, current_tenant, memory_ids, subject_refs)

        monkeypatch.setattr(service, "_scrub_trace_evidence", assert_memory_still_exists)
        result = service.erase_subject(tenant_id, subject_id)

        assert observed["called"] is True
        assert result["status"] == "COMPLETED"
        assert store.get_memory_by_id(memory_id, tenant_id=tenant_id) is None
    finally:
        store.close()

def test_erasure_recovers_completed_receipt_when_commit_acknowledgement_is_lost(tmp_path):
    store = SQLiteMemoryStore(
        str(tmp_path / "ambiguous-commit.db"),
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    subject_id = "synthetic-ambiguous-commit-subject"
    subject_ref = keyring.derive("tenant-ambiguous", subject_id)
    tombstone_ref = keyring.derive_tombstone_ref("tenant-ambiguous", subject_id)
    store.insert_memory(
        _memory("mem_ambiguous_commit", "tenant-ambiguous", subject_ref, tombstone_ref)
    )
    service.verify_tombstone_key_continuity("tenant-ambiguous")

    original_open = service._open
    wrapped = False

    class CommitAcknowledgementLost:
        def __init__(self, connection):
            self._connection = connection

        def commit(self):
            self._connection.commit()
            raise RuntimeError("synthetic lost COMMIT acknowledgement")

        def __getattr__(self, name):
            return getattr(self._connection, name)

    def open_with_ambiguous_commit(tenant_id):
        nonlocal wrapped
        connection, cursor = original_open(tenant_id)
        if not wrapped:
            wrapped = True
            return CommitAcknowledgementLost(connection), cursor
        return connection, cursor

    # The continuity check above is complete. Inject the failure into the
    # destructive transaction's commit, after SQLite has durably committed.
    service.verify_tombstone_key_continuity = lambda _tenant_id: None
    service._open = open_with_ambiguous_commit
    try:
        result = service.erase_subject("tenant-ambiguous", subject_id)
        assert result["status"] == "COMPLETED"
        assert verify_signed_receipt(
            result["receipt"],
            signer._private_key.public_key(),
            expected_tenant_ref=keyring.derive_tenant_ref("tenant-ambiguous"),
        ) == result["receipt_hash"]
        assert store.count_memories("tenant-ambiguous") == 0

        # A fresh service instance models a process restart and client retry.
        # The durable tombstone must resolve to the exact original receipt.
        restarted_service = SubjectErasureService(store, keyring, signer)
        replay = restarted_service.erase_subject("tenant-ambiguous", subject_id)
        assert replay["status"] == "COMPLETED"
        assert replay["receipt_hash"] == result["receipt_hash"]
        assert replay["receipt"]["payload"]["receipt_id"] == result["receipt"]["payload"]["receipt_id"]

        conn = store._get_connection()
        try:
            receipt_rows = conn.execute(
                "SELECT receipt_id, payload_sha256 FROM erasure_receipts "
                "WHERE tenant_id = ? ORDER BY created_at",
                ("tenant-ambiguous",),
            ).fetchall()
            tombstone = conn.execute(
                "SELECT receipt_hash FROM subject_erasure_tombstones "
                "WHERE tenant_id = ? AND tombstone_ref = ?",
                ("tenant-ambiguous", tombstone_ref),
            ).fetchone()
        finally:
            conn.close()

        assert len(receipt_rows) == 1
        assert receipt_rows[0][0] == result["receipt"]["payload"]["receipt_id"]
        assert tombstone is not None
        assert tombstone[0] == result["receipt_hash"]
    finally:
        store.close()

def test_completed_erasure_retry_survives_receipt_signing_key_rotation():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring = SubjectReferenceKeyring(
        {"v1": b"subject-ref-key-material-32bytes"},
        "v1",
        tombstone_key=b"stable-tombstone-key-material-32bytes",
    )
    original_signer = ErasureReceiptSigner(
        "signing-v1", Ed25519PrivateKey.generate()
    )
    original_service = SubjectErasureService(store, keyring, original_signer)
    tenant_id = "tenant-signing-key-rotation"
    subject_id = "subject-signing-key-rotation"
    subject_ref = keyring.derive(tenant_id, subject_id)
    tombstone_ref = keyring.derive_tombstone_ref(tenant_id, subject_id)
    store.insert_memory(
        _memory("mem_signing_key_rotation", tenant_id, subject_ref, tombstone_ref)
    )

    try:
        original = original_service.erase_subject(tenant_id, subject_id)
        assert original["status"] == "COMPLETED"
        old_public_key = original_signer.public_key_bytes()

        rotated_signer = ErasureReceiptSigner(
            "signing-v2",
            Ed25519PrivateKey.generate(),
            verification_keys={
                "signing-v1": Ed25519PublicKey.from_public_bytes(old_public_key)
            },
        )
        restarted_service = SubjectErasureService(store, keyring, rotated_signer)
        replay = restarted_service.erase_subject(tenant_id, subject_id)

        assert replay["status"] == "COMPLETED"
        assert replay["receipt_hash"] == original["receipt_hash"]
        assert replay["receipt"]["signing_key_id"] == "signing-v1"
        assert verify_signed_receipt(
            replay["receipt"],
            Ed25519PublicKey.from_public_bytes(old_public_key),
            expected_tenant_ref=keyring.derive_tenant_ref(tenant_id),
        ) == original["receipt_hash"]
        with store._get_connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM erasure_receipts WHERE tenant_id = ?",
                (tenant_id,),
            ).fetchone()[0]
        assert count == 1
    finally:
        store.close()

def test_signing_key_rotation_without_retired_public_key_fails_closed():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring = SubjectReferenceKeyring(
        {"v1": b"subject-ref-key-material-32bytes"},
        "v1",
        tombstone_key=b"stable-tombstone-key-material-32bytes",
    )
    original_signer = ErasureReceiptSigner(
        "signing-v1", Ed25519PrivateKey.generate()
    )
    tenant_id = "tenant-missing-retired-receipt-key"
    subject_id = "subject-missing-retired-receipt-key"
    subject_ref = keyring.derive(tenant_id, subject_id)
    tombstone_ref = keyring.derive_tombstone_ref(tenant_id, subject_id)
    store.insert_memory(
        _memory("mem_missing_retired_key", tenant_id, subject_ref, tombstone_ref)
    )

    try:
        original = SubjectErasureService(
            store, keyring, original_signer
        ).erase_subject(tenant_id, subject_id)
        assert original["status"] == "COMPLETED"

        rotated_signer = ErasureReceiptSigner(
            "signing-v2", Ed25519PrivateKey.generate()
        )
        retry = SubjectErasureService(
            store, keyring, rotated_signer
        ).erase_subject(tenant_id, subject_id)

        assert retry["status"] == "PARTIAL"
        assert retry["receipt"]["payload"]["error_codes"] == [
            "verification_failed"
        ]
        assert verify_signed_receipt(
            retry["receipt"],
            rotated_signer.public_key_for("signing-v2"),
            expected_tenant_ref=keyring.derive_tenant_ref(tenant_id),
        ) == retry["receipt_hash"]
        assert store.count_memories(tenant_id) == 0
        with store._get_connection() as conn:
            rows = conn.execute(
                "SELECT receipt_id, payload_sha256 FROM erasure_receipts "
                "WHERE tenant_id = ? ORDER BY created_at",
                (tenant_id,),
            ).fetchall()
            tombstone = conn.execute(
                "SELECT receipt_hash FROM subject_erasure_tombstones "
                "WHERE tenant_id = ? AND tombstone_ref = ?",
                (tenant_id, tombstone_ref),
            ).fetchone()
        assert len(rows) == 2
        assert tombstone[0] == original["receipt_hash"]
        assert rows[0][1] == original["receipt_hash"]
        assert rows[1][1] == retry["receipt_hash"]
    finally:
        store.close()

def test_completed_tombstone_replay_does_not_create_partial_receipt_on_commit_ack_loss(tmp_path):
    store = SQLiteMemoryStore(
        str(tmp_path / "completed-replay-ack-loss.db"),
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    tenant_id = "tenant-completed-replay"
    subject_id = "subject-completed-replay"
    subject_ref = keyring.derive(tenant_id, subject_id)
    tombstone_ref = keyring.derive_tombstone_ref(tenant_id, subject_id)
    store.insert_memory(
        _memory("mem_completed_replay", tenant_id, subject_ref, tombstone_ref)
    )

    try:
        original = service.erase_subject(tenant_id, subject_id)
        assert original["status"] == "COMPLETED"

        # Continuity was established by the first erase. Inject a lost COMMIT
        # acknowledgement only into the read-only tombstone replay transaction.
        service.verify_tombstone_key_continuity = lambda _tenant_id: None
        original_open = service._open
        wrapped = False

        class CommitAcknowledgementLost:
            def __init__(self, connection):
                self._connection = connection

            def commit(self):
                self._connection.commit()
                raise RuntimeError("synthetic lost read-only COMMIT acknowledgement")

            def __getattr__(self, name):
                return getattr(self._connection, name)

        def open_with_ambiguous_read_only_commit(requested_tenant):
            nonlocal wrapped
            connection, cursor = original_open(requested_tenant)
            if not wrapped:
                wrapped = True
                return CommitAcknowledgementLost(connection), cursor
            return connection, cursor

        service._open = open_with_ambiguous_read_only_commit
        replay = service.erase_subject(tenant_id, subject_id)

        assert wrapped
        assert replay["status"] == "COMPLETED"
        assert replay["receipt_hash"] == original["receipt_hash"]
        assert replay["receipt"]["payload"]["receipt_id"] == (
            original["receipt"]["payload"]["receipt_id"]
        )

        with store._get_connection() as conn:
            rows = conn.execute(
                "SELECT receipt_id, payload_sha256 FROM erasure_receipts "
                "WHERE tenant_id = ? ORDER BY created_at",
                (tenant_id,),
            ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == original["receipt"]["payload"]["receipt_id"]
        assert rows[0][1] == original["receipt_hash"]
    finally:
        store.close()



def test_completed_erasure_retry_rejects_tampered_tombstone_scope():
    from synapse_memory.compliance.erasure_service import ErasureOperationError

    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    tenant_id = "tenant-tampered-retry-scope"
    subject_id = "subject-tampered-retry-scope"
    tombstone_ref = keyring.derive_tombstone_ref(tenant_id, subject_id)
    try:
        store.insert_memory(_memory(
            "mem_tampered_retry_scope",
            tenant_id,
            keyring.derive(tenant_id, subject_id),
            tombstone_ref,
        ))
        completed = service.erase_subject(tenant_id, subject_id)
        assert completed["status"] == "COMPLETED"

        # A validly shaped but incomplete persisted scope must not be treated
        # as an idempotent completed erasure on retry.
        with store._get_connection() as conn:
            conn.execute(
                "UPDATE subject_erasure_tombstones SET subject_refs_json = ? "
                "WHERE tenant_id = ? AND tombstone_ref = ?",
                ("[]", tenant_id, tombstone_ref),
            )
            conn.commit()

        with pytest.raises(ErasureOperationError) as raised:
            service._verify_existing_completed_tombstone(
                completed["receipt"], tombstone_ref, "[]"
            )
        assert raised.value.code == "receipt_persistence_failed"
        assert store.count_memories(tenant_id) == 0
    finally:
        store.close()


def test_completed_erasure_retry_rejects_receipt_without_signed_tombstone_binding():
    from synapse_memory.compliance.erasure_service import ErasureOperationError

    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    keyring, signer, service = _service(store)
    tenant_id = "tenant-missing-tombstone-binding"
    subject_id = "subject-missing-tombstone-binding"
    tombstone_ref = keyring.derive_tombstone_ref(tenant_id, subject_id)
    try:
        store.insert_memory(_memory(
            "mem_missing_tombstone_binding",
            tenant_id,
            keyring.derive(tenant_id, subject_id),
            tombstone_ref,
        ))
        completed = service.erase_subject(tenant_id, subject_id)
        assert completed["status"] == "COMPLETED"

        # A legacy schema-v4 receipt lacks the tombstone ID binding and must
        # never authorize an idempotent COMPLETED response.
        legacy_receipt = json.loads(json.dumps(completed["receipt"]))
        legacy_receipt["payload"]["schema_version"] = 4
        legacy_receipt["payload"].pop("tombstone_ref", None)
        with pytest.raises(ErasureOperationError) as raised:
            service._verify_existing_completed_tombstone(
                legacy_receipt, tombstone_ref,
                json.dumps(
                    [keyring.derive(tenant_id, subject_id)],
                    separators=(",", ":"),
                ),
            )
        assert raised.value.code == "receipt_persistence_failed"
        assert store.count_memories(tenant_id) == 0
    finally:
        store.close()
