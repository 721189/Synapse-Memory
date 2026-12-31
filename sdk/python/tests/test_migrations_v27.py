"""Tests for the forward-only v27 erasure recovery-scope migration."""

import sqlite3
import unittest
from unittest.mock import patch

from synapse_memory.core.migrations import CURRENT_SCHEMA_VERSION, MIGRATIONS
from synapse_memory.core.migrations_v27 import (
    m27_erasure_recovery_subject_refs_postgres,
    m27_erasure_recovery_subject_refs_sqlite,
)


class TestErasureRecoveryScopeMigration(unittest.TestCase):
    def test_v27_is_registered_as_latest_forward_migration(self):
        migration = next(item for item in MIGRATIONS if item.version == 27)
        self.assertEqual(CURRENT_SCHEMA_VERSION, 27)
        self.assertIs(MIGRATIONS[-1], migration)
        self.assertEqual(migration.name, "erasure_recovery_subject_refs")
        self.assertIsNotNone(migration.sqlite)
        self.assertIsNotNone(migration.postgres)

    def test_sqlite_adds_scope_column_and_is_idempotent(self):
        connection = sqlite3.connect(":memory:")
        try:
            connection.execute(
                "CREATE TABLE subject_erasure_tombstones ("
                "tenant_id TEXT NOT NULL, tombstone_ref TEXT NOT NULL, "
                "erased_at TEXT NOT NULL, receipt_hash TEXT NOT NULL, "
                "PRIMARY KEY (tenant_id, tombstone_ref))"
            )
            cursor = connection.cursor()
            m27_erasure_recovery_subject_refs_sqlite(cursor)
            m27_erasure_recovery_subject_refs_sqlite(cursor)
            columns = {
                row[1]: row for row in connection.execute(
                    "PRAGMA table_info(subject_erasure_tombstones)"
                )
            }
            self.assertIn("subject_refs_json", columns)
            self.assertEqual(columns["subject_refs_json"][3], 1)
            self.assertEqual(columns["subject_refs_json"][4], "'[]'")
        finally:
            connection.close()

    def test_postgres_requires_direct_configured_admin_role(self):
        class Cursor:
            def __init__(self):
                self.rows = [("synapse_app", "synapse_app")]

            def execute(self, *_args):
                return None

            def fetchone(self):
                return self.rows.pop(0)

        with patch.dict("os.environ", {"SYNAPSE_DB_ADMIN_ROLE": "synapse_admin"}):
            with self.assertRaisesRegex(RuntimeError, "direct configured migration role"):
                m27_erasure_recovery_subject_refs_postgres(Cursor())


if __name__ == "__main__":
    unittest.main()
