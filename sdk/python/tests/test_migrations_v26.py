"""Tests for the forward-only v26 API-key recovery envelope cleanup migration."""

import unittest
from unittest.mock import patch

from synapse_memory.core.migrations import CURRENT_SCHEMA_VERSION, MIGRATIONS
from synapse_memory.core.migrations_v26 import (
    m26_expired_key_recovery_cleanup_postgres,
    m26_expired_key_recovery_cleanup_sqlite,
)


class _Cursor:
    def __init__(self, rows):
        self.rows = list(rows)
        self.statements = []

    def execute(self, sql, params=None):
        self.statements.append((sql, params))

    def fetchone(self):
        if not self.rows:
            raise AssertionError("unexpected fetchone()")
        return self.rows.pop(0)


class TestRecoveryEnvelopePurgeMigration(unittest.TestCase):
    def _cursor(
        self,
        *,
        owners=None,
        existing_function=None,
        verified=None,
    ):
        owners = owners or {
            "auth_key_operations": "synapse_admin",
            "auth_audit_logs": "synapse_admin",
            "api_keys": "synapse_admin",
        }
        rows = [
            ("synapse_admin", "synapse_admin"),
            (owners["auth_key_operations"],),
            (owners["auth_audit_logs"],),
            (owners["api_keys"],),
            (True,),
            existing_function,
            verified or (
                True,
                "synapse_admin",
                ["search_path=pg_catalog"],
                True,
                False,
            ),
        ]
        return _Cursor(rows)

    def test_v26_is_registered_as_forward_only_schema_migration(self):
        migration = next(item for item in MIGRATIONS if item.version == 26)
        self.assertEqual(CURRENT_SCHEMA_VERSION, 27)
        self.assertEqual(migration.version, 26)
        self.assertNotEqual(MIGRATIONS[-1].version, migration.version)
        self.assertEqual(migration.name, "scheduled_api_key_recovery_envelope_purge")
        self.assertIsNotNone(migration.sqlite)
        self.assertIsNotNone(migration.postgres)

    def test_v26_sqlite_migration_is_noop(self):
        cursor = _Cursor([])
        m26_expired_key_recovery_cleanup_sqlite(cursor)
        self.assertEqual(cursor.statements, [])

    def test_v26_installs_bounded_system_scope_definer_purge(self):
        cursor = self._cursor()
        with patch.dict("os.environ", {
            "SYNAPSE_DB_ADMIN_ROLE": "synapse_admin",
            "SYNAPSE_DB_RUNTIME_ROLE": "synapse_app",
        }):
            m26_expired_key_recovery_cleanup_postgres(
                cursor,
                expected_admin_role="synapse_admin",
                runtime_role="synapse_app",
            )

        sql = "\n".join(statement for statement, _params in cursor.statements)
        self.assertIn("synapse_auth_context_valid('*')", sql)
        self.assertIn("SKIP LOCKED", sql)
        self.assertIn("secret_ciphertext = NULL", sql)
        self.assertIn("secret_nonce = NULL", sql)
        self.assertIn("secret_key_id = NULL", sql)
        self.assertIn("API_KEY_CREATE:RECOVERY_EXPIRED", sql)
        self.assertIn("API_KEY_ROTATE:EXPIRED", sql)
        self.assertIn("p_batch_size > 1000", sql)
        self.assertIn("v_now := EXTRACT(EPOCH FROM pg_catalog.clock_timestamp())", sql)
        self.assertIn("secret_expires_at <= v_now", sql)
        self.assertIn("v_create_batch_size := (p_batch_size + 1) / 2", sql)
        self.assertIn("v_rotation_batch_size := GREATEST(p_batch_size - v_count, 0)", sql)
        self.assertIn("v_rotation_batch_size := GREATEST(p_batch_size - v_count, 0);", sql)
        self.assertIn("SECURITY DEFINER", sql)
        self.assertIn("SET search_path = pg_catalog", sql)
        self.assertIn("REVOKE ALL ON FUNCTION", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION", sql)
        self.assertEqual(cursor.rows, [])

    def test_v26_rejects_wrong_table_owner_before_function_install(self):
        cursor = self._cursor(owners={"auth_key_operations":"unexpected_owner",
                                      "auth_audit_logs":"synapse_admin",
                                      "api_keys":"synapse_admin"})
        with self.assertRaisesRegex(RuntimeError, "auth_key_operations to be owned"):
            m26_expired_key_recovery_cleanup_postgres(
                cursor,
                expected_admin_role="synapse_admin",
                runtime_role="synapse_app",
            )
        sql = "\n".join(statement for statement, _params in cursor.statements)
        self.assertNotIn("CREATE OR REPLACE FUNCTION", sql)

    def test_v26_rejects_wrong_existing_function_owner(self):
        cursor = self._cursor(existing_function=("unexpected_owner",))
        with self.assertRaisesRegex(RuntimeError, "existing cleanup function"):
            m26_expired_key_recovery_cleanup_postgres(
                cursor,
                expected_admin_role="synapse_admin",
                runtime_role="synapse_app",
            )
        sql = "\n".join(statement for statement, _params in cursor.statements)
        self.assertNotIn("CREATE OR REPLACE FUNCTION", sql)

    def test_v26_rejects_public_execute_or_wrong_definer_attributes(self):
        cursor = self._cursor(
            existing_function=None,
            verified=(
                True,
                "synapse_admin",
                ["search_path=pg_catalog"],
                True,
                True,
            ),
        )
        with self.assertRaisesRegex(RuntimeError, "not executable by PUBLIC"):
            m26_expired_key_recovery_cleanup_postgres(
                cursor,
                expected_admin_role="synapse_admin",
                runtime_role="synapse_app",
            )


if __name__ == "__main__":
    unittest.main()
