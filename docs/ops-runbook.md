# SynapseMemory Operations Runbook (Phase 7.4)

On-call guide for the production topology: split engine + gateway, external
pgvector PostgreSQL, migrate-then-run least-privilege roles, Redis-backed rate
limiting. Every command below mirrors the real code paths.

Related: `docs/production-hardening-baseline.md`, `SECURITY.md`,
`docs/backup-recovery.md`, `deploy/.env.example`,
`deploy/helm-chart/templates/NOTES.txt`.

## 1. Topology at a glance

- **Engine** (Python FastAPI, `:8008`): storage, retrieval, auth, rate
  limiting, metrics. `sdk/python/synapse_memory/api/fastapi_server.py`.
- **Gateway** (Node + React, `:3000`): dashboard + API proxy. `server.ts`.
- **PostgreSQL + pgvector**: EXTERNAL dependency (never deployed by the Helm
  chart). Engine connects via `DATABASE_URL`; gateway never touches the DB.
- **Redis** (optional): distributed rate limiting + query cache. Without it the
  engine degrades to a per-replica in-process window — requests never fail.
- **Fail-closed defaults**: DB outage → 503 (never fake success); missing
  schema with `SYNAPSE_APPLY_DB_SCHEMA=false` → refuse to start; demo routes
  off (`ENABLE_DEMO_ROUTES=false`). In production/fail-closed mode, every authentication/access audit row
  emitted by `SecurityManager` is committed to the auth database before the
  audit call returns. Repetitive unauthenticated failures remain subject to
  the documented per-IP audit caps. If the audit store is unavailable or the commit fails, the API returns a
  sanitized HTTP 503. Authentication failures occur before route work, but
  audit writes after a memory mutation may fail after that mutation committed;
  treat the operation outcome as unknown, inspect current state, and only then
  retry. Do not assume a 503 rolled back a prior side effect. This adds a database write to authenticated requests
  (including cache hits); monitor auth-database latency, pool saturation and
  audit-write failures. Do not switch off fail-closed mode to mask an audit-store
  outage. Non-fail-closed development mode keeps best-effort buffered writes.

## 1b. PostgreSQL security drift checks

Every PostgreSQL API process verifies the applied schema ledger, signed tenant RLS policies, role memberships/privileges, protected erasure functions, and the schema-v24 trace metadata trigger before it accepts traffic. For this PR #155 candidate, the expected schema ledger is v27; migration v27 also adds the immutable subject-reference scope required by pre-erasure restore replay. The role verification command (`python scripts/provision_db_roles.py --verify-only`) validates the migration-owned v24 trigger/function ownership, fixed `search_path`, enabled state, and runtime/PUBLIC ACLs; it also checks that authentication-audit SECURITY DEFINER entry points, including the v25 retry-safe unattributed-audit function and the v26 recovery-envelope purge function, are migration-owned, fixed-search-path, executable by the runtime role, and not executable by PUBLIC. The v26 function separately verifies signed system context and enforces its bounded cleanup contract using the PostgreSQL clock. After restoring any pre-erasure backup, keep writes fenced and replay the external signed erasure bundles for every tenant before traffic is restored; see `docs/backup-recovery.md`. A disabled guard or drifted function ACL is a deployment failure: restore the migration-owned contract through a reviewed migration/forward-fix; do not grant the runtime role direct trace-event UPDATE or trigger privileges.

Operational alert thresholds:
- **Engine scrape down:** `up{job="synapse-memory-engine"} == 0` for 2 minutes. This is a target-level signal; it cannot alert when Prometheus itself is unavailable.
- **Database pool saturation:** 90% or more of `synapse_db_pool_size` checked out for 5 minutes. Inspect pool usage, query latency and connection lifecycle before changing pool limits.
- **Server errors:** more than 5% 5xx responses for 5 minutes, with a minimum request rate above 1 request/second to avoid low-volume noise.

The engine exports request counters with numeric `status` labels and pool usage
as gauges. These rules use only those existing bounded metrics. Prometheus
retention is configured for 15 days in the bundled Compose stack; set retention
and persistent storage to match your incident-investigation and compliance
requirements. A Prometheus instance cannot notify anyone about its own outage:
monitor Prometheus/Alertmanager externally.

## 2. Health model — which probe means what

