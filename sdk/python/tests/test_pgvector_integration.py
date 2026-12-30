import hashlib
import json
import hmac
import math
import os
import re
import threading
import time
import unittest
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
    HAS_PSYCOPG2 = True
except ImportError:
    HAS_PSYCOPG2 = False

from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring
from synapse_memory.core.auth import SecurityManager
from synapse_memory.core.pgvector_db import PGVectorMemoryStore
from synapse_memory.core.migrations import _m19_receipt_trigger_search_path_postgres
import synapse_memory.core.migrations as migrations_module
from synapse_memory.core.migrations import Migration, run_migrations
from synapse_memory.core.run_trace_store import (
    RunConflictError,
    RunNotFoundError,
    RunTraceError,
    RunTraceStore,
)
from synapse_memory.runtime import RunEventType, RunStatus


def _set_signed_tenant_context(cur, tenant_id):
    """Test helper matching the production backend-bound tenant assertion."""
    if not tenant_id:
        cur.execute(
            "SELECT set_config('app.current_tenant', '', true), "
            "set_config('app.tenant_context_signature', '', true), "
            "set_config('app.admin_bypass_rls', 'off', true)"
        )
        return
    raw_key = os.environ.get("SYNAPSE_TENANT_CONTEXT_HMAC_KEY", "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", raw_key):
        raise RuntimeError("CI must configure a 32-byte SYNAPSE_TENANT_CONTEXT_HMAC_KEY")
    cur.execute(
        "SELECT pg_backend_pid(), session_user, current_database(), "
        "pg_current_xact_id()::text"
    )
    backend_pid, session_user, database_name, transaction_id = cur.fetchone()
    message = "\n".join((
        "synapse-memory-tenant-v2",
        str(database_name),
        str(session_user),
        str(backend_pid),
        str(transaction_id),
        tenant_id,
    )).encode("utf-8")
    signature = hmac.new(bytes.fromhex(raw_key), message, hashlib.sha256).hexdigest()
    cur.execute(
        "SELECT set_config('app.current_tenant', %s, true), "
        "set_config('app.tenant_context_signature', %s, true), "
        "set_config('app.admin_bypass_rls', 'off', true)",
        (tenant_id, signature),
    )


def _set_signed_auth_context(cur, organization_id):
    """Sign the PostgreSQL auth-function context exactly as the runtime does."""
    raw_key = os.environ.get("SYNAPSE_TENANT_CONTEXT_HMAC_KEY", "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", raw_key):
        raise RuntimeError("CI must configure a 32-byte SYNAPSE_TENANT_CONTEXT_HMAC_KEY")
    cur.execute(
        "SELECT pg_backend_pid(), session_user, current_database(), "
        "pg_current_xact_id()::text"
    )
    backend_pid, session_user, database_name, transaction_id = cur.fetchone()
    message = "\n".join((
        "synapse-memory-auth-v1",
        str(database_name),
        str(session_user),
        str(backend_pid),
        str(transaction_id),
        organization_id,
    )).encode("utf-8")
    signature = hmac.new(bytes.fromhex(raw_key), message, hashlib.sha256).hexdigest()
    cur.execute(
        "SELECT set_config('app.auth_scope', %s, true), "
        "set_config('app.auth_scope_signature', %s, true)",
        (organization_id, signature),
    )


class TestPGVectorIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not HAS_PSYCOPG2:
            raise unittest.SkipTest("psycopg2 not installed; skipping PGVector integration tests.")
        cls.db_url = os.environ.get("DATABASE_URL")
        cls.app_url = os.environ.get("SYNAPSE_APP_DATABASE_URL") or cls.db_url
        if not cls.db_url or not cls.db_url.startswith("postgres"):
            raise unittest.SkipTest("DATABASE_URL environment variable is not configured for PostgreSQL; skipping integration tests.")

        # Ensure the vector extension is active. A least-privilege migration role
        # may lack CREATE EXTENSION (a DBA installs it); that is fine as long as it
        # is actually present, so verify existence instead of blindly skipping.
        conn = None
        try:
            conn = psycopg2.connect(cls.db_url)
            with conn.cursor() as cur:
                try:
                    cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")
                    conn.commit()
                except Exception:
                    conn.rollback()
                cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector';")
                installed = cur.fetchone() is not None
        except Exception as e:
            raise unittest.SkipTest(f"Failed to connect to database: {e}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        if not installed:
            raise unittest.SkipTest("pgvector extension is not installed in this database.")

    def _app_connection(self):
        return psycopg2.connect(self.app_url)

    def setUp(self):
        self.store = PGVectorMemoryStore(
            connection_string=self.db_url,
            dimension=384,
            auto_init=True,
            fail_closed=True
        )
        if self.store.is_connected:
            self.store.clear_memories()

    def tearDown(self):
        if self.store.is_connected:
            self.store.clear_memories()

    def test_postgres_migration_ddl_and_ledger_roll_back_then_recover(self):
        """PostgreSQL DDL and its ledger row must share one recoverable transaction."""
        version = max(m.version for m in migrations_module.MIGRATIONS) + 1
        name = "test_transactional_recovery_" + uuid.uuid4().hex
        table = "migration_recovery_" + uuid.uuid4().hex

        def interrupted(cur):
            cur.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
            cur.execute(f"INSERT INTO {table} (id) VALUES (1)")
            raise RuntimeError("simulated migration interruption")

        migration = Migration(version=version, name=name, postgres=interrupted)
        migrations_module.MIGRATIONS.append(migration)
        try:
            with self.assertRaisesRegex(RuntimeError, f"Migration v{version} failed"):
                run_migrations(
                    lambda: psycopg2.connect(self.db_url),
                    is_postgres=True,
                    fail_closed=True,
                )

            conn = psycopg2.connect(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT to_regclass(%s), COUNT(*) FROM schema_migrations "
                        "WHERE version = %s",
                        (table, version),
                    )
                    relation, ledger_rows = cur.fetchone()
                    self.assertIsNone(relation, "failed DDL must be rolled back")
                    self.assertEqual(ledger_rows, 0, "failed migration must not enter ledger")
                conn.rollback()
            finally:
                conn.close()

            def recover(cur):
                cur.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")

            migration.postgres = recover
            self.assertEqual(
                run_migrations(
                    lambda: psycopg2.connect(self.db_url),
                    is_postgres=True,
                    fail_closed=True,
                ),
                1,
            )
            conn = psycopg2.connect(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT to_regclass(%s), COUNT(*) FROM schema_migrations "
                        "WHERE version = %s",
                        (table, version),
                    )
                    relation, ledger_rows = cur.fetchone()
                    self.assertIsNotNone(relation, "retry must apply the DDL")
                    self.assertEqual(ledger_rows, 1, "retry must record exactly one ledger row")
                conn.rollback()
            finally:
                conn.close()
        finally:
            conn = psycopg2.connect(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(f"DROP TABLE IF EXISTS {table}")
                    cur.execute("DELETE FROM schema_migrations WHERE version = %s", (version,))
                conn.commit()
            finally:
                conn.close()
            migrations_module.MIGRATIONS.remove(migration)

    def test_postgres_concurrent_migration_runners_serialize_and_recheck_ledger(self):
        """Concurrent runners must execute a pending migration exactly once."""
        version = max(m.version for m in migrations_module.MIGRATIONS) + 1
        name = "test_concurrent_serialization_" + uuid.uuid4().hex
        table = "migration_concurrent_" + uuid.uuid4().hex
        first_entered = threading.Event()
        release_first = threading.Event()
        second_started = threading.Event()
        second_connection_ready = threading.Event()
        invocation_lock = threading.Lock()
        second_backend_pid = []
        invocations = []
        results = []
        errors = []

        def migration_body(cur):
            with invocation_lock:
                invocations.append(threading.current_thread().name)
                invocation_number = len(invocations)
            if invocation_number == 1:
                first_entered.set()
                if not release_first.wait(timeout=10):
                    raise RuntimeError("test timed out waiting to release first migration")
            cur.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")

        migration = Migration(version=version, name=name, postgres=migration_body)
        migrations_module.MIGRATIONS.append(migration)

        def migration_connection():
            conn = psycopg2.connect(self.db_url)
            conn.set_session(isolation_level="REPEATABLE READ")
            if threading.current_thread().name == "migration-runner-2":
                second_backend_pid.append(conn.get_backend_pid())
                second_connection_ready.set()
            return conn

        def run_first():
            try:
                results.append(run_migrations(
                    migration_connection,
                    is_postgres=True,
                    fail_closed=True,
                ))
            except Exception as exc:
                errors.append(exc)

        def run_second():
            second_started.set()
            try:
                results.append(run_migrations(
                    migration_connection,
                    is_postgres=True,
                    fail_closed=True,
                ))
            except Exception as exc:
                errors.append(exc)

        first = threading.Thread(target=run_first, name="migration-runner-1")
        second = threading.Thread(target=run_second, name="migration-runner-2")
        try:
            first.start()
            self.assertTrue(first_entered.wait(timeout=10), "first runner never entered migration")
            second.start()
            self.assertTrue(second_started.wait(timeout=5), "second runner did not start")
            self.assertTrue(
                second_connection_ready.wait(timeout=5),
                "second runner did not establish its PostgreSQL connection",
            )
            deadline = time.monotonic() + 10
            waiting_on_advisory_lock = False
            while time.monotonic() < deadline:
                probe = psycopg2.connect(self.db_url)
                try:
                    with probe.cursor() as cur:
                        cur.execute(
                            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_locks "
                            "WHERE pid = %s AND locktype = 'advisory' AND NOT granted)",
                            (second_backend_pid[0],),
                        )
                        waiting_on_advisory_lock = bool(cur.fetchone()[0])
                finally:
                    probe.close()
                with invocation_lock:
                    if len(invocations) > 1:
                        break
                if waiting_on_advisory_lock:
                    break
                time.sleep(0.05)
            self.assertTrue(
                waiting_on_advisory_lock,
                "second runner never blocked on the migration advisory lock",
            )
            with invocation_lock:
                self.assertEqual(
                    len(invocations), 1,
                    "second runner entered migration before the first committed",
                )
            release_first.set()
            first.join(timeout=15)
            second.join(timeout=15)
            self.assertFalse(first.is_alive(), "first migration runner did not finish")
            self.assertFalse(second.is_alive(), "second migration runner did not finish")
            self.assertEqual(errors, [])
            self.assertCountEqual(results, [0, 1])
            with invocation_lock:
                self.assertEqual(len(invocations), 1, "migration body must execute exactly once")

            conn = psycopg2.connect(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT to_regclass(%s), COUNT(*) FROM schema_migrations WHERE version = %s",
                        (table, version),
                    )
                    relation, ledger_rows = cur.fetchone()
                    self.assertIsNotNone(relation)
                    self.assertEqual(ledger_rows, 1)
                conn.rollback()
            finally:
                conn.close()
        finally:
            release_first.set()
            first.join(timeout=15)
            second.join(timeout=15)
            conn = psycopg2.connect(self.db_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(f"DROP TABLE IF EXISTS {table}")
                    cur.execute("DELETE FROM schema_migrations WHERE version = %s", (version,))
                conn.commit()
            finally:
                conn.close()
            migrations_module.MIGRATIONS.remove(migration)

    def test_v15_auth_functions_enforce_granular_privileges(self):
        """Exercise the SECURITY DEFINER auth API through the real runtime DB role."""
        organization_id = "org_v15_auth_function_test"
        runtime_role = os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app")
        conn = self._app_connection()
        created_key_id = f"v15-auth-{uuid.uuid4().hex}"
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT session_user, current_user")
                session_user, current_user = cur.fetchone()
                self.assertEqual(session_user, runtime_role)
                self.assertEqual(current_user, runtime_role)
                _set_signed_auth_context(cur, organization_id)

                common = (
                    created_key_id,
                    hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
                    "v15-auth-function-test",
                    organization_id,
                    "proj_v15_auth_test",
                    "tenant_v15_auth_test",
                )
                created_at = time.time()
                granular_scopes = [
                    "auth:keys:list",
                    "auth:keys:create",
                    "auth:keys:revoke",
                    "auth:keys:rotate",
                    "security:audit:read",
                    "security:audit:export",
                    "security:audit:prune",
                ]

                # Runtime-signed tenant/org context must not be enough to mint
                # any of the seven granular key-management/audit capabilities.
                cur.execute(
                    "SELECT public.synapse_auth_create_key("
                    "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    common + (
                        json.dumps(granular_scopes), "developer",
                        None, created_at, None,
                    ),
                )
                self.assertFalse(cur.fetchone()[0])

                cur.execute(
                    "SELECT public.synapse_auth_create_key("
                    "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    common + (
                        '["memories:read"]', "platform_admin",
                        None, created_at, None,
                    ),
                )
                self.assertFalse(cur.fetchone()[0])

                cur.execute(
                    "SELECT public.synapse_auth_create_key("
                    "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    common + (
                        '["memories:read"]', "developer",
                        None, created_at, None,
                    ),
                )
                self.assertTrue(cur.fetchone()[0])

                cur.execute(
                    "SELECT public.synapse_auth_revoke_key(%s)",
                    (created_key_id,),
                )
                self.assertTrue(cur.fetchone()[0])
                cur.execute(
                    "SELECT public.synapse_auth_revoke_key(%s)",
                    (created_key_id,),
                )
                self.assertFalse(cur.fetchone()[0])

                # Every granular operational scope must be recognized by the
                # PostgreSQL v15 allowlist, but only under a signed system
                # context. A tenant-signed request cannot mint the same set.
                privileged_key_id = f"v15-granular-{uuid.uuid4().hex}"
                privileged_values = (
                    privileged_key_id,
                    hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
                    "v15-granular-scope-test",
                    "org_root",
                    "proj_root",
                    "*",
                    json.dumps(granular_scopes),
                    "platform_admin",
                    None,
                    time.time(),
                    None,
                )

                # Re-sign for the wildcard system partition. This proves the
                # DB allowlist accepts the complete scope vocabulary and the
                # wildcard tenant binding only with explicit system context.
                _set_signed_auth_context(cur, "*")
                cur.execute(
                    "SELECT public.synapse_auth_create_key("
                    "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    privileged_values,
                )
                self.assertTrue(cur.fetchone()[0])

                cur.execute(
                    "SELECT public.synapse_auth_revoke_key(%s)",
                    (privileged_key_id,),
                )
                self.assertTrue(cur.fetchone()[0])
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def test_v14_auth_definer_functions_enforce_signed_organization_context(self):
        """A valid signature for org B must not operate on org A's auth rows."""
        organization_a = "org_v14_auth_boundary_a_" + uuid.uuid4().hex
        organization_b = "org_v14_auth_boundary_b_" + uuid.uuid4().hex
        key_id = "v14-boundary-" + uuid.uuid4().hex
        key_hash = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
        conn = self._app_connection()
        try:
            with conn.cursor() as cur:
                _set_signed_auth_context(cur, organization_a)
                cur.execute(
                    "SELECT public.synapse_auth_create_key("
                    "%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        key_id, key_hash, "v14-signed-context-test",
                        organization_a, "project_v14_boundary", "tenant_v14_boundary",
                        '["memories:read"]', "developer", None, time.time(), None,
                    ),
                )
                self.assertTrue(cur.fetchone()[0])

                # The hash lookup is intentionally unscoped: possession of the
                # high-entropy bearer token is the authentication proof. All
                # state-changing and listing operations must still require the
                # matching signed organization context.
                cur.execute(
                    "SELECT organization_id FROM public.synapse_auth_lookup_key(%s)",
                    (key_hash,),
                )
                self.assertEqual(cur.fetchone()[0], organization_a)

                # A signed context is transaction-bound. Replaying its GUC
                # signature in a fresh transaction must not authorize a write.
                cur.execute(
                    "SELECT current_setting('app.auth_scope_signature')"
                )
                stale_signature = cur.fetchone()[0]
                conn.commit()
                cur.execute(
                    "SELECT set_config('app.auth_scope', %s, true), "
                    "set_config('app.auth_scope_signature', %s, true)",
                    (organization_a, stale_signature),
                )
                cur.execute(
                    "SELECT public.synapse_auth_revoke_key(%s)",
                    (key_id,),
                )
                self.assertFalse(cur.fetchone()[0])

                _set_signed_auth_context(cur, organization_b)
                # Changing only the user-settable scope GUC while retaining
                # org B's signature must not impersonate org A.
                cur.execute(
                    "SELECT set_config('app.auth_scope', %s, true)",
                    (organization_a,),
                )
                cur.execute(
                    "SELECT public.synapse_auth_revoke_key(%s)",
                    (key_id,),
                )
                self.assertFalse(cur.fetchone()[0])
                _set_signed_auth_context(cur, organization_b)

                cur.execute(
                    "SELECT count(*) FROM public.synapse_auth_list_keys(%s)",
                    (organization_a,),
                )
                self.assertEqual(cur.fetchone()[0], 0)
                cur.execute(
                    "SELECT public.synapse_auth_touch_key(%s, %s)",
                    (key_hash, time.time()),
                )
                self.assertFalse(cur.fetchone()[0])
                cur.execute(
                    "SELECT public.synapse_auth_revoke_key(%s)",
                    (key_id,),
                )
                self.assertFalse(cur.fetchone()[0])

                # Unattributed audit events are a system-only operation; a
                # tenant-signed context cannot write into the global partition.
                cur.execute(
                    "SELECT public.synapse_auth_append_unattributed("
                    "%s,%s,%s,%s,%s,%s)",
                    (
                        "v14-denied-" + uuid.uuid4().hex, time.time(),
                        "/test/v14-auth-boundary", "AUTH_CHECK",
                        "DENIED_INVALID_KEY", None,
                    ),
                )
                self.assertFalse(cur.fetchone()[0])

                _set_signed_auth_context(cur, "*")
                cur.execute(
                    "SELECT public.synapse_auth_append_unattributed("
                    "%s,%s,%s,%s,%s,%s)",
                    (
                        "v14-system-" + uuid.uuid4().hex, time.time(),
                        "/test/v14-auth-boundary", "AUTH_CHECK",
                        "DENIED_INVALID_KEY", None,
                    ),
                )
                self.assertTrue(cur.fetchone()[0])

                _set_signed_auth_context(cur, organization_a)
                cur.execute(
                    "SELECT public.synapse_auth_revoke_key(%s)",
                    (key_id,),
                )
                self.assertTrue(cur.fetchone()[0])
            conn.rollback()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def test_rls_isolation_and_cross_tenant_rejection(self):
        # 1. Tenant A inserts a memory
        mem_a = {
            "id": "mem_tenant_a_1",
            "content": "Tenant A highly sensitive cognitive profile details.",
            "category": "personal",
            "confidence": 0.99,
            "created_at": time.time(),
            "embedding": [0.1] * 384,
            "tenant_id": "tenant_a"
        }
        self.store.insert_memory(mem_a)

        # 2. Query as Tenant B -> Should return zero rows (isolation)
        mems_b = self.store.get_all_memories(tenant_id="tenant_b")
        self.assertEqual(len(mems_b), 0)

        # 3. Cross-tenant write rejection:
        # Tenant A tries to write as tenant_b while tenant_a context is enforced.
        conn = self._app_connection()
        try:
            with conn.cursor() as cur:
                # Set tenant context to tenant_a
                _set_signed_tenant_context(cur, "tenant_a")
                # Try inserting a record with tenant_id='tenant_b'
                with self.assertRaises(psycopg2.Error) as ctx:
                    cur.execute("""
                        INSERT INTO memories (id, tenant_id, content, content_plain, category, confidence, created_at, last_accessed_at, embedding)
                        VALUES ('mem_cross_tenant', 'tenant_b', 'Illegal write', 'Illegal write', 'fact', 0.9, %s, %s, %s);
                    """, (time.time(), time.time(), [0.1] * 384))
                    conn.commit()
                self.assertEqual(ctx.exception.pgcode, "42501")
        finally:
            conn.rollback()
            conn.close()

    def test_missing_tenant_context_zero_access(self):
        # Insert a memory under tenant_a
        mem_a = {
            "id": "mem_tenant_a_2",
            "content": "Tenant A details.",
            "category": "personal",
            "confidence": 0.99,
            "created_at": time.time(),
            "embedding": [0.1] * 384,
            "tenant_id": "tenant_a"
        }
        self.store.insert_memory(mem_a)

        conn = self._app_connection()
        try:
            with conn.cursor() as cur:
                # Set local app.current_tenant to empty
                _set_signed_tenant_context(cur, "")
                cur.execute("SELECT * FROM memories;")
                rows = cur.fetchall()
                self.assertEqual(len(rows), 0)
        finally:
            conn.close()

    def test_rls_enforced_at_sql_level_bypassing_app(self):
        """Proves RLS blocks cross-tenant reads even when the app layer is bypassed.

        Inserts one row per tenant with a migration/admin connection, then runs
        plain SELECTs under each tenant's GUC context using the runtime role and asserts hard isolation.
        """
        tenants = {"tenant_rls_a": "RLS secret for tenant A", "tenant_rls_b": "RLS secret for tenant B"}
        for tid, text in tenants.items():
            self.store.insert_memory({
                "id": f"rls_{tid}",
                "content": text,
                "category": "personal",
                "confidence": 0.99,
                "created_at": time.time(),
                "embedding": [0.2] * 384,
                "tenant_id": tid,
            })

        conn = self._app_connection()
        try:
            with conn.cursor() as cur:
                # Tenant A context sees only its own row.
                _set_signed_tenant_context(cur, "tenant_rls_a")
                cur.execute("SELECT id FROM memories;")
                a_rows = [r[0] if isinstance(r, (tuple, list)) else r["id"] for r in cur.fetchall()]
                self.assertEqual(a_rows, ["rls_tenant_rls_a"])

                # Tenant B context sees only its own row.
                _set_signed_tenant_context(cur, "tenant_rls_b")
                cur.execute("SELECT id FROM memories;")
                b_rows = [r[0] if isinstance(r, (tuple, list)) else r["id"] for r in cur.fetchall()]
                self.assertEqual(b_rows, ["rls_tenant_rls_b"])

                # Empty context sees nothing at all.
                _set_signed_tenant_context(cur, "")
                cur.execute("SELECT id FROM memories;")
                self.assertEqual(cur.fetchall(), [])
            conn.rollback()
        finally:
            conn.close()

    def test_rls_blocks_cross_tenant_vector_and_hybrid_search(self):
        """Vector + hybrid SQL search must never leak across tenants (HNSW path)."""
        for tid, mark in (("tenant_hyb_a", 1.0), ("tenant_hyb_b", -1.0)):
            self.store.insert_memory({
                "id": f"hyb_{tid}",
                "content": f"hybrid retrieval marker for {tid}",
                "category": "fact",
                "confidence": 0.95,
                "created_at": time.time(),
                "embedding": [mark] * 384,
                "tenant_id": tid,
            })

        a_hits = self.store.vector_search(query_vec=[1.0] * 384, top_k=10, tenant_id="tenant_hyb_a")
        self.assertEqual([m["id"] for m in a_hits], ["hyb_tenant_hyb_a"])

        a_hyb = self.store.hybrid_search_sql(
            query="hybrid retrieval marker",
            query_vec=[1.0] * 384,
            top_k=10,
            tenant_id="tenant_hyb_a",
        )
        self.assertEqual([m["id"] for m in a_hyb], ["hyb_tenant_hyb_a"])

        b_hits = self.store.vector_search(query_vec=[-1.0] * 384, top_k=10, tenant_id="tenant_hyb_b")
        self.assertEqual([m["id"] for m in b_hits], ["hyb_tenant_hyb_b"])

    def test_hnsw_large_dataset_and_nearest_neighbors(self):
        # Insert 1000+ vectors
        num_records = 1005
        memories = []
        for i in range(num_records):
            val = 1.0 if i == 42 else 0.0
            vec = [val] * 384
            memories.append({
                "id": f"hnsw_mem_{i}",
                "content": f"Structured cluster item number {i}.",
                "category": "fact",
                "confidence": 0.95,
                "created_at": time.time() - i,
                "embedding": vec,
                "tenant_id": "tenant_hnsw"
            })

        for m in memories:
            self.store.insert_memory(m)

        # Query using a vector close to the targeted nearest neighbor [1.0, 1.0, ...]
        query_vec = [1.0] * 384
        results = self.store.vector_search(query_vec=query_vec, top_k=5, tenant_id="tenant_hnsw")
        
        self.assertGreater(len(results), 0)
        self.assertEqual(results[0]["id"], "hnsw_mem_42")

    def test_dimension_constraints_accepted_and_rejected(self):
        # Dimension is configured to 384
        valid_mem = {
            "id": "dim_valid",
            "content": "Valid dimensions.",
            "category": "fact",
            "confidence": 0.9,
            "created_at": time.time(),
            "embedding": [0.1] * 384,
            "tenant_id": "default"
        }
        self.store.insert_memory(valid_mem)
        self.assertIsNotNone(self.store.get_memory_by_id("dim_valid", tenant_id="default"))


        # 383 vector -> rejected due to dimension mismatch exception or DB error
        invalid_mem = {
            "id": "dim_invalid",
            "content": "Invalid dimensions.",
            "category": "fact",
            "confidence": 0.9,
            "created_at": time.time(),
            "embedding": [0.1] * 383,
            "tenant_id": "default"
        }
        with self.assertRaises(Exception):
            self.store.insert_memory(invalid_mem)

    def test_failure_mode_postgres_unavailable(self):
        # If Postgres is unavailable and fail_closed=True, production startup fails
        with self.assertRaises(RuntimeError):
            PGVectorMemoryStore(
                connection_string="postgresql://nonexistent_user:wrong_pass@127.0.0.1:9999/nonexistent",
                dimension=384,
                fail_closed=True,
                auto_init=True
            )

    def test_upsert_cannot_reassign_memory_id_across_tenants(self):
        memory_id = "tenant_collision_" + uuid.uuid4().hex
        original = {
            "id": memory_id,
            "content": "tenant A original",
            "category": "fact",
            "confidence": 0.9,
            "created_at": time.time(),
            "embedding": [0.1] * 384,
            "tenant_id": "tenant_collision_a",
        }
        self.store.insert_memory(original)

        replacement = dict(original)
        replacement["tenant_id"] = "tenant_collision_b"
        replacement["content"] = "tenant B attempted overwrite"
        with self.assertRaises(Exception):
            self.store.insert_memory(replacement)

        stored_a = self.store.get_memory_by_id(memory_id, tenant_id="tenant_collision_a")
        stored_b = self.store.get_memory_by_id(memory_id, tenant_id="tenant_collision_b")
        self.assertIsNotNone(stored_a)
        self.assertEqual(stored_a["content"], "tenant A original")
        self.assertIsNone(stored_b)

        same_tenant_update = dict(original)
        same_tenant_update["content"] = "tenant A valid update"
        self.store.insert_memory(same_tenant_update)
        stored_updated = self.store.get_memory_by_id(memory_id, tenant_id="tenant_collision_a")
        self.assertIsNotNone(stored_updated)
        self.assertEqual(stored_updated["content"], "tenant A valid update")

    def test_supersession_links_cannot_cross_tenant_boundaries(self):
        suffix = uuid.uuid4().hex
        tenant_a = "lineage_a_" + suffix
        tenant_b = "lineage_b_" + suffix
        old_id = "lineage_old_" + suffix
        new_a_id = "lineage_new_a_" + suffix
        new_b_id = "lineage_new_b_" + suffix

        def create(memory_id, tenant_id):
            self.store.insert_memory({
                "id": memory_id,
                "content": "synthetic lineage record",
                "category": "fact",
                "confidence": 0.9,
                "created_at": time.time(),
                "embedding": [0.1] * 384,
                "tenant_id": tenant_id,
            })

        create(old_id, tenant_a)
        create(new_b_id, tenant_b)
        with self.assertRaisesRegex(ValueError, "cannot reference the memory itself"):
            self.store.mark_superseded(old_id, old_id, tenant_id=tenant_a)
        self.store.mark_superseded(old_id, new_b_id, tenant_id=tenant_a)
        old = self.store.get_memory_by_id(old_id, tenant_id=tenant_a)
        self.assertIsNotNone(old)
        self.assertIsNone(old.get("superseded_by"))

        create(new_a_id, tenant_a)
        self.store.mark_superseded(old_id, new_a_id, tenant_id=tenant_a)
        updated = self.store.get_memory_by_id(old_id, tenant_id=tenant_a)
        self.assertIsNotNone(updated)
        self.assertEqual(updated["superseded_by"], new_a_id)


    def test_insert_lineage_references_must_be_same_tenant(self):
        suffix = uuid.uuid4().hex
        tenant_a = "lineage_insert_a_" + suffix
        tenant_b = "lineage_insert_b_" + suffix
        target_a = "lineage_insert_target_a_" + suffix
        target_b = "lineage_insert_target_b_" + suffix

        def create(memory_id, tenant_id, **metadata):
            record = {
                "id": memory_id,
                "content": "synthetic lineage insert record",
                "category": "fact",
                "confidence": 0.9,
                "created_at": time.time(),
                "embedding": [0.1] * 384,
                "tenant_id": tenant_id,
            }
            record.update(metadata)
            self.store.insert_memory(record)

        create(target_a, tenant_a)
        create(target_b, tenant_b)

        for field in ("supersedes", "superseded_by"):
            with self.assertRaisesRegex(RuntimeError, "memory_lineage_tenant_violation"):
                create("foreign_" + field + "_" + suffix, tenant_a, **{field: target_b})

            same_tenant_id = "same_" + field + "_" + suffix
            create(same_tenant_id, tenant_a, **{field: target_a})
            stored = self.store.get_memory_by_id(same_tenant_id, tenant_id=tenant_a)
            self.assertIsNotNone(stored)
            self.assertEqual(stored[field], target_a)

        with self.assertRaisesRegex(ValueError, "cannot reference the memory itself"):
            create("self_reference_" + suffix, tenant_a, supersedes="self_reference_" + suffix)


    def test_empty_tenant_scope_cannot_trigger_admin_wide_memory_operations(self):
        tenant_a = "empty_scope_a_" + uuid.uuid4().hex
        tenant_b = "empty_scope_b_" + uuid.uuid4().hex
        memory_a = {
            "id": "empty_scope_mem_a_" + uuid.uuid4().hex,
            "content": "tenant A record",
            "category": "fact",
            "confidence": 0.9,
            "created_at": time.time(),
            "embedding": [0.1] * 384,
            "tenant_id": tenant_a,
        }
        memory_b = dict(memory_a)
        memory_b["id"] = "empty_scope_mem_b_" + uuid.uuid4().hex
        memory_b["tenant_id"] = tenant_b
        self.store.insert_memory(memory_a)
        self.store.insert_memory(memory_b)

        self.assertEqual(self.store.count_memories(tenant_id=""), 0)
        self.store.delete_memory(memory_a["id"], tenant_id="")
        self.assertIsNotNone(self.store.get_memory_by_id(memory_a["id"], tenant_id=tenant_a))
        self.assertEqual(self.store.clear_memories(tenant_id=""), 0)
        self.assertEqual(self.store.count_memories(tenant_id=tenant_a), 1)
        self.assertEqual(self.store.count_memories(tenant_id=tenant_b), 1)




