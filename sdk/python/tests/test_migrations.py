"""Tests for the forward-only schema migration runner (C1)."""

import os
import tempfile
import unittest
import sqlite3
from unittest.mock import patch

from synapse_memory.core.migrations import (
    run_migrations, CURRENT_SCHEMA_VERSION, MIGRATIONS,
    _m11_receipt_head_advance_postgres,
    _m19_receipt_trigger_search_path_postgres,
)
from synapse_memory.core.migrations_v14 import m14_auth_table_isolation_postgres
from synapse_memory.core.migrations_v15 import m15_granular_auth_scopes_postgres
from synapse_memory.core.migrations_v16 import m16_subject_ref_key_bindings_postgres


class _RecordingMigrationCursor:
    def __init__(self):
        self.statements = []
        self.rows = [
            ("synapse_admin",),
            ("synapse_app",),
            ("public",),
            (bytes.fromhex("ab" * 32),),
        ]

    def execute(self, statement, params=None):
        self.statements.append(statement)

    def fetchone(self):
        return self.rows.pop(0)


class _V14AuthFunctionVerificationCursor(_RecordingMigrationCursor):
    def __init__(self, function_state=None):
        super().__init__()
        self.function_state = function_state or (
            True, "synapse_admin", ["search_path=pg_catalog"], True, False
        )

    def fetchone(self):
        if self.rows:
            return self.rows.pop(0)
        return self.function_state


class _ReceiptTriggerMigrationCursor:
    def __init__(self, config):
        self.config = config
        self.statements = []
        self.rows = [("synapse_admin",), (True, "synapse_admin", config, False)]

    def execute(self, statement, params=None):
        self.statements.append(statement)

    def fetchone(self):
        return self.rows.pop(0)


class _ReceiptTriggerSearchPathCursor:
    def __init__(self, owner="synapse_admin", verified_config=None):
        self.statements = []
        self.rows = [
            ("synapse_admin",),
            (owner, True),
            (True, "synapse_admin", verified_config or ["search_path=pg_catalog"], False),
        ]

    def execute(self, statement, params=None):
        self.statements.append(statement)

    def fetchone(self):
        return self.rows.pop(0)