| Probe | Target | Meaning |
|---|---|---|
| `GET /liveness` | engine | Process alive. DB-independent — stays OK during a DB outage. K8s `livenessProbe`. |
| `GET /readiness` | engine | DB + auth usable. 503 when pgvector is down. K8s `readinessProbe`; compose `healthcheck`. |
| `GET /health` | engine | Telemetry: backend, HNSW, RLS mode, memory count, provider. 503 when DB offline. |
| `GET /metrics` | engine | Prometheus text: requests, latency p50/p95, auth/429, ingest/retrieval, pool, erasure outcomes, audit-persistence failures, uncertain API-key lifecycle 503s, recovery-purge batches/envelopes, last successful purge, packed tokens, and rate-limit backend. |
| `GET /api/health` | gateway | Gateway liveness. K8s `livenessProbe`. |
| `GET /api/ready` | gateway | 503 until engine + auth are healthy. K8s `readinessProbe`; compose `healthcheck`. |

Triage order: gateway `/api/ready` 503 → engine `/readiness` → `/health`
(`storage_backend`, `row_level_security`) → `/metrics`
(`synapse_db_pool_in_use/size`, `synapse_rate_limit_rejections_total`).

The bundled Prometheus rule group at
`deploy/observability/prometheus/alerts.yml` evaluates engine scrape availability,
server-error rate, database-pool saturation, partial or failed subject erasure,
erasure-audit and general audit-persistence failures, uncertain API-key lifecycle
outcomes, recovery-purge failures, stale purge success, saturated purge cycles,
and missing security metrics. The default bundled Compose stack evaluates
and displays alert state but does not deliver notifications. Use
[the Alertmanager integration runbook](ALERTMANAGER_OPERATIONS.md) to configure
and validate a receiver without putting notification credentials in source control.

