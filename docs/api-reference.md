# Synapse Memory API Contract

**Published Python SDK:** 1.5.2 (PyPI, 2026-12-07) — **HTTP API compat:** v1
**Unpublished source candidate:** 1.5.3 (draft PR #155). Current source may contain changes absent from the 1.5.2 wheel.
**Deployment images:** Compose/Helm defaults remain engine/gateway v1.3.1; SDK, HTTP API compatibility, images and Helm chart use independent version tracks.
**Base URL:** `http://<host>:8008` (engine); the gateway proxies `/api/*` to it.
**Auth:** `X-Synapse-API-Key` header (or `Authorization: Bearer <key>`) on all
endpoints except the unauthenticated telemetry probes (`/liveness`, `/readiness`,
`/health`, `/metrics`). Optional `X-Tenant-ID` header participates in tenant
resolution. Optional `X-Request-ID` is echoed back for end-to-end tracing.
**Success envelope:** `{"success": true, "data": {...}, "request_id": "<id>"}`
**Error envelope:** `{"success": false, "error": "<detail>", "request_id": "<id>"}` —
auth failures always return generic `"Authentication failed."` (HTTP 403);
detail stays in the audit log.

## Canonical vs alias paths

| Canonical path | Aliases | Method |
|---|---|---|
| `/api/memories` | `/api/memories/list` | GET |
| `/api/memories/create` | `/ingest`, `/api/memories/add` | POST |
| `/api/memories/query` | `/query`, `/api/retrieval/knapsack-pack` | POST |
| `/api/security/scrub` | `/api/security/scrub-pii` | POST |

Canonical paths are the documented interface; aliases are stable
compatibility shims returning identical envelopes.

## Permission matrix

| Endpoint | Required scope | Notes |
|---|---|---|
| `GET /liveness`, `GET /readiness`, `GET /health`, `GET /metrics` | none | Unauthenticated probes |
| `GET /api/memories` (+ alias) | `memories:read` | Tenant-scoped list |
| `POST /ingest`, `/api/memories/create`, `/api/memories/add` | `memories:write` | 201 on success; medium/high/authoritative provenance additionally requires `memories:trust` |
| `POST /api/memories/bulk` | `memories:write` | max 100 items, 500KB text |
| `POST /query`, `/api/memories/query`, `/api/retrieval/knapsack-pack` | `memories:read` | Retrieval + packing; optional run correlation also requires `agent-runs:write` |
| `POST /feedback` | `memories:write` | Reinforcement signal |
| trust elevation on `POST /ingest` | `memories:trust` in addition to `memories:write` | `medium`, `high`, and `authoritative` provenance only; not implied by legacy `admin`; platform-admin-only key delegation |
| `DELETE /api/memories/{memory_id}` | `memories:delete` | Ownership enforced |
| `POST /api/memories/clear` | `memories:delete` | Real `deleted_count`; audited |
| `POST /api/security/gdpr-delete` | `memories:delete` | Right-to-erasure; audited |
| `POST /api/security/scrub` (+ alias) | `memories:read` | Best-effort regex-v2 pattern masking; not full DLP |
| `POST /api/auth/keys/create` | `auth:keys:create` | Requires `Idempotency-Key`; durable operation/audit; same-key retry recovers the same one-time secret for up to 24 hours |
| `GET /api/auth/keys` | `auth:keys:list` | Never exposes secrets; workspace admins see their project+tenant, organization admins see their organization, platform admins see deployment-wide keys |
| `POST /api/auth/keys/revoke` | `auth:keys:revoke` | Requires `Idempotency-Key`; mutation and audit are atomic; target must be within caller visibility/delegation ceiling |
| `POST /api/auth/keys/rotate` | `auth:keys:rotate` | Requires `Idempotency-Key`; prepares a replacement and leaves old key active until proof-of-possession confirmation |
| `POST /api/auth/keys/operations/{operation_id}/confirm` | Authenticated replacement key | Confirms rotation; caller must present the exact replacement credential; commits old-key revocation plus confirmation audit |
| `GET /api/auth/audit` | `security:audit:read` | Tenant-scoped; `limit` capped at 200 |
| `GET /api/auth/audit/export` | `security:audit:export` | Tenant-scoped; `limit` capped at 20000 |
| `POST /api/auth/audit/prune` | `security:audit:prune` | Tenant-scoped retention; prune and audit event commit together; body `{"older_than_days": 90}` |

Authorization compatibility: the legacy `admin` scope is a memory-domain
capability only; it does not grant API-key management or audit access. The
legacy `security:audit` grant is recognized only for the canonical
`org_root` + `proj_root` platform-root binding and does not grant global
audit visibility. Global audit read/export/prune requires a system principal.
Tenant resolution remains bound to the caller's authorized tenant selection;
cross-tenant selectors are rejected unless the principal is explicitly
authorized for that operation. A dev-open bypass exists ONLY for a fully
unconfigured local setup (not production, no `SYNAPSE_API_KEY`, no keys
provisioned); once any auth is configured, anonymous requests are 403.

## Agent run traces and retrieval provenance

Trace endpoints use explicit scopes. The legacy admin scope does not imply agent-trace access.

| Endpoint | Required scope | Behavior |
|---|---|---|
| POST /api/agent-runs | agent-runs:write | Create a run summary; idempotent for the same tenant/run ID |
| POST /api/agent-runs/{run_id}/events | agent-runs:write | Append one versioned event; reusing the same event ID and payload is idempotent |
| GET /api/agent-runs | agent-runs:read | List a bounded, tenant-scoped page of summaries |
| GET /api/agent-runs/{run_id} | agent-runs:read | Read one run summary |
| GET /api/agent-runs/{run_id}/events | agent-runs:read | Read chronological metadata-only events |
| DELETE /api/agent-runs/{run_id} | agent-runs:delete | Delete the run and its events for this tenant |

IDs run_id and event_id must match the pattern ^[A-Za-z0-9._:-]{1,128}$. Supported schema version is 1. Run creation accepts run_id, schema_version, and optional tenant_id/tenantId; normal principals remain bound to their key's tenant via resolve_tenant().

The event contract includes event_id, run_id, schema_version, event_type, timezone-aware timestamp, and run_status, plus optional step/tool metadata, a 64-character hexadecimal argument fingerprint, a short reason/error type, and retrieval metadata. Supported event types are run.started, step.started, tool_call.started, tool_call.succeeded, tool_call.failed, tool_call.blocked, run.limit_exceeded, run.finished, and memory.retrieval.

For memory.retrieval, provide a retrieval_id and up to 100 memory_evidence entries. Each entry supports memory_id, positive rank, allowlisted numeric score_components, non-negative token_cost, boolean packed, optional created_at, supersedes/superseded_by, source classification and opaque source ID, observed/validity timestamps, trust classification, and controlled supersession/retraction reason codes. The event may also include retrieval_as_of. The persistence layer rejects arbitrary evidence fields; prompts, queries, raw tool arguments, tool results, and memory content are not stored. A /query request with run_id automatically appends one memory.retrieval event and requires both memories:read and agent-runs:write; query calls without run_id remain unlinked and applications may continue to instrument events manually.

The Node/React dashboard exposes a metadata-only run inspector through the gateway proxy at the same `/api/agent-runs` paths. The proxy forwards the caller's API key and tenant header to the engine; it does not add a cross-tenant service credential or bypass engine authorization. The dashboard requires `agent-runs:read`, supports bounded pagination, and exports only an explicit allowlist of run/event/evidence metadata. Raw prompt, memory, tool argument, and tool result access is not implemented in this MVP; there is no UI toggle that weakens redaction.

Event sequence numbers are assigned transactionally per run. Duplicate event IDs are accepted only when the persisted event fields match; conflicting reuse returns HTTP 409. Missing runs return 404; invalid payloads return 422; database failures return 503. Event listing defaults to 100 and caps at 500; run listing defaults to 50 and caps at 100. The API rate limiter uses a normalized run-route bucket so arbitrary run IDs do not create unlimited rate-limit entries.

On PostgreSQL, memories, agent_runs, agent_run_events, erasure receipt tables, and subject-erasure tombstones have ENABLE/FORCE RLS policies that call the transaction-bound HMAC verifier. The app.current_tenant GUC alone is not trusted; the signed assertion is bound to the database, session login, backend PID, transaction ID, and tenant. SQLite uses tenant predicates in every operation. Apply schema migration v13 and configure SYNAPSE_TENANT_CONTEXT_HMAC_KEY before enabling a least-privilege PostgreSQL runtime role.

## Telemetry (no auth)

### GET /liveness
Process liveness, DB-independent. `{"status": "OK", "timestamp": <float>}`.
K8s `livenessProbe`. Stays OK during a DB outage by design.

### GET /readiness
DB + auth usability. `{"status": "READY", ...}` or HTTP 503 with `reason`.
K8s `readinessProbe`; compose `healthcheck`.

### GET /health
Service telemetry: `storage_backend`, `hnsw_enabled`, `row_level_security`
(`ENFORCED` on pgvector, `TENANT_INDEXED` on sqlite),
`total_indexed_memories`, `embedding_provider`, `engine_budget_solver`,
`auth_engine`. HTTP 503 when the DB is offline.

### GET /metrics
Prometheus text includes request/latency, auth, rate-limit, ingest/retrieval,
memory and pool metrics, plus security-operation health signals:
`synapse_subject_erasure_total{outcome}`,
`synapse_subject_erasure_audit_persistence_total{outcome}`,
`synapse_audit_persistence_failures_total`,
`synapse_api_key_lifecycle_uncertain_outcomes_total{operation}`,
`synapse_api_key_recovery_purge_batches_total{outcome}`,
`synapse_api_key_recovery_envelopes_purged_total`,
`synapse_api_key_recovery_purge_batch_cap_reached_total`, and
`synapse_api_key_recovery_purge_last_success_timestamp_seconds`.
Security counters use fixed outcome labels and expose no tenant, subject, key,
receipt, request or exception identifiers. Metrics are process-local and reset
on restart; scrape every engine replica separately. A purge batch-cap hit means
the worker used all configured batches in one cycle and should be investigated;
it does not prove that rows remain.

## Memory operations

### GET /api/memories (alias: /api/memories/list)
Scope: `memories:read`. Tenant-scoped paginated list.

| Param | Default | Constraints |
|---|---|---|
| `tenant_id` | principal tenant | `^[A-Za-z0-9_\-\.]+$` |
| `category` | — | `^[a-z0-9_\-]+$` |
| `limit` | 50 | clamped 1–200 |
| `offset` | 0 | ≥ 0 |

Response `data`: `{memories, tenant_id, total, limit, offset,
storage_backend}`.

### POST /api/memories/create (aliases: /ingest, /api/memories/add)
Scope: `memories:write`. → HTTP 201. Tenant isolation, field-level
encryption, semantic deduplication, token-cost calculation.

| Field | Required | Default | Constraints |
|---|---|---|---|
| `content` | Yes | — | 1–32000 chars, non-blank |
| `category` | No | `"interaction"` | `^[a-z0-9_\-]+$`, ≤64 chars |
| `confidence` | No | 0.95 | 0.0–1.0 |
| `tenant_id` (`tenantId` alias) | No | from principal | tenant pattern, ≤128 chars |
| `source_type` | No | `unspecified` | `unspecified`, `user`, `tool`, `document`, `system`, or `import` |
| `source_id` | No | null | 1–256 character opaque identifier (letters, digits, period, underscore, colon, hyphen) |
| `observed_at` | No | ingestion time | finite Unix timestamp ≥ 0 |
| `valid_from` / `valid_until` | No | unbounded | finite Unix timestamps; when both supplied, `valid_until` must be later than `valid_from` |
| `trust_level` | No | `unverified` | `unverified`, `low`, `medium`, `high`, or `authoritative`; `medium` and above require `memories:trust` |

Response `data`: `{id, status: "SUCCESS_<action>", token_cost, tenant_id}`.
Trust is caller-declared metadata, not an independent authenticity check. Ordinary
`memories:write` keys may only set `unverified` or `low`; medium/high/authoritative
classification requires a separate `memories:trust` capability, which only a
`platform_admin` may delegate to another key. The legacy `admin` scope neither
implies nor delegates trust elevation. Do not put prompts, PII, secrets, or raw
source text in `source_id`; use an opaque identifier.


### POST /api/memories/bulk
Scope: `memories:write`. Team backfills: `items` (1–100, per-item limits as
above) plus optional `tenant_id` (`tenantId` alias). Whole call rejected with
HTTP 413 past 500KB total text. Blank items are skipped, not errors.
Response `data`: `{tenant_id, ingested, results: [{id, status, token_cost}]}`.

### DELETE /api/memories/{memory_id}
Scope: `memories:delete`. Ownership enforced — a principal cannot delete
another tenant's node. Optional `tenant_id` query param.
Response `data`: `{status: "DELETED", id}`. Idempotent: success envelope even
when the row did not exist. A subject-attributed row is not eligible for this
generic hard-delete path; it returns HTTP 409 and must be removed through
`POST /api/memories/erase-subject` so trace evidence and erasure evidence are
handled together.

### POST /api/memories/{memory_id}/retract
Scope: `memories:delete`. Body: `{"reason":"source_corrected"}`, where the
reason is a controlled lowercase snake_case code (1–128 chars). Retraction is
tenant-scoped, idempotent, audited, and preserves the memory row/provenance
lineage. The record is excluded from retrieval immediately.
Response `data`: `{id, status: "RETRACTED"|"ALREADY_RETRACTED", retracted_at, retraction_reason}`.

### POST /api/memories/clear
Scope: `memories:delete`. Optional body `{"tenant_id": ...}`.
Response `data`: `{status: "CLEARED", tenant_id, deleted_count}` — the real
affected-row count. Audited as `MEMORIES_CLEAR`. Returns HTTP 409 without
deleting anything if the selected scope contains subject-attributed rows;
complete subject erasure for those subjects first.

## Retrieval

### POST /api/memories/query (aliases: /query, /api/retrieval/knapsack-pack)
Scope: `memories:read`. Hybrid vector + lexical RRF fusion, Ebbinghaus decay
(`S = R × D`), 0/1-knapsack token-budget packing.

| Field | Required | Default | Constraints |
|---|---|---|---|
| `prompt` | No* | null | 1–8000 chars |
| `query` | No* | null | alias for `prompt`, 1–8000 chars |
| `max_token_budget` (`maxTokens` alias) | No | 1500 | 50–8000 |
| `category` | No | null | `^[a-z0-9_\-]+$`, ≤64 chars |
| `tenant_id` (`tenantId` alias) | No | from principal | tenant pattern, ≤128 chars |
| `as_of` (`asOf` alias) | No | request time | finite Unix timestamp ≥ 0 |
| `run_id` | No | null | active tenant-scoped run ID; requires `agent-runs:write` |
| `protected_constraints` | No | empty list | Up to 8 required items; each has `kind` (`goal`, `authorization`, `safety`, `invariant`) and non-blank `text` (≤2000 chars); 8000 chars total |

Protected constraints are serialized into a separate **Protected task constraints**
section before optional memories. Their estimated token cost (including section
formatting) is reserved first; optional memories are packed only into the remaining
budget. When the required section alone exceeds `max_token_budget`, the request
fails with HTTP 422. Constraints are never truncated or omitted to make room.
The API returns `protected_constraints_count` and
`protected_constraints_token_cost`. These values are caller-supplied context:
Synapse preserves and budgets them but does not authenticate that the caller is
authorized to assert a policy. Applications must authenticate/derive policy
constraints from their own trusted control plane.

Retrieval filters future-observed, not-yet-valid, expired, superseded, and
retracted memories **before** dense/lexical ranking and top-K selection. Validity
uses the half-open interval `valid_from <= as_of < valid_until`; legacy rows
without `observed_at` use `created_at`. The response includes `retrieval_as_of`
so an evaluation or replay can reproduce the time boundary.

\* At least one of `prompt`/`query` should be non-empty; an empty query
returns any supplied protected section (and no memories), not an error.

Response `data`: `{fused_context, injected_nodes_count, injected_nodes,
active_storage_backend, retrieval_as_of, retrieval_id,
protected_constraints_count, protected_constraints_token_cost}`. When
`run_id` is provided, `/query` appends a metadata-only `memory.retrieval`
event to that active run (rank, scores, token cost, packed flag, memory IDs,
safe provenance, protected-constraint count, and reserved token cost only);
constraint text, query text, and memory contents are not recorded. Packed nodes
preserve `retrieval_score` and `decay_multiplier`; access counts increment per
node; total protected plus optional-memory token estimates never exceed the
requested budget.

## Reinforcement

### POST /feedback
Scope: `memories:write`. `memory_id` (1–256 chars, required),
`feedback_type` (`"positive"`|`"negative"`, required), optional `tenant_id`.
404 when the node is not in the caller's tenant.
Response: `{id, feedback_status: "PROCESSED", old_confidence,
new_confidence, tenant_id}`.


## Enterprise security — operation-specific scopes

### POST /api/auth/keys/create
Required scope: `auth:keys:create`. Requires an `Idempotency-Key` header (16–200
printable characters). Issues an API key; the secret `api_key` is returned only
for the original operation or an exact retry within the 24-hour recovery window.
`name` (1–128 chars, required).
Optional: `organization_id`, `project_id`, and `tenant_id` (omitted values
inherit the caller's bindings); `scopes` (default
`["memories:read","memories:write"]`, 1–16 items); `role` (canonical roles:
`platform_admin`, `organization_admin`, `workspace_admin`, `developer`,
`service`, `viewer`; default `developer`); `ttl_days` (1–3650, default
365). The legacy `admin` role remains schema-compatible for a clear denial,
but cannot be assigned. Wildcard tenant bindings (`tenant_id="*"`) may only
be issued by platform administrators. Existing wildcard-bound non-platform
keys are not grandfathered: all requests are denied, including requests that
omit the tenant selector; denials are attributed to the caller's organization,
never the global `*` tenant partition. Operators must rotate or revoke those credentials
before upgrading.
Response: `{status: "CREATED", operation_id, replayed, api_key, key_id, name, scopes, tenant_id, expires_at}`.

### GET /api/auth/keys
Required scope: `auth:keys:list`. Key metadata only — never secrets.
Workspace administrators see only keys in their project+tenant; organization
administrators see keys within their organization; platform administrators
may list deployment-wide keys.

### POST /api/auth/keys/revoke
Required scope: `auth:keys:revoke`. Requires an `Idempotency-Key` header and
body `{key_id}` (1–128 chars). Only visible targets whose role/scopes are
within the caller's delegation ceiling may be revoked. The key-state change,
operation record and audit row commit together; an exact retry returns the
same operation result. A missing/invisible target returns `NOT_FOUND` and
records the attempt without exposing whether an out-of-scope key exists.
Response for a visible target: `{status: "REVOKED"|"ALREADY_REVOKED", operation_id, replayed, key_id}`;
not-found response: `{status: "NOT_FOUND", key_id}`.

### POST /api/auth/keys/rotate
Required scope: `auth:keys:rotate`. Body `{key_id}`. The target must be
visible and within the caller's delegation ceiling. The request requires an
`Idempotency-Key` and prepares a replacement with the same effective role,
scopes and bindings. Prepare leaves the original key active and returns
`{status: "PENDING_CONFIRMATION", operation_id, replayed, old_key_id, api_key, key_id, expires_at}`.

After securely receiving the replacement credential, authenticate with it and
call `POST /api/auth/keys/operations/{operation_id}/confirm`. The confirmation
transaction verifies the exact replacement key ID/hash, revokes the original
key and records the confirmation audit event. Duplicate confirmation is
idempotent. Retry a lost prepare response with the same idempotency key and
identical request to recover the same replacement credential for up to 24
hours; a different request with that key returns 409. An unconfirmed
replacement expires after at most 24 hours while the original key remains
active. Confirmation response: `{status: "ROTATED", operation_id, old_key_id, key_id}` (where `key_id` is the replacement key).

Recovery expiry is enforced immediately by the API. A bounded background worker purges expired encrypted envelopes at startup and every five minutes (up to 1,000 per cycle); during an engine outage or larger backlog, physical deletion may occur later. Do not rotate the recovery key until all outstanding ciphertext has been purged.

### GET /api/auth/audit
Required scope: `security:audit:read`. Tenant-scoped audit trail;
`limit` capped at 200. Global audit reads require a system principal.
Response: `{audit_logs}`.

### GET /api/auth/audit/export
Required scope: `security:audit:export`. SIEM-ready tenant-scoped export.
Params: `since` (float timestamp), `limit` (capped 20000). Global audit
exports require a system principal.
Response: `{audit_logs, exported}`.

### POST /api/auth/audit/prune
Required scope: `security:audit:prune`. Tenant-scoped retention.
Body `{"older_than_days": 90}` (must be finite and in range). Global audit
retention requires a system principal. The operation is itself audited as
`AUDIT_RETENTION_PRUNE`. Response: `{deleted, older_than_days}`.

## Security utilities

### POST /api/security/scrub (alias: /api/security/scrub-pii)
Scope: `memories:read`. Body `{"text": "..." }` (400 when missing). Returns
`{detectedPII, scrubbedText, redactionCount, encryptionCMEK}` without echoing
raw sensitive input. Uses best-effort regex-v2 pattern masking for emails,
phones, cloud API keys, SSNs, cards, Aadhaar groups, and India PANs. This is
not full data-loss prevention (DLP); patterns can miss or over-mask content
and must not be treated as a complete sensitive-data detector.

### POST /api/security/gdpr-delete
Scope: `memories:delete`. Body `{"tenant_id" | "tenantId": ...}`. Deletes
only that tenant's rows, returns the real `deleted_count`, audited as
`GDPR_RIGHT_TO_BE_FORGOTTEN_DELETE`.
Response: `{status: "SUCCESS", tenant_id, deleted_count, timestamp,
audit_logged: true}`.

## Validation, pagination, rate limits, retries

- **Validation failures** → HTTP 422 (Pydantic field detail) or HTTP 400 for
  semantic checks (empty content, non-numeric retention window).
- **Pagination** — list endpoints take `limit`/`offset` and return `total`;
  key/audit listings are bounded server-side (200 / 20000 caps).
- **Rate limits** — mutating + heavy retrieval paths (`/ingest`,
  `/api/memories*`, `/query`, `/api/retrieval*`): **120 req/min** per client
  key + path (tunable via `RATE_LIMIT_PER_MIN` / `RATE_LIMIT_WINDOW_SECONDS`).
  Redis sorted-set window when `REDIS_URL` is set, per-process otherwise.
  429 envelope: `{"success": false, "error": "Rate limit exceeded. Retry after
  60s.", "request_id": "..."}`.
- **Idempotency** — `DELETE` is idempotent; bulk ingest skips blanks; feedback
  recomputes from stored confidence. API-key create, revoke and rotation
  preparation require an `Idempotency-Key`; reuse the same value and request
  after uncertain outcomes. Rotation confirmation is keyed by operation ID
  and authenticated by the exact replacement credential.
- **Retry guidance** — retry 429 (after 60s) and infrastructure 503
  responses with backoff. A fail-closed audit write can return 503 after an
  earlier memory mutation has already committed; its response states that the
  outcome may be unknown. Inspect current state before retrying that operation.
  Do NOT blind-retry 400/403/404/413/422 (permanent). Pass `X-Request-ID` to
  trace gateway → engine.
- **Error taxonomy** — 400 bad request · 401/403 auth (generic message) ·
  404 unknown id · 413 bulk oversize · 422 schema violation · 429 rate limit ·
  503 DB unavailable. No stack traces or credentials in error payloads.

## Security notes

- `SYNAPSE_ENCRYPTION_KEY` never logged or returned.
- Tenant isolation via PostgreSQL RLS (pgvector) + `resolve_tenant()`.
  Cross-tenant resource-ID access is rejected (403).
- Fail-closed: engine refuses to start with missing schema
  (`SYNAPSE_APPLY_DB_SCHEMA=false` + unmigrated DB); DB outages are 503,
  never fake success.
- Demo routes off in production (`ENABLE_DEMO_ROUTES=false`).
- CORS allowlist via `ALLOWED_ORIGINS` (`ALLOW_ALL_CORS=true` is dev-only).
