from cryptography.fernet import Fernet
import pytest

from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring
from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.memory_manager import MemoryManager
from synapse_memory.core.sqlite_db import SQLiteMemoryStore


class StubEmbedder:
    model_name = "test-embedder"

    def embed_query(self, _content):
        return [1.0, 0.0]


def test_memory_manager_persists_derived_subject_reference():
    keyring = SubjectReferenceKeyring({"v1": b"s" * 32}, "v1")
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
        )
        assert status == "CREATED"
        stored = next(item for item in store.get_all_memories(tenant_id="tenant-a") if item["id"] == memory_id)
        assert stored["subject_ref"] == expected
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
    keyring = SubjectReferenceKeyring({"v1": b"q" * 32}, "v1")
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        manager = MemoryManager(store=store, embedder=StubEmbedder(), max_record_limit=20)
        first_ref = keyring.derive("tenant-a", "subject-one")
        second_ref = keyring.derive("tenant-a", "subject-two")
        first_id, first_status, _ = manager.ingest_with_deduplication(
            content="The same synthetic fact appears for two different subjects.",
            tenant_id="tenant-a",
            subject_ref=first_ref,
        )
        second_id, second_status, _ = manager.ingest_with_deduplication(
            content="The same synthetic fact appears for two different subjects.",
            tenant_id="tenant-a",
            subject_ref=second_ref,
        )
        assert first_status == "CREATED"
        assert second_status == "CREATED"
        assert first_id != second_id
        stored = store.get_all_memories(tenant_id="tenant-a")
        assert len(stored) == 2
        assert {item["subject_ref"] for item in stored} == {first_ref, second_ref}
    finally:
        store.close()
