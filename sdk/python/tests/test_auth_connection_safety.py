"""Unit tests for SecurityManager PostgreSQL connection-pool cleanup."""

import unittest

from synapse_memory.core.auth import SecurityManager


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
    def __init__(self, *, fail_return=False, fail_discard=False):
        self.fail_return = fail_return
        self.fail_discard = fail_discard
        self.returned = []
        self.discarded = []

    def putconn(self, connection, close=False):
        if close:
            if self.fail_discard:
                raise RuntimeError("pool discard failed")
            connection.close()
            self.discarded.append(connection)
            return
        if self.fail_return:
            raise RuntimeError("pool return failed")
        self.returned.append(connection)


class TestSecurityManagerConnectionCleanup(unittest.TestCase):
    def make_manager(self, pool):
        manager = SecurityManager.__new__(SecurityManager)
        manager._is_postgres = True
        manager._pool = pool
        return manager

    def test_connection_is_discarded_when_rollback_fails(self):
        pool = FakePool()
        connection = FakeConnection(RuntimeError("transaction state unavailable"))
        manager = self.make_manager(pool)

        manager._return_connection(connection)

        self.assertEqual(connection.rollback_calls, 1)
        self.assertEqual(pool.returned, [])
        self.assertEqual(pool.discarded, [connection])
        self.assertTrue(connection.closed)

    def test_connection_returns_to_pool_only_after_successful_rollback(self):
        pool = FakePool()
        connection = FakeConnection()
        manager = self.make_manager(pool)

        manager._return_connection(connection)

        self.assertEqual(connection.rollback_calls, 1)
        self.assertEqual(pool.returned, [connection])
        self.assertEqual(pool.discarded, [])
        self.assertFalse(connection.closed)

    def test_connection_is_closed_if_pool_rejects_normal_return(self):
        pool = FakePool(fail_return=True)
        connection = FakeConnection()
        manager = self.make_manager(pool)

        manager._return_connection(connection)

        self.assertEqual(pool.returned, [])
        self.assertTrue(connection.closed)

    def test_connection_is_closed_if_pool_rejects_discard(self):
        pool = FakePool(fail_discard=True)
        connection = FakeConnection(RuntimeError("transaction state unavailable"))
        manager = self.make_manager(pool)

        manager._return_connection(connection)

        self.assertEqual(pool.returned, [])
        self.assertTrue(connection.closed)


if __name__ == "__main__":
    unittest.main()
