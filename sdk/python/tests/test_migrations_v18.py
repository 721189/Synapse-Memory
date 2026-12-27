"""Regression tests for PostgreSQL database-enforced strict subject attribution."""

import os
import unittest
from unittest.mock import patch

from synapse_memory.core.migrations import CURRENT_SCHEMA_VERSION, MIGRATIONS
from synapse_memory.core.migrations_v18 import (
    STRICT_SUBJECT_ATTRIBUTION_TRIGGER_SOURCE,
    m18_subject_attribution_policy_postgres,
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


class TestDatabaseStrictAttributionMigration(unittest.TestCase):
    def test_v18_remains_registered_before_v19(self):
        migration = next(item for item in MIGRATIONS if item.version == 18)
        self.assertEqual(migration.name, "database_subject_attribution_policy")

    def test_v19_remains_registered_before_v20(self):
        migration_19 = next(item for item in MIGRATIONS if item.version == 19)
        migration_20 = next(item for item in MIGRATIONS if item.version == 20)
        self.assertEqual(migration_19.name, "receipt_trigger_fixed_search_path")
        self.assertIsNotNone(migration_19.sqlite)
        self.assertIsNotNone(migration_19.postgres)
        self.assertEqual(CURRENT_SCHEMA_VERSION, 26)
        self.assertEqual(migration_20.name, "durable_api_key_lifecycle_operations")

    def test_strict_mode_installs_database_insert_guard_and_runtime_probe(self):
        cursor = _Cursor([
            ("synapse_admin", "synapse_admin"),
            ("synapse_admin",),
            (0,),
            (None,),
            (1,),
            (False,),
            (
                "A", 7, True, "synapse_admin", ["search_path=pg_catalog"],
                False, "synapse_require_subject_attribution", True, "",
                STRICT_SUBJECT_ATTRIBUTION_TRIGGER_SOURCE,
                True,
            ),
            (True, "synapse_admin", ["search_path=pg_catalog"], True, False),
            ("synapse_admin",),
            (True,),
        ])
        with patch.dict(os.environ, {
            "SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION": "true",
            "SYNAPSE_DB_RUNTIME_ROLE": "synapse_app",
        }):
            m18_subject_attribution_policy_postgres(
                cursor,
                expected_admin_role="synapse_admin",
                runtime_role="synapse_app",
            )

        sql = "\\n".join(statement for statement, _params in cursor.statements)
        self.assertIn("LOCK TABLE public.memories IN ACCESS EXCLUSIVE MODE", sql)
        self.assertIn("WHERE subject_ref IS NULL OR tombstone_ref IS NULL", sql)
        self.assertIn("OR subject_ref !~", sql)
        self.assertIn("OR tombstone_ref !~", sql)
        self.assertIn("CREATE TRIGGER trg_synapse_require_subject_attribution", sql)
        self.assertIn("BEFORE INSERT ON public.memories", sql)
        self.assertIn("ENABLE ALWAYS TRIGGER trg_synapse_require_subject_attribution", sql)
        self.assertIn("CREATE OR REPLACE FUNCTION public.synapse_subject_attribution_required()", sql)
        self.assertIn(
            "GRANT EXECUTE ON FUNCTION public.synapse_subject_attribution_required() TO \"synapse_app\"",
            sql,
        )
        self.assertIn("REVOKE ALL ON TABLE synapse_private.subject_attribution_policy FROM PUBLIC", sql)

    def test_migration_v18_cannot_downgrade_existing_strict_policy(self):
        cursor = _Cursor([
            ("synapse_admin", "synapse_admin"),
            ("synapse_admin",),
            (True,),
        ])
        with patch.dict(os.environ, {
            "SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION": "false",
            "SYNAPSE_DB_RUNTIME_ROLE": "",
        }):
            with self.assertRaisesRegex(
                RuntimeError,
                "cannot downgrade an enabled strict subject-attribution policy",
            ):
                m18_subject_attribution_policy_postgres(
                    cursor,
                    expected_admin_role="synapse_admin",
                    runtime_role=None,
                )

    def test_migration_rejects_residual_runtime_policy_privileges(self):
        cursor = _Cursor([
            ("synapse_admin", "synapse_admin"),
            ("synapse_admin",),
            (0,),
            (None,),
            (True,),
            (True,),
        ])
        with patch.dict(os.environ, {
            "SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION": "true",
            "SYNAPSE_DB_RUNTIME_ROLE": "synapse_app",
        }):
            with self.assertRaisesRegex(
                RuntimeError,
                "runtime role retains access to the private subject-attribution policy",
            ):
                m18_subject_attribution_policy_postgres(
                    cursor,
                    expected_admin_role="synapse_admin",
                    runtime_role="synapse_app",
                )

    def test_migration_rejects_conditional_strict_insert_trigger(self):
        cursor = _Cursor([
            ("synapse_admin", "synapse_admin"),
            ("synapse_admin",),
            (0,),
            (None,),
            (True,),
            (False,),
            (
                "A", 7, True, "synapse_admin", ["search_path=pg_catalog"],
                False, "synapse_require_subject_attribution", True, "",
                STRICT_SUBJECT_ATTRIBUTION_TRIGGER_SOURCE,
                False,
            ),
        ])
        with patch.dict(os.environ, {
            "SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION": "true",
            "SYNAPSE_DB_RUNTIME_ROLE": "synapse_app",
        }):
            with self.assertRaisesRegex(
                RuntimeError,
                "database subject-attribution guard invariant failed",
            ):
                m18_subject_attribution_policy_postgres(
                    cursor,
                    expected_admin_role="synapse_admin",
                    runtime_role="synapse_app",
                )

    def test_migration_rejects_replaced_trigger_body(self):
        cursor = _Cursor([
            ("synapse_admin", "synapse_admin"),
            ("synapse_admin",),
            (0,),
            (None,),
            (True,),
            (False,),
            (
                "A", 7, True, "synapse_admin", ["search_path=pg_catalog"],
                False, "synapse_require_subject_attribution", True, "",
                "BEGIN RETURN NEW; END;",
                True,
            ),
        ])
        with patch.dict(os.environ, {
            "SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION": "true",
            "SYNAPSE_DB_RUNTIME_ROLE": "synapse_app",
        }):
            with self.assertRaisesRegex(
                RuntimeError,
                "database subject-attribution guard invariant failed",
            ):
                m18_subject_attribution_policy_postgres(
                    cursor,
                    expected_admin_role="synapse_admin",
                    runtime_role="synapse_app",
                )

    def test_strict_mode_refuses_unattributed_legacy_rows_before_installing_policy(self):
        cursor = _Cursor([
            ("synapse_admin", "synapse_admin"),
            ("synapse_admin",),
            (3,),
        ])
        with patch.dict(os.environ, {"SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION": "true"}):
            with self.assertRaisesRegex(RuntimeError, "unattributed or malformed memory rows exist"):
                m18_subject_attribution_policy_postgres(
                    cursor, expected_admin_role="synapse_admin"
                )

        sql = "\\n".join(statement for statement, _params in cursor.statements)
        self.assertNotIn("CREATE TABLE IF NOT EXISTS synapse_private.subject_attribution_policy", sql)
        self.assertNotIn("CREATE TRIGGER trg_synapse_require_subject_attribution", sql)

    def test_compatibility_mode_persists_false_without_reclassifying_legacy_rows(self):
        cursor = _Cursor([
            ("synapse_admin", "synapse_admin"),
            ("synapse_admin",),
            (None,),
            (
                "A", 7, True, "synapse_admin", ["search_path=pg_catalog"],
                False, "synapse_require_subject_attribution", True, "",
                STRICT_SUBJECT_ATTRIBUTION_TRIGGER_SOURCE,
                True,
            ),
            (True, "synapse_admin", ["search_path=pg_catalog"], True, False),
            ("synapse_admin",),
            (False,),
        ])
        with patch.dict(os.environ, {
            "SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION": "false",
            "SYNAPSE_DB_RUNTIME_ROLE": "",
        }):
            m18_subject_attribution_policy_postgres(
                cursor, expected_admin_role="synapse_admin", runtime_role=None
            )

        sql = "\\n".join(statement for statement, _params in cursor.statements)
        self.assertNotIn("SELECT count(*) FROM public.memories", sql)
        self.assertIn("VALUES (TRUE, %s, pg_catalog.now())", sql)
        self.assertIn("REVOKE ALL ON SCHEMA synapse_private FROM PUBLIC", sql)

    def test_migration_can_precede_runtime_role_creation(self):
        cursor = _Cursor([
            ("synapse_admin", "synapse_admin"),
            ("synapse_admin",),
            (None,),
            None,
            (
                "A", 7, True, "synapse_admin", ["search_path=pg_catalog"],
                False, "synapse_require_subject_attribution", True, "",
                STRICT_SUBJECT_ATTRIBUTION_TRIGGER_SOURCE,
                True,
            ),
            (True, "synapse_admin", ["search_path=pg_catalog"], True, False),
            ("synapse_admin",),
            (False,),
        ])
        with patch.dict(os.environ, {
            "SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION": "false",
            "SYNAPSE_DB_RUNTIME_ROLE": "synapse_app",
        }):
            m18_subject_attribution_policy_postgres(
                cursor,
                expected_admin_role="synapse_admin",
                runtime_role="synapse_app",
            )
        sql = "\\n".join(statement for statement, _params in cursor.statements)
        self.assertNotIn(
            "GRANT EXECUTE ON FUNCTION public.synapse_subject_attribution_required() TO",
            sql,
        )

    def test_migration_requires_direct_migration_role(self):
        cursor = _Cursor([("synapse_app", "synapse_admin")])
        with patch.dict(os.environ, {"SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION": "false"}):
            with self.assertRaisesRegex(RuntimeError, "direct configured migration role"):
                m18_subject_attribution_policy_postgres(
                    cursor, expected_admin_role="synapse_admin"
                )


if __name__ == "__main__":
    unittest.main()
