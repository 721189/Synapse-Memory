import json
from datetime import datetime, timezone

from synapse_memory.core.run_trace_store import RunTraceStore
from synapse_memory.core.sqlite_db import SQLiteMemoryStore
from synapse_memory.runtime import RunEventType, RunStatus


def _record_retrieval(traces, tenant, run_id, memory_ids):
    traces.create_run(tenant, run_id)
    traces.append_event(tenant, run_id, {
        "schema_version": 1,
        "event_id": "evt_started",
        "run_id": run_id,
        "event_type": RunEventType.RUN_STARTED.value,
        "timestamp": datetime.now(timezone.utc),
        "run_status": RunStatus.RUNNING.value,
    })
    traces.append_event(tenant, run_id, {
        "schema_version": 1,
        "event_id": "evt_retrieval",
        "run_id": run_id,
        "event_type": RunEventType.MEMORY_RETRIEVAL.value,
        "timestamp": datetime.now(timezone.utc),
        "run_status": RunStatus.RUNNING.value,
        "retrieval_id": "ret_test",
        "memory_evidence": [
            {"memory_id": memory_id, "rank": index, "token_cost": 10, "packed": True, "supersedes": "mem_delete" if memory_id == "mem_keep" else None}
            for index, memory_id in enumerate(memory_ids, start=1)
        ],
    })


def test_remove_memory_evidence_preserves_other_evidence_and_run_history():
    store = SQLiteMemoryStore(":memory:")
    traces = RunTraceStore(store)
    try:
        _record_retrieval(traces, "tenant-a", "run-a", ["mem_delete", "mem_keep"])
        _record_retrieval(traces, "tenant-b", "run-b", ["mem_delete"])

        result = traces.remove_memory_evidence("tenant-a", ["mem_delete"])
        assert result == {"events_updated": 1, "evidence_removed": 1, "lineage_references_removed": 1, "remaining_hits": 0}

        with store._get_connection() as conn:
            row_a = conn.execute(
                "SELECT metadata_json FROM agent_run_events "
                "WHERE tenant_id = ? AND run_id = ? AND event_id = ?",
                ("tenant-a", "run-a", "evt_retrieval"),
            ).fetchone()
            row_b = conn.execute(
                "SELECT metadata_json FROM agent_run_events "
                "WHERE tenant_id = ? AND run_id = ? AND event_id = ?",
                ("tenant-b", "run-b", "evt_retrieval"),
            ).fetchone()

        metadata_a = json.loads(row_a[0])
        metadata_b = json.loads(row_b[0])
        assert [item["memory_id"] for item in metadata_a["memory_evidence"]] == ["mem_keep"]
        assert "supersedes" not in metadata_a["memory_evidence"][0]
        assert [item["memory_id"] for item in metadata_b["memory_evidence"]] == ["mem_delete"]
        assert traces.list_runs("tenant-a")[0]["event_count"] == 2
    finally:
        store.close()


def test_remove_memory_evidence_is_idempotent():
    store = SQLiteMemoryStore(":memory:")
    traces = RunTraceStore(store)
    try:
        _record_retrieval(traces, "tenant-a", "run-a", ["mem_delete"])
        first = traces.remove_memory_evidence("tenant-a", ["mem_delete"])
        second = traces.remove_memory_evidence("tenant-a", ["mem_delete"])
        assert first == {"events_updated": 1, "evidence_removed": 1, "lineage_references_removed": 0, "remaining_hits": 0}
        assert second == {"events_updated": 0, "evidence_removed": 0, "lineage_references_removed": 0, "remaining_hits": 0}
    finally:
        store.close()
