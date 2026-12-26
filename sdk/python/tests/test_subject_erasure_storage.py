import sqlite3

import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring
from synapse_memory.compliance.erasure_receipt import ErasureReceiptSigner
from synapse_memory.compliance.erasure_service import SubjectErasureService
from synapse_memory.core.migrations_v21 import m21_memory_lineage_guard_sqlite
from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.exceptions import SubjectErasureRequiredError
from synapse_memory.core.sqlite_db import SQLiteMemoryStore


def _memory(memory_id, tenant_id, subject_ref, tombstone_ref):
    return {
        "id": memory_id,
        "tenant_id": tenant_id,
        "subject_ref": subject_ref,
        "tombstone_ref": tombstone_ref,
        "content": "synthetic test memory",
        "category": "fact",
        "confidence": 0.9,
        "created_at": 100.0,
        "last_accessed_at": 100.0,
        "access_count": 0,
        "token_cost": 10,
        "embedding": [0.1, 0.2],
        "feedback_multiplier": 1.0,
    }


def test_sqlite_v21_migration_backfills_legacy_cross_subject_lineage():
    keyring = SubjectReferenceKeyring(
        {"v1": b"r" * 32}, "v1", tombstone_key=b"t" * 32
    )
    subject_a = keyring.derive("tenant-a", "subject-a")
    subject_b = keyring.derive("tenant-a", "subject-b")
    tombstone_a = keyring.derive_tombstone_ref("tenant-a", "subject-a")
    tombstone_b = keyring.derive_tombstone_ref("tenant-a", "subject-b")
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        store.insert_memory(_memory("legacy-v21-a", "tenant-a", subject_a, tombstone_a))
        store.insert_memory(_memory("legacy-v21-b", "tenant-a", subject_b, tombstone_b))

        conn = store._get_connection()
        for trigger in (
            "trg_synapse_memory_lineage_guard_insert",
            "trg_synapse_memory_lineage_guard_update",
            "trg_synapse_memory_lineage_guard_delete",
        ):
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        conn.execute(
            "UPDATE memories SET supersedes = ?, superseded_by = ? WHERE id = ?",
            ("legacy-v21-a", "legacy-v21-a", "legacy-v21-b"),
        )
        m21_memory_lineage_guard_sqlite(conn.cursor())
        conn.commit()

        survivor = store.get_memory_by_id("legacy-v21-b", tenant_id="tenant-a")
        assert survivor is not None
        assert survivor.get("supersedes") is None
        assert survivor.get("superseded_by") is None
    finally:
        store.close()


def test_sqlite_erasure_scrubs_lineage_before_delete():
    keyring = SubjectReferenceKeyring(
        {"v1": b"r" * 32}, "v1", tombstone_key=b"t" * 32
    )
    subject_a = keyring.derive("tenant-a", "subject-a")
    subject_b = keyring.derive("tenant-a", "subject-b")
    tombstone_a = keyring.derive_tombstone_ref("tenant-a", "subject-a")
    tombstone_b = keyring.derive_tombstone_ref("tenant-a", "subject-b")
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    service = SubjectErasureService(
        store,
        keyring,
        ErasureReceiptSigner("sqlite-lineage-test", Ed25519PrivateKey.generate()),
    )
    try:
        store.insert_memory(_memory("lineage-a1", "tenant-a", subject_a, tombstone_a))
        store.insert_memory({
            **_memory("lineage-a2", "tenant-a", subject_a, tombstone_a),
            "supersedes": "lineage-a1",
        })
        store.mark_superseded("lineage-a1", "lineage-a2", tenant_id="tenant-a")
        store.insert_memory(_memory("lineage-b1", "tenant-a", subject_b, tombstone_b))

        result = service.erase_subject("tenant-a", "subject-a")
        assert result["status"] == "COMPLETED"
        memory_target = next(
            target for target in result["receipt"]["payload"]["targets"]
            if target["target"] == "memory_store"
        )
        assert memory_target["deleted_count"] == 2
        assert memory_target["lineage_references_removed"] == 2
        assert memory_target["remaining_lineage_references"] == 0
        survivor = store.get_memory_by_id("lineage-b1", tenant_id="tenant-a")
        assert survivor is not None
        assert survivor.get("supersedes") is None
        assert survivor.get("superseded_by") is None
    finally:
        store.close()



