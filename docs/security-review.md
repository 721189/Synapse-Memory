# OWASP API Security Review — Synapse Memory 1.2.0

Assessment baseline against the OWASP API Security Top 10 (2023). This is a
threat checklist used during hardening, not a claim of certification or
compliance. Each item maps to the actual control in this repo.

## API1 Broken Object-Level Authorization (BOLA)

- **Control:** every resource-specific operation resolves ownership through
  `resolve_tenant()` (`fastapi_server.py`) before touching the store.
  `DELETE /api/memories/{id}`, `POST /feedback`, `GET /api/memories` all bind
  the resource lookup to the caller's tenant.
- **DB layer (schema migration v13):** PostgreSQL RLS calls
  `public.synapse_tenant_context_valid(tenant_id)`; a raw `app.current_tenant`
  GUC is not trusted. HMAC-SHA256 assertions bind tenant, database, authenticated
  login, backend PID, and current transaction ID. The key is held in a private
  schema inaccessible to the DML-only runtime role.
- **Runtime startup guard:** the API requires `session_user = current_user =
  configured runtime role`, checks the full least-privilege role attributes,
  and rejects direct or indirect memberships that could permit `SET ROLE`.
  Production PostgreSQL API processes require migrate-then-run
  (`SYNAPSE_APPLY_DB_SCHEMA=false`); production SQLite remains supported.
- **Evidence:** `test_pgvector_integration.py::TestRuntimeRoleIsolation`
  (cross-tenant read/write rejection, raw-SQL isolation), load tests assert
  cross-tenant invisibility on a 400-row 2-tenant matrix.
- **Previous P1 (caller-controlled tenant GUC):** the implementation is closed by
  schema migration v13 and is covered by live PostgreSQL integration CI. The
  database-owned SECURITY DEFINER verifier uses a private HMAC key; the
  application signs database, session login, backend PID, transaction ID, and
  tenant ID. Raw GUC changes, cross-backend replay, and post-commit replay fail
  closed. Independent human security review is still outstanding before merge
  or release.

## API2 Broken Authentication

- **Control:** `require_scope()` validates every protected endpoint; keys are
  hashed at rest; `validate_api_key` checks scope, tenant binding, expiry,
  revocation. Auth failures return generic `"Authentication failed."` (403) —
  no reason leakage; detail goes to the audit log. `X-Synapse-API-Key` or
  `Authorization: Bearer` accepted; secrets never in URLs or logs.
- **Lifecycle:** create → migrate → revoke (immediate) → rotate (revoke +
  reissue, same metadata). TTL 1–3650 days.
- **Database isolation (schema migration v14):** the PostgreSQL runtime role has
  no direct or column-level privileges on `api_keys`; exact-hash authentication
  and scoped key lifecycle operations use migration-owned, fixed-search-path
  SECURITY DEFINER functions. The lookup returns no stored hash. API-key and
  audit data are protected by signed organization/tenant RLS.
- **Subject-reference key continuity (schema migration v16):** each tenant's
  configured key-version label is bound to an HMAC fingerprint of the actual
  key bytes, keyed by the independent tombstone key. Reusing a label with
  different bytes fails closed. The runtime role receives only SELECT/INSERT
  under signed tenant RLS; it cannot update or delete bindings. Operators must
  verify historical key material before the first v16 rollout.
- **Migration history integrity:** before applying pending migrations, the
  runner compares every known applied version/name pair with the registry.
  A collision or renamed migration fails closed instead of silently skipping a
  security migration. Database history must be reconciled through a reviewed
  recovery procedure, never by editing ledger rows ad hoc.
- **Audit protection:** runtime SQL can read/append only under a valid signed
  tenant scope; it cannot update or delete audit rows. Pruning is a narrowly
  scoped function that rechecks row tenant ownership. Invalid/missing-token
  events use a separate bounded append function that cannot accept a caller-
  supplied tenant or metadata.
- **Startup guard:** verifies migration-role table ownership, RLS policy shape
  and owner-bypass mode, SECURITY DEFINER ownership/search paths/grants, no
  PUBLIC function execution, table/column privileges (including TRUNCATE,
  REFERENCES and TRIGGER), and direct runtime-role authentication. PostgreSQL
  DDL/root-key bootstrap is restricted to the direct migration role. Global
  key administration (including the org-root platform binding) is separate
  from system-wide audit access.
- **Evidence:** `test_pgvector_integration.py` uses the real `synapse_app`
  role to assert API-key enumeration/mutation denial, forged-context denial,
  exact-hash auth, cross-organization key isolation, tenant-scoped audit
  export, and tenant-bounded retention. Provisioner tests assert the
  no-direct-key-grant contract.
- **Assurance status:** these are implementation controls and CI regressions,
  not an independent human security review or certification. Human review is
  still required before merge/release.
- **Deployment:** apply schema migration v14 with the migration role before
  starting the runtime role. Keep the same 64-hex-character
  `SYNAPSE_TENANT_CONTEXT_HMAC_KEY` across replicas and migration; v14 fails
  if it does not match the existing database key.
- **SQLite limitation:** v14 is a no-op for SQLite. SQLite deployments retain
  application-level authorization and must protect the database file and its
  backups with OS permissions and encryption; they do not receive PostgreSQL's
  separate runtime-role/RLS boundary.