class TestMigrations(unittest.TestCase):
    def test_v19_receipt_trigger_migration_repairs_existing_function(self):
        cursor = _ReceiptTriggerSearchPathCursor(
            verified_config=["search_path=pg_catalog"]
        )
        _m19_receipt_trigger_search_path_postgres(cursor)
        sql = "\n".join(cursor.statements)
        self.assertIn(
            "ALTER FUNCTION public.advance_erasure_receipt_head() SET search_path TO pg_catalog",
            sql,
        )
        self.assertIn(
            "REVOKE ALL ON FUNCTION public.advance_erasure_receipt_head() FROM PUBLIC",
            sql,
        )

    def test_v19_receipt_trigger_migration_rejects_wrong_owner(self):
        cursor = _ReceiptTriggerSearchPathCursor(owner="unexpected_owner")
        with self.assertRaisesRegex(RuntimeError, "run database role provisioning first"):
            _m19_receipt_trigger_search_path_postgres(cursor)

    def test_v11_receipt_trigger_requires_exact_fixed_search_path(self):
        cursor = _ReceiptTriggerMigrationCursor(["search_path=pg_catalog"])
        _m11_receipt_head_advance_postgres(cursor)
        sql = "\n".join(cursor.statements)
        self.assertIn("SET search_path = pg_catalog", sql)
        self.assertNotIn("SET search_path = pg_catalog, public", sql)
        self.assertIn("REVOKE ALL ON FUNCTION public.advance_erasure_receipt_head() FROM PUBLIC", sql)

    def test_v11_receipt_trigger_rejects_appended_search_path(self):
        cursor = _ReceiptTriggerMigrationCursor(["search_path=pg_catalog, public"])
        with self.assertRaisesRegex(RuntimeError, "fixed search_path"):
            _m11_receipt_head_advance_postgres(cursor)
        self.assertFalse(any("CREATE TRIGGER trg_erasure_receipts_advance_head" in s for s in cursor.statements))

    def test_v19_through_v24_migrations_remain_registered_in_order(self):
        self.assertEqual(MIGRATIONS[-6].version, 19)
        self.assertEqual(MIGRATIONS[-6].name, "receipt_trigger_fixed_search_path")
        self.assertIsNotNone(MIGRATIONS[-6].sqlite)
        self.assertIsNotNone(MIGRATIONS[-6].postgres)
        self.assertEqual(MIGRATIONS[-5].version, 20)
        self.assertEqual(MIGRATIONS[-5].name, "durable_api_key_lifecycle_operations")
        self.assertEqual(MIGRATIONS[-4].version, 21)
        self.assertEqual(MIGRATIONS[-4].name, "same_subject_memory_lineage_guard")
        self.assertIsNotNone(MIGRATIONS[-4].sqlite)
        self.assertIsNotNone(MIGRATIONS[-4].postgres)
        self.assertEqual(MIGRATIONS[-3].version, 22)
        self.assertEqual(MIGRATIONS[-3].name, "tenant_bound_agent_run_deletion")
        self.assertIsNotNone(MIGRATIONS[-3].sqlite)
        self.assertIsNotNone(MIGRATIONS[-3].postgres)
        self.assertEqual(MIGRATIONS[-2].version, 23)
        self.assertEqual(MIGRATIONS[-2].name, "guarded_agent_run_evidence_erasure")
        self.assertIsNotNone(MIGRATIONS[-2].sqlite)
        self.assertIsNotNone(MIGRATIONS[-2].postgres)
        self.assertEqual(MIGRATIONS[-1].version, 24)
        self.assertEqual(MIGRATIONS[-1].name, "database_agent_trace_metadata_guard")
        self.assertIsNotNone(MIGRATIONS[-1].sqlite)
        self.assertIsNotNone(MIGRATIONS[-1].postgres)
        self.assertEqual(CURRENT_SCHEMA_VERSION, 24)

    def test_v18_database_subject_attribution_policy_remains_registered(self):
        self.assertEqual(MIGRATIONS[-7].version, 18)
        self.assertEqual(MIGRATIONS[-7].name, "database_subject_attribution_policy")
        self.assertIsNotNone(MIGRATIONS[-6].sqlite)
        self.assertIsNotNone(MIGRATIONS[-6].postgres)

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

    def test_v14_auth_function_verification_fails_closed_on_unsafe_acl(self):
        cursor = _V14AuthFunctionVerificationCursor(
            function_state=(
                True, "synapse_admin", ["search_path=pg_catalog"], True, True
            )
        )
        with patch.dict(os.environ, {
            "SYNAPSE_DB_RUNTIME_ROLE": "synapse_app",
            "SYNAPSE_TENANT_CONTEXT_HMAC_KEY": "ab" * 32,
        }):
            with self.assertRaisesRegex(
                RuntimeError, "owner/path/execute/PUBLIC ACL verification"
            ):
                m14_auth_table_isolation_postgres(cursor)

    def test_v14_audit_prune_function_rejects_non_finite_cutoffs(self):
        cursor = _V14AuthFunctionVerificationCursor()
        with patch.dict(os.environ, {
            "SYNAPSE_DB_RUNTIME_ROLE": "synapse_app",
            "SYNAPSE_TENANT_CONTEXT_HMAC_KEY": "ab" * 32,
        }):
            m14_auth_table_isolation_postgres(cursor)

        generated_sql = "\\n".join(cursor.statements)
        self.assertEqual(
            sum("pg_catalog.to_regprocedure(%s)" in statement for statement in cursor.statements),
            9,
        )
        self.assertIn("pg_catalog.aclexplode", generated_sql)
        self.assertIn("has_function_privilege", generated_sql)
        self.assertIn(
            "IF p_before IS NULL OR p_before::text IN ('NaN', 'Infinity', '-Infinity')",
            generated_sql,
        )
        self.assertIn(
            "RAISE EXCEPTION 'audit retention cutoff must be finite'",
            generated_sql,
        )
        self.assertIn("OR p_tenant_id = '*'", generated_sql)
        self.assertIn(
            "p_created_at::text IN ('NaN', 'Infinity', '-Infinity')",
            generated_sql,
        )
        self.assertIn(
            "p_expires_at::text IN ('NaN', 'Infinity', '-Infinity')",
            generated_sql,
        )

    def test_v16_requires_direct_migration_role_and_creates_signed_rls(self):
        cursor = _RecordingMigrationCursor()
        cursor.rows = [("synapse_admin", "synapse_admin")]
        m16_subject_ref_key_bindings_postgres(
            cursor,
            expected_admin_role="synapse_admin",
        )
        generated_sql = "\\n".join(cursor.statements)
        self.assertIn("CREATE TABLE IF NOT EXISTS public.subject_ref_key_bindings", generated_sql)
        self.assertIn("ALTER TABLE public.subject_ref_key_bindings FORCE ROW LEVEL SECURITY", generated_sql)
        self.assertIn("public.synapse_tenant_context_valid(tenant_id)", generated_sql)
        self.assertIn("key_fingerprint ~ '^kf1:[0-9a-f]{64}$'", generated_sql)

        wrong_role = _RecordingMigrationCursor()
        wrong_role.rows = [("synapse_app", "synapse_admin")]
        with self.assertRaisesRegex(RuntimeError, "require the direct migration role"):
            m16_subject_ref_key_bindings_postgres(
                wrong_role,
                expected_admin_role="synapse_admin",
            )

    def test_v15_preserves_wildcard_and_finite_key_issuance_guards(self):
        cursor = _RecordingMigrationCursor()
        function_metadata = (
            True,
            "synapse_admin",
            ["search_path=pg_catalog"],
            True,
            False,
        )
        cursor.rows = [
            ("synapse_admin", "synapse_admin"),
            ("synapse_app",),
            function_metadata,
            function_metadata,
        ]
        with patch.dict(os.environ, {
            "SYNAPSE_DB_ADMIN_ROLE": "synapse_admin",
            "SYNAPSE_DB_RUNTIME_ROLE": "synapse_app",
        }):
            m15_granular_auth_scopes_postgres(cursor)

        generated_sql = "\\n".join(cursor.statements)
        self.assertIn("OR p_tenant_id = '*'", generated_sql)
        self.assertIn(
            "p_created_at::text IN ('NaN', 'Infinity', '-Infinity')",
            generated_sql,
        )
        self.assertIn(
            "p_expires_at::text IN ('NaN', 'Infinity', '-Infinity')",
            generated_sql,
        )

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
        migration_module.MIGRATIONS = tuple(migration for migration in original_registry if migration.version < 12)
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
            self.assertEqual(version, 24)
        finally:
            conn.close()

    def test_v12_refuses_receipt_history_with_multiple_tenant_key_bindings(self):
        import json
        from synapse_memory.core import migrations as migration_module

        original_registry = migration_module.MIGRATIONS
        migration_module.MIGRATIONS = tuple(migration for migration in original_registry if migration.version < 12)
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
                "(tenant_id, last_receipt_hash, updated_at, tenant_ref) VALUES (?, ?, ?, ?)",
                ("tenant-trigger-test", None, "before", "tr1:" + ("e" * 64)),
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

    def test_v12_discards_only_empty_unbound_chain_heads(self):
        from synapse_memory.core import migrations as migration_module

        original_registry = migration_module.MIGRATIONS
        migration_module.MIGRATIONS = tuple(migration for migration in original_registry if migration.version < 12)
        try:
            run_migrations(self._get_conn, is_postgres=False, fail_closed=True)
            conn = self._get_conn()
            try:
                conn.execute(
                    "INSERT INTO erasure_receipt_heads "
                    "(tenant_id, last_receipt_hash, updated_at) VALUES (?, ?, ?)",
                    ("tenant-v12-empty-head", None, "before"),
                )
                conn.commit()
            finally:
                conn.close()
        finally:
            migration_module.MIGRATIONS = original_registry

        run_migrations(self._get_conn, is_postgres=False, fail_closed=True)
        conn = self._get_conn()
        try:
            versions = {
                row[0] for row in conn.execute(
                    "SELECT version FROM schema_migrations"
                ).fetchall()
            }
            self.assertIn(12, versions)
            row = conn.execute(
                "SELECT tenant_id FROM erasure_receipt_heads WHERE tenant_id = ?",
                ("tenant-v12-empty-head",),
            ).fetchone()
            self.assertIsNone(row)
        finally:
            conn.close()

    def test_v12_refuses_unbound_chain_head_with_receipt_hash(self):
        from synapse_memory.core import migrations as migration_module

        original_registry = migration_module.MIGRATIONS
        migration_module.MIGRATIONS = tuple(migration for migration in original_registry if migration.version < 12)
        try:
            run_migrations(self._get_conn, is_postgres=False, fail_closed=True)
            conn = self._get_conn()
            try:
                conn.execute(
                    "INSERT INTO erasure_receipt_heads "
                    "(tenant_id, last_receipt_hash, updated_at) VALUES (?, ?, ?)",
                    ("tenant-v12-unverifiable-head", "f" * 64, "before"),
                )
                conn.commit()
            finally:
                conn.close()
        finally:
            migration_module.MIGRATIONS = original_registry

        with self.assertRaisesRegex(RuntimeError, "history but no tenant-bound receipt"):
            run_migrations(self._get_conn, is_postgres=False, fail_closed=True)
        conn = self._get_conn()
        try:
            versions = {
                row[0] for row in conn.execute(
                    "SELECT version FROM schema_migrations"
                ).fetchall()
            }
            self.assertNotIn(12, versions)
            row = conn.execute(
                "SELECT tenant_id, last_receipt_hash FROM erasure_receipt_heads WHERE tenant_id = ?",
                ("tenant-v12-unverifiable-head",),
            ).fetchone()
            self.assertEqual(row, ("tenant-v12-unverifiable-head", "f" * 64))
        finally:
            conn.close()

    def test_v12_tenant_ref_binding_is_not_nullable_after_migration(self):
        import sqlite3

        run_migrations(self._get_conn, is_postgres=False, fail_closed=True)
        conn = self._get_conn()
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO erasure_receipt_heads "
                    "(tenant_id, last_receipt_hash, updated_at) VALUES (?, ?, ?)",
                    ("tenant-v12-null-binding", None, "now"),
                )
            conn.execute(
                "INSERT INTO erasure_receipt_heads "
                "(tenant_id, last_receipt_hash, updated_at, tenant_ref) VALUES (?, ?, ?, ?)",
                ("tenant-v12-valid-binding", None, "now", "tr1:" + ("f" * 64)),
            )
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE erasure_receipt_heads SET tenant_ref = NULL WHERE tenant_id = ?",
                    ("tenant-v12-valid-binding",),
                )
        finally:
            conn.close()

    def test_migrations_are_idempotent(self):
        first = run_migrations(self._get_conn, is_postgres=False)
        second = run_migrations(self._get_conn, is_postgres=False)
        self.assertEqual(second, 0, "re-running migrations must apply nothing new")
        self.assertGreaterEqual(first, 2)

    def test_v20_migration_rolls_back_and_recovers_after_interruption(self):
        from synapse_memory.core import migrations as migration_module

        original_registry = migration_module.MIGRATIONS
        prior_registry = tuple(
            migration for migration in original_registry if migration.version < 20
        )
        with patch.object(migration_module, "MIGRATIONS", prior_registry):
            run_migrations(self._get_conn, is_postgres=False, fail_closed=True)

        v20 = next(m for m in original_registry if m.version == 20)

        def interrupted_after_schema_changes(cur):
            v20.sqlite(cur)
            raise RuntimeError("simulated process interruption before ledger commit")

        interrupted_v20 = migration_module.Migration(
            version=v20.version,
            name=v20.name,
            sqlite=interrupted_after_schema_changes,
            postgres=v20.postgres,
        )
        interrupted_registry = tuple(
            interrupted_v20 if migration.version == 20 else migration
            for migration in original_registry
        )
        with patch.object(migration_module, "MIGRATIONS", interrupted_registry):
            with self.assertRaisesRegex(RuntimeError, "Migration v20 failed"):
                run_migrations(self._get_conn, is_postgres=False, fail_closed=True)

        conn = self._get_conn()
        try:
            version_20 = conn.execute(
                "SELECT COUNT(*) FROM schema_migrations WHERE version = 20"
            ).fetchone()[0]
            operations_table = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master "
                "WHERE type = 'table' AND name = 'auth_key_operations'"
            ).fetchone()[0]
            self.assertEqual(version_20, 0)
            self.assertEqual(operations_table, 0)
        finally:
            conn.close()

        with patch.object(migration_module, "MIGRATIONS", original_registry):
            applied = run_migrations(self._get_conn, is_postgres=False, fail_closed=True)
            self.assertEqual(applied, 5)
            self.assertEqual(
                run_migrations(self._get_conn, is_postgres=False, fail_closed=True),
                0,
            )

    def test_v16_subject_reference_key_bindings_are_immutable(self):
        run_migrations(self._get_conn, is_postgres=False, fail_closed=True)
        conn = self._get_conn()
        try:
            conn.execute(
                "INSERT INTO subject_ref_key_bindings "
                "(tenant_id, key_version, key_fingerprint, created_at) VALUES (?, ?, ?, ?)",
                ("tenant-v16", "v1", "kf1:" + ("a" * 64), "2026-12-24T00:00:00Z"),
            )
            conn.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE subject_ref_key_bindings SET key_fingerprint = ? "
                    "WHERE tenant_id = ? AND key_version = ?",
                    ("kf1:" + ("b" * 64), "tenant-v16", "v1"),
                )
            conn.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "DELETE FROM subject_ref_key_bindings WHERE tenant_id = ? AND key_version = ?",
                    ("tenant-v16", "v1"),
                )
            conn.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO subject_ref_key_bindings "
                    "(tenant_id, key_version, key_fingerprint, created_at) VALUES (?, ?, ?, ?)",
                    ("tenant-v16", "v2", "not-a-fingerprint", "2026-12-24T00:00:00Z"),
                )
        finally:
            conn.close()

    def test_migration_history_name_collision_fails_closed(self):
        conn = self._get_conn()
        try:
            conn.execute(
                "CREATE TABLE schema_migrations ("
                "version INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL, "
                "applied_at DOUBLE PRECISION NOT NULL)"
            )
            # This is the conflicting v14 name from the abandoned sibling branch.
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (14, "subject_ref_key_bindings", 1.0),
            )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaisesRegex(RuntimeError, "history conflict at v14"):
            run_migrations(self._get_conn, is_postgres=False, fail_closed=True)

    def test_unknown_future_migration_version_fails_closed(self):
        conn = self._get_conn()
        try:
            conn.execute(
                "CREATE TABLE schema_migrations ("
                "version INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL, "
                "applied_at DOUBLE PRECISION NOT NULL)"
            )
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (25, "future_schema", 1.0),
            )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaisesRegex(RuntimeError, "unknown version v25"):
            run_migrations(self._get_conn, is_postgres=False, fail_closed=True)

    def test_current_version_constant_matches_registry(self):
        self.assertEqual(CURRENT_SCHEMA_VERSION, MIGRATIONS[-1].version)
        self.assertEqual(CURRENT_SCHEMA_VERSION, 24)





