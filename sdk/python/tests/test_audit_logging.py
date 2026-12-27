"""Regression tests for durable subject-erasure audit records."""

import json
import threading
import time

from synapse_memory.core.auth import SecurityManager


class FakeCursor:
    def __init__(self):
        self.sql = None
        self.rows = None

    def executemany(self, sql, rows):
        self.sql = sql
        self.rows = list(rows)


class FakeConnection:
    def __init__(self, fail_commit=False):
        self.fake_cursor = FakeCursor()
        self.fail_commit = fail_commit
        self.committed = False

    def cursor(self):
        return self.fake_cursor

    def commit(self):
        if self.fail_commit:
            raise RuntimeError("synthetic audit datastore failure")
        self.committed = True


def _manager_with_connection(connection):
    manager = object.__new__(SecurityManager)
    manager._auth_lock = threading.Lock()
    manager._audit_buffer = []
    manager._last_audit_flush = time.time()
    manager._get_connection = lambda: connection
    manager._return_connection = lambda _connection: None
    manager._format_sql = lambda sql: sql
    return manager


def test_subject_erasure_audit_is_committed_and_persists_only_receipt_digest():
    connection = FakeConnection()
    manager = _manager_with_connection(connection)
    persisted = manager.log_audit_action(
        actor_key_id="key-1",
        tenant_id="tenant-a",
        action="SUBJECT_ERASURE",
        resource="subject-12345",
        status="COMPLETED",
        route="/api/memories/erase-subject",
        client_ip="127.0.0.1",
        metadata={
            "receipt_hash": "a" * 64,
            "subject_id": "must-not-be-persisted",
        },
        force_flush=True,
    )

    assert persisted is True
    assert connection.committed is True
    assert manager._audit_buffer == []
    assert "metadata_json" in connection.fake_cursor.sql
    row = connection.fake_cursor.rows[0]
    assert row[4] == "/api/memories/erase-subject"
    assert row[5] == "SUBJECT_ERASURE"
    assert row[6] == "SUBJECT_ERASURE:COMPLETED:subject"
    assert all("subject-12345" not in str(value) for value in row)
    assert json.loads(row[8]) == {"receipt_hash": "a" * 64}
    assert "must-not-be-persisted" not in row[8]


def test_subject_erasure_audit_reports_uncommitted_row_and_rebuffers_on_db_failure():
    connection = FakeConnection(fail_commit=True)
    manager = _manager_with_connection(connection)

    persisted = manager.log_audit_action(
        actor_key_id="key-1",
        tenant_id="tenant-a",
        action="SUBJECT_ERASURE",
        resource="receipt-456",
        status="PARTIAL",
        metadata={"receipt_hash": "b" * 64},
        force_flush=True,
    )

    assert persisted is False
    assert connection.committed is False
    assert len(manager._audit_buffer) == 1
    assert manager._audit_buffer[0][8] == json.dumps(
        {"receipt_hash": "b" * 64},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def test_subject_erasure_audit_rebuffers_when_connection_acquisition_fails():
    manager = _manager_with_connection(None)

    def unavailable_connection():
        raise RuntimeError("synthetic connection failure")

    manager._get_connection = unavailable_connection
    persisted = manager.log_audit_action(
        actor_key_id="key-1",
        tenant_id="tenant-a",
        action="SUBJECT_ERASURE",
        resource="receipt-789",
        status="COMPLETED",
        metadata={"receipt_hash": "c" * 64},
        force_flush=True,
    )

    assert persisted is False
    assert len(manager._audit_buffer) == 1
    assert manager._audit_buffer[0][8] == json.dumps(
        {"receipt_hash": "c" * 64},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def test_non_erasure_metadata_is_not_persisted():
    connection = FakeConnection()
    manager = _manager_with_connection(connection)

    persisted = manager.log_audit_action(
        actor_key_id="key-1",
        tenant_id="tenant-a",
        action="MEMORIES_CLEAR",
        resource="memories",
        metadata={
            "deleted_count": 3,
            "subject_id": "must-not-be-persisted",
            "reason": "free-form input",
        },
        force_flush=True,
    )

    assert persisted is True
    assert connection.committed is True
    assert json.loads(connection.fake_cursor.rows[0][8]) == {}
