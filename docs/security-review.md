# OWASP API Security Review — Synapse Memory source (2026-12-27)

Assessment of the repository source as of 2026-12-27 against the OWASP API
Security Top 10 (2023). This is a maintainer-authored source review, not an
independent penetration test, certification, deployment audit, or compliance
assessment. Validate the exact deployed commit and configuration separately.

## API1 Broken Object-Level Authorization (BOLA)

- **Control:** every resource-specific operation resolves ownership through
  `resolve_tenant()` (`fastapi_server.py`) before touching the store.
  `DELETE /api/memories/{id}`, `POST /feedback`, `GET /api/memories` all bind
  the resource lookup to the caller's tenant.
- **DB layer:** PostgreSQL RLS `tenant_isolation_policy` + `FORCE ROW LEVEL
  SECURITY` filters by `app.current_tenant`; explicit `tenant_id = %s`
  predicates on top.
- **Evidence:** `test_pgvector_integration.py::TestRuntimeRoleIsolation`
  (cross-tenant read/write rejection, raw-SQL isolation), load tests assert
  cross-tenant invisibility on a 400-row 2-tenant matrix.
- **Residual:** RLS admin path is role-gated. `PGVectorMemoryStore` still sets
  `app.current_tenant = ''` when admin access is requested, but the policy's
  admin bypass is now `current_user = '<admin_role>'` instead of a GUC sentinel.
  Raising `app.current_tenant` (or any `app.*` GUC) can no longer bypass RLS —
  only a session whose database `current_user` is the configured admin role is
  exempt. App layer remains authoritative for tenant binding (`resolve_tenant`).
  Fix applied in v1.3.0.

## API2 Broken Authentication

- **Control:** `require_scope()` validates every protected endpoint; keys are
  hashed at rest; `validate_api_key` checks scope, tenant binding, expiry,
  revocation. Auth failures return generic `"Authentication failed."` (403) —
  no reason leakage; detail goes to the audit log. `X-Synapse-API-Key` or
  `Authorization: Bearer` accepted; secrets never in URLs or logs.
- **Lifecycle:** for staged key rollout, create a replacement, distribute and
  verify it with consumers, then revoke the old key. The `/api/auth/keys/rotate`
  convenience endpoint creates a replacement and immediately revokes the old
  key; it is not a staged zero-downtime operation. TTL is bounded 1–3650 days.
- **Evidence:** auth contract tests (missing/invalid/expired/revoked/
  insufficient-scope/tenant-mismatch); `/metrics`
  `synapse_auth_failures_total`.

## API3 Broken Object Property-Level Authorization

- **Control:** `tenant_id` is resolved server-side from the authenticated
  principal and cannot be selected by ordinary callers through request bodies.
  Admin-only fields (key creation metadata, audit export) sit behind the
  `admin` scope. `ttl_days`, `role`, and `scopes` have explicit bounds/allowlists.
- **Mass-assignment:** Pydantic's extra-field policy is model-specific. Models
  using the default configuration may ignore unknown fields, while the
  agent-run event/request models configured with `extra=forbid` reject them.
  Do not infer that every API model rejects unexpected fields.

## API4 Unrestricted Resource Consumption

- **Control:** content ≤32000 chars; query ≤8000; bulk ≤100 items + 500KB
  total (413); `max_token_budget` capped 1–8000 (packer hard cap 8000); list
  `limit` clamped 1–200; audit export ≤20000; rate limit defaults to 120
  requests per 60 seconds. Buckets use client IP plus a truncated SHA-256 of
  the API key (or IP alone for anonymous requests) and the request path; all
  `/api/agent-runs` paths share one bucket. Redis is shared across replicas
  when `REDIS_URL` is reachable; otherwise each process falls back to an
  in-process limiter. Rejections return 429 and increment a metric.
- **Evidence:** `test_load_resilience.py` (1000-row corpus, 100-item bulk,
  HTTP read/write bursts); contract tests for oversize payloads.

## API5 Broken Function-Level Authorization

- **Control:** scope matrix enforced by `require_scope` per route —
  `memories:read` (list/query/scrub), `memories:write` (ingest/feedback),
  `memories:delete` (delete/clear/gdpr-delete), `memories:trust` (medium/high/
  authoritative provenance labels), `admin` (key + audit management).
  The legacy `admin` scope does not imply `memories:trust`. See
  `docs/api-reference.md` permission matrix.
