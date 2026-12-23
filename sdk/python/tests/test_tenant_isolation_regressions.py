"""Regression tests for tenant boundaries in SQLite and PostgreSQL fallback storage."""

import pytest
from cryptography.fernet import Fernet

from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.pgvector_db import PGVectorMemoryStore
from synapse_memory.core.sqlite_db import SQLiteMemoryStore


def _memory(memory_id: str, tenant_id: str, content: str = "synthetic tenant memory"):
    return {
        "id": memory_id,
        "tenant_id": tenant_id,
        "content": content,
        "category": "fact",
        "confidence": 0.9,
        "created_at": 100.0,
        "last_accessed_at": 100.0,
        "access_count": 0,
        "token_cost": 8,
        "embedding": [0.1, 0.2],
        "feedback_multiplier": 1.0,
    }


def _offline_pg_store():
    store = PGVectorMemoryStore.__new__(PGVectorMemoryStore)
    store._connected = False
    store._pool = None
    store._fallback_cache = {}
    return store


def test_sqlite_upsert_cannot_reassign_memory_id_to_another_tenant():
    store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        store.insert_memory(_memory("shared-id", "tenant-a", "tenant A original"))
        store.insert_memory(_memory("shared-id", "tenant-a", "tenant A updated"))
        same_tenant = store.get_memory_by_id("shared-id", tenant_id="tenant-a")
        assert same_tenant is not None
        assert same_tenant["content"] == "tenant A updated"

        with pytest.raises(RuntimeError, match="memory_id_conflict"):
            store.insert_memory(_memory("shared-id", "tenant-b", "tenant B overwrite"))

        original = store.get_memory_by_id("shared-id", tenant_id="tenant-a")
        assert original is not None
        assert original["content"] == "tenant A updated"
        assert store.get_memory_by_id("shared-id", tenant_id="tenant-b") is None
        assert store.count_memories("tenant-a") == 1
        assert store.count_memories("tenant-b") == 0
    finally:
        store.close()


def test_pgvector_offline_cache_mutations_require_matching_tenant():
    store = _offline_pg_store()
    store._fallback_cache["memory-a"] = _memory("memory-a", "tenant-a")
    store._fallback_cache["successor-a"] = _memory("successor-a", "tenant-a")
    store._fallback_cache["successor-b"] = _memory("successor-b", "tenant-b")

    store.update_access_count("memory-a", 4, tenant_id="tenant-b")
    store.update_confidence("memory-a", 0.1, tenant_id="tenant-b")
    store.mark_superseded("memory-a", "successor-b", tenant_id="tenant-a")
    with pytest.raises(ValueError, match="cannot reference the memory itself"):
        store.mark_superseded("memory-a", "memory-a", tenant_id="tenant-a")
    store.delete_memory("memory-a", tenant_id="tenant-b")

    unchanged = store._fallback_cache["memory-a"]
    assert unchanged["access_count"] == 0
    assert unchanged["confidence"] == 0.9
    assert unchanged.get("superseded_by") is None

    store.update_access_count("memory-a", 2, tenant_id="tenant-a")
    store.update_confidence("memory-a", 0.7, tenant_id="tenant-a")
    # A missing successor is indistinguishable from an RLS-hidden foreign
    # successor in the offline cache; do not persist an unverifiable link.
    store.mark_superseded("memory-a", "not-yet-present", tenant_id="tenant-a")
    assert store._fallback_cache["memory-a"].get("superseded_by") is None
    store.mark_superseded("memory-a", "successor-a", tenant_id="tenant-a")
    updated = store._fallback_cache["memory-a"]
    assert updated["access_count"] == 2
    assert updated["confidence"] == 0.7
    assert updated["superseded_by"] == "successor-a"

    store.delete_memory("memory-a", tenant_id="tenant-b")
    assert "memory-a" in store._fallback_cache
    store.delete_memory("memory-a", tenant_id="tenant-a")
    assert "memory-a" not in store._fallback_cache


def test_pgvector_offline_cache_empty_tenant_scope_never_returns_all_tenants():
    store = _offline_pg_store()
    store._fallback_cache = {
        "memory-a": _memory("memory-a", "tenant-a", "alpha project"),
        "memory-b": _memory("memory-b", "tenant-b", "beta project"),
    }

    assert store.get_memory_by_id("memory-a", tenant_id="") is None
    assert store.get_all_memories(tenant_id="") == []
    assert store.get_memories_by_category("fact", tenant_id="") == []
    assert store.query_candidates(tenant_id="") == []
    assert store.vector_search([0.1, 0.2], tenant_id="", temporal_as_of=200.0) == []
    assert store.lexical_search("project", tenant_id="", temporal_as_of=200.0) == []
    assert store.count_memories(tenant_id="") == 0
    assert store.count_active_memories(tenant_id="") == 0

    assert store.clear_memories(tenant_id="") == 0
    assert set(store._fallback_cache) == {"memory-a", "memory-b"}


