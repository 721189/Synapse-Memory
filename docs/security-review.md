# OWASP API Security Review — Synapse Memory 1.5.3 candidate (schema v26)

Maintainer-authored assessment of the unmerged 1.5.3 integration candidate
against the OWASP API Security Top 10 (2023). This is a source-review checklist
used during hardening, not an independent penetration test, deployment audit,
certification, or compliance assessment. Each item maps to the actual control
in this repository; validate the exact deployed commit and configuration
separately. Schema v23 remains the subject-erasure trace-scrubbing boundary;
v24 adds database-enforced validation for trace metadata on direct runtime SQL
writes; v25 makes authentication-audit retries safe after ambiguous commit
acknowledgements; v26 adds scheduled physical cleanup of expired API-key
recovery envelopes.

## PostgreSQL clock authority for rotation recovery deadlines

- **Runtime binding:** PostgreSQL key-operation writes, pending-rotation expiry
  cleanup, and replacement-key confirmation use
  `EXTRACT(EPOCH FROM pg_catalog.clock_timestamp())`. CREATE-envelope recovery
  lookups execute a read-only database-clock query under the caller's signed
  tenant context; they do not directly update the protected operation ledger.
- **Retry path:** pending-rotation idempotency lookups invoke the database expiry
  function without a local-clock pre-check. CREATE-envelope retries compare the
  stored deadline to PostgreSQL time and suppress expired secret recovery. The
  v26 signed system-scope purge remains responsible for physical envelope
  removal and the corresponding audit event. A replica clock behind cannot
  recover an expired secret, and a fast replica cannot prematurely clear a
  still-valid envelope.
- **SQLite:** uses the host clock because the database is embedded on the same
  host; multi-replica PostgreSQL deployments use the database clock for the
  security-sensitive deadline.
- **Evidence:** live PostgreSQL tests deliberately move the API process clock
  backwards while the stored recovery deadline is already past. Both
  confirmation and idempotent prepare retry must expire the replacement,
  preserve the original key, and write one terminal audit event.

## Schema v26 scheduled recovery-envelope purge

- **Purpose:** schema v26 installs a bounded maintenance function that physically
  clears expired API-key create/rotation recovery ciphertext even when callers
  never retry the original idempotency key.
- **Execution boundary:** the function requires the transaction-bound signed
  system scope (`synapse_auth_context_valid('*')`), has a batch size capped at
  1,000, and is migration-owned `SECURITY DEFINER` with
  `search_path=pg_catalog`. Only the configured runtime role receives EXECUTE;
  PUBLIC does not.
- **Atomic evidence:** expired CREATE envelopes have the key ID, nonce, ciphertext
  and recovery expiry cleared with one `API_KEY_CREATE:RECOVERY_EXPIRED` audit
  row in the same transaction. Expired pending rotations also deactivate the
  replacement key, transition the operation to `EXPIRED`, clear the envelope,
  and insert `API_KEY_ROTATE:EXPIRED` atomically. The original key stays active.
- **Concurrency:** create rows use `FOR UPDATE SKIP LOCKED`; rotation cleanup locks
  the original key before the operation row, matching prepare/confirm lock order.
  Multiple engine replicas can run the bounded sweep without duplicating audit
  events or racing confirmation.
- **Schedule and limitation:** the engine starts a bounded purge at startup and
  repeats every five minutes, processing up to ten batches of 100 per cycle.
  When the engine is offline or the backlog exceeds the cap, expired ciphertext
  may persist until a later successful pass. API recovery is denied at expiry;
  physical deletion is eventual, not guaranteed at the exact 24-hour mark.
- **Evidence:** SQLite and live PostgreSQL tests cover abandoned CREATE envelope
  cleanup, expired pending rotation cleanup, audit linkage, idempotent reruns,
  and rejection of a non-system PostgreSQL context. This is engineering
  evidence, not independent security assurance.
## Schema v25 durable authentication-audit replay

- **Purpose:** schema v25 is a forward-only repair for the PostgreSQL
  `synapse_auth_append_unattributed` function introduced in v14. Historical
  migration v14 is not edited in place; deployed databases receive the retry-safe
  implementation through migration v25.
