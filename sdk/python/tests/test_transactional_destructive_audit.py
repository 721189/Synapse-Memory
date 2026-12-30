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

    memory_id = "m" * 128
    store.insert_memory(_memory(memory_id, tenant))

    def write_audit(connection, deleted):
        assert manager.log_audit_action(
            actor_key_id=None,
            tenant_id=tenant,
            action="MEMORY_ROW_DELETE",
            resource="memory",
            status="SUCCESS" if deleted else "NOT_FOUND",
            force_flush=True,
            connection=connection,
            transaction_managed=True,
        )

    store.delete_memory(
        memory_id,
        tenant_id=tenant,
        audit_callback=write_audit,
    )

    assert store.get_memory_by_id(memory_id, tenant_id=tenant) is None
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
            "MEMORY_ROW_DELETE:SUCCESS:memory",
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


def test_memory_retract_and_audit_commit_together_or_roll_back_together(tmp_path):
    db_path = str(tmp_path / "synapse-transactional-retract-audit.db")
    store = SQLiteMemoryStore(db_path)
    manager = SecurityManager(db_path=db_path, fail_closed=True)
    tenant = "transactional_retract_tenant"

    committed_id = "retract-commit"
    failed_id = "retract-rollback"
    store.insert_memory(_memory(committed_id, tenant))
    store.insert_memory(_memory(failed_id, tenant))

    def write_retract_audit(connection, changed):
        assert changed is True
        assert manager.log_audit_action(
            actor_key_id=None,
            tenant_id=tenant,
            action="MEMORY_RETRACT",
            resource="memory",
            status="SUCCESS",
            force_flush=True,
            connection=connection,
            transaction_managed=True,
        )

    assert store.retract_memory(
        committed_id,
        tenant_id=tenant,
        reason="user_requested",
        audit_callback=write_retract_audit,
    ) is True
    committed = store.get_memory_by_id(committed_id, tenant_id=tenant)
    assert committed is not None
    assert committed["retracted_at"] is not None

    def unavailable_audit(_connection, _outcome):
        raise AuditPersistenceError("synthetic retract audit failure")

    with pytest.raises(AuditPersistenceError):
        store.retract_memory(
            failed_id,
            tenant_id=tenant,
            reason="user_requested",
            audit_callback=unavailable_audit,
        )

    failed = store.get_memory_by_id(failed_id, tenant_id=tenant)
    assert failed is not None
    assert failed["retracted_at"] is None

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT action, outcome, tenant_id FROM auth_audit_logs "
            "WHERE action = ? AND tenant_id = ?",
            ("MEMORY_RETRACT", tenant),
        ).fetchall()
        assert rows == [
            ("MEMORY_RETRACT", "MEMORY_RETRACT:SUCCESS:memory", tenant)
        ]
    finally:
        conn.close()
        store.close()
        manager.close()


def test_memory_clear_and_audit_commit_together_or_roll_back_together(tmp_path):
    db_path = str(tmp_path / "synapse-transactional-clear-audit.db")
    store = SQLiteMemoryStore(db_path)
    manager = SecurityManager(db_path=db_path, fail_closed=True)
    committed_tenant = "transactional_clear_commit"
    failed_tenant = "transactional_clear_rollback"
    committed_id = "clear-commit"
    failed_id = "clear-rollback"
    store.insert_memory(_memory(committed_id, committed_tenant))
    store.insert_memory(_memory(failed_id, failed_tenant))

    def write_clear_audit(connection, deleted_count):
        assert deleted_count == 1
        assert manager.log_audit_action(
            actor_key_id=None,
            tenant_id=committed_tenant,
            action="MEMORIES_CLEAR",
            resource="memories",
            status="MEMORY_STORE_ONLY",
            force_flush=True,
            connection=connection,
            transaction_managed=True,
        )

    assert store.clear_memories(
        tenant_id=committed_tenant,
        audit_callback=write_clear_audit,
    ) == 1
    assert store.get_memory_by_id(committed_id, tenant_id=committed_tenant) is None

    def unavailable_audit(_connection, _outcome):
        raise AuditPersistenceError("synthetic clear audit failure")

    with pytest.raises(AuditPersistenceError):
        store.clear_memories(
            tenant_id=failed_tenant,
            audit_callback=unavailable_audit,
        )

    assert store.get_memory_by_id(failed_id, tenant_id=failed_tenant) is not None

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT action, outcome, tenant_id FROM auth_audit_logs "
            "WHERE action = ? AND tenant_id = ?",
            ("MEMORIES_CLEAR", committed_tenant),
        ).fetchall()
        assert rows == [
            ("MEMORIES_CLEAR", "MEMORIES_CLEAR:MEMORY_STORE_ONLY", committed_tenant)
        ]
        failed_rows = conn.execute(
            "SELECT id FROM auth_audit_logs WHERE tenant_id = ? AND action = ?",
            (failed_tenant, "MEMORIES_CLEAR"),
        ).fetchall()
        assert failed_rows == []
    finally:
        conn.close()
        store.close()
        manager.close()