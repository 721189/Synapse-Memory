"""Regression tests for safe disposal of PostgreSQL connection pools."""

import threading
import unittest
from unittest.mock import patch

from synapse_memory.core import auth as auth_module
from synapse_memory.core import pgvector_db as pgvector_module
from synapse_memory.core.auth import SecurityManager
from synapse_memory.core.pgvector_db import PGVectorMemoryStore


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
    def __init__(self, *, fail_return=False, fail_discard=False, fail_closeall=False):
        self.fail_return = fail_return
        self.fail_discard = fail_discard
        self.fail_closeall = fail_closeall
        self.returned = []
        self.discarded = []
        self.checked_out = set()
        self.closeall_calls = 0

    def getconn(self):
        connection = FakeConnection()
        self.checked_out.add(connection)
        return connection

    def putconn(self, connection, close=False):
        if close and self.fail_discard:
            # Simulate psycopg2 raising before clearing its _used/_rused entries.
            raise RuntimeError("pool discard failed")
        if not close and self.fail_return:
            raise RuntimeError("pool return failed")
        self.checked_out.discard(connection)
        if close:
            connection.close()
            self.discarded.append(connection)
        else:
            self.returned.append(connection)

    def closeall(self):
        self.closeall_calls += 1
        if self.fail_closeall:
            raise RuntimeError("pool closeall failed")
        for connection in list(self.checked_out):
            connection.close()
        self.checked_out.clear()


class FakeDriver:
    def __init__(self, connection):
        self.connection = connection
        self.calls = 0

    def connect(self, *args, **kwargs):
        self.calls += 1
        return self.connection


class TestSecurityManagerConnectionCleanup(unittest.TestCase):
    def make_manager(self, pool):
        manager = SecurityManager.__new__(SecurityManager)
        manager._is_postgres = True
        manager.connection_string = "postgresql://test.invalid/db"
        manager._pool = pool
        manager._pool_lock = threading.RLock()
        manager._pool_connection_owners = {}
        return manager

    def checkout(self, manager):
        connection = manager._get_connection()
        self.assertIn(id(connection), manager._pool_connection_owners)
        return connection

    def test_connection_is_discarded_when_rollback_fails(self):
        pool = FakePool()
        manager = self.make_manager(pool)
        connection = self.checkout(manager)
        connection.rollback_error = RuntimeError("transaction state unavailable")

        manager._return_connection(connection)

        self.assertEqual(connection.rollback_calls, 1)
        self.assertNotIn(connection, pool.checked_out)
        self.assertEqual(pool.discarded, [connection])
        self.assertTrue(connection.closed)
        self.assertIs(manager._pool, pool)

    def test_connection_returns_to_pool_only_after_successful_rollback(self):
        pool = FakePool()
        manager = self.make_manager(pool)
        connection = self.checkout(manager)

        manager._return_connection(connection)

        self.assertEqual(connection.rollback_calls, 1)
        self.assertEqual(pool.returned, [connection])
        self.assertFalse(connection.closed)
        self.assertIs(manager._pool, pool)

    def test_connection_is_closed_if_pool_rejects_normal_return(self):
        pool = FakePool(fail_return=True)
        manager = self.make_manager(pool)
        connection = self.checkout(manager)

        manager._return_connection(connection)

        self.assertTrue(connection.closed)
        self.assertEqual(pool.closeall_calls, 1)
        self.assertIsNone(manager._pool)
        self.assertEqual(manager._pool_connection_owners, {})

    def test_failed_discard_retires_pool_and_clears_checkout_registry(self):
        pool = FakePool(fail_discard=True)
        manager = self.make_manager(pool)
        connection = self.checkout(manager)
        connection.rollback_error = RuntimeError("transaction state unavailable")

        manager._return_connection(connection)

        self.assertEqual(pool.closeall_calls, 1)
        self.assertEqual(pool.checked_out, set())
        self.assertTrue(connection.closed)
        self.assertIsNone(manager._pool)
        self.assertEqual(manager._pool_connection_owners, {})

    def test_pool_stays_retired_when_closeall_itself_fails(self):
        pool = FakePool(fail_discard=True, fail_closeall=True)
        manager = self.make_manager(pool)
        connection = self.checkout(manager)
        connection.rollback_error = RuntimeError("transaction state unavailable")

        manager._return_connection(connection)

        self.assertEqual(pool.closeall_calls, 1)
        self.assertTrue(connection.closed)
        self.assertIsNone(manager._pool)
        self.assertEqual(manager._pool_connection_owners, {})

    def test_retired_auth_pool_uses_direct_postgres_connection_not_sqlite(self):
        pool = FakePool(fail_discard=True)
        manager = self.make_manager(pool)
        connection = self.checkout(manager)
        connection.rollback_error = RuntimeError("transaction state unavailable")
        manager._return_connection(connection)

        direct_connection = FakeConnection()
        driver = FakeDriver(direct_connection)
        with patch.object(auth_module, "psycopg2", driver):
            borrowed = manager._get_connection()
            self.assertIs(borrowed, direct_connection)
            self.assertEqual(driver.calls, 1)
            manager._return_connection(borrowed)
        self.assertTrue(direct_connection.closed)


