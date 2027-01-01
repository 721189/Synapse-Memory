"""Phase 3/4 regression tests: API validation limits, v4 migration, live metrics."""
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from synapse_memory.api.fastapi_server import app, security_manager
from synapse_memory.core.migrations import run_migrations


class TestApiValidationLimits(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        token, _ = security_manager.generate_api_key(
            name="Validation Key",
            organization_id="org_test",
            project_id="proj_test",
            tenant_id="tenant_val",
            scopes=["memories:read", "memories:write", "memories:delete"],
            role="developer",
        )
        cls.headers = {"X-Synapse-API-Key": token, "X-Tenant-ID": "tenant_val"}

    def test_oversized_content_rejected(self):
        r = self.client.post("/api/memories/add", json={"content": "x" * 32001}, headers=self.headers)
        self.assertEqual(r.status_code, 422)

    def test_bad_category_rejected(self):
        r = self.client.post("/api/memories/add", json={"content": "ok", "category": "BAD CATEGORY!"}, headers=self.headers)
        self.assertEqual(r.status_code, 422)

    def test_bad_tenant_rejected(self):
        r = self.client.post("/api/memories/add", json={"content": "ok", "tenantId": "evil tenant!!"}, headers=self.headers)
        self.assertEqual(r.status_code, 422)

    def test_snake_case_tenant_id_is_not_silently_ignored(self):
        # Python SDKs and internal gateways naturally send snake_case. If a model
        # with alias="tenantId" silently ignores tenant_id, this cross-tenant
        # request can be treated as a write into the caller's default tenant
        # instead of being rejected.
        r = self.client.post(
            "/api/memories/add",
            json={"content": "snake-case tenant selection regression", "tenant_id": "tenant_other"},
            headers=self.headers,
        )
        self.assertEqual(r.status_code, 403, r.text)

    def test_bad_feedback_type_rejected(self):
        r = self.client.post("/feedback", json={"memory_id": "m1", "feedback_type": "meh"}, headers=self.headers)
        self.assertEqual(r.status_code, 422)

    def test_oversized_query_rejected(self):
        r = self.client.post("/query", json={"prompt": "y" * 8001}, headers=self.headers)
        self.assertEqual(r.status_code, 422)

    def test_oversized_bulk_rejected(self):
        r = self.client.post("/api/memories/bulk", json={"items": [{"content": "z" * 10000}] * 60}, headers=self.headers)
        self.assertIn(r.status_code, (413, 422))

    def test_envelope_shape_on_success(self):
        r = self.client.get("/api/memories", headers=self.headers)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertTrue(body.get("success"))
        self.assertIn("data", body)
        self.assertIn("request_id", body)


class TestMigrationV4(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE memories (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL DEFAULT 'default',"
            " content TEXT NOT NULL, category TEXT NOT NULL, confidence REAL NOT NULL,"
            " created_at REAL NOT NULL, last_accessed_at REAL NOT NULL, access_count INTEGER NOT NULL,"
            " token_cost INTEGER NOT NULL, embedding TEXT, feedback_multiplier REAL NOT NULL);"
        )
        conn.execute(
            "INSERT INTO memories VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("legacy1", "t1", "plain hello world", "fact", 0.9, 1.0, 1.0, 0, 3, "[]", 1.0),
        )
        conn.execute(
            "INSERT INTO memories VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("cipher1", "t1", "gAAAAAfaketoken123", "fact", 0.9, 1.0, 1.0, 0, 3, "[]", 1.0),
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    def _get_conn(self):
        return sqlite3.connect(self.db_path)

    def test_v4_backfills_plaintext_only_and_idempotent(self):
        first = run_migrations(self._get_conn, is_postgres=False)
        self.assertGreaterEqual(first, 1)
        conn = self._get_conn()
        try:
            legacy = conn.execute("SELECT content_plain FROM memories WHERE id='legacy1';").fetchone()[0]
            cipher = conn.execute("SELECT content_plain FROM memories WHERE id='cipher1';").fetchone()[0]
            versions = {r[0] for r in conn.execute("SELECT version FROM schema_migrations;").fetchall()}
        finally:
            conn.close()
        self.assertEqual(legacy, "plain hello world")
        self.assertEqual(cipher, "")
        self.assertIn(4, versions)
        self.assertEqual(run_migrations(self._get_conn, is_postgres=False), 0)


class TestLiveMetrics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        token, _ = security_manager.generate_api_key(
            name="Metrics Key", organization_id="org_test", project_id="proj_test",
            tenant_id="tenant_metrics", scopes=["memories:read", "memories:write"], role="developer",
        )
        cls.headers = {"X-Synapse-API-Key": token, "X-Tenant-ID": "tenant_metrics"}

    def test_metrics_reflect_live_traffic(self):
        before = self.client.get("/metrics").text
        self.client.post("/api/memories/add", json={"content": "metrics probe memory"}, headers=self.headers)
        self.client.post("/query", json={"prompt": "metrics probe"}, headers=self.headers)
        after = self.client.get("/metrics").text
        self.assertIn("synapse_requests_total", after)
        self.assertIn("synapse_ingest_total", after)
        self.assertIn("synapse_retrieval_total", after)
        self.assertIn("synapse_request_latency_seconds", after)
        self.assertNotEqual(before, after)


    def test_metrics_series_are_ttl_tracked_and_paths_bucketed(self):
        """Metric labels must stay bounded and expire (F-08).

        Regression: _METRICS_TTL was declared but never written, and the prune
        compared a timestamp against the dict itself (a latent TypeError), so
        'keys are pruned after TTL' was not actually true.
        """
        from synapse_memory.api import fastapi_server as srv

        srv._REQUEST_COUNTS.clear()
        srv._LATENCY_SAMPLES.clear()
        srv._METRICS_TTL.clear()

        # A dynamic path must not become its own label.
        srv._record_request("/api/memories/abc123", 200, 0.01)
        self.assertIn(("other", "200"), srv._REQUEST_COUNTS)
        self.assertIn(("other", "200"), srv._METRICS_TTL)

        # A known route template is preserved and tracked.
        srv._record_request("/api/memories/{memory_id}", 200, 0.02)
        self.assertIn(("/api/memories/{memory_id}", "200"), srv._METRICS_TTL)

        # An aged series is pruned on the next recorded request.
        key = ("other", "200")
        ts, count = srv._METRICS_TTL[key]
        srv._METRICS_TTL[key] = (ts - srv._METRICS_TTL_SECONDS - 1, count)
        srv._record_request("/api/memories/list", 200, 0.03)
        self.assertNotIn(key, srv._REQUEST_COUNTS)
        self.assertNotIn(key, srv._METRICS_TTL)


    def test_security_operation_metrics_use_fixed_outcomes_without_identifiers(self):
        from synapse_memory.api import fastapi_server as srv

        with srv._metrics_lock:
            before = {
                "erasure": dict(srv._subject_erasure_outcomes),
                "erasure_audit": dict(srv._subject_erasure_audit_outcomes),
                "audit_failures": srv._audit_persistence_failures,
                "purge_batches": dict(srv._api_key_recovery_purge_batches),
                "purged": srv._api_key_recovery_envelopes_purged_total,
                "cap": srv._api_key_recovery_purge_batch_cap_reached_total,
                "last_success": srv._api_key_recovery_purge_last_success_timestamp_seconds,
            }
        try:
            srv._record_subject_erasure_outcome("completed")
            srv._record_subject_erasure_outcome("partial")
            srv._record_subject_erasure_outcome("tenant-secret-must-not-be-a-label")
            srv._record_subject_erasure_audit_persistence(True)
            srv._record_subject_erasure_audit_persistence(False)
            srv._record_audit_persistence_failure()
            srv._record_recovery_purge_success(3)
            srv._record_recovery_purge_failure()
            srv._record_recovery_purge_batch_cap_reached()

            metrics = self.client.get("/metrics").text
            expected_lines = [
                'synapse_subject_erasure_total{outcome="completed"} '
                + str(before["erasure"]["completed"] + 1),
                'synapse_subject_erasure_total{outcome="partial"} '
                + str(before["erasure"]["partial"] + 1),
                'synapse_subject_erasure_total{outcome="failed"} '
                + str(before["erasure"]["failed"] + 1),
                'synapse_subject_erasure_audit_persistence_total{outcome="persisted"} '
                + str(before["erasure_audit"]["persisted"] + 1),
                'synapse_subject_erasure_audit_persistence_total{outcome="failed"} '
                + str(before["erasure_audit"]["failed"] + 1),
                "synapse_audit_persistence_failures_total "
                + str(before["audit_failures"] + 1),
                'synapse_api_key_recovery_purge_batches_total{outcome="success"} '
                + str(before["purge_batches"]["success"] + 1),
                'synapse_api_key_recovery_purge_batches_total{outcome="failure"} '
                + str(before["purge_batches"]["failure"] + 1),
                "synapse_api_key_recovery_envelopes_purged_total "
                + str(before["purged"] + 3),
                "synapse_api_key_recovery_purge_batch_cap_reached_total "
                + str(before["cap"] + 1),
            ]
            for expected_line in expected_lines:
                self.assertIn(expected_line, metrics)
            self.assertNotIn("tenant-secret-must-not-be-a-label", metrics)
            self.assertGreater(
                srv._api_key_recovery_purge_last_success_timestamp_seconds,
                before["last_success"],
            )
        finally:
            with srv._metrics_lock:
                srv._subject_erasure_outcomes.clear()
                srv._subject_erasure_outcomes.update(before["erasure"])
                srv._subject_erasure_audit_outcomes.clear()
                srv._subject_erasure_audit_outcomes.update(before["erasure_audit"])
                srv._audit_persistence_failures = before["audit_failures"]
                srv._api_key_recovery_purge_batches.clear()
                srv._api_key_recovery_purge_batches.update(before["purge_batches"])
                srv._api_key_recovery_envelopes_purged_total = before["purged"]
                srv._api_key_recovery_purge_batch_cap_reached_total = before["cap"]
                srv._api_key_recovery_purge_last_success_timestamp_seconds = before["last_success"]

    def test_subject_erasure_route_records_outcome_and_audit_persistence(self):
        from synapse_memory.api import fastapi_server as srv

        token, _ = security_manager.generate_api_key(
            name="Erasure Metrics Key",
            organization_id="org_metrics",
            project_id="project_metrics",
            tenant_id="tenant_metrics",
            scopes=["memories:delete"],
            role="developer",
        )
        headers = {"X-Synapse-API-Key": token, "X-Tenant-ID": "tenant_metrics"}

        class SuccessfulErasureService:
            def erase_subject(self, tenant_id, subject_id):
                assert tenant_id == "tenant_metrics"
                assert subject_id == "synthetic-metric-subject"
                return {
                    "status": "COMPLETED",
                    "receipt": {"payload": {"receipt_id": "receipt_metrics_only"}},
                    "receipt_hash": "a" * 64,
                }

        with srv._metrics_lock:
            completed_before = srv._subject_erasure_outcomes["completed"]
            audit_failure_before = srv._subject_erasure_audit_outcomes["failed"]

        with patch.object(srv, "erasure_service", SuccessfulErasureService()):
            with patch.object(
                security_manager, "log_audit_action", return_value=False
            ):
                response = self.client.post(
                    "/api/memories/erase-subject",
                    json={"subject_id": "synthetic-metric-subject"},
                    headers=headers,
                )

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(data["status"], "COMPLETED")
        self.assertFalse(data["operation_audit_persisted"])
        with srv._metrics_lock:
            self.assertEqual(
                srv._subject_erasure_outcomes["completed"], completed_before + 1
            )
            self.assertEqual(
                srv._subject_erasure_audit_outcomes["failed"],
                audit_failure_before + 1,
            )

    def test_recovery_purge_worker_records_success_failure_and_batch_cap(self):
        import asyncio
        from synapse_memory.api import fastapi_server as srv

        with srv._metrics_lock:
            before = {
                "batches": dict(srv._api_key_recovery_purge_batches),
                "purged": srv._api_key_recovery_envelopes_purged_total,
                "cap": srv._api_key_recovery_purge_batch_cap_reached_total,
            }

        async def execute_worker(*, failure=False, batch_cap=False):
            stop = asyncio.Event()
            calls = 0

            async def fake_to_thread(_function, **_kwargs):
                nonlocal calls
                calls += 1
                if failure:
                    stop.set()
                    raise RuntimeError("private backend failure marker")
                if batch_cap:
                    if calls == srv._RECOVERY_PURGE_MAX_BATCHES_PER_CYCLE:
                        stop.set()
                    return srv._RECOVERY_PURGE_BATCH_SIZE
                stop.set()
                return 4

            with patch.object(srv, "_recovery_purge_stop", stop):
                with patch.object(srv.asyncio, "to_thread", fake_to_thread):
                    await srv._run_recovery_envelope_purge()
            return calls

        try:
            asyncio.run(execute_worker())
            asyncio.run(execute_worker(failure=True))
            capped_calls = asyncio.run(execute_worker(batch_cap=True))
            self.assertEqual(capped_calls, srv._RECOVERY_PURGE_MAX_BATCHES_PER_CYCLE)
            with srv._metrics_lock:
                self.assertEqual(
                    srv._api_key_recovery_purge_batches["success"],
                    before["batches"]["success"] + 1 + srv._RECOVERY_PURGE_MAX_BATCHES_PER_CYCLE,
                )
                self.assertEqual(
                    srv._api_key_recovery_purge_batches["failure"],
                    before["batches"]["failure"] + 1,
                )
                self.assertEqual(
                    srv._api_key_recovery_envelopes_purged_total,
                    before["purged"] + 4
                    + srv._RECOVERY_PURGE_MAX_BATCHES_PER_CYCLE
                    * srv._RECOVERY_PURGE_BATCH_SIZE,
                )
                self.assertEqual(
                    srv._api_key_recovery_purge_batch_cap_reached_total,
                    before["cap"] + 1,
                )
        finally:
            with srv._metrics_lock:
                srv._api_key_recovery_purge_batches.clear()
                srv._api_key_recovery_purge_batches.update(before["batches"])
                srv._api_key_recovery_envelopes_purged_total = before["purged"]
                srv._api_key_recovery_purge_batch_cap_reached_total = before["cap"]


class TestApiKeyMinting(unittest.TestCase):
    """POST /api/auth/keys/create must actually execute.

    Regression: the handler called can_create_api_key() without importing it,
    so key minting raised NameError while the route stayed registered.
    """

    @classmethod
    def setUpClass(cls):
        cls.recovery_patch = patch.dict(
            os.environ,
            {
                "SYNAPSE_API_KEY_RECOVERY_KEY": "44" * 32,
                "SYNAPSE_API_KEY_RECOVERY_KEY_ID": "test-v1",
            },
        )
        cls.recovery_patch.start()
        cls.client = TestClient(app)
        token, _ = security_manager.generate_api_key(
            name="Minting Root",
            organization_id="org_root",
            project_id="proj_root",
            tenant_id="tenant_root",
            scopes=["auth:keys:create", "admin", "memories:read", "memories:write"],
            role="platform_admin",
        )
        cls.headers = {"X-Synapse-API-Key": token, "X-Tenant-ID": "tenant_root"}

    @classmethod
    def tearDownClass(cls):
        cls.recovery_patch.stop()

    def test_create_key_endpoint_mints_a_key(self):
        resp = self.client.post(
            "/api/auth/keys/create",
            json={
                "name": "minted-child-key",
                "organization_id": "org_contract",
                "project_id": "proj_contract",
                "tenant_id": "tenant_contract",
                "role": "developer",
            },
            headers={**self.headers, "Idempotency-Key": "test-p1-mint-key-operation-0001"},
        )
        self.assertNotEqual(resp.status_code, 500, resp.text)
        self.assertIn(resp.status_code, (200, 201), resp.text)

    def test_create_route_requires_a_valid_idempotency_key(self):
        payload = {
            "name": "minted-child-key-idempotency-required",
            "organization_id": "org_contract",
            "project_id": "proj_contract",
            "tenant_id": "tenant_contract",
            "role": "developer",
        }
        missing = self.client.post(
            "/api/auth/keys/create", json=payload, headers=self.headers
        )
        self.assertEqual(missing.status_code, 400, missing.text)

        invalid = self.client.post(
            "/api/auth/keys/create",
            json=payload,
            headers={**self.headers, "Idempotency-Key": "too-short"},
        )
        self.assertEqual(invalid.status_code, 400, invalid.text)

    def test_create_route_fails_closed_when_recovery_key_is_missing(self):
        payload = {
            "name": "route-missing-recovery-key-must-not-create",
            "organization_id": "org_contract",
            "project_id": "proj_contract",
            "tenant_id": "tenant_contract",
            "role": "developer",
        }
        idem = "route-missing-recovery-key-operation-0001"
        before = security_manager.list_api_keys(organization_id="org_contract")
        with patch.dict(os.environ, {"SYNAPSE_API_KEY_RECOVERY_KEY": ""}):
            response = self.client.post(
                "/api/auth/keys/create",
                json=payload,
                headers={**self.headers, "Idempotency-Key": idem},
            )
        after = security_manager.list_api_keys(organization_id="org_contract")
        self.assertEqual(response.status_code, 503, response.text)
        before_ids = {key["key_id"] for key in before}
        after_ids = {key["key_id"] for key in after}
        self.assertEqual(after_ids, before_ids)

    def test_api_key_lifecycle_uncertain_outcomes_are_counted_without_identifiers(self):
        from synapse_memory.api import fastapi_server as srv

        with srv._metrics_lock:
            before = dict(srv._api_key_lifecycle_uncertain_outcomes)
        payload = {
            "name": "metrics-uncertain-create",
            "organization_id": "org_contract",
            "project_id": "proj_contract",
            "tenant_id": "tenant_contract",
            "role": "developer",
        }
        headers = {
            **self.headers,
            "Idempotency-Key": "metrics-uncertain-create-operation-0001",
        }
        try:
            with patch.object(
                security_manager,
                "create_api_key_operation",
                side_effect=RuntimeError("synthetic lost commit acknowledgement"),
            ):
                response = self.client.post(
                    "/api/auth/keys/create", json=payload, headers=headers
                )
            self.assertEqual(response.status_code, 503, response.text)
            metrics = self.client.get("/metrics").text
            for operation in ("create", "revoke", "rotate", "confirm"):
                expected = (
                    f'synapse_api_key_lifecycle_uncertain_outcomes_total'
                    f'{{operation="{operation}"}} '
                    f'{before[operation] + (1 if operation == "create" else 0)}'
                )
                self.assertIn(expected, metrics)
            self.assertNotIn("metrics-uncertain-create-operation-0001", metrics)
            with self.assertRaises(ValueError):
                srv._record_api_key_lifecycle_uncertain_outcome("tenant-root")
        finally:
            with srv._metrics_lock:
                srv._api_key_lifecycle_uncertain_outcomes.clear()
                srv._api_key_lifecycle_uncertain_outcomes.update(before)

    def test_create_route_replays_same_secret_and_rejects_payload_substitution(self):
        headers = {
            **self.headers,
            "Idempotency-Key": "route-create-replay-operation-0001",
        }
        payload = {
            "name": "minted-child-key-route-replay",
            "organization_id": "org_contract",
            "project_id": "proj_contract",
            "tenant_id": "tenant_contract",
            "role": "developer",
        }
        first = self.client.post("/api/auth/keys/create", json=payload, headers=headers)
        replay = self.client.post("/api/auth/keys/create", json=payload, headers=headers)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(replay.status_code, 200, replay.text)
        first_data = first.json()["data"]
        replay_data = replay.json()["data"]
        self.assertEqual(first_data["operation_id"], replay_data["operation_id"])
        self.assertEqual(first_data["key_id"], replay_data["key_id"])
        self.assertEqual(first_data["api_key"], replay_data["api_key"])
        self.assertFalse(first_data["replayed"])
        self.assertTrue(replay_data["replayed"])

        substituted = {**payload, "name": "different-child-key-same-idempotency"}
        conflict = self.client.post(
            "/api/auth/keys/create", json=substituted, headers=headers
        )
        self.assertEqual(conflict.status_code, 409, conflict.text)

    def test_revoke_route_requires_idempotency_key_even_for_unknown_target(self):
        response = self.client.post(
            "/api/auth/keys/revoke",
            json={"key_id": "key_does_not_exist_for_idempotency_test"},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 400, response.text)

    def test_revoke_route_commits_one_replayed_lifecycle_operation(self):
        created = self.client.post(
            "/api/auth/keys/create",
            json={
                "name": "route-revoke-target",
                "organization_id": "org_contract",
                "project_id": "proj_contract",
                "tenant_id": "tenant_contract",
                "role": "developer",
            },
            headers={**self.headers, "Idempotency-Key": "route-revoke-create-target-0001"},
        )
        self.assertEqual(created.status_code, 200, created.text)
        key_id = created.json()["data"]["key_id"]
        revoke_headers = {
            **self.headers,
            "Idempotency-Key": "route-revoke-operation-replay-0001",
        }
        first = self.client.post(
            "/api/auth/keys/revoke", json={"key_id": key_id}, headers=revoke_headers
        )
        replay = self.client.post(
            "/api/auth/keys/revoke", json={"key_id": key_id}, headers=revoke_headers
        )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(replay.status_code, 200, replay.text)
        first_data = first.json()["data"]
        replay_data = replay.json()["data"]
        self.assertEqual(first_data["status"], "REVOKED")
        self.assertEqual(first_data["operation_id"], replay_data["operation_id"])
        self.assertFalse(first_data["replayed"])
        self.assertTrue(replay_data["replayed"])

    def test_rotate_route_requires_idempotency_key_before_target_lookup(self):
        response = self.client.post(
            "/api/auth/keys/rotate",
            json={"key_id": "key_does_not_exist_for_rotation_idempotency_test"},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 400, response.text)

    def test_rotate_route_requires_replacement_proof_and_confirms_idempotently(self):
        created = self.client.post(
            "/api/auth/keys/create",
            json={
                "name": "route-rotate-target",
                "organization_id": "org_contract",
                "project_id": "proj_contract",
                "tenant_id": "tenant_contract",
                "role": "developer",
            },
            headers={**self.headers, "Idempotency-Key": "route-rotate-create-target-0001"},
        )
        self.assertEqual(created.status_code, 200, created.text)
        old_key_id = created.json()["data"]["key_id"]
        rotate_headers = {
            **self.headers,
            "Idempotency-Key": "route-rotate-operation-replay-0001",
        }
        rotate_payload = {"key_id": old_key_id}
        first = self.client.post(
            "/api/auth/keys/rotate", json=rotate_payload, headers=rotate_headers
        )
        replay = self.client.post(
            "/api/auth/keys/rotate", json=rotate_payload, headers=rotate_headers
        )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(replay.status_code, 200, replay.text)
        first_data = first.json()["data"]
        replay_data = replay.json()["data"]
        self.assertEqual(first_data["status"], "PENDING_CONFIRMATION")
        self.assertEqual(first_data["operation_id"], replay_data["operation_id"])
        self.assertEqual(first_data["api_key"], replay_data["api_key"])
        self.assertFalse(first_data["replayed"])
        self.assertTrue(replay_data["replayed"])

        replacement_headers = {
            "X-Synapse-API-Key": first_data["api_key"],
            "X-Tenant-ID": "tenant_contract",
        }
        confirmation_url = (
            "/api/auth/keys/operations/" + first_data["operation_id"] + "/confirm"
        )
        confirmed = self.client.post(confirmation_url, headers=replacement_headers)
        replayed_confirmation = self.client.post(
            confirmation_url, headers=replacement_headers
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertEqual(replayed_confirmation.status_code, 200, replayed_confirmation.text)
        self.assertEqual(confirmed.json()["data"]["status"], "ROTATED")
        self.assertEqual(
            replayed_confirmation.json()["data"]["operation_id"],
            first_data["operation_id"],
        )


if __name__ == "__main__":
    unittest.main()