- **Migration trust boundary:** the migration requires the direct configured
  migration role, verifies ownership of `public.auth_audit_logs` and the
  existing helper, and verifies the configured runtime role exists before
  replacing the function. It then reasserts migration ownership,
  `SECURITY DEFINER`, exact `search_path=pg_catalog`, runtime EXECUTE, and no
  PUBLIC EXECUTE.
- **Unattributed PostgreSQL events:** an ID conflict succeeds only when every
  persisted event field matches the retried event, including timestamp,
  unauthenticated key/tenant fields, route, action, outcome, client IP, null
  metadata and null operation ID. An ID reused for different content returns
  false; unrelated constraint failures are not turned into successful replay.
- **Tenant-attributed/system PostgreSQL events:** the insert uses
  `ON CONFLICT (id) DO NOTHING RETURNING id`. On conflict, the existing row is
  read under the same signed tenant/system RLS context and compared field for
  field, including `operation_id`. A row hidden by RLS or a mismatched row
  fails closed and leaves the batch buffered.
- **SQLite events:** after insert-or-ignore retry handling, the implementation
  reads each persisted row and compares all ten fields, including
  `operation_id IS NULL` for a normal buffered event. A same-ID collision with
  different content or an existing key-operation link leaves the batch buffered
  and is not reported as a successful flush.
- **Evidence:** the live PostgreSQL runtime-role tests
  `test_tenant_audit_replay_requires_exact_existing_event_match` and
  `test_unattributed_audit_replay_is_idempotent_across_transactions` exercise
  exact retry success and conflicting-ID rejection. The SQLite test
  `test_audit_retry_rejects_sqlite_audit_id_collision_with_different_event`
  covers its conflicting-ID path; the lost-commit-ack regression covers exact
  SQLite replay. These tests are engineering evidence, not independent security
  assurance.

## Fail-closed synchronous authentication/access audit persistence

- **Contract:** when `SecurityManager.fail_closed` is enabled (including the
  production API configuration), each authentication/access audit row emitted by `SecurityManager` is
  committed to the auth database before the audit call returns. Repetitive
  unauthenticated failures remain subject to the documented per-IP audit caps. The previous
  process-local buffer threshold/interval is retained only for non-fail-closed
  deployments.
- **Failure behavior:** if connection acquisition, insert, or commit fails, the
  event remains queued in the in-process retry buffer and the strict-mode call
  raises a typed persistence error. The API maps it to a sanitized HTTP 503.
  For audit calls made after a memory-store mutation, that mutation may already
  have committed; the 503 therefore reports an unknown outcome, not rollback. The queued copy is not itself crash-durable: a process loss before
  a successful commit can still lose an in-flight event.
- **Connection ownership:** database-backed API-key validation passes its
  already checked-out auth connection to the audit flush. This avoids acquiring
  a second lease from the bounded connection pool while the validation request
  is still holding its first lease. Standalone and cache-hit audit paths obtain
  their own connection as required.
- **Retry behavior:** stable audit IDs, PostgreSQL tenant/system RLS context,
  exact existing-row comparisons, schema-v25 unattributed-event replay, and
  SQLite full-row verification remain the recovery boundary for ambiguous
  commit acknowledgements. A retry does not silently accept a same-ID row with
  different content.
- **Assurance boundary:** this is commit-before-acknowledgement for the audit
  row; it does not make unrelated application side effects atomic with the audit
  event, provide an external immutable log, or eliminate loss of an event from
  a request interrupted before commit. Non-fail-closed deployments remain
  best-effort and buffered.
- **Regression coverage:** the audit suite covers immediate strict-mode
  persistence, fail-closed behavior on database outage, retention of the event
  for retry, connection reuse, and unchanged non-strict batching. These are
  engineering tests; independent security review is still required.

## Pooled PostgreSQL connection reset boundary

- Both `PGVectorMemoryStore` and `SecurityManager` require a successful rollback
  before a pooled connection may be returned to another request.
