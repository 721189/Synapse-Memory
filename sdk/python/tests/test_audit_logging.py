"""Regression tests for durable subject-erasure audit records."""

import json
import sqlite3
import threading
import time


import synapse_memory.core.auth as auth_module
from synapse_memory.core.auth import AuditPersistenceError, SecurityManager


class FakeCursor:
    def __init__(self):
        self.sql = None
        self.rows = None
        self.current_row = None

    def executemany(self, sql, rows):
        self.sql = sql
        self.rows = list(rows)

    def execute(self, sql, params=None):
        record_id = params[0] if params else None
        self.current_row = next(
            (tuple(row) + (None,) for row in (self.rows or []) if row[0] == record_id),
            None,
        )

    def fetchone(self):
        return self.current_row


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
    manager._audit_flush_lock = threading.Lock()
    manager._is_postgres = False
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
    row = connection.fake_cursor.rows[0]
    assert row[8] is None
    assert all("must-not-be-persisted" not in str(value) for value in row)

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


class CommitAcknowledgementLostConnection:
    """Simulate a database commit succeeding before its acknowledgement is lost."""

    def __init__(self, connection):
        self.connection = connection
        self.lose_first_acknowledgement = True

    def cursor(self):
        return self.connection.cursor()

    def commit(self):
        self.connection.commit()
        if self.lose_first_acknowledgement:
            self.lose_first_acknowledgement = False
            raise OSError("synthetic connection loss after successful commit")


