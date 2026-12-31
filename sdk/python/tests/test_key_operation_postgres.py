"""PostgreSQL runtime-role integration tests for durable API-key lifecycle operations."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import unittest
import uuid
from unittest.mock import patch

try:
    import psycopg2
    HAS_PSYCOPG2 = True
except ImportError:  # pragma: no cover - depends on optional integration environment
    psycopg2 = None
    HAS_PSYCOPG2 = False

from synapse_memory.core.auth import (
    APIKeyOperationConflict,
    APIKeyOperationRecoveryExpired,
    SecurityManager,
)
from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.pgvector_db import PGVectorMemoryStore


class TestDurableAPIKeyLifecyclePostgres(unittest.TestCase):
    """Run through the real least-privilege PostgreSQL runtime role."""

    @classmethod
    def setUpClass(cls):
        if not HAS_PSYCOPG2:
            raise unittest.SkipTest("psycopg2 is unavailable.")
        cls.admin_url = os.environ.get("DATABASE_URL")
        cls.runtime_url = os.environ.get("SYNAPSE_APP_DATABASE_URL")
        if not cls.admin_url or not cls.admin_url.startswith("postgres"):
            raise unittest.SkipTest("DATABASE_URL is required for PostgreSQL lifecycle tests.")
        if not cls.runtime_url or not cls.runtime_url.startswith("postgres"):
            raise unittest.SkipTest("SYNAPSE_APP_DATABASE_URL is required for PostgreSQL lifecycle tests.")
        try:
            key = os.environ.get("SYNAPSE_ENCRYPTION_KEY") or (
                "3pQ8Zm1vT4yW7cR2nB5kL9xJ6hG0dS8aF1uE4iO7pM2="
            )
            cls.provider = FernetEncryptionProvider(key)
        except Exception as exc:  # pragma: no cover - malformed integration configuration
            raise unittest.SkipTest(f"Fernet test key is invalid: {type(exc).__name__}")

        # Ensure schema v20 is applied with the migration/admin identity before
        # connecting with the runtime identity. The startup validator below
        # then proves that runtime cannot bypass the function boundary.
        cls.admin_store = PGVectorMemoryStore(
            connection_string=cls.admin_url,
            dimension=384,
            auto_init=True,
            fail_closed=True,
            encryption_provider=cls.provider,
        )
        if not cls.admin_store.is_connected:
            raise unittest.SkipTest("The PostgreSQL admin memory store is unavailable.")
        cls.admin_role = os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")
        cls.runtime_role = os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app")
        cls.recovery_patch = patch.dict(
            os.environ,
            {
                "SYNAPSE_API_KEY_RECOVERY_KEY": "22" * 32,
                "SYNAPSE_API_KEY_RECOVERY_KEY_ID": "pg-test-v1",
            },
        )
        cls.recovery_patch.start()
        cls.manager = SecurityManager(
            connection_string=cls.runtime_url,
            fail_closed=True,
            validate_schema_only=True,
        )

    @classmethod
    def tearDownClass(cls):
        manager = getattr(cls, "manager", None)
        if manager is not None:
            try:
                manager.close()
                if getattr(manager, "_pool", None) is not None:
                    manager._pool.closeall()
            except Exception:
                pass
        if getattr(cls, "recovery_patch", None) is not None:
            cls.recovery_patch.stop()
        store = getattr(cls, "admin_store", None)
        if store is not None and getattr(store, "_pool", None) is not None:
            try:
                store._pool.closeall()
            except Exception:
                pass

    def setUp(self):
        suffix = uuid.uuid4().hex
        self.organization_id = "org_keyops_" + suffix
        self.tenant_id = "tenant_keyops_" + suffix
        self.actor_key_id = "actor_keyops_" + suffix
        self.extra_organization_ids = set()
        self.extra_tenant_ids = set()

    def tearDown(self):
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                # FORCE RLS applies to the migration/table owner too. Test
                # maintenance must use the same signed, transaction-local
                # organization context as production function calls.
                self.manager._set_auth_context(cur, None, system_scope=True)
                for tenant_id in {self.tenant_id, *self.extra_tenant_ids}:
                    cur.execute(
                        "DELETE FROM public.auth_audit_logs WHERE tenant_id = %s",
                        (tenant_id,),
                    )
                for organization_id in {self.organization_id, *self.extra_organization_ids}:
                    cur.execute(
                        "DELETE FROM public.auth_key_operations WHERE organization_id = %s",
                        (organization_id,),
                    )
                    cur.execute(
                        "DELETE FROM public.api_keys WHERE organization_id = %s",
                        (organization_id,),
                    )
            conn.commit()
        finally:
            conn.close()

    def _create(self, idem):
        return self.manager.create_api_key_operation(
            name="postgres-lifecycle-test",
            organization_id=self.organization_id,
            project_id="project_" + self.organization_id,
            tenant_id=self.tenant_id,
            scopes=["memories:read", "memories:write"],
            role="developer",
            ttl_days=30,
            owner_id=self.actor_key_id,
            actor_key_id=self.actor_key_id,
            idempotency_key=idem,
            route="/api/auth/keys/create",
            client_ip="127.0.0.1",
        )

    def _admin_rows(self, query, args=()):
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                # Admin assertions span organization-scoped ledger/key rows and
                # tenant-scoped audit rows; use the explicit signed system path.
                self.manager._set_auth_context(cur, None, system_scope=True)
                cur.execute(query, args)
                return cur.fetchall()
        finally:
            conn.close()

    def test_operation_function_rejects_invalid_action_outcome_pair(self):
        conn = psycopg2.connect(self.runtime_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, self.organization_id)
                cur.execute(
                    "SELECT public.synapse_auth_record_key_operation("
                    "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        "op_" + uuid.uuid4().hex, self.actor_key_id,
                        self.organization_id, self.tenant_id,
                        "a" * 64, "b" * 64,
                        "API_KEY_CREATE", "REVOKED",
                        "missing-target-key", None, "{}",
                        None, None, None, None,
                        "/test/invalid-operation-state", None, time.time(),
                    ),
                )
                result = self.manager._decode_operation_json(cur.fetchone()[0])
                self.assertTrue(result.get("denied"))
            conn.rollback()
        finally:
            conn.close()
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_key_operations WHERE organization_id = %s",
                (self.organization_id,),
            )[0][0],
            0,
        )

    def test_concurrent_duplicate_create_commits_one_key_operation_and_audit(self):
        """Two PostgreSQL workers using one actor/idempotency key must converge."""
        barrier = threading.Barrier(2)

        def create_at_once():
            barrier.wait(timeout=10)
            return self._create("postgres-concurrent-create-same-idem-0001")

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(create_at_once) for _ in range(2)]
            results = [future.result(timeout=30) for future in futures]

        self.assertEqual(results[0]["operation_id"], results[1]["operation_id"])
        self.assertEqual(results[0]["api_key"], results[1]["api_key"])
        self.assertEqual({result["replayed"] for result in results}, {False, True})
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.api_keys WHERE organization_id = %s",
                (self.organization_id,),
            )[0][0],
            1,
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_key_operations "
                "WHERE organization_id = %s AND actor_key_id = %s",
                (self.organization_id, self.actor_key_id),
            )[0][0],
            1,
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs "
                "WHERE tenant_id = %s AND action = 'API_KEY_CREATE'",
                (self.tenant_id,),
            )[0][0],
            1,
        )

    def test_create_replay_and_cross_organization_idempotency_conflict(self):
        idem = "postgres-create-operation-000001"
        first = self._create(idem)
        retry = self._create(idem)
        self.assertEqual(first["operation_id"], retry["operation_id"])
        self.assertEqual(first["api_key"], retry["api_key"])
        self.assertTrue(retry["replayed"])

        row = self._admin_rows(
            "SELECT count(*) FROM public.api_keys WHERE organization_id = %s",
            (self.organization_id,),
        )[0]
        self.assertEqual(row[0], 1)
        event_count = self._admin_rows(
            "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s",
            (first["operation_id"],),
        )[0][0]
        self.assertEqual(event_count, 1)

        with self.assertRaises(APIKeyOperationConflict):
            self.manager.create_api_key_operation(
                name="postgres-lifecycle-test",
                organization_id="org_cross_scope_" + uuid.uuid4().hex,
                project_id="project_cross_scope",
                tenant_id="tenant_cross_scope",
                scopes=["memories:read", "memories:write"],
                role="developer",
                ttl_days=30,
                owner_id=self.actor_key_id,
                actor_key_id=self.actor_key_id,
                idempotency_key=idem,
                route="/api/auth/keys/create",
            )

    def test_create_replay_uses_database_clock_when_app_clock_is_ahead(self):
        idem = "postgres-create-db-clock-fast-app-0001"
        first = self._create(idem)
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, None, system_scope=True)
                cur.execute(
                    "UPDATE public.auth_key_operations "
                    "SET secret_expires_at = EXTRACT(EPOCH FROM pg_catalog.clock_timestamp()) + 3600 "
                    "WHERE operation_id = %s",
                    (first["operation_id"],),
                )
                self.assertEqual(cur.rowcount, 1)
            conn.commit()
        finally:
            conn.close()

        # A fast API replica must not destroy or suppress a still-valid
        # recovery envelope when PostgreSQL says the deadline is in the future.
        with patch("synapse_memory.core.auth.time.time", return_value=4_000_000_000.0):
            replay = self._create(idem)

        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["operation_id"], first["operation_id"])
        self.assertEqual(replay["api_key"], first["api_key"])
        self.assertEqual(
            self._admin_rows(
                "SELECT secret_ciphertext IS NOT NULL "
                "FROM public.auth_key_operations WHERE operation_id = %s",
                (first["operation_id"],),
            )[0][0],
            True,
        )

    def test_create_replay_denies_expired_secret_using_database_clock_when_app_clock_is_behind(self):
        idem = "postgres-create-db-clock-expired-app-0001"
        first = self._create(idem)
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, None, system_scope=True)
                cur.execute(
                    "UPDATE public.auth_key_operations "
                    "SET secret_expires_at = EXTRACT(EPOCH FROM pg_catalog.clock_timestamp()) - 1 "
                    "WHERE operation_id = %s",
                    (first["operation_id"],),
                )
                self.assertEqual(cur.rowcount, 1)
            conn.commit()
        finally:
            conn.close()

        # A slow API replica must not recover a credential after the
        # PostgreSQL-authoritative deadline has elapsed.
        with patch("synapse_memory.core.auth.time.time", return_value=0.0):
            with self.assertRaises(APIKeyOperationRecoveryExpired):
                self._create(idem)

        # The runtime lookup is read-only. Schema v26's signed system-scope
        # purge owns durable deletion and the matching audit event. The
        # background worker may win this race, so explicitly drain the same
        # idempotent cleanup path before asserting its terminal state.
        self.manager.purge_expired_api_key_recovery_secrets(batch_size=100)
        self.assertFalse(
            self._admin_rows(
                "SELECT secret_ciphertext IS NOT NULL "
                "FROM public.auth_key_operations WHERE operation_id = %s",
                (first["operation_id"],),
            )[0][0]
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs "
                "WHERE operation_id = %s AND outcome = 'API_KEY_CREATE:RECOVERY_EXPIRED'",
                (first["operation_id"],),
            )[0][0],
            1,
        )

    def test_create_commit_acknowledgement_loss_recovers_same_secret(self):
        original_get = self.manager._get_connection
        original_return = self.manager._return_connection
        calls = 0

        class LostCommitAcknowledgement:
            def __init__(self, connection):
                self.connection = connection
                self.raised = False

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def commit(self):
                self.connection.commit()
                if not self.raised:
                    self.raised = True
                    raise psycopg2.OperationalError(
                        "simulated lost PostgreSQL commit acknowledgement"
                    )

        def get_connection():
            nonlocal calls
            calls += 1
            connection = original_get()
            # First connection is the idempotency preflight; wrap only the
            # mutation transaction so its real COMMIT succeeds before the
            # acknowledgement is deliberately lost.
            if calls == 2:
                return LostCommitAcknowledgement(connection)
            return connection

        def return_connection(connection):
            if isinstance(connection, LostCommitAcknowledgement):
                original_return(connection.connection)
            else:
                original_return(connection)

        with patch.object(self.manager, "_get_connection", side_effect=get_connection), \
             patch.object(self.manager, "_return_connection", side_effect=return_connection):
            result = self._create("postgres-create-commit-ack-lost-000001")

        self.assertTrue(result["replayed"])
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.api_keys WHERE organization_id = %s",
                (self.organization_id,),
            )[0][0],
            1,
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_key_operations WHERE organization_id = %s",
                (self.organization_id,),
            )[0][0],
            1,
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s",
                (result["operation_id"],),
            )[0][0],
            1,
        )

    def test_recovery_keyring_replays_old_envelopes_and_uses_new_active_key(self):
        original = self._create("pg-create-recovery-keyring-old-0001")
        ring = "pg-test-v2:" + "33" * 32 + ",pg-test-v1:" + "22" * 32
        with patch.dict(os.environ, {"SYNAPSE_API_KEY_RECOVERY_KEYS": ring}):
            replay = self._create("pg-create-recovery-keyring-old-0001")
            created = self._create("pg-create-recovery-keyring-new-0001")
        self.assertEqual(original["api_key"], replay["api_key"])
        self.assertTrue(replay["replayed"])
        old_id = self._admin_rows("SELECT secret_key_id FROM public.auth_key_operations WHERE operation_id = %s", (original["operation_id"],))[0][0]
        new_id = self._admin_rows("SELECT secret_key_id FROM public.auth_key_operations WHERE operation_id = %s", (created["operation_id"],))[0][0]
        self.assertEqual(old_id, "pg-test-v1")
        self.assertEqual(new_id, "pg-test-v2")
        with patch.dict(os.environ, {"SYNAPSE_API_KEY_RECOVERY_KEYS": "pg-test-v2:" + "33" * 32}):
            with self.assertRaisesRegex(RuntimeError, "key version is unavailable"):
                self._create("pg-create-recovery-keyring-old-0001")
        self.assertEqual(self._admin_rows("SELECT count(*) FROM public.auth_key_operations WHERE organization_id = %s", (self.organization_id,))[0][0], 2)
        self.assertEqual(self._admin_rows("SELECT count(*) FROM public.api_keys WHERE organization_id = %s", (self.organization_id,))[0][0], 2)
    def test_create_retry_after_new_manager_instance_recovers_same_secret(self):
        idem = "postgres-restart-operation-000001"
        first = self._create(idem)
        restarted = SecurityManager(
            connection_string=self.runtime_url,
            fail_closed=True,
            validate_schema_only=True,
        )
        try:
            retry = restarted.create_api_key_operation(
                name="postgres-lifecycle-test",
                organization_id=self.organization_id,
                project_id="project_" + self.organization_id,
                tenant_id=self.tenant_id,
                scopes=["memories:read", "memories:write"],
                role="developer",
                ttl_days=30,
                owner_id=self.actor_key_id,
                actor_key_id=self.actor_key_id,
                idempotency_key=idem,
                route="/api/auth/keys/create",
                client_ip="127.0.0.1",
            )
            self.assertTrue(retry["replayed"])
            self.assertEqual(first["operation_id"], retry["operation_id"])
            self.assertEqual(first["api_key"], retry["api_key"])
            count = self._admin_rows(
                "SELECT count(*) FROM public.api_keys WHERE organization_id = %s",
                (self.organization_id,),
            )[0][0]
            self.assertEqual(count, 1)
        finally:
            restarted.close()
            if getattr(restarted, "_pool", None) is not None:
                restarted._pool.closeall()

    def test_create_audit_insert_failure_rolls_back_key_and_operation(self):
        suffix = uuid.uuid4().hex
        function_name = "reject_keyops_audit_" + suffix
        trigger_name = "reject_keyops_audit_trigger_" + suffix
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    CREATE FUNCTION public.{function_name}()
                    RETURNS trigger
                    LANGUAGE plpgsql
                    AS $body$
                    BEGIN
                        IF NEW.operation_id IS NOT NULL THEN
                            RAISE EXCEPTION 'injected key-operation audit failure';
                        END IF;
                        RETURN NEW;
                    END;
                    $body$
                    """
                )
                cur.execute(
                    f"""
                    CREATE TRIGGER {trigger_name}
                    BEFORE INSERT ON public.auth_audit_logs
                    FOR EACH ROW EXECUTE FUNCTION public.{function_name}()
                    """
                )
            conn.commit()
        finally:
            conn.close()

        try:
            with self.assertRaises(Exception):
                self._create("postgres-rollback-operation-" + suffix)
            key_count = self._admin_rows(
                "SELECT count(*) FROM public.api_keys WHERE organization_id = %s",
                (self.organization_id,),
            )[0][0]
            operation_count = self._admin_rows(
                "SELECT count(*) FROM public.auth_key_operations WHERE organization_id = %s",
                (self.organization_id,),
            )[0][0]
            self.assertEqual(key_count, 0)
            self.assertEqual(operation_count, 0)
        finally:
            conn = psycopg2.connect(self.admin_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        f"DROP TRIGGER IF EXISTS {trigger_name} ON public.auth_audit_logs"
                    )
                    cur.execute(
                        f"DROP FUNCTION IF EXISTS public.{function_name}()"
                    )
                conn.commit()
            finally:
                conn.close()

    def test_revoke_commit_acknowledgement_loss_recovers_original_result(self):
        created = self._create("postgres-create-before-revoke-ack-0001")
        key_id = created["result"]["key_id"]
        original_get = self.manager._get_connection
        original_return = self.manager._return_connection
        acknowledgement_lost = False

        class LostCommitAcknowledgement:
            def __init__(self, connection):
                self.connection = connection

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def commit(self):
                nonlocal acknowledgement_lost
                self.connection.commit()
                if not acknowledgement_lost:
                    acknowledgement_lost = True
                    raise psycopg2.OperationalError(
                        "simulated lost PostgreSQL revoke commit acknowledgement"
                    )

        def get_connection():
            return LostCommitAcknowledgement(original_get())

        def return_connection(connection):
            if isinstance(connection, LostCommitAcknowledgement):
                original_return(connection.connection)
            else:
                original_return(connection)

        with patch.object(self.manager, "_get_connection", side_effect=get_connection), \
             patch.object(self.manager, "_return_connection", side_effect=return_connection):
            result = self.manager.revoke_api_key_operation(
                key_id=key_id,
                organization_id=self.organization_id,
                tenant_id=self.tenant_id,
                actor_key_id=self.actor_key_id,
                idempotency_key="postgres-revoke-commit-ack-lost-0001",
                route="/api/auth/keys/revoke",
            )

        self.assertTrue(acknowledgement_lost)
        self.assertTrue(result["replayed"])
        self.assertEqual(result["status"], "REVOKED")
        key_state = self._admin_rows(
            "SELECT is_active FROM public.api_keys WHERE key_id = %s", (key_id,)
        )[0][0]
        self.assertEqual(key_state, 0)
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_key_operations "
                "WHERE actor_key_id = %s AND idempotency_hash = %s",
                (self.actor_key_id, SecurityManager._idempotency_digest(
                    "postgres-revoke-commit-ack-lost-0001"
                )),
            )[0][0],
            1,
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs "
                "WHERE action = 'API_KEY_REVOKE' AND key_id = %s", (self.actor_key_id,)
            )[0][0],
            1,
        )

    def test_concurrent_duplicate_revoke_commits_one_operation_and_audit(self):
        """Concurrent retries of one revoke must converge on one durable result."""
        created = self._create("postgres-create-before-concurrent-revoke-0001")
        key_id = created["result"]["key_id"]
        barrier = threading.Barrier(2)

        def revoke_at_once():
            barrier.wait(timeout=10)
            return self.manager.revoke_api_key_operation(
                key_id=key_id,
                organization_id=self.organization_id,
                tenant_id=self.tenant_id,
                actor_key_id=self.actor_key_id,
                idempotency_key="postgres-concurrent-revoke-same-idem-0001",
                route="/api/auth/keys/revoke",
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(revoke_at_once) for _ in range(2)]
            results = [future.result(timeout=30) for future in futures]

        self.assertEqual(results[0]["operation_id"], results[1]["operation_id"])
        self.assertEqual({result["replayed"] for result in results}, {False, True})
        self.assertEqual({result["status"] for result in results}, {"REVOKED"})
        self.assertEqual(
            self._admin_rows(
                "SELECT is_active FROM public.api_keys WHERE key_id = %s",
                (key_id,),
            )[0][0],
            0,
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_key_operations "
                "WHERE organization_id = %s AND actor_key_id = %s",
                (self.organization_id, self.actor_key_id),
            )[0][0],
            2,
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s",
                (results[0]["operation_id"],),
            )[0][0],
            1,
        )

    def test_revoke_and_audit_commit_in_one_transaction(self):
        created = self._create("postgres-create-before-revoke-0001")
        key_id = created["result"]["key_id"]
        operation = self.manager.revoke_api_key_operation(
            key_id=key_id,
            organization_id=self.organization_id,
            tenant_id=self.tenant_id,
            actor_key_id=self.actor_key_id,
            idempotency_key="postgres-revoke-operation-000001",
            route="/api/auth/keys/revoke",
        )
        retry = self.manager.revoke_api_key_operation(
            key_id=key_id,
            organization_id=self.organization_id,
            tenant_id=self.tenant_id,
            actor_key_id=self.actor_key_id,
            idempotency_key="postgres-revoke-operation-000001",
            route="/api/auth/keys/revoke",
        )
        self.assertEqual(operation["operation_id"], retry["operation_id"])
        self.assertTrue(retry["replayed"])
        state = self._admin_rows(
            "SELECT is_active FROM public.api_keys WHERE key_id = %s", (key_id,)
        )[0][0]
        self.assertEqual(state, 0)
        event_count = self._admin_rows(
            "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s",
            (operation["operation_id"],),
        )[0][0]
        self.assertEqual(event_count, 1)

    def test_rotation_prepare_commit_acknowledgement_loss_recovers_same_secret(self):
        created = self._create("postgres-create-before-rotate-ack-0001")
        old = created["result"]
        old_record = {
            "key_id": old["key_id"],
            "organization_id": self.organization_id,
            "project_id": old["project_id"],
            "tenant_id": self.tenant_id,
            "name": old["name"],
            "scopes": old["scopes"],
            "role": old["role"],
            "is_active": True,
            "expires_at": old["expires_at"],
            "owner_id": self.actor_key_id,
        }
        original_get = self.manager._get_connection
        original_return = self.manager._return_connection
        calls = 0

        class LostCommitAcknowledgement:
            def __init__(self, connection):
                self.connection = connection
                self.raised = False

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def commit(self):
                self.connection.commit()
                if not self.raised:
                    self.raised = True
                    raise psycopg2.OperationalError(
                        "simulated lost PostgreSQL rotation prepare acknowledgement"
                    )

        def get_connection():
            nonlocal calls
            calls += 1
            connection = original_get()
            # First connection is the idempotency preflight; wrap only the
            # mutation transaction whose COMMIT acknowledgement is lost.
            if calls == 2:
                return LostCommitAcknowledgement(connection)
            return connection

        def return_connection(connection):
            if isinstance(connection, LostCommitAcknowledgement):
                original_return(connection.connection)
            else:
                original_return(connection)

        with patch.object(self.manager, "_get_connection", side_effect=get_connection), \
             patch.object(self.manager, "_return_connection", side_effect=return_connection):
            pending = self.manager.rotate_api_key_operation(
                old=old_record,
                actor_key_id=self.actor_key_id,
                idempotency_key="postgres-rotate-prepare-ack-lost-0001",
                route="/api/auth/keys/rotate",
            )

        self.assertTrue(pending["replayed"])
        self.assertEqual(pending["status"], "PENDING_CONFIRMATION")
        active_states = self._admin_rows(
            "SELECT key_id, is_active FROM public.api_keys "
            "WHERE key_id IN (%s, %s)",
            (old["key_id"], pending["result"]["key_id"]),
        )
        self.assertEqual({row[0]: row[1] for row in active_states}, {
            old["key_id"]: 1, pending["result"]["key_id"]: 1,
        })
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_key_operations "
                "WHERE operation_id = %s", (pending["operation_id"],),
            )[0][0],
            1,
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s",
                (pending["operation_id"],),
            )[0][0],
            1,
        )

    def test_revoke_audit_insert_failure_rolls_back_revocation_and_operation(self):
        created = self._create("postgres-create-before-revoke-audit-failure-0001")
        key_id = created["result"]["key_id"]
        idem = "postgres-revoke-audit-failure-retry-0001"
        idem_hash = SecurityManager._idempotency_digest(idem)
        suffix = uuid.uuid4().hex
        function_name = "reject_revoke_audit_" + suffix
        trigger_name = "reject_revoke_audit_trigger_" + suffix
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    CREATE FUNCTION public.{function_name}()
                    RETURNS trigger
                    LANGUAGE plpgsql
                    AS $body$
                    BEGIN
                        IF NEW.operation_id IS NOT NULL
                           AND NEW.action = 'API_KEY_REVOKE' THEN
                            RAISE EXCEPTION 'injected revoke audit failure';
                        END IF;
                        RETURN NEW;
                    END;
                    $body$
                    """
                )
                cur.execute(
                    f"""
                    CREATE TRIGGER {trigger_name}
                    BEFORE INSERT ON public.auth_audit_logs
                    FOR EACH ROW EXECUTE FUNCTION public.{function_name}()
                    """
                )
            conn.commit()
        finally:
            conn.close()

        try:
            with self.assertRaises(psycopg2.Error):
                self.manager.revoke_api_key_operation(
                    key_id=key_id,
                    organization_id=self.organization_id,
                    tenant_id=self.tenant_id,
                    actor_key_id=self.actor_key_id,
                    idempotency_key=idem,
                    route="/api/auth/keys/revoke",
                )
            self.assertEqual(
                self._admin_rows(
                    "SELECT is_active FROM public.api_keys WHERE key_id = %s",
                    (key_id,),
                )[0][0],
                1,
            )
            self.assertEqual(
                self._admin_rows(
                    "SELECT count(*) FROM public.auth_key_operations "
                    "WHERE actor_key_id = %s AND idempotency_hash = %s",
                    (self.actor_key_id, idem_hash),
                )[0][0],
                0,
            )
        finally:
            conn = psycopg2.connect(self.admin_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        f"DROP TRIGGER IF EXISTS {trigger_name} ON public.auth_audit_logs"
                    )
                    cur.execute(f"DROP FUNCTION IF EXISTS public.{function_name}()")
                conn.commit()
            finally:
                conn.close()

        # Once audit persistence is available again, the same idempotency key
        # must be usable because the failed transaction left no partial state.
        recovered = self.manager.revoke_api_key_operation(
            key_id=key_id,
            organization_id=self.organization_id,
            tenant_id=self.tenant_id,
            actor_key_id=self.actor_key_id,
            idempotency_key=idem,
            route="/api/auth/keys/revoke",
        )
        self.assertEqual(recovered["status"], "REVOKED")
        self.assertFalse(recovered["replayed"])
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s",
                (recovered["operation_id"],),
            )[0][0],
            1,
        )

    def test_rotation_prepare_audit_insert_failure_rolls_back_replacement_and_operation(self):
        created = self._create("postgres-create-before-rotate-audit-failure-0001")
        old = dict(created["result"])
        old["is_active"] = True
        idem = "postgres-rotate-audit-failure-retry-0001"
        idem_hash = SecurityManager._idempotency_digest(idem)
        suffix = uuid.uuid4().hex
        function_name = "reject_rotate_prepare_audit_" + suffix
        trigger_name = "reject_rotate_prepare_audit_trigger_" + suffix
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    CREATE FUNCTION public.{function_name}()
                    RETURNS trigger
                    LANGUAGE plpgsql
                    AS $body$
                    BEGIN
                        IF NEW.operation_id IS NOT NULL
                           AND NEW.action = 'API_KEY_ROTATE'
                           AND NEW.outcome = 'API_KEY_ROTATE:PENDING_CONFIRMATION' THEN
                            RAISE EXCEPTION 'injected rotation prepare audit failure';
                        END IF;
                        RETURN NEW;
                    END;
                    $body$
                    """
                )
                cur.execute(
                    f"""
                    CREATE TRIGGER {trigger_name}
                    BEFORE INSERT ON public.auth_audit_logs
                    FOR EACH ROW EXECUTE FUNCTION public.{function_name}()
                    """
                )
            conn.commit()
        finally:
            conn.close()

        try:
            with self.assertRaises(psycopg2.Error):
                self.manager.rotate_api_key_operation(
                    old=old,
                    actor_key_id=self.actor_key_id,
                    idempotency_key=idem,
                    route="/api/auth/keys/rotate",
                )
            self.assertEqual(
                self._admin_rows(
                    "SELECT count(*) FROM public.api_keys WHERE organization_id = %s",
                    (self.organization_id,),
                )[0][0],
                1,
            )
            self.assertEqual(
                self._admin_rows(
                    "SELECT is_active FROM public.api_keys WHERE key_id = %s",
                    (old["key_id"],),
                )[0][0],
                1,
            )
            self.assertEqual(
                self._admin_rows(
                    "SELECT count(*) FROM public.auth_key_operations "
                    "WHERE actor_key_id = %s AND idempotency_hash = %s",
                    (self.actor_key_id, idem_hash),
                )[0][0],
                0,
            )
        finally:
            conn = psycopg2.connect(self.admin_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        f"DROP TRIGGER IF EXISTS {trigger_name} ON public.auth_audit_logs"
                    )
                    cur.execute(f"DROP FUNCTION IF EXISTS public.{function_name}()")
                conn.commit()
            finally:
                conn.close()

        recovered = self.manager.rotate_api_key_operation(
            old=old,
            actor_key_id=self.actor_key_id,
            idempotency_key=idem,
            route="/api/auth/keys/rotate",
        )
        self.assertEqual(recovered["status"], "PENDING_CONFIRMATION")
        self.assertFalse(recovered["replayed"])
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.api_keys WHERE organization_id = %s",
                (self.organization_id,),
            )[0][0],
            2,
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s",
                (recovered["operation_id"],),
            )[0][0],
            1,
        )

    def test_rotation_confirmation_audit_insert_failure_rolls_back_key_transition(self):
        created = self._create("postgres-create-before-confirm-audit-failure-0001")
        old = dict(created["result"])
        old["is_active"] = True
        pending = self.manager.rotate_api_key_operation(
            old=old,
            actor_key_id=self.actor_key_id,
            idempotency_key="postgres-rotate-before-confirm-audit-failure-0001",
            route="/api/auth/keys/rotate",
        )
        replacement_id = pending["result"]["key_id"]
        kwargs = {
            "operation_id": pending["operation_id"],
            "replacement_key_id": replacement_id,
            "replacement_key_hash": SecurityManager.hash_secret(pending["api_key"]),
            "organization_id": self.organization_id,
            "tenant_id": self.tenant_id,
            "route": "/api/auth/keys/operations/confirm",
        }
        suffix = uuid.uuid4().hex
        function_name = "reject_rotate_confirm_audit_" + suffix
        trigger_name = "reject_rotate_confirm_audit_trigger_" + suffix
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    CREATE FUNCTION public.{function_name}()
                    RETURNS trigger
                    LANGUAGE plpgsql
                    AS $body$
                    BEGIN
                        IF NEW.operation_id = '{pending["operation_id"]}'
                           AND NEW.action = 'API_KEY_ROTATE'
                           AND NEW.outcome = 'API_KEY_ROTATE:ROTATED' THEN
                            RAISE EXCEPTION 'injected rotation confirmation audit failure';
                        END IF;
                        RETURN NEW;
                    END;
                    $body$
                    """
                )
                cur.execute(
                    f"""
                    CREATE TRIGGER {trigger_name}
                    BEFORE INSERT ON public.auth_audit_logs
                    FOR EACH ROW EXECUTE FUNCTION public.{function_name}()
                    """
                )
            conn.commit()
        finally:
            conn.close()

        try:
            with self.assertRaises(psycopg2.Error):
                self.manager.confirm_api_key_rotation_operation(**kwargs)
            states = self._admin_rows(
                "SELECT key_id, is_active FROM public.api_keys WHERE key_id IN (%s, %s)",
                (old["key_id"], replacement_id),
            )
            self.assertEqual(
                {row[0]: row[1] for row in states},
                {old["key_id"]: 1, replacement_id: 1},
            )
            self.assertEqual(
                self._admin_rows(
                    "SELECT outcome FROM public.auth_key_operations WHERE operation_id = %s",
                    (pending["operation_id"],),
                )[0][0],
                "PENDING_CONFIRMATION",
            )
            self.assertEqual(
                self._admin_rows(
                    "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s",
                    (pending["operation_id"],),
                )[0][0],
                1,
            )
        finally:
            conn = psycopg2.connect(self.admin_url)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        f"DROP TRIGGER IF EXISTS {trigger_name} ON public.auth_audit_logs"
                    )
                    cur.execute(f"DROP FUNCTION IF EXISTS public.{function_name}()")
                conn.commit()
            finally:
                conn.close()

        recovered = self.manager.confirm_api_key_rotation_operation(**kwargs)
        self.assertEqual(recovered["status"], "ROTATED")
        states = self._admin_rows(
            "SELECT key_id, is_active FROM public.api_keys WHERE key_id IN (%s, %s)",
            (old["key_id"], replacement_id),
        )
        self.assertEqual(
            {row[0]: row[1] for row in states},
            {old["key_id"]: 0, replacement_id: 1},
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s",
                (pending["operation_id"],),
            )[0][0],
            2,
        )

    def test_rotation_response_construction_failure_after_commit_recovers_after_restart(self):
        created = self._create("postgres-create-before-rotate-response-failure-0001")
        old = dict(created["result"])
        old["is_active"] = True
        idem = "postgres-rotate-response-failure-restart-0001"
        original_response = self.manager._operation_response

        def fail_first_response(operation, *, replayed, include_secret):
            if operation.get("action") == "API_KEY_ROTATE" and not replayed:
                raise RuntimeError("injected rotation response construction failure")
            return original_response(
                operation, replayed=replayed, include_secret=include_secret
            )

        with patch.object(
            self.manager, "_operation_response", side_effect=fail_first_response
        ):
            with self.assertRaisesRegex(
                RuntimeError, "rotation response construction failure"
            ):
                self.manager.rotate_api_key_operation(
                    old=old,
                    actor_key_id=self.actor_key_id,
                    idempotency_key=idem,
                    route="/api/auth/keys/rotate",
                )

        # A separate manager instance models a process restart: the replacement
        # secret must be recovered from the committed encrypted envelope.
        restarted = SecurityManager(
            connection_string=self.runtime_url,
            fail_closed=True,
            validate_schema_only=True,
        )
        try:
            recovered = restarted.rotate_api_key_operation(
                old=old,
                actor_key_id=self.actor_key_id,
                idempotency_key=idem,
                route="/api/auth/keys/rotate",
            )
            self.assertTrue(recovered["replayed"])
            self.assertEqual(recovered["status"], "PENDING_CONFIRMATION")
            replacement_id = recovered["result"]["key_id"]
            stored_hash = self._admin_rows(
                "SELECT key_hash FROM public.api_keys WHERE key_id = %s",
                (replacement_id,),
            )[0][0]
            self.assertEqual(stored_hash, SecurityManager.hash_secret(recovered["api_key"]))
            self.assertEqual(
                self._admin_rows(
                    "SELECT count(*) FROM public.auth_key_operations "
                    "WHERE actor_key_id = %s AND idempotency_hash = %s",
                    (
                        self.actor_key_id,
                        SecurityManager._idempotency_digest(idem),
                    ),
                )[0][0],
                1,
            )
            self.assertEqual(
                self._admin_rows(
                    "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s",
                    (recovered["operation_id"],),
                )[0][0],
                1,
            )
        finally:
            restarted.close()
            if getattr(restarted, "_pool", None) is not None:
                restarted._pool.closeall()

    def test_rotation_requires_replacement_proof_and_commits_both_audit_events(self):
        created = self._create("postgres-create-before-rotate-0001")
        old = created["result"]
        old_record = {
            "key_id": old["key_id"],
            "organization_id": self.organization_id,
            "project_id": old["project_id"],
            "tenant_id": self.tenant_id,
            "name": old["name"],
            "scopes": old["scopes"],
            "role": old["role"],
            "is_active": True,
            "expires_at": old["expires_at"],
            "owner_id": self.actor_key_id,
        }
        pending = self.manager.rotate_api_key_operation(
            old=old_record,
            actor_key_id=self.actor_key_id,
            idempotency_key="postgres-rotate-operation-000001",
            route="/api/auth/keys/rotate",
        )
        self.assertEqual(pending["status"], "PENDING_CONFIRMATION")
        replacement_id = pending["result"]["key_id"]

        with self.assertRaises(PermissionError):
            self.manager.confirm_api_key_rotation_operation(
                operation_id=pending["operation_id"],
                replacement_key_id=replacement_id,
                replacement_key_hash="0" * 64,
                organization_id=self.organization_id,
                tenant_id=self.tenant_id,
                route="/api/auth/keys/operations/confirm",
            )

        before = self._admin_rows(
            "SELECT key_id, is_active FROM public.api_keys WHERE key_id IN (%s, %s)",
            (old["key_id"], replacement_id),
        )
        self.assertEqual({row[0]: row[1] for row in before}, {
            old["key_id"]: 1, replacement_id: 1,
        })

        kwargs = dict(
            operation_id=pending["operation_id"],
            replacement_key_id=replacement_id,
            replacement_key_hash=SecurityManager.hash_secret(pending["api_key"]),
            organization_id=self.organization_id,
            tenant_id=self.tenant_id,
            route="/api/auth/keys/operations/confirm",
        )
        confirmed = self.manager.confirm_api_key_rotation_operation(**kwargs)
        retried = self.manager.confirm_api_key_rotation_operation(**kwargs)
        self.assertEqual(confirmed["status"], "ROTATED")
        self.assertEqual(retried["status"], "ROTATED")

        after = self._admin_rows(
            "SELECT key_id, is_active FROM public.api_keys WHERE key_id IN (%s, %s)",
            (old["key_id"], replacement_id),
        )
        self.assertEqual({row[0]: row[1] for row in after}, {
            old["key_id"]: 0, replacement_id: 1,
        })
        outcomes = self._admin_rows(
            "SELECT outcome FROM public.auth_audit_logs WHERE operation_id = %s ORDER BY timestamp",
            (pending["operation_id"],),
        )
        self.assertEqual(
            [row[0] for row in outcomes],
            ["API_KEY_ROTATE:PENDING_CONFIRMATION", "API_KEY_ROTATE:ROTATED"],
        )

    def test_rotation_confirmation_commit_acknowledgement_loss_is_replayable(self):
        created = self._create("postgres-create-before-confirm-ack-0001")
        old = created["result"]
        old_record = {
            "key_id": old["key_id"],
            "organization_id": self.organization_id,
            "project_id": old["project_id"],
            "tenant_id": self.tenant_id,
            "name": old["name"],
            "scopes": old["scopes"],
            "role": old["role"],
            "is_active": True,
            "expires_at": old["expires_at"],
            "owner_id": self.actor_key_id,
        }
        pending = self.manager.rotate_api_key_operation(
            old=old_record,
            actor_key_id=self.actor_key_id,
            idempotency_key="postgres-confirm-ack-rotate-0001",
            route="/api/auth/keys/rotate",
        )
        kwargs = {
            "operation_id": pending["operation_id"],
            "replacement_key_id": pending["result"]["key_id"],
            "replacement_key_hash": SecurityManager.hash_secret(pending["api_key"]),
            "organization_id": self.organization_id,
            "tenant_id": self.tenant_id,
            "route": "/api/auth/keys/operations/confirm",
        }
        original_get = self.manager._get_connection
        original_return = self.manager._return_connection

        class LostCommitAcknowledgement:
            def __init__(self, connection):
                self.connection = connection
                self.raised = False

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def commit(self):
                self.connection.commit()
                if not self.raised:
                    self.raised = True
                    raise psycopg2.OperationalError(
                        "simulated lost PostgreSQL rotation confirmation acknowledgement"
                    )

        def get_connection():
            return LostCommitAcknowledgement(original_get())

        def return_connection(connection):
            if isinstance(connection, LostCommitAcknowledgement):
                original_return(connection.connection)
            else:
                original_return(connection)

        with patch.object(self.manager, "_get_connection", side_effect=get_connection), \
             patch.object(self.manager, "_return_connection", side_effect=return_connection):
            with self.assertRaisesRegex(
                psycopg2.OperationalError, "lost PostgreSQL rotation confirmation acknowledgement"
            ):
                self.manager.confirm_api_key_rotation_operation(**kwargs)

        retried = self.manager.confirm_api_key_rotation_operation(**kwargs)
        self.assertEqual(retried["status"], "ROTATED")
        self.assertEqual(retried["operation_id"], pending["operation_id"])
        states = self._admin_rows(
            "SELECT key_id, is_active FROM public.api_keys WHERE key_id IN (%s, %s)",
            (old["key_id"], pending["result"]["key_id"]),
        )
        self.assertEqual({row[0]: row[1] for row in states}, {
            old["key_id"]: 0, pending["result"]["key_id"]: 1,
        })
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s",
                (pending["operation_id"],),
            )[0][0],
            2,
        )

    def test_rotation_confirmation_uses_database_clock_when_app_clock_is_behind(self):
        created = self._create("postgres-create-before-clock-skew-confirm-0001")
        old = created["result"]
        old_record = {
            "key_id": old["key_id"],
            "organization_id": self.organization_id,
            "project_id": old["project_id"],
            "tenant_id": self.tenant_id,
            "name": old["name"],
            "scopes": old["scopes"],
            "role": old["role"],
            "is_active": True,
            "expires_at": old["expires_at"],
            "owner_id": self.actor_key_id,
        }
        pending = self.manager.rotate_api_key_operation(
            old=old_record,
            actor_key_id=self.actor_key_id,
            idempotency_key="postgres-clock-skew-confirm-0001",
            route="/api/auth/keys/rotate",
        )
        replacement_id = pending["result"]["key_id"]

        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, None, system_scope=True)
                cur.execute(
                    "UPDATE public.auth_key_operations "
                    "SET secret_expires_at = EXTRACT(EPOCH FROM pg_catalog.clock_timestamp()) - 1 "
                    "WHERE operation_id = %s",
                    (pending["operation_id"],),
                )
                self.assertEqual(cur.rowcount, 1)
            conn.commit()
        finally:
            conn.close()

        confirm = {
            "operation_id": pending["operation_id"],
            "replacement_key_id": replacement_id,
            "replacement_key_hash": SecurityManager.hash_secret(pending["api_key"]),
            "organization_id": self.organization_id,
            "tenant_id": self.tenant_id,
            "route": "/api/auth/keys/operations/confirm",
        }
        # Simulate a replica whose wall clock is far behind PostgreSQL.
        # The database must still reject confirmation after its recovery deadline.
        with patch("synapse_memory.core.auth.time.time", return_value=0.0):
            result = self.manager.confirm_api_key_rotation_operation(**confirm)

        self.assertEqual(result["status"], "EXPIRED")
        states = self._admin_rows(
            "SELECT key_id, is_active FROM public.api_keys WHERE key_id IN (%s, %s)",
            (old["key_id"], replacement_id),
        )
        self.assertEqual(
            {row[0]: row[1] for row in states},
            {old["key_id"]: 1, replacement_id: 0},
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT outcome FROM public.auth_key_operations WHERE operation_id = %s",
                (pending["operation_id"],),
            )[0][0],
            "EXPIRED",
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT outcome FROM public.auth_audit_logs WHERE operation_id = %s "
                "AND action = 'API_KEY_ROTATE' ORDER BY timestamp",
                (pending["operation_id"],),
            )[-1][0],
            "API_KEY_ROTATE:EXPIRED",
        )

    def test_pending_rotation_retry_expires_using_database_clock_when_app_clock_is_behind(self):
        created = self._create("postgres-create-before-clock-skew-retry-0001")
        old = created["result"]
        old_record = {
            "key_id": old["key_id"],
            "organization_id": self.organization_id,
            "project_id": old["project_id"],
            "tenant_id": self.tenant_id,
            "name": old["name"],
            "scopes": old["scopes"],
            "role": old["role"],
            "is_active": True,
            "expires_at": old["expires_at"],
            "owner_id": self.actor_key_id,
        }
        idem = "postgres-clock-skew-retry-0001"
        pending = self.manager.rotate_api_key_operation(
            old=old_record,
            actor_key_id=self.actor_key_id,
            idempotency_key=idem,
            route="/api/auth/keys/rotate",
        )
        replacement_id = pending["result"]["key_id"]

        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, None, system_scope=True)
                cur.execute(
                    "UPDATE public.auth_key_operations "
                    "SET secret_expires_at = EXTRACT(EPOCH FROM pg_catalog.clock_timestamp()) - 1 "
                    "WHERE operation_id = %s",
                    (pending["operation_id"],),
                )
                self.assertEqual(cur.rowcount, 1)
            conn.commit()
        finally:
            conn.close()

        with patch("synapse_memory.core.auth.time.time", return_value=0.0):
            with self.assertRaises(APIKeyOperationRecoveryExpired):
                self.manager.rotate_api_key_operation(
                    old=old_record,
                    actor_key_id=self.actor_key_id,
                    idempotency_key=idem,
                    route="/api/auth/keys/rotate",
                )

        self.assertEqual(
            self._admin_rows(
                "SELECT outcome FROM public.auth_key_operations WHERE operation_id = %s",
                (pending["operation_id"],),
            )[0][0],
            "EXPIRED",
        )
        states = self._admin_rows(
            "SELECT key_id, is_active FROM public.api_keys WHERE key_id IN (%s, %s)",
            (old["key_id"], replacement_id),
        )
        self.assertEqual(
            {row[0]: row[1] for row in states},
            {old["key_id"]: 1, replacement_id: 0},
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s "
                "AND outcome = 'API_KEY_ROTATE:EXPIRED'",
                (pending["operation_id"],),
            )[0][0],
            1,
        )

    def test_pending_rotation_recovery_uses_database_clock_when_app_clock_is_ahead(self):
        created = self._create("postgres-create-before-clock-skew-recovery-0001")
        old = created["result"]
        old_record = {
            "key_id": old["key_id"],
            "organization_id": self.organization_id,
            "project_id": old["project_id"],
            "tenant_id": self.tenant_id,
            "name": old["name"],
            "scopes": old["scopes"],
            "role": old["role"],
            "is_active": True,
            "expires_at": old["expires_at"],
            "owner_id": self.actor_key_id,
        }
        idem = "postgres-clock-skew-recovery-0001"
        pending = self.manager.rotate_api_key_operation(
            old=old_record,
            actor_key_id=self.actor_key_id,
            idempotency_key=idem,
            route="/api/auth/keys/rotate",
        )

        # Simulate an application replica whose wall clock is far ahead. The
        # PostgreSQL lookup/expiry path still sees the envelope as valid.
        with patch("synapse_memory.core.auth.time.time", return_value=4_000_000_000.0):
            replay = self.manager.rotate_api_key_operation(
                old=old_record,
                actor_key_id=self.actor_key_id,
                idempotency_key=idem,
                route="/api/auth/keys/rotate",
            )

        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["operation_id"], pending["operation_id"])
        self.assertEqual(replay["api_key"], pending["api_key"])
        self.assertEqual(
            self._admin_rows(
                "SELECT outcome FROM public.auth_key_operations WHERE operation_id = %s",
                (pending["operation_id"],),
            )[0][0],
            "PENDING_CONFIRMATION",
        )

    def test_periodic_purge_clears_abandoned_create_envelope_without_retry(self):
        first = self._create("postgres-abandoned-create-envelope-purge-0001")
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, self.organization_id)
                cur.execute(
                    "UPDATE public.auth_key_operations SET secret_expires_at = 1 "
                    "WHERE operation_id = %s",
                    (first["operation_id"],),
                )
            conn.commit()
        finally:
            conn.close()

        self.assertEqual(self.manager.purge_expired_api_key_recovery_secrets(), 1)
        envelope = self._admin_rows(
            "SELECT secret_key_id, secret_nonce, secret_ciphertext, secret_expires_at "
            "FROM public.auth_key_operations WHERE operation_id = %s",
            (first["operation_id"],),
        )[0]
        self.assertEqual(envelope, (None, None, None, None))
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s "
                "AND outcome = 'API_KEY_CREATE:RECOVERY_EXPIRED'",
                (first["operation_id"],),
            )[0][0],
            1,
        )
        self.assertEqual(self.manager.purge_expired_api_key_recovery_secrets(), 0)

    def test_periodic_purge_expires_abandoned_rotation_and_preserves_old_key(self):
        created = self._create("postgres-create-before-rotation-purge-0001")
        old = created["result"]
        old_record = {
            "key_id": old["key_id"],
            "organization_id": self.organization_id,
            "project_id": old["project_id"],
            "tenant_id": self.tenant_id,
            "name": old["name"],
            "scopes": old["scopes"],
            "role": old["role"],
            "is_active": True,
            "expires_at": old["expires_at"],
            "owner_id": self.actor_key_id,
        }
        pending = self.manager.rotate_api_key_operation(
            old=old_record,
            actor_key_id=self.actor_key_id,
            idempotency_key="postgres-abandoned-rotation-purge-0001",
            route="/api/auth/keys/rotate",
        )
        replacement_id = pending["result"]["key_id"]
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, self.organization_id)
                cur.execute(
                    "UPDATE public.auth_key_operations SET secret_expires_at = 1 "
                    "WHERE operation_id = %s",
                    (pending["operation_id"],),
                )
            conn.commit()
        finally:
            conn.close()

        self.assertEqual(self.manager.purge_expired_api_key_recovery_secrets(), 1)
        states = self._admin_rows(
            "SELECT key_id, is_active FROM public.api_keys WHERE key_id IN (%s, %s)",
            (old["key_id"], replacement_id),
        )
        self.assertEqual({row[0]: row[1] for row in states}, {
            old["key_id"]: 1, replacement_id: 0,
        })
        operation = self._admin_rows(
            "SELECT outcome, secret_key_id, secret_nonce, secret_ciphertext, secret_expires_at "
            "FROM public.auth_key_operations WHERE operation_id = %s",
            (pending["operation_id"],),
        )[0]
        self.assertEqual(operation, ("EXPIRED", None, None, None, None))
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s "
                "AND outcome = 'API_KEY_ROTATE:EXPIRED'",
                (pending["operation_id"],),
            )[0][0],
            1,
        )
        self.assertEqual(self.manager.purge_expired_api_key_recovery_secrets(), 0)

    def test_recovery_purge_uses_one_shared_batch_budget_across_create_and_rotate(self):
        create_operation_ids = []
        rotation_operation_ids = []
        for index in range(2):
            created = self._create(f"postgres-create-purge-budget-{index:016d}")
            create_operation_ids.append(created["operation_id"])
            result = created["result"]
            old = {
                "key_id": result["key_id"],
                "organization_id": self.organization_id,
                "project_id": result["project_id"],
                "tenant_id": self.tenant_id,
                "name": result["name"],
                "scopes": result["scopes"],
                "role": result["role"],
                "is_active": True,
                "expires_at": result["expires_at"],
                "owner_id": self.actor_key_id,
            }
            pending = self.manager.rotate_api_key_operation(
                old=old,
                actor_key_id=self.actor_key_id,
                idempotency_key=f"postgres-rotate-purge-budget-{index:016d}",
                route="/api/auth/keys/rotate",
            )
            rotation_operation_ids.append(pending["operation_id"])

        operation_ids = create_operation_ids + rotation_operation_ids
        placeholders = ",".join("%s" for _ in operation_ids)
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, self.organization_id)
                cur.execute(
                    "UPDATE public.auth_key_operations SET secret_expires_at = 1 "
                    f"WHERE operation_id IN ({placeholders})",
                    tuple(operation_ids),
                )
            conn.commit()
        finally:
            conn.close()

        self.assertEqual(
            self.manager.purge_expired_api_key_recovery_secrets(batch_size=3), 3
        )
        outcomes = dict(self._admin_rows(
            f"SELECT operation_id, outcome FROM public.auth_key_operations "
            f"WHERE operation_id IN ({placeholders})",
            tuple(operation_ids),
        ))
        self.assertEqual(
            sum(outcomes[item] == "CREATED" for item in create_operation_ids), 2
        )
        self.assertEqual(
            sum(outcomes[item] == "EXPIRED" for item in rotation_operation_ids), 1
        )
        self.assertEqual(
            sum(outcomes[item] == "PENDING_CONFIRMATION" for item in rotation_operation_ids), 1
        )
        self.assertEqual(
            self.manager.purge_expired_api_key_recovery_secrets(batch_size=3), 1
        )
        audit_count = self._admin_rows(
            f"SELECT count(*) FROM public.auth_audit_logs WHERE operation_id IN ({placeholders})",
            tuple(operation_ids),
        )[0][0]
        self.assertEqual(audit_count, 8)

    def test_concurrent_recovery_purge_workers_do_not_double_process_operations(self):
        create_operation_ids = []
        rotation_operation_ids = []
        original_key_ids = []
        replacement_key_ids = []

        for index in range(4):
            created = self._create(
                f"postgres-concurrent-purge-create-{index:016d}"
            )
            create_operation_ids.append(created["operation_id"])
            result = created["result"]
            original_key_ids.append(result["key_id"])
            old = {
                "key_id": result["key_id"],
                "organization_id": self.organization_id,
                "project_id": result["project_id"],
                "tenant_id": self.tenant_id,
                "name": result["name"],
                "scopes": result["scopes"],
                "role": result["role"],
                "is_active": True,
                "expires_at": result["expires_at"],
                "owner_id": self.actor_key_id,
            }
            pending = self.manager.rotate_api_key_operation(
                old=old,
                actor_key_id=self.actor_key_id,
                idempotency_key=f"postgres-concurrent-purge-rotate-{index:016d}",
                route="/api/auth/keys/rotate",
            )
            rotation_operation_ids.append(pending["operation_id"])
            replacement_key_ids.append(pending["result"]["key_id"])

        operation_ids = create_operation_ids + rotation_operation_ids
        placeholders = ",".join("%s" for _ in operation_ids)
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, self.organization_id)
                cur.execute(
                    "UPDATE public.auth_key_operations SET secret_expires_at = 1 "
                    f"WHERE operation_id IN ({placeholders})",
                    tuple(operation_ids),
                )
                self.assertEqual(cur.rowcount, len(operation_ids))
            conn.commit()
        finally:
            conn.close()

        barrier = threading.Barrier(2)

        def purge_concurrently():
            barrier.wait(timeout=10)
            return self.manager.purge_expired_api_key_recovery_secrets(
                batch_size=4
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            concurrent_results = list(executor.map(
                lambda _index: purge_concurrently(), (1, 2)
            ))

        # Rotation candidates preserve the old-key -> operation lock order.
        # Under contention, a worker may safely defer candidates it cannot
        # lock within its bounded window. Drain subsequent cycles after both
        # transactions finish; no eligible operation may be lost.
        drained_results = []
        for _attempt in range(4):
            remaining = self._admin_rows(
                f"SELECT count(*) FROM public.auth_key_operations "
                f"WHERE operation_id IN ({placeholders}) "
                f"AND secret_ciphertext IS NOT NULL",
                tuple(operation_ids),
            )[0][0]
            if remaining == 0:
                break
            drained = self.manager.purge_expired_api_key_recovery_secrets(
                batch_size=4
            )
            self.assertGreater(
                drained, 0,
                "eligible recovery envelopes remained but the cleanup worker made no progress",
            )
            drained_results.append(drained)

        self.assertEqual(
            sum(concurrent_results) + sum(drained_results),
            len(operation_ids),
        )
        states = dict(self._admin_rows(
            f"SELECT operation_id, outcome FROM public.auth_key_operations "
            f"WHERE operation_id IN ({placeholders})",
            tuple(operation_ids),
        ))
        self.assertEqual(
            [states[item] for item in create_operation_ids],
            ["CREATED"] * 4,
        )
        self.assertEqual(
            [states[item] for item in rotation_operation_ids],
            ["EXPIRED"] * 4,
        )

        envelopes = self._admin_rows(
            f"SELECT operation_id, secret_ciphertext IS NULL "
            f"FROM public.auth_key_operations WHERE operation_id IN ({placeholders})",
            tuple(operation_ids),
        )
        self.assertTrue(all(row[1] for row in envelopes))

        audit_rows = self._admin_rows(
            f"SELECT operation_id, outcome FROM public.auth_audit_logs "
            f"WHERE operation_id IN ({placeholders}) "
            f"AND outcome IN ('API_KEY_CREATE:RECOVERY_EXPIRED', 'API_KEY_ROTATE:EXPIRED')",
            tuple(operation_ids),
        )
        self.assertEqual(len(audit_rows), len(operation_ids))
        self.assertEqual(
            sum(outcome == "API_KEY_CREATE:RECOVERY_EXPIRED"
                for _operation_id, outcome in audit_rows),
            4,
        )
        self.assertEqual(
            sum(outcome == "API_KEY_ROTATE:EXPIRED"
                for _operation_id, outcome in audit_rows),
            4,
        )

        key_states = dict(self._admin_rows(
            f"SELECT key_id, is_active FROM public.api_keys "
            f"WHERE key_id IN ({','.join('%s' for _ in original_key_ids + replacement_key_ids)})",
            tuple(original_key_ids + replacement_key_ids),
        ))
        for key_id in original_key_ids:
            self.assertEqual(key_states[key_id], 1)
        for key_id in replacement_key_ids:
            self.assertEqual(key_states[key_id], 0)

        self.assertEqual(
            self.manager.purge_expired_api_key_recovery_secrets(batch_size=4),
            0,
        )

    def test_periodic_purge_respects_one_total_batch_across_create_and_rotation(self):
        created = self._create("postgres-create-before-mixed-purge-batch-0001")
        old = created["result"]
        old_record = {
            "key_id": old["key_id"],
            "organization_id": self.organization_id,
            "project_id": old["project_id"],
            "tenant_id": self.tenant_id,
            "name": old["name"],
            "scopes": old["scopes"],
            "role": old["role"],
            "is_active": True,
            "expires_at": old["expires_at"],
            "owner_id": self.actor_key_id,
        }
        pending = self.manager.rotate_api_key_operation(
            old=old_record,
            actor_key_id=self.actor_key_id,
            idempotency_key="postgres-rotate-before-mixed-purge-batch-0001",
            route="/api/auth/keys/rotate",
        )
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, self.organization_id)
                cur.execute(
                    "UPDATE public.auth_key_operations SET secret_expires_at = 1 "
                    "WHERE operation_id IN (%s, %s)",
                    (created["operation_id"], pending["operation_id"]),
                )
            conn.commit()
        finally:
            conn.close()

        self.assertEqual(
            self.manager.purge_expired_api_key_recovery_secrets(batch_size=1), 1
        )
        create_envelope = self._admin_rows(
            "SELECT secret_ciphertext FROM public.auth_key_operations WHERE operation_id = %s",
            (created["operation_id"],),
        )[0][0]
        rotation_state = self._admin_rows(
            "SELECT outcome, secret_ciphertext FROM public.auth_key_operations WHERE operation_id = %s",
            (pending["operation_id"],),
        )[0]
        self.assertIsNone(create_envelope)
        self.assertEqual(rotation_state[0], "PENDING_CONFIRMATION")
        self.assertIsNotNone(rotation_state[1])

        self.assertEqual(
            self.manager.purge_expired_api_key_recovery_secrets(batch_size=1), 1
        )
        rotation_state = self._admin_rows(
            "SELECT outcome, secret_ciphertext FROM public.auth_key_operations WHERE operation_id = %s",
            (pending["operation_id"],),
        )[0]
        self.assertEqual(rotation_state, ("EXPIRED", None))
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id IN (%s, %s)",
                (created["operation_id"], pending["operation_id"]),
            )[0][0],
            4,
        )

    def test_recovery_purge_function_rejects_non_system_context(self):
        conn = psycopg2.connect(self.runtime_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, self.organization_id)
                with self.assertRaises(psycopg2.Error):
                    cur.execute(
                        "SELECT public.synapse_auth_purge_expired_key_recovery_secrets(%s, %s)",
                        (time.time(), 10),
                    )
            conn.rollback()
        finally:
            conn.close()

    def test_recovery_purge_uses_database_clock_not_caller_future_time(self):
        created = self._create("postgres-recovery-purge-db-clock-0001")
        conn = psycopg2.connect(self.runtime_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, None, system_scope=True)
                cur.execute(
                    "SELECT public.synapse_auth_purge_expired_key_recovery_secrets(%s, %s)",
                    (time.time() + 172800, 100),
                )
                self.assertEqual(cur.fetchone()[0], 0)
            conn.commit()
        finally:
            conn.close()
        envelope = self._admin_rows(
            "SELECT secret_ciphertext FROM public.auth_key_operations WHERE operation_id = %s",
            (created["operation_id"],),
        )[0][0]
        self.assertIsNotNone(envelope)

    def test_expired_create_recovery_envelope_is_purged_and_audited(self):
        idem = "postgres-create-recovery-expiry-0001"
        first = self._create(idem)
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, self.organization_id)
                cur.execute(
                    "UPDATE public.auth_key_operations SET secret_expires_at = 1 "
                    "WHERE operation_id = %s",
                    (first["operation_id"],),
                )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(APIKeyOperationRecoveryExpired):
            self._create(idem)
        envelope = self._admin_rows(
            "SELECT secret_ciphertext FROM public.auth_key_operations WHERE operation_id = %s",
            (first["operation_id"],),
        )[0][0]
        self.assertIsNone(envelope)
        audit_count = self._admin_rows(
            "SELECT count(*) FROM public.auth_audit_logs "
            "WHERE operation_id = %s AND outcome = 'API_KEY_CREATE:RECOVERY_EXPIRED'",
            (first["operation_id"],),
        )[0][0]
        self.assertEqual(audit_count, 1)

    def test_concurrent_rotations_create_only_one_pending_replacement(self):
        created = self._create("postgres-create-before-concurrent-rotate-0001")
        result = created["result"]
        old = {
            "key_id": result["key_id"],
            "organization_id": self.organization_id,
            "project_id": result["project_id"],
            "tenant_id": self.tenant_id,
            "name": result["name"],
            "scopes": result["scopes"],
            "role": result["role"],
            "is_active": True,
            "expires_at": result["expires_at"],
            "owner_id": self.actor_key_id,
        }

        def rotate(index):
            try:
                return self.manager.rotate_api_key_operation(
                    old=old,
                    actor_key_id=self.actor_key_id,
                    idempotency_key=f"postgres-concurrent-rotation-{index:016d}",
                    route="/api/auth/keys/rotate",
                )
            except APIKeyOperationConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(rotate, (1, 2)))
        self.assertEqual(sum(result is not None for result in results), 1)
        pending = self._admin_rows(
            "SELECT count(*) FROM public.auth_key_operations "
            "WHERE target_key_id = %s AND outcome = 'PENDING_CONFIRMATION'",
            (old["key_id"],),
        )[0][0]
        self.assertEqual(pending, 1)
        keys = self._admin_rows(
            "SELECT count(*) FROM public.api_keys WHERE organization_id = %s",
            (self.organization_id,),
        )[0][0]
        self.assertEqual(keys, 2)

    def test_rotation_confirmation_aborts_when_original_key_was_revoked(self):
        created = self._create("postgres-create-before-aborted-confirm-0001")
        result = created["result"]
        old = {
            "key_id": result["key_id"],
            "organization_id": self.organization_id,
            "project_id": result["project_id"],
            "tenant_id": self.tenant_id,
            "name": result["name"],
            "scopes": result["scopes"],
            "role": result["role"],
            "is_active": True,
            "expires_at": result["expires_at"],
            "owner_id": self.actor_key_id,
        }
        prepared = self.manager.rotate_api_key_operation(
            old=old,
            actor_key_id=self.actor_key_id,
            idempotency_key="postgres-rotate-before-abort-confirm-0001",
            route="/api/auth/keys/rotate",
        )
        replacement_key_id = prepared["result"]["key_id"]
        replacement_hash = self.manager.hash_secret(prepared["api_key"])
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.api_keys SET is_active = 0 WHERE key_id = %s",
                    (old["key_id"],),
                )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(APIKeyOperationConflict):
            self.manager.confirm_api_key_rotation_operation(
                operation_id=prepared["operation_id"],
                replacement_key_id=replacement_key_id,
                replacement_key_hash=replacement_hash,
                organization_id=self.organization_id,
                tenant_id=self.tenant_id,
                route="/api/auth/keys/operations/confirm",
            )
        replacement_active = self._admin_rows(
            "SELECT is_active FROM public.api_keys WHERE key_id = %s",
            (replacement_key_id,),
        )[0][0]
        self.assertEqual(replacement_active, 0)
        outcome = self._admin_rows(
            "SELECT outcome FROM public.auth_key_operations WHERE operation_id = %s",
            (prepared["operation_id"],),
        )[0][0]
        self.assertEqual(outcome, "ABORTED")
        audit_count = self._admin_rows(
            "SELECT count(*) FROM public.auth_audit_logs "
            "WHERE operation_id = %s AND outcome = 'API_KEY_ROTATE:ABORTED'",
            (prepared["operation_id"],),
        )[0][0]
        self.assertEqual(audit_count, 1)

    def test_expiry_and_confirmation_race_commits_one_terminal_transition(self):
        created = self._create("postgres-create-before-expiry-confirm-race-0001")
        result = created["result"]
        old = {
            "key_id": result["key_id"],
            "organization_id": self.organization_id,
            "project_id": result["project_id"],
            "tenant_id": self.tenant_id,
            "name": result["name"],
            "scopes": result["scopes"],
            "role": result["role"],
            "is_active": True,
            "expires_at": result["expires_at"],
            "owner_id": self.actor_key_id,
        }
        idem = "postgres-expiry-confirm-race-0001"
        pending = self.manager.rotate_api_key_operation(
            old=old, actor_key_id=self.actor_key_id,
            idempotency_key=idem, route="/api/auth/keys/rotate",
        )
        replacement_id = pending["result"]["key_id"]
        replacement_hash = SecurityManager.hash_secret(pending["api_key"])
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, self.organization_id)
                cur.execute(
                    "UPDATE public.auth_key_operations SET secret_expires_at = 1 "
                    "WHERE operation_id = %s", (pending["operation_id"],),
                )
            conn.commit()
        finally:
            conn.close()

        barrier = threading.Barrier(2)
        def confirm():
            barrier.wait(timeout=10)
            return self.manager.confirm_api_key_rotation_operation(
                operation_id=pending["operation_id"],
                replacement_key_id=replacement_id,
                replacement_key_hash=replacement_hash,
                organization_id=self.organization_id, tenant_id=self.tenant_id,
                route="/api/auth/keys/operations/confirm",
            )
        def recover_or_expire():
            barrier.wait(timeout=10)
            return self.manager.rotate_api_key_operation(
                old=old, actor_key_id=self.actor_key_id,
                idempotency_key=idem, route="/api/auth/keys/rotate",
            )
        with ThreadPoolExecutor(max_workers=2) as executor:
            confirm_future = executor.submit(confirm)
            expiry_future = executor.submit(recover_or_expire)
            try:
                confirmed = confirm_future.result(timeout=20)
                self.assertEqual(confirmed["status"], "EXPIRED")
            except PermissionError:
                # Expiry may win the race and deactivate the replacement
                # before confirmation verifies possession.
                pass
            with self.assertRaises(APIKeyOperationRecoveryExpired):
                expiry_future.result(timeout=20)
        outcome = self._admin_rows(
            "SELECT outcome FROM public.auth_key_operations WHERE operation_id = %s",
            (pending["operation_id"],),
        )[0][0]
        self.assertEqual(outcome, "EXPIRED")
        audit_count = self._admin_rows(
            "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s "
            "AND outcome = 'API_KEY_ROTATE:EXPIRED'",
            (pending["operation_id"],),
        )[0][0]
        self.assertEqual(audit_count, 1)
        states = self._admin_rows(
            "SELECT key_id, is_active FROM public.api_keys WHERE key_id IN (%s, %s)",
            (old["key_id"], replacement_id),
        )
        self.assertEqual({row[0]: row[1] for row in states}, {
            old["key_id"]: 1, replacement_id: 0,
        })

    def test_new_rotation_expires_stale_pending_replacement_first(self):
        created = self._create("postgres-create-before-stale-rotate-0001")
        result = created["result"]
        old = {
            "key_id": result["key_id"],
            "organization_id": self.organization_id,
            "project_id": result["project_id"],
            "tenant_id": self.tenant_id,
            "name": result["name"],
            "scopes": result["scopes"],
            "role": result["role"],
            "is_active": True,
            "expires_at": result["expires_at"],
            "owner_id": self.actor_key_id,
        }
        first = self.manager.rotate_api_key_operation(
            old=old,
            actor_key_id=self.actor_key_id,
            idempotency_key="postgres-rotate-stale-pending-0001",
            route="/api/auth/keys/rotate",
        )
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                self.manager._set_auth_context(cur, self.organization_id)
                cur.execute(
                    "UPDATE public.auth_key_operations SET secret_expires_at = 1 "
                    "WHERE operation_id = %s",
                    (first["operation_id"],),
                )
            conn.commit()
        finally:
            conn.close()

        second = self.manager.rotate_api_key_operation(
            old=old,
            actor_key_id=self.actor_key_id,
            idempotency_key="postgres-rotate-after-expiry-0001",
            route="/api/auth/keys/rotate",
        )
        self.assertNotEqual(first["operation_id"], second["operation_id"])
        expired = self._admin_rows(
            "SELECT outcome FROM public.auth_key_operations WHERE operation_id = %s",
            (first["operation_id"],),
        )[0][0]
        self.assertEqual(expired, "EXPIRED")
        old_replacement = self._admin_rows(
            "SELECT is_active FROM public.api_keys WHERE key_id = %s",
            (first["result"]["key_id"],),
        )[0][0]
        self.assertEqual(old_replacement, 0)
        old_state = self._admin_rows(
            "SELECT is_active FROM public.api_keys WHERE key_id = %s",
            (old["key_id"],),
        )[0][0]
        self.assertEqual(old_state, 1)
        pending = self._admin_rows(
            "SELECT count(*) FROM public.auth_key_operations "
            "WHERE target_key_id = %s AND outcome = 'PENDING_CONFIRMATION'",
            (old["key_id"],),
        )[0][0]
        self.assertEqual(pending, 1)

    def test_only_one_pending_rotation_can_be_created_for_a_target(self):
        created = self._create("postgres-create-before-competing-rotate-0001")
        result = created["result"]
        old = {
            "key_id": result["key_id"],
            "organization_id": self.organization_id,
            "project_id": result["project_id"],
            "tenant_id": self.tenant_id,
            "name": result["name"],
            "scopes": result["scopes"],
            "role": result["role"],
            "is_active": True,
            "expires_at": result["expires_at"],
            "owner_id": self.actor_key_id,
        }
        first = self.manager.rotate_api_key_operation(
            old=old,
            actor_key_id=self.actor_key_id,
            idempotency_key="postgres-rotate-unique-target-0001",
            route="/api/auth/keys/rotate",
        )
        with self.assertRaises(APIKeyOperationConflict):
            self.manager.rotate_api_key_operation(
                old=old,
                actor_key_id="other_actor_" + uuid.uuid4().hex,
                idempotency_key="postgres-rotate-unique-target-0002",
                route="/api/auth/keys/rotate",
            )
        pending = self._admin_rows(
            "SELECT count(*) FROM public.auth_key_operations "
            "WHERE action = 'API_KEY_ROTATE' AND outcome = 'PENDING_CONFIRMATION' "
            "AND target_key_id = %s",
            (old["key_id"],),
        )[0][0]
        self.assertEqual(pending, 1)
        key_count = self._admin_rows(
            "SELECT count(*) FROM public.api_keys WHERE organization_id = %s",
            (self.organization_id,),
        )[0][0]
        self.assertEqual(key_count, 2)
        self.assertEqual(first["status"], "PENDING_CONFIRMATION")

    def test_operation_ledger_forces_rls_and_owner_cannot_bypass_it(self):
        created = self._create("postgres-force-rls-owner-probe-0001")
        conn = psycopg2.connect(self.admin_url)
        try:
            with conn.cursor() as cur:
                # The migration/table owner must not see tenant rows without a
                # signed context, despite owning the relation.
                cur.execute(
                    "SELECT count(*) FROM public.auth_key_operations "
                    "WHERE operation_id = %s",
                    (created["operation_id"],),
                )
                self.assertEqual(cur.fetchone()[0], 0)
                self.manager._set_auth_context(cur, self.organization_id)
                cur.execute(
                    "SELECT count(*) FROM public.auth_key_operations "
                    "WHERE operation_id = %s",
                    (created["operation_id"],),
                )
                self.assertEqual(cur.fetchone()[0], 1)
            conn.rollback()
        finally:
            conn.close()

        rows = self._admin_rows(
            """
            SELECT c.relrowsecurity, c.relforcerowsecurity,
                   r.rolsuper, r.rolbypassrls
              FROM pg_catalog.pg_class c
              JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
              JOIN pg_catalog.pg_roles r ON r.rolname = %s
             WHERE n.nspname = 'public'
               AND c.relname = 'auth_key_operations'
            """,
            (self.admin_role,),
        )
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0][0], "operation ledger must have RLS enabled")
        self.assertTrue(rows[0][1], "operation ledger must FORCE RLS for its owner")
        self.assertFalse(rows[0][2], "SECURITY DEFINER owner must not be SUPERUSER")
        self.assertFalse(rows[0][3], "SECURITY DEFINER owner must not have BYPASSRLS")

    def test_signed_org_context_cannot_replay_operation_across_tenants(self):
        idem = "postgres-cross-tenant-operation-0001"
        first = self._create(idem)
        with self.assertRaises(APIKeyOperationConflict):
            self.manager.create_api_key_operation(
                name="postgres-lifecycle-test",
                organization_id=self.organization_id,
                project_id="project_" + self.organization_id,
                tenant_id=self.tenant_id + "_other",
                scopes=["memories:read", "memories:write"],
                role="developer",
                ttl_days=30,
                owner_id=self.actor_key_id,
                actor_key_id=self.actor_key_id,
                idempotency_key=idem,
                route="/api/auth/keys/create",
            )
        rows = self._admin_rows(
            "SELECT count(*) FROM public.auth_key_operations WHERE organization_id = %s",
            (self.organization_id,),
        )
        self.assertEqual(rows[0][0], 1)
        audit_rows = self._admin_rows(
            "SELECT count(*) FROM public.auth_audit_logs WHERE operation_id = %s",
            (first["operation_id"],),
        )
        self.assertEqual(audit_rows[0][0], 1)

    def test_runtime_role_cannot_directly_read_operation_or_secret_table(self):
        conn = psycopg2.connect(self.runtime_url)
        try:
            with conn.cursor() as cur:
                with self.assertRaises(psycopg2.Error):
                    cur.execute("SELECT secret_ciphertext FROM public.auth_key_operations LIMIT 1")
            conn.rollback()
        finally:
            conn.close()


    def test_runtime_role_auth_tables_require_signed_context_but_exact_hash_lookup_works(self):
        """Raw runtime SQL cannot enumerate or mutate auth rows outside signed APIs."""
        created = self._create("postgres-runtime-auth-boundary-0001")
        key_id = created["result"]["key_id"]
        key_hash = SecurityManager.hash_secret(created["api_key"])
        conn = psycopg2.connect(self.runtime_url)
        try:
            with conn.cursor() as cur:
                # API-key table access is function-only; table-wide access must
                # not be recoverable through a raw SQL connection.
                with self.assertRaises(psycopg2.Error):
                    cur.execute("SELECT key_id FROM public.api_keys")
                conn.rollback()

                with self.assertRaises(psycopg2.Error):
                    cur.execute(
                        "UPDATE public.api_keys SET is_active = 0 WHERE key_id = %s",
                        (key_id,),
                    )
                conn.rollback()

                with self.assertRaises(psycopg2.Error):
                    cur.execute(
                        "DELETE FROM public.api_keys WHERE key_id = %s",
                        (key_id,),
                    )
                conn.rollback()

                # The deliberately narrow pre-authentication primitive remains
                # usable for one exact high-entropy token hash. It returns
                # metadata for that one matching key, never the stored hash.
                cur.execute(
                    "SELECT key_id, organization_id, tenant_id "
                    "FROM public.synapse_auth_lookup_key(%s)",
                    (key_hash,),
                )
                lookup = cur.fetchone()
                self.assertIsNotNone(lookup)
                self.assertEqual(lookup, (key_id, self.organization_id, self.tenant_id))

                # Audit SELECT is granted only behind tenant RLS. Without a
                # signed context, an existing tenant event is invisible.
                cur.execute(
                    "SELECT id FROM public.auth_audit_logs WHERE tenant_id = %s",
                    (self.tenant_id,),
                )
                self.assertEqual(cur.fetchall(), [])

                # A caller can set custom GUCs but cannot forge the HMAC. Force
                # transaction-ID assignment as well, so failure is due to the
                # signature rather than the missing-transaction guard.
                cur.execute("SELECT pg_catalog.txid_current()")
                cur.execute(
                    "SELECT pg_catalog.set_config('app.auth_scope', %s, true)",
                    (self.organization_id,),
                )
                cur.execute(
                    "SELECT pg_catalog.set_config('app.auth_scope_signature', %s, true)",
                    ("0" * 64,),
                )
                cur.execute(
                    "SELECT id FROM public.auth_audit_logs WHERE tenant_id = %s",
                    (self.tenant_id,),
                )
                self.assertEqual(cur.fetchall(), [])

                # SECURITY DEFINER list/revoke functions must enforce the same
                # signed context and must not turn caller-controlled GUCs into
                # an authorization assertion.
                cur.execute(
                    "SELECT key_id FROM public.synapse_auth_list_keys(%s)",
                    (self.organization_id,),
                )
                self.assertEqual(cur.fetchall(), [])
                cur.execute(
                    "SELECT public.synapse_auth_revoke_key(%s)",
                    (key_id,),
                )
                self.assertFalse(bool(cur.fetchone()[0]))

                # Audit append is permitted at the SQL privilege layer, but
                # RLS must reject a forged tenant context. Update/delete are
                # denied outright by the append-only runtime grant.
                with self.assertRaises(psycopg2.Error):
                    cur.execute(
                        "INSERT INTO public.auth_audit_logs "
                        "(id, timestamp, key_id, tenant_id, route, action, outcome, client_ip, metadata_json) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (
                            "audit_raw_runtime_" + uuid.uuid4().hex,
                            time.time(), self.actor_key_id, self.tenant_id,
                            "/test/raw-runtime-audit", "RAW_SQL_PROBE", "SUCCESS",
                            None, None,
                        ),
                    )
                conn.rollback()

                with self.assertRaises(psycopg2.Error):
                    cur.execute(
                        "UPDATE public.auth_audit_logs SET outcome = 'TAMPERED' "
                        "WHERE tenant_id = %s",
                        (self.tenant_id,),
                    )
                conn.rollback()

                with self.assertRaises(psycopg2.Error):
                    cur.execute(
                        "DELETE FROM public.auth_audit_logs WHERE tenant_id = %s",
                        (self.tenant_id,),
                    )
                conn.rollback()
        finally:
            conn.close()

        # The failed raw SQL probes cannot have changed key or audit state.
        self.assertEqual(
            self._admin_rows(
                "SELECT is_active FROM public.api_keys WHERE key_id = %s",
                (key_id,),
            )[0][0],
            1,
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs "
                "WHERE operation_id = %s AND action = 'API_KEY_CREATE'",
                (created["operation_id"],),
            )[0][0],
            1,
        )

    def test_signed_runtime_context_cannot_cross_org_keys_or_tenant_audit_operations(self):
        """Valid A context still cannot read, revoke, or prune B's auth evidence."""
        own = self._create("postgres-signed-context-own-org-0001")
        other_org = "org_keyops_other_" + uuid.uuid4().hex
        other_tenant = "tenant_keyops_other_" + uuid.uuid4().hex
        other_actor = "actor_keyops_other_" + uuid.uuid4().hex
        self.extra_organization_ids.add(other_org)
        self.extra_tenant_ids.add(other_tenant)
        other = self.manager.create_api_key_operation(
            name="postgres-cross-org-lifecycle-test",
            organization_id=other_org,
            project_id="project_" + other_org,
            tenant_id=other_tenant,
            scopes=["memories:read"],
            role="developer",
            ttl_days=30,
            owner_id=other_actor,
            actor_key_id=other_actor,
            idempotency_key="postgres-cross-org-audit-proof-" + uuid.uuid4().hex,
            route="/api/auth/keys/create",
        )
        own_key_id = own["result"]["key_id"]
        other_key_id = other["result"]["key_id"]

        conn = psycopg2.connect(self.runtime_url)
        try:
            with conn.cursor() as cur:
                # This valid signature authorizes exactly our organization.
                self.manager._set_auth_context(cur, self.organization_id)
                cur.execute(
                    "SELECT key_id FROM public.synapse_auth_list_keys(%s)",
                    (self.organization_id,),
                )
                own_visible = {row[0] for row in cur.fetchall()}
                self.assertIn(own_key_id, own_visible)
                self.assertNotIn(other_key_id, own_visible)

                # The same signed assertion cannot be redirected to another
                # organization by changing a function argument.
                cur.execute(
                    "SELECT key_id FROM public.synapse_auth_list_keys(%s)",
                    (other_org,),
                )
                self.assertEqual(cur.fetchall(), [])
                cur.execute(
                    "SELECT public.synapse_auth_revoke_key(%s)",
                    (other_key_id,),
                )
                self.assertFalse(bool(cur.fetchone()[0]))
            conn.commit()

            with conn.cursor() as cur:
                # Audit policies are tenant-scoped rather than organization-
                # scoped. A valid tenant-A signature must not reveal tenant B.
                self.manager._set_auth_context(cur, self.tenant_id)
                cur.execute(
                    "SELECT tenant_id FROM public.auth_audit_logs"
                )
                visible_tenants = {row[0] for row in cur.fetchall()}
                self.assertTrue(visible_tenants)
                self.assertEqual(visible_tenants, {self.tenant_id})

                # Even though B's rows are older than this deliberately future
                # cutoff, the SECURITY DEFINER prune function must delete zero
                # rows when called with a different tenant than the signed one.
                cur.execute(
                    "SELECT public.synapse_auth_prune_audit_logs(%s, %s)",
                    (other_tenant, time.time() + 86400),
                )
                self.assertEqual(cur.fetchone()[0], 0)
            conn.commit()
        finally:
            conn.close()

        read_rows = self.manager.get_audit_logs(tenant_id=self.tenant_id)
        export_rows = self.manager.export_audit_logs(tenant_id=self.tenant_id)
        self.assertTrue(read_rows)
        self.assertTrue(export_rows)
        self.assertTrue(all(row["tenant_id"] == self.tenant_id for row in read_rows))
        self.assertTrue(all(row["tenant_id"] == self.tenant_id for row in export_rows))

        # The normal tenant-A prune path succeeds and records its own actor;
        # the cross-tenant B event remains present and the B key stays active.
        deleted = self.manager.prune_audit_logs(
            older_than_seconds=0,
            tenant_id=self.tenant_id,
            actor_key_id=self.actor_key_id,
            route="/test/signed-tenant-audit-prune",
        )
        self.assertGreaterEqual(deleted, 1)
        self.assertEqual(
            self._admin_rows(
                "SELECT is_active FROM public.api_keys WHERE key_id = %s",
                (other_key_id,),
            )[0][0],
            1,
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs "
                "WHERE tenant_id = %s AND action = 'API_KEY_CREATE'",
                (other_tenant,),
            )[0][0],
            1,
        )
        self.assertEqual(
            self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs "
                "WHERE tenant_id = %s AND action = 'AUDIT_RETENTION_PRUNE' "
                "AND key_id = %s",
                (self.tenant_id, self.actor_key_id),
            )[0][0],
            1,
        )

    def test_tenant_audit_replay_requires_exact_existing_event_match(self):
        """Conflicting IDs must not be acknowledged as a successful audit replay."""
        event_id = "audit_tenant_replay_" + uuid.uuid4().hex
        timestamp = time.time()
        original = (
            event_id,
            timestamp,
            self.actor_key_id,
            self.tenant_id,
            "/test/tenant-audit-replay",
            "AUTH_CHECK",
            "SUCCESS",
            "127.0.0.1",
            '{"kind":"original"}',
        )

        def flush(record):
            with self.manager._auth_lock:
                self.manager._audit_buffer.append(record)
            return self.manager._flush_audit_buffer()

        try:
            # Initial insert and a retry after an ambiguous acknowledgement
            # must both succeed, while persisting only one row.
            self.assertTrue(flush(original))
            self.assertTrue(flush(original))

            # An ID collision with a different payload is not a replay.
            conflicting = (
                event_id,
                timestamp,
                self.actor_key_id,
                self.tenant_id,
                "/test/tenant-audit-replay-tampered",
                "AUTH_CHECK",
                "SUCCESS",
                "127.0.0.1",
                '{"kind":"tampered"}',
            )
            self.assertFalse(flush(conflicting))

            rows = self._admin_rows(
                "SELECT timestamp, key_id, tenant_id, route, action, outcome, "
                "client_ip, metadata_json FROM public.auth_audit_logs WHERE id = %s",
                (event_id,),
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(tuple(rows[0]), original[1:])
            with self.manager._auth_lock:
                self.assertIn(conflicting, self.manager._audit_buffer)
        finally:
            # The failed record is intentionally kept buffered by production
            # code; remove this isolated fixture so it cannot leak into tests.
            with self.manager._auth_lock:
                self.manager._audit_buffer = [
                    row for row in self.manager._audit_buffer
                    if row[0] != event_id
                ]


    def test_unattributed_audit_replay_is_idempotent_across_transactions(self):
        """A lost commit acknowledgement must not wedge the global audit partition."""
        event_id = "audit_unattributed_retry_" + uuid.uuid4().hex
        timestamp = time.time()
        event = (
            event_id,
            timestamp,
            "/test/unattributed-audit-retry",
            "AUTH_CHECK",
            "DENIED_INVALID_KEY",
            "127.0.0.1",
        )

        def append_with_runtime_role(record):
            conn = psycopg2.connect(self.runtime_url)
            try:
                with conn.cursor() as cur:
                    self.manager._set_auth_context(cur, None, system_scope=True)
                    cur.execute(
                        "SELECT public.synapse_auth_append_unattributed("
                        "%s, %s, %s, %s, %s, %s)",
                        record,
                    )
                    result = bool(cur.fetchone()[0])
                conn.commit()
                return result
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        try:
            # The first call represents the transaction whose commit response
            # may have been lost. The retry occurs in a new signed transaction.
            self.assertTrue(append_with_runtime_role(event))
            self.assertTrue(append_with_runtime_role(event))

            # Reusing the event ID with different event content is not a valid
            # replay and must not be acknowledged as success.
            conflicting = (
                event_id,
                timestamp,
                "/test/unattributed-audit-retry-tampered",
                "AUTH_CHECK",
                "DENIED_INVALID_KEY",
                "127.0.0.1",
            )
            self.assertFalse(append_with_runtime_role(conflicting))

            rows = self._admin_rows(
                "SELECT count(*) FROM public.auth_audit_logs WHERE id = %s",
                (event_id,),
            )
            self.assertEqual(rows[0][0], 1)
        finally:
            conn = psycopg2.connect(self.admin_url)
            try:
                with conn.cursor() as cur:
                    self.manager._set_auth_context(cur, None, system_scope=True)
                    cur.execute(
                        "DELETE FROM public.auth_audit_logs WHERE id = %s",
                        (event_id,),
                    )
                conn.commit()
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
