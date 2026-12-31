"""SQLite regression tests for durable, idempotent API-key lifecycle operations."""

import base64
import json
import os
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from synapse_memory.core.auth import (
    APIKeyOperationConflict,
    APIKeyOperationRecoveryExpired,
    SecurityManager,
)


class TestDurableAPIKeyLifecycle(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "auth.db")
        self.recovery_env = patch.dict(
            os.environ,
            {
                "SYNAPSE_API_KEY_RECOVERY_KEY": "11" * 32,
                "SYNAPSE_API_KEY_RECOVERY_KEY_ID": "test-v1",
                "SYNAPSE_API_KEY": "",
            },
        )
        self.recovery_env.start()
        self.manager = SecurityManager(self.db_path, fail_closed=True)

    def tearDown(self):
        self.manager.close()
        self.recovery_env.stop()
        self.temp_dir.cleanup()

    def _create(self, idem="create-operation-key-0001", name="test-key"):
        return self.manager.create_api_key_operation(
            name=name,
            organization_id="org_alpha",
            project_id="project_alpha",
            tenant_id="tenant_alpha",
            scopes=["memories:read", "memories:write"],
            role="developer",
            ttl_days=30,
            owner_id="key_actor",
            actor_key_id="key_actor",
            idempotency_key=idem,
            route="/api/auth/keys/create",
            client_ip="127.0.0.1",
        )

    def _rows(self, query, args=()):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(query, args).fetchall()
        finally:
            conn.close()

    def _count(self, table):
        return self._rows(f"SELECT count(*) FROM {table}")[0][0]

    def test_operation_recorder_rejects_invalid_action_outcome_pairs(self):
        conn = sqlite3.connect(self.db_path)
        try:
            with self.assertRaisesRegex(ValueError, "Invalid action/outcome pair"):
                self.manager._record_key_operation(
                    conn.cursor(), {"action": "API_KEY_CREATE", "outcome": "REVOKED"}
                )
            conn.rollback()
        finally:
            conn.close()
        self.assertEqual(self._count("api_keys"), 0)
        self.assertEqual(self._count("auth_key_operations"), 0)
        self.assertEqual(self._count("auth_audit_logs"), 0)

    def test_fail_closed_mode_rejects_legacy_untracked_key_mutations(self):
        created = self._create(idem="create-before-legacy-guard-0001")
        key_id = created["result"]["key_id"]
        with self.assertRaisesRegex(RuntimeError, "create_api_key_operation"):
            self.manager.generate_api_key(name="legacy-untracked")
        with self.assertRaisesRegex(RuntimeError, "revoke_api_key_operation"):
            self.manager.revoke_api_key(key_id, organization_id="org_alpha")
        self.assertEqual(
            self._rows(
                "SELECT is_active FROM api_keys WHERE key_id = ?", (key_id,)
            )[0][0],
            1,
        )
        self.assertEqual(self._count("auth_key_operations"), 1)
        self.assertEqual(self._count("auth_audit_logs"), 1)

    def test_root_bootstrap_audit_failure_rolls_back_and_fails_closed(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("DELETE FROM api_keys")
            conn.execute(
                """
                CREATE TRIGGER reject_bootstrap_audit
                BEFORE INSERT ON auth_audit_logs
                WHEN NEW.action = 'API_KEY_BOOTSTRAP'
                BEGIN
                    SELECT RAISE(ABORT, 'injected bootstrap audit failure');
                END
                """
            )
            conn.commit()
        finally:
            conn.close()

        with patch.dict(os.environ, {"SYNAPSE_API_KEY": "bootstrap-test-secret"}):
            with self.assertRaisesRegex(RuntimeError, "durably bootstrap"):
                self.manager._bootstrap_root_key()

        self.assertEqual(self._count("api_keys"), 0)
        self.assertEqual(
            self._rows(
                "SELECT count(*) FROM auth_audit_logs WHERE action = 'API_KEY_BOOTSTRAP'"
            )[0][0],
            0,
        )

    def test_create_retry_returns_same_token_and_single_audit_event(self):
        first = self._create()
        retry = self._create()

        self.assertEqual(first["operation_id"], retry["operation_id"])
        self.assertEqual(first["api_key"], retry["api_key"])
        self.assertFalse(first["replayed"])
        self.assertTrue(retry["replayed"])
        self.assertEqual(self._count("api_keys"), 1)
        self.assertEqual(self._count("auth_key_operations"), 1)
        self.assertEqual(self._count("auth_audit_logs"), 1)

        audit = self._rows(
            "SELECT operation_id, metadata_json FROM auth_audit_logs"
        )[0]
        self.assertEqual(audit[0], first["operation_id"])
        self.assertNotIn(first["api_key"], audit[1])
        operation = self._rows(
            "SELECT result_json, secret_ciphertext FROM auth_key_operations"
        )[0]
        self.assertNotIn(first["api_key"], operation[0])
        self.assertNotIn(first["api_key"], operation[1])

    def test_idempotency_key_payload_mismatch_does_not_mutate(self):
        self._create()
        with self.assertRaises(APIKeyOperationConflict):
            self._create(name="different-payload")
        self.assertEqual(self._count("api_keys"), 1)
        self.assertEqual(self._count("auth_key_operations"), 1)
        self.assertEqual(self._count("auth_audit_logs"), 1)

    def test_create_retry_after_manager_restart_recovers_same_token(self):
        first = self._create()
        self.manager.close()
        self.manager = SecurityManager(self.db_path, fail_closed=True)

        retry = self._create()
        self.assertEqual(first["api_key"], retry["api_key"])
        self.assertEqual(first["operation_id"], retry["operation_id"])
        self.assertTrue(retry["replayed"])
        self.assertEqual(self._count("api_keys"), 1)
        self.assertEqual(self._count("auth_audit_logs"), 1)

    def test_create_failure_before_operation_audit_insert_rolls_back_key(self):
        original = self.manager._record_key_operation

        def fail_record(_cur, _operation):
            raise RuntimeError("injected audit persistence failure")

        with patch.object(self.manager, "_record_key_operation", side_effect=fail_record):
            with self.assertRaises(RuntimeError):
                self._create(idem="create-rollback-operation-0001")
        self.assertEqual(self._count("api_keys"), 0)
        self.assertEqual(self._count("auth_key_operations"), 0)
        self.assertEqual(self._count("auth_audit_logs"), 0)
        self.assertIsNotNone(original)

    def test_revoke_mutation_and_audit_are_atomic(self):
        created = self._create(idem="create-before-revoke-0001")
        key_id = created["result"]["key_id"]
        original = self.manager._record_key_operation

        with patch.object(
            self.manager, "_record_key_operation",
            side_effect=RuntimeError("injected audit insert failure"),
        ):
            with self.assertRaises(RuntimeError):
                self.manager.revoke_api_key_operation(
                    key_id=key_id,
                    organization_id="org_alpha",
                    tenant_id="tenant_alpha",
                    actor_key_id="key_actor",
                    idempotency_key="revoke-atomic-operation-0001",
                    route="/api/auth/keys/revoke",
                )

        row = self._rows("SELECT is_active FROM api_keys WHERE key_id = ?", (key_id,))
        self.assertEqual(row[0][0], 1)
        self.assertEqual(self._count("auth_key_operations"), 1)
        self.assertEqual(self._count("auth_audit_logs"), 1)
        self.assertIsNotNone(original)

    def test_revoke_retry_returns_original_committed_result(self):
        created = self._create(idem="create-before-revoke-0002")
        key_id = created["result"]["key_id"]
        kwargs = dict(
            key_id=key_id,
            organization_id="org_alpha",
            tenant_id="tenant_alpha",
            actor_key_id="key_actor",
            idempotency_key="revoke-idempotent-operation-0001",
            route="/api/auth/keys/revoke",
        )
        first = self.manager.revoke_api_key_operation(**kwargs)
        retry = self.manager.revoke_api_key_operation(**kwargs)

        self.assertEqual(first["operation_id"], retry["operation_id"])
        self.assertEqual(first["status"], "REVOKED")
        self.assertEqual(retry["status"], "REVOKED")
        self.assertTrue(retry["replayed"])
        self.assertEqual(self._count("auth_key_operations"), 2)
        self.assertEqual(self._count("auth_audit_logs"), 2)

    def test_revoke_commit_acknowledgement_loss_recovers_committed_result(self):
        created = self._create(idem="create-before-revoke-ack-loss-0001")
        key_id = created["result"]["key_id"]

        class CommitThenRaise:
            def __init__(self, connection):
                self.connection = connection

            def commit(self):
                self.connection.commit()
                raise sqlite3.OperationalError("simulated lost revoke commit acknowledgement")

            def __getattr__(self, name):
                return getattr(self.connection, name)

        real_get_connection = self.manager._get_connection
        calls = {"value": 0}

        def get_connection():
            calls["value"] += 1
            connection = real_get_connection()
            if calls["value"] == 1:
                return CommitThenRaise(connection)
            return connection

        kwargs = dict(
            key_id=key_id, organization_id="org_alpha", tenant_id="tenant_alpha",
            actor_key_id="key_actor",
            idempotency_key="revoke-commit-ack-loss-0001",
            route="/api/auth/keys/revoke",
        )
        with patch.object(self.manager, "_get_connection", side_effect=get_connection):
            result = self.manager.revoke_api_key_operation(**kwargs)

        self.assertEqual(result["status"], "REVOKED")
        self.assertTrue(result["replayed"])
        self.assertEqual(self._rows("SELECT is_active FROM api_keys WHERE key_id = ?", (key_id,))[0][0], 0)
        self.assertEqual(self._count("auth_key_operations"), 2)
        self.assertEqual(self._count("auth_audit_logs"), 2)
        retry = self.manager.revoke_api_key_operation(**kwargs)
        self.assertEqual(retry["operation_id"], result["operation_id"])
        self.assertEqual(self._count("auth_audit_logs"), 2)

    def test_rotation_prepare_retry_and_confirm_are_two_phase_and_idempotent(self):
        created = self._create(idem="create-before-rotate-0001")
        original = {
            "key_id": created["result"]["key_id"],
            "organization_id": "org_alpha",
            "project_id": "project_alpha",
            "tenant_id": "tenant_alpha",
            "name": "test-key",
            "scopes": ["memories:read", "memories:write"],
            "role": "developer",
            "is_active": True,
            "expires_at": created["result"]["expires_at"],
            "owner_id": "key_actor",
        }
        kwargs = dict(
            old=original,
            actor_key_id="key_actor",
            idempotency_key="rotate-idempotent-operation-0001",
            route="/api/auth/keys/rotate",
        )
        first = self.manager.rotate_api_key_operation(**kwargs)
        retry = self.manager.rotate_api_key_operation(**kwargs)

        self.assertEqual(first["operation_id"], retry["operation_id"])
        self.assertEqual(first["api_key"], retry["api_key"])
        self.assertEqual(first["status"], "PENDING_CONFIRMATION")
        self.assertTrue(retry["replayed"])
        replacement_id = first["result"]["key_id"]
        pending = self._rows(
            "SELECT key_id, is_active, expires_at FROM api_keys WHERE key_id IN (?, ?)",
            (original["key_id"], replacement_id),
        )
        pending_state = {row[0]: (row[1], row[2]) for row in pending}
        self.assertEqual(pending_state[original["key_id"]][0], 1)
        self.assertEqual(pending_state[replacement_id][0], 1)
        self.assertLessEqual(pending_state[replacement_id][1], time.time() + 86400.0)
        self.assertEqual(self._count("auth_key_operations"), 2)
        self.assertEqual(self._count("auth_audit_logs"), 2)

        confirm_kwargs = dict(
            operation_id=first["operation_id"],
            replacement_key_id=replacement_id,
            replacement_key_hash=SecurityManager.hash_secret(first["api_key"]),
            organization_id="org_alpha",
            tenant_id="tenant_alpha",
            route="/api/auth/keys/operations/confirm",
        )
        confirmed = self.manager.confirm_api_key_rotation_operation(**confirm_kwargs)
        confirmed_retry = self.manager.confirm_api_key_rotation_operation(**confirm_kwargs)
        self.assertEqual(confirmed["status"], "ROTATED")
        self.assertEqual(confirmed_retry["status"], "ROTATED")
        self.assertEqual(confirmed["operation_id"], confirmed_retry["operation_id"])

        states = self._rows(
            "SELECT key_id, is_active, expires_at FROM api_keys WHERE key_id IN (?, ?)",
            (original["key_id"], replacement_id),
        )
        state = {row[0]: (row[1], row[2]) for row in states}
        self.assertEqual(state[original["key_id"]][0], 0)
        self.assertEqual(state[replacement_id][0], 1)
        self.assertAlmostEqual(
            state[replacement_id][1], original["expires_at"], delta=0.001
        )
        audit = self._rows(
            "SELECT outcome FROM auth_audit_logs WHERE operation_id = ? ORDER BY timestamp",
            (first["operation_id"],),
        )
        self.assertEqual(
            [row[0] for row in audit],
            ["API_KEY_ROTATE:PENDING_CONFIRMATION", "API_KEY_ROTATE:ROTATED"],
        )
        self.assertEqual(self._count("auth_key_operations"), 2)
        self.assertEqual(self._count("auth_audit_logs"), 3)

    def test_rotation_confirmation_audit_insert_failure_rolls_back_key_transition(self):
        created = self._create(idem="create-before-confirm-audit-failure-0001")
        old = dict(created["result"])
        old["is_active"] = True
        pending = self.manager.rotate_api_key_operation(
            old=old,
            actor_key_id="key_actor",
            idempotency_key="rotate-before-confirm-audit-failure-0001",
            route="/api/auth/keys/rotate",
        )
        replacement_id = pending["result"]["key_id"]
        confirm_kwargs = {
            "operation_id": pending["operation_id"],
            "replacement_key_id": replacement_id,
            "replacement_key_hash": SecurityManager.hash_secret(pending["api_key"]),
            "organization_id": "org_alpha",
            "tenant_id": "tenant_alpha",
            "route": "/api/auth/keys/operations/confirm",
        }

        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """
                CREATE TRIGGER reject_rotation_confirmation_audit
                BEFORE INSERT ON auth_audit_logs
                WHEN NEW.action = 'API_KEY_ROTATE'
                 AND NEW.outcome = 'API_KEY_ROTATE:ROTATED'
                BEGIN
                    SELECT RAISE(ABORT, 'injected rotation confirmation audit failure');
                END
                """
            )
            conn.commit()
        finally:
            conn.close()

        try:
            with self.assertRaisesRegex(
                sqlite3.Error, "injected rotation confirmation audit failure"
            ):
                self.manager.confirm_api_key_rotation_operation(**confirm_kwargs)

            states = self._rows(
                "SELECT key_id, is_active FROM api_keys WHERE key_id IN (?, ?)",
                (old["key_id"], replacement_id),
            )
            self.assertEqual(
                {row[0]: row[1] for row in states},
                {old["key_id"]: 1, replacement_id: 1},
            )
            operation = self._rows(
                "SELECT outcome, secret_ciphertext FROM auth_key_operations "
                "WHERE operation_id = ?",
                (pending["operation_id"],),
            )[0]
            self.assertEqual(operation[0], "PENDING_CONFIRMATION")
            self.assertIsNotNone(operation[1])
            self.assertEqual(
                self._rows(
                    "SELECT outcome FROM auth_audit_logs "
                    "WHERE operation_id = ? ORDER BY timestamp, id",
                    (pending["operation_id"],),
                ),
                [("API_KEY_ROTATE:PENDING_CONFIRMATION",)],
            )
        finally:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute(
                    "DROP TRIGGER IF EXISTS reject_rotation_confirmation_audit"
                )
                conn.commit()
            finally:
                conn.close()

        recovered = self.manager.confirm_api_key_rotation_operation(**confirm_kwargs)
        self.assertEqual(recovered["status"], "ROTATED")
        final_states = self._rows(
            "SELECT key_id, is_active FROM api_keys WHERE key_id IN (?, ?)",
            (old["key_id"], replacement_id),
        )
        self.assertEqual(
            {row[0]: row[1] for row in final_states},
            {old["key_id"]: 0, replacement_id: 1},
        )
        operation = self._rows(
            "SELECT outcome, secret_ciphertext FROM auth_key_operations "
            "WHERE operation_id = ?",
            (pending["operation_id"],),
        )[0]
        self.assertEqual(operation[0], "ROTATED")
        self.assertIsNone(operation[1])
        self.assertEqual(
            self._rows(
                "SELECT outcome FROM auth_audit_logs "
                "WHERE operation_id = ? ORDER BY timestamp, id",
                (pending["operation_id"],),
            ),
            [
                ("API_KEY_ROTATE:PENDING_CONFIRMATION",),
                ("API_KEY_ROTATE:ROTATED",),
            ],
        )

    def test_only_one_pending_rotation_can_exist_for_a_target_key(self):
        created = self._create(idem="create-before-competing-rotations-0001")
        old = {
            "key_id": created["result"]["key_id"],
            "organization_id": "org_alpha",
            "project_id": "project_alpha",
            "tenant_id": "tenant_alpha",
            "name": "test-key",
            "scopes": ["memories:read"],
            "role": "developer",
            "is_active": True,
            "expires_at": created["result"]["expires_at"],
            "owner_id": "key_actor",
        }
        first = self.manager.rotate_api_key_operation(
            old=old, actor_key_id="key_actor",
            idempotency_key="rotate-unique-target-operation-0001",
            route="/api/auth/keys/rotate",
        )
        with self.assertRaises(APIKeyOperationConflict):
            self.manager.rotate_api_key_operation(
                old=old, actor_key_id="other_actor",
                idempotency_key="rotate-unique-target-operation-0002",
                route="/api/auth/keys/rotate",
            )
        self.assertEqual(
            self._rows(
                "SELECT count(*) FROM auth_key_operations "
                "WHERE action = 'API_KEY_ROTATE' AND outcome = 'PENDING_CONFIRMATION' "
                "AND target_key_id = ?",
                (old["key_id"],),
            )[0][0],
            1,
        )
        self.assertEqual(self._count("api_keys"), 2)
        self.assertEqual(first["status"], "PENDING_CONFIRMATION")

    def test_concurrent_rotations_create_only_one_pending_replacement(self):
        created = self._create(idem="create-before-concurrent-rotate-0001")
        old = {
            "key_id": created["result"]["key_id"],
            "organization_id": "org_alpha",
            "project_id": "project_org_alpha",
            "tenant_id": "tenant_alpha",
            "name": "test-key",
            "scopes": ["memories:read"],
            "role": "developer",
            "is_active": True,
            "expires_at": created["result"]["expires_at"],
            "owner_id": "key_actor",
        }

        def rotate(index):
            try:
                return self.manager.rotate_api_key_operation(
                    old=old,
                    actor_key_id="key_actor",
                    idempotency_key=f"sqlite-concurrent-rotation-{index:016d}",
                    route="/api/auth/keys/rotate",
                )
            except APIKeyOperationConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(rotate, (1, 2)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(
            self._rows(
                "SELECT count(*) FROM auth_key_operations "
                "WHERE target_key_id = ? AND outcome = 'PENDING_CONFIRMATION'",
                (old["key_id"],),
            )[0][0],
            1,
        )
        self.assertEqual(self._count("api_keys"), 2)

    def test_new_rotation_expires_stale_pending_replacement_first(self):
        created = self._create(idem="create-before-expired-rotation-0001")
        old = {
            "key_id": created["result"]["key_id"],
            "organization_id": "org_alpha",
            "project_id": "project_org_alpha",
            "tenant_id": "tenant_alpha",
            "name": "test-key",
            "scopes": ["memories:read"],
            "role": "developer",
            "is_active": True,
            "expires_at": created["result"]["expires_at"],
            "owner_id": "key_actor",
        }
        first = self.manager.rotate_api_key_operation(
            old=old, actor_key_id="key_actor",
            idempotency_key="rotate-stale-pending-0000001",
            route="/api/auth/keys/rotate",
        )
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE auth_key_operations SET secret_expires_at = 1 WHERE operation_id = ?",
                (first["operation_id"],),
            )
            conn.commit()
        finally:
            conn.close()

        second = self.manager.rotate_api_key_operation(
            old=old, actor_key_id="key_actor",
            idempotency_key="rotate-after-expiry-0000001",
            route="/api/auth/keys/rotate",
        )
        self.assertNotEqual(first["operation_id"], second["operation_id"])
        self.assertEqual(
            self._rows(
                "SELECT outcome FROM auth_key_operations WHERE operation_id = ?",
                (first["operation_id"],),
            )[0][0],
            "EXPIRED",
        )
        self.assertEqual(
            self._rows(
                "SELECT is_active FROM api_keys WHERE key_id = ?",
                (first["result"]["key_id"],),
            )[0][0],
            0,
        )
        self.assertEqual(
            self._rows(
                "SELECT is_active FROM api_keys WHERE key_id = ?",
                (old["key_id"],),
            )[0][0],
            1,
        )
        self.assertEqual(
            self._rows(
                "SELECT count(*) FROM auth_key_operations "
                "WHERE target_key_id = ? AND outcome = 'PENDING_CONFIRMATION'",
                (old["key_id"],),
            )[0][0],
            1,
        )

    def test_rotation_prepare_commit_acknowledgement_loss_recovers_same_secret(self):
        created = self._create(idem="create-before-rotate-ack-loss-0001")
        old = {
            "key_id": created["result"]["key_id"],
            "organization_id": "org_alpha",
            "project_id": "project_alpha",
            "tenant_id": "tenant_alpha",
            "name": "test-key",
            "scopes": ["memories:read", "memories:write"],
            "role": "developer",
            "is_active": True,
            "expires_at": created["result"]["expires_at"],
            "owner_id": "key_actor",
        }

        class CommitThenRaise:
            def __init__(self, connection):
                self.connection = connection

            def commit(self):
                self.connection.commit()
                raise sqlite3.OperationalError("simulated lost rotation commit acknowledgement")

            def __getattr__(self, name):
                return getattr(self.connection, name)

        real_get_connection = self.manager._get_connection
        calls = {"value": 0}

        def get_connection():
            calls["value"] += 1
            connection = real_get_connection()
            # Rotation preflight is connection one; the mutation is connection two.
            if calls["value"] == 2:
                return CommitThenRaise(connection)
            return connection

        kwargs = dict(
            old=old, actor_key_id="key_actor",
            idempotency_key="rotate-commit-ack-loss-0001",
            route="/api/auth/keys/rotate",
        )
        with patch.object(self.manager, "_get_connection", side_effect=get_connection):
            result = self.manager.rotate_api_key_operation(**kwargs)

        self.assertEqual(result["status"], "PENDING_CONFIRMATION")
        self.assertTrue(result["replayed"])
        self.assertTrue(result["api_key"].startswith("syn_live_key_"))
        self.assertEqual(self._count("api_keys"), 2)
        self.assertEqual(self._count("auth_key_operations"), 2)
        self.assertEqual(self._count("auth_audit_logs"), 2)
        retry = self.manager.rotate_api_key_operation(**kwargs)
        self.assertEqual(retry["operation_id"], result["operation_id"])
        self.assertEqual(retry["api_key"], result["api_key"])
        self.assertEqual(self._count("auth_audit_logs"), 2)

    def test_rotation_confirmation_requires_exact_replacement_key_hash(self):
        created = self._create(idem="create-before-rotate-proof-0001")
        old = {
            "key_id": created["result"]["key_id"],
            "organization_id": "org_alpha",
            "project_id": "project_alpha",
            "tenant_id": "tenant_alpha",
            "name": "test-key",
            "scopes": ["memories:read"],
            "role": "developer",
            "is_active": True,
            "expires_at": created["result"]["expires_at"],
            "owner_id": "key_actor",
        }
        pending = self.manager.rotate_api_key_operation(
            old=old, actor_key_id="key_actor",
            idempotency_key="rotate-proof-operation-0001",
            route="/api/auth/keys/rotate",
        )
        with self.assertRaises(PermissionError):
            self.manager.confirm_api_key_rotation_operation(
                operation_id=pending["operation_id"],
                replacement_key_id=pending["result"]["key_id"],
                replacement_key_hash="0" * 64,
                organization_id="org_alpha",
                tenant_id="tenant_alpha",
                route="/api/auth/keys/operations/confirm",
            )
        states = self._rows(
            "SELECT key_id, is_active FROM api_keys WHERE key_id IN (?, ?)",
            (old["key_id"], pending["result"]["key_id"]),
        )
        self.assertEqual({row[0]: row[1] for row in states}, {
            old["key_id"]: 1,
            pending["result"]["key_id"]: 1,
        })
        self.assertEqual(
            self._rows(
                "SELECT outcome FROM auth_key_operations WHERE operation_id = ?",
                (pending["operation_id"],),
            )[0][0],
            "PENDING_CONFIRMATION",
        )

    def test_expired_pending_rotation_revokes_replacement_but_keeps_old_key(self):
        created = self._create(idem="create-before-rotate-expiry-0001")
        old = {
            "key_id": created["result"]["key_id"],
            "organization_id": "org_alpha",
            "project_id": "project_alpha",
            "tenant_id": "tenant_alpha",
            "name": "test-key",
            "scopes": ["memories:read"],
            "role": "developer",
            "is_active": True,
            "expires_at": created["result"]["expires_at"],
            "owner_id": "key_actor",
        }
        kwargs = dict(
            old=old,
            actor_key_id="key_actor",
            idempotency_key="rotate-expiry-operation-0001",
            route="/api/auth/keys/rotate",
        )
        pending = self.manager.rotate_api_key_operation(**kwargs)
        replacement_id = pending["result"]["key_id"]
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE auth_key_operations SET secret_expires_at = 1 WHERE operation_id = ?",
                (pending["operation_id"],),
            )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(APIKeyOperationRecoveryExpired):
            self.manager.rotate_api_key_operation(**kwargs)

        states = self._rows(
            "SELECT key_id, is_active FROM api_keys WHERE key_id IN (?, ?)",
            (old["key_id"], replacement_id),
        )
        state = {row[0]: row[1] for row in states}
        self.assertEqual(state[old["key_id"]], 1)
        self.assertEqual(state[replacement_id], 0)
        self.assertEqual(
            self._rows(
                "SELECT outcome FROM auth_key_operations WHERE operation_id = ?",
                (pending["operation_id"],),
            )[0][0],
            "EXPIRED",
        )
        self.assertEqual(
            self._rows(
                "SELECT outcome FROM auth_audit_logs WHERE operation_id = ?",
                (pending["operation_id"],),
            )[0][0],
            "API_KEY_ROTATE:EXPIRED",
        )

    def test_rotation_audit_failure_rolls_back_both_key_changes(self):
        created = self._create(idem="create-before-rotate-0002")
        original = {
            "key_id": created["result"]["key_id"],
            "organization_id": "org_alpha",
            "project_id": "project_alpha",
            "tenant_id": "tenant_alpha",
            "name": "test-key",
            "scopes": ["memories:read"],
            "role": "developer",
            "is_active": True,
            "expires_at": created["result"]["expires_at"],
            "owner_id": "key_actor",
        }
        with patch.object(
            self.manager, "_record_key_operation",
            side_effect=RuntimeError("injected audit insert failure"),
        ):
            with self.assertRaises(RuntimeError):
                self.manager.rotate_api_key_operation(
                    old=original,
                    actor_key_id="key_actor",
                    idempotency_key="rotate-atomic-operation-0001",
                    route="/api/auth/keys/rotate",
                )
        states = self._rows("SELECT key_id, is_active FROM api_keys")
        self.assertEqual(len(states), 1)
        self.assertEqual(states[0][1], 1)
        self.assertEqual(self._count("auth_key_operations"), 1)
        self.assertEqual(self._count("auth_audit_logs"), 1)

    def test_commit_acknowledgement_loss_recovers_committed_create(self):
        class CommitThenRaise:
            def __init__(self, connection):
                self.connection = connection

            def commit(self):
                self.connection.commit()
                raise sqlite3.OperationalError("simulated lost commit acknowledgement")

            def __getattr__(self, name):
                return getattr(self.connection, name)

        real_get_connection = self.manager._get_connection
        call_count = {"value": 0}

        def get_connection():
            call_count["value"] += 1
            connection = real_get_connection()
            # First connection is the idempotency preflight; wrap the mutation connection.
            if call_count["value"] == 2:
                return CommitThenRaise(connection)
            return connection

        with patch.object(self.manager, "_get_connection", side_effect=get_connection):
            result = self._create(idem="commit-ack-loss-operation-0001")

        self.assertTrue(result["replayed"])
        self.assertTrue(result["api_key"].startswith("syn_live_key_"))
        self.assertEqual(self._count("api_keys"), 1)
        self.assertEqual(self._count("auth_key_operations"), 1)
        self.assertEqual(self._count("auth_audit_logs"), 1)

    def test_rotation_confirmation_commit_acknowledgement_loss_is_retryable(self):
        created = self._create(idem="create-before-confirm-ack-loss-0001")
        old = {
            "key_id": created["result"]["key_id"],
            "organization_id": "org_alpha",
            "project_id": "project_alpha",
            "tenant_id": "tenant_alpha",
            "name": "test-key",
            "scopes": ["memories:read", "memories:write"],
            "role": "developer",
            "is_active": True,
            "expires_at": created["result"]["expires_at"],
            "owner_id": "key_actor",
        }
        pending = self.manager.rotate_api_key_operation(
            old=old, actor_key_id="key_actor",
            idempotency_key="rotate-before-confirm-ack-loss-0001",
            route="/api/auth/keys/rotate",
        )
        replacement_id = pending["result"]["key_id"]
        confirm_kwargs = dict(
            operation_id=pending["operation_id"],
            replacement_key_id=replacement_id,
            replacement_key_hash=SecurityManager.hash_secret(pending["api_key"]),
            organization_id="org_alpha", tenant_id="tenant_alpha",
            route="/api/auth/keys/operations/confirm",
        )

        class CommitThenRaise:
            def __init__(self, connection):
                self.connection = connection

            def commit(self):
                self.connection.commit()
                raise sqlite3.OperationalError("simulated lost confirmation commit acknowledgement")

            def __getattr__(self, name):
                return getattr(self.connection, name)

        real_get_connection = self.manager._get_connection
        calls = {"value": 0}

        def get_connection():
            calls["value"] += 1
            connection = real_get_connection()
            if calls["value"] == 1:
                return CommitThenRaise(connection)
            return connection

        with patch.object(self.manager, "_get_connection", side_effect=get_connection):
            with self.assertRaisesRegex(sqlite3.OperationalError, "lost confirmation commit acknowledgement"):
                self.manager.confirm_api_key_rotation_operation(**confirm_kwargs)

        result = self.manager.confirm_api_key_rotation_operation(**confirm_kwargs)
        self.assertEqual(result["status"], "ROTATED")
        states = self._rows(
            "SELECT key_id, is_active FROM api_keys WHERE key_id IN (?, ?)",
            (old["key_id"], replacement_id),
        )
        self.assertEqual({row[0]: row[1] for row in states}, {old["key_id"]: 0, replacement_id: 1})
        self.assertEqual(
            self._rows("SELECT outcome FROM auth_key_operations WHERE operation_id = ?", (pending["operation_id"],))[0][0],
            "ROTATED",
        )
        self.assertEqual(
            self._rows("SELECT count(*) FROM auth_audit_logs WHERE operation_id = ?", (pending["operation_id"],))[0][0],
            2,
        )

    def test_fail_closed_audit_pruning_requires_actor_and_event(self):
        self._create(idem="create-before-prune-guard-0001")
        before = self._count("auth_audit_logs")
        with self.assertRaisesRegex(PermissionError, "authenticated actor"):
            self.manager.prune_audit_logs(
                older_than_seconds=0, tenant_id="tenant_alpha"
            )
        self.assertEqual(self._count("auth_audit_logs"), before)
        self.assertEqual(self._count("auth_key_operations"), 1)

    def test_audit_pruning_and_its_audit_event_are_atomic(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO auth_audit_logs "
                "(id, timestamp, key_id, tenant_id, route, action, outcome, client_ip, metadata_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "old-audit-row", 1.0, "old-actor", "tenant_alpha",
                    "/old", "MEMORY_ACCESS", "SUCCESS", None, None,
                ),
            )
            conn.execute("""
                CREATE TRIGGER reject_prune_audit
                BEFORE INSERT ON auth_audit_logs
                WHEN NEW.action = 'AUDIT_RETENTION_PRUNE'
                BEGIN
                    SELECT RAISE(ABORT, 'injected prune audit failure');
                END
            """)
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(sqlite3.IntegrityError):
            self.manager.prune_audit_logs(
                older_than_seconds=0,
                tenant_id="tenant_alpha",
                actor_key_id="key_audit_admin",
                route="/api/auth/audit/prune",
            )
        self.assertEqual(
            self._rows("SELECT count(*) FROM auth_audit_logs WHERE id = 'old-audit-row'")[0][0],
            1,
        )
        self.assertEqual(
            self._rows(
                "SELECT count(*) FROM auth_audit_logs WHERE action = 'AUDIT_RETENTION_PRUNE'"
            )[0][0],
            0,
        )

        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("DROP TRIGGER reject_prune_audit")
            conn.commit()
        finally:
            conn.close()
        deleted = self.manager.prune_audit_logs(
            older_than_seconds=0,
            tenant_id="tenant_alpha",
            actor_key_id="key_audit_admin",
            route="/api/auth/audit/prune",
        )
        self.assertEqual(deleted, 1)
        self.assertEqual(
            self._rows("SELECT count(*) FROM auth_audit_logs WHERE id = 'old-audit-row'")[0][0],
            0,
        )
        self.assertEqual(
            self._rows(
                "SELECT count(*) FROM auth_audit_logs "
                "WHERE action = 'AUDIT_RETENTION_PRUNE' AND key_id = 'key_audit_admin'"
            )[0][0],
            1,
        )

    def test_recovery_envelope_authenticates_tenant_context(self):
        first = self._create(idem="create-aad-tenant-binding-0001")
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM auth_key_operations WHERE operation_id = ?",
                (first["operation_id"],),
            ).fetchone()
            operation = dict(row)
        finally:
            conn.close()
        operation["tenant_id"] = "tenant_other"
        with self.assertRaisesRegex(RuntimeError, "envelope failed authentication"):
            self.manager._decrypt_operation_secret(operation)
        self.assertEqual(self._count("api_keys"), 1)
        self.assertEqual(self._count("auth_key_operations"), 1)

    def test_recovery_key_material_mismatch_fails_closed_without_regeneration(self):
        first = self._create(idem="create-recovery-key-material-0001")
        with patch.dict(os.environ, {"SYNAPSE_API_KEY_RECOVERY_KEY": "33" * 32}):
            with self.assertRaisesRegex(RuntimeError, "envelope failed authentication"):
                self._create(idem="create-recovery-key-material-0001")
        self.assertEqual(self._count("api_keys"), 1)
        self.assertEqual(self._count("auth_key_operations"), 1)
        self.assertEqual(self._count("auth_audit_logs"), 1)

    def test_recovery_key_version_mismatch_fails_closed_without_regeneration(self):
        first = self._create(idem="create-recovery-key-version-0001")
        with patch.dict(os.environ, {"SYNAPSE_API_KEY_RECOVERY_KEY_ID": "test-v2"}):
            with self.assertRaisesRegex(RuntimeError, "key version is unavailable"):
                self._create(idem="create-recovery-key-version-0001")
        self.assertEqual(self._count("api_keys"), 1)
        self.assertEqual(self._count("auth_key_operations"), 1)
        self.assertEqual(self._count("auth_audit_logs"), 1)

    def test_recovery_keyring_replays_old_envelopes_and_uses_new_active_key(self):
        original = self._create(idem="create-recovery-keyring-old-0001")
        ring = "test-v2:" + "22" * 32 + ",test-v1:" + "11" * 32
        with patch.dict(os.environ, {"SYNAPSE_API_KEY_RECOVERY_KEYS": ring}):
            replay = self._create(idem="create-recovery-keyring-old-0001")
            created = self._create(idem="create-recovery-keyring-new-0001")
        self.assertEqual(original["api_key"], replay["api_key"])
        self.assertTrue(replay["replayed"])
        old_id = self._rows("SELECT secret_key_id FROM auth_key_operations WHERE operation_id = ?", (original["operation_id"],))[0][0]
        new_id = self._rows("SELECT secret_key_id FROM auth_key_operations WHERE operation_id = ?", (created["operation_id"],))[0][0]
        self.assertEqual(old_id, "test-v1")
        self.assertEqual(new_id, "test-v2")
        with patch.dict(os.environ, {"SYNAPSE_API_KEY_RECOVERY_KEYS": "test-v2:" + "22" * 32}):
            with self.assertRaisesRegex(RuntimeError, "key version is unavailable"):
                self._create(idem="create-recovery-keyring-old-0001")
        self.assertEqual(self._count("api_keys"), 2)
        self.assertEqual(self._count("auth_key_operations"), 2)

    def test_recovery_keyring_rejects_malformed_duplicate_or_oversized_rings(self):
        invalid_rings = (
            "missing-separator",
            "test-v1:" + "11" * 32 + ",test-v1:" + "22" * 32,
            "test-v1:" + "11" * 32 + ",test-v2:" + "11" * 32,
            "test-v1:" + "11" * 31,
            ",".join(f"v{i}:" + f"{i:02x}" * 32 for i in range(1, 10)),
        )
        for ring in invalid_rings:
            with self.subTest(ring=ring[:32]):
                with patch.dict(os.environ, {"SYNAPSE_API_KEY_RECOVERY_KEYS": ring}):
                    with self.assertRaises(RuntimeError):
                        SecurityManager._operation_recovery_keys()
    def test_missing_recovery_key_fails_before_any_lifecycle_write(self):
        with patch.dict(os.environ, {"SYNAPSE_API_KEY_RECOVERY_KEY": ""}):
            with self.assertRaisesRegex(RuntimeError, "32-byte hexadecimal secret"):
                self._create(idem="create-missing-recovery-key-0001")
        self.assertEqual(self._count("api_keys"), 0)
        self.assertEqual(self._count("auth_key_operations"), 0)
        self.assertEqual(self._count("auth_audit_logs"), 0)

    def test_tampered_recovery_ciphertext_fails_closed_without_new_key(self):
        first = self._create(idem="create-tampered-envelope-0001")
        ciphertext = self._rows(
            "SELECT secret_ciphertext FROM auth_key_operations WHERE operation_id = ?",
            (first["operation_id"],),
        )[0][0]
        raw = bytearray(base64.urlsafe_b64decode(ciphertext.encode("ascii")))
        raw[0] ^= 0x01
        tampered = base64.urlsafe_b64encode(bytes(raw)).decode("ascii")
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE auth_key_operations SET secret_ciphertext = ? WHERE operation_id = ?",
                (tampered, first["operation_id"]),
            )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaisesRegex(RuntimeError, "envelope failed authentication"):
            self._create(idem="create-tampered-envelope-0001")
        self.assertEqual(self._count("api_keys"), 1)
        self.assertEqual(self._count("auth_key_operations"), 1)
        self.assertEqual(self._count("auth_audit_logs"), 1)

    def test_response_construction_failure_after_commit_is_recoverable(self):
        original = self.manager._operation_response

        def fail_initial_response(operation, *, replayed, include_secret):
            if not replayed:
                raise RuntimeError("injected response construction failure")
            return original(operation, replayed=replayed, include_secret=include_secret)

        with patch.object(
            self.manager, "_operation_response", side_effect=fail_initial_response
        ):
            with self.assertRaisesRegex(RuntimeError, "response construction failure"):
                self._create(idem="create-response-loss-operation-0001")

        recovered = self._create(idem="create-response-loss-operation-0001")
        self.assertTrue(recovered["replayed"])
        self.assertEqual(self._count("api_keys"), 1)
        self.assertEqual(self._count("auth_key_operations"), 1)
        self.assertEqual(self._count("auth_audit_logs"), 1)

    def test_rotation_response_construction_failure_after_commit_recovers_after_restart(self):
        created = self._create(idem="create-before-rotate-response-failure-0001")
        old = dict(created["result"])
        old["is_active"] = True
        idempotency_key = "rotate-response-failure-restart-0001"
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
                    actor_key_id="key_actor",
                    idempotency_key=idempotency_key,
                    route="/api/auth/keys/rotate",
                )

        # A new manager instance models process restart. The committed encrypted
        # envelope must recover the same replacement credential, not mint a new one.
        self.manager.close()
        self.manager = SecurityManager(self.db_path, fail_closed=True)
        recovered = self.manager.rotate_api_key_operation(
            old=old,
            actor_key_id="key_actor",
            idempotency_key=idempotency_key,
            route="/api/auth/keys/rotate",
        )
        self.assertTrue(recovered["replayed"])
        self.assertEqual(recovered["status"], "PENDING_CONFIRMATION")
        replacement_id = recovered["result"]["key_id"]
        stored_hash = self._rows(
            "SELECT key_hash FROM api_keys WHERE key_id = ?", (replacement_id,)
        )[0][0]
        self.assertEqual(stored_hash, SecurityManager.hash_secret(recovered["api_key"]))
        self.assertEqual(
            self._rows(
                "SELECT count(*) FROM auth_key_operations "
                "WHERE actor_key_id = ? AND idempotency_hash = ?",
                ("key_actor", SecurityManager._idempotency_digest(idempotency_key)),
            )[0][0],
            1,
        )
        self.assertEqual(
            self._rows(
                "SELECT count(*) FROM auth_audit_logs WHERE operation_id = ?",
                (recovered["operation_id"],),
            )[0][0],
            1,
        )
        states = self._rows(
            "SELECT key_id, is_active FROM api_keys WHERE key_id IN (?, ?)",
            (old["key_id"], replacement_id),
        )
        self.assertEqual(
            {row[0]: row[1] for row in states},
            {old["key_id"]: 1, replacement_id: 1},
        )

    def test_periodic_purge_clears_abandoned_expired_create_envelope(self):
        created = self._create(idem="create-abandoned-expiry-purge-0001")
        operation_id = created["operation_id"]
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE auth_key_operations SET secret_expires_at = 1 WHERE operation_id = ?",
                (operation_id,),
            )
            conn.commit()
        finally:
            conn.close()

        self.assertEqual(self.manager.purge_expired_api_key_recovery_secrets(), 1)
        operation = self._rows(
            "SELECT secret_key_id, secret_nonce, secret_ciphertext, secret_expires_at, outcome "
            "FROM auth_key_operations WHERE operation_id = ?",
            (operation_id,),
        )[0]
        self.assertEqual(operation, (None, None, None, None, "CREATED"))
        self.assertEqual(
            self._rows(
                "SELECT count(*) FROM auth_audit_logs WHERE operation_id = ? "
                "AND outcome = 'API_KEY_CREATE:RECOVERY_EXPIRED'",
                (operation_id,),
            )[0][0],
            1,
        )
        self.assertEqual(self.manager.purge_expired_api_key_recovery_secrets(), 0)
        self.assertEqual(self._count("api_keys"), 1)

    def test_periodic_purge_expires_pending_rotation_and_keeps_original_active(self):
        created = self._create(idem="create-before-rotation-purge-0001")
        old = created["result"]
        old_record = {
            "key_id": old["key_id"],
            "organization_id": old["organization_id"],
            "project_id": old["project_id"],
            "tenant_id": old["tenant_id"],
            "name": old["name"],
            "scopes": old["scopes"],
            "role": old["role"],
            "is_active": True,
            "expires_at": old["expires_at"],
            "owner_id": old["owner_id"],
        }
        pending = self.manager.rotate_api_key_operation(
            old=old_record,
            actor_key_id="key_actor",
            idempotency_key="rotate-abandoned-expiry-purge-0001",
            route="/api/auth/keys/rotate",
        )
        operation_id = pending["operation_id"]
        replacement_id = pending["result"]["key_id"]
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE auth_key_operations SET secret_expires_at = 1 WHERE operation_id = ?",
                (operation_id,),
            )
            conn.commit()
        finally:
            conn.close()

        self.assertEqual(self.manager.purge_expired_api_key_recovery_secrets(), 1)
        states = dict(self._rows(
            "SELECT key_id, is_active FROM api_keys WHERE key_id IN (?, ?)",
            (old["key_id"], replacement_id),
        ))
        self.assertEqual(states, {old["key_id"]: 1, replacement_id: 0})
        operation = self._rows(
            "SELECT outcome, secret_ciphertext, secret_key_id, secret_nonce "
            "FROM auth_key_operations WHERE operation_id = ?",
            (operation_id,),
        )[0]
        self.assertEqual(operation, ("EXPIRED", None, None, None))
        self.assertEqual(
            self._rows(
                "SELECT count(*) FROM auth_audit_logs WHERE operation_id = ? "
                "AND outcome = 'API_KEY_ROTATE:EXPIRED'",
                (operation_id,),
            )[0][0],
            1,
        )
        self.assertEqual(self.manager.purge_expired_api_key_recovery_secrets(), 0)

    def test_periodic_purge_respects_one_shared_batch_across_create_and_rotate(self):
        create_operation_ids = []
        rotation_operation_ids = []
        for index in range(2):
            created = self._create(
                idem=f"create-purge-budget-{index:016d}",
                name=f"purge-budget-key-{index}",
            )
            create_operation_ids.append(created["operation_id"])
            result = created["result"]
            old = {
                "key_id": result["key_id"],
                "organization_id": result["organization_id"],
                "project_id": result["project_id"],
                "tenant_id": result["tenant_id"],
                "name": result["name"],
                "scopes": result["scopes"],
                "role": result["role"],
                "is_active": True,
                "expires_at": result["expires_at"],
                "owner_id": result["owner_id"],
            }
            pending = self.manager.rotate_api_key_operation(
                old=old,
                actor_key_id="key_actor",
                idempotency_key=f"rotate-purge-budget-{index:016d}",
                route="/api/auth/keys/rotate",
            )
            rotation_operation_ids.append(pending["operation_id"])

        operation_ids = create_operation_ids + rotation_operation_ids
        placeholders = ",".join("?" for _ in operation_ids)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE auth_key_operations SET secret_expires_at = 1 "
                f"WHERE operation_id IN ({placeholders})",
                operation_ids,
            )
            conn.commit()
        finally:
            conn.close()

        # Two CREATE rows consume the reserved half; only one ROTATE row may
        # consume the remaining slot in this call.
        self.assertEqual(
            self.manager.purge_expired_api_key_recovery_secrets(batch_size=3), 3
        )
        outcomes = dict(self._rows(
            f"SELECT operation_id, outcome FROM auth_key_operations "
            f"WHERE operation_id IN ({placeholders})",
            operation_ids,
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
        self.assertEqual(
            self._rows(
                f"SELECT count(*) FROM auth_audit_logs WHERE operation_id IN ({placeholders})",
                operation_ids,
            )[0][0],
            8,
        )

    def test_periodic_purge_respects_one_total_batch_across_create_and_rotation(self):
        created = self._create(idem="create-before-mixed-purge-batch-0001")
        old = created["result"]
        old_record = {
            "key_id": old["key_id"],
            "organization_id": old["organization_id"],
            "project_id": old["project_id"],
            "tenant_id": old["tenant_id"],
            "name": old["name"],
            "scopes": old["scopes"],
            "role": old["role"],
            "is_active": True,
            "expires_at": old["expires_at"],
            "owner_id": old["owner_id"],
        }
        pending = self.manager.rotate_api_key_operation(
            old=old_record,
            actor_key_id="key_actor",
            idempotency_key="rotate-before-mixed-purge-batch-0001",
            route="/api/auth/keys/rotate",
        )
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executemany(
                "UPDATE auth_key_operations SET secret_expires_at = 1 WHERE operation_id = ?",
                [(created["operation_id"],), (pending["operation_id"],)],
            )
            conn.commit()
        finally:
            conn.close()

        self.assertEqual(
            self.manager.purge_expired_api_key_recovery_secrets(batch_size=1), 1
        )
        create_envelope = self._rows(
            "SELECT secret_ciphertext FROM auth_key_operations WHERE operation_id = ?",
            (created["operation_id"],),
        )[0][0]
        rotation_state = self._rows(
            "SELECT outcome, secret_ciphertext FROM auth_key_operations WHERE operation_id = ?",
            (pending["operation_id"],),
        )[0]
        self.assertIsNone(create_envelope)
        self.assertEqual(rotation_state[0], "PENDING_CONFIRMATION")
        self.assertIsNotNone(rotation_state[1])

        self.assertEqual(
            self.manager.purge_expired_api_key_recovery_secrets(batch_size=1), 1
        )
        rotation_state = self._rows(
            "SELECT outcome, secret_ciphertext FROM auth_key_operations WHERE operation_id = ?",
            (pending["operation_id"],),
        )[0]
        self.assertEqual(rotation_state, ("EXPIRED", None))
        self.assertEqual(
            self._rows(
                "SELECT count(*) FROM auth_audit_logs WHERE operation_id IN (?, ?)",
                (created["operation_id"], pending["operation_id"]),
            )[0][0],
            4,
        )

    def test_periodic_purge_rejects_unbounded_batch_size(self):
        for invalid in (True, 0, -1, 1001, 1.5):
            with self.subTest(batch_size=invalid):
                with self.assertRaisesRegex(ValueError, "batch_size"):
                    self.manager.purge_expired_api_key_recovery_secrets(invalid)

    def test_expired_secret_is_not_returned_or_regenerated(self):
        first = self._create(idem="create-expiry-operation-0001")
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE auth_key_operations SET secret_expires_at = 1 WHERE operation_id = ?",
                (first["operation_id"],),
            )
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(APIKeyOperationRecoveryExpired):
            self._create(idem="create-expiry-operation-0001")
        self.assertEqual(self._count("api_keys"), 1)
        self.assertEqual(self._count("auth_key_operations"), 1)
        self.assertIsNone(
            self._rows(
                "SELECT secret_ciphertext FROM auth_key_operations WHERE operation_id = ?",
                (first["operation_id"],),
            )[0][0]
        )
        self.assertEqual(
            self._rows(
                "SELECT count(*) FROM auth_audit_logs "
                "WHERE operation_id = ? AND outcome = 'API_KEY_CREATE:RECOVERY_EXPIRED'",
                (first["operation_id"],),
            )[0][0],
            1,
        )

    def test_concurrent_duplicate_create_is_single_operation(self):
        def create_one(_):
            return self._create(idem="concurrent-create-operation-0001")

        with ThreadPoolExecutor(max_workers=6) as executor:
            results = list(executor.map(create_one, range(6)))
        self.assertEqual(len({item["operation_id"] for item in results}), 1)
        self.assertEqual(len({item["api_key"] for item in results}), 1)
        self.assertEqual(self._count("api_keys"), 1)
        self.assertEqual(self._count("auth_key_operations"), 1)
        self.assertEqual(self._count("auth_audit_logs"), 1)


if __name__ == "__main__":
    unittest.main()