def test_sqlite_subject_delete_is_tenant_scoped_and_post_checked():
    keyring = SubjectReferenceKeyring({"v1": b"r" * 32}, "v1", tombstone_key=b"t" * 32)
    subject_a = keyring.derive("tenant-a", "subject-a")
    subject_b = keyring.derive("tenant-a", "subject-b")
    same_subject_other_tenant = keyring.derive("tenant-b", "subject-a")
    tombstone_a = keyring.derive_tombstone_ref("tenant-a", "subject-a")
    tombstone_b = keyring.derive_tombstone_ref("tenant-a", "subject-b")
    tombstone_other_tenant = keyring.derive_tombstone_ref("tenant-b", "subject-a")
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        store.insert_memory(_memory("mem-a1", "tenant-a", subject_a, tombstone_a))
        store.insert_memory(_memory("mem-a2", "tenant-a", subject_a, tombstone_a))
        store.insert_memory(_memory("mem-b1", "tenant-a", subject_b, tombstone_b))
        store.insert_memory(_memory("mem-a3", "tenant-b", same_subject_other_tenant, tombstone_other_tenant))

        result = store.delete_subject_memories("tenant-a", [subject_a])
        assert result["deleted_count"] == 2
        assert result["post_check_hits"] == 0
        assert set(result["memory_ids"]) == {"mem-a1", "mem-a2"}
        assert store.count_memories("tenant-a") == 1
        assert store.count_memories("tenant-b") == 1
    finally:
        store.close()


def test_sqlite_subject_delete_rejects_empty_or_invalid_references():
    store = SQLiteMemoryStore(":memory:")
    try:
        with pytest.raises(ValueError):
            store.delete_subject_memories("tenant-a", [])
        with pytest.raises(ValueError):
            store.delete_subject_memories("tenant-a", ["not-a-reference"])
    finally:
        store.close()


def test_sqlite_lineage_uses_stable_tombstone_across_key_rotation():
    old_keyring = SubjectReferenceKeyring(
        {"v1": b"r" * 32}, "v1", tombstone_key=b"t" * 32
    )
    new_keyring = SubjectReferenceKeyring(
        {"v2": b"s" * 32}, "v2", tombstone_key=b"t" * 32
    )
    old_ref = old_keyring.derive("tenant-a", "subject-a")
    new_ref = new_keyring.derive("tenant-a", "subject-a")
    stable_tombstone = old_keyring.derive_tombstone_ref("tenant-a", "subject-a")
    assert stable_tombstone == new_keyring.derive_tombstone_ref("tenant-a", "subject-a")

    other_ref = new_keyring.derive("tenant-a", "subject-b")
    other_tombstone = new_keyring.derive_tombstone_ref("tenant-a", "subject-b")
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        store.insert_memory(_memory("rotation-old", "tenant-a", old_ref, stable_tombstone))
        store.insert_memory({
            **_memory("rotation-new", "tenant-a", new_ref, stable_tombstone),
            "supersedes": "rotation-old",
        })
        store.mark_superseded("rotation-old", "rotation-new", tenant_id="tenant-a")
        assert store.get_memory_by_id(
            "rotation-old", tenant_id="tenant-a"
        )["superseded_by"] == "rotation-new"

        with pytest.raises(RuntimeError, match="memory_lineage_subject_violation"):
            store.insert_memory({
                **_memory("cross-subject-lineage", "tenant-a", other_ref, other_tombstone),
                "supersedes": "rotation-old",
            })
        store.mark_superseded("rotation-old", "cross-subject-lineage", tenant_id="tenant-a")
        assert store.get_memory_by_id(
            "rotation-old", tenant_id="tenant-a"
        )["superseded_by"] == "rotation-new"
    finally:
        store.close()


def test_sqlite_ordinary_delete_clears_lineage_and_raw_delete_fails_closed():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        store.insert_memory(_memory("ordinary-lineage-a", "tenant-a", None, None))
        store.insert_memory({
            **_memory("ordinary-lineage-b", "tenant-a", None, None),
            "supersedes": "ordinary-lineage-a",
        })
        store.mark_superseded(
            "ordinary-lineage-a", "ordinary-lineage-b", tenant_id="tenant-a"
        )

        conn = store._get_connection()
        with pytest.raises(
            sqlite3.IntegrityError, match="memory_lineage_subject_violation"
        ):
            conn.execute(
                "UPDATE memories SET tenant_id = ? WHERE id = ?",
                ("tenant-b", "ordinary-lineage-b"),
            )
        conn.rollback()

        with pytest.raises(sqlite3.IntegrityError, match="memory_lineage_references_exist"):
            conn.execute(
                "DELETE FROM memories WHERE id = ? AND tenant_id = ?",
                ("ordinary-lineage-a", "tenant-a"),
            )
        conn.rollback()

        store.delete_memory("ordinary-lineage-a", tenant_id="tenant-a")
        survivor = store.get_memory_by_id(
            "ordinary-lineage-b", tenant_id="tenant-a"
        )
        assert survivor is not None
        assert survivor.get("supersedes") is None
        assert survivor.get("superseded_by") is None
    finally:
        store.close()


