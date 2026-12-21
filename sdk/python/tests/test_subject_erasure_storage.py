import pytest
from cryptography.fernet import Fernet

from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring
from synapse_memory.core.encryption import FernetEncryptionProvider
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
