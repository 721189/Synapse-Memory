"""Tests for signed, tenant-scoped restore-time erasure replay."""

import json
import shutil
import tempfile
from datetime import datetime, timezone

import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from synapse_memory.compliance.erasure_receipt import ErasureReceiptSigner
from synapse_memory.compliance.erasure_recovery import (
    ErasureRecoveryBundleSigner,
    ErasureRecoveryError,
    ErasureRecoveryService,
)
from synapse_memory.compliance.erasure_service import SubjectErasureService
from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring
from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.run_trace_store import RunTraceStore
from synapse_memory.core.sqlite_db import SQLiteMemoryStore
from synapse_memory.runtime import RunEventType, RunStatus


def _memory(memory_id, tenant_id, subject_ref, tombstone_ref):
    return {
        "id": memory_id,
        "tenant_id": tenant_id,
        "subject_ref": subject_ref,
        "tombstone_ref": tombstone_ref,
        "content": "synthetic restore-test memory",
        "category": "fact",
        "confidence": 0.9,
        "created_at": 100.0,
        "last_accessed_at": 100.0,
        "access_count": 0,
        "token_cost": 10,
        "embedding": [0.1, 0.2],
        "feedback_multiplier": 1.0,
    }


def _add_trace(traces, tenant_id, run_id, memory_id, subject_ref):
    traces.create_run(tenant_id, run_id)
    traces.append_event(tenant_id, run_id, {
        "schema_version": 1,
        "event_id": run_id + "_started",
        "run_id": run_id,
        "event_type": RunEventType.RUN_STARTED.value,
        "timestamp": datetime.now(timezone.utc),
        "run_status": RunStatus.RUNNING.value,
    })
    traces.append_event(tenant_id, run_id, {
        "schema_version": 1,
        "event_id": run_id + "_retrieval",
        "run_id": run_id,
        "event_type": RunEventType.MEMORY_RETRIEVAL.value,
        "timestamp": datetime.now(timezone.utc),
        "run_status": RunStatus.RUNNING.value,
        "retrieval_id": run_id + "_retrieval",
        "memory_evidence": [{
            "memory_id": memory_id,
            "subject_ref": subject_ref,
            "rank": 1,
            "score_components": {},
            "token_cost": 10,
            "packed": True,
        }],
    })


def _configuration():
    keyring = SubjectReferenceKeyring(
        {
            "v2": b"rotated-subject-reference-key-32b",
            "v1": b"subject-ref-key-material-32bytes",
        },
        "v2",
        tombstone_key=b"stable-tombstone-key-material-32bytes",
    )
    receipt_signer = ErasureReceiptSigner(
        "restore-test-key", Ed25519PrivateKey.generate()
    )
    bundle_signer = ErasureRecoveryBundleSigner(
        "restore-bundle-test-v1",
        b"independent-recovery-bundle-key-material-32bytes",
    )
    return keyring, receipt_signer, bundle_signer


