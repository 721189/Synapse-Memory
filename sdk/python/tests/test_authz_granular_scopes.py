"""Regression tests for granular API-key and audit authorization (issue #118)."""
import uuid
import unittest
import os
from unittest.mock import patch

from fastapi.testclient import TestClient

from synapse_memory.api.fastapi_server import app, security_manager
from synapse_memory.core.auth import (
    APIKeyRecord,
    SecurityManager,
    scope_satisfied,
    tenant_selection_allowed,
)


class TestGranularAuthzScopes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)

    def setUp(self):
        self._tokens = []

    def tearDown(self):
        for token, record in self._tokens:
            try:
                security_manager.revoke_api_key(
                    record.key_id, organization_id=record.organization_id
                )
            except Exception:
                pass

    def mint(self, *, org="org_issue118", project="proj_issue118",
             tenant="tenant_issue118_a", role="workspace_admin", scopes=None):
        token, record = security_manager.generate_api_key(
            name=f"issue118-{uuid.uuid4().hex[:10]}",
            organization_id=org,
            project_id=project,
            tenant_id=tenant,
            scopes=scopes or ["memories:read"],
            role=role,
        )
        self._tokens.append((token, record))
        return token, record

    @staticmethod
    def headers(token, tenant):
        return {"X-Synapse-API-Key": token, "X-Tenant-ID": tenant}

    def test_legacy_admin_scope_cannot_access_privileged_routes(self):
        token, _ = self.mint(role="workspace_admin", scopes=["admin"])
        headers = self.headers(token, "tenant_issue118_a")

        responses = [
            self.client.get("/api/auth/keys", headers=headers),
            self.client.post("/api/auth/keys/revoke", json={"key_id": "missing"}, headers=headers),
            self.client.post("/api/auth/keys/rotate", json={"key_id": "missing"}, headers=headers),
            self.client.get("/api/auth/audit", headers=headers),
            self.client.get("/api/auth/audit/export", headers=headers),
            self.client.post("/api/auth/audit/prune", json={}, headers=headers),
        ]
        self.assertTrue(
            all(response.status_code == 403 for response in responses),
            [response.status_code for response in responses],
        )

    def test_workspace_admin_listing_is_tenant_scoped(self):
        _, own = self.mint(tenant="tenant_issue118_a")
        _, other = self.mint(tenant="tenant_issue118_b")
        token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="workspace_admin",
            scopes=["auth:keys:list"],
        )

        response = self.client.get(
            "/api/auth/keys", headers=self.headers(token, "tenant_issue118_a")
        )
        self.assertEqual(response.status_code, 200, response.text)
        keys = response.json()["data"]["keys"]
        visible_ids = {item["key_id"] for item in keys}
        self.assertIn(own.key_id, visible_ids)
        self.assertNotIn(other.key_id, visible_ids)

    def test_organization_admin_can_list_only_its_organization(self):
        _, same_org = self.mint(tenant="tenant_issue118_b")
        _, other_org = self.mint(org="org_issue118_other", tenant="tenant_issue118_c")
        token, _ = self.mint(
            tenant="tenant_issue118_admin",
            role="organization_admin",
            scopes=["auth:keys:list"],
        )

        response = self.client.get(
            "/api/auth/keys",
            headers=self.headers(token, "tenant_issue118_admin"),
        )
        self.assertEqual(response.status_code, 200, response.text)
        visible_ids = {item["key_id"] for item in response.json()["data"]["keys"]}
        self.assertIn(same_org.key_id, visible_ids)
        self.assertNotIn(other_org.key_id, visible_ids)

    def test_platform_admin_compatibility_is_key_management_only(self):
        token, _ = self.mint(
            org="org_root",
            project="proj_root",
            tenant="*",
            role="platform_admin",
            scopes=["memories:read"],
        )
        headers = self.headers(token, "*")
        keys_response = self.client.get("/api/auth/keys", headers=headers)
        self.assertEqual(keys_response.status_code, 200, keys_response.text)
        audit_response = self.client.get("/api/auth/audit", headers=headers)
        self.assertEqual(audit_response.status_code, 403, audit_response.text)

    def test_system_principal_needs_explicit_audit_scope(self):
        token, _ = self.mint(
            org="org_system",
            project="proj_root",
            tenant="*",
            role="platform_admin",
            scopes=["security:audit:read"],
        )
        response = self.client.get(
            "/api/auth/audit", headers=self.headers(token, "*")
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_environment_master_supports_only_explicit_granular_privileges(self):
        token = "test-env-master-token"
        scopes = [
            "auth:keys:list",
            "auth:keys:create",
            "auth:keys:revoke",
            "auth:keys:rotate",
            "security:audit:read",
            "security:audit:export",
            "security:audit:prune",
        ]
        with patch.dict(os.environ, {
            "SYNAPSE_API_KEY": token,
            "SYNAPSE_ALLOW_ENV_MASTER_KEY": "true",
        }), patch.object(
            security_manager, "_env_master_revoked_or_expired", return_value=None
        ), patch.object(security_manager, "_log_audit"):
            for required_scope in scopes:
                with self.subTest(required_scope=required_scope):
                    valid, record, reason = security_manager.validate_api_key(
                        token=token,
                        required_scope=required_scope,
                        requested_tenant_id="tenant_issue118_system",
                        route="/test",
                        action="GET",
                    )
                    self.assertTrue(valid, reason)
                    self.assertIsNotNone(record)
                    self.assertEqual(record.key_id, "key_env_master")
                    self.assertTrue(security_manager.is_system_principal(record))

    def test_environment_master_does_not_gain_unknown_scope(self):
        token = "test-env-master-token"
        with patch.dict(os.environ, {
            "SYNAPSE_API_KEY": token,
            "SYNAPSE_ALLOW_ENV_MASTER_KEY": "true",
        }), patch.object(
            security_manager, "_env_master_revoked_or_expired", return_value=None
        ), patch.object(security_manager, "_log_audit"):
            valid, record, reason = security_manager.validate_api_key(
                token=token,
                required_scope="security:audit:delete",
                requested_tenant_id="tenant_issue118_system",
                route="/test",
                action="DELETE",
            )
            self.assertFalse(valid)
            self.assertIsNone(record)
            self.assertIn("Insufficient scopes", reason)

    def test_admin_scope_does_not_satisfy_new_authz_scopes(self):
        legacy = APIKeyRecord(
            key_id="legacy-admin",
            key_hash="",
            name="legacy",
            organization_id="org_issue118",
            project_id="proj_issue118",
            tenant_id="tenant_issue118_a",
            scopes=["admin"],
            role="workspace_admin",
            is_active=True,
            expires_at=None,
            created_at=1.0,
            last_used_at=None,
        )
        self.assertFalse(scope_satisfied(legacy, "auth:keys:list"))
        self.assertFalse(scope_satisfied(legacy, "security:audit:read"))
        self.assertFalse(tenant_selection_allowed(legacy, "tenant_issue118_b"))


if __name__ == "__main__":
    unittest.main()