if __name__ == "__main__":
    unittest.main()


class TestHybridSearchSQLPlaceholderOrder(unittest.TestCase):
    """Regression test for hybrid_search_sql positional placeholder order.

    The SQL text has different placeholder counts depending on whether a
    category filter is present, and psycopg2 binds %s positionally. If the
    params list drifts out of order, Postgres raises a type error (e.g. a
    category string bound to a ::vector slot) — or worse, silently fuses the
    wrong channels. This runs against a mock cursor so it executes in the
    plain unit-test CI job without a live database.
    """

    def _make_store_with_mock(self, captured: Dict[str, Any]) -> Any:
        store = PGVectorMemoryStore.__new__(PGVectorMemoryStore)
        # The SQL builder now selects the vector operator from configured width.
        # The query vectors in this placeholder-order test are four-dimensional.
        store.dimension = 4
        store._connected = True
        store._pool = None
        store._fallback_cache = {}

        def fake_set_tenant_context(cur: Any, tenant_id: Any) -> None:
            captured["tenant_id"] = tenant_id

        store._set_tenant_context = fake_set_tenant_context  # type: ignore[method-assign]

        class FakeCursor:
            def __init__(self) -> None:
                self.sql = ""
                self.params: Any = ()

            def execute(self, sql: str, params: Any = ()) -> None:
                self.sql = sql
                self.params = params

            def fetchall(self) -> List[Any]:
                return []

            def __enter__(self) -> "FakeCursor":
                return self

            def __exit__(self, *args: Any) -> bool:
                return False

        fake_cur = FakeCursor()
        captured["cursor"] = fake_cur

        class FakeConn:
            def cursor(self, cursor_factory: Any = None) -> FakeCursor:
                return fake_cur

        fake_conn = FakeConn()
        store._get_connection = lambda: fake_conn  # type: ignore[method-assign]
        store._return_connection = lambda conn: None  # type: ignore[method-assign]
        store._handle_db_error = lambda op, e: (_ for _ in ()).throw(  # type: ignore[method-assign]
            AssertionError(f"hybrid_search_sql unexpectedly failed ({op}): {e}")
        )
        store._mock_cursor = fake_cur  # type: ignore[attr-defined]
        return store

    def _expected_param_types(self, with_category: bool) -> List[str]:
        # Mirror of the CTE placeholder layout in hybrid_search_sql.
        types = ["emb"]  # dense rank
        types += ["as_of", "as_of", "as_of"]  # dense observation + validity filters
        if with_category:
            types.append("cat")  # dense filter
        types += ["emb", "limit"]  # dense order + limit
        types += ["query", "query"]  # lexical rank + where
        types += ["as_of", "as_of", "as_of"]  # lexical observation + validity filters
        if with_category:
            types.append("cat")  # lexical filter
        types += ["query", "limit", "limit"]  # lexical order + limits
        return types

    def _check_binding(self, captured: Dict[str, Any], with_category: bool) -> None:
        cur = captured["cursor"]
        sql, params = cur.sql, list(cur.params)
        expected = self._expected_param_types(with_category)
        actual_placeholders = sql.count("%s")
        self.assertEqual(
            actual_placeholders, len(params),
            f"SQL has {actual_placeholders} placeholders but {len(params)} params",
        )
        self.assertEqual(
            len(params), len(expected),
            f"expected {len(expected)} params ({expected}), got {len(params)}",
        )
        for value, kind in zip(params, expected):
            if kind == "emb":
                self.assertIsInstance(value, str)
                self.assertTrue(
                    value.startswith("[") and value.endswith("]"),
                    f"embedding slot got non-vector value: {value!r}",
                )
            elif kind == "as_of":
                self.assertIsInstance(value, (int, float))
                self.assertTrue(math.isfinite(value))
                self.assertGreaterEqual(value, 0)
            elif kind == "query":
                self.assertEqual(value, "hybrid retrieval marker")
            elif kind == "cat":
                self.assertEqual(value, "fact")
            elif kind == "limit":
                self.assertIsInstance(value, int)

    def test_placeholder_order_without_category(self) -> None:
        captured: Dict[str, Any] = {}
        store = self._make_store_with_mock(captured)
        store.hybrid_search_sql(
            query="hybrid retrieval marker",
            query_vec=[1.0] * 4,
            top_k=10,
            tenant_id="tenant_hyb_a",
        )
        self._check_binding(captured, with_category=False)

    def test_placeholder_order_with_category(self) -> None:
        captured: Dict[str, Any] = {}
        store = self._make_store_with_mock(captured)
        store.hybrid_search_sql(
            query="hybrid retrieval marker",
            query_vec=[1.0] * 4,
            top_k=10,
            category="fact",
            tenant_id="tenant_hyb_a",
        )
        self._check_binding(captured, with_category=True)