def test_pre_erasure_backup_replays_signed_tombstone_and_scrubs_subject_data():
    with tempfile.TemporaryDirectory(prefix="synapse-erasure-replay-") as workdir:
        source_path = workdir + "/source.db"
        backup_path = workdir + "/pre-erasure.db"
        restored_path = workdir + "/restored.db"
        content_key = Fernet.generate_key()
        keyring, receipt_signer, bundle_signer = _configuration()

        source = SQLiteMemoryStore(
            source_path, encryption_provider=FernetEncryptionProvider(content_key),
            fail_closed=True,
        )
        target_tenant = "tenant_restore_target"
        other_tenant = "tenant_restore_other"
        target_subject = "synthetic_restore_subject"
        unrelated_subject = "synthetic_unrelated_subject"

        old_ref = keyring.derive_candidates(target_tenant, target_subject)[1]
        new_ref = keyring.derive(target_tenant, target_subject)
        target_tombstone = keyring.derive_tombstone_ref(target_tenant, target_subject)
        unrelated_ref = keyring.derive(target_tenant, unrelated_subject)
        unrelated_tombstone = keyring.derive_tombstone_ref(
            target_tenant, unrelated_subject
        )
        cross_tenant_ref = keyring.derive(other_tenant, target_subject)
        cross_tenant_tombstone = keyring.derive_tombstone_ref(
            other_tenant, target_subject
        )

        source.insert_memory(_memory(
            "restore_target_v1", target_tenant, old_ref, target_tombstone
        ))
        source.insert_memory(_memory(
            "restore_target_v2", target_tenant, new_ref, target_tombstone
        ))
        source.insert_memory(_memory(
            "restore_unrelated", target_tenant, unrelated_ref, unrelated_tombstone
        ))
        source.insert_memory(_memory(
            "restore_other_tenant", other_tenant, cross_tenant_ref,
            cross_tenant_tombstone,
        ))
        traces = RunTraceStore(source, validate_retrieval_evidence=True)
        _add_trace(traces, target_tenant, "restore_target_run_v1", "restore_target_v1", old_ref)
        _add_trace(traces, target_tenant, "restore_target_run_v2", "restore_target_v2", new_ref)
        _add_trace(
            traces, target_tenant, "restore_unrelated_run", "restore_unrelated",
            unrelated_ref,
        )
        _add_trace(
            traces, other_tenant, "restore_other_tenant_run",
            "restore_other_tenant", cross_tenant_ref,
        )
        source.close()

        # This snapshot predates the signed erasure receipt and tombstone.
        shutil.copy2(source_path, backup_path)

        source = SQLiteMemoryStore(
            source_path, encryption_provider=FernetEncryptionProvider(content_key),
            fail_closed=True,
        )
        erasure = SubjectErasureService(source, keyring, receipt_signer)
        result = erasure.erase_subject(target_tenant, target_subject)
        assert result["status"] == "COMPLETED"
        assert source.count_memories(target_tenant) == 1
        recovery = ErasureRecoveryService(
            source, keyring, receipt_signer, bundle_signer
        )
        envelope = recovery.export_tenant_bundle(target_tenant)
        source.close()

        shutil.copy2(backup_path, restored_path)
        restored = SQLiteMemoryStore(
            restored_path, encryption_provider=FernetEncryptionProvider(content_key),
            fail_closed=True,
        )
        assert restored.count_memories(target_tenant) == 3
        assert restored.count_memories(other_tenant) == 1

        recovery = ErasureRecoveryService(
            restored, keyring, receipt_signer, bundle_signer
        )
        replay = recovery.replay_bundle(envelope, target_tenant)
        assert replay["receipts_added"] == 1
        assert replay["tombstones_added"] == 1
        assert replay["key_bindings_added"] == 2
        assert replay["memories_deleted"] == 2
        assert replay["trace_evidence_removed"] == 2
        assert restored.count_memories(target_tenant) == 1
        assert restored.count_memories(other_tenant) == 1
        assert restored.get_memory_by_id(
            "restore_unrelated", tenant_id=target_tenant
        ) is not None
        assert restored.get_memory_by_id(
            "restore_other_tenant", tenant_id=other_tenant
        ) is not None

        with restored._get_connection() as conn:
            tombstone = conn.execute(
                "SELECT receipt_hash, subject_refs_json "
                "FROM subject_erasure_tombstones "
                "WHERE tenant_id = ? AND tombstone_ref = ?",
                (target_tenant, target_tombstone),
            ).fetchone()
            assert tombstone is not None
            assert set(json.loads(tombstone["subject_refs_json"])) == {
                old_ref, new_ref,
            }
            receipt = conn.execute(
                "SELECT payload_sha256 FROM erasure_receipts WHERE tenant_id = ?",
                (target_tenant,),
            ).fetchone()
            assert receipt is not None
            assert tombstone["receipt_hash"] == receipt["payload_sha256"]

            event_rows = conn.execute(
                "SELECT metadata_json FROM agent_run_events WHERE tenant_id = ?",
                (target_tenant,),
            ).fetchall()
            event_metadata = [json.loads(row["metadata_json"]) for row in event_rows]
            target_evidence = [
                evidence
                for metadata in event_metadata
                for evidence in metadata.get("memory_evidence", [])
                if evidence.get("subject_ref") in {old_ref, new_ref}
            ]
            assert target_evidence == []

        # Replaying the same signed snapshot is safe and leaves unrelated tenants alone.
        replay_again = recovery.replay_bundle(envelope, target_tenant)
        assert replay_again["receipts_added"] == 0
        assert replay_again["tombstones_added"] == 0
        assert restored.count_memories(target_tenant) == 1
        assert restored.count_memories(other_tenant) == 1

        with pytest.raises(RuntimeError, match="subject_erased"):
            restored.insert_memory(_memory(
                "restore_reintroduced", target_tenant, new_ref, target_tombstone
            ))
        restored.insert_memory(_memory(
            "restore_unrelated_new", target_tenant, unrelated_ref, unrelated_tombstone
        ))

        restored.close()