- If rollback fails, they request `putconn(connection, close=True)`. If that
  operation or a normal `putconn` fails, the pool instance is detached and
  `closeall()` is called to clear psycopg2's idle and checked-out registries.
  The failed pool is never reused.
- Connection leases track their owning pool. When a pool is retired, all lease
  ownership records for that instance are cleared; late returns from in-flight
  requests close their old connection directly rather than offering it to a
  later pool.
- Future requests retain PostgreSQL semantics using one-shot direct connections.
  Auth storage never falls back to local SQLite after a PostgreSQL pool is
  retired. If `closeall()` also fails, the pool remains detached and no new
  checkout can use it.
- Cleanup logs include only the exception class, not raw driver messages or
  connection details.
- Dedicated tests cover failed `putconn(close=True)`, pool-wide checkout-registry
  cleanup, `closeall()` failure, direct-connection fallback, normal return
  failure, late returns from retired pools, and both PostgreSQL store classes.
  This prevents stale checkout entries from exhausting a pool and prevents
  transaction-local signed tenant context from crossing request boundaries.


## Schema v24 trace-metadata database guard

- **Why a database guard is required:** Python-side `RunTraceStore` validation is not a trust boundary when the PostgreSQL runtime role can issue direct INSERT/UPDATE statements.
- **Control:** a PostgreSQL `BEFORE INSERT OR UPDATE OF metadata_json` trigger validates `public.agent_run_events` metadata in the database. Its migration-owned `SECURITY DEFINER` function fixes `search_path = pg_catalog`, validates the transaction-bound signed tenant context before tenant-scoped memory reads, and is not executable by `PUBLIC` or the runtime role.
- **Validation:** the trigger rejects duplicate JSON keys, malformed/non-object or oversized metadata, unsupported event fields, invalid retrieval evidence, non-finite values, and subject/lineage references that do not match persisted tenant-scoped memory rows. Event-specific allowlists and size/count limits are enforced at the database boundary.
- **Compatibility:** the v24 guard permits the v23 erasure scrubber's metadata-only cleanup while preserving the evidence allowlist and row binding contract.
- **Runtime drift detection:** `PGVectorMemoryStore._verify_schema_present()` verifies that the v24 trigger remains enabled for row INSERT and metadata UPDATE, covers only `metadata_json`, is attached to the migration-owned trace table, and calls the migration-owned fixed-search-path SECURITY DEFINER function. It also checks the runtime/PUBLIC execute ACLs and critical source invariants. Startup fails closed if a privileged operator disables, drops, or replaces the guard.
- **Provisioning verification:** `scripts/provision_db_roles.py` repeats the v24 trigger/function/ACL checks whenever schema v24 is present, so `--verify-only` detects drift independently of an API restart.
- **Evidence:** live PostgreSQL adversarial tests exercise raw SQL writes that bypass `RunTraceStore`, including forged and cross-tenant evidence; `test_runtime_startup_refuses_disabled_v24_trace_metadata_guard` verifies runtime refusal after a privileged trigger disable. These tests are engineering evidence, not independent security assurance.

## Erasure transaction recovery and idempotency