- **Admin surface:** key create/list/revoke/rotate, audit read/export/prune
  are `admin`-only; key listing is organization-scoped. Documented in
  `docs/api-reference.md`.


## API6 Unrestricted Access to Sensitive Business Flows

- **Assessment:** destructive memory operations, bulk ingestion, key
  management, GDPR deletion, and audit retention are sensitive flows and are
  scope-gated. The HTTP rate limiter covers mutating/heavy memory and agent-run
  paths; it does **not** apply to the `/api/auth/*` key-management/audit routes
  or `/api/security/gdpr-delete` unless an upstream gateway adds a limit.
  Audit logging is buffered by default, so a response is not a durable audit
  commit receipt. The elapsed 2-second flush threshold is evaluated only when
  another event is appended; there is no independent timer, and a process crash
  can lose an idle pending buffer. On current `main`, a flush failure requeues
  the batch, but the retry uses plain INSERTs; if commit succeeded and the
  acknowledgement was lost, duplicate IDs can cause the retry to fail again.
  Do not call that retry path idempotent. P1 issue [#150](https://github.com/721189/Synapse-Memory/issues/150)
  tracks transactionally coherent API-key lifecycle evidence and recoverable
  idempotency. The release candidate's separate retry hardening still needs
  verification. GDPR deletion returns the affected memory count.
- **Note:** no CAPTCHA or step-up auth ships. Front destructive/admin flows
  with IdP/MFA and upstream rate controls where the deployment requires them.

## API7 Server-Side Request Forgery (SSRF)

- **Assessment:** the engine makes no outbound requests driven by caller URLs.
  Embedding providers are operator-configured (`SynapseEmbedder`), not
  per-request URLs. Gateway proxies only to the configured engine address
  (Helm-derived `PYTHON_ENGINE_URL`, compose service name) — not to
  caller-supplied hosts.
- **Action:** when adding webhooks/callbacks later, enforce an allowlist +
  no-link-local egress policy.

## API8 Security Misconfiguration

- **Controls:** fail-closed defaults (`FAIL_CLOSED_DB`, `IS_PRODUCTION`
  guards); demo routes gated (`ENABLE_DEMO_ROUTES=false` in prod); CORS
  allowlist via `ALLOWED_ORIGINS` (`ALLOW_ALL_CORS=true` dev-only); secrets
  via env/Secret mounts, never ConfigMap; DB creds excluded from error
  payloads and logs; non-root container users; dev deps pruned from images;
  SHA-pinned GitHub Actions; Trivy image scans; TruffleHog secret scan.
- **Operator duty:** enable volume/managed-DB encryption at rest; terminate
  TLS at ingress; set `ALLOWED_ORIGINS` to the real dashboard origin.

## API9 Improper Inventory Management

- **Control:** `docs/api-reference.md` is the single canonical inventory —
  every engine route, alias, scope, schema bound, and error code, generated
  from a line-by-line audit of `fastapi_server.py`. Gateway exposes
  `/api/health` (liveness) vs `/api/ready` (engine-backed readiness) so
  probes never confuse the inventory.
- **Action:** re-audit the inventory whenever a route is added or changed. CI
  does not yet automatically diff FastAPI routes against the Markdown contract;
  this remains a recommended documentation-drift check.

## API10 Unsafe Consumption of APIs

- **Assessment:** the engine consumes Redis (rate limiter, optional) and
  PostgreSQL (pgvector) — both operator-provisioned, not third-party APIs.
  Redis outage degrades to in-process limiting (never fails requests);
  unreachable Redis at startup falls back with a warning, never a crash.
  Embedding-provider errors surface as 503 — never fake success.
- **Action:** validate TLS + auth on `REDIS_URL` / `DATABASE_URL` in
  production; pin provider SDK versions (see `pyproject.toml`).

## Out of scope / deferred

- Independent penetration test before storing regulated data (recommended,
  not yet commissioned).
- Route-vs-doc drift detection in CI (recommended job).
- Independent security/penetration test and deployment-specific review before storing regulated data.
- Step-up auth / MFA for destructive admin flows (operator IdP concern).
