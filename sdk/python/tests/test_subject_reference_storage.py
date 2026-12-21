from cryptography.fernet import Fernet
import pytest

from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring
from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.memory_manager import MemoryManager
from synapse_memory.core.pgvector_db import PGVectorMemoryStore
from synapse_memory.core.sqlite_db import SQLiteMemoryStore


class StubEmbedder:
    model_name = "test-embedder"

    def embed_query(self, _content):
        return [1.0, 0.0]


def test_memory_manager_persists_derived_subject_reference():
    keyring = SubjectReferenceKeyring({"v1": b"s" * 32}, "v1", tombstone_key=b"t" * 32)
    expected = keyring.derive("tenant-a", "external-subject-9")
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        manager = MemoryManager(store=store, embedder=StubEmbedder(), max_record_limit=20)
        memory_id, status, _ = manager.ingest_with_deduplication(
            content="A test memory with no personal identifier.",
            tenant_id="tenant-a",
            subject_ref=expected,
            tombstone_ref=keyring.derive_tombstone_ref("tenant-a", "external-subject-9"),
        )
        assert status == "CREATED"
        stored = next(item for item in store.get_all_memories(tenant_id="tenant-a") if item["id"] == memory_id)
        assert stored["subject_ref"] == expected
        assert stored["tombstone_ref"] == keyring.derive_tombstone_ref("tenant-a", "external-subject-9")
    finally:
        store.close()


def test_memory_manager_rejects_unversioned_or_malformed_subject_reference():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        manager = MemoryManager(store=store, embedder=StubEmbedder(), max_record_limit=20)
        with pytest.raises(ValueError, match="versioned HMAC"):
            manager.ingest_with_deduplication(
                content="This must not be written.",
                tenant_id="tenant-a",
                subject_ref="raw-user-id",
            )
        assert store.count_memories(tenant_id="tenant-a") == 0
    finally:
        store.close()


def test_deduplication_does_not_cross_subject_boundaries():
    keyring = SubjectReferenceKeyring({"v1": b"q" * 32}, "v1", tombstone_key=b"t" * 32)
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        manager = MemoryManager(store=store, embedder=StubEmbedder(), max_record_limit=20)
        first_ref = keyring.derive("tenant-a", "subject-one")
        second_ref = keyring.derive("tenant-a", "subject-two")
        first_tombstone = keyring.derive_tombstone_ref("tenant-a", "subject-one")
        second_tombstone = keyring.derive_tombstone_ref("tenant-a", "subject-two")
        first_id, first_status, _ = manager.ingest_with_deduplication(
            content="The same synthetic fact appears for two different subjects.",
            tenant_id="tenant-a",
            subject_ref=first_ref,
            tombstone_ref=first_tombstone,
        )
        second_id, second_status, _ = manager.ingest_with_deduplication(
            content="The same synthetic fact appears for two different subjects.",
            tenant_id="tenant-a",
            subject_ref=second_ref,
            tombstone_ref=second_tombstone,
        )
        assert first_status == "CREATED"
        assert second_status == "CREATED"
        assert first_id != second_id
        stored = store.get_all_memories(tenant_id="tenant-a")
        assert len(stored) == 2
        assert {item["subject_ref"] for item in stored} == {first_ref, second_ref}
    finally:
        store.close()


def test_postgres_offline_fallback_rejects_subject_attributed_write():
    store = PGVectorMemoryStore(auto_init=False)
    with pytest.raises(RuntimeError, match="subject_erasure_check_unavailable"):
        store.insert_memory({
            "id": "mem-offline-subject",
            "tenant_id": "tenant-a",
            "subject_ref": "v1:" + ("a" * 64),
            "tombstone_ref": "t1:" + ("b" * 64),
            "content": "must not be cached without a tombstone check",
            "category": "fact",
            "confidence": 0.9,
            "created_at": 100.0,
            "token_cost": 10,
            "embedding": [0.1, 0.2],
        })


def test_sqlite_retrieval_isolates_subject_associated_memories():
    keyring = SubjectReferenceKeyring({"v1": b"p" * 32}, "v1", tombstone_key=b"t" * 32)
    ref_a = keyring.derive("tenant-a", "subject-a")
    ref_b = keyring.derive("tenant-a", "subject-b")
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        store.insert_memory({
            **{
                "id": "mem-a", "tenant_id": "tenant-a", "subject_ref": ref_a, "tombstone_ref": keyring.derive_tombstone_ref("tenant-a", "subject-a"),
                "content": "shared synthetic search phrase", "category": "fact",
                "confidence": 0.9, "created_at": 100.0, "last_accessed_at": 100.0,
                "access_count": 0, "token_cost": 10, "embedding": [1.0, 0.0],
                "feedback_multiplier": 1.0,
            }
        })
        store.insert_memory({
            "id": "mem-b", "tenant_id": "tenant-a", "subject_ref": ref_b, "tombstone_ref": keyring.derive_tombstone_ref("tenant-a", "subject-b"),
            "content": "shared synthetic search phrase", "category": "fact",
            "confidence": 0.9, "created_at": 100.0, "last_accessed_at": 100.0,
            "access_count": 0, "token_cost": 10, "embedding": [1.0, 0.0],
            "feedback_multiplier": 1.0,
        })
        store.insert_memory({
            "id": "mem-shared", "tenant_id": "tenant-a", "subject_ref": None,
            "content": "shared synthetic search phrase", "category": "fact",
            "confidence": 0.9, "created_at": 100.0, "last_accessed_at": 100.0,
            "access_count": 0, "token_cost": 10, "embedding": [1.0, 0.0],
            "feedback_multiplier": 1.0,
        })

        vector_a = store.vector_search(
            [1.0, 0.0], tenant_id="tenant-a", subject_ref=ref_a, subject_scoped=True
        )
        vector_unclassified = store.vector_search(
            [1.0, 0.0], tenant_id="tenant-a", subject_ref=None, subject_scoped=True
        )
        lexical_a = store.lexical_search(
            "shared synthetic", tenant_id="tenant-a", subject_ref=ref_a, subject_scoped=True
        )
        assert {item["id"] for item in vector_a} == {"mem-a"}
        assert {item["id"] for item in vector_unclassified} == {"mem-shared"}
        assert {item["id"] for item in lexical_a} == {"mem-a"}
    finally:
        store.close()