def test_sqlite_subject_retrieval_includes_retained_key_versions_only():
    keyring = SubjectReferenceKeyring(
        {"v1": b"r" * 32, "v2": b"s" * 32},
        "v2",
        tombstone_key=b"t" * 32,
    )
    refs = keyring.derive_candidates("tenant-a", "subject-a")
    other_ref = keyring.derive("tenant-a", "subject-b")
    tombstone = keyring.derive_tombstone_ref("tenant-a", "subject-a")
    other_tombstone = keyring.derive_tombstone_ref("tenant-a", "subject-b")
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        store.insert_memory(_memory("old-key-memory", "tenant-a", refs[1], tombstone))
        store.insert_memory(_memory("current-key-memory", "tenant-a", refs[0], tombstone))
        store.insert_memory(_memory("other-subject-memory", "tenant-a", other_ref, other_tombstone))
        dense = store.vector_search(
            [0.1, 0.2], top_k=10, tenant_id="tenant-a",
            subject_ref=refs, subject_scoped=True,
        )
        lexical = store.lexical_search(
            "synthetic test", top_k=10, tenant_id="tenant-a",
            subject_ref=refs, subject_scoped=True,
        )
        assert {row["id"] for row in dense} == {"old-key-memory", "current-key-memory"}
        assert {row["id"] for row in lexical} == {"old-key-memory", "current-key-memory"}
    finally:
        store.close()


def test_generic_sqlite_delete_refuses_subject_attributed_memory():
    keyring = SubjectReferenceKeyring(
        {"v1": b"r" * 32}, "v1", tombstone_key=b"t" * 32
    )
    subject_ref = keyring.derive("tenant-a", "subject-a")
    tombstone_ref = keyring.derive_tombstone_ref("tenant-a", "subject-a")
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        store.insert_memory(
            _memory("subject-memory", "tenant-a", subject_ref, tombstone_ref)
        )
        with pytest.raises(SubjectErasureRequiredError):
            store.delete_memory("subject-memory", tenant_id="tenant-a")
        assert store.get_memory_by_id(
            "subject-memory", tenant_id="tenant-a"
        ) is not None
    finally:
        store.close()


def test_generic_sqlite_bulk_clear_refuses_if_subject_attributed_rows_exist():
    keyring = SubjectReferenceKeyring(
        {"v1": b"r" * 32}, "v1", tombstone_key=b"t" * 32
    )
    subject_ref = keyring.derive("tenant-a", "subject-a")
    tombstone_ref = keyring.derive_tombstone_ref("tenant-a", "subject-a")
    other_ref = keyring.derive("tenant-a", "subject-b")
    other_tombstone = keyring.derive_tombstone_ref("tenant-a", "subject-b")
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        store.insert_memory(
            _memory("ordinary-memory", "tenant-a", None, None)
        )
        store.insert_memory(
            _memory("subject-memory", "tenant-a", subject_ref, tombstone_ref)
        )
        store.insert_memory(
            _memory("other-tenant-memory", "tenant-b", other_ref, other_tombstone)
        )
        with pytest.raises(SubjectErasureRequiredError):
            store.clear_memories(tenant_id="tenant-a")
        assert store.count_memories("tenant-a") == 2
        assert store.count_memories("tenant-b") == 1
    finally:
        store.close()


def test_generic_sqlite_delete_and_clear_still_allow_unattributed_memories():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        store.insert_memory(_memory("ordinary-a", "tenant-a", None, None))
        store.insert_memory(_memory("ordinary-b", "tenant-a", None, None))
        store.delete_memory("ordinary-a", tenant_id="tenant-a")
        assert store.count_memories("tenant-a") == 1
        assert store.clear_memories(tenant_id="tenant-a") == 1
        assert store.count_memories("tenant-a") == 0
    finally:
        store.close()