- **Stable attempt identifier:** one generated receipt ID is reused by the destructive transaction and its recovery path. If the database commits but the client loses the COMMIT acknowledgement, the follow-up transaction takes the tenant receipt-chain lock and looks up that exact receipt ID.
- **Verified recovery:** an existing receipt is returned only after canonical payload, digest, Ed25519 signature, and tenant binding verification. If the durable record cannot be verified, the operation fails closed rather than manufacturing a new success result.
- **Restart-safe retry:** the subject tombstone stores the completed receipt hash. A later retry takes the tenant inventory/tombstone locks, resolves the hash to its signed receipt, verifies the tenant and subject-reference binding, and returns the original completion rather than appending a duplicate receipt.
- **Evidence:** `test_subject_erasure_service.py::test_erasure_recovers_completed_receipt_when_commit_acknowledgement_is_lost` exercises a committed-but-unacknowledged SQLite transaction and a fresh service instance retry. `test_pgvector_v23_erasure_boundary.py::test_erasure_recovers_postgres_completed_receipt_after_lost_commit_ack_and_restart` exercises the equivalent production-role PostgreSQL path. The exact release-candidate commit must pass the final CI matrix before release sign-off.
- **Signing-key rotation:** the active signer carries a verification-only Ed25519 public-key ring keyed by the signed receipt `signing_key_id`. The active public key is included automatically; optional `SYNAPSE_ERASURE_VERIFY_KEYS` is a JSON object (maximum 128 entries and 32 KiB) of retired key IDs to base64 raw public keys. Duplicate/unsafe IDs, invalid base64, non-32-byte keys and a conflicting active-key entry fail configuration. Stored receipt recovery resolves the exact key ID before validating digest, signature and tenant binding. Operators must distribute the next public key to every updated replica before switching the active private key, then retain retired public keys while append-only receipt/tombstone history may be retried or restored. The ring contains no retired private material. `test_subject_erasure_service.py::test_completed_erasure_retry_survives_receipt_signing_key_rotation` and `test_pgvector_v23_erasure_boundary.py::test_postgres_completed_erasure_retry_survives_signing_key_rotation` cover restart-safe recovery in SQLite and live PostgreSQL. `test_signing_key_rotation_without_retired_public_key_fails_closed` verifies a missing retired key yields a signed `PARTIAL` receipt labelled `verification_failed`, not a false success.

## Strict subject-attribution configuration

- `SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION` is parsed by one shared fail-closed boolean parser. Missing values default to false; documented true/false values are accepted; typos abort startup or store construction rather than silently disabling subject attribution.
- Constructor flags can enable strict attribution but cannot override a deployment-wide `true` setting to false. The trace store also keeps retrieval-evidence liveness validation enabled when strict attribution is active.
- **Evidence:** tests cover valid true/false spellings, invalid values, and explicit-false constructor attempts under an environment-level strict setting. CI on the final candidate commit remains the required verification.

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
- **Lifecycle:** create, revoke and rotate require a caller-stable
  `Idempotency-Key`. Successful mutations persist an operation record and
  linked audit row in the same transaction. Exact retries replay the committed
  result; reusing a key with a different request is rejected. Rotation is
  two-phase: the old key remains active until the exact replacement credential
  proves possession, then confirmation revokes the old key atomically. TTL
  1–3650 days.
- **Database isolation (schema migration v14):** the PostgreSQL runtime role has
  no direct or column-level privileges on `api_keys`; exact-hash authentication
  and scoped key lifecycle operations use migration-owned, fixed-search-path
  SECURITY DEFINER functions. The lookup returns no stored hash. API-key and
  audit data are protected by signed organization/tenant RLS.
- **Durable lifecycle state (schema migration v20):** the runtime role has no
  direct privileges on `auth_key_operations`; migration-owned functions perform
  actor/idempotency-scoped lookup and atomic create/revoke/rotate writes with
  linked audit rows. Rotation remains two-phase: the original key stays active
  until the replacement key proves possession, and expiry/abort clears the
  recoverable one-time secret envelope.