def test_audit_retry_is_idempotent_when_commit_acknowledgement_is_lost():
    database = sqlite3.connect(":memory:")
    database.execute(
        """
        CREATE TABLE auth_audit_logs (
            id TEXT PRIMARY KEY,
            timestamp REAL NOT NULL,
            key_id TEXT,
            tenant_id TEXT,
            route TEXT NOT NULL,
            action TEXT NOT NULL,
            outcome TEXT NOT NULL,
            client_ip TEXT,
            metadata_json TEXT,
            operation_id TEXT
        )
        """
    )
    connection = CommitAcknowledgementLostConnection(database)
    manager = _manager_with_connection(connection)

    persisted = manager.log_audit_action(
        actor_key_id="key-1",
        tenant_id="tenant-a",
        action="SUBJECT_ERASURE",
        resource="receipt-ack-loss",
        status="COMPLETED",
        metadata={
            "receipt_hash": "d" * 64,
            "subject_id": "must-not-be-persisted",
        },
        force_flush=True,
    )

    # The database committed the row, but the client did not receive its
    # acknowledgement. The manager must report uncertainty and retain the
    # same event for a safe retry.
    assert persisted is False
    assert len(manager._audit_buffer) == 1
    original_event_id = manager._audit_buffer[0][0]
    assert database.execute(
        "SELECT COUNT(*) FROM auth_audit_logs"
    ).fetchone()[0] == 1

    # Retrying the exact buffered event must not fail on its existing primary
    # key or create a duplicate.
    assert manager._flush_audit_buffer() is True

    rows = database.execute(
        "SELECT id, metadata_json FROM auth_audit_logs"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == original_event_id
    assert json.loads(rows[0][1]) == {"receipt_hash": "d" * 64}
    assert "must-not-be-persisted" not in rows[0][1]
    assert manager._audit_buffer == []
    database.close()

def test_audit_retry_rejects_sqlite_audit_id_collision_with_different_event():
    database = sqlite3.connect(":memory:")
    database.execute(
        """
        CREATE TABLE auth_audit_logs (
            id TEXT PRIMARY KEY,
            timestamp REAL NOT NULL,
            key_id TEXT,
            tenant_id TEXT,
            route TEXT NOT NULL,
            action TEXT NOT NULL,
            outcome TEXT NOT NULL,
            client_ip TEXT,
            metadata_json TEXT,
            operation_id TEXT
        )
        """
    )
    original = (
        "audit_sqlite_collision",
        123.5,
        "key-1",
        "tenant-original",
        "/original",
        "AUTH_CHECK",
        "SUCCESS",
        "127.0.0.1",
        '{"kind":"original"}',
    )
    conflicting = (
        original[0],
        original[1],
        original[2],
        "tenant-other",
        "/tampered",
        original[5],
        original[6],
        original[7],
        '{"kind":"tampered"}',
    )
    database.execute(
        "INSERT INTO auth_audit_logs "
        "(id, timestamp, key_id, tenant_id, route, action, outcome, client_ip, metadata_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        original,
    )
    database.commit()

    manager = _manager_with_connection(database)
    manager._audit_buffer = [conflicting]
    assert manager._flush_audit_buffer() is False

    assert manager._audit_buffer == [conflicting]
    stored = database.execute(
        "SELECT id, timestamp, key_id, tenant_id, route, action, outcome, client_ip, metadata_json "
        "FROM auth_audit_logs WHERE id = ?",
        (original[0],),
    ).fetchone()
    assert tuple(stored) == original
    assert database.execute("SELECT COUNT(*) FROM auth_audit_logs").fetchone()[0] == 1
    database.close()

def test_audit_retry_rejects_sqlite_audit_row_linked_to_key_operation():
    database = sqlite3.connect(":memory:")
    database.execute(
        """
        CREATE TABLE auth_audit_logs (
            id TEXT PRIMARY KEY,
            timestamp REAL NOT NULL,
            key_id TEXT,
            tenant_id TEXT,
            route TEXT NOT NULL,
            action TEXT NOT NULL,
            outcome TEXT NOT NULL,
            client_ip TEXT,
            metadata_json TEXT,
            operation_id TEXT
        )
        """
    )
    buffered = (
        "audit_sqlite_operation_link_collision",
        456.75,
        "key-1",
        "tenant-a",
        "/auth/check",
        "AUTH_CHECK",
        "SUCCESS",
        "127.0.0.1",
        '{"kind":"same-event-fields"}',
    )
    database.execute(
        "INSERT INTO auth_audit_logs "
        "(id, timestamp, key_id, tenant_id, route, action, outcome, client_ip, metadata_json, operation_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        buffered + ("operation_123",),
    )
    database.commit()

    manager = _manager_with_connection(database)
    manager._audit_buffer = [buffered]
    assert manager._flush_audit_buffer() is False

    assert manager._audit_buffer == [buffered]
    stored = database.execute(
        "SELECT id, timestamp, key_id, tenant_id, route, action, outcome, "
        "client_ip, metadata_json, operation_id FROM auth_audit_logs WHERE id = ?",
        (buffered[0],),
    ).fetchone()
    assert tuple(stored) == buffered + ("operation_123",)
    assert database.execute("SELECT COUNT(*) FROM auth_audit_logs").fetchone()[0] == 1
    database.close()



def _manager_with_sqlite_audit_db(db_path, *, fail_closed):
    manager = object.__new__(SecurityManager)
    manager._auth_lock = threading.Lock()
    manager._audit_flush_lock = threading.Lock()
    manager._is_postgres = False
    manager.fail_closed = fail_closed
    manager._audit_buffer = []
    manager._last_audit_flush = time.time()
    manager._get_connection = lambda: sqlite3.connect(str(db_path))
    manager._return_connection = lambda connection: connection.close()
    manager._format_sql = lambda sql: sql

    database = sqlite3.connect(str(db_path))
    database.execute(
        """
        CREATE TABLE auth_audit_logs (
            id TEXT PRIMARY KEY,
            timestamp REAL NOT NULL,
            key_id TEXT,
            tenant_id TEXT,
            route TEXT NOT NULL,
            action TEXT NOT NULL,
            outcome TEXT NOT NULL,
            client_ip TEXT,
            metadata_json TEXT,
            operation_id TEXT
        )
        """
    )
    database.commit()
    database.close()
    return manager


def test_fail_closed_auth_audit_is_committed_before_log_call_returns(tmp_path):
    database_path = tmp_path / "auth-audit.sqlite3"
    manager = _manager_with_sqlite_audit_db(
        database_path, fail_closed=True
    )

    event_id = manager._log_audit(
        "key-1",
        "tenant-a",
        "/api/memories",
        "AUTH_CHECK",
        "ALLOWED",
        "127.0.0.1",
    )

    assert manager._audit_buffer == []
    database = sqlite3.connect(str(database_path))
    try:
        rows = database.execute(
            "SELECT id, tenant_id, action, outcome FROM auth_audit_logs"
        ).fetchall()
    finally:
        database.close()
    assert rows == [(event_id, "tenant-a", "AUTH_CHECK", "ALLOWED")]


def test_fail_closed_audit_failure_aborts_and_retains_event_for_retry():
    manager = _manager_with_connection(None)
    manager.fail_closed = True

    def unavailable_connection():
        raise OSError("synthetic connection outage")

    manager._get_connection = unavailable_connection

    try:
        manager._log_audit(
            "key-1",
            "tenant-a",
            "/api/memories",
            "AUTH_CHECK",
            "ALLOWED",
            None,
        )
    except RuntimeError as exc:
        assert str(exc) == (
            "Required security audit persistence failed; operation aborted."
        )
    else:
        raise AssertionError("fail-closed audit write unexpectedly returned")

    assert len(manager._audit_buffer) == 1
    assert manager._audit_buffer[0][5:7] == ("AUTH_CHECK", "ALLOWED")


def test_fail_closed_audit_retry_buffer_has_hard_capacity(monkeypatch):
    monkeypatch.setattr(auth_module, "_AUDIT_BUFFER_CAPACITY", 2)
    manager = _manager_with_connection(None)
    manager.fail_closed = True

    def unavailable_connection():
        raise OSError("synthetic connection outage")

    manager._get_connection = unavailable_connection

    for index in range(3):
        try:
            manager._log_audit(
                None,
                None,
                "/api/auth/keys",
                f"AUTH_ATTEMPT_{index}",
                "DENIED_INVALID_KEY",
                None,
            )
        except AuditPersistenceError:
            pass
        else:
            raise AssertionError("fail-closed audit write unexpectedly returned")

    # The first two events remain queued in order; the third is rejected
    # rather than allowing the in-memory retry queue to exceed its hard cap.
    assert len(manager._audit_buffer) == 2
    assert [row[5] for row in manager._audit_buffer] == [
        "AUTH_ATTEMPT_0",
        "AUTH_ATTEMPT_1",
    ]
    assert manager.audit_buffer_status() == (2, 1)


def test_fail_closed_audit_retry_buffer_capacity_counts_inflight_batch(monkeypatch):
    monkeypatch.setattr(auth_module, "_AUDIT_BUFFER_CAPACITY", 1)
    manager = _manager_with_connection(None)
    manager.fail_closed = True
    manager._audit_buffer = []
    manager._audit_buffer_inflight_count = 1

    try:
        manager._log_audit(None, None, "/api/auth/keys", "AUTH_CHECK", "DENIED_INVALID_KEY", None)
    except AuditPersistenceError:
        pass
    else:
        raise AssertionError("audit write bypassed the in-flight capacity limit")

    assert manager.audit_buffer_status() == (1, 1)


def test_fail_closed_audit_buffer_reserves_capacity_for_concurrent_first_writes(monkeypatch):
    monkeypatch.setattr(auth_module, "_AUDIT_BUFFER_CAPACITY", 1)
    commit_entered = threading.Event()
    allow_commit = threading.Event()

    class BlockingCommitConnection(FakeConnection):
        def commit(self):
            commit_entered.set()
            assert allow_commit.wait(timeout=3)
            super().commit()

    connection = BlockingCommitConnection()
    manager = _manager_with_connection(connection)
    manager.fail_closed = True
    outcome = {}

    def first_writer():
        outcome["event_id"] = manager._log_audit(
            "key-1", "tenant-a", "/api/memories", "AUTH_CHECK", "ALLOWED", None
        )

    worker = threading.Thread(target=first_writer)
    worker.start()
    assert commit_entered.wait(timeout=2)

    # The first direct database write holds the sole capacity reservation. A
    # simultaneous request must fail before opening another database write.
    assert manager.audit_buffer_status() == (1, 0)
    try:
        manager._log_audit(
            "key-2", "tenant-a", "/api/memories", "AUTH_CHECK", "ALLOWED", None
        )
    except AuditPersistenceError:
        pass
    else:
        raise AssertionError("concurrent audit write bypassed reserved capacity")

    assert manager.audit_buffer_status() == (1, 1)
    allow_commit.set()
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert "event_id" in outcome
    assert manager.audit_buffer_status() == (0, 1)


def test_fail_closed_audit_retry_buffer_capacity_counts_inflight_batch(monkeypatch):
    monkeypatch.setattr(auth_module, "_AUDIT_BUFFER_CAPACITY", 1)
    manager = _manager_with_connection(None)
    manager.fail_closed = True
    manager._audit_buffer = []
    manager._audit_buffer_inflight_count = 1

    try:
        manager._log_audit(None, None, "/api/auth/keys", "AUTH_CHECK", "DENIED_INVALID_KEY", None)
    except AuditPersistenceError:
        pass
    else:
        raise AssertionError("audit write bypassed the in-flight capacity limit")

    assert manager.audit_buffer_status() == (1, 1)


def test_fail_closed_audit_buffer_reserves_capacity_for_concurrent_first_writes(monkeypatch):
    monkeypatch.setattr(auth_module, "_AUDIT_BUFFER_CAPACITY", 1)
    commit_entered = threading.Event()
    allow_commit = threading.Event()

    class BlockingCommitConnection(FakeConnection):
        def commit(self):
            commit_entered.set()
            assert allow_commit.wait(timeout=3)
            super().commit()

    connection = BlockingCommitConnection()
    manager = _manager_with_connection(connection)
    manager.fail_closed = True
    outcome = {}

    def first_writer():
        outcome["event_id"] = manager._log_audit(
            "key-1", "tenant-a", "/api/memories", "AUTH_CHECK", "ALLOWED", None
        )

    worker = threading.Thread(target=first_writer)
    worker.start()
    assert commit_entered.wait(timeout=2)

    # The first direct database write holds the sole capacity reservation. A
    # simultaneous request must fail before opening another database write.
    assert manager.audit_buffer_status() == (1, 0)
    try:
        manager._log_audit(
            "key-2", "tenant-a", "/api/memories", "AUTH_CHECK", "ALLOWED", None
        )
    except AuditPersistenceError:
        pass
    else:
        raise AssertionError("concurrent audit write bypassed reserved capacity")

    assert manager.audit_buffer_status() == (1, 1)
    allow_commit.set()
    worker.join(timeout=3)
    assert not worker.is_alive()
    assert "event_id" in outcome
    assert manager.audit_buffer_status() == (0, 1)


def test_fail_closed_log_audit_action_does_not_swallow_persistence_failure():
    manager = _manager_with_connection(None)
    manager.fail_closed = True

    def unavailable_connection():
        raise OSError("synthetic connection outage")

    manager._get_connection = unavailable_connection

    try:
        manager.log_audit_action(
            actor_key_id="key-1",
            tenant_id="tenant-a",
            action="MEMORY_RETRACT",
            resource="memory-1",
        )
    except RuntimeError as exc:
        assert str(exc) == (
            "Required security audit persistence failed; operation aborted."
        )
    else:
        raise AssertionError("fail-closed audit action unexpectedly returned")

    assert len(manager._audit_buffer) == 1


def test_non_fail_closed_audit_keeps_batched_best_effort_behavior():
    manager = _manager_with_connection(None)
    manager.fail_closed = False

    def unexpected_connection():
        raise AssertionError("best-effort audit should not flush before threshold")

    manager._get_connection = unexpected_connection
    event_id = manager._log_audit(
        "key-1",
        "tenant-a",
        "/api/memories",
        "AUTH_CHECK",
        "ALLOWED",
        None,
    )

    assert manager._audit_buffer[0][0] == event_id
    assert len(manager._audit_buffer) == 1


def test_fail_closed_audit_reuses_caller_connection_without_pool_checkout():
    connection = FakeConnection()
    manager = _manager_with_connection(connection)
    manager.fail_closed = True
    returned = []

    def unexpected_checkout():
        raise AssertionError("audit flush must reuse the caller's connection")

    manager._get_connection = unexpected_checkout
    manager._return_connection = lambda value: returned.append(value)

    event_id = manager._log_audit(
        "key-1",
        "tenant-a",
        "/api/memories",
        "AUTH_CHECK",
        "ALLOWED",
        "127.0.0.1",
        connection=connection,
    )

    assert connection.committed is True
    assert manager._audit_buffer == []
    assert connection.fake_cursor.rows[0][0] == event_id
    assert returned == []


def test_fail_closed_audit_database_io_does_not_hold_auth_state_lock():
    manager = _manager_with_connection(None)
    manager.fail_closed = True

    class LockCheckingConnection(FakeConnection):
        def __init__(self):
            super().__init__()
            self.auth_lock_was_available_during_commit = False

        def commit(self):
            acquired = manager._auth_lock.acquire(timeout=1)
            self.auth_lock_was_available_during_commit = acquired
            if acquired:
                manager._auth_lock.release()
            super().commit()

    connection = LockCheckingConnection()
    event_id = manager._log_audit(
        "key-1",
        "tenant-a",
        "/api/memories",
        "AUTH_CHECK",
        "ALLOWED",
        None,
        connection=connection,
    )

    assert connection.committed is True
    assert connection.auth_lock_was_available_during_commit is True
    assert manager._audit_buffer == []
    assert connection.fake_cursor.rows[0][0] == event_id


def test_fail_closed_audit_commits_can_run_concurrently():
    manager = _manager_with_connection(None)
    manager.fail_closed = True
    commit_barrier = threading.Barrier(2, timeout=5)
    connections = []

    class ConcurrentCommitConnection(FakeConnection):
        def commit(self):
            commit_barrier.wait()
            super().commit()

    for _ in range(2):
        connections.append(ConcurrentCommitConnection())

    errors = []

    def write_audit_event(index, connection):
        try:
            manager._log_audit(
                "key-{}".format(index),
                "tenant-a",
                "/api/memories",
                "AUTH_CHECK",
                "ALLOWED",
                None,
                connection=connection,
            )
        except Exception as exc:  # surfaced to the main test thread
            errors.append(exc)

    threads = [
        threading.Thread(target=write_audit_event, args=(i, connection))
        for i, connection in enumerate(connections)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=8)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert all(connection.committed for connection in connections)
    assert manager._audit_buffer == []


def test_fail_closed_write_waits_for_inflight_retry_flush():
    manager = _manager_with_connection(None)
    manager.fail_closed = True
    pending_record = (
        "audit_retry_pending",
        time.time(),
        "key-old",
        "tenant-a",
        "/api/previous",
        "AUTH_CHECK",
        "ALLOWED",
        None,
        None,
    )
    with manager._auth_lock:
        manager._audit_buffer.append(pending_record)

    flush_entered_commit = threading.Event()
    release_retry_commit = threading.Event()
    retry_path_entered = threading.Event()
    writer_finished = threading.Event()
    errors = []
    results = {}

    class BlockingRetryConnection(FakeConnection):
        def commit(self):
            flush_entered_commit.set()
            if not release_retry_commit.wait(timeout=5):
                raise RuntimeError("timed out waiting to release retry commit")
            super().commit()

    class NewAuditConnection(FakeConnection):
        def __init__(self):
            super().__init__()
            self.commit_started = threading.Event()

        def commit(self):
            self.commit_started.set()
            super().commit()

    retry_connection = BlockingRetryConnection()
    new_event_connection = NewAuditConnection()
    original_flush = manager._flush_audit_buffer

    def observe_retry_flush(connection=None):
        retry_path_entered.set()
        return original_flush(connection=connection)

    manager._flush_audit_buffer = observe_retry_flush

    def flush_previous_failure():
        try:
            results["retry_committed"] = original_flush(
                connection=retry_connection
            )
        except Exception as exc:
            errors.append(exc)

    def write_new_event():
        try:
            results["new_event_id"] = manager._log_audit(
                "key-new",
                "tenant-a",
                "/api/current",
                "AUTH_CHECK",
                "ALLOWED",
                None,
                connection=new_event_connection,
            )
        except Exception as exc:
            errors.append(exc)
        finally:
            writer_finished.set()

    retry_thread = threading.Thread(target=flush_previous_failure)
    retry_thread.start()
    assert flush_entered_commit.wait(timeout=2)

    writer_thread = threading.Thread(target=write_new_event)
    writer_thread.start()
    assert retry_path_entered.wait(timeout=2)
    assert not writer_finished.is_set()
    assert not new_event_connection.commit_started.is_set()

    release_retry_commit.set()
    retry_thread.join(timeout=3)
    writer_thread.join(timeout=3)

    assert not retry_thread.is_alive()
    assert not writer_thread.is_alive()
    assert errors == []
    assert results["retry_committed"] is True
    assert results["new_event_id"] == new_event_connection.fake_cursor.rows[0][0]
    assert retry_connection.fake_cursor.rows[0][0] == "audit_retry_pending"
    assert retry_connection.committed is True
    assert new_event_connection.committed is True
    assert manager._audit_buffer == []
