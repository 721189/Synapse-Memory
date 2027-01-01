"""Canonical SynapseMemory Python client (Phase 6.1).

Small, typed surface over the REST gateway — the supported path for
external applications. Handles auth headers, timeouts, retries on
retryable (429/5xx) failures, and the canonical {success, data} envelope.
"""
from __future__ import annotations

import time
import re
import ipaddress
from urllib.parse import urlparse
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import requests

__all__ = ["SynapseClient", "SynapseError", "CreateResult", "QueryResult"]

SDK_VERSION = "1.5.3"
API_COMPAT_VERSION = "v1"


def _validated_base_url(value: str) -> str:
    """Require TLS for remote endpoints; allow plaintext only on loopback."""
    if not isinstance(value, str):
        raise ValueError("base_url must be an absolute HTTP(S) URL")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("base_url must be an absolute HTTP(S) URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("base_url must not contain credentials, query, or fragment")
    try:
        parsed.port  # Force urllib to validate the port syntax/range.
    except ValueError as exc:
        raise ValueError("base_url contains an invalid port") from exc
    host = parsed.hostname.lower()
    is_loopback = host == "localhost"
    try:
        is_loopback = is_loopback or ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    if parsed.scheme != "https" and not is_loopback:
        raise ValueError("HTTPS is required for non-loopback Synapse endpoints")
    return value.rstrip("/")


class SynapseError(Exception):
    def __init__(self, message: str, *, status: Optional[int] = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


@dataclass
class CreateResult:
    id: str
    status: str
    token_cost: int
    tenant_id: str


@dataclass
class QueryResult:
    fused_context: str
    injected_nodes_count: int
    injected_nodes: List[Dict[str, Any]]
    storage_backend: str
    retrieval_as_of: Optional[float] = None
    retrieval_id: Optional[str] = None
    protected_constraints_count: int = 0
    protected_constraints_token_cost: int = 0


class SynapseClient:
    """Synchronous client; also usable as a context manager."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8008",
        api_key: Optional[str] = None,
        tenant_id: str = "default",
        timeout: float = 10.0,
        max_retries: int = 3,
    ):
        if timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        if max_retries < 0:
            raise ValueError("max_retries must be zero or greater")
        self.base_url = _validated_base_url(base_url)
        self.api_key = api_key
        self.tenant_id = tenant_id
        self.timeout = timeout
        self.max_retries = max_retries
        self._session = requests.Session()

    def __enter__(self) -> "SynapseClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        self._session.close()

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json", "X-Tenant-ID": self.tenant_id}
        if self.api_key:
            headers["X-Synapse-API-Key"] = self.api_key
        return headers

    def _request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        retry_safe: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Perform a request without automatically replaying ambiguous writes.

        GET/HEAD/OPTIONS are retry-safe by default. POST requests are not
        retried unless the caller explicitly opts in with a proven idempotency
        contract. This matters for /query too: retrieval updates access counts and
        last-access timestamps. Mutation requests are not replayed after an
        ambiguous timeout or 5xx response.
        """
        url = f"{self.base_url}{path}"
        method = method.upper()
        safe = method in {"GET", "HEAD", "OPTIONS"} if retry_safe is None else retry_safe
        max_attempts = self.max_retries + 1 if safe else 1
        last_error: Optional[SynapseError] = None

        for attempt in range(max_attempts):
            retry_after: Optional[float] = None
            try:
                resp = self._session.request(
                    method, url, json=payload, headers=self._headers(),
                    timeout=self.timeout, allow_redirects=False,
                )
            except requests.RequestException:
                if not safe:
                    raise SynapseError(
                        "Connection failed during an authenticated write; the outcome is unknown "
                        "and was not automatically retried.",
                        retryable=False,
                    ) from None
                last_error = SynapseError("Connection failed while contacting Synapse API", retryable=True)
            else:
                if 300 <= resp.status_code < 400:
                    raise SynapseError(
                        "Redirect refused for an authenticated request; "
                        "configure the final HTTPS endpoint directly.",
                        status=resp.status_code,
                    )
                if resp.status_code in (429, 502, 503, 504):
                    if not safe:
                        raise SynapseError(
                            f"Transient HTTP {resp.status_code} for a non-replay-safe request; "
                            "automatic retry suppressed to avoid duplicate mutations.",
                            status=resp.status_code,
                            retryable=True,
                        )
                    # Upstream error bodies may contain prompts, memory content, or
                    # other tenant data. Never copy them into SDK exceptions.
                    last_error = SynapseError(
                        f"Retryable HTTP {resp.status_code} from Synapse API",
                        status=resp.status_code,
                        retryable=True,
                    )
                    header = resp.headers.get("Retry-After")
                    if header:
                        try:
                            retry_after = max(0.0, float(header))
                        except ValueError:
                            try:
                                retry_after = max(
                                    0.0,
                                    (parsedate_to_datetime(header) - datetime.now(timezone.utc)).total_seconds(),
                                )
                            except (TypeError, ValueError, OverflowError):
                                retry_after = None
                elif not resp.ok:
                    # Do not expose untrusted upstream response bodies to callers.
                    raise SynapseError(
                        f"Request failed with HTTP {resp.status_code}",
                        status=resp.status_code,
                    )
                else:
                    try:
                        body = resp.json()
                    except ValueError:
                        raise SynapseError(
                            "Synapse API returned invalid JSON",
                            status=resp.status_code,
                        ) from None
                    if isinstance(body, dict) and "success" in body:
                        if not body["success"]:
                            # FastAPI error envelopes may omit "data"; reject them
                            # regardless of shape and never expose their error field.
                            raise SynapseError(
                                "Synapse API reported an unsuccessful request",
                                status=resp.status_code,
                            )
                        if "data" in body:
                            return body["data"]
                    return body

            if attempt < max_attempts - 1:
                backoff = min(2.0, 0.25 * (2 ** attempt))
                time.sleep(retry_after if retry_after is not None else backoff)

        raise last_error or SynapseError("Request failed")

    def create_memory(
        self,
        content: str,
        category: str = "interaction",
        confidence: float = 0.95,
        *,
        source_type: str = "unspecified",
        source_id: Optional[str] = None,
        observed_at: Optional[float] = None,
        valid_from: Optional[float] = None,
        valid_until: Optional[float] = None,
        trust_level: str = "unverified",
        subject_id: Optional[str] = None,
    ) -> CreateResult:
        """Create a memory with optional source and temporal provenance metadata."""
        payload: Dict[str, Any] = {
            "content": content,
            "category": category,
            "confidence": confidence,
            "source_type": source_type,
            "trust_level": trust_level,
        }
        if subject_id is not None:
            if not isinstance(subject_id, str) or not subject_id:
                raise ValueError("subject_id must be non-empty UTF-8 text of at most 1024 bytes")
            try:
                subject_bytes = subject_id.encode("utf-8", errors="strict")
            except UnicodeEncodeError as exc:
                raise ValueError("subject_id must be valid UTF-8 text") from exc
            if len(subject_bytes) > 1024:
                raise ValueError("subject_id must be non-empty UTF-8 text of at most 1024 bytes")
            payload["subject_id"] = subject_id
        for key, value in (
            ("source_id", source_id),
            ("observed_at", observed_at),
            ("valid_from", valid_from),
            ("valid_until", valid_until),
        ):
            if value is not None:
                payload[key] = value
        data = self._request("POST", "/ingest", payload)
        return CreateResult(id=data["id"], status=data["status"], token_cost=data["token_cost"], tenant_id=data["tenant_id"])

    def retrieve(
        self,
        query: str,
        max_tokens: int = 1500,
        *,
        as_of: Optional[float] = None,
        run_id: Optional[str] = None,
        protected_constraints: Optional[List[Dict[str, str]]] = None,
        subject_id: Optional[str] = None,
    ) -> QueryResult:
        """Retrieve context, reserving budget for mandatory caller-supplied constraints."""
        payload: Dict[str, Any] = {"prompt": query, "maxTokens": max_tokens}
        if protected_constraints is not None:
            payload["protected_constraints"] = protected_constraints
        if subject_id is not None:
            if not isinstance(subject_id, str) or not subject_id:
                raise ValueError("subject_id must be non-empty UTF-8 text of at most 1024 bytes")
            try:
                subject_bytes = subject_id.encode("utf-8", errors="strict")
            except UnicodeEncodeError as exc:
                raise ValueError("subject_id must be valid UTF-8 text") from exc
            if len(subject_bytes) > 1024:
                raise ValueError("subject_id must be non-empty UTF-8 text of at most 1024 bytes")
            payload["subject_id"] = subject_id
        if as_of is not None:
            payload["asOf"] = as_of
        if run_id is not None:
            if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", run_id):
                raise ValueError("run_id must match [A-Za-z0-9._:-] and be 1–128 characters")
            payload["run_id"] = run_id
        data = self._request("POST", "/query", payload)
        return QueryResult(
            fused_context=data.get("fused_context", ""),
            injected_nodes_count=data.get("injected_nodes_count", 0),
            injected_nodes=data.get("injected_nodes", []),
            storage_backend=data.get("active_storage_backend", "unknown"),
            retrieval_as_of=data.get("retrieval_as_of"),
            retrieval_id=data.get("retrieval_id"),
            protected_constraints_count=data.get("protected_constraints_count", 0),
            protected_constraints_token_cost=data.get("protected_constraints_token_cost", 0),
        )

    def list_memories(self, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be an integer between 1 and 200")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        return self._request("GET", f"/api/memories/list?limit={limit}&offset={offset}")

    def erase_subject(self, subject_id: str) -> Dict[str, Any]:
        """Request subject-scoped deletion and return its signed receipt.

        The server must have subject-reference and Ed25519 signing keys
        configured. This operation is not automatically retried because each
        request appends a distinct receipt to the tenant hash chain.
        """
        if not isinstance(subject_id, str) or not subject_id:
            raise ValueError("subject_id must be non-empty UTF-8 text of at most 1024 bytes")
        try:
            subject_bytes = subject_id.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            raise ValueError("subject_id must be valid UTF-8 text") from exc
        if len(subject_bytes) > 1024:
            raise ValueError("subject_id must be non-empty UTF-8 text of at most 1024 bytes")
        return self._request(
            "POST", "/api/memories/erase-subject", {"subject_id": subject_id},
        )

    def delete_memory(self, memory_id: str) -> Dict[str, Any]:
        if not isinstance(memory_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", memory_id):
            raise ValueError("memory_id must match [A-Za-z0-9._:-] and be 1–128 characters")
        return self._request("DELETE", f"/api/memories/{memory_id}")

    def retract_memory(self, memory_id: str, reason: str) -> Dict[str, Any]:
        """Retract (but do not hard-delete) evidence for this tenant."""
        if not isinstance(memory_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", memory_id):
            raise ValueError("memory_id must match [A-Za-z0-9._:-] and be 1–128 characters")
        if not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,127}", reason):
            raise ValueError("reason must be a 1–128 character lowercase snake_case code")
        return self._request(
            "POST", f"/api/memories/{memory_id}/retract", {"reason": reason},
            retry_safe=True,
        )

    def feedback(self, memory_id: str, feedback_type: str) -> Dict[str, Any]:
        return self._request("POST", "/feedback", {"memory_id": memory_id, "feedback_type": feedback_type})

    def create_agent_run(self, run_id: str) -> Dict[str, Any]:
        """Create (idempotently) a tenant-bound persistent run trace."""
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", run_id):
            raise ValueError("run_id must match [A-Za-z0-9._:-] and be 1–128 characters")
        return self._request(
            "POST", "/api/agent-runs", {"run_id": run_id, "schema_version": 1}, retry_safe=True
        )

    def append_agent_run_event(self, run_id: str, event: Any) -> Dict[str, Any]:
        """Append one versioned event. Stable event IDs make retry safe."""
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", run_id):
            raise ValueError("run_id must match [A-Za-z0-9._:-] and be 1–128 characters")
        if hasattr(event, "to_dict") and callable(event.to_dict):
            payload = event.to_dict()
        elif isinstance(event, dict):
            payload = dict(event)
        else:
            raise TypeError("event must be a RunEvent or JSON-compatible event dictionary")
        if payload.get("run_id") != run_id:
            raise ValueError("event run_id does not match run_id")
        if not isinstance(payload.get("event_id"), str) or not payload["event_id"]:
            raise ValueError("event must include a stable event_id")
        return self._request(
            "POST", f"/api/agent-runs/{run_id}/events", payload, retry_safe=True
        )

    def upload_agent_run(self, run: Any) -> Dict[str, Any]:
        """Persist an in-memory SynapseRun after it finishes.

        The API appends events in the run's original order. Re-uploading the same
        run is idempotent because create-run and event IDs are stable. A partial
        upload can be retried by calling this method again.
        """
        run_id = getattr(run, "run_id", None)
        events = getattr(run, "events", None)
        if not isinstance(run_id, str) or not run_id or events is None:
            raise TypeError("run must expose run_id and events (for example, SynapseRun)")
        summary = self.create_agent_run(run_id)
        uploaded = []
        for event in events:
            uploaded.append(self.append_agent_run_event(run_id, event))
        return {
            "run": summary,
            "events_submitted": len(uploaded),
            "events_inserted": sum(1 for result in uploaded if not result.get("duplicate", False)),
            "events_deduplicated": sum(1 for result in uploaded if result.get("duplicate", False)),
            "last_sequence_number": uploaded[-1]["sequence_number"] if uploaded else 0,
        }

    def health(self) -> Dict[str, Any]:
        return self._request("GET", "/health")

    def readiness(self) -> Dict[str, Any]:
        return self._request("GET", "/readiness")