class TestV12PostgresRLSBackfill(unittest.TestCase):
    class FakeCursor:
        def __init__(self, payloads, owners=None):
            self.payloads = list(payloads)
            self.owners = owners or {
                "erasure_receipts": "synapse_admin",
                "erasure_receipt_heads": "synapse_admin",
                "subject_erasure_tombstones": "synapse_admin",
            }
            self.commands = []
            self._one = None
            self._many_pending = False
            self.rowcount = -1
            self.updated_rows = 0

        def execute(self, sql, params=None):
            self.commands.append((sql, params))
            self.rowcount = -1
            if "SELECT current_user" in sql:
                self._one = ("synapse_admin",)
            elif "information_schema.columns" in sql:
                self._one = None
            elif "FROM pg_class c JOIN pg_namespace" in sql:
                table = params[0]
                owner = self.owners.get(table)
                self._one = (True, True, owner) if owner is not None else None
            elif "SELECT tenant_id, payload_json FROM erasure_receipts" in sql:
                self._many_pending = True
                self._one = None
            elif sql.startswith("UPDATE erasure_receipt_heads"):
                self.rowcount = 1
                self.updated_rows += 1
                self._one = None
            elif "SELECT tenant_id FROM erasure_receipt_heads WHERE tenant_ref IS NULL" in sql:
                self._one = None
            else:
                self._one = None

        def fetchone(self):
            value = self._one
            self._one = None
            return value

        def fetchmany(self, size):
            if not self._many_pending:
                return []
            self._many_pending = False
            return self.payloads[:size]

    def test_v12_backfill_temporarily_relaxes_force_rls_only_for_table_owner(self):
        import json
        from synapse_memory.core.migrations import _m12_tombstone_tenant_key_binding_postgres

        tenant_ref = "tr1:" + ("d" * 64)
        cur = self.FakeCursor([
            ("tenant-existing", json.dumps({"tenant_ref": tenant_ref})),
        ])
        _m12_tombstone_tenant_key_binding_postgres(cur)

        commands = [sql for sql, _params in cur.commands]
        no_force = [
            commands.index("ALTER TABLE public.erasure_receipts NO FORCE ROW LEVEL SECURITY"),
            commands.index("ALTER TABLE public.erasure_receipt_heads NO FORCE ROW LEVEL SECURITY"),
            commands.index("ALTER TABLE public.subject_erasure_tombstones NO FORCE ROW LEVEL SECURITY"),
        ]
        receipt_scan = next(
            index for index, sql in enumerate(commands)
            if "SELECT tenant_id, payload_json FROM erasure_receipts" in sql
        )
        force = [
            commands.index("ALTER TABLE public.erasure_receipts FORCE ROW LEVEL SECURITY"),
            commands.index("ALTER TABLE public.erasure_receipt_heads FORCE ROW LEVEL SECURITY"),
            commands.index("ALTER TABLE public.subject_erasure_tombstones FORCE ROW LEVEL SECURITY"),
        ]
        self.assertLess(max(no_force), receipt_scan)
        self.assertGreater(min(force), receipt_scan)
        self.assertIn(
            "ALTER TABLE public.erasure_receipt_heads ALTER COLUMN tenant_ref SET NOT NULL",
            commands,
        )
        self.assertTrue(
            any(sql.lstrip().startswith("DELETE FROM erasure_receipt_heads") for sql in commands)
        )
        self.assertEqual(cur.updated_rows, 1)

    def test_v12_backfill_restores_force_rls_when_history_is_unbound(self):
        import json
        from synapse_memory.core.migrations import _m12_tombstone_tenant_key_binding_postgres

        cur = self.FakeCursor([("tenant-legacy", json.dumps({"legacy": True}))])
        with self.assertRaisesRegex(RuntimeError, "legacy/unbound receipt"):
            _m12_tombstone_tenant_key_binding_postgres(cur)
        commands = [sql for sql, _params in cur.commands]
        self.assertIn("ALTER TABLE public.erasure_receipts FORCE ROW LEVEL SECURITY", commands)
        self.assertIn("ALTER TABLE public.erasure_receipt_heads FORCE ROW LEVEL SECURITY", commands)
        self.assertIn("ALTER TABLE public.subject_erasure_tombstones FORCE ROW LEVEL SECURITY", commands)

    def test_v12_refuses_to_relax_rls_for_tables_not_owned_by_migration_role(self):
        from synapse_memory.core.migrations import _m12_tombstone_tenant_key_binding_postgres

        cur = self.FakeCursor(
            [],
            owners={
                "erasure_receipts": "synapse_admin",
                "erasure_receipt_heads": "postgres",
                "subject_erasure_tombstones": "synapse_admin",
            },
        )
        with self.assertRaisesRegex(RuntimeError, "requires 'synapse_admin' to own public.erasure_receipt_heads"):
            _m12_tombstone_tenant_key_binding_postgres(cur)
        commands = [sql for sql, _params in cur.commands]
        self.assertNotIn("ALTER TABLE public.erasure_receipts NO FORCE ROW LEVEL SECURITY", commands)


if __name__ == "__main__":
    unittest.main()
