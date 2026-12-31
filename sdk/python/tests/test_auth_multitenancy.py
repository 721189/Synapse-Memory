import os
import unittest
from synapse_memory.core.auth import APIKeyRecord, SecurityManager
from synapse_memory.core.sqlite_db import SQLiteMemoryStore


class TestAuthAndMultiTenancy(unittest.TestCase):
    def setUp(self):
        self.db_path = "test_auth_mt.db"
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        self.auth = SecurityManager(self.db_path)
        self.store = SQLiteMemoryStore(self.db_path)

    def tearDown(self):
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    def test_api_key_generation_and_validation(self):
        token, record = self.auth.generate_api_key(
            name="Tenant A Developer Key",
            organization_id="org_alpha",
            project_id="proj_1",
            tenant_id="tenant_alpha",
            scopes=["memories:read", "memories:write"],
            role="developer"
        )
        self.assertTrue(token.startswith("syn_live_"))
        self.assertEqual(record.tenant_id, "tenant_alpha")

        # Validate with matching tenant
        valid, rec, reason = self.auth.validate_api_key(
            token=token,
            required_scope="memories:read",
            requested_tenant_id="tenant_alpha"
        )
        self.assertTrue(valid)
        self.assertIsNotNone(rec)

        # Validate with mismatched tenant should fail for non-admin
        valid, rec, reason = self.auth.validate_api_key(
            token=token,
            requested_tenant_id="tenant_beta"
        )
        self.assertFalse(valid)
        self.assertIn("Tenant authorization boundary violation", reason)

    def test_scope_denial_audit_uses_key_tenant_without_request_header(self):
        token, key = self.auth.generate_api_key(
            name="Tenant-bound read-only key",
            organization_id="org_alpha",
            project_id="proj_1",
            tenant_id="tenant_alpha",
            scopes=["memories:read"],
            role="developer",
        )
        recorded = {}
        original_log_audit = self.auth._log_audit

        def capture_audit(
            key_id, tenant_id, route, action, outcome, client_ip,
            metadata_json=None, connection=None,
        ):
            recorded["key_id"] = key_id
            recorded["tenant_id"] = tenant_id
            recorded["outcome"] = outcome
            return "audit_test"

        self.auth._log_audit = capture_audit
        try:
            valid, record, reason = self.auth.validate_api_key(
                token=token,
                required_scope="security:audit:read",
                requested_tenant_id=None,
            )
        finally:
            self.auth._log_audit = original_log_audit

        self.assertFalse(valid)
        self.assertEqual(record.key_id, key.key_id)
        self.assertIn("Insufficient scopes", reason)
        self.assertEqual(recorded["key_id"], key.key_id)
        self.assertEqual(recorded["tenant_id"], "tenant_alpha")
        self.assertEqual(
            recorded["outcome"], "DENIED_INSUFFICIENT_SCOPE:security:audit:read"
        )

    def test_root_platform_admin_is_not_an_infrastructure_system_principal(self):
        """Root platform role can manage keys globally, but is not auto-granted global audit scope."""
        root = APIKeyRecord(
            key_id="key_root_bootstrap",
            key_hash="0" * 64,
            name="Root Bootstrap",
            organization_id="org_root",
            project_id="proj_root",
            tenant_id="default",
            scopes=["admin"],
            role="admin",
            is_active=True,
            expires_at=None,
            created_at=1.0,
            last_used_at=None,
        )
        self.assertTrue(self.auth.can_manage_global_api_keys(root))
        self.assertFalse(self.auth.is_system_principal(root))
        allowed, reason = self.auth.check_hierarchy(
            root,
            requested_org="org_customer_b",
            requested_project="proj_customer_b",
            requested_tenant="tenant_customer_b",
        )
        self.assertTrue(allowed, reason)

        tenant_admin = APIKeyRecord(
            key_id="key_tenant_admin",
            key_hash="1" * 64,
            name="Tenant Admin",
            organization_id="org_alpha",
            project_id="proj_alpha",
            tenant_id="tenant_alpha",
            scopes=["admin"],
            role="organization_admin",
            is_active=True,
            expires_at=None,
            created_at=1.0,
            last_used_at=None,
        )
        self.assertFalse(self.auth.can_manage_global_api_keys(tenant_admin))
        self.assertFalse(self.auth.is_system_principal(tenant_admin))

        non_root_system_binding = APIKeyRecord(
            key_id="key_system_non_root_project",
            key_hash="2" * 64,
            name="Non-root system project",
            organization_id="org_system",
            project_id="proj_customer",
            tenant_id="*",
            scopes=["security:audit:read"],
            role="platform_admin",
            is_active=True,
            expires_at=None,
            created_at=1.0,
            last_used_at=None,
        )
        self.assertFalse(self.auth.is_system_principal(non_root_system_binding))

        canonical_system_binding = APIKeyRecord(
            key_id="key_system_root_project",
            key_hash="3" * 64,
            name="Canonical system project",
            organization_id="org_system",
            project_id="proj_root",
            tenant_id="*",
            scopes=["security:audit:read"],
            role="platform_admin",
            is_active=True,
            expires_at=None,
            created_at=1.0,
            last_used_at=None,
        )
        self.assertTrue(self.auth.is_system_principal(canonical_system_binding))

    def test_non_platform_admin_requires_concrete_hierarchy_bindings(self):
        base = {
            "key_id": "key_legacy_unbound",
            "key_hash": "0" * 64,
            "name": "Legacy unbound workspace key",
            "organization_id": "org_alpha",
            "project_id": "proj_1",
            "tenant_id": "tenant_alpha",
            "scopes": ["auth:keys:create"],
            "role": "workspace_admin",
            "is_active": True,
            "expires_at": None,
            "created_at": 1.0,
            "last_used_at": None,
        }
        requested_by_field = {
            "organization_id": ("org_other", "proj_1", "tenant_alpha"),
            "project_id": ("org_alpha", "proj_other", "tenant_alpha"),
            "tenant_id": ("org_alpha", "proj_1", "tenant_other"),
        }
        for field in ("organization_id", "project_id", "tenant_id"):
            for invalid_binding in ("", "*"):
                with self.subTest(field=field, invalid_binding=invalid_binding):
                    values = dict(base)
                    values[field] = invalid_binding
                    principal = APIKeyRecord(**values)
                    requested_org, requested_project, requested_tenant = requested_by_field[field]
                    allowed, reason = self.auth.check_hierarchy(
                        principal,
                        requested_org=requested_org,
                        requested_project=requested_project,
                        requested_tenant=requested_tenant,
                    )
                    self.assertFalse(allowed, reason)
                    self.assertIn("binding is not concrete", reason)

    def test_sqlite_tenant_isolation(self):
        mem_a = {
            "id": "mem_tenant_a_1",
            "tenant_id": "tenant_alpha",
            "content": "Secret credentials for alpha team",
            "category": "fact",
            "confidence": 0.95,
            "created_at": 1000.0,
            "access_count": 1,
            "token_cost": 25,
            "embedding": [0.1] * 128
        }
        mem_b = {
            "id": "mem_tenant_b_1",
            "tenant_id": "tenant_beta",
            "content": "Financial ledger for beta company",
            "category": "fact",
            "confidence": 0.90,
            "created_at": 1005.0,
            "access_count": 1,
            "token_cost": 30,
            "embedding": [0.2] * 128
        }

        self.store.insert_memory(mem_a)
        self.store.insert_memory(mem_b)
        self.store.insert_memory({
            "id": "mem_a_2",
            "tenant_id": "tenant_alpha",
            "content": "Alpha corrected fact",
            "category": "fact",
            "confidence": 0.96,
            "created_at": 1010.0,
            "access_count": 1,
            "token_cost": 25,
            "embedding": [0.15] * 128,
        })

        # Query tenant alpha; both alpha records must remain isolated here.
        alpha_mems = self.store.get_all_memories(tenant_id="tenant_alpha")
        alpha_by_id = {memory["id"]: memory for memory in alpha_mems}
        self.assertEqual(set(alpha_by_id), {"mem_tenant_a_1", "mem_a_2"})
        self.assertEqual(
            alpha_by_id["mem_tenant_a_1"]["content"],
            "Secret credentials for alpha team",
        )
        self.assertEqual(
            alpha_by_id["mem_a_2"]["content"], "Alpha corrected fact"
        )

        # Query tenant beta
        beta_mems = self.store.get_all_memories(tenant_id="tenant_beta")
        self.assertEqual(len(beta_mems), 1)
        self.assertEqual(beta_mems[0]["id"], "mem_tenant_b_1")

        # Cross-tenant query should return empty or isolation
        gamma_mems = self.store.get_all_memories(tenant_id="tenant_gamma")
        self.assertEqual(len(gamma_mems), 0)

    def test_mark_superseded_is_tenant_scoped(self):
        """A supersede issued for one tenant must not rewrite another's row.

        SQLite has no RLS, so the tenant predicate has to live in the UPDATE.
        Regression: mark_superseded() accepted tenant_id but ignored it.
        """
        mem_a = {
            "id": "mem_tenant_a_1",
            "tenant_id": "tenant_alpha",
            "content": "Alpha fact",
            "category": "fact",
            "confidence": 0.95,
            "created_at": 1000.0,
            "access_count": 1,
            "token_cost": 25,
            "embedding": [0.1] * 128,
        }
        mem_b = {
            "id": "mem_tenant_b_1",
            "tenant_id": "tenant_beta",
            "content": "Beta fact",
            "category": "fact",
            "confidence": 0.90,
            "created_at": 1005.0,
            "access_count": 1,
            "token_cost": 30,
            "embedding": [0.2] * 128,
        }
        mem_a_2 = {
            **mem_a,
            "id": "mem_a_2",
            "content": "Alpha replacement fact",
            "created_at": 1010.0,
        }
        self.store.insert_memory(mem_a)
        self.store.insert_memory(mem_b)
        self.store.insert_memory(mem_a_2)

        # Alpha tries to supersede Beta's memory id.
        self.store.mark_superseded("mem_tenant_b_1", "mem_hijack", tenant_id="tenant_alpha")

        beta_row = self.store.get_memory_by_id("mem_tenant_b_1")
        self.assertIsNone(beta_row["superseded_by"])
        self.assertEqual(len(self.store.get_all_memories(tenant_id="tenant_beta")), 1)

        # A legitimate in-tenant supersede still works, and hides the row.
        self.store.mark_superseded("mem_tenant_a_1", "mem_a_2", tenant_id="tenant_alpha")
        alpha_row = self.store.get_memory_by_id("mem_tenant_a_1")
        self.assertEqual(alpha_row["superseded_by"], "mem_a_2")
        alpha_memories = self.store.get_all_memories(tenant_id="tenant_alpha")
        self.assertEqual([memory["id"] for memory in alpha_memories], ["mem_a_2"])

    def test_key_rotation_revokes_old_and_issues_same_scope(self):
        """Zero-downtime rotation: new key works, old key is revoked."""
        old_token, old_rec = self.auth.generate_api_key(
            name="rotation-key",
            organization_id="org_alpha",
            project_id="proj_1",
            tenant_id="tenant_alpha",
            scopes=["memories:read", "memories:write"],
            role="developer"
        )
        valid_before, _, _ = self.auth.validate_api_key(token=old_token, requested_tenant_id="tenant_alpha")
        self.assertTrue(valid_before)

        new_token, new_rec = self.auth.generate_api_key(
            name=old_rec.name,
            organization_id=old_rec.organization_id,
            project_id=old_rec.project_id,
            tenant_id=old_rec.tenant_id,
            scopes=old_rec.scopes,
            role=old_rec.role,
        )
        self.assertTrue(self.auth.revoke_api_key(old_rec.key_id))

        valid_old, _, reason_old = self.auth.validate_api_key(token=old_token, requested_tenant_id="tenant_alpha")
        self.assertFalse(valid_old)
        self.assertIn("revoked", reason_old.lower())

        valid_new, new_validated, _ = self.auth.validate_api_key(
            token=new_token, required_scope="memories:write", requested_tenant_id="tenant_alpha"
        )
        self.assertTrue(valid_new)
        self.assertEqual(new_validated.organization_id, "org_alpha")
        self.assertEqual(new_validated.project_id, "proj_1")

    def test_revoke_api_key_honors_supplied_organization_boundary(self):
        _token_a, _key_a = self.auth.generate_api_key(
            name="org-alpha-key",
            organization_id="org_alpha",
            project_id="proj_1",
            tenant_id="tenant_alpha",
            scopes=["memories:read"],
            role="developer",
        )
        token_b, key_b = self.auth.generate_api_key(
            name="org-beta-key",
            organization_id="org_beta",
            project_id="proj_2",
            tenant_id="tenant_beta",
            scopes=["memories:read"],
            role="developer",
        )

        # A caller scoped to org_alpha must not revoke an org_beta key by ID.
        self.assertFalse(
            self.auth.revoke_api_key(key_b.key_id, organization_id="org_alpha")
        )
        valid_b, _, reason_b = self.auth.validate_api_key(
            token=token_b, requested_tenant_id="tenant_beta"
        )
        self.assertTrue(valid_b, reason_b)

        # The same target can be revoked when the supplied organization matches.
        self.assertTrue(
            self.auth.revoke_api_key(key_b.key_id, organization_id="org_beta")
        )
        valid_b_after, _, reason_after = self.auth.validate_api_key(
            token=token_b, requested_tenant_id="tenant_beta"
        )
        self.assertFalse(valid_b_after)
        self.assertIn("revoked", reason_after.lower())

    def test_fail_closed_audit_methods_require_explicit_scope(self):
        db_path = "test_auth_audit_scope_fail_closed.db"
        manager = SecurityManager(db_path=db_path, fail_closed=True)
        try:
            with self.assertRaisesRegex(PermissionError, "concrete tenant scope"):
                manager.get_audit_logs()
            with self.assertRaisesRegex(PermissionError, "concrete organization"):
                manager.list_api_keys()
            self.assertIsInstance(manager.list_api_keys(system_scope=True), list)
            manager.list_api_keys(organization_id="org_alpha")
            with self.assertRaisesRegex(PermissionError, "concrete tenant scope"):
                manager.get_audit_logs(tenant_id="*")
            with self.assertRaisesRegex(PermissionError, "concrete tenant scope"):
                manager.export_audit_logs()
            with self.assertRaisesRegex(PermissionError, "concrete tenant scope"):
                manager.prune_audit_logs(
                    older_than_seconds=0, actor_key_id="test-actor"
                )

            # Explicit global scope includes the durable bootstrap audit event;
            # tenant-bound reads and exports remain available independently.
            global_audit = manager.get_audit_logs(system_scope=True)
            self.assertTrue(any(
                row["action"] == "API_KEY_BOOTSTRAP" for row in global_audit
            ))
            self.assertTrue(manager.export_audit_logs(system_scope=True))
            manager.get_audit_logs(tenant_id="tenant_alpha")
            manager.export_audit_logs(tenant_id="tenant_alpha")
            manager.prune_audit_logs(
                older_than_seconds=0,
                tenant_id="tenant_alpha",
                actor_key_id="test-actor",
                route="/tests/audit/prune",
            )
            with self.assertRaisesRegex(ValueError, "cannot be combined"):
                manager.get_audit_logs(
                    tenant_id="tenant_alpha", system_scope=True
                )
            with self.assertRaisesRegex(ValueError, "cannot be combined"):
                manager.export_audit_logs(
                    tenant_id="tenant_alpha", system_scope=True
                )
            with self.assertRaisesRegex(ValueError, "cannot be combined"):
                manager.prune_audit_logs(
                    tenant_id="tenant_alpha",
                    system_scope=True,
                    actor_key_id="test-actor",
                )
            with self.assertRaisesRegex(ValueError, "cannot be combined"):
                manager.list_api_keys(
                    organization_id="org_alpha", system_scope=True
                )
        finally:
            for suffix in ("", "-wal", "-shm"):
                path = db_path + suffix
                if os.path.exists(path):
                    os.remove(path)

    def test_security_manager_fail_closed_on_postgres_unavailable(self):
        with self.assertRaises(RuntimeError):
            SecurityManager(
                db_path="test_auth_fail_closed.db",
                connection_string="postgresql://invalid:invalid@127.0.0.1:9999/nonexistent",
                fail_closed=True
            )


if __name__ == "__main__":
    unittest.main()
