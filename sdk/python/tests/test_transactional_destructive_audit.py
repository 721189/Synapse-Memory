"""Transactional audit/mutation regression tests for destructive operations."""
import sqlite3
import time

import pytest

from synapse_memory.core.auth import AuditPersistenceError, SecurityManager
from synapse_memory.core.sqlite_db import SQLiteMemoryStore


def _memory(memory_id, tenant_id):
    return {
        "id": memory_id,
        "content": "synthetic transactional audit fixture",
        "category": "fact",
        "confidence": 0.9,
        "created_at": time.time(),
        "access_count": 0,
        "token_cost": 8,
        "embedding": [0.1] * 128,
        "tenant_id": tenant_id,
    }


def test_memory_delete_and_action_audit_commit_in_one_sqlite_transaction(tmp_path):
    db_path = str(tmp_path / "synapse-transactional-audit.db")
    store = SQLiteMemoryStore(db_path)
    manager = SecurityManager(db_path=db_path, fail_closed=True)
    tenant = "transactional_tenant"

    store.insert_memory(_memory("transactional-memory", tenant))

    def write_audit(connection, deleted):
        assert manager.log_audit_action(
            actor_key_id=None,
            tenant_id=tenant,
            action="MEMORY_ROW_DELETE",
            resource="transactional-memory",
            status="SUCCESS" if deleted else "NOT_FOUND",
            force_flush=True,
            connection=connection,
            transaction_managed=True,
        )

    store.delete_memory(
        "transactional-memory",
        tenant_id=tenant,
        audit_callback=write_audit,
    )

    assert store.get_memory_by_id("transactional-memory", tenant_id=tenant) is None
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT action, outcome, tenant_id FROM auth_audit_logs "
            "WHERE action = ? AND tenant_id = ?",
            ("MEMORY_ROW_DELETE", tenant),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0] == (
            "MEMORY_ROW_DELETE",
            "MEMORY_ROW_DELETE:SUCCESS:transactional-memory",
            tenant,
        )
    finally:
        conn.close()
        store.close()


def test_memory_delete_rolls_back_when_transactional_action_audit_fails(tmp_path):
    db_path = str(tmp_path / "synapse-transactional-audit-failure.db")
    store = SQLiteMemoryStore(db_path)
    store.insert_memory(_memory("transactional-memory-failure", "tenant-failure"))

    def unavailable_audit(_connection, _outcome):
        raise AuditPersistenceError("synthetic audit persistence failure")

    with pytest.raises(AuditPersistenceError):
        store.delete_memory(
            "transactional-memory-failure",
            tenant_id="tenant-failure",
            audit_callback=unavailable_audit,
        )

    assert store.get_memory_by_id(
        "transactional-memory-failure", tenant_id="tenant-failure"
    ) is not None
    store.close()
