"""Tests for the forward-only schema migration runner (C1)."""

import os
import tempfile
import unittest
import sqlite3

from synapse_memory.core.migrations import run_migrations, CURRENT_SCHEMA_VERSION, MIGRATIONS


class TestMigrations(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        # Pre-create the base memories table (as the store would) minus the new columns.
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                content TEXT NOT NULL,
                category TEXT NOT NULL,
                confidence REAL NOT NULL,
                created_at REAL NOT NULL,
                last_accessed_at REAL NOT NULL,
                access_count INTEGER NOT NULL,
                token_cost INTEGER NOT NULL,
                embedding TEXT,
                feedback_multiplier REAL NOT NULL
            );
            """
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        for suffix in ("", "-wal", "-shm"):
            path = self.db_path + suffix
            if os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    def _get_conn(self):
        return sqlite3.connect(self.db_path)

    def _columns(self, table):
        conn = self._get_conn()
        try:
            cur = conn.execute(f"PRAGMA table_info({table});")
            return {row[1] for row in cur.fetchall()}
        finally:
            conn.close()

    def test_migrations_add_metadata_columns_and_ledger(self):
        applied = run_migrations(self._get_conn, is_postgres=False)
        self.assertGreaterEqual(applied, 2, "expected ledger + metadata migrations to apply")

        cols = self._columns("memories")
        self.assertIn("embedding_dimension", cols)
        self.assertIn("model_version", cols)
        self.assertTrue({
            "source_type", "source_id", "observed_at", "valid_from", "valid_until",
            "trust_level", "supersession_reason", "retracted_at", "retraction_reason",
            "subject_ref", "tombstone_ref",
        } <= cols)
        self.assertIn("tenant_ref", self._columns("erasure_receipt_heads"))
        conn = self._get_conn()
        try:
            tables = {
                row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            self.assertIn("agent_runs", tables)
            self.assertIn("agent_run_events", tables)
            self.assertIn("erasure_receipt_heads", tables)
            self.assertIn("erasure_receipts", tables)
            self.assertIn("subject_erasure_tombstones", tables)
            run_columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_runs)").fetchall()}
            event_columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_run_events)").fetchall()}
            self.assertTrue({"tenant_id", "run_id", "schema_version", "status", "event_count"} <= run_columns)
            self.assertTrue({
                "tenant_id", "run_id", "sequence_number", "event_id",
                "event_type", "timestamp", "metadata_json",
            } <= event_columns)
        finally:
            conn.close()

        # Ledger table exists with all versions recorded.
        conn = self._get_conn()
        try:
            versions = {r[0] for r in conn.execute("SELECT version FROM schema_migrations;").fetchall()}
            indexes = {row[1] for row in conn.execute("PRAGMA index_list(memories)").fetchall()}
            triggers = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = ?", ("trigger",)).fetchall()}
        finally:
            conn.close()
        self.assertEqual(versions, {m.version for m in MIGRATIONS})
        self.assertIn("idx_memories_tenant_subject_ref", indexes)
        self.assertIn("idx_memories_tenant_tombstone_ref", indexes)
        self.assertIn("trg_erasure_receipts_no_update", triggers)
        self.assertIn("trg_erasure_receipts_no_delete", triggers)
        self.assertIn("trg_subject_erasure_tombstones_no_update", triggers)
        self.assertIn("trg_subject_erasure_tombstones_no_delete", triggers)
        self.assertIn("trg_erasure_receipts_advance_head", triggers)

    def test_v12_backfills_tenant_ref_from_existing_receipt_history(self):
        import json
        from synapse_memory.core import migrations as migration_module

        original_registry = migration_module.MIGRATIONS
        migration_module.MIGRATIONS = original_registry[:-1]
        try:
            run_migrations(self._get_conn, is_postgres=False, fail_closed=True)
            conn = self._get_conn()
            try:
                conn.execute(
                    "INSERT INTO erasure_receipt_heads "
                    "(tenant_id, last_receipt_hash, updated_at) VALUES (?, ?, ?)",
                    ("tenant-v12-backfill", None, "before"),
                )
                tenant_ref = "tr1:" + ("c" * 64)
                payload = json.dumps({"tenant_ref": tenant_ref})
                conn.execute(
                    "INSERT INTO erasure_receipts "
                    "(tenant_id, receipt_id, payload_json, payload_sha256, signing_key_id, signature, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("tenant-v12-backfill", "receipt-v12-backfill", payload,
                     "d" * 64, "test-key", "signature", "after"),
                )
                conn.commit()
            finally:
                conn.close()
        finally:
            migration_module.MIGRATIONS = original_registry

        run_migrations(self._get_conn, is_postgres=False, fail_closed=True)
        conn = self._get_conn()
        try:
            row = conn.execute(
                "SELECT tenant_ref FROM erasure_receipt_heads WHERE tenant_id = ?",
                ("tenant-v12-backfill",),
            ).fetchone()
            self.assertEqual(row, (tenant_ref,))
            version = conn.execute(
                "SELECT MAX(version) FROM schema_migrations"
            ).fetchone()[0]
            self.assertEqual(version, 12)
        finally:
            conn.close()

    def test_v12_refuses_receipt_history_with_multiple_tenant_key_bindings(self):
        import json
        from synapse_memory.core import migrations as migration_module

        original_registry = migration_module.MIGRATIONS
        migration_module.MIGRATIONS = original_registry[:-1]
        try:
            run_migrations(self._get_conn, is_postgres=False, fail_closed=True)
            conn = self._get_conn()
            try:
                conn.execute(
                    "INSERT INTO erasure_receipt_heads "
                    "(tenant_id, last_receipt_hash, updated_at) VALUES (?, ?, ?)",
                    ("tenant-v12-conflict", None, "before"),
                )
                for index, tenant_ref in enumerate(("tr1:" + ("a" * 64), "tr1:" + ("b" * 64))):
                    conn.execute(
                        "INSERT INTO erasure_receipts "
                        "(tenant_id, receipt_id, payload_json, payload_sha256, signing_key_id, signature, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            "tenant-v12-conflict", f"receipt-v12-{index}",
                            json.dumps({"tenant_ref": tenant_ref}),
                            (str(index + 1) * 64), "test-key", "signature", f"after-{index}",
                        ),
                    )
                conn.commit()
            finally:
                conn.close()
        finally:
            migration_module.MIGRATIONS = original_registry

        with self.assertRaisesRegex(RuntimeError, "multiple tenant-key bindings"):
            run_migrations(self._get_conn, is_postgres=False, fail_closed=True)
        conn = self._get_conn()
        try:
            versions = {
                row[0] for row in conn.execute(
                    "SELECT version FROM schema_migrations"
                ).fetchall()
            }
            self.assertNotIn(12, versions)
        finally:
            conn.close()

    def test_receipt_insert_advances_chain_head_in_database(self):
        run_migrations(self._get_conn, is_postgres=False)
        conn = self._get_conn()
        try:
            conn.execute(
                "INSERT INTO erasure_receipt_heads "
                "(tenant_id, last_receipt_hash, updated_at) VALUES (?, ?, ?)",
                ("tenant-trigger-test", None, "before"),
            )
            conn.execute(
                "INSERT INTO erasure_receipts "
                "(tenant_id, receipt_id, payload_json, payload_sha256, signing_key_id, signature, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("tenant-trigger-test", "receipt-1", "{}", "a" * 64, "key-1", "signature", "after"),
            )
            head = conn.execute(
                "SELECT last_receipt_hash, updated_at FROM erasure_receipt_heads "
                "WHERE tenant_id = ?",
                ("tenant-trigger-test",),
            ).fetchone()
            self.assertEqual(head, ("a" * 64, "after"))

            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO erasure_receipts "
                    "(tenant_id, receipt_id, payload_json, payload_sha256, signing_key_id, signature, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("tenant-without-head", "receipt-orphan", "{}", "b" * 64, "key-1", "signature", "after"),
                )
        finally:
            conn.close()

    def test_migrations_are_idempotent(self):
        first = run_migrations(self._get_conn, is_postgres=False)
        second = run_migrations(self._get_conn, is_postgres=False)
        self.assertEqual(second, 0, "re-running migrations must apply nothing new")
        self.assertGreaterEqual(first, 2)

    def test_current_version_constant_matches_registry(self):
        self.assertEqual(CURRENT_SCHEMA_VERSION, MIGRATIONS[-1].version)
        self.assertEqual(CURRENT_SCHEMA_VERSION, 12)


if __name__ == "__main__":
    unittest.main()
