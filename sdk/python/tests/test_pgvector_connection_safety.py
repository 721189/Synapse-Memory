"""Unit tests for PostgreSQL connection-pool security cleanup."""
import threading
import unittest

import synapse_memory.core.pgvector_db as pgvector_module
from synapse_memory.core.pgvector_db import PGVectorMemoryStore, _safe_database_error_label


class FakeConnection:
    def __init__(self, rollback_error=None):
        self.rollback_error = rollback_error
        self.rollback_calls = 0
        self.closed = False

    def rollback(self):
        self.rollback_calls += 1
        if self.rollback_error is not None:
            raise self.rollback_error

    def close(self):
        self.closed = True


class FakePool:
    def __init__(self):
        self.returned = []
        self.discarded = []
        self.closed_all = False

    def putconn(self, connection, close=False):
        if close:
            connection.close()
            self.discarded.append(connection)
        else:
            self.returned.append(connection)

    def closeall(self):
        self.closed_all = True


class TestPostgresConnectionCleanup(unittest.TestCase):
    def test_fail_closed_mode_rejects_development_placeholder_dsn(self):
        with self.assertRaisesRegex(RuntimeError, "refuses the development placeholder DSN"):
            PGVectorMemoryStore(
                connection_string=(
                    "postgresql://synapse_admin:CHANGEME_dev_only@127.0.0.1:5432/synapse_cognitive"
                ),
                auto_init=False,
                fail_closed=True,
                encryption_provider=object(),
            )

    def make_store(self, pool):
        store = PGVectorMemoryStore.__new__(PGVectorMemoryStore)
        store._pool = pool
        store._pool_lock = threading.RLock()
        store._pool_connection_owners = {}
        return store

    @staticmethod
    def register_lease(store, connection):
        if store._pool is not None:
            store._pool_connection_owners[id(connection)] = store._pool

    def test_direct_connection_uses_bounded_timeout_when_pool_unavailable(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        connection = Mock()
        driver = SimpleNamespace(connect=Mock(return_value=connection))
        store = self.make_store(None)
        store.connection_string = "postgresql://runtime.invalid/db"

        with patch.object(pgvector_module, "psycopg2", driver):
            result = store._get_connection()

        driver.connect.assert_called_once_with(
            "postgresql://runtime.invalid/db", connect_timeout=5
        )
        self.assertIs(result, connection)

    def test_database_error_label_uses_safe_root_cause_and_sqlstate(self):
        class FakePgError(Exception):
            pgcode = "42501"

        cause = FakePgError("password=secret; SQL: SELECT * FROM private_data")
        outer = RuntimeError("postgresql://user:password@host/db")
        outer.__cause__ = cause

        rendered = _safe_database_error_label(outer)

        self.assertEqual(rendered, "FakePgError (SQLSTATE 42501)")
        self.assertNotIn("secret", rendered)
        self.assertNotIn("SELECT", rendered)
        self.assertNotIn("postgres" + "ql://", rendered)

    def test_database_error_label_without_sqlstate_omits_driver_message(self):
        rendered = _safe_database_error_label(
            RuntimeError("token=secret; connection string must not leak")
        )
        self.assertEqual(rendered, "RuntimeError")
        self.assertNotIn("secret", rendered)
        self.assertNotIn("connection string", rendered)

    def test_connection_is_discarded_when_rollback_fails(self):
        pool = FakePool()
        connection = FakeConnection(RuntimeError("transaction state unavailable"))
        store = self.make_store(pool)
        self.register_lease(store, connection)

        store._return_connection(connection)

        self.assertEqual(connection.rollback_calls, 1)
        self.assertEqual(pool.returned, [])
        self.assertEqual(pool.discarded, [connection])
        self.assertTrue(connection.closed)

    def test_connection_returns_to_pool_only_after_successful_rollback(self):
        pool = FakePool()
        connection = FakeConnection()
        store = self.make_store(pool)
        self.register_lease(store, connection)

        store._return_connection(connection)

        self.assertEqual(connection.rollback_calls, 1)
        self.assertEqual(pool.returned, [connection])
        self.assertEqual(pool.discarded, [])
        self.assertFalse(connection.closed)

    def test_connection_is_closed_if_pool_rejects_return(self):
        class RejectingPool:
            def putconn(self, connection, close=False):
                raise RuntimeError("pool unavailable")

        connection = FakeConnection()
        store = self.make_store(RejectingPool())
        self.register_lease(store, connection)

        store._return_connection(connection)

        self.assertTrue(connection.closed)


if __name__ == "__main__":
    unittest.main()
