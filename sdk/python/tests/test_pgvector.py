import os
import unittest
from unittest.mock import patch

from synapse_memory.core import pgvector_db
from synapse_memory.core.pgvector_db import PGVectorMemoryStore


class TestPGVectorMemoryStore(unittest.TestCase):
    def setUp(self):
        # Initialize in disconnected/fallback mode for isolated unit testing
        self.store = PGVectorMemoryStore(auto_init=False)

    def test_insert_and_get(self):
        mem = {
            "id": "pg_mem_1",
            "content": "User prefers strict PostgreSQL schema validation.",
            "category": "preference",
            "confidence": 0.95,
            "created_at": 1700000000.0,
            "token_cost": 30,
            "embedding": [0.1] * 128
        }
        self.store.insert_memory(mem)
        retrieved = self.store.get_memory_by_id("pg_mem_1")
        self.assertIsNotNone(retrieved)
        self.assertEqual(retrieved["id"], "pg_mem_1")
        self.assertEqual(retrieved["category"], "preference")

    def test_vector_search_fallback(self):
        v1 = [1.0] + [0.0] * 127
        v2 = [0.0] * 128
        self.store.insert_memory({
            "id": "mem_close",
            "content": "Close vector match",
            "category": "test",
            "confidence": 0.9,
            "created_at": 100.0,
            "embedding": v1
        })
        self.store.insert_memory({
            "id": "mem_far",
            "content": "Far vector match",
            "category": "test",
            "confidence": 0.9,
            "created_at": 100.0,
            "embedding": v2
        })

        results = self.store.vector_search(query_vec=v1, top_k=5)
        self.assertGreater(len(results), 0)
        self.assertEqual(results[0]["id"], "mem_close")
        self.assertAlmostEqual(results[0]["cosine_similarity"], 1.0, places=3)

    def test_fallback_delete_refuses_subject_attributed_memory(self):
        from synapse_memory.core.exceptions import SubjectErasureRequiredError

        # Seed a legacy/corrupt offline cache entry directly. New
        # subject-attributed writes are deliberately rejected while offline.
        self.store._fallback_cache["subject_memory"] = {
            "id": "subject_memory",
            "tenant_id": "tenant-a",
            "subject_ref": "v1:" + "a" * 64,
            "tombstone_ref": "t1:" + "b" * 64,
            "content": "synthetic attributed memory",
            "category": "fact",
            "confidence": 0.9,
            "created_at": 100.0,
            "embedding": [0.1] * 128,
        }
        with self.assertRaises(SubjectErasureRequiredError):
            self.store.delete_memory("subject_memory", tenant_id="tenant-a")
        self.assertIsNotNone(
            self.store.get_memory_by_id("subject_memory", tenant_id="tenant-a")
        )

    def test_fallback_bulk_clear_refuses_subject_attributed_memory(self):
        from synapse_memory.core.exceptions import SubjectErasureRequiredError

        self.store.insert_memory({
            "id": "ordinary_memory",
            "tenant_id": "tenant-a",
            "content": "synthetic ordinary memory",
            "category": "fact",
            "confidence": 0.9,
            "created_at": 100.0,
            "embedding": [0.1] * 128,
        })
        # Seed a legacy/corrupt offline cache entry directly. New
        # subject-attributed writes are deliberately rejected while offline.
        self.store._fallback_cache["subject_memory"] = {
            "id": "subject_memory",
            "tenant_id": "tenant-a",
            "subject_ref": "v1:" + "a" * 64,
            "tombstone_ref": "t1:" + "b" * 64,
            "content": "synthetic attributed memory",
            "category": "fact",
            "confidence": 0.9,
            "created_at": 100.0,
            "embedding": [0.1] * 128,
        }
        with self.assertRaises(SubjectErasureRequiredError):
            self.store.clear_memories(tenant_id="tenant-a")
        self.assertEqual(self.store.count_memories(tenant_id="tenant-a"), 2)

    def test_fail_closed_mode_rejects_missing_postgres_driver(self):
        with patch.object(pgvector_db, "HAS_PSYCOPG2", False):
            with self.assertRaisesRegex(RuntimeError, "PostgreSQL driver is unavailable"):
                PGVectorMemoryStore(
                    connection_string="postgresql://test_user:test_password@127.0.0.1:5432/test_db",
                    auto_init=True,
                    fail_closed=True,
                    encryption_provider=object(),
                )

    def test_runtime_schema_guard_requires_direct_runtime_login(self):
        class IdentityCursor:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, _query):
                return None

            def fetchone(self):
                return ("synapse_admin", "synapse_app")

        class IdentityConnection:
            def cursor(self):
                return IdentityCursor()

        store = PGVectorMemoryStore.__new__(PGVectorMemoryStore)
        store.runtime_role = "synapse_app"
        connection = IdentityConnection()
        store._get_connection = lambda: connection
        store._return_connection = lambda _connection: None

        with self.assertRaisesRegex(RuntimeError, "authenticate directly"):
            store._verify_schema_present()

    def test_schema_initializer_rejects_indirect_migration_role_login_before_ddl(self):
        class IdentityCursor:
            def __init__(self):
                self.queries = []

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, query, _params=None):
                self.queries.append(query)

            def fetchone(self):
                # The bootstrap login is a privileged superuser, but startup role
                # options made current_user look like the expected migration role.
                return (
                    "synapse_test", "synapse_admin",
                    False, False, False, False, True, False, False, [],
                )

        class IdentityConnection:
            def __init__(self):
                self.identity_cursor = IdentityCursor()
                self.rolled_back = False

            def cursor(self):
                return self.identity_cursor

            def rollback(self):
                self.rolled_back = True

        store = PGVectorMemoryStore.__new__(PGVectorMemoryStore)
        store._connected = True
        store.fail_closed = False
        store.admin_role = "synapse_admin"
        connection = IdentityConnection()
        store._get_connection = lambda: connection
        store._return_connection = lambda _connection: None

        with patch.object(pgvector_db, "HAS_PSYCOPG2", True):
            with patch.dict(os.environ, {"NODE_ENV": "production"}):
                with self.assertRaisesRegex(RuntimeError, "initialization failed"):
                    store._initialize_database()

        self.assertTrue(connection.rolled_back)
        self.assertEqual(len(connection.identity_cursor.queries), 1)
        self.assertIn("SELECT session_user, current_user", connection.identity_cursor.queries[0])

    def test_runtime_schema_guard_rejects_privileged_role_attributes(self):
        class RoleCursor:
            def __init__(self, attributes):
                self.attributes = attributes
                self.query = ""

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, query, _params=None):
                self.query = query

            def fetchone(self):
                if "session_user" in self.query:
                    return ("synapse_app", "synapse_app")
                return self.attributes

            def fetchall(self):
                return []

        class RoleConnection:
            def __init__(self, attributes):
                self._cursor = RoleCursor(attributes)

            def cursor(self):
                return self._cursor

        safe = (False, False, False, False, True, False, False)
        unsafe_cases = [
            (True, False, False, False, True, False, False),   # SUPERUSER
            (False, True, False, False, True, False, False),  # BYPASSRLS
            (False, False, True, False, True, False, False),  # CREATEROLE
            (False, False, False, True, True, False, False),  # CREATEDB
            (False, False, False, False, False, False, False),# NOLOGIN
            (False, False, False, False, True, True, False),  # INHERIT
            (False, False, False, False, True, False, True),  # REPLICATION
        ]
        for attributes in unsafe_cases:
            with self.subTest(attributes=attributes):
                store = PGVectorMemoryStore.__new__(PGVectorMemoryStore)
                store.runtime_role = "synapse_app"
                connection = RoleConnection(attributes)
                store._get_connection = lambda: connection
                store._return_connection = lambda _connection: None
                with self.assertRaisesRegex(RuntimeError, "least-privilege contract"):
                    store._verify_schema_present()

    def test_runtime_schema_guard_rejects_role_memberships(self):
        class MembershipCursor:
            def __init__(self):
                self.query = ""

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, query, _params=None):
                self.query = query

            def fetchone(self):
                if "session_user" in self.query:
                    return ("synapse_app", "synapse_app")
                return (False, False, False, False, True, False, False)

            def fetchall(self):
                if "pg_has_role" in self.query:
                    return [("synapse_admin",)]
                return []

        class MembershipConnection:
            def cursor(self):
                return MembershipCursor()

        store = PGVectorMemoryStore.__new__(PGVectorMemoryStore)
        store.runtime_role = "synapse_app"
        connection = MembershipConnection()
        store._get_connection = lambda: connection
        store._return_connection = lambda _connection: None

        with self.assertRaisesRegex(RuntimeError, "no direct or indirect role memberships"):
            store._verify_schema_present()

    def test_fail_closed_mode_raises_on_connection_failure(self):
        from synapse_memory.core.pgvector_db import HAS_PSYCOPG2
        if not HAS_PSYCOPG2:
            self.skipTest("psycopg2 not installed; skipping connection failure assertion.")
        with self.assertRaises(RuntimeError):
            PGVectorMemoryStore(
                connection_string="postgresql://invalid_user:invalid_pass@127.0.0.1:9999/nonexistent",
                fail_closed=True,
                auto_init=True
            )



    def _connection_failure_store(self, fail_closed):
        store = PGVectorMemoryStore.__new__(PGVectorMemoryStore)
        store.connection_string = "postgresql://secret_user:secret_password@db.internal:5432/private_db"
        store.fail_closed = fail_closed
        store.apply_schema = True
        store._pool = None
        store._connected = False
        store._initialize_database = lambda: (_ for _ in ()).throw(
            RuntimeError(
                "could not connect to postgresql://secret_user:secret_password@db.internal:5432/private_db"
            )
        )
        return store

    def test_postgres_fail_closed_initialization_redacts_driver_exception(self):
        from types import SimpleNamespace

        secret = "secret_password"
        pool_instance = type(
            "FakePool",
            (),
            {
                "closeall": lambda self: setattr(self, "closed", True),
                "closed": False,
            },
        )()
        fake_pool = SimpleNamespace(
            ThreadedConnectionPool=lambda *_args, **_kwargs: pool_instance,
            SimpleConnectionPool=lambda *_args, **_kwargs: pool_instance,
        )
        store = self._connection_failure_store(fail_closed=True)

        with patch.object(pgvector_db, "pool", fake_pool):
            with self.assertLogs("PGVectorMemoryStore", level="ERROR") as captured:
                with self.assertRaisesRegex(
                    RuntimeError, "PostgreSQL initialization failed"
                ) as raised:
                    store._connect()

        rendered = "\\n".join(captured.output)
        self.assertNotIn(secret, rendered)
        self.assertNotIn("db.internal", rendered)
        self.assertNotIn(secret, str(raised.exception))
        self.assertTrue(raised.exception.__suppress_context__)
        self.assertTrue(pool_instance.closed)
        self.assertIsNone(store._pool)
        self.assertFalse(store.is_connected)

    def test_postgres_fallback_initialization_logs_only_exception_type(self):
        from types import SimpleNamespace

        pool_instance = type(
            "FakePool",
            (),
            {
                "closeall": lambda self: setattr(self, "closed", True),
                "closed": False,
            },
        )()
        fake_pool = SimpleNamespace(
            ThreadedConnectionPool=lambda *_args, **_kwargs: pool_instance,
            SimpleConnectionPool=lambda *_args, **_kwargs: pool_instance,
        )
        store = self._connection_failure_store(fail_closed=False)

        with patch.object(pgvector_db, "pool", fake_pool):
            with self.assertLogs("PGVectorMemoryStore", level="WARNING") as captured:
                store._connect()

        rendered = "\\n".join(captured.output)
        self.assertIn("error_type=RuntimeError", rendered)
        self.assertNotIn("secret_password", rendered)
        self.assertNotIn("db.internal", rendered)
        self.assertTrue(pool_instance.closed)
        self.assertIsNone(store._pool)
        self.assertFalse(store.is_connected)



    def test_database_operation_errors_never_reflect_driver_details(self):
        secret = "postgresql://secret_user:secret_password@db.internal/private_db"
        store = PGVectorMemoryStore(
            connection_string="postgresql://test_user:test_password@127.0.0.1:5432/test_db",
            auto_init=False,
            fail_closed=True,
        )

        with self.assertRaisesRegex(
            RuntimeError, "PostgreSQL operation failed: insert_memory"
        ) as raised:
            store._handle_db_error("insert_memory", RuntimeError(secret))

        self.assertNotIn(secret, str(raised.exception))
        self.assertTrue(raised.exception.__suppress_context__)

    def test_best_effort_database_error_logs_only_exception_type(self):
        secret = "postgresql://secret_user:secret_password@db.internal/private_db"
        store = PGVectorMemoryStore(auto_init=False, fail_closed=False)

        with self.assertLogs("PGVectorMemoryStore", level="ERROR") as captured:
            store._handle_db_error("insert_memory", RuntimeError(secret))

        rendered = "\\n".join(captured.output)
        self.assertIn("error_type=RuntimeError", rendered)
        self.assertNotIn("secret_password", rendered)
        self.assertNotIn("db.internal", rendered)

    def test_field_encryption_failure_does_not_expose_provider_exception(self):
        secret = "encryption-key-material-private"

        class FailingProvider:
            def encrypt(self, _plaintext):
                raise RuntimeError(secret)

        store = PGVectorMemoryStore(auto_init=False)
        store.encryption_provider = FailingProvider()

        with self.assertLogs("PGVectorMemoryStore", level="ERROR") as captured:
            with self.assertRaisesRegex(RuntimeError, "Field encryption failed") as raised:
                store._encrypt_field("synthetic payload")

        rendered = "\\n".join(captured.output)
        self.assertIn("error_type=RuntimeError", rendered)
        self.assertNotIn(secret, rendered)
        self.assertNotIn(secret, str(raised.exception))
        self.assertTrue(raised.exception.__suppress_context__)


if __name__ == "__main__":
    unittest.main()
