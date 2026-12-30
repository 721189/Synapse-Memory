"""Tenant-isolated persistence for metadata-only agent run traces.

The store accepts a deliberately narrow event contract. It never persists prompts,
tool arguments, tool results, memory content, or arbitrary caller-provided payloads.
"""
from __future__ import annotations

import json
import math
import re
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple

from synapse_memory.runtime import RunEventType, RunStatus
from synapse_memory.core.runtime_config import parse_bool_env

__all__ = [
    "RunTraceStore",
    "RunTraceError",
    "RunNotFoundError",
    "RunConflictError",
]

_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_TENANT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_FINGERPRINT_RE = re.compile(r"^[a-fA-F0-9]{64}$")
_SUBJECT_REF_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}:[a-f0-9]{64}$")
_SAFE_LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,127}$")
_ALLOWED_REASONS = {
    "succeeded", "failed", "aborted", "limit_exceeded", "timed_out",
    "timeout", "max_steps", "max_tool_calls", "repeated_tool_call_failures",
    "budget_exceeded", "verification_failed", "unknown_outcome", "cancelled",
    "manual_stop", "approval_required", "approval_granted", "approval_denied",
    "safe_transient_retry", "retry_not_safe", "postcondition_passed", "postcondition_failed",
    "cancellation_requested",
}
_TERMINAL_STATUSES = {
    RunStatus.SUCCEEDED.value,
    RunStatus.FAILED.value,
    RunStatus.ABORTED.value,
    RunStatus.LIMIT_EXCEEDED.value,
    RunStatus.TIMED_OUT.value,
}
_ALLOWED_SCORE_KEYS = {
    "relevance_score", "retrieval_score", "lexical_rank", "dense_score",
    "rrf_score", "decay_multiplier", "bm25_score", "semantic_score",
    "sparse_rank", "dense_rank", "fused_score",
}
_ALLOWED_EVIDENCE_KEYS = {
    "memory_id", "rank", "score_components", "token_cost", "packed",
    "created_at", "supersedes", "superseded_by", "source_type", "source_id",
    "observed_at", "valid_from", "valid_until", "trust_level",
    "supersession_reason", "retracted_at", "retraction_reason", "subject_ref",
}


class RunTraceError(RuntimeError):
    """Base class for trace storage failures."""


class RunNotFoundError(RunTraceError):
    """Raised when a run does not exist inside the authenticated tenant."""


class RunConflictError(RunTraceError):
    """Raised when an event conflicts with an existing run lifecycle."""


def _as_dict(cursor: Any, row: Any) -> Dict[str, Any]:
    if hasattr(row, "keys"):
        return {key: row[key] for key in row.keys()}
    return {description[0]: value for description, value in zip(cursor.description, row)}


def _iso_timestamp(value: Any) -> Optional[str]:
    if value is None:
        return None
    return datetime.fromtimestamp(float(value), timezone.utc).isoformat().replace("+00:00", "Z")


def _epoch_timestamp(value: Any) -> float:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("event timestamp must include a timezone")
        result = value.timestamp()
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        result = float(value)
    elif isinstance(value, str):
        candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
        parsed = datetime.fromisoformat(candidate)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("event timestamp must include a timezone")
        result = parsed.timestamp()
    else:
        raise ValueError("event timestamp must be a timezone-aware datetime or finite epoch")
    if not math.isfinite(result):
        raise ValueError("event timestamp must be finite")
    return result