class TestRuntimeRoleIsolation(unittest.TestCase):
    """P0-5 acceptance proof using the ACTUAL least-privilege runtime role.

    PostgreSQL superusers and roles with BYPASSRLS bypass row-level security, and
    table owners bypass it unless FORCE ROW LEVEL SECURITY is set. Proving Row
    Level Security "with a database administrator" therefore proves nothing about
    production traffic. These tests connect as the real runtime role.

    Environment:
      DATABASE_URL               migration/admin DSN (runs DDL, seeds rows)
      SYNAPSE_APP_DATABASE_URL   runtime-role DSN (the subject under test)
      SYNAPSE_DB_RUNTIME_ROLE    default "synapse_app"
      SYNAPSE_DB_ADMIN_ROLE      default "synapse_admin"

    Provision both roles with ``scripts/provision_db_roles.py`` (the CI
    python-pgvector-integration-tests job does this). Skipped when the runtime
    DSN is absent so local runs without Postgres still pass.
    """

    KEY = "3pQ8Zm1vT4yW7cR2nB5kL9xJ6hG0dS8aF1uE4iO7pM2="
    TENANT_A = "runtime_role_tenant_a"
    TENANT_B = "runtime_role_tenant_b"

    @classmethod
    def setUpClass(cls):
        if not HAS_PSYCOPG2:
            raise unittest.SkipTest("psycopg2 not installed; skipping runtime-role tests.")
        cls.admin_url = os.environ.get("DATABASE_URL")
        cls.app_url = os.environ.get("SYNAPSE_APP_DATABASE_URL")
        if not cls.admin_url or not cls.admin_url.startswith("postgres"):
            raise unittest.SkipTest("DATABASE_URL is not configured; skipping runtime-role tests.")
        if not cls.app_url or not cls.app_url.startswith("postgres"):
            raise unittest.SkipTest(
                "SYNAPSE_APP_DATABASE_URL is not configured; run "
                "scripts/provision_db_roles.py and point it at the runtime-role DSN."
            )
        cls.runtime_role = os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app")
        cls.admin_role = os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")

        # One explicit key shared by both stores: proves the runtime role reads
        # rows it is allowed to see, not that we got lucky with the default key.
        try:
            key = os.environ.get("SYNAPSE_ENCRYPTION_KEY") or cls.KEY
            cls.provider = FernetEncryptionProvider(key)
        except Exception as exc:  # pragma: no cover - only on a malformed key
            raise unittest.SkipTest(f"encryption key unusable: {exc}")

        cls.admin = PGVectorMemoryStore(
            connection_string=cls.admin_url, dimension=384, auto_init=True,
            fail_closed=True, encryption_provider=cls.provider)
        if not cls.admin.is_connected:
            raise unittest.SkipTest("admin connection unavailable; skipping runtime-role tests.")

    @classmethod
    def tearDownClass(cls):
        store = getattr(cls, "admin", None)
        if store is not None:
            try:
                store.clear_memories()
            except Exception:
                pass

    def setUp(self):
        self.admin.clear_memories()
        for mem in (
            self._mem("rt_a1", self.TENANT_A, "tenant A private runtime record one"),
            self._mem("rt_a2", self.TENANT_A, "tenant A private runtime record two"),
            self._mem("rt_b1", self.TENANT_B, "tenant B private runtime record"),
        ):
            self.admin.insert_memory(mem)

    def _mem(self, mem_id, tenant, content):
        return {
            "id": mem_id,
            "content": content,
            "category": "fact",
            "confidence": 0.9,
            "created_at": time.time(),
            "token_cost": 6,
            "embedding": [0.5] * 384,
            "tenant_id": tenant,
        }

    def _runtime_store(self):
        """Real engine code path, connected as the DML-only runtime role.

        apply_schema=False is required (and is the documented production mode):
        a non-owner runtime role cannot execute DDL.
        """
        store = PGVectorMemoryStore(
            connection_string=self.app_url, dimension=384, fail_closed=True,
            apply_schema=False, encryption_provider=self.provider)
        self.assertTrue(store.is_connected,
                        "runtime role could not connect/verify schema; did "
                        "scripts/provision_db_roles.py run?")
        return store

    def test_runtime_startup_rejects_comment_stuffed_erasure_scrubber(self):
        # The previous startup check searched for security-critical SQL
        # fragments. A replacement function could retain those strings in
        # comments while returning without validating or deleting anything.
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE OR REPLACE FUNCTION public.synapse_scrub_agent_run_evidence(
                        p_tenant_id text,
                        p_subject_refs text[],
                        p_memory_ids text[]
                    )
                    RETURNS TABLE (
                        attempted_events integer,
                        updated_events integer,
                        evidence_removed integer,
                        lineage_references_removed integer,
                        remaining_hits integer
                    )
                    LANGUAGE plpgsql
                    SECURITY DEFINER
                    SET search_path = pg_catalog
                    AS $tampered_scrubber$
                    BEGIN
                        -- synapse-memory-subject-erasure-delete-v1
                        -- public.synapse_tenant_context_valid(p_tenant_id)
                        -- synapse-memory:subject-inventory:
                        -- pg_advisory_xact_lock
                        -- FOR UPDATE
                        -- synapse_json_has_duplicate_object_keys
                        -- octet_length(v_event.metadata_json) > 262144
                        -- jsonb_array_elements
                        -- v_remaining_hits
                        -- UPDATE public.agent_run_events
                        RETURN QUERY SELECT 0, 0, 0, 0, 0;
                    END;
                    $tampered_scrubber$;
                    """
                )
            conn.commit()
        finally:
            conn.close()

        try:
            with self.assertRaisesRegex(
                RuntimeError, "PostgreSQL initialization failed"
            ):
                PGVectorMemoryStore(
                    connection_string=self.app_url,
                    dimension=384,
                    fail_closed=True,
                    apply_schema=False,
                    encryption_provider=self.provider,
                )
        finally:
            from synapse_memory.core.migrations_v23 import (
                m23_trace_evidence_scrub_postgres,
            )

            restore = psycopg2.connect(self.admin_url)
            try:
                with restore.cursor() as cur:
                    m23_trace_evidence_scrub_postgres(
                        cur,
                        expected_admin_role=self.admin_role,
                        runtime_role=self.runtime_role,
                    )
                restore.commit()
            except Exception:
                restore.rollback()
                raise
            finally:
                restore.close()

    def test_runtime_startup_rejects_comment_stuffed_v24_metadata_guard(self):
        # A trigger function body must be verified, not accepted because
        # security-related identifiers happen to appear in SQL comments.
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    CREATE OR REPLACE FUNCTION public.synapse_validate_agent_run_event_metadata()
                    RETURNS trigger
                    LANGUAGE plpgsql
                    SECURITY DEFINER
                    SET search_path = pg_catalog
                    AS $tampered_metadata_guard$
                    BEGIN
                        -- session_user::text <>
                        -- session_user::text <> '{self.runtime_role}'
                        -- public.synapse_tenant_context_valid(NEW.tenant_id::text)
                        -- public.synapse_json_has_duplicate_object_keys(v_document)
                        -- pg_catalog.octet_length
                        -- memory_evidence
                        -- FROM public.memories AS m
                        -- m.tenant_id::text = NEW.tenant_id::text
                        -- RETURN NEW
                        RETURN NEW;
                    END;
                    $tampered_metadata_guard$;
                    """
                )
            conn.commit()
        finally:
            conn.close()

        try:
            with self.assertRaisesRegex(
                RuntimeError, "PostgreSQL initialization failed"
            ):
                PGVectorMemoryStore(
                    connection_string=self.app_url,
                    dimension=384,
                    fail_closed=True,
                    apply_schema=False,
                    encryption_provider=self.provider,
                )
        finally:
            from synapse_memory.core.migrations_v24 import (
                m24_trace_metadata_guard_postgres,
            )

            restore = psycopg2.connect(self.admin_url)
            try:
                with restore.cursor() as cur:
                    m24_trace_metadata_guard_postgres(
                        cur,
                        expected_admin_role=self.admin_role,
                        runtime_role=self.runtime_role,
                    )
                restore.commit()
            except Exception:
                restore.rollback()
                raise
            finally:
                restore.close()

    def test_runtime_startup_rejects_comment_stuffed_subject_attribution_guard(self):
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE OR REPLACE FUNCTION public.synapse_guard_subject_memory_attribution()
                    RETURNS trigger
                    LANGUAGE plpgsql
                    SECURITY DEFINER
                    SET search_path = pg_catalog
                    AS $tampered_subject_guard$
                    BEGIN
                        -- IF TG_OP = 'UPDATE' THEN
                        -- NEW.subject_ref IS DISTINCT FROM OLD.subject_ref
                        -- IF TG_OP = 'INSERT' THEN
                        -- app.subject_attribution_signature
                        -- synapse-memory-subject-attribution-insert-v1
                        -- synapse-memory-subject-erasure-delete-v1
                        -- pg_advisory_xact_lock_shared
                        -- pg_advisory_xact_lock
                        -- synapse-memory:subject-inventory:
                        -- subject_erasure_tombstones
                        -- OLD.tenant_id::text
                        -- RETURN OLD
                        IF TG_OP = 'DELETE' THEN
                            RETURN OLD;
                        END IF;
                        RETURN NEW;
                    END;
                    $tampered_subject_guard$;
                    """
                )
            conn.commit()
        finally:
            conn.close()

        try:
            with self.assertRaisesRegex(
                RuntimeError, "PostgreSQL initialization failed"
            ):
                PGVectorMemoryStore(
                    connection_string=self.app_url,
                    dimension=384,
                    fail_closed=True,
                    apply_schema=False,
                    encryption_provider=self.provider,
                )
        finally:
            from synapse_memory.core.migrations_v17 import (
                m17_subject_attribution_delete_guard_postgres,
            )

            restore = psycopg2.connect(self.admin_url)
            try:
                with restore.cursor() as cur:
                    m17_subject_attribution_delete_guard_postgres(
                        cur, expected_admin_role=self.admin_role
                    )
                restore.commit()
            except Exception:
                restore.rollback()
                raise
            finally:
                restore.close()

    def test_runtime_startup_rejects_comment_stuffed_duplicate_key_validator(self):
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE OR REPLACE FUNCTION public.synapse_json_has_duplicate_object_keys(
                        p_document json
                    )
                    RETURNS boolean
                    LANGUAGE plpgsql
                    STABLE
                    STRICT
                    SET search_path = pg_catalog
                    AS $tampered_duplicate_validator$
                    BEGIN
                        -- pg_catalog.json_each
                        -- pg_catalog.json_array_elements
                        -- v_pair.key = ANY(v_seen_keys)
                        -- v_node_count > 10000
                        RETURN FALSE;
                    END;
                    $tampered_duplicate_validator$;
                    """
                )
            conn.commit()
        finally:
            conn.close()

        try:
            with self.assertRaisesRegex(
                RuntimeError, "PostgreSQL initialization failed"
            ):
                PGVectorMemoryStore(
                    connection_string=self.app_url,
                    dimension=384,
                    fail_closed=True,
                    apply_schema=False,
                    encryption_provider=self.provider,
                )
        finally:
            from synapse_memory.core.migrations_v23 import (
                m23_trace_evidence_scrub_postgres,
            )

            restore = psycopg2.connect(self.admin_url)
            try:
                with restore.cursor() as cur:
                    m23_trace_evidence_scrub_postgres(
                        cur,
                        expected_admin_role=self.admin_role,
                        runtime_role=self.runtime_role,
                    )
                restore.commit()
            except Exception:
                restore.rollback()
                raise
            finally:
                restore.close()

    def test_runtime_startup_refuses_disabled_v24_trace_metadata_guard(self):
        # A migration can succeed and the trigger can later be disabled by
        # privileged database maintenance. Runtime startup must detect that
        # drift before accepting traffic.
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "ALTER TABLE public.agent_run_events "
                    "DISABLE TRIGGER trg_agent_run_event_metadata_guard"
                )
            conn.commit()
        finally:
            conn.close()

        try:
            with self.assertRaisesRegex(RuntimeError, "PostgreSQL initialization failed"):
                PGVectorMemoryStore(
                    connection_string=self.app_url,
                    dimension=384,
                    fail_closed=True,
                    apply_schema=False,
                    encryption_provider=self.provider,
                )
        finally:
            restore = psycopg2.connect(self.admin_url)
            try:
                with restore.cursor() as cur:
                    cur.execute(
                        "ALTER TABLE public.agent_run_events "
                        "ENABLE TRIGGER trg_agent_run_event_metadata_guard"
                    )
                restore.commit()
            finally:
                restore.close()

    def _raw_rows(self, tenant_context=None):
        """Read `memories` over a raw runtime-role connection (app layer bypassed)."""
        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                if tenant_context is not None:
                    _set_signed_tenant_context(cur, tenant_context)
                cur.execute("SELECT id FROM memories;")
                return sorted(r[0] for r in cur.fetchall())
        finally:
            conn.close()
    def test_runtime_role_is_a_non_owner_without_bypassrls(self):
        """The role the engine connects as must be structurally incapable of
        bypassing row-level security."""
        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT session_user, current_user;")
                session_user, current_user = cur.fetchone()
                self.assertEqual(
                    session_user, self.runtime_role,
                    "runtime DSN must authenticate directly as the least-privilege runtime role",
                )
                self.assertEqual(current_user, self.runtime_role)
                cur.execute(
                    "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, "
                    "rolcanlogin, rolinherit, rolreplication "
                    "FROM pg_roles WHERE rolname = %s;", (self.runtime_role,))
                row = cur.fetchone()
                self.assertIsNotNone(row, "runtime role does not exist")
                self.assertFalse(row[0], "runtime role must not be a SUPERUSER")
                self.assertFalse(row[1], "runtime role must not have BYPASSRLS")
                self.assertFalse(row[2], "runtime role must not have CREATEROLE")
                self.assertFalse(row[3], "runtime role must not have CREATEDB")
                self.assertTrue(row[4], "runtime role must have LOGIN")
                self.assertFalse(row[5], "runtime role must have NOINHERIT")
                self.assertFalse(row[6], "runtime role must have NOREPLICATION")
                cur.execute(
                    "SELECT granted.rolname FROM pg_roles AS granted "
                    "WHERE granted.rolname <> %s "
                    "AND pg_catalog.pg_has_role(%s, granted.oid, 'MEMBER') "
                    "ORDER BY granted.rolname",
                    (self.runtime_role, self.runtime_role),
                )
                self.assertEqual(
                    cur.fetchall(), [],
                    "runtime role must have no direct or indirect memberships because NOINHERIT does not prevent SET ROLE",
                )
                cur.execute(
                    "SELECT tableowner FROM pg_tables "
                    "WHERE schemaname='public' AND tablename='memories';")
                owner = cur.fetchone()[0]
                self.assertNotEqual(owner, self.runtime_role,
                                    "runtime role must NOT own memories")
                cur.execute("SELECT has_schema_privilege(%s, 'public', 'CREATE');",
                            (self.runtime_role,))
                self.assertFalse(cur.fetchone()[0],
                                 "runtime role must not hold schema CREATE (DDL)")
        finally:
            conn.close()

    def test_runtime_role_denied_on_destructive_and_ddl_operations(self):
        """Privilege separation: runtime is DML-only, never destructive/DDL."""
        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                for priv in ("TRUNCATE", "REFERENCES", "TRIGGER"):
                    cur.execute(
                        "SELECT has_table_privilege(%s, 'public.memories', %s);",
                        (self.runtime_role, priv))
                    self.assertFalse(cur.fetchone()[0],
                                     "runtime role must not hold " + priv)
                for ddl in ("ALTER TABLE memories ADD COLUMN rt_probe INTEGER;",
                            "DROP TABLE memories;",
                            "TRUNCATE TABLE memories;"):
                    with self.assertRaises(psycopg2.Error, msg=ddl):
                        cur.execute(ddl)
                    conn.rollback()
        finally:
            conn.close()


    def test_runtime_role_raw_sql_cannot_read_another_tenant(self):
        """Isolation holds even with the application layer completely bypassed."""
        # No tenant context at all -> fail closed, zero rows.
        self.assertEqual(self._raw_rows(), [])
        # Explicitly scoped to B -> only B.
        self.assertEqual(self._raw_rows(self.TENANT_B), ["rt_b1"])
        # Explicitly scoped to A -> only A.
        self.assertEqual(self._raw_rows(self.TENANT_A), ["rt_a1", "rt_a2"])
        # Empty-string context -> zero rows (never "everything").
        self.assertEqual(self._raw_rows(""), [])

    def test_signed_tenant_context_rejects_delimiter_tenant_ids(self):
        store = self._runtime_store()
        conn = store._get_connection()
        cur = conn.cursor()
        try:
            for invalid_tenant in ("tenant\\nother", "tenant\\rother", "tenant\\x00other"):
                with self.subTest(tenant=invalid_tenant):
                    with self.assertRaisesRegex(ValueError, "tenant_id must match"):
                        store._set_tenant_context(cur, invalid_tenant)
        finally:
            cur.close()
            conn.rollback()
            store._return_connection(conn)

    def test_runtime_store_signed_context_round_trip_with_real_dict_cursor(self):
        """Production CRUD paths use RealDictCursor; signing must read row values, not keys."""
        store = self._runtime_store()
        conn = store._get_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        try:
            store._set_tenant_context(cur, self.TENANT_A)
            cur.execute(
                "SELECT current_setting('app.current_tenant') AS tenant, "
                "current_setting('app.tenant_context_signature') AS signature, "
                "pg_current_xact_id_if_assigned()::text AS transaction_id, "
                "public.synapse_tenant_context_valid(%s) AS accepted",
                (self.TENANT_A,),
            )
            row = cur.fetchone()
            self.assertEqual(row["tenant"], self.TENANT_A)
            self.assertTrue(row["transaction_id"])
            self.assertRegex(row["signature"], r"^[0-9a-f]{64}$")
            self.assertTrue(row["accepted"])
            cur.execute(
                "SELECT id FROM memories WHERE tenant_id = %s ORDER BY id",
                (self.TENANT_A,),
            )
            visible_ids = [item["id"] for item in cur.fetchall()]
            self.assertEqual(visible_ids, ["rt_a1", "rt_a2"])
        finally:
            cur.close()
            conn.rollback()
            store._return_connection(conn)

    def test_runtime_store_signed_context_round_trip(self):
        """The production setter must create an assertion accepted by the DB verifier."""
        store = self._runtime_store()
        conn = store._get_connection()
        cur = None
        try:
            cur = conn.cursor()
            store._set_tenant_context(cur, self.TENANT_A)
            cur.execute(
                "SELECT current_setting('app.current_tenant'), "
                "current_setting('app.tenant_context_signature'), "
                "pg_current_xact_id_if_assigned()::text, "
                "public.synapse_tenant_context_valid(%s)",
                (self.TENANT_A,),
            )
            tenant, signature, transaction_id, accepted = cur.fetchone()
            self.assertEqual(tenant, self.TENANT_A)
            self.assertTrue(transaction_id)
            self.assertRegex(signature, r"^[0-9a-f]{64}$")
            raw_key = os.environ["SYNAPSE_TENANT_CONTEXT_HMAC_KEY"]
            cur.execute(
                "SELECT pg_backend_pid(), session_user, current_database()"
            )
            backend_pid, session_user, database_name = cur.fetchone()
            message = "\n".join((
                "synapse-memory-tenant-v2",
                str(database_name),
                str(session_user),
                str(backend_pid),
                str(transaction_id),
                tenant,
            )).encode("utf-8")
            expected = hmac.new(bytes.fromhex(raw_key), message, hashlib.sha256).hexdigest()
            self.assertEqual(signature, expected)
            self.assertTrue(accepted, "database rejected the production setter's signed context")
        finally:
            if cur is not None:
                cur.close()
            conn.rollback()
            store._return_connection(conn)

    def test_pooled_connection_return_clears_transaction_local_tenant_context(self):
        """A reused runtime connection must not inherit the previous request's tenant."""
        store = self._runtime_store()
        first = store._get_connection()
        try:
            with first.cursor() as cur:
                store._set_tenant_context(cur, self.TENANT_A)
                cur.execute(
                    "SELECT pg_backend_pid(), current_setting('app.current_tenant'), "
                    "current_setting('app.tenant_context_signature')"
                )
                backend_pid, tenant, signature = cur.fetchone()
                self.assertEqual(tenant, self.TENANT_A)
                self.assertRegex(signature, r"^[0-9a-f]{64}$")
        finally:
            # _return_connection must roll back the transaction before pooling.
            store._return_connection(first)

        second = store._get_connection()
        try:
            with second.cursor() as cur:
                cur.execute(
                    "SELECT pg_backend_pid(), "
                    "current_setting('app.current_tenant', true), "
                    "current_setting('app.tenant_context_signature', true), "
                    "current_setting('app.admin_bypass_rls', true)"
                )
                reused_pid, tenant_after, signature_after, bypass_after = cur.fetchone()
            self.assertEqual(
                reused_pid, backend_pid,
                "the test must inspect the same pooled backend",
            )
            self.assertNotEqual(tenant_after, self.TENANT_A)
            self.assertNotEqual(signature_after, signature)
            self.assertNotEqual(bypass_after, "on")
        finally:
            store._return_connection(second)

    def test_runtime_store_reads_only_its_own_tenant(self):
        store = self._runtime_store()
        self.assertEqual(len(store.get_all_memories(tenant_id=self.TENANT_A)), 2)
        self.assertEqual(len(store.get_all_memories(tenant_id=self.TENANT_B)), 1)
        self.assertEqual(store.get_all_memories(tenant_id="tenant_with_nothing"), [])
        self.assertIsNone(store.get_memory_by_id("rt_b1", tenant_id=self.TENANT_A))
        self.assertIsNotNone(store.get_memory_by_id("rt_a1", tenant_id=self.TENANT_A))
        self.assertEqual(store.count_memories(tenant_id=self.TENANT_A), 2)
        self.assertEqual(store.count_memories(tenant_id=self.TENANT_B), 1)
        # Category-scoped reads and searches must stay inside the tenant too.
        self.assertEqual(
            len(store.get_memories_by_category("fact", tenant_id=self.TENANT_A)), 2)
        self.assertEqual(
            len(store.vector_search([0.5] * 384, top_k=10,
                                    tenant_id=self.TENANT_A)), 2)
        self.assertEqual(
            len(store.lexical_search("runtime", top_k=10,
                                     tenant_id=self.TENANT_B)), 1)
        self.assertEqual(
            len(store.query_candidates(tenant_id=self.TENANT_A, limit=50)), 2)

    def test_runtime_role_cannot_forge_a_tenant_context(self):
        """Raw custom GUC writes do not authenticate a tenant."""
        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_current_xact_id()")
                cur.execute(
                    "SELECT set_config('app.current_tenant', %s, true), "
                    "set_config('app.tenant_context_signature', %s, true), "
                    "set_config('app.admin_bypass_rls', 'off', true)",
                    (self.TENANT_A, "0" * 64),
                )
                cur.execute("SELECT id FROM memories;")
                self.assertEqual(cur.fetchall(), [])
                for table in (
                    "agent_runs", "agent_run_events", "erasure_receipt_heads",
                    "erasure_receipts", "subject_erasure_tombstones",
                    "subject_ref_key_bindings",
                ):
                    cur.execute(f"SELECT tenant_id FROM public.{table};")
                    self.assertEqual(cur.fetchall(), [])
                with self.assertRaises(psycopg2.Error) as caught:
                    cur.execute(
                        "INSERT INTO subject_erasure_tombstones "
                        "(tenant_id, tombstone_ref, erased_at, receipt_hash) "
                        "VALUES (%s, %s, CURRENT_TIMESTAMP, %s)",
                        (self.TENANT_A, "forged_" + uuid.uuid4().hex, "0" * 64),
                    )
                self.assertEqual(caught.exception.pgcode, "42501")

            # Each expected database error aborts its transaction. Roll back,
            # assign a fresh transaction ID, and retry a forged memories write.
            conn.rollback()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_current_xact_id()")
                    cur.execute(
                        "SELECT set_config('app.current_tenant', %s, true), "
                        "set_config('app.tenant_context_signature', %s, true), "
                        "set_config('app.admin_bypass_rls', 'off', true)",
                        (self.TENANT_A, "0" * 64),
                    )
                    with self.assertRaises(psycopg2.Error) as caught:
                        cur.execute(
                            "INSERT INTO memories (id, tenant_id, content, content_plain, "
                            "category, confidence, created_at, last_accessed_at, "
                            "access_count, token_cost, feedback_multiplier) "
                            "VALUES ('rt_forged', %s, 'x', 'x', 'fact', 0.9, %s, %s, 0, 1, 1.0);",
                            (self.TENANT_A, time.time(), time.time()),
                        )
                    self.assertEqual(caught.exception.pgcode, "42501")
            finally:
                conn.rollback()
        finally:
            conn.close()

    def test_signed_tenant_context_cannot_be_retargeted(self):
        """Changing tenant GUC after signing invalidates the assertion."""
        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                _set_signed_tenant_context(cur, self.TENANT_A)
                cur.execute(
                    "SELECT set_config('app.current_tenant', %s, true)",
                    (self.TENANT_B,),
                )
                cur.execute("SELECT id FROM memories;")
                self.assertEqual(cur.fetchall(), [])
            conn.rollback()
        finally:
            conn.close()

    def test_signed_tenant_context_cannot_be_replayed_on_another_backend(self):
        """A captured assertion is bound to its originating PostgreSQL backend."""
        original = psycopg2.connect(self.app_url)
        replay = psycopg2.connect(self.app_url)
        try:
            with original.cursor() as cur:
                _set_signed_tenant_context(cur, self.TENANT_A)
                cur.execute(
                    "SELECT current_setting('app.current_tenant'), "
                    "current_setting('app.tenant_context_signature')"
                )
                tenant, signature = cur.fetchone()
            with replay.cursor() as cur:
                cur.execute("SELECT pg_current_xact_id()")
                cur.execute(
                    "SELECT set_config('app.current_tenant', %s, true), "
                    "set_config('app.tenant_context_signature', %s, true), "
                    "set_config('app.admin_bypass_rls', 'off', true)",
                    (tenant, signature),
                )
                cur.execute("SELECT id FROM memories;")
                self.assertEqual(cur.fetchall(), [])
            replay.rollback()
        finally:
            original.rollback()
            original.close()
            replay.close()

    def test_signed_tenant_context_cannot_be_replayed_in_a_later_transaction(self):
        """A transaction-local assertion expires at commit, even on the same backend."""
        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                _set_signed_tenant_context(cur, self.TENANT_A)
                cur.execute(
                    "SELECT current_setting('app.current_tenant'), "
                    "current_setting('app.tenant_context_signature')"
                )
                tenant, signature = cur.fetchone()
            conn.commit()

            with conn.cursor() as cur:
                cur.execute("SELECT pg_current_xact_id()")
                cur.execute(
                    "SELECT set_config('app.current_tenant', %s, true), "
                    "set_config('app.tenant_context_signature', %s, true), "
                    "set_config('app.admin_bypass_rls', 'off', true)",
                    (tenant, signature),
                )
                cur.execute("SELECT id FROM memories;")
                self.assertEqual(cur.fetchall(), [])
            conn.rollback()
        finally:
            conn.close()

    def test_runtime_role_cannot_read_private_tenant_context_key(self):
        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                with self.assertRaises(psycopg2.Error) as caught:
                    cur.execute(
                        "SELECT hmac_key FROM synapse_private.tenant_context_keys"
                    )
                self.assertEqual(caught.exception.pgcode, "42501")
            conn.rollback()
        finally:
            conn.close()

    def test_runtime_store_cross_tenant_write_rejected(self):
        """A write whose row tenant does not match the session context is refused
        by the RLS WITH CHECK clause, not merely by application logic."""
        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                _set_signed_tenant_context(cur, self.TENANT_A)
                with self.assertRaises(psycopg2.Error) as ctx:
                    cur.execute(
                        "INSERT INTO memories (id, tenant_id, content, content_plain, "
                        "category, confidence, created_at, last_accessed_at, "
                        "access_count, token_cost, feedback_multiplier) "
                        "VALUES ('rt_evil', %s, 'x', 'x', 'fact', 0.9, %s, %s, 0, 1, 1.0);",
                        (self.TENANT_B, time.time(), time.time()))
                    conn.commit()
                self.assertEqual(ctx.exception.pgcode, "42501")
            conn.rollback()
        finally:
            conn.close()
        # The rejected row must not exist for anyone.
        self.assertEqual(self._raw_rows(self.TENANT_B), ["rt_b1"])


    def test_runtime_store_writes_and_deletes_stay_tenant_scoped(self):
        store = self._runtime_store()
        store.insert_memory(self._mem("rt_a3", self.TENANT_A, "new tenant A record"))
        self.assertEqual(store.count_memories(tenant_id=self.TENANT_A), 3)
        self.assertEqual(store.count_memories(tenant_id=self.TENANT_B), 1)
        store.update_access_count("rt_a3", 1, tenant_id=self.TENANT_A)
        store.update_confidence("rt_a3", 0.5, tenant_id=self.TENANT_A)
        # A scoped clear must not touch another tenant's rows.
        deleted = store.clear_memories(tenant_id=self.TENANT_A)
        self.assertEqual(deleted, 3)
        self.assertEqual(store.count_memories(tenant_id=self.TENANT_A), 0)
        self.assertEqual(store.count_memories(tenant_id=self.TENANT_B), 1)

    def test_admin_access_requires_admin_role_membership(self):
        """Unscoped access must be role-gated, not GUC-gatable.

        An ordinary unauthorized SELECT under RLS filters out rows (asserts zero rows).
        Cross-tenant INSERT or UPDATE violates the WITH CHECK policy and raises SQLSTATE 42501.
        """
        # Raw connection as runtime role (no tenant context set)
        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                # 1. Unauthorized SELECT with empty tenant context returns zero rows
                cur.execute("SET LOCAL app.current_tenant = '';")
                cur.execute(
                    "SELECT 1 FROM memories WHERE tenant_id IS NULL "
                    "OR tenant_id = 'spoofed' LIMIT 1;"
                )
                self.assertEqual(cur.fetchall(), [])

                # 2. Attempting to set admin bypass flag as runtime role does not bypass RLS
                cur.execute("SET LOCAL app.admin_bypass_rls = 'on';")
                cur.execute("SELECT id FROM memories;")
                self.assertEqual(cur.fetchall(), [])

                # 3. Cross-tenant write violates WITH CHECK and raises SQLSTATE 42501 (InsufficientPrivilege)
                with self.assertRaises(psycopg2.Error) as ctx:
                    cur.execute(
                        "INSERT INTO memories (id, tenant_id, content, content_plain, "
                        "category, confidence, created_at, last_accessed_at, "
                        "access_count, token_cost, feedback_multiplier) "
                        "VALUES ('rt_unauth', 'spoofed', 'x', 'x', 'fact', 0.9, %s, %s, 0, 1, 1.0);",
                        (time.time(), time.time())
                    )
                self.assertEqual(ctx.exception.pgcode, "42501")
        finally:
            conn.close()

    def test_unscoped_store_access_is_gated_by_authenticated_database_role(self):
        """The runtime store's internal admin-bypass GUC must not grant all-tenant access."""
        runtime = self._runtime_store()

        # The migration/admin connection may intentionally enumerate the corpus.
        self.assertEqual(self.admin.count_memories(), 3)

        # The runtime setter sets app.admin_bypass_rls='on' for an unscoped
        # call, but the verifier must still reject it because session_user is
        # synapse_app rather than the configured migration/admin login.
        self.assertEqual(runtime.count_memories(), 0)
        self.assertEqual(runtime.get_all_memories(), [])
        self.assertIsNone(runtime.get_memory_by_id("rt_a1"))
        self.assertEqual(runtime.clear_memories(), 0)

        # A subsequent tenant-scoped request remains functional and the
        # attempted unscoped clear must not have modified either tenant.
        self.assertEqual(runtime.count_memories(tenant_id=self.TENANT_A), 2)
        self.assertEqual(runtime.count_memories(tenant_id=self.TENANT_B), 1)
        self.assertEqual(self.admin.count_memories(), 3)

    def test_auth_startup_rejects_extra_search_path_on_definer_function(self):
        """A SECURITY DEFINER auth function must not accept an appended writable schema."""
        admin_conn = psycopg2.connect(self.admin_url)
        try:
            with admin_conn.cursor() as cur:
                cur.execute(
                    "ALTER FUNCTION public.synapse_auth_lookup_key(text) "
                    "SET search_path TO pg_catalog, public"
                )
            admin_conn.commit()

            with self.assertRaisesRegex(RuntimeError, "Auth schema validation failed"):
                SecurityManager(
                    connection_string=self.app_url,
                    fail_closed=True,
                    validate_schema_only=True,
                )
        finally:
            admin_conn.rollback()
            with admin_conn.cursor() as cur:
                cur.execute(
                    "ALTER FUNCTION public.synapse_auth_lookup_key(text) "
                    "SET search_path TO pg_catalog"
                )
            admin_conn.commit()
            admin_conn.close()

    def test_v19_repairs_legacy_receipt_trigger_search_path_on_postgres(self):
        """Exercise the forward migration against a real v18-style function configuration."""
        admin_conn = psycopg2.connect(self.admin_url)
        try:
            with admin_conn.cursor() as cur:
                cur.execute("SELECT current_user")
                migration_role = cur.fetchone()[0]
                cur.execute(
                    "SELECT pg_catalog.pg_get_userbyid(p.proowner), p.prosecdef "
                    "FROM pg_catalog.pg_proc p "
                    "WHERE p.oid = 'public.advance_erasure_receipt_head()'::pg_catalog.regprocedure"
                )
                before = cur.fetchone()
                self.assertIsNotNone(before)
                self.assertEqual(before[0], migration_role)
                self.assertTrue(before[1])

                # Recreate the vulnerable setting left by an installation that
                # applied the old v11 migration before v19 existed.
                cur.execute(
                    "ALTER FUNCTION public.advance_erasure_receipt_head() "
                    "SET search_path TO pg_catalog, public"
                )
                _m19_receipt_trigger_search_path_postgres(cur)

                cur.execute(
                    "SELECT pg_catalog.pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig, "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
                    "FROM pg_catalog.pg_proc p "
                    "WHERE p.oid = 'public.advance_erasure_receipt_head()'::pg_catalog.regprocedure"
                )
                after = cur.fetchone()
                self.assertEqual(after[0], migration_role)
                self.assertTrue(after[1])
                self.assertEqual(list(after[2] or []), ["search_path=pg_catalog"])
                self.assertFalse(after[3])
            admin_conn.commit()
        except Exception:
            admin_conn.rollback()
            raise
        finally:
            admin_conn.close()

    def test_runtime_startup_rejects_public_execute_on_tenant_verifier(self):
        """A SECURITY DEFINER RLS verifier must not be executable by PUBLIC."""
        admin_conn = psycopg2.connect(self.admin_url)
        try:
            with admin_conn.cursor() as cur:
                cur.execute(
                    "GRANT EXECUTE ON FUNCTION public.synapse_tenant_context_valid(text) TO PUBLIC"
                )
            admin_conn.commit()

            with self.assertRaisesRegex(RuntimeError, "PostgreSQL initialization failed"):
                PGVectorMemoryStore(
                    connection_string=self.app_url,
                    dimension=384,
                    fail_closed=True,
                    apply_schema=False,
                    encryption_provider=self.provider,
                )
        finally:
            admin_conn.rollback()
            with admin_conn.cursor() as cur:
                cur.execute(
                    "REVOKE ALL ON FUNCTION public.synapse_tenant_context_valid(text) FROM PUBLIC"
                )
            admin_conn.commit()
            admin_conn.close()

    def test_runtime_auth_role_cannot_directly_read_or_mutate_auth_tables(self):
        """Raw SQL cannot enumerate API keys, rewrite auth state, or erase audit rows."""
        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                for sql in (
                    "SELECT * FROM public.api_keys",
                    "SELECT key_hash FROM public.api_keys",
                    "INSERT INTO public.api_keys "
                    "(key_id, key_hash, name, organization_id, project_id, tenant_id, scopes, role, created_at) "
                    "VALUES ('raw_key', repeat('0', 64), 'raw', 'org_raw', 'proj_raw', 'tenant_raw', '[]', 'developer', 1)",
                    "UPDATE public.api_keys SET is_active = 0",
                    "DELETE FROM public.api_keys",
                    "TRUNCATE public.api_keys",
                    "UPDATE public.auth_audit_logs SET outcome = 'rewritten'",
                    "DELETE FROM public.auth_audit_logs",
                    "TRUNCATE public.auth_audit_logs",
                ):
                    with self.subTest(sql=sql), self.assertRaises(psycopg2.Error) as caught:
                        cur.execute(sql)
                    self.assertEqual(caught.exception.pgcode, "42501")
                    conn.rollback()

                # The audit table is SELECTable only through its signed tenant
                # policy. Without a signed context, direct SQL sees no rows.
                cur.execute("SELECT id FROM public.auth_audit_logs")
                self.assertEqual(cur.fetchall(), [])

                # Caller-controlled GUCs and a forged signature cannot turn a
                # raw SQL session into an authorized tenant or system reader.
                cur.execute(
                    "SELECT set_config('app.auth_scope', '*', true), "
                    "set_config('app.auth_scope_signature', %s, true)",
                    ("0" * 64,),
                )
                cur.execute("SELECT id FROM public.auth_audit_logs")
                self.assertEqual(cur.fetchall(), [])
                cur.execute(
                    "SELECT public.synapse_auth_append_unattributed(%s, %s, %s, %s, %s, %s)",
                    (
                        "raw_failed_" + uuid.uuid4().hex,
                        time.time(),
                        "/raw",
                        "AUTH",
                        "DENIED_INVALID_KEY",
                        "127.0.0.1",
                    ),
                )
                self.assertFalse(cur.fetchone()[0])
                with self.assertRaises(psycopg2.Error) as caught:
                    cur.execute(
                        "INSERT INTO public.auth_audit_logs "
                        "(id, timestamp, key_id, tenant_id, route, action, outcome) "
                        "VALUES (%s, %s, NULL, %s, '/raw', 'READ', 'FORGED')",
                        ("raw_audit_" + uuid.uuid4().hex, time.time(), self.TENANT_B),
                    )
                self.assertEqual(caught.exception.pgcode, "42501")
                conn.rollback()
        finally:
            conn.close()

    def test_runtime_auth_manager_uses_exact_hash_lookup_and_signed_org_scope(self):
        """The real runtime role can auth one known token without table enumeration."""
        with self.assertRaisesRegex(RuntimeError, "auth schema creation/root-key bootstrap is admin-only"):
            SecurityManager(connection_string=self.app_url, fail_closed=True)

        suffix = uuid.uuid4().hex[:12]
        org_a = "auth_org_a_" + suffix
        org_b = "auth_org_b_" + suffix
        route = "/test/auth-isolation/" + suffix
        # This test uses the legacy low-level mint helper only to seed
        # isolated auth fixtures. Production paths use durable operations.
        admin_auth = SecurityManager(
            connection_string=self.admin_url, fail_closed=False
        )
        runtime_auth = SecurityManager(
            connection_string=self.app_url,
            fail_closed=True,
            validate_schema_only=True,
        )
        key_ids = []
        try:
            # No filter must never imply a global operation; wildcard input is
            # not a tenant identifier. The trusted system path is explicit.
            with self.assertRaises(PermissionError):
                runtime_auth.list_api_keys()
            with self.assertRaises(ValueError):
                runtime_auth.list_api_keys(organization_id="*")
            with self.assertRaises(PermissionError):
                runtime_auth.get_audit_logs()
            with self.assertRaises(PermissionError):
                runtime_auth.export_audit_logs()
            with self.assertRaises(PermissionError):
                runtime_auth.prune_audit_logs(older_than_seconds=0)
            self.assertIsInstance(admin_auth.list_api_keys(system_scope=True), list)

            token_a, record_a = admin_auth.generate_api_key(
                name="runtime-auth-a",
                organization_id=org_a,
                project_id="auth_project_a",
                tenant_id=self.TENANT_A,
                scopes=["memories:read"],
                role="developer",
            )
            token_b, record_b = admin_auth.generate_api_key(
                name="runtime-auth-b",
                organization_id=org_b,
                project_id="auth_project_b",
                tenant_id=self.TENANT_B,
                scopes=["memories:read"],
                role="developer",
            )
            key_ids = [record_a.key_id, record_b.key_id]

            # Granular scopes must be accepted by the PostgreSQL SECURITY
            # DEFINER create-key function as well as Python's scope allowlist.
            granular_scopes = [
                "auth:keys:list",
                "auth:keys:create",
                "auth:keys:revoke",
                "auth:keys:rotate",
                "security:audit:read",
                "security:audit:export",
                "security:audit:prune",
            ]
            granular_token, granular_record = admin_auth.generate_api_key(
                name="runtime-auth-granular-scopes",
                organization_id=org_a,
                project_id="auth_project_a",
                tenant_id=self.TENANT_A,
                scopes=granular_scopes,
                role="organization_admin",
            )
            key_ids.append(granular_record.key_id)
            for required_scope in granular_scopes:
                with self.subTest(granular_scope=required_scope):
                    valid, authenticated, reason = runtime_auth.validate_api_key(
                        granular_token,
                        required_scope=required_scope,
                        requested_tenant_id=self.TENANT_A,
                        route=route + "/granular",
                    )
                    self.assertTrue(valid, reason)
                    self.assertEqual(authenticated.key_id, granular_record.key_id)

            # Unsigned SECURITY DEFINER functions are not generic table proxies.
            raw = psycopg2.connect(self.app_url)
            try:
                with raw.cursor() as cur:
                    # A valid tenant-bound context must not be able to persist
                    # platform-managed granular scopes through the DB function.
                    runtime_auth._set_auth_context(cur, org_a)
                    cur.execute(
                        "SELECT public.synapse_auth_create_key("
                        "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (
                            "key_forbidden_granular_" + suffix,
                            "f" * 64,
                            "forbidden granular scope",
                            org_a,
                            "auth_project_a",
                            self.TENANT_A,
                            '["auth:keys:list"]',
                            "developer",
                            None,
                            time.time(),
                            None,
                        ),
                    )
                    self.assertFalse(cur.fetchone()[0])

                    # Restore an invalid context for the unsigned-function
                    # denial assertion below.
                    cur.execute(
                        "SELECT set_config('app.auth_scope', '*', true), "
                        "set_config('app.auth_scope_signature', %s, true)",
                        ("0" * 64,),
                    )
                    cur.execute("SELECT * FROM public.synapse_auth_list_keys(NULL)")
                    self.assertEqual(cur.fetchall(), [])
                    cur.execute(
                        "SELECT public.synapse_auth_revoke_key(%s)",
                        (record_a.key_id,),
                    )
                    self.assertFalse(cur.fetchone()[0])
                    cur.execute(
                        "SELECT public.synapse_auth_prune_audit_logs(NULL, %s)",
                        (time.time(),),
                    )
                    self.assertEqual(cur.fetchone()[0], 0)

                    # A valid tenant-A signature still cannot write tenant-B audit data.
                    runtime_auth._set_auth_context(cur, self.TENANT_A)
                    with self.assertRaises(psycopg2.Error) as caught:
                        cur.execute(
                            "INSERT INTO public.auth_audit_logs "
                            "(id, timestamp, key_id, tenant_id, route, action, outcome) "
                            "VALUES (%s, %s, NULL, %s, '/cross-tenant', 'WRITE', 'FORGED')",
                            ("cross_tenant_audit_" + uuid.uuid4().hex, time.time(), self.TENANT_B),
                        )
                    self.assertEqual(caught.exception.pgcode, "42501")
                raw.rollback()
            finally:
                raw.close()

            invalid_allowed, _, invalid_reason = runtime_auth.validate_api_key(
                "invalid-token-for-auth-isolation", route=route
            )
            self.assertFalse(invalid_allowed, invalid_reason)

            allowed_a, authenticated_a, reason_a = runtime_auth.validate_api_key(
                token_a, requested_tenant_id=self.TENANT_A, route=route
            )
            allowed_b, authenticated_b, reason_b = runtime_auth.validate_api_key(
                token_b, requested_tenant_id=self.TENANT_B, route=route
            )
            self.assertTrue(allowed_a, reason_a)
            self.assertTrue(allowed_b, reason_b)
            self.assertEqual(authenticated_a.key_id, record_a.key_id)
            self.assertEqual(authenticated_b.key_id, record_b.key_id)

            # Scoped management queries return only rows from the signed org.
            listed_a = runtime_auth.list_api_keys(organization_id=org_a)
            self.assertEqual(
                {row["key_id"] for row in listed_a},
                {record_a.key_id, granular_record.key_id},
            )
            self.assertFalse(any("key_hash" in row for row in listed_a))

            # Fail-closed runtime instances must use durable, idempotent
            # lifecycle operations; the legacy one-shot helper is disabled.
            with self.assertRaisesRegex(RuntimeError, "use revoke_api_key_operation"):
                runtime_auth.revoke_api_key(record_b.key_id, organization_id=org_a)

            # A signed scope for org A cannot revoke org B's key, even when its
            # identifier is known. The attempted operation is durably recorded
            # in org A without changing the target key.
            with self.assertRaises(PermissionError):
                runtime_auth.revoke_api_key_operation(
                    key_id=record_b.key_id, organization_id=org_a, tenant_id=self.TENANT_A,
                    actor_key_id=record_a.key_id,
                    idempotency_key="runtime-revoke-cross-org-" + suffix,
                    route=route + "/revoke",
                )
            still_active = runtime_auth.validate_api_key(
                token_b, requested_tenant_id=self.TENANT_B, route=route
            )[0]
            self.assertTrue(still_active)

            revoked = runtime_auth.revoke_api_key_operation(
                key_id=record_b.key_id, organization_id=org_b, tenant_id=self.TENANT_B,
                actor_key_id=record_b.key_id,
                idempotency_key="runtime-revoke-org-b-" + suffix,
                route=route + "/revoke",
            )
            self.assertEqual(revoked["status"], "REVOKED")
            replayed = runtime_auth.revoke_api_key_operation(
                key_id=record_b.key_id, organization_id=org_b, tenant_id=self.TENANT_B,
                actor_key_id=record_b.key_id,
                idempotency_key="runtime-revoke-org-b-" + suffix,
                route=route + "/revoke",
            )
            self.assertEqual(replayed["status"], "REVOKED")
            self.assertTrue(replayed.get("replayed", False))

            # A distinct operation against the already-revoked key records
            # ALREADY_REVOKED without changing its state.
            repeated = runtime_auth.revoke_api_key_operation(
                key_id=record_b.key_id, organization_id=org_b, tenant_id=self.TENANT_B,
                actor_key_id=record_b.key_id,
                idempotency_key="runtime-revoke-org-b-again-" + suffix,
                route=route + "/revoke",
            )
            self.assertEqual(repeated["status"], "ALREADY_REVOKED")
            allowed_after_revoke, _, reason_after_revoke = runtime_auth.validate_api_key(
                token_b, requested_tenant_id=self.TENANT_B, route=route
            )
            self.assertFalse(allowed_after_revoke, reason_after_revoke)

            # Audit append/read/export is tenant-scoped; retention through the
            # SECURITY DEFINER function cannot delete a different tenant's rows.
            self.assertTrue(runtime_auth.log_audit_action(
                actor_key_id=record_a.key_id,
                tenant_id=self.TENANT_A,
                action="AUTH_ISOLATION_TEST_A",
                resource="tests",
                route=route,
                force_flush=True,
            ))
            self.assertTrue(runtime_auth.log_audit_action(
                actor_key_id=record_b.key_id,
                tenant_id=self.TENANT_B,
                action="AUTH_ISOLATION_TEST_B",
                resource="tests",
                route=route,
                force_flush=True,
            ))
            self.assertTrue(runtime_auth.log_audit_action(
                actor_key_id=None,
                tenant_id="*",
                action="AUTH_ISOLATION_TEST_SYSTEM",
                resource="tests",
                route=route + "/system",
                force_flush=True,
            ))
            system_logs = runtime_auth.get_audit_logs(
                limit=1000, system_scope=True
            )
            self.assertTrue(any(
                row["route"] == route + "/system"
                and row["tenant_id"] == "*"
                for row in system_logs
            ))
            logs_a = runtime_auth.get_audit_logs(limit=1000, tenant_id=self.TENANT_A)
            logs_b = runtime_auth.get_audit_logs(limit=1000, tenant_id=self.TENANT_B)
            self.assertTrue(any(row["route"] == route for row in logs_a))
            self.assertTrue(any(row["route"] == route for row in logs_b))
            exported = runtime_auth.export_audit_logs(tenant_id=self.TENANT_A, limit=1000)
            self.assertTrue(exported)
            self.assertTrue(all(row["tenant_id"] == self.TENANT_A for row in exported))

            deleted_a = runtime_auth.prune_audit_logs(
                older_than_seconds=0, tenant_id=self.TENANT_A,
                actor_key_id=record_a.key_id, route=route + "/prune",
            )
            self.assertGreaterEqual(deleted_a, 1)
            remaining_a = runtime_auth.get_audit_logs(limit=1000, tenant_id=self.TENANT_A)
            remaining_b = runtime_auth.get_audit_logs(limit=1000, tenant_id=self.TENANT_B)
            self.assertFalse(any(row["route"] == route for row in remaining_a))
            self.assertTrue(any(row["route"] == route for row in remaining_b))
            self.assertTrue(any(
                row["action"] == "AUDIT_RETENTION_PRUNE"
                and row["route"] == route + "/prune"
                for row in remaining_a
            ))
        finally:
            try:
                runtime_auth.close()
            except Exception:
                pass
            cleanup = psycopg2.connect(self.admin_url)
            try:
                with cleanup.cursor() as cur:
                    cur.execute(
                        "DELETE FROM public.auth_audit_logs WHERE route = %s",
                        (route,),
                    )
                    if key_ids:
                        cur.execute(
                            "DELETE FROM public.api_keys WHERE key_id = ANY(%s)",
                            (key_ids,),
                        )
                cleanup.commit()
            finally:
                cleanup.close()
            admin_auth.close()

    def test_runtime_start_refuses_to_run_without_provisioned_schema(self):
        """apply_schema=False with a missing schema must fail closed rather than
        silently degrading to the in-memory cache (which would fake write
        success and lose data on restart)."""
        admin_conn = psycopg2.connect(self.admin_url)
        try:
            admin_conn.autocommit = True
            with admin_conn.cursor() as cur:
                cur.execute("ALTER TABLE memories RENAME TO memories_hidden;")
                cur.execute("SELECT pg_catalog.to_regclass('public.memories')")
                self.assertIsNone(cur.fetchone()[0])
            try:
                with self.assertRaisesRegex(
                    RuntimeError,
                    "PostgreSQL initialization failed; inspect sanitized server logs",
                ):
                    PGVectorMemoryStore(
                        connection_string=self.app_url, dimension=384,
                        fail_closed=True, apply_schema=False,
                        encryption_provider=self.provider)
            finally:
                with admin_conn.cursor() as cur:
                    cur.execute("ALTER TABLE memories_hidden RENAME TO memories;")
        finally:
            admin_conn.close()
        # The renamed table is back and readable again.
        self.assertEqual(self._raw_rows(self.TENANT_A), ["rt_a1", "rt_a2"])


    def test_all_tenant_tables_use_the_signed_context_policy(self):
        expected = {
            "memories": "tenant_isolation_policy",
            "agent_runs": "agent_runs_tenant_policy",
            "agent_run_events": "agent_run_events_tenant_policy",
            "erasure_receipt_heads": "erasure_receipt_heads_tenant_policy",
            "erasure_receipts": "erasure_receipts_tenant_policy",
            "subject_erasure_tombstones": "subject_erasure_tombstones_tenant_policy",
            "subject_ref_key_bindings": "subject_ref_key_bindings_tenant_policy",
        }
        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT tablename, policyname, qual, with_check "
                    "FROM pg_policies WHERE schemaname = 'public' "
                    "AND tablename = ANY(%s)",
                    (list(expected),),
                )
                rows = cur.fetchall()
                cur.execute(
                    "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
                    "FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relname = ANY(%s)",
                    (list(expected),),
                )
                rls_rows = cur.fetchall()
            rls = {row[0]: (row[1], row[2]) for row in rls_rows}
            self.assertEqual(set(rls), set(expected))
            for table, (enabled, forced) in rls.items():
                self.assertTrue(enabled, f"{table} must ENABLE ROW LEVEL SECURITY")
                self.assertTrue(forced, f"{table} must FORCE ROW LEVEL SECURITY")
            policies = {row[0]: row[1:] for row in rows}
            self.assertEqual(set(policies), set(expected))
            for table, policy_name in expected.items():
                actual_name, using, with_check = policies[table]
                self.assertEqual(actual_name, policy_name)
                for predicate in (using, with_check):
                    self.assertIn("synapse_tenant_context_valid", predicate or "")
                    self.assertNotIn("current_setting", predicate or "")
        finally:
            conn.close()

    def test_runtime_role_cannot_forge_subject_ref_key_binding_rows(self):
        """The key-binding table rejects an unsigned tenant context at SQL level."""
        conn = psycopg2.connect(self.app_url)
        tenant = self.TENANT_A
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_current_xact_id()")
                cur.execute(
                    "SELECT set_config('app.current_tenant', %s, true), "
                    "set_config('app.tenant_context_signature', %s, true), "
                    "set_config('app.admin_bypass_rls', 'off', true)",
                    (tenant, "0" * 64),
                )
                cur.execute("SELECT tenant_id FROM public.subject_ref_key_bindings")
                self.assertEqual(cur.fetchall(), [])
                with self.assertRaises(psycopg2.Error) as caught:
                    cur.execute(
                        "INSERT INTO public.subject_ref_key_bindings "
                        "(tenant_id, key_version, key_fingerprint) "
                        "VALUES (%s, %s, %s)",
                        (tenant, "forged_" + uuid.uuid4().hex[:12], "kf1:" + "a" * 64),
                    )
                self.assertEqual(caught.exception.pgcode, "42501")
            conn.rollback()
        finally:
            conn.close()

    def test_runtime_role_subject_ref_key_bindings_are_tenant_scoped_and_append_only(self):
        key_version = "ci_" + uuid.uuid4().hex[:20]
        fingerprint = "kf1:" + ("a" * 64)

        # Seed through the migration/admin connection with an explicit signed
        # tenant assertion. The application role must never see the other row.
        conn = self.admin._get_connection()
        try:
            with conn.cursor() as cur:
                for tenant in (self.TENANT_A, self.TENANT_B):
                    self.admin._set_tenant_context(cur, tenant)
                    cur.execute(
                        "INSERT INTO subject_ref_key_bindings "
                        "(tenant_id, key_version, key_fingerprint) VALUES (%s, %s, %s)",
                        (tenant, key_version, fingerprint),
                    )
                    conn.commit()
        finally:
            self.admin._return_connection(conn)

        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                # No assertion: fail closed.
                cur.execute(
                    "SELECT tenant_id FROM subject_ref_key_bindings WHERE key_version = %s",
                    (key_version,),
                )
                self.assertEqual(cur.fetchall(), [])

                _set_signed_tenant_context(cur, self.TENANT_A)
                cur.execute(
                    "SELECT tenant_id FROM subject_ref_key_bindings WHERE key_version = %s",
                    (key_version,),
                )
                self.assertEqual(cur.fetchall(), [(self.TENANT_A,)])
                cur.execute(
                    "INSERT INTO subject_ref_key_bindings "
                    "(tenant_id, key_version, key_fingerprint) VALUES (%s, %s, %s)",
                    (self.TENANT_A, key_version + "_allowed", fingerprint),
                )
                conn.commit()

                # Re-establish transaction-local signed context after commit.
                _set_signed_tenant_context(cur, self.TENANT_A)
                with self.assertRaises(psycopg2.Error) as denied_insert:
                    cur.execute(
                        "INSERT INTO subject_ref_key_bindings "
                        "(tenant_id, key_version, key_fingerprint) VALUES (%s, %s, %s)",
                        (self.TENANT_B, key_version + "_x", fingerprint),
                    )
                self.assertEqual(denied_insert.exception.pgcode, "42501")
            conn.rollback()

            with conn.cursor() as cur:
                _set_signed_tenant_context(cur, self.TENANT_A)
                with self.assertRaises(psycopg2.Error) as denied_update:
                    cur.execute(
                        "UPDATE subject_ref_key_bindings SET key_fingerprint = %s "
                        "WHERE tenant_id = %s AND key_version = %s",
                        ("kf1:" + ("b" * 64), self.TENANT_A, key_version),
                    )
                self.assertEqual(denied_update.exception.pgcode, "42501")
            conn.rollback()

            with conn.cursor() as cur:
                _set_signed_tenant_context(cur, self.TENANT_A)
                with self.assertRaises(psycopg2.Error) as denied_delete:
                    cur.execute(
                        "DELETE FROM subject_ref_key_bindings "
                        "WHERE tenant_id = %s AND key_version = %s",
                        (self.TENANT_A, key_version),
                    )
                self.assertEqual(denied_delete.exception.pgcode, "42501")
            conn.rollback()
        finally:
            conn.close()

    def test_runtime_role_trace_reads_fail_closed_on_corrupt_metadata(self):
        """The least-privilege runtime role must not expose corrupt trace metadata."""
        tenant = self.TENANT_A
        run_id = "trace_metadata_" + uuid.uuid4().hex
        runtime_store = self._runtime_store()
        admin_traces = RunTraceStore(runtime_store)
        timestamp = datetime.now(timezone.utc).isoformat()
        admin_traces.create_run(tenant, run_id)
        admin_traces.append_event(
            tenant,
            run_id,
            {
                "schema_version": 1,
                "event_id": "start_" + uuid.uuid4().hex,
                "run_id": run_id,
                "event_type": "run.started",
                "timestamp": timestamp,
                "run_status": "running",
            },
        )
        admin_traces.append_event(
            tenant,
            run_id,
            {
                "schema_version": 1,
                "event_id": "retrieval_" + uuid.uuid4().hex,
                "run_id": run_id,
                "event_type": "memory.retrieval",
                "timestamp": timestamp,
                "run_status": "running",
                "retrieval_id": "retrieval_" + uuid.uuid4().hex,
                "memory_evidence": [],
            },
        )

        conn = self.admin._get_connection()
        try:
            with conn.cursor() as cur:
                self.admin._set_tenant_context(cur, tenant)
                # Simulate a legacy row written before schema v24. The live
                # trigger normally rejects this metadata at INSERT/UPDATE time.
                cur.execute(
                    "ALTER TABLE public.agent_run_events "
                    "DISABLE TRIGGER trg_agent_run_event_metadata_guard"
                )
                try:
                    cur.execute(
                        "UPDATE agent_run_events SET metadata_json = %s "
                        "WHERE tenant_id = %s AND run_id = %s AND event_type = 'memory.retrieval'",
                        (
                            '{"retrieval_id":"retrieval-corrupt","memory_evidence":[],'
                            '"prompt":"PRIVATE_TRACE_PAYLOAD_MUST_NOT_ESCAPE"}',
                            tenant,
                            run_id,
                        ),
                    )
                    self.assertEqual(cur.rowcount, 1)
                finally:
                    cur.execute(
                        "ALTER TABLE public.agent_run_events "
                        "ENABLE TRIGGER trg_agent_run_event_metadata_guard"
                    )
            conn.commit()
        finally:
            self.admin._return_connection(conn)

        runtime = self._runtime_store()
        try:
            with self.assertRaises(RunTraceError) as caught:
                RunTraceStore(runtime).list_events(tenant, run_id)
            self.assertNotIn("PRIVATE_TRACE_PAYLOAD_MUST_NOT_ESCAPE", str(caught.exception))
        finally:
            # PGVectorMemoryStore has no public close() API; all checked-out
            # connections are returned by RunTraceStore before this point.
            admin_traces.delete_run(tenant, run_id)

    def test_runtime_role_cannot_directly_delete_trace_rows_but_guarded_api_can(self):
        """Parent DELETE/cascade is available only through the signed-tenant function."""
        tenant = self.TENANT_A
        run_id = "trace_delete_boundary_" + uuid.uuid4().hex
        runtime_store = self._runtime_store()
        traces = RunTraceStore(runtime_store)
        timestamp = datetime.now(timezone.utc).isoformat()
        traces.create_run(tenant, run_id)
        traces.append_event(
            tenant,
            run_id,
            {
                "schema_version": 1,
                "event_id": "event_" + uuid.uuid4().hex,
                "run_id": run_id,
                "event_type": "run.started",
                "timestamp": timestamp,
                "run_status": "running",
            },
        )

        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                for table in ("agent_runs", "agent_run_events"):
                    cur.execute(
                        "SELECT has_table_privilege(%s, %s, 'DELETE')",
                        (self.runtime_role, "public." + table),
                    )
                    self.assertFalse(
                        cur.fetchone()[0],
                        "runtime role must not hold direct DELETE on public." + table,
                    )
                _set_signed_tenant_context(cur, tenant)
                with self.assertRaises(psycopg2.Error) as parent_delete:
                    cur.execute(
                        "DELETE FROM agent_runs WHERE tenant_id = %s AND run_id = %s",
                        (tenant, run_id),
                    )
                self.assertEqual(parent_delete.exception.pgcode, "42501")
            conn.rollback()
            with conn.cursor() as cur:
                _set_signed_tenant_context(cur, tenant)
                with self.assertRaises(psycopg2.Error) as child_delete:
                    cur.execute(
                        "DELETE FROM agent_run_events WHERE tenant_id = %s AND run_id = %s",
                        (tenant, run_id),
                    )
                self.assertEqual(child_delete.exception.pgcode, "42501")
            conn.rollback()
        finally:
            conn.close()

        runtime = self._runtime_store()
        runtime_traces = RunTraceStore(runtime)
        self.assertTrue(runtime_traces.delete_run(tenant, run_id))
        with self.assertRaises(RunNotFoundError):
            runtime_traces.get_run(tenant, run_id)
        with self.assertRaises(RunNotFoundError):
            runtime_traces.list_events(tenant, run_id)

        # Prove the parent DELETE's FK cascade removed child events as well.
        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                _set_signed_tenant_context(cur, tenant)
                cur.execute(
                    "SELECT COUNT(*) FROM agent_run_events "
                    "WHERE tenant_id = %s AND run_id = %s",
                    (tenant, run_id),
                )
                self.assertEqual(cur.fetchone()[0], 0)
            conn.rollback()
        finally:
            conn.close()

    def test_runtime_role_trace_tables_enforce_tenant_rls(self):
        """Run/event rows remain tenant-isolated under the actual runtime DB role."""
        traces = RunTraceStore(self._runtime_store())
        run_id = "trace_rls_" + uuid.uuid4().hex
        event_id = "event_" + uuid.uuid4().hex
        timestamp = datetime.now(timezone.utc).isoformat()

        # Seed two tenants with the same run ID. Only tenant A receives an event.
        traces.create_run(self.TENANT_A, run_id)
        traces.create_run(self.TENANT_B, run_id)
        traces.append_event(
            self.TENANT_A,
            run_id,
            {
                "schema_version": 1,
                "event_id": event_id,
                "run_id": run_id,
                "event_type": "run.started",
                "timestamp": timestamp,
                "run_status": "running",
            },
        )

        conn = psycopg2.connect(self.app_url)
        try:
            with conn.cursor() as cur:
                # No tenant context must fail closed for both summaries and events.
                cur.execute("SELECT tenant_id FROM agent_runs WHERE run_id = %s;", (run_id,))
                self.assertEqual(cur.fetchall(), [])
                cur.execute("SELECT tenant_id FROM agent_run_events WHERE run_id = %s;", (run_id,))
                self.assertEqual(cur.fetchall(), [])

                _set_signed_tenant_context(cur, self.TENANT_A)
                cur.execute("SELECT tenant_id FROM agent_runs WHERE run_id = %s;", (run_id,))
                self.assertEqual(cur.fetchall(), [(self.TENANT_A,)])
                cur.execute("SELECT tenant_id FROM agent_run_events WHERE run_id = %s;", (run_id,))
                self.assertEqual(cur.fetchall(), [(self.TENANT_A,)])
            conn.rollback()

            # RLS WITH CHECK must reject a run row for B while context is A.
            with conn.cursor() as cur:
                _set_signed_tenant_context(cur, self.TENANT_A)
                with self.assertRaises(psycopg2.Error) as run_error:
                    cur.execute(
                        "INSERT INTO agent_runs "
                        "(tenant_id, run_id, schema_version, status, started_at, created_at, updated_at, event_count) "
                        "VALUES (%s, %s, 1, 'created', %s, %s, %s, 0);",
                        (self.TENANT_B, "trace_write_" + uuid.uuid4().hex,
                         time.time(), time.time(), time.time()),
                    )
                self.assertEqual(run_error.exception.pgcode, "42501")
            conn.rollback()

            # Event-table WITH CHECK is independently enforced (B's parent run exists).
            with conn.cursor() as cur:
                _set_signed_tenant_context(cur, self.TENANT_A)
                with self.assertRaises(psycopg2.Error) as event_error:
                    cur.execute(
                        "INSERT INTO agent_run_events "
                        "(tenant_id, run_id, sequence_number, event_id, schema_version, event_type, "
                        "timestamp, run_status, metadata_json, recorded_at) "
                        "VALUES (%s, %s, 1, %s, 1, 'run.started', %s, 'running', '{}', %s);",
                        (self.TENANT_B, run_id, "event_write_" + uuid.uuid4().hex,
                         time.time(), time.time()),
                    )
                self.assertEqual(event_error.exception.pgcode, "42501")
            conn.rollback()
        finally:
            conn.close()



    def test_destructive_action_audit_shares_signed_tenant_transaction(self):
        """Runtime role can audit a delete on the same signed tenant transaction."""
        runtime_store = self._runtime_store()
        runtime_auth = SecurityManager(
            connection_string=self.app_url,
            fail_closed=True,
            validate_schema_only=True,
        )
        route = "/tests/transactional-destructive-audit/" + uuid.uuid4().hex

        try:
            def write_audit(connection, deleted):
                self.assertTrue(deleted)
                self.assertTrue(runtime_auth.log_audit_action(
                    actor_key_id=None,
                    tenant_id=self.TENANT_A,
                    action="MEMORY_ROW_DELETE",
                    resource="memory",
                    status="SUCCESS",
                    route=route,
                    force_flush=True,
                    connection=connection,
                    transaction_managed=True,
                ))

            runtime_store.delete_memory(
                "rt_a1",
                tenant_id=self.TENANT_A,
                audit_callback=write_audit,
            )

            audit_conn = psycopg2.connect(self.admin_url)
            try:
                with audit_conn.cursor() as cur:
                    cur.execute(
                        "SELECT action, outcome, tenant_id FROM public.auth_audit_logs "
                        "WHERE route = %s",
                        (route,),
                    )
                    rows = cur.fetchall()
                self.assertEqual(rows, [(
                    "MEMORY_ROW_DELETE",
                    "MEMORY_ROW_DELETE:SUCCESS:memory",
                    self.TENANT_A,
                )])
            finally:
                audit_conn.close()

            # A failed audit callback rolls the database delete back.
            def fail_audit(_connection, _deleted):
                raise RuntimeError("synthetic audit persistence failure")

            with self.assertRaises(RuntimeError):
                runtime_store.delete_memory(
                    "rt_a2",
                    tenant_id=self.TENANT_A,
                    audit_callback=fail_audit,
                )
            self.assertIsNotNone(
                self.admin.get_memory_by_id("rt_a2", tenant_id=self.TENANT_A)
            )
        finally:
            for component in (runtime_store, runtime_auth):
                pool = getattr(component, "_pool", None)
                if pool is not None:
                    pool.closeall()


    def test_postgres_retract_and_clear_audit_are_atomic_for_runtime_role(self):
        """Retraction and bulk clear must roll back when their audit insert fails."""
        runtime_store = self._runtime_store()
        runtime_auth = SecurityManager(
            connection_string=self.app_url,
            fail_closed=True,
            validate_schema_only=True,
        )
        route_retract = "/tests/transactional-retract-audit/" + uuid.uuid4().hex
        route_clear = "/tests/transactional-clear-audit/" + uuid.uuid4().hex
        try:
            def write_retract_audit(connection, changed):
                self.assertTrue(changed)
                self.assertTrue(runtime_auth.log_audit_action(
                    actor_key_id=None,
                    tenant_id=self.TENANT_A,
                    action="MEMORY_RETRACT",
                    resource="memory",
                    status="SUCCESS",
                    route=route_retract,
                    force_flush=True,
                    connection=connection,
                    transaction_managed=True,
                ))

            self.assertTrue(runtime_store.retract_memory(
                "rt_a1",
                tenant_id=self.TENANT_A,
                reason="user_requested",
                audit_callback=write_retract_audit,
            ))
            self.assertIsNotNone(
                runtime_store.get_memory_by_id("rt_a1", tenant_id=self.TENANT_A)["retracted_at"]
            )

            def fail_audit(_connection, _changed):
                raise RuntimeError("synthetic PostgreSQL retraction audit failure")

            with self.assertRaises(RuntimeError):
                runtime_store.retract_memory(
                    "rt_a2",
                    tenant_id=self.TENANT_A,
                    reason="user_requested",
                    audit_callback=fail_audit,
                )
            self.assertIsNone(
                runtime_store.get_memory_by_id("rt_a2", tenant_id=self.TENANT_A)["retracted_at"]
            )

            def fail_clear_audit(_connection, _deleted_count):
                raise RuntimeError("synthetic PostgreSQL clear audit failure")

            with self.assertRaises(RuntimeError):
                runtime_store.clear_memories(
                    tenant_id=self.TENANT_A,
                    audit_callback=fail_clear_audit,
                )
            self.assertEqual(
                self._raw_rows(self.TENANT_A), ["rt_a1", "rt_a2"],
                "failed audit must roll back the complete tenant clear",
            )

            def write_clear_audit(connection, deleted_count):
                self.assertEqual(deleted_count, 2)
                self.assertTrue(runtime_auth.log_audit_action(
                    actor_key_id=None,
                    tenant_id=self.TENANT_A,
                    action="MEMORIES_CLEAR",
                    resource="memories",
                    status="MEMORY_STORE_ONLY",
                    route=route_clear,
                    force_flush=True,
                    connection=connection,
                    transaction_managed=True,
                ))

            self.assertEqual(runtime_store.clear_memories(
                tenant_id=self.TENANT_A,
                audit_callback=write_clear_audit,
            ), 2)
            self.assertEqual(self._raw_rows(self.TENANT_A), [])
            self.assertEqual(self._raw_rows(self.TENANT_B), ["rt_b1"])

            audit_conn = psycopg2.connect(self.admin_url)
            try:
                with audit_conn.cursor() as cur:
                    cur.execute(
                        "SELECT action, outcome, tenant_id FROM public.auth_audit_logs "
                        "WHERE route = ANY(%s) ORDER BY action",
                        ([route_retract, route_clear],),
                    )
                    rows = cur.fetchall()
                self.assertEqual(rows, [
                    ("MEMORIES_CLEAR", "MEMORIES_CLEAR:MEMORY_STORE_ONLY", self.TENANT_A),
                    ("MEMORY_RETRACT", "MEMORY_RETRACT:SUCCESS:memory", self.TENANT_A),
                ])
            finally:
                audit_conn.close()
        finally:
            for component in (runtime_store, runtime_auth):
                pool = getattr(component, "_pool", None)
                if pool is not None:
                    pool.closeall()

