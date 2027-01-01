"""Regression tests for granular API-key and audit authorization (issue #118)."""
import uuid
import unittest
import os
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from fastapi.testclient import TestClient

from synapse_memory.api.fastapi_server import _authorize_api_key_target, app, security_manager
from synapse_memory.core.auth import (
    APIKeyRecord,
    can_create_api_key,
    scope_satisfied,
    tenant_selection_allowed,
)


class IdempotentTestClient(TestClient):
    """Inject a fresh idempotency key for legacy route tests unless supplied."""

    def post(self, url, *args, **kwargs):
        if url in {
            "/api/auth/keys/create",
            "/api/auth/keys/revoke",
            "/api/auth/keys/rotate",
        }:
            headers = dict(kwargs.get("headers") or {})
            headers.setdefault("Idempotency-Key", "test-" + uuid.uuid4().hex)
            kwargs["headers"] = headers
        return super().post(url, *args, **kwargs)


class TestGranularAuthzScopes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.recovery_patch = patch.dict(
            os.environ,
            {
                "SYNAPSE_API_KEY_RECOVERY_KEY": "22" * 32,
                "SYNAPSE_API_KEY_RECOVERY_KEY_ID": "test-v1",
            },
        )
        cls.recovery_patch.start()
        cls.client = IdempotentTestClient(app)

    @classmethod
    def tearDownClass(cls):
        cls.recovery_patch.stop()

    def setUp(self):
        self._tokens = []

    def tearDown(self):
        for token, record in self._tokens:
            try:
                if security_manager.fail_closed:
                    security_manager.revoke_api_key_operation(
                        key_id=record.key_id,
                        organization_id=record.organization_id,
                        tenant_id=record.tenant_id,
                        actor_key_id="key_env_master",
                        idempotency_key="test-cleanup-" + uuid.uuid4().hex,
                        route="/tests/authz/cleanup",
                    )
                else:
                    security_manager.revoke_api_key(
                        record.key_id, organization_id=record.organization_id
                    )
            except Exception:
                pass

    def mint(self, *, org="org_issue118", project="proj_issue118",
             tenant="tenant_issue118_a", role="workspace_admin", scopes=None,
             ttl_days=365, owner_id=None):
        name = f"issue118-{uuid.uuid4().hex[:10]}"
        if security_manager.fail_closed:
            operation = security_manager.create_api_key_operation(
                name=name, organization_id=org, project_id=project,
                tenant_id=tenant, scopes=scopes or ["memories:read"],
                role=role, ttl_days=ttl_days, owner_id=owner_id,
                actor_key_id="key_env_master",
                idempotency_key="test-mint-" + uuid.uuid4().hex,
                route="/tests/authz/mint",
            )
            token = operation["api_key"]
            data = operation["result"]
            record = APIKeyRecord(
                key_id=data["key_id"],
                key_hash=security_manager.hash_secret(token),
                name=data["name"],
                organization_id=data["organization_id"],
                project_id=data["project_id"],
                tenant_id=data["tenant_id"],
                scopes=data["scopes"],
                role=data["role"],
                is_active=True,
                expires_at=data.get("expires_at"),
                created_at=data["created_at"],
                last_used_at=None,
                owner_id=data.get("owner_id"),
            )
        else:
            token, record = security_manager.generate_api_key(
                name=name, organization_id=org, project_id=project,
                tenant_id=tenant, scopes=scopes or ["memories:read"],
                role=role, ttl_days=ttl_days, owner_id=owner_id,
            )
        self._tokens.append((token, record))
        return token, record

    @staticmethod
    def headers(token, tenant):
        return {"X-Synapse-API-Key": token, "X-Tenant-ID": tenant}

    def confirm_rotation(self, response, tenant):
        data = response.json()["data"]
        return self.client.post(
            f"/api/auth/keys/operations/{data['operation_id']}/confirm",
            headers=self.headers(data["api_key"], tenant),
        )

    def test_delete_memory_route_rejects_noncanonical_memory_ids(self):
        token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="developer",
            scopes=["memories:delete"],
        )
        response = self.client.delete(
            "/api/memories/invalid%40memory-id",
            headers=self.headers(token, "tenant_issue118_a"),
        )
        self.assertEqual(response.status_code, 422, response.text)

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

    def test_workspace_admin_listing_is_project_and_tenant_scoped(self):
        _, own = self.mint(tenant="tenant_issue118_a", project="proj_issue118")
        _, other_tenant = self.mint(
            tenant="tenant_issue118_b", project="proj_issue118"
        )
        _, other_project = self.mint(
            tenant="tenant_issue118_a", project="proj_issue118_other"
        )
        token, _ = self.mint(
            tenant="tenant_issue118_a",
            project="proj_issue118",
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
        self.assertNotIn(other_tenant.key_id, visible_ids)
        self.assertNotIn(other_project.key_id, visible_ids)

        # A lower-level principal with a deliberately provisioned list scope
        # must remain confined to the same project + tenant pair.
        developer_token, _ = self.mint(
            tenant="tenant_issue118_a",
            project="proj_issue118",
            role="developer",
            scopes=["auth:keys:list"],
        )
        developer_response = self.client.get(
            "/api/auth/keys",
            headers=self.headers(developer_token, "tenant_issue118_a"),
        )
        self.assertEqual(developer_response.status_code, 200, developer_response.text)
        developer_ids = {
            item["key_id"] for item in developer_response.json()["data"]["keys"]
        }
        self.assertIn(own.key_id, developer_ids)
        self.assertNotIn(other_tenant.key_id, developer_ids)
        self.assertNotIn(other_project.key_id, developer_ids)

    def test_workspace_admin_cannot_revoke_or_rotate_keys_outside_project_tenant_boundary(self):
        targets = [
            self.mint(
                tenant="tenant_issue118_a",
                project="proj_issue118_other",
                role="developer",
                scopes=["memories:read"],
            ),
            self.mint(
                tenant="tenant_issue118_other",
                project="proj_issue118",
                role="developer",
                scopes=["memories:read"],
            ),
        ]
        caller_token, _ = self.mint(
            tenant="tenant_issue118_a",
            project="proj_issue118",
            role="workspace_admin",
            scopes=["auth:keys:revoke", "auth:keys:rotate"],
        )
        headers = self.headers(caller_token, "tenant_issue118_a")

        missing_revoke = self.client.post(
            "/api/auth/keys/revoke",
            json={"key_id": "definitely-missing-key"},
            headers=headers,
        )
        missing_rotate = self.client.post(
            "/api/auth/keys/rotate",
            json={"key_id": "definitely-missing-key"},
            headers=headers,
        )
        self.assertEqual(missing_revoke.status_code, 200, missing_revoke.text)
        self.assertEqual(missing_revoke.json()["data"]["status"], "NOT_FOUND")
        self.assertEqual(missing_rotate.status_code, 404, missing_rotate.text)

        for target_token, target in targets:
            with self.subTest(project=target.project_id, tenant=target.tenant_id):
                revoke = self.client.post(
                    "/api/auth/keys/revoke",
                    json={"key_id": target.key_id},
                    headers=headers,
                )
                rotate = self.client.post(
                    "/api/auth/keys/rotate",
                    json={"key_id": target.key_id},
                    headers=headers,
                )

                self.assertEqual(revoke.status_code, missing_revoke.status_code, revoke.text)
                self.assertEqual(
                    revoke.json()["data"]["status"],
                    missing_revoke.json()["data"]["status"],
                )
                self.assertEqual(rotate.status_code, missing_rotate.status_code, rotate.text)
                self.assertFalse(rotate.json()["success"])
                self.assertEqual(rotate.json()["error"], missing_rotate.json()["error"])

                valid, record, reason = security_manager.validate_api_key(
                    token=target_token,
                    required_scope="memories:read",
                    requested_tenant_id=target.tenant_id,
                    route="/test/out-of-boundary-key-still-active",
                    action="GET",
                )
                self.assertTrue(valid, reason)
                self.assertEqual(record.key_id, target.key_id)

    def test_workspace_admin_cannot_create_key_in_another_project_of_same_tenant(self):
        caller_token, _ = self.mint(
            tenant="tenant_issue118_a",
            project="proj_issue118",
            role="workspace_admin",
            scopes=["auth:keys:create"],
        )
        name = "forbidden-cross-project-" + uuid.uuid4().hex[:10]
        before = {
            item["key_id"]
            for item in security_manager.list_api_keys(organization_id="org_issue118")
        }
        response = self.client.post(
            "/api/auth/keys/create",
            json={
                "name": name,
                "organization_id": "org_issue118",
                "project_id": "proj_issue118_other",
                "tenant_id": "tenant_issue118_a",
                "role": "developer",
                "scopes": ["memories:read"],
            },
            headers=self.headers(caller_token, "tenant_issue118_a"),
        )
        self.assertEqual(response.status_code, 403, response.text)
        after = {
            item["key_id"]
            for item in security_manager.list_api_keys(organization_id="org_issue118")
        }
        self.assertEqual(after, before)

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

    def test_platform_admin_can_revoke_key_across_organizations_without_global_audit(self):
        target_token, target = self.mint(
            org="org_issue118_global_target",
            project="proj_issue118_global_target",
            tenant="tenant_issue118_global_target",
            scopes=["memories:read"],
        )
        caller_token, caller = self.mint(
            org="org_root",
            project="proj_root",
            tenant="*",
            role="platform_admin",
            scopes=["auth:keys:revoke"],
        )
        headers = {
            **self.headers(caller_token, "*"),
            "Idempotency-Key": "platform-global-revoke-issue118-0001",
        }

        response = self.client.post(
            "/api/auth/keys/revoke",
            json={"key_id": target.key_id},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["status"], "REVOKED")

        valid, _record, reason = security_manager.validate_api_key(
            token=target_token,
            required_scope="memories:read",
            requested_tenant_id="tenant_issue118_global_target",
            route="/test/platform-admin-global-revoke",
            action="GET",
        )
        self.assertFalse(valid, reason)

        # A platform administrator's global key-management authority must not
        # turn into a global audit capability.
        audit = self.client.get(
            "/api/auth/audit",
            headers=self.headers(caller_token, "*"),
        )
        self.assertEqual(audit.status_code, 403, audit.text)
        self.assertFalse(security_manager.is_system_principal(caller))

    def test_platform_admin_can_prepare_cross_org_rotation_without_global_audit(self):
        target_token, target = self.mint(
            org="org_issue118_global_rotate_target",
            project="proj_issue118_global_rotate_target",
            tenant="tenant_issue118_global_rotate_target",
            scopes=["memories:read"],
        )
        caller_token, caller = self.mint(
            org="org_root",
            project="proj_root",
            tenant="*",
            role="platform_admin",
            scopes=["auth:keys:rotate"],
        )
        headers = {
            **self.headers(caller_token, "*"),
            "Idempotency-Key": "platform-global-rotate-issue118-0001",
        }

        # Exercise the real durable prepare/confirm state machine: the
        # replacement is created in the target's organization and tenant,
        # while the platform actor remains unable to read global audit data.
        response = self.client.post(
            "/api/auth/keys/rotate",
            json={"key_id": target.key_id},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        # Register fixture cleanup as soon as the replacement exists, so a
        # failure in any later assertion/confirmation cannot leak an active key.
        replacement_cleanup_record = APIKeyRecord(
            key_id=data["key_id"],
            key_hash=security_manager.hash_secret(data["api_key"]),
            name=target.name,
            organization_id=target.organization_id,
            project_id=target.project_id,
            tenant_id=target.tenant_id,
            scopes=list(target.scopes),
            role=target.role,
            is_active=True,
            expires_at=data["expires_at"],
            created_at=time.time(),
            last_used_at=None,
            owner_id=target.owner_id,
        )
        self._tokens.append((data["api_key"], replacement_cleanup_record))
        self.assertEqual(data["status"], "PENDING_CONFIRMATION")
        self.assertEqual(data["old_key_id"], target.key_id)
        self.assertRegex(data["operation_id"], r"^op_[0-9a-f]{32}$")
        self.assertTrue(data["api_key"])
        self.assertNotEqual(data["key_id"], target.key_id)

        # The old credential remains active until the replacement proves
        # possession; successful confirmation then revokes the old key.
        old_valid, old_record, old_reason = security_manager.validate_api_key(
            token=target_token,
            required_scope="memories:read",
            requested_tenant_id=target.tenant_id,
            route="/test/platform-admin-global-rotate-before-confirm",
            action="GET",
        )
        self.assertTrue(old_valid, old_reason)
        self.assertEqual(old_record.key_id, target.key_id)

        confirmed = self.confirm_rotation(response, target.tenant_id)
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertEqual(confirmed.json()["data"]["status"], "ROTATED")
        self.assertEqual(confirmed.json()["data"]["old_key_id"], target.key_id)
        self.assertEqual(confirmed.json()["data"]["key_id"], data["key_id"])

        old_valid, _old_record, old_reason = security_manager.validate_api_key(
            token=target_token,
            required_scope="memories:read",
            requested_tenant_id=target.tenant_id,
            route="/test/platform-admin-global-rotate-after-confirm",
            action="GET",
        )
        self.assertFalse(old_valid, old_reason)
        replacement_valid, replacement_record, replacement_reason = (
            security_manager.validate_api_key(
                token=data["api_key"],
                required_scope="memories:read",
                requested_tenant_id=target.tenant_id,
                route="/test/platform-admin-global-rotate-replacement",
                action="GET",
            )
        )
        self.assertTrue(replacement_valid, replacement_reason)
        self.assertEqual(replacement_record.key_id, data["key_id"])
        self.assertEqual(replacement_record.organization_id, target.organization_id)
        self.assertEqual(replacement_record.project_id, target.project_id)
        self.assertEqual(replacement_record.tenant_id, target.tenant_id)
        # The platform role can manage keys globally, but is still not a
        # system principal and cannot inspect global audit evidence.
        audit = self.client.get(
            "/api/auth/audit",
            headers=self.headers(caller_token, "*"),
        )
        self.assertEqual(audit.status_code, 403, audit.text)
        self.assertFalse(security_manager.is_system_principal(caller))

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

    def test_platform_admin_with_audit_scope_still_cannot_access_global_audit(self):
        token, _ = self.mint(
            org="org_root",
            project="proj_root",
            tenant="*",
            role="platform_admin",
            scopes=[
                "security:audit:read",
                "security:audit:export",
                "security:audit:prune",
            ],
        )
        headers = self.headers(token, "*")

        read = self.client.get("/api/auth/audit", headers=headers)
        export = self.client.get("/api/auth/audit/export", headers=headers)
        prune = self.client.post(
            "/api/auth/audit/prune",
            json={"older_than_days": 30},
            headers=headers,
        )

        self.assertEqual(read.status_code, 403, read.text)
        self.assertEqual(export.status_code, 403, export.text)
        self.assertEqual(prune.status_code, 403, prune.text)

    def test_system_principal_needs_explicit_audit_scope(self):
        token, principal = self.mint(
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

    def test_system_principal_with_explicit_audit_scopes_can_read_export_and_prune(self):
        token, principal = self.mint(
            org="org_system",
            project="proj_root",
            tenant="*",
            role="platform_admin",
            scopes=[
                "security:audit:read",
                "security:audit:export",
                "security:audit:prune",
            ],
        )
        headers = self.headers(token, "*")

        with (
            patch.object(security_manager, "get_audit_logs", return_value=[]) as get_logs,
            patch.object(security_manager, "export_audit_logs", return_value=[]) as export_logs,
            patch.object(security_manager, "prune_audit_logs", return_value=0) as prune_logs,
            patch.object(
                security_manager, "log_audit_action", return_value=True
            ) as audit_events,
        ):
            read = self.client.get("/api/auth/audit", headers=headers)
            export = self.client.get("/api/auth/audit/export", headers=headers)
            prune = self.client.post(
                "/api/auth/audit/prune",
                json={"older_than_days": 30},
                headers=headers,
            )

        self.assertEqual(read.status_code, 200, read.text)
        self.assertEqual(export.status_code, 200, export.text)
        self.assertEqual(prune.status_code, 200, prune.text)
        read_event = next(
            call for call in audit_events.call_args_list
            if call.kwargs.get("action") == "AUDIT_READ"
        )
        export_event = next(
            call for call in audit_events.call_args_list
            if call.kwargs.get("action") == "AUDIT_EXPORT"
        )
        for event, route in (
            (read_event, "/api/auth/audit"),
            (export_event, "/api/auth/audit/export"),
        ):
            self.assertEqual(event.kwargs["tenant_id"], "*")
            self.assertEqual(event.kwargs["resource"], "auth_audit_logs")
            self.assertEqual(event.kwargs["route"], route)
            self.assertTrue(event.kwargs["force_flush"])
        get_logs.assert_called_once_with(
            limit=50, tenant_id=None, system_scope=True
        )
        export_logs.assert_called_once_with(
            tenant_id=None, since=None, limit=5000, system_scope=True
        )
        prune_logs.assert_called_once_with(
            older_than_seconds=30 * 86400.0,
            tenant_id=None,
            system_scope=True,
            actor_key_id=principal.key_id,
            route="/api/auth/audit/prune",
            client_ip="testclient",
        )

    def test_only_platform_admin_can_delegate_granular_privileged_scopes(self):
        workspace_admin = APIKeyRecord(
            key_id="workspace-admin",
            key_hash="",
            name="workspace",
            organization_id="org_issue118",
            project_id="proj_issue118",
            tenant_id="tenant_issue118_a",
            scopes=["auth:keys:create"],
            role="workspace_admin",
            is_active=True,
            expires_at=None,
            created_at=1.0,
            last_used_at=None,
        )
        allowed, reason = can_create_api_key(
            workspace_admin,
            target_org="org_issue118",
            target_workspace="tenant_issue118_a",
            requested_role="developer",
            requested_scopes=["auth:keys:list"],
        )
        self.assertFalse(allowed)
        self.assertIn("require platform_admin", reason)

        organization_admin = APIKeyRecord(
            key_id="organization-admin",
            key_hash="",
            name="organization",
            organization_id="org_issue118",
            project_id="proj_issue118",
            tenant_id="tenant_issue118_a",
            scopes=["auth:keys:create"],
            role="organization_admin",
            is_active=True,
            expires_at=None,
            created_at=1.0,
            last_used_at=None,
        )
        allowed, reason = can_create_api_key(
            organization_admin,
            target_org="org_issue118",
            target_workspace="*",
            requested_role="developer",
            requested_scopes=["memories:read"],
        )
        self.assertFalse(allowed)
        self.assertIn("Wildcard tenant bindings require platform_admin", reason)

        platform_admin = APIKeyRecord(
            key_id="platform-admin",
            key_hash="",
            name="platform",
            organization_id="org_root",
            project_id="proj_root",
            tenant_id="*",
            scopes=["auth:keys:create"],
            role="platform_admin",
            is_active=True,
            expires_at=None,
            created_at=1.0,
            last_used_at=None,
        )
        allowed, reason = can_create_api_key(
            platform_admin,
            target_org="org_issue118",
            target_workspace="tenant_issue118_a",
            requested_role="workspace_admin",
            requested_scopes=["auth:keys:list", "security:audit:read"],
        )
        self.assertTrue(allowed, reason)
        wildcard_allowed, wildcard_reason = can_create_api_key(
            platform_admin,
            target_org="org_issue118",
            target_workspace="*",
            requested_role="developer",
            requested_scopes=["memories:read"],
        )
        self.assertTrue(wildcard_allowed, wildcard_reason)

    def test_platform_admin_cannot_mint_system_principal_to_bypass_global_audit(self):
        root_token, _ = self.mint(
            org="org_root",
            project="proj_root",
            tenant="tenant_root_admin",
            role="platform_admin",
            scopes=["auth:keys:create"],
        )
        name = "forbidden-system-audit-" + uuid.uuid4().hex[:10]
        before = {
            item["key_id"]
            for item in security_manager.list_api_keys(organization_id="org_system")
        }
        response = self.client.post(
            "/api/auth/keys/create",
            json={
                "name": name,
                "organization_id": "org_system",
                "project_id": "proj_root",
                "tenant_id": "*",
                "role": "platform_admin",
                "scopes": ["security:audit:read", "security:audit:export"],
            },
            headers=self.headers(root_token, "tenant_root_admin"),
        )
        self.assertEqual(response.status_code, 403, response.text)
        after = {
            item["key_id"]
            for item in security_manager.list_api_keys(organization_id="org_system")
        }
        self.assertEqual(after, before)

    def test_system_principal_may_delegate_within_reserved_system_org(self):
        system_principal = APIKeyRecord(
            key_id="system-bootstrap-test",
            key_hash="",
            name="system bootstrap",
            organization_id="org_system",
            project_id="proj_root",
            tenant_id="*",
            scopes=["auth:keys:create"],
            role="platform_admin",
            is_active=True,
            expires_at=None,
            created_at=1.0,
            last_used_at=None,
        )
        allowed, reason = can_create_api_key(
            system_principal,
            target_org="org_system",
            target_workspace="*",
            requested_role="platform_admin",
            requested_scopes=["security:audit:read"],
        )
        self.assertTrue(allowed, reason)

    def test_organization_admin_cannot_mint_wildcard_tenant_key(self):
        caller_token, _ = self.mint(
            tenant="*",
            role="organization_admin",
            scopes=["auth:keys:create"],
        )
        with patch.object(
            security_manager, "_log_audit", return_value="audit_test"
        ) as audit:
            response = self.client.post(
                "/api/auth/keys/create",
                json={
                    "name": "forbidden-global-tenant-key",
                    "organization_id": "org_issue118",
                    "project_id": "proj_issue118",
                    "tenant_id": "*",
                    "role": "developer",
                    "scopes": ["memories:read"],
                },
                headers=self.headers(caller_token, "tenant_issue118_b"),
            )
        self.assertEqual(response.status_code, 403, response.text)
        audit.assert_called_once()
        self.assertEqual(audit.call_args.args[1], "org_issue118")
        self.assertEqual(audit.call_args.args[4], "DENIED_TENANT_MISMATCH")

    def test_cached_wildcard_key_without_tenant_is_denied_without_global_audit(self):
        token, record = self.mint(
            tenant="*",
            role="organization_admin",
            scopes=["auth:keys:create"],
        )
        security_manager._cache_key(record.key_hash, time.time(), record)
        with patch.object(
            security_manager, "_log_audit", return_value="audit_test"
        ) as audit:
            valid, returned, reason = security_manager.validate_api_key(
                token,
                required_scope="auth:keys:create",
                requested_tenant_id=None,
                route="/api/auth/keys/create",
                action="POST",
            )
        self.assertFalse(valid)
        self.assertIs(returned, record)
        self.assertIn("Tenant authorization boundary violation", reason)
        audit.assert_called_once()
        self.assertEqual(audit.call_args.args[1], "org_issue118")
        self.assertEqual(audit.call_args.args[4], "DENIED_TENANT_MISMATCH")

    def test_wildcard_org_admin_without_tenant_cannot_write_global_audit_partition(self):
        caller_token, _ = self.mint(
            tenant="*",
            role="organization_admin",
            scopes=["auth:keys:create"],
        )
        for request_tenant in (None, "*"):
            with self.subTest(request_tenant=request_tenant):
                headers = {"X-Synapse-API-Key": caller_token}
                if request_tenant is not None:
                    headers["X-Tenant-ID"] = request_tenant
                with patch.object(
                    security_manager, "_log_audit", return_value="audit_test"
                ) as audit:
                    response = self.client.post(
                        "/api/auth/keys/create",
                        json={
                            "name": "forbidden-unscoped-wildcard-key",
                            "organization_id": "org_issue118",
                            "project_id": "proj_issue118",
                            "tenant_id": "*",
                            "role": "developer",
                            "scopes": ["memories:read"],
                        },
                        headers=headers,
                    )
                self.assertEqual(response.status_code, 403, response.text)
                audit.assert_called_once()
                self.assertEqual(audit.call_args.args[1], "org_issue118")
                self.assertEqual(audit.call_args.args[4], "DENIED_TENANT_MISMATCH")

    def test_platform_admin_can_mint_wildcard_tenant_key(self):
        caller_token, _ = self.mint(
            org="org_root",
            project="proj_root",
            tenant="*",
            role="platform_admin",
            scopes=["auth:keys:create"],
        )
        response = self.client.post(
            "/api/auth/keys/create",
            json={
                "name": "platform-global-tenant-key",
                "organization_id": "org_issue118",
                "project_id": "proj_issue118",
                "tenant_id": "*",
                "role": "developer",
                "scopes": ["memories:read"],
            },
            headers=self.headers(caller_token, "tenant_issue118_a"),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["tenant_id"], "*")
        security_manager.revoke_api_key(
            response.json()["data"]["key_id"],
            organization_id="org_issue118",
        )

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

    def test_key_lifecycle_rejects_legacy_targets_with_non_concrete_bindings(self):
        principals = (
            APIKeyRecord(
                key_id="workspace-admin",
                key_hash="0" * 64,
                name="Workspace admin",
                organization_id="org_issue118",
                project_id="proj_issue118",
                tenant_id="tenant_issue118_a",
                scopes=["auth:keys:revoke", "auth:keys:rotate"],
                role="workspace_admin",
                is_active=True,
                expires_at=None,
                created_at=1.0,
                last_used_at=None,
            ),
            APIKeyRecord(
                key_id="organization-admin",
                key_hash="1" * 64,
                name="Organization admin",
                organization_id="org_issue118",
                project_id="proj_issue118",
                tenant_id="tenant_issue118_a",
                scopes=["auth:keys:revoke", "auth:keys:rotate"],
                role="organization_admin",
                is_active=True,
                expires_at=None,
                created_at=1.0,
                last_used_at=None,
            ),
        )
        base_target = {
            "key_id": "legacy-target",
            "name": "Legacy target",
            "organization_id": "org_issue118",
            "project_id": "proj_issue118",
            "tenant_id": "tenant_issue118_a",
            "role": "developer",
            "scopes": ["memories:read"],
            "is_active": True,
            "created_at": 1.0,
        }
        for principal in principals:
            for field in ("organization_id", "project_id", "tenant_id"):
                for invalid_binding in ("", "*"):
                    with self.subTest(
                        principal_role=principal.role,
                        field=field,
                        invalid_binding=invalid_binding,
                    ):
                        target = dict(base_target)
                        target[field] = invalid_binding
                        allowed, reason = _authorize_api_key_target(principal, target)
                        self.assertFalse(allowed, reason)
                        self.assertIn("non-concrete", reason)

    def test_organization_admin_can_create_key_in_another_own_workspace(self):
        caller_token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="organization_admin",
            scopes=["auth:keys:create"],
        )
        response = self.client.post(
            "/api/auth/keys/create",
            json={
                "name": "org-admin-cross-workspace",
                "organization_id": "org_issue118",
                "project_id": "proj_issue118_other",
                "tenant_id": "tenant_issue118_b",
                "role": "workspace_admin",
                "scopes": ["memories:read"],
            },
            headers=self.headers(caller_token, "tenant_issue118_a"),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json()["data"]["tenant_id"],
            "tenant_issue118_b",
        )
        security_manager.revoke_api_key(
            response.json()["data"]["key_id"],
            organization_id="org_issue118",
        )

    def test_root_organization_admin_cannot_mint_platform_root_binding(self):
        # org_root + a non-root project is intentionally normalized to
        # organization_admin. Allowing that principal to target proj_root would
        # silently turn the new key into platform_admin regardless of its
        # requested/stored role.
        caller_token, caller = self.mint(
            org="org_root",
            project="proj_support",
            tenant="tenant_root_support",
            role="organization_admin",
            scopes=["auth:keys:create"],
        )
        self.assertEqual(caller.organization_id, "org_root")
        self.assertEqual(caller.project_id, "proj_support")

        response = self.client.post(
            "/api/auth/keys/create",
            json={
                "name": "forbidden-root-binding-escalation",
                "organization_id": "org_root",
                "project_id": "proj_support_other",
                "tenant_id": "tenant_root_admin",
                "role": "organization_admin",
                "scopes": ["memories:read"],
            },
            headers=self.headers(caller_token, "tenant_root_support"),
        )
        self.assertEqual(response.status_code, 403, response.text)

    def test_platform_admin_cannot_mint_upcast_roles_in_reserved_root_org(self):
        caller_token, _ = self.mint(
            org="org_root",
            project="proj_root",
            tenant="tenant_root_admin",
            role="platform_admin",
            scopes=["auth:keys:create"],
        )
        for project_id, requested_role in (
            ("proj_root", "developer"),
            ("proj_support", "developer"),
            ("proj_support", "platform_admin"),
        ):
            with self.subTest(project_id=project_id, requested_role=requested_role):
                response = self.client.post(
                    "/api/auth/keys/create",
                    json={
                        "name": "root-binding-role-mismatch",
                        "organization_id": "org_root",
                        "project_id": project_id,
                        "tenant_id": "tenant_root_admin",
                        "role": requested_role,
                        "scopes": ["memories:read"],
                    },
                    headers=self.headers(caller_token, "tenant_root_admin"),
                )
                self.assertEqual(response.status_code, 403, response.text)

    def test_organization_admin_cannot_create_key_in_another_organization(self):
        caller_token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="organization_admin",
            scopes=["auth:keys:create"],
        )
        response = self.client.post(
            "/api/auth/keys/create",
            json={
                "name": "org-admin-cross-org-denied",
                "organization_id": "org_other",
                "project_id": "proj_other",
                "tenant_id": "tenant_other",
                "role": "developer",
                "scopes": ["memories:read"],
            },
            headers=self.headers(caller_token, "tenant_issue118_a"),
        )
        self.assertEqual(response.status_code, 403, response.text)

    def test_audit_prune_rejects_non_finite_and_negative_retention(self):
        token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="organization_admin",
            scopes=["security:audit:prune"],
        )
        headers = self.headers(token, "tenant_issue118_a")

        for invalid_days in ("NaN", "Infinity", "-Infinity", "1e308", True, False):
            with patch.object(
                security_manager, "prune_audit_logs", return_value=0
            ) as prune:
                response = self.client.post(
                    "/api/auth/audit/prune",
                    json={"older_than_days": invalid_days},
                    headers=headers,
                )
                self.assertEqual(
                    response.status_code,
                    400,
                    f"{invalid_days}: {response.text}",
                )
                prune.assert_not_called()

        for invalid_seconds in (float("nan"), float("inf"), float("-inf"), True):
            with self.assertRaises(ValueError):
                security_manager.prune_audit_logs(
                    older_than_seconds=invalid_seconds,
                    tenant_id="tenant_issue118_a",
                )

    def test_audit_reads_and_exports_are_durably_attributed(self):
        token, principal = self.mint(
            tenant="tenant_issue118_a",
            role="organization_admin",
            scopes=["security:audit:read", "security:audit:export"],
        )
        headers = self.headers(token, "tenant_issue118_a")

        with (
            patch.object(
                security_manager, "get_audit_logs", return_value=[{"id": "read-row"}]
            ),
            patch.object(
                security_manager, "export_audit_logs", return_value=[{"id": "export-row"}]
            ),
            patch.object(
                security_manager, "log_audit_action", return_value=True
            ) as audit,
        ):
            read = self.client.get("/api/auth/audit", headers=headers)
            export = self.client.get("/api/auth/audit/export", headers=headers)

        self.assertEqual(read.status_code, 200, read.text)
        self.assertEqual(export.status_code, 200, export.text)
        self.assertEqual(
            [call.kwargs["action"] for call in audit.call_args_list],
            ["AUDIT_READ", "AUDIT_EXPORT"],
        )
        for call, route in zip(
            audit.call_args_list,
            ["/api/auth/audit", "/api/auth/audit/export"],
        ):
            self.assertEqual(call.kwargs["actor_key_id"], principal.key_id)
            self.assertEqual(call.kwargs["tenant_id"], "tenant_issue118_a")
            self.assertEqual(call.kwargs["resource"], "auth_audit_logs")
            self.assertEqual(call.kwargs["status"], "SUCCESS")
            self.assertEqual(call.kwargs["route"], route)
            self.assertTrue(call.kwargs["force_flush"])
            self.assertNotIn("metadata", call.kwargs)

    def test_audit_read_and_export_events_are_persisted_before_response(self):
        tenant = f"tenant_audit_durability_{uuid.uuid4().hex}"
        token, principal = self.mint(
            tenant=tenant,
            role="organization_admin",
            scopes=["security:audit:read", "security:audit:export"],
        )
        # The endpoints and audit writer use the configured database; do not
        # mock either side of the durability boundary in this regression.
        headers = self.headers(token, tenant)
        read = self.client.get("/api/auth/audit", headers=headers)
        self.assertEqual(read.status_code, 200, read.text)
        export = self.client.get("/api/auth/audit/export", headers=headers)
        self.assertEqual(export.status_code, 200, export.text)

        # The read event must not appear in the snapshot it describes. It must
        # be committed before the subsequent export snapshot, while the export
        # event itself must remain outside that export's own snapshot.
        read_snapshot = read.json()["data"]["audit_logs"]
        export_snapshot = export.json()["data"]["audit_logs"]
        self.assertFalse(
            any(
                row.get("key_id") == principal.key_id
                and row.get("action") == "AUDIT_READ"
                for row in read_snapshot
            )
        )
        self.assertTrue(
            any(
                row.get("key_id") == principal.key_id
                and row.get("action") == "AUDIT_READ"
                for row in export_snapshot
            )
        )
        self.assertFalse(
            any(
                row.get("key_id") == principal.key_id
                and row.get("action") == "AUDIT_EXPORT"
                for row in export_snapshot
            )
        )

        persisted = security_manager.get_audit_logs(
            limit=100,
            tenant_id=tenant,
            system_scope=False,
        )
        events = {
            row["action"]: row
            for row in persisted
            if row.get("key_id") == principal.key_id
            and row.get("action") in {"AUDIT_READ", "AUDIT_EXPORT"}
        }
        self.assertEqual(set(events), {"AUDIT_READ", "AUDIT_EXPORT"})
        self.assertEqual(events["AUDIT_READ"]["route"], "/api/auth/audit")
        self.assertEqual(
            events["AUDIT_EXPORT"]["route"], "/api/auth/audit/export"
        )
        self.assertEqual(events["AUDIT_READ"]["tenant_id"], tenant)
        self.assertEqual(events["AUDIT_EXPORT"]["tenant_id"], tenant)
        self.assertEqual(
            events["AUDIT_READ"]["outcome"],
            "AUDIT_READ:SUCCESS:auth_audit_logs",
        )
        self.assertEqual(
            events["AUDIT_EXPORT"]["outcome"],
            "AUDIT_EXPORT:SUCCESS:auth_audit_logs",
        )
        self.assertIsNone(events["AUDIT_READ"].get("metadata_json"))
        self.assertIsNone(events["AUDIT_EXPORT"].get("metadata_json"))

    def test_system_audit_access_events_are_persisted_in_global_partition(self):
        token, principal = self.mint(
            org="org_system",
            project="proj_root",
            tenant="*",
            role="platform_admin",
            scopes=["security:audit:read", "security:audit:export"],
        )
        headers = self.headers(token, "*")
        read = self.client.get("/api/auth/audit", headers=headers)
        self.assertEqual(read.status_code, 200, read.text)
        export = self.client.get("/api/auth/audit/export", headers=headers)
        self.assertEqual(export.status_code, 200, export.text)

        persisted = security_manager.get_audit_logs(
            limit=200,
            tenant_id=None,
            system_scope=True,
        )
        events = {
            row["action"]: row
            for row in persisted
            if row.get("key_id") == principal.key_id
            and row.get("action") in {"AUDIT_READ", "AUDIT_EXPORT"}
        }
        self.assertEqual(set(events), {"AUDIT_READ", "AUDIT_EXPORT"})
        for action, route in (
            ("AUDIT_READ", "/api/auth/audit"),
            ("AUDIT_EXPORT", "/api/auth/audit/export"),
        ):
            self.assertEqual(events[action]["tenant_id"], "*")
            self.assertEqual(events[action]["route"], route)
            self.assertEqual(
                events[action]["outcome"],
                f"{action}:SUCCESS:auth_audit_logs",
            )
            self.assertIsNone(events[action].get("metadata_json"))

    def test_audit_reads_and_exports_fail_closed_when_access_event_cannot_commit(self):
        token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="organization_admin",
            scopes=["security:audit:read", "security:audit:export"],
        )
        headers = self.headers(token, "tenant_issue118_a")

        with (
            patch.object(security_manager, "get_audit_logs", return_value=[]),
            patch.object(security_manager, "export_audit_logs", return_value=[]),
            patch.object(security_manager, "log_audit_action", return_value=False) as audit,
        ):
            read = self.client.get("/api/auth/audit", headers=headers)
            export = self.client.get("/api/auth/audit/export", headers=headers)

        self.assertEqual(read.status_code, 503, read.text)
        self.assertEqual(export.status_code, 503, export.text)
        self.assertEqual(audit.call_count, 2)
        self.assertTrue(
            all(call.kwargs["force_flush"] for call in audit.call_args_list)
        )

    def test_audit_read_and_export_reject_non_positive_limits(self):
        token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="organization_admin",
            scopes=["security:audit:read", "security:audit:export"],
        )
        headers = self.headers(token, "tenant_issue118_a")

        for invalid_limit in ("0", "-1"):
            with patch.object(
                security_manager, "get_audit_logs", return_value=[]
            ) as read_logs, patch.object(
                security_manager, "export_audit_logs", return_value=[]
            ) as export_logs:
                read_response = self.client.get(
                    f"/api/auth/audit?limit={invalid_limit}",
                    headers=headers,
                )
                export_response = self.client.get(
                    f"/api/auth/audit/export?limit={invalid_limit}",
                    headers=headers,
                )
                self.assertEqual(read_response.status_code, 400, read_response.text)
                self.assertEqual(export_response.status_code, 400, export_response.text)
                read_logs.assert_not_called()
                export_logs.assert_not_called()

        with self.assertRaises(ValueError):
            security_manager.get_audit_logs(
                limit=-1,
                tenant_id="tenant_issue118_a",
            )
        with self.assertRaises(ValueError):
            security_manager.export_audit_logs(
                limit=0,
                tenant_id="tenant_issue118_a",
            )

    def test_key_lifecycle_routes_emit_audit_events_without_secrets(self):
        caller_token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="organization_admin",
            scopes=["auth:keys:create", "auth:keys:revoke", "auth:keys:rotate"],
        )
        _, revoke_target = self.mint(
            tenant="tenant_issue118_a", role="developer", scopes=["memories:read"]
        )
        _, rotate_target = self.mint(
            tenant="tenant_issue118_a", role="developer", scopes=["memories:read"]
        )
        headers = self.headers(caller_token, "tenant_issue118_a")

        create = self.client.post(
            "/api/auth/keys/create",
            json={
                "name": "audited-create",
                "organization_id": "org_issue118",
                "project_id": "proj_issue118",
                "tenant_id": "tenant_issue118_b",
                "role": "developer",
                "scopes": ["memories:read"],
            },
            headers=headers,
        )
        self.assertEqual(create.status_code, 200, create.text)
        create_data = create.json()["data"]
        created_key_id, created_secret = create_data["key_id"], create_data["api_key"]

        revoke = self.client.post(
            "/api/auth/keys/revoke",
            json={"key_id": revoke_target.key_id},
            headers=headers,
        )
        self.assertEqual(revoke.status_code, 200, revoke.text)
        revoke_operation_id = revoke.json()["data"]["operation_id"]

        rotate = self.client.post(
            "/api/auth/keys/rotate",
            json={"key_id": rotate_target.key_id},
            headers=headers,
        )
        self.assertEqual(rotate.status_code, 200, rotate.text)
        rotate_data = rotate.json()["data"]
        self.assertEqual(rotate_data["status"], "PENDING_CONFIRMATION")
        replacement_key_id, replacement_secret = rotate_data["key_id"], rotate_data["api_key"]
        confirm = self.confirm_rotation(rotate, "tenant_issue118_a")
        self.assertEqual(confirm.status_code, 200, confirm.text)
        self.assertEqual(confirm.json()["data"]["status"], "ROTATED")

        events = (
            security_manager.get_audit_logs(limit=500, tenant_id="tenant_issue118_a")
            + security_manager.get_audit_logs(limit=500, tenant_id="tenant_issue118_b")
        )
        operation_ids = {
            create_data["operation_id"], revoke_operation_id, rotate_data["operation_id"]
        }
        events = [event for event in events if event.get("operation_id") in operation_ids]
        self.assertEqual(
            {event["action"] for event in events},
            {"API_KEY_CREATE", "API_KEY_REVOKE", "API_KEY_ROTATE"},
        )
        self.assertIn("API_KEY_ROTATE:ROTATED", {event["outcome"] for event in events})
        self.assertNotIn(created_secret, repr(events))
        self.assertNotIn(replacement_secret, repr(events))

        security_manager.revoke_api_key(created_key_id, organization_id="org_issue118")
        security_manager.revoke_api_key(replacement_key_id, organization_id="org_issue118")


    def test_organization_admin_can_manage_keys_across_own_workspaces(self):
        _, revoke_target = self.mint(
            project="proj_issue118_other", tenant="tenant_issue118_b",
            role="workspace_admin", scopes=["memories:read"],
        )
        _, rotate_target = self.mint(
            project="proj_issue118_other", tenant="tenant_issue118_b",
            role="workspace_admin", scopes=["memories:read"],
        )
        caller_token, _ = self.mint(
            tenant="tenant_issue118_a", role="organization_admin",
            scopes=["auth:keys:revoke", "auth:keys:rotate"],
        )
        headers = self.headers(caller_token, "tenant_issue118_a")
        revoke = self.client.post(
            "/api/auth/keys/revoke", json={"key_id": revoke_target.key_id}, headers=headers
        )
        self.assertEqual(revoke.status_code, 200, revoke.text)
        self.assertEqual(revoke.json()["data"]["status"], "REVOKED")

        rotate = self.client.post(
            "/api/auth/keys/rotate", json={"key_id": rotate_target.key_id}, headers=headers
        )
        self.assertEqual(rotate.status_code, 200, rotate.text)
        self.assertEqual(rotate.json()["data"]["status"], "PENDING_CONFIRMATION")
        new_key_id = rotate.json()["data"]["key_id"]
        confirm = self.confirm_rotation(rotate, "tenant_issue118_b")
        self.assertEqual(confirm.status_code, 200, confirm.text)
        self.assertEqual(confirm.json()["data"]["status"], "ROTATED")
        security_manager.revoke_api_key(new_key_id, organization_id="org_issue118")


    def test_lower_role_cannot_revoke_or_rotate_higher_privilege_key(self):
        target_token, target = self.mint(
            tenant="tenant_issue118_a",
            role="organization_admin",
            scopes=["memories:read"],
        )
        caller_token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="workspace_admin",
            scopes=["auth:keys:revoke", "auth:keys:rotate"],
        )
        headers = self.headers(caller_token, "tenant_issue118_a")

        revoke = self.client.post(
            "/api/auth/keys/revoke",
            json={"key_id": target.key_id},
            headers=headers,
        )
        self.assertEqual(revoke.status_code, 403, revoke.text)

        rotate = self.client.post(
            "/api/auth/keys/rotate",
            json={"key_id": target.key_id},
            headers=headers,
        )
        self.assertEqual(rotate.status_code, 403, rotate.text)

        valid, record, reason = security_manager.validate_api_key(
            token=target_token,
            required_scope="memories:read",
            requested_tenant_id="tenant_issue118_a",
            route="/test/target-still-active",
            action="GET",
        )
        self.assertTrue(valid, reason)
        self.assertEqual(record.key_id, target.key_id)

    def test_request_validation_errors_do_not_echo_input_or_untrusted_request_id(self):
        token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="developer",
            scopes=["memories:write"],
        )
        marker = "PRIVATE_VALIDATION_INPUT_MUST_NOT_ESCAPE"
        headers = self.headers(token, "tenant_issue118_a")
        headers["X-Request-ID"] = f"untrusted request {marker}"

        response = self.client.post(
            "/ingest",
            json={"content": {"private_value": marker}},
            headers=headers,
        )

        self.assertEqual(response.status_code, 422, response.text)
        self.assertNotIn(marker, response.text)
        payload = response.json()
        self.assertEqual(payload["error"], "Request validation failed.")
        self.assertNotIn("input", payload["details"][0])
        self.assertEqual(
            response.headers["X-Request-ID"],
            payload["request_id"],
        )
        self.assertNotIn(marker, payload["request_id"])
        self.assertRegex(payload["request_id"], r"^req_[0-9a-f]{12}$")

    def test_auth_audit_flush_logs_exception_type_without_database_details(self):
        previous_buffer = security_manager._audit_buffer
        previous_flush_time = security_manager._last_audit_flush
        audit_row = (
            "audit_redaction_test",
            time.time(),
            "key_redaction_test",
            "tenant_issue118_a",
            "/test/audit-flush",
            "READ",
            "ALLOWED",
            None,
            None,
        )
        try:
            with security_manager._auth_lock:
                security_manager._audit_buffer = [audit_row]
            with patch.object(
                security_manager,
                "_get_connection",
                side_effect=RuntimeError(
                    "PRIVATE_DATABASE_DSN password=do-not-log"
                ),
            ):
                with self.assertLogs("SynapseSecurity", level="WARNING") as captured:
                    committed = security_manager._flush_audit_buffer()

            self.assertFalse(committed)
            rendered_logs = "\\n".join(captured.output)
            self.assertIn("error_type=RuntimeError", rendered_logs)
            self.assertNotIn("PRIVATE_DATABASE_DSN", rendered_logs)
            self.assertNotIn("do-not-log", rendered_logs)
            self.assertIn(audit_row, security_manager._audit_buffer)
        finally:
            with security_manager._auth_lock:
                security_manager._audit_buffer = previous_buffer
                security_manager._last_audit_flush = previous_flush_time

    def test_concurrent_revoke_cannot_be_undone_by_inflight_auth_cache_fill(self):
        token, target = self.mint(
            tenant="tenant_issue118_a",
            role="developer",
            scopes=["memories:read"],
        )
        security_manager._evict_cached_key(target.key_id)

        cache_attempted = threading.Event()
        release_cache = threading.Event()
        original_cache_key = security_manager._cache_key

        def pause_before_cache_insert(
            token_hash, now, record, *, expected_epoch=None
        ):
            cache_attempted.set()
            if not release_cache.wait(timeout=10):
                raise TimeoutError("test did not release the cache insertion")
            return original_cache_key(
                token_hash, now, record, expected_epoch=expected_epoch
            )

        with patch.object(
            security_manager, "_cache_key", side_effect=pause_before_cache_insert
        ):
            with ThreadPoolExecutor(max_workers=1) as executor:
                in_flight = executor.submit(
                    security_manager.validate_api_key,
                    token,
                    required_scope="memories:read",
                    requested_tenant_id="tenant_issue118_a",
                    route="/test/concurrent-revoke-cache-race",
                    action="GET",
                )
                try:
                    self.assertTrue(
                        cache_attempted.wait(timeout=10),
                        "authentication did not reach its cache insertion point",
                    )
                    self.assertTrue(
                        security_manager.revoke_api_key(
                            target.key_id,
                            organization_id=target.organization_id,
                        )
                    )
                finally:
                    release_cache.set()
                # This request completed its database authorization before the
                # revocation committed. It may finish, but must not repopulate
                # the cache with the now-revoked credential.
                valid, returned, reason = in_flight.result(timeout=10)

        self.assertTrue(valid, reason)
        self.assertEqual(returned.key_id, target.key_id)
        self.assertIsNone(
            security_manager._get_cached_key(
                security_manager.hash_secret(token), time.time()
            )
        )

        # A subsequent request must consult the database and observe revocation.
        valid_after_revoke, _, reason_after_revoke = security_manager.validate_api_key(
            token,
            required_scope="memories:read",
            requested_tenant_id="tenant_issue118_a",
            route="/test/after-concurrent-revoke",
            action="GET",
        )
        self.assertFalse(valid_after_revoke)
        self.assertIn("revoked", reason_after_revoke.lower())

    def test_concurrent_rotation_allows_exactly_one_replacement(self):
        _, target = self.mint(
            tenant="tenant_issue118_a", role="developer", scopes=["memories:read"]
        )
        caller_token, caller_record = self.mint(
            tenant="tenant_issue118_a", role="workspace_admin", scopes=["auth:keys:rotate"]
        )
        headers = self.headers(caller_token, "tenant_issue118_a")
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(
                    self.client.post, "/api/auth/keys/rotate",
                    json={"key_id": target.key_id}, headers=headers,
                )
                for _ in range(2)
            ]
            responses = [future.result(timeout=20) for future in futures]
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        success = next(r for r in responses if r.status_code == 200)
        data = success.json()["data"]
        self.assertEqual(data["status"], "PENDING_CONFIRMATION")
        before = security_manager.list_api_keys(organization_id=target.organization_id)
        active_replacements = [
            key for key in before
            if key.get("owner_id") == caller_record.key_id
            and key.get("key_id") != target.key_id and bool(key.get("is_active", True))
        ]
        self.assertEqual(len(active_replacements), 1)
        target_before = next(key for key in before if key["key_id"] == target.key_id)
        self.assertTrue(bool(target_before.get("is_active", True)))
        confirm = self.confirm_rotation(success, "tenant_issue118_a")
        self.assertEqual(confirm.status_code, 200, confirm.text)
        self.assertEqual(confirm.json()["data"]["status"], "ROTATED")
        after = security_manager.list_api_keys(organization_id=target.organization_id)
        target_after = next(key for key in after if key["key_id"] == target.key_id)
        self.assertFalse(bool(target_after.get("is_active", True)))
        self.assertEqual(
            len([
                key for key in after
                if key.get("owner_id") == caller_record.key_id
                and key.get("key_id") != target.key_id and bool(key.get("is_active", True))
            ]),
            1,
        )
        security_manager.revoke_api_key(
            data["key_id"], organization_id=target.organization_id
        )

    def test_rotation_cannot_resurrect_a_revoked_key(self):
        _, target = self.mint(
            tenant="tenant_issue118_a",
            role="developer",
            scopes=["memories:read"],
        )
        caller_token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="workspace_admin",
            scopes=["auth:keys:rotate"],
        )
        self.assertTrue(
            security_manager.revoke_api_key(
                target.key_id, organization_id=target.organization_id
            )
        )
        before_ids = {
            row["key_id"]
            for row in security_manager.list_api_keys(
                organization_id=target.organization_id
            )
        }

        response = self.client.post(
            "/api/auth/keys/rotate",
            json={"key_id": target.key_id},
            headers=self.headers(caller_token, "tenant_issue118_a"),
        )
        self.assertEqual(response.status_code, 409, response.text)
        after_ids = {
            row["key_id"]
            for row in security_manager.list_api_keys(
                organization_id=target.organization_id
            )
        }
        self.assertEqual(after_ids, before_ids)

    def test_rotation_preserves_original_expiry_deadline(self):
        _, target = self.mint(
            tenant="tenant_issue118_a", role="developer",
            scopes=["memories:read"], ttl_days=0.02,
        )
        caller_token, _ = self.mint(
            tenant="tenant_issue118_a", role="workspace_admin", scopes=["auth:keys:rotate"]
        )
        response = self.client.post(
            "/api/auth/keys/rotate", json={"key_id": target.key_id},
            headers=self.headers(caller_token, "tenant_issue118_a"),
        )
        self.assertEqual(response.status_code, 200, response.text)
        replacement_id = response.json()["data"]["key_id"]
        confirm = self.confirm_rotation(response, "tenant_issue118_a")
        self.assertEqual(confirm.status_code, 200, confirm.text)
        replacement = next(
            key for key in security_manager.list_api_keys(organization_id=target.organization_id)
            if key["key_id"] == replacement_id
        )
        self.assertAlmostEqual(replacement["expires_at"], target.expires_at, delta=0.01)
        security_manager.revoke_api_key(replacement_id, organization_id=target.organization_id)

    def test_rotation_preserves_unbounded_expiry_and_owner(self):
        _, target = self.mint(
            tenant="tenant_issue118_a", role="developer",
            scopes=["memories:read"], ttl_days=0,
        )
        caller_token, caller = self.mint(
            tenant="tenant_issue118_a", role="workspace_admin", scopes=["auth:keys:rotate"]
        )
        self.assertIsNone(target.expires_at)
        response = self.client.post(
            "/api/auth/keys/rotate", json={"key_id": target.key_id},
            headers=self.headers(caller_token, "tenant_issue118_a"),
        )
        self.assertEqual(response.status_code, 200, response.text)
        replacement_id = response.json()["data"]["key_id"]
        confirm = self.confirm_rotation(response, "tenant_issue118_a")
        self.assertEqual(confirm.status_code, 200, confirm.text)
        replacement = next(
            key for key in security_manager.list_api_keys(organization_id=target.organization_id)
            if key["key_id"] == replacement_id
        )
        self.assertIsNone(replacement["expires_at"])
        self.assertEqual(replacement["owner_id"], caller.key_id)
        security_manager.revoke_api_key(replacement_id, organization_id=target.organization_id)

    def test_rotation_preserves_original_owner_lineage(self):
        _, target = self.mint(
            tenant="tenant_issue118_a", role="developer",
            scopes=["memories:read"], ttl_days=0,
            owner_id="original-creator-identity",
        )
        caller_token, _ = self.mint(
            tenant="tenant_issue118_a", role="workspace_admin", scopes=["auth:keys:rotate"]
        )
        response = self.client.post(
            "/api/auth/keys/rotate", json={"key_id": target.key_id},
            headers=self.headers(caller_token, "tenant_issue118_a"),
        )
        self.assertEqual(response.status_code, 200, response.text)
        replacement_id = response.json()["data"]["key_id"]
        confirm = self.confirm_rotation(response, "tenant_issue118_a")
        self.assertEqual(confirm.status_code, 200, confirm.text)
        replacement = next(
            key for key in security_manager.list_api_keys(organization_id=target.organization_id)
            if key["key_id"] == replacement_id
        )
        self.assertEqual(replacement["owner_id"], "original-creator-identity")
        security_manager.revoke_api_key(replacement_id, organization_id=target.organization_id)

    def test_rotation_rejects_non_finite_expiry(self):
        _, target = self.mint(
            tenant="tenant_issue118_a",
            role="developer",
            scopes=["memories:read"],
        )
        caller_token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="workspace_admin",
            scopes=["auth:keys:rotate"],
        )
        rows = security_manager.list_api_keys(
            organization_id=target.organization_id
        )
        target_row = next(row for row in rows if row["key_id"] == target.key_id)
        target_row["expires_at"] = float("nan")
        with patch.object(security_manager, "list_api_keys", return_value=[target_row]):
            response = self.client.post(
                "/api/auth/keys/rotate",
                json={"key_id": target.key_id},
                headers=self.headers(caller_token, "tenant_issue118_a"),
            )
        self.assertEqual(response.status_code, 409, response.text)

    def test_rotation_cannot_revive_an_expired_key(self):
        _, target = self.mint(
            tenant="tenant_issue118_a",
            role="developer",
            scopes=["memories:read"],
        )
        caller_token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="workspace_admin",
            scopes=["auth:keys:rotate"],
        )
        rows = security_manager.list_api_keys(
            organization_id=target.organization_id
        )
        target_row = next(row for row in rows if row["key_id"] == target.key_id)
        target_row["expires_at"] = time.time() - 1.0
        before_ids = {row["key_id"] for row in rows}
        with patch.object(security_manager, "list_api_keys", return_value=[target_row]):
            response = self.client.post(
                "/api/auth/keys/rotate",
                json={"key_id": target.key_id},
                headers=self.headers(caller_token, "tenant_issue118_a"),
            )
        self.assertEqual(response.status_code, 409, response.text)
        after_ids = {
            row["key_id"]
            for row in security_manager.list_api_keys(
                organization_id=target.organization_id
            )
        }
        self.assertEqual(after_ids, before_ids)

    def test_rotation_aborts_if_another_actor_revokes_target_before_confirmation(self):
        _, target = self.mint(
            tenant="tenant_issue118_a", role="developer", scopes=["memories:read"]
        )
        caller_token, _ = self.mint(
            tenant="tenant_issue118_a", role="workspace_admin", scopes=["auth:keys:rotate"]
        )
        before_ids = {
            row["key_id"] for row in security_manager.list_api_keys(
                organization_id=target.organization_id
            )
        }
        response = self.client.post(
            "/api/auth/keys/rotate", json={"key_id": target.key_id},
            headers=self.headers(caller_token, "tenant_issue118_a"),
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        replacement_id, replacement_secret = data["key_id"], data["api_key"]
        self.assertTrue(
            security_manager.revoke_api_key(target.key_id, organization_id=target.organization_id)
        )
        confirm = self.client.post(
            f"/api/auth/keys/operations/{data['operation_id']}/confirm",
            headers=self.headers(replacement_secret, "tenant_issue118_a"),
        )
        self.assertEqual(confirm.status_code, 409, confirm.text)
        after = security_manager.list_api_keys(organization_id=target.organization_id)
        new_rows = [row for row in after if row["key_id"] not in before_ids]
        self.assertEqual(len(new_rows), 1)
        self.assertEqual(new_rows[0]["key_id"], replacement_id)
        self.assertFalse(bool(new_rows[0]["is_active"]))
        aborted_event = next(
            event for event in security_manager.get_audit_logs(
                limit=500, tenant_id="tenant_issue118_a"
            )
            if event.get("operation_id") == data["operation_id"]
            and event.get("outcome") == "API_KEY_ROTATE:ABORTED"
        )
        self.assertEqual(aborted_event["action"], "API_KEY_ROTATE")


    def test_agent_run_value_error_does_not_echo_internal_exception_details(self):
        token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="developer",
            scopes=["agent-runs:write"],
        )
        secret_detail = "postgres://private-host/internal-schema"
        with patch(
            "synapse_memory.api.fastapi_server.run_trace_store.create_run",
            side_effect=ValueError(secret_detail),
        ):
            response = self.client.post(
                "/api/agent-runs",
                json={"run_id": "run-redaction-regression"},
                headers=self.headers(token, "tenant_issue118_a"),
            )

        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()["error"], "The request could not be processed."
        )
        self.assertNotIn(secret_detail, response.text)
        self.assertIn("request_id", response.json())

    def test_api_key_creation_denial_does_not_echo_authorization_reason(self):
        token, _ = self.mint(
            tenant="tenant_issue118_a",
            role="workspace_admin",
            scopes=["auth:keys:create"],
        )
        private_reason = "denied for org_private_customer_482"

        with patch(
            "synapse_memory.api.fastapi_server.can_create_api_key",
            return_value=(False, private_reason),
        ):
            response = self.client.post(
                "/api/auth/keys/create",
                json={
                    "name": "redaction-test",
                    "role": "developer",
                    "scopes": ["memories:read"],
                },
                headers=self.headers(token, "tenant_issue118_a"),
            )

        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()["error"],
            "Insufficient authority for this API-key operation.",
        )
        self.assertNotIn(private_reason, response.text)
        self.assertNotIn("org_private_customer_482", response.text)


if __name__ == "__main__":
    unittest.main()