class TestPGVectorConnectionCleanup(unittest.TestCase):
    def make_store(self, pool):
        store = PGVectorMemoryStore.__new__(PGVectorMemoryStore)
        store.connection_string = "postgresql://test.invalid/db"
        store._pool = pool
        store._pool_lock = threading.RLock()
        store._pool_connection_owners = {}
        return store

    def checkout(self, store):
        connection = store._get_connection()
        self.assertIn(id(connection), store._pool_connection_owners)
        return connection

    def test_failed_discard_retires_pgvector_pool_and_clears_registry(self):
        pool = FakePool(fail_discard=True)
        store = self.make_store(pool)
        connection = self.checkout(store)
        connection.rollback_error = RuntimeError("transaction state unavailable")

        store._return_connection(connection)

        self.assertEqual(pool.closeall_calls, 1)
        self.assertEqual(pool.checked_out, set())
        self.assertTrue(connection.closed)
        self.assertIsNone(store._pool)
        self.assertEqual(store._pool_connection_owners, {})

    def test_pgvector_pool_remains_retired_if_closeall_fails(self):
        pool = FakePool(fail_discard=True, fail_closeall=True)
        store = self.make_store(pool)
        connection = self.checkout(store)
        connection.rollback_error = RuntimeError("transaction state unavailable")

        store._return_connection(connection)

        self.assertEqual(pool.closeall_calls, 1)
        self.assertTrue(connection.closed)
        self.assertIsNone(store._pool)
        self.assertEqual(store._pool_connection_owners, {})

    def test_retired_pgvector_pool_uses_direct_postgres_connection(self):
        pool = FakePool(fail_discard=True)
        store = self.make_store(pool)
        connection = self.checkout(store)
        connection.rollback_error = RuntimeError("transaction state unavailable")
        store._return_connection(connection)

        direct_connection = FakeConnection()
        driver = FakeDriver(direct_connection)
        with patch.object(pgvector_module, "psycopg2", driver):
            borrowed = store._get_connection()
            self.assertIs(borrowed, direct_connection)
            self.assertEqual(driver.calls, 1)
            store._return_connection(borrowed)
        self.assertTrue(direct_connection.closed)

    def test_old_pool_leases_are_closed_after_retirement_not_returned_to_new_pool(self):
        pool = FakePool(fail_discard=True)
        store = self.make_store(pool)
        first = self.checkout(store)
        second = self.checkout(store)
        first.rollback_error = RuntimeError("transaction state unavailable")

        store._return_connection(first)
        store._return_connection(second)

        self.assertEqual(pool.closeall_calls, 1)
        self.assertTrue(first.closed)
        self.assertTrue(second.closed)
        self.assertIsNone(store._pool)
        self.assertEqual(store._pool_connection_owners, {})


if __name__ == "__main__":
    unittest.main()