class RunTraceStore:
    """SQLite/PostgreSQL trace store layered over an initialized Synapse store."""

    def __init__(
        self,
        backend: Any,
        *,
        require_subject_attribution: Optional[bool] = None,
        validate_retrieval_evidence: Optional[bool] = None,
    ):
        self.backend = backend
        self.is_postgres = callable(getattr(backend, "_set_tenant_context", None))
        # Constructor flags may enable the policy, but must never disable a
        # deployment-wide environment requirement.
        env_requires_attribution = parse_bool_env(
            "SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION", default=False
        )
        self.require_subject_attribution = (
            env_requires_attribution or bool(require_subject_attribution)
        )
        # Evidence liveness checks are required whenever subject erasure is
        # enabled, even if ingestion does not globally require subject IDs.
        # Preserve legacy trace-only behavior for callers that do not enable
        # either strict attribution or explicit erasure validation.
        self.validate_retrieval_evidence = (
            self.require_subject_attribution or bool(validate_retrieval_evidence)
        )

    def _validate_tenant(self, tenant_id: str) -> str:
        if not isinstance(tenant_id, str) or not _TENANT_ID_RE.fullmatch(tenant_id):
            raise ValueError("tenant_id must match [A-Za-z0-9_.-] and be 1–128 characters")
        return tenant_id

    def _validate_id(self, value: Any, field_name: str) -> str:
        if not isinstance(value, str) or not _ID_RE.fullmatch(value):
            raise ValueError(f"{field_name} must match [A-Za-z0-9._:-] and be 1–128 characters")
        return value

    @contextmanager
    def _session(self, tenant_id: str, *, write: bool = False) -> Iterator[Tuple[Any, Any]]:
        tenant = self._validate_tenant(tenant_id)
        if self.is_postgres and not getattr(self.backend, "is_connected", False):
            raise RunTraceError("Persistent agent traces require an available PostgreSQL connection.")
        conn = None
        cursor = None
        try:
            conn = self.backend._get_connection()
            if self.is_postgres:
                cursor = conn.cursor()
                self.backend._set_tenant_context(cursor, tenant)
                if write:
                    # Serialize tenant trace writes with subject-erasure scans.
                    # The matching lock is acquired by SubjectErasureService
                    # before it scrubs and verifies agent_run_events.
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                        (f"synapse-memory:trace-tenant:{tenant}",),
                    )
            else:
                if write:
                    conn.execute("BEGIN IMMEDIATE;")
                cursor = conn.cursor()
            yield conn, cursor
            conn.commit()
        except BaseException as exc:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            if isinstance(exc, (RunTraceError, ValueError, TypeError)) or not isinstance(exc, Exception):
                raise
            raise RunTraceError("Agent trace storage operation failed.") from None
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
            if conn is not None:
                if self.is_postgres:
                    self.backend._return_connection(conn)
                elif getattr(self.backend, "db_path", None) != ":memory:":
                    try:
                        conn.close()
                    except Exception:
                        pass

    def _placeholder(self) -> str:
        return "%s" if self.is_postgres else "?"

    def _run_result(self, row: Mapping[str, Any], *, created: Optional[bool] = None) -> Dict[str, Any]:
        result = {
            "run_id": row["run_id"],
            "schema_version": int(row["schema_version"]),
            "status": row["status"],
            "started_at": _iso_timestamp(row["started_at"]),
            "created_at": _iso_timestamp(row["created_at"]),
            "updated_at": _iso_timestamp(row["updated_at"]),
            "event_count": int(row["event_count"]),
        }
        if created is not None:
            result["created"] = created
        return result

    def create_run(
        self,
        tenant_id: str,
        run_id: str,
        *,
        schema_version: int = 1,
        started_at: Optional[float] = None,
    ) -> Dict[str, Any]:
        tenant = self._validate_tenant(tenant_id)
        run = self._validate_id(run_id, "run_id")
        if isinstance(schema_version, bool) or not isinstance(schema_version, int) or schema_version != 1:
            raise ValueError("unsupported run schema_version; supported version is 1")
        now = time.time()
        start_time = now if started_at is None else _epoch_timestamp(started_at)
        p = self._placeholder()
        with self._session(tenant, write=True) as (_conn, cur):
            cur.execute(
                f"INSERT INTO agent_runs "
                f"(tenant_id, run_id, schema_version, status, started_at, created_at, updated_at, event_count) "
                f"VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, 0) "
                f"ON CONFLICT (tenant_id, run_id) DO NOTHING",
                (tenant, run, schema_version, RunStatus.CREATED.value, start_time, now, now),
            )
            created = cur.rowcount == 1
            cur.execute(
                f"SELECT run_id, schema_version, status, started_at, created_at, updated_at, event_count "
                f"FROM agent_runs WHERE tenant_id = {p} AND run_id = {p}",
                (tenant, run),
            )
            row = cur.fetchone()
            if row is None:
                raise RunTraceError("Run was not available after create.")
            record = _as_dict(cur, row)
            if int(record["schema_version"]) != schema_version:
                raise RunConflictError("run_id already exists with a different schema version.")
            return self._run_result(record, created=created)

    def _safe_metadata(self, event: Mapping[str, Any], event_type: str) -> str:
        retrieval_id = event.get("retrieval_id")
        retrieval_as_of = event.get("retrieval_as_of")
        protected_count = event.get("protected_constraints_count")
        protected_token_cost = event.get("protected_constraints_token_cost")
        evidence = event.get("memory_evidence") or []
        if event_type != RunEventType.MEMORY_RETRIEVAL.value:
            if (
                retrieval_id is not None or retrieval_as_of is not None or evidence
                or protected_count is not None or protected_token_cost is not None
            ):
                raise ValueError("retrieval metadata is only valid on memory.retrieval events")
            return "{}"
        if retrieval_as_of is not None and (
            isinstance(retrieval_as_of, bool)
            or not isinstance(retrieval_as_of, (int, float))
            or not math.isfinite(retrieval_as_of)
            or retrieval_as_of < 0
        ):
            raise ValueError("retrieval_as_of must be a finite non-negative timestamp")
        if not isinstance(retrieval_id, str) or not _ID_RE.fullmatch(retrieval_id):
            raise ValueError("memory.retrieval events require a non-empty retrieval_id")
        if (protected_count is None) != (protected_token_cost is None):
            raise ValueError("protected constraint count and token cost must be supplied together")
        if protected_count is not None and (
            isinstance(protected_count, bool)
            or not isinstance(protected_count, int)
            or not 0 <= protected_count <= 8
        ):
            raise ValueError("protected_constraints_count must be an integer between 0 and 8")
        if protected_token_cost is not None and (
            isinstance(protected_token_cost, bool)
            or not isinstance(protected_token_cost, int)
            or not 0 <= protected_token_cost <= 8000
        ):
            raise ValueError("protected_constraints_token_cost must be an integer between 0 and 8000")
        if not isinstance(evidence, list) or len(evidence) > 100:
            raise ValueError("memory_evidence must be a list of at most 100 records")
        safe_evidence: List[Dict[str, Any]] = []
        seen_ids = set()
        for item in evidence:
            if not isinstance(item, Mapping) or set(item) - _ALLOWED_EVIDENCE_KEYS:
                raise ValueError("memory_evidence contains unsupported fields")
            memory_id = item.get("memory_id")
            if not isinstance(memory_id, str) or not _ID_RE.fullmatch(memory_id):
                raise ValueError("memory evidence has an invalid memory_id")
            if memory_id in seen_ids:
                raise ValueError("memory evidence IDs must be unique within a retrieval")
            seen_ids.add(memory_id)
            rank = item.get("rank")
            if isinstance(rank, bool) or not isinstance(rank, int) or rank < 1:
                raise ValueError("memory evidence rank must be a positive integer")
            token_cost = item.get("token_cost", 0)
            if isinstance(token_cost, bool) or not isinstance(token_cost, int) or token_cost < 0:
                raise ValueError("memory evidence token_cost must be a non-negative integer")
            packed = item.get("packed", False)
            if not isinstance(packed, bool):
                raise ValueError("memory evidence packed must be boolean")
            scores = item.get("score_components", {})
            if not isinstance(scores, Mapping) or set(scores) - _ALLOWED_SCORE_KEYS:
                raise ValueError("memory evidence contains unsupported score components")
            normalized_scores: Dict[str, float] = {}
            for key, score in scores.items():
                if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
                    raise ValueError("memory score components must be finite numbers")
                normalized_scores[key] = float(score)
            normalized: Dict[str, Any] = {
                "memory_id": memory_id,
                "rank": rank,
                "score_components": normalized_scores,
                "token_cost": token_cost,
                "packed": packed,
            }
            subject_ref = item.get("subject_ref")
            if subject_ref is not None:
                if not isinstance(subject_ref, str) or not _SUBJECT_REF_RE.fullmatch(subject_ref):
                    raise ValueError("memory evidence subject_ref is invalid")
                normalized["subject_ref"] = subject_ref
            created_at = item.get("created_at")
            if created_at is not None:
                if isinstance(created_at, bool) or not isinstance(created_at, (int, float)) or not math.isfinite(created_at):
                    raise ValueError("memory created_at must be a finite timestamp")
                normalized["created_at"] = float(created_at)
            for lineage_key in ("supersedes", "superseded_by"):
                lineage_id = item.get(lineage_key)
                if lineage_id is not None:
                    if not isinstance(lineage_id, str) or not _ID_RE.fullmatch(lineage_id):
                        raise ValueError("memory lineage ID is invalid")
                    normalized[lineage_key] = lineage_id
            source_type = item.get("source_type")
            if source_type is not None:
                if source_type not in {"unspecified", "user", "tool", "document", "system", "import"}:
                    raise ValueError("memory source_type is invalid")
                normalized["source_type"] = source_type
            source_id = item.get("source_id")
            if source_id is not None:
                if not isinstance(source_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,256}", source_id):
                    raise ValueError("memory source_id is invalid")
                normalized["source_id"] = source_id
            trust_level = item.get("trust_level")
            if trust_level is not None:
                if trust_level not in {"unverified", "low", "medium", "high", "authoritative"}:
                    raise ValueError("memory trust_level is invalid")
                normalized["trust_level"] = trust_level
            for timestamp_key in ("observed_at", "valid_from", "valid_until", "retracted_at"):
                timestamp_value = item.get(timestamp_key)
                if timestamp_value is not None:
                    if (
                        isinstance(timestamp_value, bool)
                        or not isinstance(timestamp_value, (int, float))
                        or not math.isfinite(timestamp_value)
                        or timestamp_value < 0
                    ):
                        raise ValueError(f"memory {timestamp_key} must be a finite non-negative timestamp")
                    normalized[timestamp_key] = float(timestamp_value)
            for reason_key in ("supersession_reason", "retraction_reason"):
                reason_value = item.get(reason_key)
                if reason_value is not None:
                    if not isinstance(reason_value, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,127}", reason_value):
                        raise ValueError(f"memory {reason_key} is invalid")
                    normalized[reason_key] = reason_value
            safe_evidence.append(normalized)
        metadata_object: Dict[str, Any] = {
            "retrieval_id": retrieval_id, "memory_evidence": safe_evidence,
        }
        if retrieval_as_of is not None:
            metadata_object["retrieval_as_of"] = float(retrieval_as_of)
        if protected_count is not None:
            metadata_object["protected_constraints_count"] = protected_count
            metadata_object["protected_constraints_token_cost"] = protected_token_cost
        metadata = json.dumps(
            metadata_object,
            ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
        if len(metadata.encode("utf-8")) > 65536:
            raise ValueError("retrieval metadata exceeds the 64 KiB limit")
        return metadata

    def remove_memory_evidence(self, tenant_id: str, memory_ids: List[str]) -> Dict[str, int]:
        """Remove deleted memory IDs from retrieval evidence without deleting run history.

        Every event row for the tenant is locked/read in one write transaction.
        Matching memory evidence entries and lineage references are scrubbed;
        run/event lifecycle metadata and unrelated evidence remain unchanged.
        """
        tenant = self._validate_tenant(tenant_id)
        ids = set()
        for memory_id in memory_ids:
            ids.add(self._validate_id(memory_id, "memory_id"))
        if not ids:
            return {"events_updated": 0, "evidence_removed": 0, "lineage_references_removed": 0, "remaining_hits": 0}

        p = self._placeholder()
        events_updated = 0
        evidence_removed = 0
        lineage_references_removed = 0
        with self._session(tenant, write=True) as (_conn, cur):
            cur.execute(
                f"SELECT run_id, sequence_number, metadata_json "
                f"FROM agent_run_events WHERE tenant_id = {p} "
                f"ORDER BY run_id, sequence_number" + (" FOR UPDATE" if self.is_postgres else ""),
                (tenant,),
            )
            rows = cur.fetchall()
            for row in rows:
                record = _as_dict(cur, row)
                raw_metadata = record.get("metadata_json") or "{}"
                try:
                    metadata = json.loads(raw_metadata)
                except (TypeError, ValueError):
                    raise RunTraceError("Stored agent trace metadata is invalid; evidence cleanup aborted.") from None
                if not isinstance(metadata, dict):
                    raise RunTraceError("Stored agent trace metadata is invalid; evidence cleanup aborted.")
                evidence = metadata.get("memory_evidence", [])
                if not isinstance(evidence, list):
                    raise RunTraceError("Stored memory evidence is invalid; evidence cleanup aborted.")
                retained = []
                removed = 0
                lineage_removed = 0
                for item in evidence:
                    if not isinstance(item, dict):
                        raise RunTraceError("Stored memory evidence is invalid; evidence cleanup aborted.")
                    if item.get("memory_id") in ids:
                        removed += 1
                        continue
                    cleaned = dict(item)
                    for lineage_key in ("supersedes", "superseded_by"):
                        if cleaned.get(lineage_key) in ids:
                            cleaned.pop(lineage_key, None)
                            lineage_removed += 1
                    retained.append(cleaned)
                if not removed and not lineage_removed:
                    continue
                metadata["memory_evidence"] = retained
                serialized = json.dumps(
                    metadata, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":"), allow_nan=False,
                )
                cur.execute(
                    f"UPDATE agent_run_events SET metadata_json = {p} "
                    f"WHERE tenant_id = {p} AND run_id = {p} AND sequence_number = {p}",
                    (serialized, tenant, record["run_id"], record["sequence_number"]),
                )
                events_updated += 1
                evidence_removed += removed
                lineage_references_removed += lineage_removed

            cur.execute(
                f"SELECT metadata_json FROM agent_run_events WHERE tenant_id = {p}",
                (tenant,),
            )
            remaining_hits = 0
            for row in cur.fetchall():
                record = _as_dict(cur, row)
                try:
                    metadata = json.loads(record.get("metadata_json") or "{}")
                except (TypeError, ValueError):
                    raise RunTraceError("Stored agent trace metadata is invalid; evidence cleanup aborted.") from None
                if not isinstance(metadata, dict) or not isinstance(metadata.get("memory_evidence", []), list):
                    raise RunTraceError("Stored memory evidence is invalid; evidence cleanup aborted.")
                for item in metadata.get("memory_evidence", []):
                    if not isinstance(item, dict):
                        raise RunTraceError("Stored memory evidence is invalid; evidence cleanup aborted.")
                    if (
                        item.get("memory_id") in ids
                        or item.get("supersedes") in ids
                        or item.get("superseded_by") in ids
                    ):
                        remaining_hits += 1
            if remaining_hits:
                raise RunTraceError("Memory evidence cleanup post-check failed.")
        return {
            "events_updated": events_updated,
            "evidence_removed": evidence_removed,
            "lineage_references_removed": lineage_references_removed,
            "remaining_hits": remaining_hits,
        }

    def append_event(self, tenant_id: str, run_id: str, event: Mapping[str, Any]) -> Dict[str, Any]:
        tenant = self._validate_tenant(tenant_id)
        run = self._validate_id(run_id, "run_id")
        if not isinstance(event, Mapping):
            raise TypeError("event must be a mapping")
        if event.get("run_id") != run:
            raise ValueError("event run_id does not match the target run")
        schema_version = event.get("schema_version", 1)
        if isinstance(schema_version, bool) or schema_version != 1:
            raise ValueError("unsupported event schema_version; supported version is 1")
        event_id = self._validate_id(event.get("event_id"), "event_id")
        event_type = event.get("event_type")
        status = event.get("run_status")
        event_types = {item.value for item in RunEventType}
        statuses = {item.value for item in RunStatus}
        if event_type not in event_types:
            raise ValueError("unsupported event_type")
        if status not in statuses:
            raise ValueError("unsupported run_status")
        timestamp = _epoch_timestamp(event.get("timestamp"))
        step_index = event.get("step_index")
        tool_call_index = event.get("tool_call_index")
        for name, value in (("step_index", step_index), ("tool_call_index", tool_call_index)):
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
                raise ValueError(f"{name} must be a positive integer when supplied")
        tool_name = event.get("tool_name")
        if tool_name is not None and (
            not isinstance(tool_name, str) or not _SAFE_LABEL_RE.fullmatch(tool_name)
        ):
            raise ValueError("tool_name must be a safe identifier of at most 128 characters")
        fingerprint = event.get("tool_fingerprint")
        if fingerprint is not None and (not isinstance(fingerprint, str) or not _FINGERPRINT_RE.fullmatch(fingerprint)):
            raise ValueError("tool_fingerprint must be a 64-character hexadecimal digest")
        reason = event.get("reason")
        error_type = event.get("error_type")
        if reason is not None and (
            not isinstance(reason, str) or reason not in _ALLOWED_REASONS
        ):
            raise ValueError("reason must be a recognized event reason code")
        if error_type is not None and (
            not isinstance(error_type, str) or not _SAFE_LABEL_RE.fullmatch(error_type)
        ):
            raise ValueError("error_type must be a safe exception type identifier")
        metadata_json = self._safe_metadata(event, event_type)
        now = time.time()
        p = self._placeholder()
        with self._session(tenant, write=True) as (_conn, cur):
            cur.execute(
                f"SELECT status, event_count, schema_version FROM agent_runs "
                f"WHERE tenant_id = {p} AND run_id = {p}" + (" FOR UPDATE" if self.is_postgres else ""),
                (tenant, run),
            )
            row = cur.fetchone()
            if row is None and event_type == RunEventType.RUN_STARTED.value:
                cur.execute(
                    f"INSERT INTO agent_runs "
                    f"(tenant_id, run_id, schema_version, status, started_at, created_at, updated_at, event_count) "
                    f"VALUES ({p}, {p}, 1, {p}, {p}, {p}, {p}, 0) "
                    f"ON CONFLICT (tenant_id, run_id) DO NOTHING",
                    (tenant, run, RunStatus.CREATED.value, timestamp, now, now),
                )
                cur.execute(
                    f"SELECT status, event_count, schema_version FROM agent_runs "
                    f"WHERE tenant_id = {p} AND run_id = {p}" + (" FOR UPDATE" if self.is_postgres else ""),
                    (tenant, run),
                )
                row = cur.fetchone()
            if row is None:
                raise RunNotFoundError("Run not found for the authenticated tenant.")
            run_row = _as_dict(cur, row)
            if int(run_row["schema_version"]) != schema_version:
                raise RunConflictError("event schema version does not match the run.")

            # Every retrieval evidence ID must resolve to a live memory in this
            # tenant. Persisted provenance is bound to the actual memory row;
            # caller-supplied source IDs or timestamps must never become detached
            # personal-data references that subject erasure cannot locate.
            # The tenant trace-write lock is already held by _session(): erasure
            # cannot scrub/post-check and then have stale evidence land behind it.
            if (
                self.validate_retrieval_evidence
                and event_type == RunEventType.MEMORY_RETRIEVAL.value
            ):
                metadata = json.loads(metadata_json)
                evidence = metadata.get("memory_evidence", [])
                if evidence:
                    evidence_ids = sorted({
                        value
                        for item in evidence
                        for value in (
                            item["memory_id"], item.get("supersedes"), item.get("superseded_by")
                        )
                        if value is not None
                    })
                    marks = ", ".join(p for _ in evidence_ids)
                    cur.execute(
                        f"SELECT id, subject_ref, created_at, supersedes, "
                        f"superseded_by, source_type, source_id, observed_at, valid_from, "
                        f"valid_until, trust_level, supersession_reason, retracted_at, "
                        f"retraction_reason FROM memories "
                        f"WHERE tenant_id = {p} AND id IN ({marks})",
                        (tenant, *evidence_ids),
                    )
                    live_memories = {}
                    for memory_row in cur.fetchall():
                        memory_record = _as_dict(cur, memory_row)
                        live_memories[str(memory_record["id"])] = memory_record

                    provided_evidence = event.get("memory_evidence") or []
                    persistent_fields = (
                        "created_at", "supersedes", "superseded_by",
                        "source_type", "source_id", "observed_at", "valid_from",
                        "valid_until", "trust_level", "supersession_reason",
                        "retracted_at", "retraction_reason",
                    )
                    for index, item in enumerate(evidence):
                        memory_id = item["memory_id"]
                        stored_memory_record = live_memories.get(memory_id)
                        if stored_memory_record is None or any(
                            reference is not None and reference not in live_memories
                            for reference in (item.get("supersedes"), item.get("superseded_by"))
                        ):
                            raise RunConflictError(
                                "retrieval evidence references a missing memory or lineage target."
                            )
                        original = (
                            provided_evidence[index]
                            if index < len(provided_evidence)
                            and isinstance(provided_evidence[index], Mapping)
                            else {}
                        )
                        if any(
                            field in original and original[field] != stored_memory_record.get(field)
                            for field in persistent_fields
                        ):
                            raise RunConflictError(
                                "retrieval evidence provenance does not match its stored memory."
                            )
                        stored_subject_ref = stored_memory_record.get("subject_ref")
                        if (
                            item.get("subject_ref") is not None
                            and item.get("subject_ref") != stored_subject_ref
                        ):
                            raise RunConflictError(
                                "retrieval evidence subject does not match its stored memory."
                            )
                        if stored_subject_ref is not None:
                            item["subject_ref"] = stored_subject_ref
                        else:
                            item.pop("subject_ref", None)

                    # Inject the database-authored subject reference even when
                    # public API callers omitted it; the erasure scrubber relies
                    # on this binding after the memory row has been deleted.
                    metadata_json = json.dumps(
                        metadata, ensure_ascii=False, sort_keys=True,
                        separators=(",", ":"), allow_nan=False,
                    )

            cur.execute(
                f"SELECT sequence_number, event_type, timestamp, run_status, tool_fingerprint, tool_name, "
                f"step_index, tool_call_index, reason, error_type, metadata_json "
                f"FROM agent_run_events WHERE tenant_id = {p} AND run_id = {p} AND event_id = {p}",
                (tenant, run, event_id),
            )
            duplicate_row = cur.fetchone()
            if duplicate_row is not None:
                duplicate = _as_dict(cur, duplicate_row)
                same = (
                    duplicate["event_type"] == event_type
                    and duplicate["run_status"] == status
                    and math.isclose(float(duplicate["timestamp"]), timestamp, abs_tol=0.000001)
                    and duplicate["tool_fingerprint"] == fingerprint
                    and duplicate["tool_name"] == tool_name
                    and duplicate["step_index"] == step_index
                    and duplicate["tool_call_index"] == tool_call_index
                    and duplicate["reason"] == reason
                    and duplicate["error_type"] == error_type
                    and (duplicate["metadata_json"] or "{}") == metadata_json
                )
                if not same:
                    raise RunConflictError("event_id has already been used for different event data.")
                return {
                    "run_id": run, "event_id": event_id,
                    "sequence_number": int(duplicate["sequence_number"]),
                    "duplicate": True,
                }

            current_status = run_row["status"]
            current_count = int(run_row["event_count"])
            last_event_type = None
            if current_count:
                cur.execute(
                    f"SELECT event_type FROM agent_run_events "
                    f"WHERE tenant_id = {p} AND run_id = {p} ORDER BY sequence_number DESC LIMIT 1",
                    (tenant, run),
                )
                last_event_row = cur.fetchone()
                if last_event_row is not None:
                    last_event = _as_dict(cur, last_event_row)
                    last_event_type = last_event["event_type"]

            if current_count == 0 and event_type != RunEventType.RUN_STARTED.value:
                raise RunConflictError("the first run event must be run.started.")
            if current_count > 0 and event_type == RunEventType.RUN_STARTED.value:
                raise RunConflictError("run.started may only be the first event.")
            if event_type == RunEventType.RUN_STARTED.value and status != RunStatus.RUNNING.value:
                raise RunConflictError("run.started must have run_status=running.")
            if event_type == RunEventType.RUN_FINISHED.value and status not in _TERMINAL_STATUSES:
                raise RunConflictError("run.finished must have a terminal run_status.")

            # Match the runtime's explicit lifecycle: ordinary work stays running;
            # only stop notifications may switch to a terminal state before finish.
            if event_type == RunEventType.TOOL_CALL_BLOCKED.value and status != RunStatus.LIMIT_EXCEEDED.value:
                raise RunConflictError("tool_call.blocked must have run_status=limit_exceeded.")
            if event_type == RunEventType.LIMIT_EXCEEDED.value and status not in {
                RunStatus.LIMIT_EXCEEDED.value, RunStatus.TIMED_OUT.value
            }:
                raise RunConflictError("run.limit_exceeded must have a limit terminal status.")
            if event_type == RunEventType.RUN_CANCELLED.value and status != RunStatus.ABORTED.value:
                raise RunConflictError("run.cancelled must have run_status=aborted.")
            if event_type not in {
                RunEventType.RUN_STARTED.value,
                RunEventType.RUN_FINISHED.value,
                RunEventType.RUN_CANCELLED.value,
                RunEventType.TOOL_CALL_BLOCKED.value,
                RunEventType.LIMIT_EXCEEDED.value,
            } and status != RunStatus.RUNNING.value:
                raise RunConflictError("non-terminal work events must have run_status=running.")

            if current_status in _TERMINAL_STATUSES:
                allow_limit_followup = (
                    current_status == RunStatus.LIMIT_EXCEEDED.value
                    and last_event_type == RunEventType.TOOL_CALL_BLOCKED.value
                    and event_type == RunEventType.LIMIT_EXCEEDED.value
                    and status == current_status
                )
                allow_finish = (
                    event_type == RunEventType.RUN_FINISHED.value
                    and status == current_status
                    and last_event_type != RunEventType.RUN_FINISHED.value
                )
                if not (allow_limit_followup or allow_finish):
                    raise RunConflictError("run is terminal; no further events may be appended.")
            elif event_type == RunEventType.LIMIT_EXCEEDED.value and status not in {
                RunStatus.LIMIT_EXCEEDED.value, RunStatus.TIMED_OUT.value
            }:
                raise RunConflictError("invalid run limit status.")

            next_sequence = current_count + 1
            cur.execute(
                f"INSERT INTO agent_run_events "
                f"(tenant_id, run_id, sequence_number, event_id, schema_version, event_type, timestamp, "
                f"run_status, step_index, tool_call_index, tool_name, tool_fingerprint, reason, error_type, "
                f"metadata_json, recorded_at) "
                f"VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p})",
                (
                    tenant, run, next_sequence, event_id, schema_version, event_type, timestamp, status,
                    step_index, tool_call_index, tool_name, fingerprint, reason, error_type, metadata_json, now,
                ),
            )
            if event_type == RunEventType.RUN_STARTED.value:
                cur.execute(
                    f"UPDATE agent_runs SET status = {p}, event_count = {p}, updated_at = {p}, started_at = {p} "
                    f"WHERE tenant_id = {p} AND run_id = {p}",
                    (status, next_sequence, now, timestamp, tenant, run),
                )
            else:
                cur.execute(
                    f"UPDATE agent_runs SET status = {p}, event_count = {p}, updated_at = {p} "
                    f"WHERE tenant_id = {p} AND run_id = {p}",
                    (status, next_sequence, now, tenant, run),
                )
            return {
                "run_id": run, "event_id": event_id,
                "sequence_number": next_sequence, "duplicate": False,
            }

    def get_run(self, tenant_id: str, run_id: str) -> Dict[str, Any]:
        tenant = self._validate_tenant(tenant_id)
        run = self._validate_id(run_id, "run_id")
        p = self._placeholder()
        with self._session(tenant) as (_conn, cur):
            cur.execute(
                f"SELECT run_id, schema_version, status, started_at, created_at, updated_at, event_count "
                f"FROM agent_runs WHERE tenant_id = {p} AND run_id = {p}",
                (tenant, run),
            )
            row = cur.fetchone()
            if row is None:
                raise RunNotFoundError("Run not found for the authenticated tenant.")
            return self._run_result(_as_dict(cur, row))

    def list_runs(self, tenant_id: str, *, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        tenant = self._validate_tenant(tenant_id)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be an integer between 1 and 100")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        p = self._placeholder()
        with self._session(tenant) as (_conn, cur):
            cur.execute(
                f"SELECT run_id, schema_version, status, started_at, created_at, updated_at, event_count "
                f"FROM agent_runs WHERE tenant_id = {p} ORDER BY updated_at DESC, run_id LIMIT {p} OFFSET {p}",
                (tenant, limit, offset),
            )
            return [self._run_result(_as_dict(cur, row)) for row in cur.fetchall()]

    def _decode_stored_metadata(self, raw_metadata: Any, event_type: str) -> Dict[str, Any]:
        """Parse and revalidate persisted metadata before exposing a trace event.

        Database contents are not trusted merely because writes normally pass
        through append_event: legacy rows, manual changes, or corruption may
        violate the current metadata contract.
        """
        def reject_duplicate_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
            result: Dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate JSON object key")
                result[key] = value
            return result

        def reject_nonstandard_constant(_value: str) -> None:
            raise ValueError("non-standard JSON numeric constant")

        try:
            metadata = json.loads(
                raw_metadata or "{}",
                object_pairs_hook=reject_duplicate_keys,
                parse_constant=reject_nonstandard_constant,
            )
            if not isinstance(metadata, dict):
                raise ValueError("trace metadata must be a JSON object")
            if event_type not in {item.value for item in RunEventType}:
                raise ValueError("stored trace event type is unsupported")

            if event_type != RunEventType.MEMORY_RETRIEVAL.value:
                if metadata:
                    raise ValueError("non-retrieval event metadata must be empty")
                return {}

            allowed_keys = {
                "retrieval_id",
                "memory_evidence",
                "retrieval_as_of",
                "protected_constraints_count",
                "protected_constraints_token_cost",
            }
            if set(metadata) - allowed_keys:
                raise ValueError("trace metadata contains unsupported fields")

            # Reuse the ingestion validator so persisted retrieval evidence
            # must satisfy exactly the same allowlists and value constraints.
            canonical_json = self._safe_metadata(metadata, event_type)
            normalized = json.loads(canonical_json)
            # SQLite persists the exact compact Python serialization. PostgreSQL's
            # guarded erasure function edits JSONB and stores PostgreSQL's textual
            # JSONB rendering, whose whitespace and object-key order differ from
            # Python's canonical encoder. Both backends still undergo duplicate-key,
            # schema, type, allowlist, and semantic normalization checks above.
            if not self.is_postgres and canonical_json != (raw_metadata or "{}"):
                raise ValueError("stored trace metadata is not canonically serialized")
            if normalized != metadata:
                raise ValueError("stored trace metadata is not canonical")
            return normalized
        except (TypeError, ValueError, OverflowError):
            raise RunTraceError(
                "Stored agent trace metadata is invalid; trace retrieval aborted."
            ) from None

    def list_events(
        self, tenant_id: str, run_id: str, *, limit: int = 100, offset: int = 0
    ) -> List[Dict[str, Any]]:
        tenant = self._validate_tenant(tenant_id)
        run = self._validate_id(run_id, "run_id")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer between 1 and 500")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        p = self._placeholder()
        with self._session(tenant) as (_conn, cur):
            cur.execute(
                f"SELECT 1 FROM agent_runs WHERE tenant_id = {p} AND run_id = {p}",
                (tenant, run),
            )
            if cur.fetchone() is None:
                raise RunNotFoundError("Run not found for the authenticated tenant.")
            cur.execute(
                f"SELECT sequence_number, event_id, schema_version, event_type, timestamp, run_status, "
                f"step_index, tool_call_index, tool_name, tool_fingerprint, reason, error_type, metadata_json, recorded_at "
                f"FROM agent_run_events WHERE tenant_id = {p} AND run_id = {p} "
                f"ORDER BY sequence_number ASC LIMIT {p} OFFSET {p}",
                (tenant, run, limit, offset),
            )
            result = []
            for row in cur.fetchall():
                item = _as_dict(cur, row)
                raw_metadata = item.pop("metadata_json")
                metadata = self._decode_stored_metadata(raw_metadata, item["event_type"])
                item["timestamp"] = _iso_timestamp(item["timestamp"])
                item["recorded_at"] = _iso_timestamp(item.pop("recorded_at"))
                item["schema_version"] = int(item["schema_version"])
                item["sequence_number"] = int(item["sequence_number"])
                item.update(metadata)
                result.append(item)
            return result

    def delete_run(
        self,
        tenant_id: str,
        run_id: str,
        audit_callback: Optional[Callable[[Any, Any], None]] = None,
    ) -> bool:
        tenant = self._validate_tenant(tenant_id)
        run = self._validate_id(run_id, "run_id")
        p = self._placeholder()
        with self._session(tenant, write=True) as (_conn, cur):
            if self.is_postgres:
                # PostgreSQL runtime roles cannot directly DELETE from either
                # trace table. The SECURITY DEFINER function checks the signed,
                # transaction-bound tenant context; its parent DELETE performs
                # the FK cascade without widening table privileges.
                cur.execute(
                    "SELECT public.synapse_delete_agent_run(%s, %s)",
                    (tenant, run),
                )
                result = cur.fetchone()
                deleted = bool(result[0]) if result else False
            else:
                # Explicitly delete children as well: this remains correct even on old
                # SQLite connections created before foreign-key enforcement was enabled.
                cur.execute(
                    f"DELETE FROM agent_run_events WHERE tenant_id = {p} AND run_id = {p}",
                    (tenant, run),
                )
                cur.execute(
                    f"DELETE FROM agent_runs WHERE tenant_id = {p} AND run_id = {p}",
                    (tenant, run),
                )
                deleted = cur.rowcount > 0
            if audit_callback is not None:
                audit_callback(_conn, deleted)
            return deleted
