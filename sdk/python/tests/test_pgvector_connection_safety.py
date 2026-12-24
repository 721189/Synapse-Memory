"""Unit tests for PostgreSQL connection-pool security cleanup."""
import unittest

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
    def __init__(self):
        self.returned = []
        self.discarded = []

    def putconn(self, connection, close=False):
        if close:
            connection.close()
            self.discarded.append(connection)
        else:
            self.returned.append(connection)


class TestPostgresConnectionCleanup(unittest.TestCase):
    def make_store(self, pool):
        store = PGVectorMemoryStore.__new__(PGVectorMemoryStore)
        store._pool = pool
        return store

    def test_connection_is_discarded_when_rollback_fails(self):
        pool = FakePool()
        connection = FakeConnection(RuntimeError("transaction state unavailable"))
        store = self.make_store(pool)

        store._return_connection(connection)

        self.assertEqual(connection.rollback_calls, 1)
        self.assertEqual(pool.returned, [])
        self.assertEqual(pool.discarded, [connection])
        self.assertTrue(connection.closed)

    def test_connection_returns_to_pool_only_after_successful_rollback(self):
        pool = FakePool()
        connection = FakeConnection()
        store = self.make_store(pool)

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

        store._return_connection(connection)

        self.assertTrue(connection.closed)


if __name__ == "__main__":
    unittest.main()
