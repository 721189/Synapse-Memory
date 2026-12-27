"""Tests for the forward-only v25 unattributed audit migration."""

import unittest
from unittest.mock import patch

from synapse_memory.core.migrations import CURRENT_SCHEMA_VERSION, MIGRATIONS
from synapse_memory.core.migrations_v25 import (
    m25_idempotent_unattributed_audit_postgres,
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


class TestUnattributedAuditRetryMigration(unittest.TestCase):
    def _cursor(self, *, table_owner="synapse_admin", function_owner="synapse_admin",
                verified=None):
        return _Cursor([
            ("synapse_admin", "synapse_admin"),
            (table_owner,),
            (True,),
            (function_owner,),
            verified or (
                True,
                "synapse_admin",
                ["search_path=pg_catalog"],
                True,
                False,
            ),
        ])

    def test_v25_is_registered_as_forward_only_schema_migration(self):
        self.assertEqual(CURRENT_SCHEMA_VERSION, 25)
        self.assertEqual(MIGRATIONS[-1].version, 25)
        self.assertEqual(
            MIGRATIONS[-1].name,
            "idempotent_unattributed_audit_retry",
        )
        self.assertIsNotNone(MIGRATIONS[-1].sqlite)
        self.assertIsNotNone(MIGRATIONS[-1].postgres)

    def test_v25_replaces_function_with_exact_event_replay_validation(self):
        cursor = self._cursor()
        with patch.dict("os.environ", {
            "SYNAPSE_DB_ADMIN_ROLE": "synapse_admin",
            "SYNAPSE_DB_RUNTIME_ROLE": "synapse_app",
        }):
            m25_idempotent_unattributed_audit_postgres(
                cursor,
                expected_admin_role="synapse_admin",
                runtime_role="synapse_app",
            )

        sql = "\\n".join(statement for statement, _params in cursor.statements)
        self.assertIn("ON CONFLICT (id) DO NOTHING", sql)
        self.assertIn("existing.timestamp = p_timestamp", sql)
        self.assertIn("existing.client_ip IS NOT DISTINCT FROM p_client_ip", sql)
        self.assertIn("existing.operation_id IS NULL", sql)
        self.assertIn("SECURITY DEFINER", sql)
        self.assertIn("SET search_path = pg_catalog", sql)
        self.assertIn("REVOKE ALL ON FUNCTION", sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION", sql)
        self.assertEqual(cursor.rows, [])

    def test_v25_rejects_wrong_audit_table_owner_before_replacing_function(self):
        cursor = self._cursor(table_owner="unexpected_owner")
        with self.assertRaisesRegex(RuntimeError, "auth_audit_logs to be owned"):
            m25_idempotent_unattributed_audit_postgres(
                cursor,
                expected_admin_role="synapse_admin",
                runtime_role="synapse_app",
            )
        sql = "\\n".join(statement for statement, _params in cursor.statements)
        self.assertNotIn("CREATE OR REPLACE FUNCTION", sql)

    def test_v25_rejects_wrong_existing_function_owner(self):
        cursor = self._cursor(function_owner="unexpected_owner")
        with self.assertRaisesRegex(RuntimeError, "existing unattributed audit function"):
            m25_idempotent_unattributed_audit_postgres(
                cursor,
                expected_admin_role="synapse_admin",
                runtime_role="synapse_app",
            )

    def test_v25_rejects_unsafe_function_acl_or_security_attributes(self):
        cursor = self._cursor(
            verified=(
                True,
                "synapse_admin",
                ["search_path=pg_catalog"],
                True,
                True,
            )
        )
        with self.assertRaisesRegex(RuntimeError, "not executable by PUBLIC"):
            m25_idempotent_unattributed_audit_postgres(
                cursor,
                expected_admin_role="synapse_admin",
                runtime_role="synapse_app",
            )


if __name__ == "__main__":
    unittest.main()