def test_pgvector_offline_cache_rejects_cross_tenant_memory_id_collision():
    store = _offline_pg_store()
    store.insert_memory(_memory("shared-id", "tenant-a", "tenant A original"))

    with pytest.raises(RuntimeError, match="memory_id_conflict"):
        store.insert_memory(_memory("shared-id", "tenant-b", "tenant B overwrite"))

    assert store._fallback_cache["shared-id"]["tenant_id"] == "tenant-a"
    assert store._fallback_cache["shared-id"]["content"] == "tenant A original"


@pytest.mark.parametrize("tenant_id", ["", "tenant/escape", "tenant with spaces"])
def test_storage_insert_rejects_empty_or_malformed_tenant_ids(tenant_id):
    sqlite_store = SQLiteMemoryStore(":memory:")
    try:
        with pytest.raises(ValueError, match="tenant_id must match"):
            sqlite_store.insert_memory(_memory("bad-tenant", tenant_id))
    finally:
        sqlite_store.close()

    pg_store = _offline_pg_store()
    with pytest.raises(ValueError, match="tenant_id must match"):
        pg_store.insert_memory(_memory("bad-tenant", tenant_id))



def test_storage_insert_lineage_references_require_same_tenant():
    sqlite_store = SQLiteMemoryStore(
        ":memory:",
        encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
    )
    try:
        sqlite_store.insert_memory(_memory("lineage-target-a", "tenant-a"))
        sqlite_store.insert_memory(_memory("lineage-target-b", "tenant-b"))

        for field in ("supersedes", "superseded_by"):
            foreign_reference = _memory(f"foreign-{field}", "tenant-a")
            foreign_reference[field] = "lineage-target-b"
            with pytest.raises(RuntimeError, match="memory_lineage_tenant_violation"):
                sqlite_store.insert_memory(foreign_reference)

            same_tenant_reference = _memory(f"same-{field}", "tenant-a")
            same_tenant_reference[field] = "lineage-target-a"
            sqlite_store.insert_memory(same_tenant_reference)

        self_reference = _memory("self-reference", "tenant-a")
        self_reference["supersedes"] = "self-reference"
        with pytest.raises(ValueError, match="cannot reference the memory itself"):
            sqlite_store.insert_memory(self_reference)
    finally:
        sqlite_store.close()

    pg_store = _offline_pg_store()
    pg_store.insert_memory(_memory("lineage-target-a", "tenant-a"))
    pg_store.insert_memory(_memory("lineage-target-b", "tenant-b"))
    for field in ("supersedes", "superseded_by"):
        foreign_reference = _memory(f"offline-foreign-{field}", "tenant-a")
        foreign_reference[field] = "lineage-target-b"
        with pytest.raises(RuntimeError, match="memory_lineage_tenant_violation"):
            pg_store.insert_memory(foreign_reference)

        same_tenant_reference = _memory(f"offline-same-{field}", "tenant-a")
        same_tenant_reference[field] = "lineage-target-a"
        pg_store.insert_memory(same_tenant_reference)


def test_sqlite_supersession_cannot_link_across_tenants():
    store = SQLiteMemoryStore(":memory:")
    try:
        store.insert_memory(_memory("old-a", "tenant-a"))
        store.insert_memory(_memory("new-b", "tenant-b"))
        with pytest.raises(ValueError, match="cannot reference the memory itself"):
            store.mark_superseded("old-a", "old-a", tenant_id="tenant-a")
        store.mark_superseded("old-a", "new-b", tenant_id="tenant-a")

        old = store.get_memory_by_id("old-a", tenant_id="tenant-a")
        assert old is not None
        assert old.get("superseded_by") is None

        store.insert_memory(_memory("new-a", "tenant-a"))
        store.mark_superseded("old-a", "new-a", tenant_id="tenant-a")
        updated = store.get_memory_by_id("old-a", tenant_id="tenant-a")
        assert updated is not None
        assert updated["superseded_by"] == "new-a"
    finally:
        store.close()
