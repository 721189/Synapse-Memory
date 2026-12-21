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