def test_recovery_bundle_rejects_tampering_and_incomplete_legacy_tombstones():
    keyring, receipt_signer, bundle_signer = _configuration()
    store = SQLiteMemoryStore(
        ":memory:", encryption_provider=FernetEncryptionProvider(Fernet.generate_key())
    )
    tenant_id = "tenant_restore_validation"
    subject_id = "synthetic_restore_validation_subject"
    subject_ref = keyring.derive(tenant_id, subject_id)
    tombstone_ref = keyring.derive_tombstone_ref(tenant_id, subject_id)
    store.insert_memory(_memory(
        "restore_validation_memory", tenant_id, subject_ref, tombstone_ref
    ))
    result = SubjectErasureService(
        store, keyring, receipt_signer
    ).erase_subject(tenant_id, subject_id)
    assert result["status"] == "COMPLETED"
    recovery = ErasureRecoveryService(store, keyring, receipt_signer, bundle_signer)

    # The reference inventory is part of the signed v4 receipt. Tampering with
    # a stored tombstone before export must not let the exporter authenticate a
    # modified cleanup scope with the separate bundle HMAC key.
    with store._get_connection() as conn:
        row = conn.execute(
            "SELECT subject_refs_json FROM subject_erasure_tombstones "
            "WHERE tenant_id = ? AND tombstone_ref = ?",
            (tenant_id, tombstone_ref),
        ).fetchone()
        original_refs = json.loads(row["subject_refs_json"])
        altered_refs = sorted(original_refs + [
            keyring.derive(tenant_id, "synthetic_tampered_scope")
        ])
        conn.execute(
            "UPDATE subject_erasure_tombstones SET subject_refs_json = ? "
            "WHERE tenant_id = ? AND tombstone_ref = ?",
            (json.dumps(altered_refs, separators=(",", ":")), tenant_id, tombstone_ref),
        )
        conn.commit()
    with pytest.raises(
        ErasureRecoveryError, match="bundle_tombstone_subject_refs_digest_mismatch"
    ):
        recovery.export_tenant_bundle(tenant_id)

    with store._get_connection() as conn:
        conn.execute(
            "UPDATE subject_erasure_tombstones SET subject_refs_json = ? "
            "WHERE tenant_id = ? AND tombstone_ref = ?",
            (json.dumps(original_refs, separators=(",", ":")), tenant_id, tombstone_ref),
        )
        conn.commit()
    envelope = recovery.export_tenant_bundle(tenant_id)

    tampered = json.loads(json.dumps(envelope))
    tampered["bundle"]["tombstones"][0]["receipt_hash"] = "0" * 64
    with pytest.raises(ErasureRecoveryError, match="bundle_digest_invalid"):
        recovery.replay_bundle(tampered, tenant_id)

    incomplete = json.loads(json.dumps(envelope["bundle"]))
    incomplete["tombstones"][0]["subject_refs_json"] = "[]"
    incomplete_envelope = bundle_signer.sign(incomplete)
    with pytest.raises(
        ErasureRecoveryError, match="bundle_tombstone_subject_refs_incomplete"
    ):
        recovery.replay_bundle(incomplete_envelope, tenant_id)
    store.close()
