"""SQLite regression tests for durable, idempotent API-key lifecycle operations."""

import json
import os
import sqlite3
import tempfile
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

    def test_rotation_is_atomic_and_retry_recovers_same_replacement(self):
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
        self.assertTrue(retry["replayed"])
        ids = self._rows(
            "SELECT key_id, is_active FROM api_keys ORDER BY created_at"
        )
        state = {row[0]: row[1] for row in ids}
        self.assertEqual(state[original["key_id"]], 0)
        replacement_id = first["result"]["key_id"]
        self.assertEqual(state[replacement_id], 1)
        self.assertEqual(self._count("auth_key_operations"), 2)
        self.assertEqual(self._count("auth_audit_logs"), 2)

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
