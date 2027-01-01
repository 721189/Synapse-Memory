"""Tenant-isolation and lifecycle tests for persistent agent run traces."""
import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timezone

from synapse_memory.core.run_trace_store import (
    RunConflictError,
    RunNotFoundError,
    RunTraceError,
    RunTraceStore,
)
from synapse_memory.core.sqlite_db import SQLiteMemoryStore
from synapse_memory.runtime import (
    RunCancelled, RunEventType, RunPolicy, RunStatus, RunToolCallLimitExceeded, SynapseRun,
)


class TestRunTraceStore(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.backend = SQLiteMemoryStore(self.db_path, fail_closed=True)
        self.traces = RunTraceStore(self.backend)

    def tearDown(self):
        try:
            self.backend.close()
        except Exception:
            pass
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.db_path + suffix)
            except OSError:
                pass

    def _completed_run(self, run_id="trace-run-01"):
        run = SynapseRun(run_id=run_id, policy=RunPolicy(max_steps=8, max_tool_calls=2))
        with run:
            run.record_memory_retrieval(
                [
                    {
                        "id": "memory-01",
                        "rank": 1,
                        "relevance_score": 0.91,
                        "retrieval_score": 0.88,
                        "token_cost": 17,
                        "created_at": 1_760_000_000.0,
                        "supersedes": "memory-old",
                        "content": "PRIVATE_MEMORY_CONTENT_MUST_NOT_BE_RECORDED",
                        "query": "PRIVATE_QUERY_MUST_NOT_BE_RECORDED",
                    },
                    {
                        "id": "memory-02",
                        "rank": 2,
                        "relevance_score": 0.43,
                        "token_cost": 19,
                        "created_at": 1_759_000_000.0,
                    },
                ],
                packed_memory_ids=["memory-01"],
                retrieval_id="retrieval-01",
            )
            run.call_tool("lookup_customer", {"customer_id": "cust-01"}, lambda **kwargs: "private result")
        return run

    def _persist(self, tenant_id, run):
        self.traces.create_run(tenant_id, run.run_id)
        results = [
            self.traces.append_event(tenant_id, run.run_id, event.to_dict())
            for event in run.events
        ]
        return results

    def test_trace_store_inherits_strict_attribution_environment(self):
        with patch.dict(os.environ, {"SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION": "true"}):
            traces = RunTraceStore(self.backend)
        self.assertTrue(traces.require_subject_attribution)
        self.assertTrue(traces.validate_retrieval_evidence)

    def test_explicit_false_flags_cannot_disable_strict_deployment_policy(self):
        with patch.dict(os.environ, {"SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION": "true"}):
            traces = RunTraceStore(
                self.backend,
                require_subject_attribution=False,
                validate_retrieval_evidence=False,
            )
        self.assertTrue(traces.require_subject_attribution)
        self.assertTrue(traces.validate_retrieval_evidence)

    def test_trace_store_rejects_invalid_strict_attribution_environment(self):
        with patch.dict(os.environ, {"SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION": "treu"}):
            with self.assertRaisesRegex(RuntimeError, "must be a boolean value"):
                RunTraceStore(self.backend)

    def test_persists_ordered_events_and_metadata_only_retrieval_evidence(self):
        run = self._completed_run()
        self._persist("tenant-alpha", run)

        summary = self.traces.get_run("tenant-alpha", run.run_id)
        events = self.traces.list_events("tenant-alpha", run.run_id, limit=100)

        self.assertEqual(summary["status"], RunStatus.SUCCEEDED.value)
        self.assertEqual(summary["event_count"], len(run.events))
        self.assertEqual([e["sequence_number"] for e in events], list(range(1, len(run.events) + 1)))
        retrieval = next(e for e in events if e["event_type"] == RunEventType.MEMORY_RETRIEVAL.value)
        self.assertEqual(retrieval["retrieval_id"], "retrieval-01")
        self.assertEqual(retrieval["memory_evidence"][0]["memory_id"], "memory-01")
        self.assertTrue(retrieval["memory_evidence"][0]["packed"])
        self.assertFalse(retrieval["memory_evidence"][1]["packed"])
        self.assertEqual(retrieval["memory_evidence"][0]["score_components"]["relevance_score"], 0.91)

        serialized = repr(events)
        self.assertNotIn("PRIVATE_MEMORY_CONTENT_MUST_NOT_BE_RECORDED", serialized)
        self.assertNotIn("PRIVATE_QUERY_MUST_NOT_BE_RECORDED", serialized)
        self.assertNotIn("private result", serialized)
        self.assertNotIn("cust-01", serialized)
        self.assertNotIn("customer_id", serialized)

    def test_list_events_fails_closed_on_corrupt_or_unsupported_stored_metadata(self):
        corrupt_payloads = (
            "{",
            "[]",
            ' { "retrieval_id": "retrieval-01", "memory_evidence": [] } ',
            '{"retrieval_id":"retrieval-01","memory_evidence":[],"retrieval_as_of":NaN}',
            '{"retrieval_id":"retrieval-01","memory_evidence":[],"prompt":"PRIVATE_TRACE_FIELD"}',
            '{"retrieval_id":"retrieval-01","memory_evidence":[{"memory_id":"memory-01","rank":1,"content":"PRIVATE_TRACE_FIELD"}]}',
            '{"retrieval_id":"retrieval-01","retrieval_id":"attacker","memory_evidence":[]}',
        )
        for index, raw_metadata in enumerate(corrupt_payloads):
            with self.subTest(index=index):
                run = self._completed_run(f"trace-corrupt-metadata-{index}")
                self._persist("tenant-alpha", run)
                retrieval_event = next(
                    event for event in self.traces.list_events("tenant-alpha", run.run_id)
                    if event["event_type"] == RunEventType.MEMORY_RETRIEVAL.value
                )

                conn = self.backend._get_connection()
                try:
                    conn.execute(
                        "UPDATE agent_run_events SET metadata_json = ? "
                        "WHERE tenant_id = ? AND run_id = ? AND sequence_number = ?",
                        (
                            raw_metadata,
                            "tenant-alpha",
                            run.run_id,
                            retrieval_event["sequence_number"],
                        ),
                    )
                    conn.commit()
                finally:
                    conn.close()

                with self.assertRaises(RunTraceError) as caught:
                    self.traces.list_events("tenant-alpha", run.run_id)
                self.assertNotIn("PRIVATE_TRACE_FIELD", str(caught.exception))
                self.assertNotIn("attacker", str(caught.exception))

    def test_list_events_rejects_metadata_on_non_retrieval_events(self):
        run = self._completed_run("trace-non-retrieval-metadata")
        self._persist("tenant-alpha", run)
        first_event = self.traces.list_events("tenant-alpha", run.run_id)[0]

        conn = self.backend._get_connection()
        try:
            conn.execute(
                "UPDATE agent_run_events SET metadata_json = ? "
                "WHERE tenant_id = ? AND run_id = ? AND sequence_number = ?",
                ('{"unexpected":"PRIVATE_TRACE_FIELD"}', "tenant-alpha", run.run_id, first_event["sequence_number"]),
            )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(RunTraceError):
            self.traces.list_events("tenant-alpha", run.run_id)

    def test_strict_trace_provenance_is_bound_to_live_memory_and_subject(self):
        subject_ref = "v1:" + ("a" * 64)
        tombstone_ref = "t1:" + ("b" * 64)
        memory_id = "trace-provenance-memory"
        self.backend.insert_memory({
            "id": memory_id,
            "content": "synthetic provenance fixture",
            "category": "fact",
            "confidence": 0.9,
            "created_at": 1760000000.0,
            "embedding": [0.1] * 384,
            "tenant_id": "tenant-alpha",
            "token_cost": 17,
            "source_type": "document",
            "source_id": "stored-source-01",
            "subject_ref": subject_ref,
            "tombstone_ref": tombstone_ref,
        })
        strict_traces = RunTraceStore(self.backend, validate_retrieval_evidence=True)
        run_id = "trace-provenance-bound"
        strict_traces.create_run("tenant-alpha", run_id)
        strict_traces.append_event("tenant-alpha", run_id, {
            "schema_version": 1,
            "event_id": "evt-provenance-start",
            "run_id": run_id,
            "event_type": RunEventType.RUN_STARTED.value,
            "timestamp": datetime.now(timezone.utc),
            "run_status": RunStatus.RUNNING.value,
        })

        forged = {
            "schema_version": 1,
            "event_id": "evt-provenance-forged",
            "run_id": run_id,
            "event_type": RunEventType.MEMORY_RETRIEVAL.value,
            "timestamp": datetime.now(timezone.utc),
            "run_status": RunStatus.RUNNING.value,
            "retrieval_id": "retrieval-provenance-forged",
            "memory_evidence": [{
                "memory_id": memory_id,
                "rank": 1,
                "source_id": "unrelated-subject-identifier",
            }],
        }
        with self.assertRaises(RunConflictError):
            strict_traces.append_event("tenant-alpha", run_id, forged)

        valid = dict(forged)
        valid["event_id"] = "evt-provenance-valid"
        valid["retrieval_id"] = "retrieval-provenance-valid"
        valid["memory_evidence"] = [{
            "memory_id": memory_id,
            "rank": 1,
            "source_id": "stored-source-01",
        }]
        strict_traces.append_event("tenant-alpha", run_id, valid)
        events = strict_traces.list_events("tenant-alpha", run_id)
        retrieval = next(
            event for event in events
            if event["event_type"] == RunEventType.MEMORY_RETRIEVAL.value
        )
        evidence = retrieval["memory_evidence"][0]
        self.assertEqual(evidence["source_id"], "stored-source-01")
        self.assertEqual(evidence["subject_ref"], subject_ref)
        self.assertNotIn("unrelated-subject-identifier", repr(events))

    def test_memory_lineage_cannot_cross_subject_boundaries(self):
        tenant_id = "tenant-lineage-boundary"
        subject_a = "v1:" + ("a" * 64)
        tombstone_a = "t1:" + ("b" * 64)
        subject_b = "v1:" + ("c" * 64)
        tombstone_b = "t1:" + ("d" * 64)

        def memory(memory_id, subject_ref, tombstone_ref, **extra):
            value = {
                "id": memory_id,
                "content": "synthetic lineage fixture",
                "category": "fact",
                "confidence": 0.9,
                "created_at": 1760000000.0,
                "embedding": [0.1] * 384,
                "tenant_id": tenant_id,
                "token_cost": 0,
                "subject_ref": subject_ref,
                "tombstone_ref": tombstone_ref,
            }
            value.update(extra)
            return value

        self.backend.insert_memory(memory("lineage-a-1", subject_a, tombstone_a))
        self.backend.insert_memory(memory("lineage-a-2", subject_a, tombstone_a, supersedes="lineage-a-1"))
        # Key rotation changes subject_ref but retains the stable tombstone binding.
        rotated_ref_a = "v2:" + ("e" * 64)
        self.backend.insert_memory(
            memory("lineage-a-rotated", rotated_ref_a, tombstone_a, supersedes="lineage-a-1")
        )
        self.backend.insert_memory(memory("lineage-b-1", subject_b, tombstone_b))

        with self.assertRaisesRegex(RuntimeError, "memory_lineage_subject_violation"):
            self.backend.insert_memory(
                memory("lineage-b-2", subject_b, tombstone_b, supersedes="lineage-a-1")
            )

        with self.assertRaisesRegex(
            sqlite3.IntegrityError, "memory_lineage_subject_violation"
        ):
            with self.backend._get_connection() as conn:
                conn.execute(
                    "UPDATE memories SET supersedes = ? WHERE id = ?",
                    ("lineage-a-1", "lineage-b-1"),
                )

        # The update path must enforce the same subject boundary as insertion.
        self.backend.mark_superseded(
            "lineage-a-1", "lineage-b-1", tenant_id=tenant_id
        )
        original = self.backend.get_memory_by_id("lineage-a-1", tenant_id=tenant_id)
        self.assertIsNotNone(original)
        self.assertIsNone(original.get("superseded_by"))

        self.backend.mark_superseded(
            "lineage-a-1", "lineage-a-2", tenant_id=tenant_id
        )
        original = self.backend.get_memory_by_id("lineage-a-1", tenant_id=tenant_id)
        self.assertEqual(original.get("superseded_by"), "lineage-a-2")

    def test_sqlite_delete_guard_blocks_orphans_and_store_delete_cleans_links(self):
        tenant_id = "tenant-delete-lineage"
        self.backend.insert_memory({
            "id": "delete-lineage-a",
            "content": "synthetic delete fixture A",
            "category": "fact",
            "confidence": 0.9,
            "created_at": 1760000000.0,
            "embedding": [0.1] * 384,
            "tenant_id": tenant_id,
            "token_cost": 0,
        })
        self.backend.insert_memory({
            "id": "delete-lineage-b",
            "content": "synthetic delete fixture B",
            "category": "fact",
            "confidence": 0.9,
            "created_at": 1760000001.0,
            "token_cost": 0,
            "embedding": [0.1] * 384,
            "tenant_id": tenant_id,
            "supersedes": "delete-lineage-a",
        })
        self.backend.mark_superseded(
            "delete-lineage-a", "delete-lineage-b", tenant_id=tenant_id
        )

        with self.assertRaisesRegex(
            sqlite3.IntegrityError, "memory_lineage_references_exist"
        ):
            with self.backend._get_connection() as conn:
                conn.execute(
                    "DELETE FROM memories WHERE id = ? AND tenant_id = ?",
                    ("delete-lineage-a", tenant_id),
                )

        self.backend.delete_memory("delete-lineage-a", tenant_id=tenant_id)
        survivor = self.backend.get_memory_by_id("delete-lineage-b", tenant_id=tenant_id)
        self.assertIsNotNone(survivor)
        self.assertIsNone(survivor.get("supersedes"))
        self.assertIsNone(survivor.get("superseded_by"))

    def test_create_run_and_event_replay_are_idempotent(self):
        run = self._completed_run("trace-idempotent")
        first_create = self.traces.create_run("tenant-alpha", run.run_id)
        second_create = self.traces.create_run("tenant-alpha", run.run_id)
        self.assertTrue(first_create["created"])
        self.assertFalse(second_create["created"])

        first_event = run.events[0].to_dict()
        inserted = self.traces.append_event("tenant-alpha", run.run_id, first_event)
        replayed = self.traces.append_event("tenant-alpha", run.run_id, first_event)
        self.assertFalse(inserted["duplicate"])
        self.assertTrue(replayed["duplicate"])
        self.assertEqual(inserted["sequence_number"], replayed["sequence_number"])

    def test_reusing_event_id_for_different_event_is_rejected(self):
        run = self._completed_run("trace-conflict")
        self.traces.create_run("tenant-alpha", run.run_id)
        first_event = run.events[0].to_dict()
        self.traces.append_event("tenant-alpha", run.run_id, first_event)

        modified = dict(first_event)
        modified["run_status"] = RunStatus.FAILED.value
        with self.assertRaises(RunConflictError):
            self.traces.append_event("tenant-alpha", run.run_id, modified)

    def test_tenant_boundary_applies_to_reads_and_deletes(self):
        run = self._completed_run("trace-tenant-boundary")
        self._persist("tenant-alpha", run)

        with self.assertRaises(RunNotFoundError):
            self.traces.get_run("tenant-beta", run.run_id)
        with self.assertRaises(RunNotFoundError):
            self.traces.list_events("tenant-beta", run.run_id)
        self.assertFalse(self.traces.delete_run("tenant-beta", run.run_id))
        self.assertEqual(self.traces.get_run("tenant-alpha", run.run_id)["event_count"], len(run.events))

    def test_terminal_run_rejects_new_non_duplicate_events(self):
        run = self._completed_run("trace-terminal")
        self._persist("tenant-alpha", run)
        late_event = {
            "schema_version": 1,
            "event_id": "late-event",
            "run_id": run.run_id,
            "event_type": RunEventType.STEP_STARTED.value,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "run_status": RunStatus.RUNNING.value,
            "step_index": 99,
        }
        with self.assertRaises(RunConflictError):
            self.traces.append_event("tenant-alpha", run.run_id, late_event)

    def test_arbitrary_retrieval_content_is_rejected_by_persistence_contract(self):
        run = self._completed_run("trace-untrusted-metadata")
        self.traces.create_run("tenant-alpha", run.run_id)
        event = next(e.to_dict() for e in run.events if e.event_type is RunEventType.MEMORY_RETRIEVAL)
        event["memory_evidence"][0]["content"] = "must not be stored"
        with self.assertRaises(ValueError):
            self.traces.append_event("tenant-alpha", run.run_id, event)

    def test_tool_call_limit_events_persist_until_terminal_finish(self):
        run = SynapseRun(
            run_id="trace-limit-events",
            policy=RunPolicy(max_tool_calls=1),
        )
        with run:
            run.call_tool("first_tool", {}, lambda: "ok")
            with self.assertRaises(RunToolCallLimitExceeded):
                run.call_tool("blocked_tool", {}, lambda: "must-not-run")

        self.assertEqual(run.status, RunStatus.LIMIT_EXCEEDED)
        self._persist("tenant-alpha", run)
        events = self.traces.list_events("tenant-alpha", run.run_id)
        types = [event["event_type"] for event in events]
        self.assertIn(RunEventType.TOOL_CALL_BLOCKED.value, types)
        self.assertIn(RunEventType.LIMIT_EXCEEDED.value, types)
        self.assertEqual(types[-1], RunEventType.RUN_FINISHED.value)
        self.assertEqual(self.traces.get_run("tenant-alpha", run.run_id)["status"], "limit_exceeded")

    def test_duplicate_retrieval_event_with_changed_evidence_is_conflict(self):
        run = self._completed_run("trace-evidence-conflict")
        self.traces.create_run("tenant-alpha", run.run_id)
        retrieval = next(
            event.to_dict()
            for event in run.events
            if event.event_type is RunEventType.MEMORY_RETRIEVAL
        )
        self.traces.append_event("tenant-alpha", run.run_id, run.events[0].to_dict())
        self.traces.append_event("tenant-alpha", run.run_id, retrieval)
        changed = dict(retrieval)
        changed["memory_evidence"] = [dict(item) for item in retrieval["memory_evidence"]]
        changed["memory_evidence"][0]["score_components"] = {"relevance_score": 0.01}
        with self.assertRaises(RunConflictError):
            self.traces.append_event("tenant-alpha", run.run_id, changed)

    def test_retry_and_postcondition_events_persist_as_metadata_only(self):
        calls = 0
        secret = "PRIVATE_TOOL_RESULT_SHOULD_NOT_ENTER_TRACE"

        def transient_tool(**_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConnectionError("temporary connection failure")
            return {"receipt": secret}

        run = SynapseRun(
            run_id="trace-retry-verify",
            policy=RunPolicy(max_steps=10, max_tool_calls=4, max_retry_attempts=2),
        )
        with run:
            run.call_tool_with_retry(
                "read_receipt",
                {"receipt_id": "receipt-1"},
                transient_tool,
                retry_safe=True,
                retry_on=(ConnectionError,),
            )
            run.call_tool_verified(
                "verify_write",
                {"resource_id": "resource-1"},
                lambda **_kwargs: {"accepted": True, "persisted": True},
                postcondition=lambda result: result["persisted"] is True,
            )

        self._persist("tenant-alpha", run)
        events = self.traces.list_events("tenant-alpha", run.run_id)
        types = [event["event_type"] for event in events]
        self.assertIn(RunEventType.TOOL_CALL_RETRYING.value, types)
        self.assertIn(RunEventType.TOOL_CALL_VERIFICATION_PASSED.value, types)
        serialized = repr(events)
        self.assertNotIn(secret, serialized)
        self.assertNotIn("receipt_id", serialized)
        self.assertNotIn("resource_id", serialized)

    def test_cancelled_run_events_persist_through_terminal_finish(self):
        run = SynapseRun(run_id="trace-cancelled-run")
        with run:
            self.assertTrue(run.cancel())
            with self.assertRaises(RunCancelled):
                run.checkpoint()

        self.assertEqual(run.status, RunStatus.ABORTED)
        self._persist("tenant-alpha", run)
        events = self.traces.list_events("tenant-alpha", run.run_id)
        types = [event["event_type"] for event in events]
        self.assertIn(RunEventType.RUN_CANCELLED.value, types)
        self.assertEqual(types[-2], RunEventType.RUN_CANCELLED.value)
        self.assertEqual(types[-1], RunEventType.RUN_FINISHED.value)
        self.assertEqual(events[-2]["run_status"], RunStatus.ABORTED.value)
        self.assertEqual(self.traces.get_run("tenant-alpha", run.run_id)["status"], RunStatus.ABORTED.value)

    def test_cooperative_tool_cancellation_persists_without_post_terminal_failure(self):
        run = SynapseRun(run_id="trace-cooperative-cancel")

        def cooperative_tool(**_kwargs):
            self.assertTrue(run.cancel())
            run.checkpoint()

        with self.assertRaises(RunCancelled):
            with run:
                run.call_tool("cooperative_cancel", {}, cooperative_tool)

        self.assertEqual(run.status, RunStatus.ABORTED)
        event_types = [event.event_type for event in run.events]
        self.assertEqual(
            event_types[-2:],
            [RunEventType.RUN_CANCELLED, RunEventType.RUN_FINISHED],
        )
        self.assertNotIn(RunEventType.TOOL_CALL_FAILED, event_types)

        self._persist("tenant-alpha", run)
        events = self.traces.list_events("tenant-alpha", run.run_id)
        persisted_types = [event["event_type"] for event in events]
        self.assertEqual(
            persisted_types[-2:],
            [RunEventType.RUN_CANCELLED.value, RunEventType.RUN_FINISHED.value],
        )
        self.assertEqual(
            self.traces.get_run("tenant-alpha", run.run_id)["status"],
            RunStatus.ABORTED.value,
        )


    def test_storage_failure_suppresses_driver_exception_context(self):
        secret = "postgresql://private-user:private-password@db.internal/private"

        class FailingCursor:
            def close(self):
                pass

        class FailingConnection:
            def cursor(self):
                return FailingCursor()

            def commit(self):
                raise RuntimeError(secret)

            def rollback(self):
                pass

        class Backend:
            db_path = ":memory:"

            def _get_connection(self):
                return FailingConnection()

        traces = RunTraceStore(Backend())
        with self.assertRaises(RunTraceError) as raised:
            with traces._session("tenant-alpha"):
                pass

        self.assertEqual(str(raised.exception), "Agent trace storage operation failed.")
        self.assertTrue(raised.exception.__suppress_context__)

    def test_delete_removes_run_and_events(self):
        run = self._completed_run("trace-delete")
        self._persist("tenant-alpha", run)
        self.assertTrue(self.traces.delete_run("tenant-alpha", run.run_id))
        with self.assertRaises(RunNotFoundError):
            self.traces.get_run("tenant-alpha", run.run_id)
        self.assertFalse(self.traces.delete_run("tenant-alpha", run.run_id))

    def test_delete_run_audit_callback_failure_rolls_back_trace_deletion(self):
        run = self._completed_run("trace-delete-audit-rollback")
        self._persist("tenant-alpha", run)

        def fail_audit(_connection, _deleted):
            raise RuntimeError("synthetic audit failure")

        with self.assertRaises(RunTraceError):
            self.traces.delete_run(
                "tenant-alpha", run.run_id, audit_callback=fail_audit
            )

        self.assertEqual(
            self.traces.get_run("tenant-alpha", run.run_id)["run_id"],
            run.run_id,
        )


if __name__ == "__main__":
    unittest.main()