class TestSubjectErasurePostgresIntegration(unittest.TestCase):
    """Exercise erasure guarantees through the least-privilege runtime role."""

    @classmethod
    def setUpClass(cls):
        if not HAS_PSYCOPG2:
            raise unittest.SkipTest("psycopg2 not installed; skipping subject-erasure PostgreSQL tests.")
        cls.app_url = os.environ.get("SYNAPSE_APP_DATABASE_URL")
        if not cls.app_url or not cls.app_url.startswith("postgres"):
            raise unittest.SkipTest(
                "SYNAPSE_APP_DATABASE_URL is required for runtime-role erasure integration tests."
            )

    def setUp(self):
        from cryptography.fernet import Fernet
        from synapse_memory.core.encryption import FernetEncryptionProvider

        self.store = PGVectorMemoryStore(
            connection_string=self.app_url,
            dimension=384,
            encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
            auto_init=True,
            fail_closed=True,
            apply_schema=False,
        )
        from synapse_memory.compliance.erasure_receipt import ErasureReceiptSigner
        from synapse_memory.compliance.erasure_service import SubjectErasureService
        from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        self.keyring = SubjectReferenceKeyring(
            {"v1": b"postgres-subject-reference-key-32"},
            "v1",
            tombstone_key=b"postgres-stable-tombstone-key-32b",
        )
        self.signer = ErasureReceiptSigner("pg-test-key", Ed25519PrivateKey.generate())
        self.service = SubjectErasureService(self.store, self.keyring, self.signer)
        self.tenant_id = "erasure_ci_" + uuid.uuid4().hex
        self.subject_id = "synthetic_subject_" + uuid.uuid4().hex

    def tearDown(self):
        pool = getattr(self.store, "_pool", None)
        if pool is not None:
            pool.closeall()

    def _memory(self, memory_id, tenant_id, subject_ref, tombstone_ref):
        return {
            "id": memory_id,
            "tenant_id": tenant_id,
            "subject_ref": subject_ref,
            "tombstone_ref": tombstone_ref,
            "content": "synthetic PostgreSQL erasure integration fixture",
            "category": "fact",
            "confidence": 0.9,
            "created_at": time.time(),
            "last_accessed_at": time.time(),
            "access_count": 0,
            "token_cost": 10,
            "embedding": [0.1] * 384,
            "feedback_multiplier": 1.0,
        }


    def test_cross_subject_lineage_backfill_and_erasure_cleanup(self):
        tenant_id = self.tenant_id
        subject_a = self.subject_id + "_lineage_a"
        subject_b = self.subject_id + "_lineage_b"
        ref_a = self.keyring.derive(tenant_id, subject_a)
        ref_b = self.keyring.derive(tenant_id, subject_b)
        tombstone_a = self.keyring.derive_tombstone_ref(tenant_id, subject_a)
        tombstone_b = self.keyring.derive_tombstone_ref(tenant_id, subject_b)
        memory_a = "pg_lineage_a_" + uuid.uuid4().hex
        memory_b = "pg_lineage_b_" + uuid.uuid4().hex

        self.service.verify_tombstone_key_continuity(tenant_id)
        self.store.insert_memory(self._memory(memory_a, tenant_id, ref_a, tombstone_a))
        self.store.insert_memory(self._memory(memory_b, tenant_id, ref_b, tombstone_b))

        with self.assertRaises(RuntimeError):
            self.store.insert_memory({
                **self._memory(
                    "pg_lineage_rejected_" + uuid.uuid4().hex,
                    tenant_id, ref_b, tombstone_b,
                ),
                "supersedes": memory_a,
            })

        # The update API must enforce the same subject boundary.
        self.store.mark_superseded(memory_a, memory_b, tenant_id=tenant_id)
        self.assertIsNone(
            self.store.get_memory_by_id(memory_a, tenant_id=tenant_id).get("superseded_by")
        )

        # Raw SQL through the runtime role must not bypass the database trigger.
        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, tenant_id)
                with self.assertRaises(psycopg2.Error) as raised:
                    cur.execute(
                        "UPDATE memories SET supersedes = %s WHERE id = %s AND tenant_id = %s",
                        (memory_a, memory_b, tenant_id),
                    )
                self.assertEqual(getattr(raised.exception, "pgcode", None), "42501")
            conn.rollback()
        finally:
            self.store._return_connection(conn)

        # Simulate a cross-subject pointer left by a pre-v21 release, then
        # reinstall the migration guard before exercising erasure cleanup.
        admin_url = os.environ.get("DATABASE_URL")
        if not admin_url:
            self.fail("DATABASE_URL migration-role DSN is required for legacy-lineage fixture")
        from synapse_memory.core.migrations_v21 import m21_memory_lineage_guard_postgres

        admin_conn = psycopg2.connect(admin_url, connect_timeout=5)
        try:
            with admin_conn.cursor() as cur:
                self.store._set_tenant_context(cur, tenant_id)
                cur.execute(
                    "DROP TRIGGER IF EXISTS trg_synapse_memory_lineage_guard ON public.memories"
                )
                cur.execute(
                    "UPDATE public.memories SET supersedes = %s, superseded_by = %s "
                    "WHERE id = %s AND tenant_id = %s",
                    (memory_a, memory_a, memory_b, tenant_id),
                )
                m21_memory_lineage_guard_postgres(
                    cur,
                    expected_admin_role=os.environ.get(
                        "SYNAPSE_DB_ADMIN_ROLE", "synapse_admin"
                    ),
                )
            admin_conn.commit()
        except Exception:
            admin_conn.rollback()
            raise
        finally:
            admin_conn.close()

        # v21 backfill must remove the legacy cross-subject pointers before
        # the migration returns, without relying on a later subject erasure.
        legacy_survivor = self.store.get_memory_by_id(memory_b, tenant_id=tenant_id)
        self.assertIsNotNone(legacy_survivor)
        self.assertIsNone(legacy_survivor.get("supersedes"))
        self.assertIsNone(legacy_survivor.get("superseded_by"))

        # A valid same-subject lineage is still recorded in the receipt when
        # that subject is subsequently erased.
        memory_a2 = "pg_lineage_a2_" + uuid.uuid4().hex
        self.store.insert_memory({
            **self._memory(memory_a2, tenant_id, ref_a, tombstone_a),
            "supersedes": memory_a,
        })
        self.store.mark_superseded(memory_a, memory_a2, tenant_id=tenant_id)

        result = self.service.erase_subject(tenant_id, subject_a)
        self.assertEqual(result["status"], "COMPLETED")
        memory_target = next(
            target for target in result["receipt"]["payload"]["targets"]
            if target["target"] == "memory_store"
        )
        self.assertEqual(memory_target["lineage_references_removed"], 2)
        self.assertEqual(memory_target["remaining_lineage_references"], 0)
        survivor = self.store.get_memory_by_id(memory_b, tenant_id=tenant_id)
        self.assertIsNotNone(survivor)
        self.assertIsNone(survivor.get("supersedes"))
        self.assertIsNone(survivor.get("superseded_by"))

    def test_same_subject_lineage_survives_subject_reference_key_rotation(self):
        tenant_id = self.tenant_id
        old_keyring = self.keyring
        rotated_keyring = SubjectReferenceKeyring(
            {
                "v1": b"postgres-subject-reference-key-32",
                "v2": b"postgres-subject-reference-key-32-v2",
            },
            "v2",
            tombstone_key=b"postgres-stable-tombstone-key-32b",
        )
        old_ref = old_keyring.derive(tenant_id, self.subject_id)
        new_ref = rotated_keyring.derive(tenant_id, self.subject_id)
        tombstone_ref = rotated_keyring.derive_tombstone_ref(tenant_id, self.subject_id)
        self.assertEqual(
            tombstone_ref,
            old_keyring.derive_tombstone_ref(tenant_id, self.subject_id),
        )
        old_id = "pg_lineage_rotation_old_" + uuid.uuid4().hex
        new_id = "pg_lineage_rotation_new_" + uuid.uuid4().hex

        self.store.insert_memory(self._memory(old_id, tenant_id, old_ref, tombstone_ref))
        self.store.insert_memory({
            **self._memory(new_id, tenant_id, new_ref, tombstone_ref),
            "supersedes": old_id,
        })
        self.store.mark_superseded(old_id, new_id, tenant_id=tenant_id)

        old_memory = self.store.get_memory_by_id(old_id, tenant_id=tenant_id)
        new_memory = self.store.get_memory_by_id(new_id, tenant_id=tenant_id)
        self.assertEqual(old_memory.get("superseded_by"), new_id)
        self.assertEqual(new_memory.get("supersedes"), old_id)


    def test_runtime_delete_guard_blocks_orphans_and_api_delete_cleans_links(self):
        tenant_id = self.tenant_id
        memory_a = "pg_delete_lineage_a_" + uuid.uuid4().hex
        memory_b = "pg_delete_lineage_b_" + uuid.uuid4().hex
        self.store.insert_memory(self._memory(memory_a, tenant_id, None, None))
        self.store.insert_memory({
            **self._memory(memory_b, tenant_id, None, None),
            "supersedes": memory_a,
        })
        self.store.mark_superseded(memory_a, memory_b, tenant_id=tenant_id)

        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, tenant_id)
                with self.assertRaises(psycopg2.Error) as raised:
                    cur.execute(
                        "DELETE FROM public.memories WHERE id = %s AND tenant_id = %s",
                        (memory_a, tenant_id),
                    )
                self.assertEqual(getattr(raised.exception, "pgcode", None), "23503")
            conn.rollback()
        finally:
            self.store._return_connection(conn)

        self.store.delete_memory(memory_a, tenant_id=tenant_id)
        survivor = self.store.get_memory_by_id(memory_b, tenant_id=tenant_id)
        self.assertIsNotNone(survivor)
        self.assertIsNone(survivor.get("supersedes"))
        self.assertIsNone(survivor.get("superseded_by"))


    def test_subject_erasure_service_completes_through_database_capability(self):
        memory_id = "pg_authorized_erasure_" + uuid.uuid4().hex
        subject_ref = self.keyring.derive(self.tenant_id, self.subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(self.tenant_id, self.subject_id)
        self.service.verify_tombstone_key_continuity(self.tenant_id)
        self.store.insert_memory(
            self._memory(memory_id, self.tenant_id, subject_ref, tombstone_ref)
        )

        result = self.service.erase_subject(self.tenant_id, self.subject_id)

        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 0)

    def test_completed_tombstone_replay_does_not_commit_a_new_receipt(self):
        tenant_id = self.tenant_id
        subject_id = self.subject_id + "_completed_replay"
        memory_id = "pg_completed_replay_" + uuid.uuid4().hex
        subject_ref = self.keyring.derive(tenant_id, subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(tenant_id, subject_id)
        self.service.verify_tombstone_key_continuity(tenant_id)
        self.store.insert_memory(
            self._memory(memory_id, tenant_id, subject_ref, tombstone_ref)
        )
        original = self.service.erase_subject(tenant_id, subject_id)
        self.assertEqual(original["status"], "COMPLETED")

        # The next call is a read-only lookup of the durable tombstone. Make
        # COMMIT fail after the server has accepted it; replay must not depend
        # on COMMIT and must not append a misleading PARTIAL receipt.
        self.service.verify_tombstone_key_continuity = lambda _tenant_id: None
        original_open = self.service._open
        wrapped = False

        class CommitAcknowledgementLost:
            def __init__(self, connection):
                self._connection = connection

            def commit(self):
                self._connection.commit()
                raise RuntimeError("synthetic lost read-only COMMIT acknowledgement")

            def __getattr__(self, name):
                return getattr(self._connection, name)

        def open_with_ambiguous_read_only_commit(requested_tenant):
            nonlocal wrapped
            connection, cursor = original_open(requested_tenant)
            if not wrapped:
                wrapped = True
                return CommitAcknowledgementLost(connection), cursor
            return connection, cursor

        self.service._open = open_with_ambiguous_read_only_commit
        replay = self.service.erase_subject(tenant_id, subject_id)

        self.assertTrue(wrapped)
        self.assertEqual(replay["status"], "COMPLETED")
        self.assertEqual(replay["receipt_hash"], original["receipt_hash"])
        self.assertEqual(
            replay["receipt"]["payload"]["receipt_id"],
            original["receipt"]["payload"]["receipt_id"],
        )

        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, tenant_id)
                cur.execute(
                    "SELECT receipt_id, payload_sha256 FROM public.erasure_receipts "
                    "WHERE tenant_id = %s ORDER BY created_at",
                    (tenant_id,),
                )
                rows = cur.fetchall()
            conn.rollback()
        finally:
            self.store._return_connection(conn)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], original["receipt"]["payload"]["receipt_id"])
        self.assertEqual(rows[0][1], original["receipt_hash"])

    def test_runtime_role_cannot_insert_complete_attribution_with_forged_gucs(self):
        source_id = "pg_attribution_forgery_source_" + uuid.uuid4().hex
        rejected_id = "pg_attribution_forgery_rejected_" + uuid.uuid4().hex
        subject_id = "attribution_forgery_" + uuid.uuid4().hex
        subject_ref = self.keyring.derive(self.tenant_id, subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(self.tenant_id, subject_id)
        self.store.insert_memory(self._memory(source_id, self.tenant_id, None, None))
        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "SELECT set_config('app.subject_attribution_tenant', %s, true), "
                    "set_config('app.subject_attribution_subject_ref', %s, true), "
                    "set_config('app.subject_attribution_tombstone_ref', %s, true), "
                    "set_config('app.subject_attribution_signature', %s, true)",
                    (self.tenant_id, subject_ref, tombstone_ref, "0" * 64),
                )
                with self.assertRaises(Exception) as raised:
                    cur.execute(
                        "INSERT INTO public.memories "
                        "(id, tenant_id, subject_ref, tombstone_ref, content, content_plain, "
                        "category, confidence, created_at, last_accessed_at, access_count, "
                        "token_cost, embedding, feedback_multiplier) "
                        "SELECT %s, tenant_id, %s, %s, content, content_plain, category, "
                        "confidence, created_at, last_accessed_at, access_count, token_cost, "
                        "embedding, feedback_multiplier FROM public.memories WHERE id = %s",
                        (rejected_id, subject_ref, tombstone_ref, source_id),
                    )
                self.assertEqual(getattr(raised.exception, "pgcode", None), "42501")
            conn.rollback()
            self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 1)
        finally:
            conn.rollback()
            self.store._return_connection(conn)
            self.store.delete_memory(source_id, tenant_id=self.tenant_id)

    def test_database_trigger_blocks_attributed_reingestion_after_tombstone(self):
        source_id = "pg_tombstone_reingestion_source_" + uuid.uuid4().hex
        rejected_id = "pg_tombstone_reingestion_rejected_" + uuid.uuid4().hex
        subject_id = "tombstone_reingestion_" + uuid.uuid4().hex
        subject_ref = self.keyring.derive(self.tenant_id, subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(self.tenant_id, subject_id)
        self.service.verify_tombstone_key_continuity(self.tenant_id)
        self.store.insert_memory(self._memory(source_id, self.tenant_id, None, None))
        self.service.erase_subject(self.tenant_id, subject_id)

        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                self.store._set_subject_attribution_insert_context(
                    cur, self.tenant_id, subject_ref, tombstone_ref
                )
                with self.assertRaises(Exception) as raised:
                    cur.execute(
                        "INSERT INTO public.memories "
                        "(id, tenant_id, subject_ref, tombstone_ref, content, content_plain, "
                        "category, confidence, created_at, last_accessed_at, access_count, "
                        "token_cost, embedding, feedback_multiplier) "
                        "SELECT %s, tenant_id, %s, %s, content, content_plain, category, "
                        "confidence, created_at, last_accessed_at, access_count, token_cost, "
                        "embedding, feedback_multiplier FROM public.memories WHERE id = %s",
                        (rejected_id, subject_ref, tombstone_ref, source_id),
                    )
                self.assertEqual(getattr(raised.exception, "pgcode", None), "42501")
            conn.rollback()
            self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 1)
        finally:
            conn.rollback()
            self.store._return_connection(conn)
            self.store.delete_memory(source_id, tenant_id=self.tenant_id)

    def test_runtime_role_cannot_insert_half_attributed_memory_with_raw_sql(self):
        source_id = "pg_partial_attribution_source_" + uuid.uuid4().hex
        rejected_id = "pg_partial_attribution_rejected_" + uuid.uuid4().hex
        subject_ref = self.keyring.derive(self.tenant_id, "partial_attribution_" + uuid.uuid4().hex)
        self.store.insert_memory(
            self._memory(source_id, self.tenant_id, None, None)
        )
        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                with self.assertRaises(Exception) as raised:
                    cur.execute(
                        "INSERT INTO public.memories "
                        "(id, tenant_id, subject_ref, tombstone_ref, content, content_plain, "
                        "category, confidence, created_at, last_accessed_at, access_count, "
                        "token_cost, embedding, feedback_multiplier) "
                        "SELECT %s, tenant_id, %s, NULL, content, content_plain, category, "
                        "confidence, created_at, last_accessed_at, access_count, token_cost, "
                        "embedding, feedback_multiplier FROM public.memories WHERE id = %s",
                        (rejected_id, subject_ref, source_id),
                    )
                self.assertEqual(getattr(raised.exception, "pgcode", None), "42501")
            conn.rollback()
            self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 1)
        finally:
            conn.rollback()
            self.store._return_connection(conn)
            self.store.delete_memory(source_id, tenant_id=self.tenant_id)

    @unittest.skipUnless(
        os.environ.get("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION", "").strip().lower()
        in {"1", "true", "yes", "on"},
        "strict database attribution mode is not enabled for this integration database",
    )
    def test_runtime_role_raw_sql_cannot_insert_unattributed_memory_in_strict_mode(self):
        source_id = "pg_strict_attribution_source_" + uuid.uuid4().hex
        rejected_id = "pg_strict_attribution_rejected_" + uuid.uuid4().hex
        subject_id = "strict_attribution_" + uuid.uuid4().hex
        subject_ref = self.keyring.derive(self.tenant_id, subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(self.tenant_id, subject_id)
        self.service.verify_tombstone_key_continuity(self.tenant_id)
        self.store.insert_memory(
            self._memory(source_id, self.tenant_id, subject_ref, tombstone_ref)
        )
        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                with self.assertRaises(Exception) as raised:
                    cur.execute(
                        "INSERT INTO public.memories "
                        "(id, tenant_id, subject_ref, tombstone_ref, content, content_plain, "
                        "category, confidence, created_at, last_accessed_at, access_count, "
                        "token_cost, embedding, feedback_multiplier) "
                        "SELECT %s, tenant_id, NULL, NULL, content, content_plain, category, "
                        "confidence, created_at, last_accessed_at, access_count, "
                        "token_cost, embedding, feedback_multiplier "
                        "FROM public.memories WHERE id = %s",
                        (rejected_id, source_id),
                    )
                self.assertEqual(getattr(raised.exception, "pgcode", None), "42501")
            conn.rollback()
            self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 1)
        finally:
            conn.rollback()
            self.store._return_connection(conn)
            self.service.erase_subject(self.tenant_id, subject_id)

    def test_runtime_role_can_still_delete_unattributed_memory(self):
        memory_id = "pg_unattributed_delete_" + uuid.uuid4().hex
        self.store.insert_memory(
            self._memory(memory_id, self.tenant_id, None, None)
        )

        self.store.delete_memory(memory_id, tenant_id=self.tenant_id)

        self.assertIsNone(
            self.store.get_memory_by_id(memory_id, tenant_id=self.tenant_id)
        )

    def test_capability_for_one_subject_cannot_delete_another_subject(self):
        memory_a = "pg_capability_subject_a_" + uuid.uuid4().hex
        memory_b = "pg_capability_subject_b_" + uuid.uuid4().hex
        # Use explicit subject IDs so each reference and tombstone pair is stable.
        subject_id_a = "subject_a_" + uuid.uuid4().hex
        subject_id_b = "subject_b_" + uuid.uuid4().hex
        subject_a = self.keyring.derive(self.tenant_id, subject_id_a)
        subject_b = self.keyring.derive(self.tenant_id, subject_id_b)
        tombstone_a = self.keyring.derive_tombstone_ref(self.tenant_id, subject_id_a)
        tombstone_b = self.keyring.derive_tombstone_ref(self.tenant_id, subject_id_b)
        self.service.verify_tombstone_key_continuity(self.tenant_id)
        self.store.insert_memory(self._memory(memory_a, self.tenant_id, subject_a, tombstone_a))
        self.store.insert_memory(self._memory(memory_b, self.tenant_id, subject_b, tombstone_b))

        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                self.store._set_subject_erasure_delete_context(
                    cur, self.tenant_id, (subject_a,)
                )
                with self.assertRaises(Exception) as raised:
                    cur.execute(
                        "DELETE FROM public.memories WHERE id = %s AND tenant_id = %s",
                        (memory_b, self.tenant_id),
                    )
                self.assertEqual(getattr(raised.exception, "pgcode", None), "42501")
            conn.rollback()
            self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 2)
        finally:
            conn.rollback()
            self.store._return_connection(conn)
            self.service.erase_subject(self.tenant_id, subject_id_a)
            self.service.erase_subject(self.tenant_id, subject_id_b)

    def test_runtime_role_direct_delete_refuses_subject_attributed_memory(self):
        from synapse_memory.core.exceptions import SubjectErasureRequiredError

        memory_id = "pg_direct_delete_" + uuid.uuid4().hex
        subject_ref = self.keyring.derive(self.tenant_id, self.subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(self.tenant_id, self.subject_id)
        self.service.verify_tombstone_key_continuity(self.tenant_id)
        self.store.insert_memory(
            self._memory(memory_id, self.tenant_id, subject_ref, tombstone_ref)
        )
        try:
            with self.assertRaises(SubjectErasureRequiredError):
                self.store.delete_memory(memory_id, tenant_id=self.tenant_id)
            self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 1)
        finally:
            self.service.erase_subject(self.tenant_id, self.subject_id)

    def test_runtime_role_raw_sql_cannot_delete_subject_attributed_memory(self):
        memory_id = "pg_raw_delete_guard_" + uuid.uuid4().hex
        subject_ref = self.keyring.derive(self.tenant_id, self.subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(self.tenant_id, self.subject_id)
        self.service.verify_tombstone_key_continuity(self.tenant_id)
        self.store.insert_memory(
            self._memory(memory_id, self.tenant_id, subject_ref, tombstone_ref)
        )
        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "SELECT set_config('app.subject_erasure_tenant', %s, true), "
                    "set_config('app.subject_erasure_subject_refs', %s, true), "
                    "set_config('app.subject_erasure_signature', %s, true)",
                    (self.tenant_id, subject_ref, "0" * 64),
                )
                with self.assertRaises(Exception) as raised:
                    cur.execute(
                        "DELETE FROM public.memories WHERE id = %s AND tenant_id = %s",
                        (memory_id, self.tenant_id),
                    )
                self.assertEqual(getattr(raised.exception, "pgcode", None), "42501")
            conn.rollback()
            self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 1)
        finally:
            conn.rollback()
            self.store._return_connection(conn)
            self.service.erase_subject(self.tenant_id, self.subject_id)

    def test_runtime_role_cannot_strip_subject_attribution_before_delete(self):
        memory_id = "pg_attribution_mutation_guard_" + uuid.uuid4().hex
        subject_ref = self.keyring.derive(self.tenant_id, self.subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(self.tenant_id, self.subject_id)
        self.service.verify_tombstone_key_continuity(self.tenant_id)
        self.store.insert_memory(
            self._memory(memory_id, self.tenant_id, subject_ref, tombstone_ref)
        )
        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                with self.assertRaises(Exception) as raised:
                    cur.execute(
                        "UPDATE public.memories SET subject_ref = NULL, tombstone_ref = NULL "
                        "WHERE id = %s AND tenant_id = %s",
                        (memory_id, self.tenant_id),
                    )
                self.assertEqual(getattr(raised.exception, "pgcode", None), "42501")
            conn.rollback()
            self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 1)
        finally:
            conn.rollback()
            self.store._return_connection(conn)
            self.service.erase_subject(self.tenant_id, self.subject_id)

    def test_subject_erasure_capability_cannot_be_replayed_in_another_transaction(self):
        memory_id = "pg_erasure_capability_replay_" + uuid.uuid4().hex
        subject_ref = self.keyring.derive(self.tenant_id, self.subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(self.tenant_id, self.subject_id)
        self.service.verify_tombstone_key_continuity(self.tenant_id)
        self.store.insert_memory(
            self._memory(memory_id, self.tenant_id, subject_ref, tombstone_ref)
        )
        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                self.store._set_subject_erasure_delete_context(
                    cur, self.tenant_id, (subject_ref,)
                )
                cur.execute(
                    "SELECT current_setting('app.subject_erasure_tenant') AS cap_tenant, "
                    "current_setting('app.subject_erasure_subject_refs') AS cap_refs, "
                    "current_setting('app.subject_erasure_signature') AS cap_signature"
                )
                capability_row = cur.fetchone()
                old_capability = (
                    tuple(capability_row[key] for key in (
                        "cap_tenant", "cap_refs", "cap_signature"
                    ))
                    if hasattr(capability_row, "keys")
                    else tuple(capability_row)
                )
            conn.commit()

            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "SELECT set_config('app.subject_erasure_tenant', %s, true), "
                    "set_config('app.subject_erasure_subject_refs', %s, true), "
                    "set_config('app.subject_erasure_signature', %s, true)",
                    tuple(old_capability),
                )
                with self.assertRaises(Exception) as raised:
                    cur.execute(
                        "DELETE FROM public.memories WHERE id = %s AND tenant_id = %s",
                        (memory_id, self.tenant_id),
                    )
                self.assertEqual(getattr(raised.exception, "pgcode", None), "42501")
            conn.rollback()
            self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 1)
        finally:
            conn.rollback()
            self.store._return_connection(conn)
            self.service.erase_subject(self.tenant_id, self.subject_id)

    def test_runtime_role_bulk_clear_refuses_subject_attributed_memory(self):
        from synapse_memory.core.exceptions import SubjectErasureRequiredError

        memory_id = "pg_bulk_clear_guard_" + uuid.uuid4().hex
        subject_ref = self.keyring.derive(self.tenant_id, self.subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(self.tenant_id, self.subject_id)
        self.service.verify_tombstone_key_continuity(self.tenant_id)
        self.store.insert_memory(
            self._memory(memory_id, self.tenant_id, subject_ref, tombstone_ref)
        )
        try:
            with self.assertRaises(SubjectErasureRequiredError):
                self.store.clear_memories(tenant_id=self.tenant_id)
            self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 1)
        finally:
            self.service.erase_subject(self.tenant_id, self.subject_id)

    def test_trace_append_waiting_behind_erasure_cannot_restore_stale_evidence(self):
        """A runtime trace writer blocked by erasure must revalidate after commit."""
        suffix = uuid.uuid4().hex
        memory_id = "pg_erasure_memory_" + suffix
        run_id = "pg_erasure_run_" + suffix
        subject_ref = self.keyring.derive(self.tenant_id, self.subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(self.tenant_id, self.subject_id)
        traces = RunTraceStore(self.store, require_subject_attribution=True)

        self.service.verify_tombstone_key_continuity(self.tenant_id)
        self.store.insert_memory(
            self._memory(memory_id, self.tenant_id, subject_ref, tombstone_ref)
        )
        traces.create_run(self.tenant_id, run_id)
        traces.append_event(self.tenant_id, run_id, {
            "schema_version": 1,
            "event_id": "start-" + suffix,
            "run_id": run_id,
            "event_type": RunEventType.RUN_STARTED.value,
            "timestamp": time.time(),
            "run_status": RunStatus.RUNNING.value,
        })

        erasure_has_trace_lock = threading.Event()
        release_erasure = threading.Event()
        append_started = threading.Event()
        append_finished = threading.Event()
        outcomes = {}
        original_scrub = self.service._scrub_trace_evidence

        def pause_after_trace_lock(cur, locked_tenant, memory_ids, subject_refs):
            # Erasure reaches this point only after acquiring the tenant lock
            # shared with RunTraceStore write transactions.
            erasure_has_trace_lock.set()
            if not release_erasure.wait(timeout=15):
                raise RuntimeError("test_erasure_release_timeout")
            return original_scrub(cur, locked_tenant, memory_ids, subject_refs)

        self.service._scrub_trace_evidence = pause_after_trace_lock

        stale_event = {
            "schema_version": 1,
            "event_id": "stale-retrieval-" + suffix,
            "run_id": run_id,
            "event_type": RunEventType.MEMORY_RETRIEVAL.value,
            "timestamp": time.time(),
            "run_status": RunStatus.RUNNING.value,
            "retrieval_id": "retrieval-" + suffix,
            "memory_evidence": [{
                "memory_id": memory_id,
                "subject_ref": subject_ref,
                "rank": 1,
            }],
        }

        def erase_subject():
            try:
                outcomes["erasure"] = self.service.erase_subject(
                    self.tenant_id, self.subject_id
                )
            except Exception as exc:  # surfaced by assertions below
                outcomes["erasure_error"] = exc

        def append_stale_evidence():
            append_started.set()
            try:
                outcomes["append"] = traces.append_event(
                    self.tenant_id, run_id, stale_event
                )
            except Exception as exc:  # surfaced by assertions below
                outcomes["append_error"] = exc
            finally:
                append_finished.set()

        erasure_thread = threading.Thread(target=erase_subject, name="pg-erasure-race")
        append_thread = threading.Thread(
            target=append_stale_evidence, name="pg-trace-race"
        )
        erasure_thread.start()
        try:
            self.assertTrue(
                erasure_has_trace_lock.wait(timeout=10),
                "erasure did not acquire the tenant trace lock",
            )
            append_thread.start()
            self.assertTrue(append_started.wait(timeout=5))
            # The append cannot pass the advisory lock while erasure holds it.
            # Once released, its liveness query must observe the committed delete.
            self.assertFalse(
                append_finished.wait(timeout=0.5),
                "trace append completed while erasure held the tenant lock",
            )
        finally:
            release_erasure.set()
            erasure_thread.join(timeout=20)
            if append_thread.ident is not None:
                append_thread.join(timeout=20)

        self.assertFalse(erasure_thread.is_alive(), "erasure worker did not finish")
        self.assertFalse(
            append_thread.is_alive() if append_thread.ident is not None else False,
            "trace append worker did not finish",
        )
        self.assertNotIn("erasure_error", outcomes)
        self.assertEqual(outcomes["erasure"]["status"], "COMPLETED")
        self.assertIsInstance(outcomes.get("append_error"), RunConflictError)
        self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 0)
        events = traces.list_events(self.tenant_id, run_id)
        self.assertEqual(
            [event["event_type"] for event in events],
            [RunEventType.RUN_STARTED.value],
            "stale retrieval evidence must not persist after subject erasure",
        )


    def test_trace_append_committing_before_erasure_is_scrubbed_atomically(self):
        """If a trace append owns the tenant lock first, erasure must scrub it."""
        suffix = uuid.uuid4().hex
        memory_id = "pg_erasure_first_memory_" + suffix
        run_id = "pg_erasure_first_run_" + suffix
        subject_ref = self.keyring.derive(self.tenant_id, self.subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(self.tenant_id, self.subject_id)
        traces = RunTraceStore(self.store, require_subject_attribution=True)

        self.service.verify_tombstone_key_continuity(self.tenant_id)
        self.store.insert_memory(
            self._memory(memory_id, self.tenant_id, subject_ref, tombstone_ref)
        )
        traces.create_run(self.tenant_id, run_id)
        traces.append_event(self.tenant_id, run_id, {
            "schema_version": 1,
            "event_id": "start-" + suffix,
            "run_id": run_id,
            "event_type": RunEventType.RUN_STARTED.value,
            "timestamp": time.time(),
            "run_status": RunStatus.RUNNING.value,
        })

        append_has_lock = threading.Event()
        release_append = threading.Event()
        append_finished = threading.Event()
        erasure_started = threading.Event()
        erasure_finished = threading.Event()
        outcomes = {}
        original_session = traces._session

        @contextmanager
        def pause_append_after_lock(tenant_id, *, write=False):
            with original_session(tenant_id, write=write) as resources:
                if write and threading.current_thread().name == "pg-trace-first":
                    # The original session has already acquired the PostgreSQL
                    # tenant advisory lock before yielding control to append_event.
                    append_has_lock.set()
                    if not release_append.wait(timeout=15):
                        raise RuntimeError("test_append_release_timeout")
                yield resources

        traces._session = pause_append_after_lock
        retrieval_event = {
            "schema_version": 1,
            "event_id": "retrieval-" + suffix,
            "run_id": run_id,
            "event_type": RunEventType.MEMORY_RETRIEVAL.value,
            "timestamp": time.time(),
            "run_status": RunStatus.RUNNING.value,
            "retrieval_id": "retrieval-" + suffix,
            "memory_evidence": [{
                "memory_id": memory_id,
                "subject_ref": subject_ref,
                "rank": 1,
            }],
        }

        def append_evidence():
            try:
                outcomes["append"] = traces.append_event(
                    self.tenant_id, run_id, retrieval_event
                )
            except Exception as exc:  # surfaced by assertions below
                outcomes["append_error"] = exc
            finally:
                append_finished.set()

        def erase_subject():
            erasure_started.set()
            try:
                outcomes["erasure"] = self.service.erase_subject(
                    self.tenant_id, self.subject_id
                )
            except Exception as exc:  # surfaced by assertions below
                outcomes["erasure_error"] = exc
            finally:
                erasure_finished.set()

        append_thread = threading.Thread(
            target=append_evidence, name="pg-trace-first"
        )
        erasure_thread = threading.Thread(
            target=erase_subject, name="pg-erasure-second"
        )
        append_thread.start()
        try:
            self.assertTrue(
                append_has_lock.wait(timeout=10),
                "trace append did not acquire the tenant lock",
            )
            erasure_thread.start()
            self.assertTrue(erasure_started.wait(timeout=5))
            self.assertFalse(
                erasure_finished.wait(timeout=0.5),
                "erasure completed while the trace append held the tenant lock",
            )
        finally:
            release_append.set()
            append_thread.join(timeout=20)
            if erasure_thread.ident is not None:
                erasure_thread.join(timeout=20)

        self.assertFalse(append_thread.is_alive(), "trace append worker did not finish")
        self.assertFalse(
            erasure_thread.is_alive() if erasure_thread.ident is not None else False,
            "erasure worker did not finish",
        )
        self.assertNotIn("append_error", outcomes)
        self.assertNotIn("erasure_error", outcomes)
        self.assertEqual(outcomes["erasure"]["status"], "COMPLETED")
        self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 0)

        events = traces.list_events(self.tenant_id, run_id)
        retrieval_events = [
            event for event in events
            if event["event_type"] == RunEventType.MEMORY_RETRIEVAL.value
        ]
        self.assertEqual(len(retrieval_events), 1)
        self.assertEqual(
            retrieval_events[0]["memory_evidence"], [],
            "erasure must scrub evidence committed before it acquired the tenant lock",
        )

    def test_runtime_role_rejects_subject_key_bytes_reused_under_existing_version(self):
        from synapse_memory.compliance.erasure_service import ErasureOperationError, SubjectErasureService
        from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring

        self.service.verify_tombstone_key_continuity(self.tenant_id)
        subject_ref = self.keyring.derive(self.tenant_id, self.subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(self.tenant_id, self.subject_id)
        memory_id = "key_binding_" + uuid.uuid4().hex
        self.store.insert_memory(
            self._memory(memory_id, self.tenant_id, subject_ref, tombstone_ref)
        )

        replacement = SubjectReferenceKeyring(
            {"v1": b"replacement-postgres-subject-ref-key"},
            "v1",
            tombstone_key=b"postgres-stable-tombstone-key-32b",
        )
        service = SubjectErasureService(self.store, replacement, self.signer)
        with self.assertRaises(ErasureOperationError) as raised:
            service.erase_subject(self.tenant_id, self.subject_id)
        self.assertEqual(raised.exception.code, "subject_reference_key_mismatch")
        self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 1)

        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "SELECT COUNT(*) FROM erasure_receipts WHERE tenant_id = %s",
                    (self.tenant_id,),
                )
                self.assertEqual(cur.fetchone()[0], 0)
        finally:
            conn.rollback()
            self.store._return_connection(conn)

    def test_runtime_role_erasure_blocks_reingestion_and_is_tenant_scoped(self):
        from synapse_memory.compliance.erasure_receipt import verify_signed_receipt

        subject_ref = self.keyring.derive(self.tenant_id, self.subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(self.tenant_id, self.subject_id)
        other_tenant = self.tenant_id + "_other"
        other_ref = self.keyring.derive(other_tenant, self.subject_id)
        other_tombstone = self.keyring.derive_tombstone_ref(other_tenant, self.subject_id)

        erased_memory_id = "erase_" + uuid.uuid4().hex
        other_memory_id = "keep_" + uuid.uuid4().hex
        self.store.insert_memory(
            self._memory(erased_memory_id, self.tenant_id, subject_ref, tombstone_ref)
        )
        self.store.insert_memory(
            self._memory(other_memory_id, other_tenant, other_ref, other_tombstone)
        )

        result = self.service.erase_subject(self.tenant_id, self.subject_id)
        self.assertEqual(result["status"], "COMPLETED")
        verify_signed_receipt(result["receipt"], self.signer._private_key.public_key())
        self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 0)
        self.assertEqual(self.store.count_memories(tenant_id=other_tenant), 1)

        # The signed receipt insert must advance the tenant chain head through
        # the owner-controlled trigger; the runtime role may read but must not
        # directly rewrite that state.
        head_conn = self.store._get_connection()
        try:
            with head_conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "SELECT last_receipt_hash FROM erasure_receipt_heads WHERE tenant_id = %s",
                    (self.tenant_id,),
                )
                head = cur.fetchone()
                self.assertIsNotNone(head)
                self.assertEqual(head[0], result["receipt_hash"])
            head_conn.rollback()
            with head_conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                with self.assertRaises(psycopg2.Error):
                    cur.execute(
                        "UPDATE erasure_receipt_heads SET last_receipt_hash = %s WHERE tenant_id = %s",
                        ("f" * 64, self.tenant_id),
                    )
            head_conn.rollback()
        finally:
            self.store._return_connection(head_conn)

        with self.assertRaisesRegex(RuntimeError, "subject_erased"):
            self.store.insert_memory(
                self._memory("replay_" + uuid.uuid4().hex, self.tenant_id, subject_ref, tombstone_ref)
            )

        # The same external subject identifier in a different tenant has a
        # different tombstone namespace and remains writable.
        self.store.insert_memory(
            self._memory("other_" + uuid.uuid4().hex, other_tenant, other_ref, other_tombstone)
        )
        self.assertEqual(self.store.count_memories(tenant_id=other_tenant), 2)
        other_result = self.service.erase_subject(other_tenant, self.subject_id)
        self.assertEqual(other_result["status"], "COMPLETED")
        self.assertEqual(self.store.count_memories(tenant_id=other_tenant), 0)

    def test_runtime_role_key_inventory_check_shares_subject_tombstone_lock(self):
        import threading
        from synapse_memory.compliance.erasure_service import SubjectErasureService
        from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring

        # The erasure worker only retains v2. An older process still knows v1
        # and races a v1 write immediately after inventory validation begins.
        rotated_keyring = SubjectReferenceKeyring(
            {"v2": b"postgres-subject-reference-key-32-v2"},
            "v2",
            tombstone_key=b"postgres-stable-tombstone-key-32b",
        )
        current_ref = rotated_keyring.derive(self.tenant_id, self.subject_id)
        legacy_ref = self.keyring.derive(self.tenant_id, self.subject_id)
        tombstone_ref = rotated_keyring.derive_tombstone_ref(self.tenant_id, self.subject_id)
        initial_id = "key_race_initial_" + uuid.uuid4().hex
        self.store.insert_memory(
            self._memory(initial_id, self.tenant_id, current_ref, tombstone_ref)
        )

        writer = PGVectorMemoryStore(
            connection_string=self.app_url,
            dimension=384,
            encryption_provider=self.store.encryption_provider,
            auto_init=True,
            fail_closed=True,
            apply_schema=False,
        )
        service = SubjectErasureService(self.store, rotated_keyring, self.signer)
        writer_started = threading.Event()
        writer_finished = threading.Event()
        outcomes = {}
        original_validate = service._validate_subject_key_inventory

        def validate_then_race(cur, tenant_id):
            result = original_validate(cur, tenant_id)

            def old_worker_insert():
                writer_started.set()
                try:
                    writer.insert_memory(
                        self._memory(
                            "key_race_legacy_" + uuid.uuid4().hex,
                            self.tenant_id,
                            legacy_ref,
                            tombstone_ref,
                        )
                    )
                    outcomes["insert"] = "accepted"
                except Exception as exc:
                    outcomes["insert_error"] = exc
                finally:
                    writer_finished.set()

            thread = threading.Thread(target=old_worker_insert)
            outcomes["thread"] = thread
            thread.start()
            if not writer_started.wait(timeout=5):
                raise AssertionError("legacy writer did not start")
            # If the inventory scan is not protected by the subject lock, this
            # old-key write can commit between the scan and the later lock.
            if writer_finished.wait(timeout=1):
                raise AssertionError("legacy writer crossed the inventory/lock boundary")
            return result

        service._validate_subject_key_inventory = validate_then_race
        try:
            result = service.erase_subject(self.tenant_id, self.subject_id)
            thread = outcomes["thread"]
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), "legacy writer remained blocked after erasure commit")
            self.assertEqual(result["status"], "COMPLETED")
            self.assertIsInstance(outcomes.get("insert_error"), RuntimeError)
            self.assertEqual(str(outcomes["insert_error"]), "subject_erased")
            self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 0)
        finally:
            pool = getattr(writer, "_pool", None)
            if pool is not None:
                pool.closeall()

    def test_runtime_role_retrieval_includes_retained_subject_key_versions(self):
        rotated_keyring = self.keyring.__class__(
            {
                "v1": b"postgres-subject-reference-key-32",
                "v2": b"postgres-subject-reference-key-32-v2",
            },
            "v2",
            tombstone_key=b"postgres-stable-tombstone-key-32b",
        )
        refs = rotated_keyring.derive_candidates(self.tenant_id, self.subject_id)
        tombstone_ref = rotated_keyring.derive_tombstone_ref(self.tenant_id, self.subject_id)
        old_id = "old_key_" + uuid.uuid4().hex
        current_id = "current_key_" + uuid.uuid4().hex
        other_id = "other_subject_" + uuid.uuid4().hex
        other_ref = rotated_keyring.derive(self.tenant_id, self.subject_id + "_other")
        other_tombstone = rotated_keyring.derive_tombstone_ref(
            self.tenant_id, self.subject_id + "_other"
        )
        self.store.insert_memory(self._memory(old_id, self.tenant_id, refs[1], tombstone_ref))
        self.store.insert_memory(self._memory(current_id, self.tenant_id, refs[0], tombstone_ref))
        self.store.insert_memory(self._memory(other_id, self.tenant_id, other_ref, other_tombstone))

        expected = {old_id, current_id}
        dense = self.store.vector_search(
            [0.1] * 384, top_k=10, tenant_id=self.tenant_id,
            subject_ref=refs, subject_scoped=True,
        )
        lexical = self.store.lexical_search(
            "synthetic PostgreSQL erasure integration fixture", top_k=10,
            tenant_id=self.tenant_id, subject_ref=refs, subject_scoped=True,
        )
        hybrid = self.store.hybrid_search_sql(
            query="synthetic PostgreSQL erasure integration fixture",
            query_vec=[0.1] * 384, top_k=10, tenant_id=self.tenant_id,
            subject_ref=refs, subject_scoped=True,
        )
        self.assertEqual({row["id"] for row in dense}, expected)
        self.assertEqual({row["id"] for row in lexical}, expected)
        self.assertEqual({row["id"] for row in hybrid}, expected)

    def test_runtime_role_concurrent_insert_cannot_race_past_erasure(self):
        import threading

        from unittest.mock import patch

        subject_ref = self.keyring.derive(self.tenant_id, self.subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(self.tenant_id, self.subject_id)
        self.store.insert_memory(
            self._memory("race_" + uuid.uuid4().hex, self.tenant_id, subject_ref, tombstone_ref)
        )
        writer = PGVectorMemoryStore(
            connection_string=self.app_url,
            dimension=384,
            encryption_provider=self.store.encryption_provider,
            auto_init=True,
            fail_closed=True,
            apply_schema=False,
        )

        transaction_paused = threading.Event()
        release_transaction = threading.Event()
        outcomes = {}
        original_scrub = self.service._scrub_trace_evidence

        def pause_inside_erasure(cur, tenant_id, memory_ids, subject_refs):
            transaction_paused.set()
            if not release_transaction.wait(timeout=15):
                raise RuntimeError("test_transaction_release_timeout")
            return original_scrub(cur, tenant_id, memory_ids, subject_refs)

        def erase():
            try:
                with patch.object(self.service, "_scrub_trace_evidence", pause_inside_erasure):
                    outcomes["erase"] = self.service.erase_subject(self.tenant_id, self.subject_id)
            except Exception as exc:
                outcomes["erase_error"] = exc

        def insert():
            try:
                writer.insert_memory(
                    self._memory("race_replay_" + uuid.uuid4().hex, self.tenant_id, subject_ref, tombstone_ref)
                )
                outcomes["insert"] = "accepted"
            except Exception as exc:
                outcomes["insert_error"] = exc

        erasure_thread = threading.Thread(target=erase)
        insert_thread = None
        try:
            erasure_thread.start()
            self.assertTrue(transaction_paused.wait(timeout=10), "erasure did not acquire its transaction locks")
            insert_thread = threading.Thread(target=insert)
            insert_thread.start()
            time.sleep(0.2)
            release_transaction.set()
            erasure_thread.join(timeout=20)
            insert_thread.join(timeout=20)

            self.assertFalse(erasure_thread.is_alive())
            self.assertFalse(insert_thread.is_alive())
            self.assertNotIn("erase_error", outcomes)
            self.assertEqual(outcomes["erase"]["status"], "COMPLETED")
            self.assertIsInstance(outcomes.get("insert_error"), RuntimeError)
            self.assertEqual(str(outcomes["insert_error"]), "subject_erased")
            self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 0)
        finally:
            release_transaction.set()
            erasure_thread.join(timeout=2)
            if insert_thread is not None:
                insert_thread.join(timeout=2)
            pool = getattr(writer, "_pool", None)
            if pool is not None:
                pool.closeall()