- **Evidence:** auth contract tests (missing/invalid/expired/revoked/
  insufficient-scope/tenant-mismatch); `/metrics`
  `synapse_auth_failures_total`.

## API3 Broken Object Property-Level Authorization

- **Control:** Pydantic schemas whitelist every field; tenant selection is
  resolved against the principal's authorization boundary. Key creation
  metadata (`organization_id`, `project_id`, `tenant_id`, `role`, `scopes`,
  and TTL) is protected by `auth:keys:create`; audit export is protected by
  `security:audit:export`. `ttl_days`, `role`, and `scopes` are
  range/allowlist-bounded.
- **Mass-assignment:** extra body fields are ignored by Pydantic defaults;
  no endpoint merges raw request dicts into privileged records.

## API4 Unrestricted Resource Consumption

- **Control:** content ≤32000 chars; query ≤8000; bulk ≤100 items + 500KB
  total (413); `max_token_budget` capped 1–8000 (packer hard cap 8000); list
  `limit` clamped 1–200; audit export ≤20000; rate limit 120 req/min per
  key+path (Redis-distributed when `REDIS_URL` set, in-process otherwise,
  429 + metric).
- **Evidence:** `test_load_resilience.py` (1000-row corpus, 100-item bulk,
  HTTP read/write bursts); contract tests for oversize payloads.

## API5 Broken Function-Level Authorization

- **Control:** scope matrix enforced by `require_scope` per route —
  `memories:read` (list/query/scrub), `memories:write` (ingest/feedback),
  `memories:delete` (delete/clear/gdpr-delete), `memories:trust` (medium/high/
  authoritative provenance labels), and operation-specific administrative
  scopes. The legacy `admin` scope is memory-domain-only; it does not imply
  key-management, audit, or `memories:trust` access.
- **Key-management surface:** `auth:keys:create`, `auth:keys:list`,
  `auth:keys:revoke`, and `auth:keys:rotate` are independently enforced.
  Workspace administrators are limited to the same project+tenant boundary;
  organization administrators are limited to their organization; platform
  administrators may manage keys deployment-wide. Target role and scopes must
  remain within the caller's delegation ceiling.
- **Audit surface:** `security:audit:read`, `security:audit:export`, and
  `security:audit:prune` are independently enforced and tenant-scoped.
  The legacy `security:audit` compatibility grant is restricted to the
  canonical `org_root` + `proj_root` platform-root binding; it does not
  grant global audit access. Global audit operations require a system
  principal. Legacy wildcard-bound non-platform keys are denied at the
  authentication boundary for every request, including requests without a
  tenant selector. Denial events are attributed to the caller's organization,
  never the global wildcard tenant partition. Inventory and rotate/revoke
  these credentials before rollout.
  See `docs/api-reference.md` for the endpoint permission matrix.


## API6 Unrestricted Access to Sensitive Business Flows

- **Assessment:** bulk ingest, key rotation, GDPR delete, audit prune are the
  sensitive flows. Each is scope-gated, rate-limited, and audited
  (`MEMORIES_CLEAR`, `GDPR_RIGHT_TO_BE_FORGOTTEN_DELETE`,
  `AUDIT_RETENTION_PRUNE`). GDPR delete returns the real `deleted_count`.
- **Note:** no CAPTCHA/step-up auth ships — operator should front
  destructive admin flows with their IdP/MFA at the gateway layer.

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
- **Action:** re-audit the doc on every release that adds a route; CI does
  not yet diff routes against the doc (recommended follow-up job).

## API10 Unsafe Consumption of APIs

- **Assessment:** the engine consumes Redis (rate limiter, optional) and
  PostgreSQL (pgvector) — both operator-provisioned, not third-party APIs.
  Redis outage degrades to in-process limiting (never fails requests);
  unreachable Redis at startup falls back with a warning, never a crash.
  Embedding-provider errors surface as 503 — never fake success.
- **PostgreSQL control:** production runtime, auth, provisioning, and backup/restore
  DSNs now fail closed unless libpq resolves `sslmode=verify-full`, which verifies
  both the CA chain and hostname. Helm sets the guard and DSN mode explicitly.
  The single-host Compose stack opts out only for its private bridge-network DB.
- **Redis transport control:** production requires `rediss://`; the client
  enables certificate and hostname verification and rejects query-parameter
  downgrades. Helm enforces TLS; Compose opts out only on its private bridge.
- **Trace and erasure control:** when erasure is enabled, retrieval evidence
  provenance is checked against live memory rows and subject references are
  database-authored. Schema v21 guards memory lineage in SQLite and PostgreSQL,
  including raw SQL writes; erasure removes dangling or cross-subject references.
  New signed receipts use schema v3 and require zero remaining invalid lineage.
- **Remaining operator duty:** validate Redis ACL/password authentication and
  CA trust configuration; pin provider SDK versions (see `pyproject.toml`).
  PostgreSQL and Redis CA trust remain deployment responsibilities.

## Out of scope / deferred

- Independent penetration test before storing regulated data (recommended,
  not yet commissioned).
- Route-vs-doc drift detection in CI (recommended job).
- Independent external security review/penetration test of signed PostgreSQL RLS,
  runtime-role isolation, tenant storage boundaries, and DPDP erasure assurance
  (not yet commissioned).
- Step-up auth / MFA for destructive admin flows (operator IdP concern).