The following representative PromQL conditions show the thresholds used by
the bundled rules (apply the deployment's service/replica selectors):

```promql
increase(synapse_subject_erasure_total{outcome=~"partial|failed"}[15m]) > 0
increase(synapse_subject_erasure_audit_persistence_total{outcome="failed"}[5m]) > 0
increase(synapse_audit_persistence_failures_total[5m]) > 0
increase(synapse_api_key_lifecycle_uncertain_outcomes_total[5m]) > 0
increase(synapse_api_key_recovery_purge_batches_total{outcome="failure"}[10m]) > 0
time() - synapse_api_key_recovery_purge_last_success_timestamp_seconds > 600
increase(synapse_api_key_recovery_purge_batch_cap_reached_total[1h]) > 0
```

An API-key lifecycle uncertain-outcome alert requires reconciliation,
not a fresh request with a new idempotency key. Retry with the original
`Idempotency-Key` (or the same rotation operation ID for confirmation), then
verify the operation ledger and resulting key state before reporting success.

Treat a purge batch-cap alert as a warning to inspect the recovery-envelope
table and worker logs: the counter records a fully saturated cycle and does
not prove that rows remain. Metrics are per engine process, so scrape every
replica; counters reset when a process restarts.

The engine health and metrics routes are intentionally unauthenticated for
orchestrator and scraper probes. Keep port 8008 private: the Compose engine is
reachable only on the private bridge network and the Helm engine Service is
`ClusterIP`. Do not publish the engine port or proxy `/metrics` through the
public gateway. Remote scraping must use a private network or an authenticated
TLS ingress.

Envelope: successes `{success: true, data, request_id}`; failures
`{success: false, error, request_id}`. Pass `X-Request-ID` to trace end to end.

Before restoring traffic after a deployment, verify engine `GET /readiness` is
`READY`, gateway `GET /api/ready` returns 200, and `/metrics` reports
`synapse_up 1` plus the expected rate-limit backend (`redis` for shared
multi-replica limiting, otherwise `in-process`).

## 3. Deploy checklist (first install + every release)

1. **Secrets.** Compose requires separate root `SYNAPSE_API_KEY`,
   `SYNAPSE_ENCRYPTION_KEYS` (preferred ordered keyring) or the legacy
   `SYNAPSE_ENCRYPTION_KEY`, bootstrap-superuser `POSTGRES_PASSWORD`,
   migration-role `SYNAPSE_ADMIN_DB_PASSWORD`, and runtime-role
   `SYNAPSE_APP_DB_PASSWORD`. Supply the API key for the selected provider
   (`GEMINI_API_KEY` for gemini or `OPENAI_API_KEY` for openai). In Kubernetes,
   the runtime Secret contains the API key, encryption key, runtime DB password,
   tenant-context HMAC key, API-key recovery key (required before key create/rotate
   endpoints are used), optional DPDP subject/tombstone/receipt-signing keys,
   optional Redis password, and selected provider key. Never put bootstrap or
   migration database credentials in the runtime Secret.
2. **Database.** Provision pgvector PostgreSQL (managed service or `pgvector/pgvector:pg16`) and enable volume encryption at rest. Compose uses `POSTGRES_USER=postgres` as bootstrap, `SYNAPSE_DB_ADMIN_ROLE=synapse_admin` for schema migration, and `SYNAPSE_DB_RUNTIME_ROLE=synapse_app` for requests.
   For 3,072-dimensional Gemini embeddings, the PostgreSQL `vector` extension must be **0.7.0 or newer** for halfvec HNSW support; verify with `SELECT extversion FROM pg_extension WHERE extname = 'vector';`.

   **Existing Compose volumes from before v1.3.1:** do not delete or recreate the PostgreSQL volume to make new defaults work. Older Compose defaults initialized the bootstrap superuser as `synapse_admin`; fresh installs now default to `postgres`. PostgreSQL only applies `POSTGRES_USER` during first-time volume initialization, so changing it does not create a new superuser. Preserve the original bootstrap username/password explicitly (for the old default, set `POSTGRES_USER=synapse_admin`), set `SYNAPSE_DB_ADMIN_ROLE=synapse_migrator` to a distinct migration role, provide a separate `SYNAPSE_ADMIN_DB_PASSWORD`, and back up both the database and the active content-encryption keyring before provisioning. Bootstrap and migration role names must differ.
3. **Roles — migrate-then-run (once per cluster):**
   ```bash
   # Store credentials in a protected libpq passfile rather than DSNs.
   install -m 600 /dev/null "$HOME/.pgpass"
   cat > "$HOME/.pgpass" <<'EOF'
   <host>:5432:<db>:postgres:<bootstrap-password>
   <host>:5432:<db>:synapse_admin:<migration-password>
   <host>:5432:<db>:synapse_app:<runtime-password>
   EOF
   export PGPASSFILE="$HOME/.pgpass"
   export SYNAPSE_BOOTSTRAP_DATABASE_URL="postgresql://postgres@<host>:5432/<db>?sslmode=verify-full"
   export SYNAPSE_MIGRATION_DATABASE_URL="postgresql://synapse_admin@<host>:5432/<db>?sslmode=verify-full"
   export SYNAPSE_API_KEY="<generated-root-api-key>"
   export SYNAPSE_ENCRYPTION_KEYS="<new-active-key>,<legacy-key>"  # or legacy SYNAPSE_ENCRYPTION_KEY
   export SYNAPSE_TENANT_CONTEXT_HMAC_KEY="<64-hex-random-key>"
   export SYNAPSE_ADMIN_DB_PASSWORD="<migration-password>"
   export SYNAPSE_APP_DB_PASSWORD="<runtime-password>"
   python scripts/provision_db_roles.py \
     --runtime-role synapse_app --admin-role synapse_admin \
     --runtime-password "$SYNAPSE_APP_DB_PASSWORD" \
     --admin-password "$SYNAPSE_ADMIN_DB_PASSWORD" --apply-migrations
   python scripts/provision_db_roles.py --verify-only
   ```
   The bootstrap connection installs extensions and creates roles, schema DDL
   runs as the non-superuser migration role, and only `synapse_app` serves API traffic.
   **Database transport security:** for external PostgreSQL, set
   `SYNAPSE_REQUIRE_DB_TLS=true` and append `sslmode=verify-full` to bootstrap,
   migration, and runtime DSNs. Use `sslrootcert=/path/to/ca.pem` when the server
   certificate chains to a private CA not present in the system trust store.
   `sslmode=require` encrypts traffic but does not verify the server hostname and
   is not accepted by the production guard. Helm enables this guard by default.
   The repository's single-host Compose topology uses a private bridge network
   and explicitly opts out because its bundled PostgreSQL container is not TLS-
   configured; that exception is not suitable for remote/shared database links.
   **Redis transport security:** Helm deployments require an external
   TLS-enabled Redis endpoint. Configure `REDIS_URL` with the `rediss://`
   scheme and set `SYNAPSE_REQUIRE_REDIS_TLS=true`. The application enforces
   certificate and hostname verification and rejects URL parameters that
   disable either check. The bundled Compose Redis service is on a private
   bridge network and uses an explicit local-only `false` override; never use
   that exception for remote/shared Redis links.

   The forward-only schema migration v17 installs the subject-attribution
   INSERT/UPDATE/DELETE trigger. It verifies transaction-bound HMAC capabilities
   for attributed inserts and erasure deletes using the existing private
   `SYNAPSE_TENANT_CONTEXT_HMAC_KEY`; keep that 32-byte key (64 hex characters)
   identical across the application and migration environment. The trigger also
   acquires the tenant-inventory and tombstone advisory locks in the same order
   as the application and erasure service, then checks the append-only tombstone
   ledger before accepting an attributed insert. After migration, rerun
   `python scripts/provision_db_roles.py --verify-only` and restart the runtime.
   Startup fails closed if the migration-owned, fixed-search-path,
   ALWAYS-enabled trigger or its exact function identity is absent/misconfigured.
   Raw SQL attributed INSERT/DELETE without the matching transaction-bound
   capability must fail with SQLSTATE `42501`; arbitrary GUC values are not
   authorization. Runtime `TRUNCATE` remains revoked. Set
   `SYNAPSE_APPLY_DB_SCHEMA=false` for runtime traffic.
4. **Env parity.** Production must set: `NODE_ENV=production`,
   `SYNAPSE_STORAGE_BACKEND=pgvector`, `SYNAPSE_ALLOW_DB_FALLBACK=false`,
   `ENABLE_DEMO_ROUTES=false`, `SYNAPSE_TENANT_CONTEXT_HMAC_KEY` (64 hex
   characters; shared only through trusted application/migration secret stores,
   never exposed to untrusted database clients), `REDIS_URL` (cross-replica limits),
   `RATE_LIMIT_PER_MIN` (default 120), `ALLOWED_ORIGINS`, and
   `TOKEN_BUDGET_MAX` (default 1500, cap 8000).

   When DPDP subject erasure is enabled, also configure
   `SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION=true`,
   `SYNAPSE_SUBJECT_REF_KEYS`, `SYNAPSE_SUBJECT_REF_CURRENT_VERSION`,
   `SYNAPSE_SUBJECT_TOMBSTONE_KEY`, `SYNAPSE_ERASURE_SIGNING_KEY`,
   `SYNAPSE_ERASURE_SIGNING_KEY_ID`, and (after the first signing-key
   rotation) `SYNAPSE_ERASURE_VERIFY_KEYS`. The latter is a JSON object of
   retired key IDs to base64 Ed25519 public keys; it contains no private keys.
   Preserve retired subject-reference versions and receipt-verification public
   keys while corresponding records/receipts remain in scope.

## 4. Day-2 operations

### 4a. API key rotation (prepare / confirm)

Key create, revoke and rotate requests require an `Idempotency-Key` header
(16–200 printable characters). Reuse the same value after a timeout or 503;
never retry an uncertain mutation with a fresh idempotency value.

`POST /api/auth/keys/rotate` (scope `auth:keys:rotate`) prepares a replacement
credential and returns an `operation_id`. The old key remains active at this
stage. Configure `SYNAPSE_API_KEY_RECOVERY_KEYS` as an ordered comma-separated
ring of `key-id:64-hex` entries before enabling create/rotate operations. The
first entry encrypts new envelopes; retained entries decrypt older envelopes.
The legacy `SYNAPSE_API_KEY_RECOVERY_KEY` and `SYNAPSE_API_KEY_RECOVERY_KEY_ID`
remain supported when the versioned ring is unset. AES-256-GCM protects each
one-time response envelope.

After securely receiving the replacement secret, distribute it to every
consumer and verify their traffic with the replacement while the old key is
still active. Do **not** confirm the rotation until all consumers have switched;
confirmation revokes the old credential and any consumer still using it will
fail after revocation propagates. This is the staged rollout boundary.

After securely receiving the replacement secret, authenticate with that
replacement and call
`POST /api/auth/keys/operations/{operation_id}/confirm`. Only that exact
replacement credential may confirm. The confirmation transaction revokes the
old key and writes its audit event. If the prepare response is lost, retry the
same request with the same idempotency key to recover the same replacement
secret for up to 24 hours. An unconfirmed replacement is short-lived and is
revoked after its recovery deadline; the old key remains active. PostgreSQL
rotation-confirmation and retry decisions use the database clock, not the API
replica clock. Keep the database clock synchronized and investigate any
clock-skew alarms; a deadline that PostgreSQL considers expired is final.
The engine's background cleanup runs immediately at startup and every five minutes, in
bounded batches, clearing expired CREATE envelopes and expiring pending
rotation replacements with an audit event in the same transaction. During an
engine outage, or when a backlog exceeds the per-cycle cap, expired ciphertext
can remain until a later cleanup pass succeeds. Expiry blocks API recovery;
it is not a claim that the database bytes disappear at the exact 24-hour mark.

To rotate the recovery key without losing retries for outstanding envelopes:

1. Deploy code that supports `SYNAPSE_API_KEY_RECOVERY_KEYS` to every engine
   replica while continuing to use the legacy single-key variables.
2. Quiesce API-key create and rotate routes across the deployment. Wait for
   in-flight mutations to finish.
3. Update the secret on every replica to include the new version and every
   currently retained version, keeping the current active version first for
   this staging rollout. Roll all replicas
   and verify each has the complete key ring.
4. Change the ring order so the new version is first and the old version is
   retained after it. Roll all replicas again while create/rotate remain
   quiesced; verify the active key ID consistently across replicas.
5. Resume create/rotate traffic. New envelopes use the new active key; retries
   for old operations continue to use the exact stored `secret_key_id`.
6. Remove an old version only after a privileged, audited check proves no
   non-null recovery envelope references that key ID and the purge backlog is
   drained. Expiry alone is not proof of physical deletion; an engine outage
   can leave expired ciphertext in the database.

If a required old version is missing, replay fails closed and does not create
a second credential. Never remove a fallback based only on elapsed time.

List keys via `GET /api/auth/keys` (hashes only, never plaintext).

### 4b. Content encryption key custody (1.5.3 candidate tool)

The 1.5.3 candidate adds ordered multi-key Fernet decryption and a bounded
`synapse-memory-rotate-encryption` operator command. The first key in
`SYNAPSE_ENCRYPTION_KEYS` encrypts new writes; later keys are read-only
fallbacks while legacy ciphertext is migrated. This is **candidate tooling**:
do not use it for production key retirement until exact-head CI, an isolated
backup/restore drill, and independent review of the operational procedure pass.

The command is dry-run by default. Applying changes requires `--apply` and
`--expected-active-key-fingerprint` from the reviewed dry-run. SQLite requires
an explicit tenant or `--all-tenants`; PostgreSQL requires one tenant per run
and uses the least-privilege runtime DSN plus signed tenant context. The
PostgreSQL rotation covers `memories.content` only; `content_plain` and
native vector embeddings remain plaintext derivatives in the current storage
design.

Follow [the content encryption rotation procedure](CONTENT_ENCRYPTION_KEY_ROTATION.md).
Keep old keys for backups, WAL/PITR, replicas and disaster-recovery copies that
may still contain ciphertext encrypted under them. Never replace or remove an
active key as a shortcut; key loss without a verified re-encryption/restore
process makes existing ciphertext unreadable.

### 4c. Backup / restore

Back up the Postgres data, the schema ledger (inside the dump), and every
required encryption, tenant-context HMAC, subject-reference, tombstone, and
receipt-signing key described in `docs/backup-recovery.md`. Keep key material
in a separate secret-management system, never alongside the database dump.
After restore, verify `SELECT version FROM schema_migrations;` reports the
schema version required by the deployed build (v26 for this candidate) and
complete the clean-environment restore drill before resuming traffic.

Drill before every release:
`python scripts/backup_restore_drill.py` (SQLite, anywhere).

For PostgreSQL, use a sanitized disposable source database only. Configure
`DATABASE_URL` for the privileged backup/restore role and
`SYNAPSE_APP_DATABASE_URL` for the least-privilege runtime role; both must
address the same source server/database. Then run
`python scripts/backup_restore_drill.py --postgres --allow-source-clone`
with PostgreSQL client tools installed. The explicit flag acknowledges that
the drill copies the full source database into a disposable clone; never use a
production or irreplaceable database. The runtime DSN is used for synthetic
erasure and restored-state verification. See `docs/backup-recovery.md` for
the complete safety contract and credential handling.
Exit `0` = pass, `1` = failed check, `2` = nothing runnable (never a silent
pass). Retention: `clear_memories(tenant_id)` / legacy GDPR delete
(`POST /api/security/gdpr-delete`) operate only on ordinary, unattributed
memory rows. They return HTTP 409 if subject-attributed rows are present; use
the verified `POST /api/memories/erase-subject` workflow for those subjects.
No background hard-delete job ships — retention windows are operator policy.

PostgreSQL migration v17 adds a database-level subject-attribution guard. Do not
disable it, change its owner, alter its fixed `search_path`, or use an owner /
superuser connection to bypass the supported erasure workflow. The runtime
role's direct DELETE against an attributed row must fail; operators should
verify this with `python scripts/provision_db_roles.py --verify-only` and the
PostgreSQL runtime-role integration suite after every migration or restore.
If the guard is absent or weakened, keep runtime traffic fenced and repair the
schema through a reviewed forward migration before reopening traffic.

### 4d. Rate limiting

`RATE_LIMIT_PER_MIN` (default 120, window `RATE_LIMIT_WINDOW_SECONDS` default
60s) covers mutating + heavy retrieval paths (`/ingest`, `/api/memories*`,
`/query`, `/api/retrieval*`); rejections are HTTP 429 and increment
`synapse_rate_limit_rejections_total`. With reachable `REDIS_URL`, a Redis
sorted-set Lua sliding window enforces limits across ALL replicas; on Redis
outage the engine falls back to the in-process window (cluster-wide degrades
to per-replica — never a full outage). Confirm via
`synapse_rate_limit_backend{backend="redis"|"in-process"}` in `/metrics`.

### 4e. Audit + PII

`GET /api/auth/audit?limit=` (tenant-scoped; admins use the `*` wildcard),
`GET /api/auth/audit/export?since=&limit=` (bounded ≤20000, SIEM-ready),
`POST /api/auth/audit/prune {"older_than_days": 90}` (default 90d). Auth
failures return generic `"Authentication failed."` (detail stays in the audit
log). Scrub untrusted prompts via `POST /api/security/scrub` before indexing.

## 5. Incident playbooks

| Symptom | Likely cause | Action |
|---|---|---|
| Engine boot crash-loop, `SYNAPSE_APPLY_DB_SCHEMA=false` + missing `memories` | Schema never migrated as migration role | Run §3 step 3 as `synapse_admin`, re-verify, restart. Never flip to `SYNAPSE_ALLOW_DB_FALLBACK=true` in prod (silent in-memory = data loss). |
| `GET /readiness` 503, `/liveness` OK | pgvector down / DSN wrong / pool exhausted | Check `/health` reason, `DATABASE_URL` secret, `synapse_db_pool_in_use/size` in `/metrics`; failover DB, restart engine. Gateway `/api/ready` stays 503 by design until engine recovers. |
| Literal `$(DB_PASSWORD)` in DSN / auth failures after Helm deploy | Env ordering edited (kubelet expands only earlier vars) | `DB_PASSWORD` must precede `DATABASE_URL`; `REDIS_PASSWORD` before `REDIS_URL` in `deployment.yaml`. Restore ordering, redeploy. |
| Gateway 404 `{simulated: true}` on infra/licensing/dreaming/graph routes | Expected: demo routes gated off | Not an incident. Enable locally only with `ENABLE_DEMO_ROUTES=true`. |
| 429 spike on one tenant | Key-level burst (limit is per key+path) | Check `synapse_rate_limit_rejections_total{...}`; confirm Redis backend active for multi-replica; raise `RATE_LIMIT_PER_MIN` or re-key the workload. |
| Cross-tenant read suspicion | Application compromise/bug, signed-context HMAC-key compromise, or PostgreSQL policy/function drift; a runtime DSN alone does not satisfy the signed tenant-context verifier. | Isolate engine traffic; rotate API keys and the tenant-context HMAC key only through the reviewed coordinated migration/rollout procedure; audit `GET /api/auth/audit`; verify `resolve_tenant` rejects mismatches (403 `Tenant mismatch`) and run `python scripts/provision_db_roles.py --verify-only`. Treat both runtime DSN and tenant-context HMAC key as high-sensitivity secrets. Emergency: revoke keys, fence the DB network, preserve forensic evidence, then restore from §4c only under the approved recovery plan. |

## 6. Scaling notes

- Engine/gateway scale independently (separate Deployments; HPA
  `minReplicas 3 / maxReplicas 15`, CPU+memory 80% in `values.yaml`).
- Multi-replica rate limiting REQUIRES `REDIS_URL` — without it each replica
  enforces its own window (effective limit = `RATE_LIMIT_PER_MIN` × replicas).
- Knapsack budget: `TOKEN_BUDGET_MAX` (cap 8000); bulk ingest ≤100 items /
  500KB per call; list endpoints paginate (`limit` ≤200).
- Load/resilience evidence: `sdk/python/tests/test_load_resilience.py`
  (17 offline tests — concurrency, DB outage fail-fast + recovery, slow
  provider, restart durability, 1000-row/100-item bulk). Re-run before
  capacity changes.

5. **Verify.** Engine `GET /readiness` → `READY`; gateway `GET /api/ready` →
   200; `GET /metrics` shows `synapse_up 1` and the expected
   `synapse_rate_limit_backend{backend="redis"}` (or `"in-process"`).

### 4f. Strict subject-attribution rollout (PostgreSQL v18)

Set `SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION` identically in the migration and runtime environments. Before enabling it, inspect legacy rows for missing or malformed `subject_ref` / `tombstone_ref` values; migration v18 takes an ACCESS EXCLUSIVE lock and aborts if any are found. Do not invent references for historical records. Reconcile or erase them through an approved workflow, then rerun the migration. This preflight proves only that references are present and well-formed; it does not prove historical subject-to-key provenance. Retain every subject-reference key version still represented in stored rows, because erasure fails closed when a required version is unavailable. Afterward run `python scripts/provision_db_roles.py --verify-only` and start the engine with schema DDL disabled so runtime startup verifies the persisted policy, private-table boundary, trigger metadata, and exact trigger source. A mismatch is a startup blocker. Do not change the environment variable alone to enable or disable strict mode; policy changes require a reviewed migration and a new validation run.

### 4g. Erasure receipt signing-key rotation

The active Ed25519 private key signs new receipts. The
`SYNAPSE_ERASURE_VERIFY_KEYS` JSON map contains only historical public keys,
indexed by the exact `signing_key_id` stored in each receipt. The active
public key is always derived from the active private key and does not need to
be repeated in the map.

Use a staged rollout:

1. Generate a new Ed25519 pair and a new, never-reused key ID. Keep the new
   private seed in the secret manager; never put it in source control,
   ConfigMaps, logs, or the verification map.
2. Add the new public key to `SYNAPSE_ERASURE_VERIFY_KEYS` on every replica,
   while leaving the old active private key and ID unchanged. Validate the
   JSON and restart/roll out all replicas so each can verify both key IDs.
3. Switch `SYNAPSE_ERASURE_SIGNING_KEY_ID` and
   `SYNAPSE_ERASURE_SIGNING_KEY` to the new pair. During a rolling update,
   old and new replicas can now verify receipts signed by either version.
4. Keep the old public key in the map while any receipt, tombstone retry,
   backup/restore, or external verifier may require it. The current receipt
   ledger is append-only and has no automated retention workflow; absent an
   approved retention/retirement process, retain historical public keys.
5. Exercise a retry for an already-erased synthetic subject and verify that
   the original receipt hash and signing-key ID are returned. Also verify a
   new synthetic erasure and confirm it uses the new key ID.

The verification map rejects duplicate IDs, unsafe IDs, invalid base64,
non-32-byte public keys, more than 128 entries, and a conflicting value for
the active key ID. A missing historical public key does not allow the service
to claim the old receipt is verified: the retry returns a signed `PARTIAL`
receipt with `verification_failed`. Treat that result as an operational
configuration failure; restore the missing public key and retry.

The offline verifier CLI accepts one public key per invocation. Select the
public key matching the saved receipt envelope's `signing_key_id`.