- **Trace mutation boundaries (schema migrations v22–v23):** PostgreSQL run
  deletion uses a narrow migration-owned SECURITY DEFINER function; direct
  runtime DELETE is revoked on both trace tables. Trace-evidence scrubbing uses
  a separate signed subject-erasure function; direct runtime UPDATE is revoked
  on `agent_run_events`, which grants the runtime role SELECT/INSERT only.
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
- **Admin/maintenance-path review:** key creation checks the caller's effective
  role, requested role/scopes and target org/project/tenant before writing; the
  stored owner and operation actor are taken from the authenticated principal.
  Revoke/rotate targets are filtered to the caller's visible boundary and
  checked against the caller's delegation ceiling. Rotation confirmation
  authenticates the replacement key and checks its exact ID/hash plus the
  pending operation binding. Audit prune requires `security:audit:prune`,
  a concrete tenant or explicit system scope, an actor key ID, and a linked
  durable audit event in the same transaction. No scheduled job or support
  script was found to bypass those API authorization paths in the reviewed
  repository inventory; independent review of these conclusions remains
  required.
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
- **Mass-assignment:** Pydantic extra-field policy is model-specific.
  Models using the default configuration may ignore unknown fields, while
  agent-run request/event models configured with `extra=forbid` reject them.
  Do not infer that every API model rejects unexpected fields. No endpoint
  merges raw request dictionaries into privileged records.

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
  database-authored. Schema v17 installs an ALWAYS-enabled, migration-owned
  SECURITY DEFINER trigger that verifies transaction-bound HMAC capabilities
  for attributed inserts/deletes and makes subject/tombstone references
  immutable on update. Schema v18 can require strict attribution for every
  PostgreSQL memory insert through a separately persisted, migration-owned
  policy. Schema v21 guards memory lineage in SQLite and PostgreSQL. Schema v22
  guards agent-run deletion, and schema v23 moves trace evidence scrubbing behind
  a signed database function while revoking direct runtime UPDATE on
  `agent_run_events`. Erasure scrubs evidence before hard deletion and performs
  an in-transaction post-check. New signed receipts use schema v3 and require
  zero remaining invalid lineage. SQLite retains transaction-level application
  guards; PostgreSQL database trigger/function privileges are a separate
  defense-in-depth boundary.
- **Remaining operator duty:** validate Redis ACL/password authentication and
  CA trust configuration; pin provider SDK versions (see `pyproject.toml`).
  PostgreSQL and Redis CA trust remain deployment responsibilities.

## Admin, maintenance and release-path review

- API-key creation, revocation, rotation preparation and confirmation are
  checked at the API layer against the authenticated principal's delegation
  ceiling. PostgreSQL mutation functions additionally verify a signed
  organization context and bind target keys, operations and audit rows to the
  same organization/tenant.
- The environment master key is opt-in. When a matching key-hash row exists,
  validation honors its database revocation and expiry state. If no matching row
  exists, the environment fallback remains valid while both the secret and
  `SYNAPSE_ALLOW_ENV_MASTER_KEY=true` are present; database revocation cannot
  revoke a fallback-only credential. To retire it, disable the flag and rotate
  or remove the secret from every replica. If a database row also exists, revoke
  that row through the key-lifecycle path as well. In fail-closed PostgreSQL
  mode, an unavailable revocation lookup denies the fallback.
  A canonical root platform administrator can manage global API keys but is
  not automatically a system principal and does not receive global audit
  access. The reserved system identity is either the environment master or
  the exact `org_system/proj_root` binding; other projects in `org_system`
  do not receive system-principal treatment. Customer/root platform
  administrators cannot mint into `org_system`, preventing indirect elevation
  into global audit access. System-wide audit read/export/prune requires both a
  system principal and the corresponding operation-specific audit scope.
- Maintenance role provisioning rejects superuser/BYPASSRLS/role memberships,
  transfers security-table ownership to the migration role, verifies exact
  privileges, and leaves the runtime role unable to change auth, receipt,
  operation, or trace-evidence state directly.
- PyPI publication uses trusted publishing/OIDC and is restricted to a tag
  matching the exact current `main` commit with successful CI for that SHA.
  MCP Registry publication has the same tag/main/CI gate; manual dispatch is
  validation-only.
- The PostgreSQL recovery drill uses separate backup/admin and runtime DSNs,
  requires both to point at the same source database, grants the runtime role
  access only to the disposable clone, and runs subject erasure through the
  runtime role. The drill does not weaken the v23 session-role check.

This is an author-maintained source and regression-test review, not independent
assurance. It does not establish that every deployment is correctly configured
or that all operational environments are safe.

## Out of scope / deferred

- Independent penetration test before storing regulated data (recommended,
  not yet commissioned).
- Route-vs-doc drift detection in CI (recommended job).
- Independent external security review/penetration test of signed PostgreSQL RLS,
  runtime-role isolation, tenant storage boundaries, and DPDP erasure assurance
  (not yet commissioned).
- Step-up auth / MFA for destructive admin flows (operator IdP concern).
