# Changelog

## 1.5.3 — DPDP subject erasure and signed receipts

Unpublished integration candidate tracked in draft PR #155; **not yet published**.

- **Open-core licensing:** the current developer repository and Python SDK source use Apache License 2.0. This does not retroactively change the terms of previously published artifacts such as PyPI 1.4.0.
- **Agent run reliability:** add bounded idempotent-only transient retries, verification postconditions, interruption-state handling, and a deterministic ten-scenario fault-injection report.
- **Memory trust and temporal controls:** require the explicit `memories:trust` scope for trust elevation; filter future-observed, not-yet-valid, expired, superseded, and retracted memories before retrieval/packing; add as-of retrieval and tenant-scoped audited retraction.
- **Run evidence:** add bounded protected run constraints and optional retrieval-to-run correlation using `run_id` with `agent-runs:write`; persist ranked IDs, score components, packing outcomes, safe provenance, and as-of boundaries without query or memory text.
- **Gateway and build hardening:** update Vite, keep build tools out of production dependencies, and load Vite only in development so a pruned production gateway starts without development build tools.
- **Operational quality:** add repository-local documentation link checks, warning-as-error Sphinx builds, independent SDK/deployment version consistency checks, and a restricted-network Prometheus/Grafana Compose stack.
- **Source-vs-artifact boundary:** published PyPI remains 1.5.2; current source includes changes made after that wheel. Engine/gateway image tags, Helm chart, HTTP API compatibility, SDK package version, and schema version are tracked independently.
- **Gateway dependency security:** pin the transitive `ws` package to 8.23.4 using an npm override and refresh the lockfile. This addresses the four HIGH WebSocket advisories reported against 8.23.1; no Trivy suppression or severity downgrade is used.

- Make production/fail-closed authentication and access audit writes commit before the audit call returns. Failed writes fail closed; ambiguous commit acknowledgements are reconciled using stable event IDs and exact row comparisons in SQLite and PostgreSQL. Best-effort non-fail-closed deployments retain bounded buffering. PostgreSQL schema v25 repairs the historical unattributed-audit helper with migration ownership, fixed search path, and runtime-only execution checks.
- Add PostgreSQL schema v26 and a bounded engine background worker to physically purge expired API-key recovery envelopes. Expired create secrets are cleared with a durable recovery-expired audit event; expired pending rotations also deactivate the replacement and transition to `EXPIRED` atomically. The worker runs at startup and every five minutes, processes up to 1,000 rows per cycle, and uses a signed system context plus a migration-owned fixed-search-path function. During engine outages or backlog, physical deletion is eventual; the 24-hour guarantee is an API recovery cutoff, not exact-time byte deletion.

- Add opt-in subject attribution using tenant-scoped, versioned HMAC references and a separately keyed stable tombstone reference. Strict deployments can enable `SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION=true` to reject unclassified writes at supported API, manager, and storage boundaries.
- Add subject-scoped deletion for SQLite and PostgreSQL, including transactional post-delete verification, related agent-run memory-evidence scrubbing, and durable tombstone blocking against later re-ingestion.
- Add PII-minimized, append-only erasure receipts with Ed25519 signatures, SHA-256 payload digests, per-tenant receipt chaining, and an offline verifier CLI (`synapse-memory-verify-erasure-receipt`).
- Add verification-only Ed25519 public-key rotation support for erasure receipts. Historical receipts are verified using the signed `signing_key_id`; `SYNAPSE_ERASURE_VERIFY_KEYS` contains retired public keys only, while the active private key alone signs new receipts. Duplicate/unsafe IDs, invalid keys, more than 128 entries, and maps larger than 32 KiB are rejected.
- Make erasure retries safe across signer rotation in both SQLite and PostgreSQL. Retaining the retired public key returns the original completed receipt; missing historical key material fails closed with a `PARTIAL` receipt marked `verification_failed`. Add fresh-service/restart and live PostgreSQL regression coverage.
- Wire subject-reference, tombstone, signing, and verification keys through Docker Compose and Helm as optional runtime secrets. Ensure the Compose migration/provisioning service receives the same strict subject-attribution policy as the runtime engine; leave subject-key defaults empty so generic deployments do not accidentally activate a partial keyring.
- Reject duplicate JSON subject-reference key versions and cap subject keyring configuration at 128 versions / 32 KiB. Add Helm secret-wiring and Compose migration/runtime policy-parity regressions.
- Add key-version-aware subject retrieval/deletion, concurrency and rollback coverage, PostgreSQL runtime-role integration tests, and end-to-end deletion/verification coverage.
- Add PostgreSQL schema migration v18: persist strict subject-attribution mode in a migration-owned private policy table and enforce it with an ALWAYS-enabled, fixed-search-path SECURITY DEFINER INSERT trigger. Strict mode rejects raw-SQL unattributed writes, startup and role provisioning verify the persisted policy, and migration refuses activation while legacy unattributed or malformed rows remain. The preflight verifies presence and format, not historical subject-to-key provenance; operators must retain and validate every subject-reference key version needed for erasure. Compatibility mode remains explicit and does not claim historical rows are attributable.
- Add PostgreSQL schema migration v17: a migration-owned, fixed-search-path trigger requires transaction-bound HMAC capabilities for attributed inserts and deletes, makes subject/tombstone attribution immutable on update, and enforces the tenant-inventory/tombstone advisory-lock order plus the tombstone-ledger check inside PostgreSQL. Insert and delete capabilities are bound to the database, authenticated login, backend PID, transaction ID, tenant, and exact attribution/subject-reference scope; raw runtime SQL cannot forge GUCs, strip attribution, race erasure, or re-ingest a tombstoned pair. The existing atomic erasure transaction remains responsible for trace scrubbing, post-checks, tombstones, and signed receipts.
- Add wheel-install CI coverage for the verifier CLI and release-workflow verification from the exact built wheel.
- **Migration:** apply all forward-only schema migrations through v26 before enabling the feature. Migrations v8–v12 establish the subject-erasure ledger and key-binding foundations; migration v17 installs the PostgreSQL subject-attribution DELETE/UPDATE guard; migration v18 enforces the configured strict-attribution policy for raw SQL INSERTs and refuses strict activation with unclassified legacy rows. Migration v11 advances the per-tenant receipt-chain head through an owner-controlled database trigger; the runtime role no longer receives direct UPDATE on `erasure_receipt_heads`. Migration v12 binds that head to the stable tombstone key and fails closed on conflicting historical tenant bindings. For PostgreSQL migrate-then-run deployments, rerun `scripts/provision_db_roles.py` after migration so the reduced runtime grants are applied. Configure and securely back up subject-reference keys, the independent stable tombstone key, and the Ed25519 signing key; retain retired subject-reference key versions until migration/erasure is complete.
- **Coverage boundary:** receipts describe configured application-level memory deletion and trace-evidence cleanup only. Backups, replicas, WAL/PITR archives, infrastructure snapshots, external processors, application logs, model weights, physical media remnants, and unclassified legacy rows are not covered. Tombstones and receipt subject references remain pseudonymous/linkable data; v0 has no retention/purge workflow. Define retention and obtain qualified legal review before production use. A valid signature proves receipt integrity/authenticity, not legal sufficiency or universal/physical erasure.

## 1.5.2 — MCP server hardening and marketplace readiness

- Fail closed before starting the MCP stdio server when `SYNAPSE_API_KEY` is missing or blank.
- Add explicit MCP read/write annotations for all six tools; document retrieval access-metadata updates and unverified trust on newly created memories.
- Strengthen regression coverage for startup configuration, upstream authentication failures, fixed tenant binding, tool schemas, and authorization boundaries.
- Add official MCP Registry schema validation and a clean published-package stdio smoke workflow; verify both MCP console-script aliases and all six tool schemas.
- Fix the gateway image's transitive `ws` dependency security advisory by updating the lockfile to `ws@8.23.1`; no scanner suppression or severity downgrade.
- Validate Apache-2.0 SDK metadata and resolved dependency license inventories in CI. Published to PyPI on 2026-12-07; the official MCP Registry publisher workflow completed successfully for version 1.5.2.
- Constrain `opentelemetry-api` to the tested 1.45.x compatibility line after the 1.46.0 resolver result caused FastAPI native-telemetry logger initialization to fail in the agent-run test harness.

## 1.5.1 — MCP Registry distribution compatibility

- Add `synapse-memory-engine` as an MCP console-script alias so PyPI clients that launch the distribution identifier can start the MCP stdio server.
- Add official MCP Registry metadata and a GitHub Actions OIDC publisher. The workflow waits for the matching PyPI artifact and verifies the publisher CLI with Sigstore before publishing.
- Align SDK, workspace, API, and client version metadata at 1.5.1.


## 1.5.0 — MCP server and SDK release

- **MCP server integration:** add an optional Python 3.11+ stdio MCP server backed by the authenticated Synapse HTTP API, with tenant-bound memory tools and metadata-only agent-run inspection. The `synapse-mcp` entry point and `mcp` extra are included in the SDK distribution; trust elevation and destructive operations are intentionally excluded.
- **Distribution metadata:** align SDK, legacy setup, client, OpenAPI, and workspace versions at 1.5.0. The package README carries the official MCP Registry ownership marker. Registry publication remains a separate step after the PyPI artifact is released.

## Unreleased

- **Receipt signature envelope integrity:** include the signing-key ID in the Ed25519 signature preimage so envelope key-identifier tampering is detected by offline verification.

- **MCP server hardening and marketplace readiness:** fail startup when `SYNAPSE_API_KEY` is missing or blank; declare explicit MCP read/write annotations for all six tools; disclose that retrieval increments access metadata and memory creation writes with `unverified` trust; add authorization, configuration, schema, and published-package smoke coverage. No destructive or trust-elevation tools are exposed.

- **Open-core licensing:** license the current Synapse Memory developer repository and Python SDK source under Apache License 2.0; include the license in SDK distributions and define separate terms for future managed-cloud/enterprise services. This change applies only to repository revisions and package artifacts that include it; previously published versions and tagged releases retain their existing license terms.

- **Agent run trace inspector:** add a tenant-scoped dashboard view for run status/duration, chronological tool/retrieval/verification events, memory provenance and packing evidence, partial trace pagination, and metadata-allowlisted redacted JSON export. Gateway proxy forwards caller credentials to the engine; raw content remains unavailable by design.
- **Agent fault-injection runtime:** add explicit idempotent-only bounded transient retries, retry-blocked trace events for ambiguous writes, independent tool postcondition verification, interruption-state regressions, and a deterministic ten-scenario report harness.
- **Memory trust boundary:** require the explicit `memories:trust` scope to assign medium/high/authoritative provenance; broad memory-admin scope does not imply trust elevation.
- **Temporal retrieval and retraction:** filter future-observed, not-yet-valid, expired, superseded, and retracted memories before ranking/packing; add as-of retrieval and tenant-scoped audited retraction.
- **Automatic retrieval evidence correlation:** optionally attach `/query` to an active run via `run_id`, requiring `agent-runs:write`; persist ranked IDs, score components, token costs, packing outcomes, safe provenance, and the as-of boundary without query or memory text.
- **Protected run constraints:** preserve bounded caller-supplied goals, authorization, safety, and invariant context in a separate required section; reserve its estimated token cost before packing optional memories, reject over-budget requests with HTTP 422, and record only constraint count/token cost in run traces.

- **Memory provenance foundation:** add schema v7 source, observation-time, validity-window, trust-classification, supersession-reason, and retraction metadata for SQLite and PostgreSQL; temporal filtering and tenant-scoped soft retraction are now enforced by retrieval APIs.

## 1.4.0 — released 2026-10-30

The PyPI artifact was published with provenance on this date. Its embedded license notice and distribution terms remain proprietary; the later Apache 2.0 repository migration does not apply retroactively.

- **Persistent agent-run traces:** add schema migration v6, SQLite/PostgreSQL persistence, chronological event sequencing, idempotent uploads, and authenticated run/event APIs.
- **Tenant isolation and least privilege:** enforce PostgreSQL RLS for trace tables, keep trace scopes separate from memory/admin scopes, and verify post-migration runtime grants.
- **Retrieval evidence:** persist allowlisted memory IDs, ranking/score metadata, packing selection, token cost, timestamps, and supersession lineage without raw memory text or tool payloads.
- **Bounded runtime guard:** expose opt-in step/tool budgets, cooperative deadlines, repeated-failure detection, typed stop states, and privacy-minimized run events.
- **Validation and operations:** add regression and PostgreSQL RLS integration coverage plus API, SDK, migration, provisioning, and runbook documentation.

## 1.3.1 — released 2026-10-27

- **Embedding compatibility and release correctness:** support the shipped
  3,072-dimensional embedding width using a pgvector-supported halfvec HNSW
  expression index and matching query expression; refuse implicit model-width
  changes when existing embeddings have not been re-embedded; add an isolated,
  synthetic-vector live integration test.
- **SDK retry safety:** retry idempotent GET/HEAD/OPTIONS requests and honour
  `Retry-After`; do not automatically replay POST requests (including retrieval,
  which updates access metadata) after ambiguous network failures or transient
  5xx responses without a proven idempotency contract.
- **Deployment diagnostics:** capture Compose logs and container state even when
  initial stack startup fails; provide semantic embedding-provider values in
  config-validation CI.
- **Release metadata:** align the client, legacy setup metadata and OpenAPI
  version with the package and expand the version-consistency gate.
- **Least-privilege migration guard:** verify the migration DSN actually uses the
  designated non-superuser role rather than the bootstrap credential.
- **Tenant input compatibility:** accept snake_case and documented camelCase
  aliases so tenant selections are not silently ignored.
- **Gateway data hygiene:** prevent production demo-memory fallbacks and duplicate
  plaintext in the gateway process-local store.
## 1.3.0 — released 2026-10-26
- **Security audit F-01â€¦F-09 remediation.**
  - **F-01 (P0, privilege escalation):** all authorization now runs through one
    canonical effective-role path (`normalize_role` â†’ `effective_role`). A stored
    `admin` role or the `admin` scope no longer implies cross-tenant access:
    `tenant_selection_allowed()` requires `platform_admin`, and `scope_satisfied()`
    treats `admin` as a memory-domain superuser only (never `auth:keys:*` or
    `security:audit`). The key-creation route now passes `requested_scopes` to
    `can_create_api_key()`, roles/scopes are closed allow-lists at mint time, and
    `generate_api_key()` refuses to persist non-canonical roles or unknown scopes.
    The create-key schema can express the canonical roles. Regression suite:
    `tests/test_f01_auth_escalation.py` (route-level, cache-miss + cache-hit).
  - **F-02:** `/liveness` is registered and DB-independent; probe contract tests in
    `tests/test_f02_f07_probes.py`.
  - **F-03:** dropped the unsatisfiable `types-cryptography>=42` dev pin
    (`cryptography` ships inline types); CI dependency install no longer fails.
  - **F-04:** clean-start is reproducible: new `db-provision` compose service
    provisions the runtime role, applies migrations as the admin role
    (`provision_db_roles.py --apply-migrations`) and verifies the invariant before
    the engine starts; Helm defaults are now the least-privilege arrangement
    (`dbUser: synapse_app`, `applyDbSchema: "false"`); quick start documents the
    four required secrets and the provisioning step.
  - **F-05:** `content_plain` is documented as a plaintext search projection
    (README no longer claims full encryption at rest); new
    `SYNAPSE_STORE_SEARCHABLE_PLAINTEXT=false` stores no plaintext at all, and
    `tests/test_f05_f06_data_at_rest.py` pins both behaviours.
  - **F-06:** the non-semantic deterministic provider is labelled as such
    (`embedding_is_semantic` on `/readiness`) and refused in production unless
    `SYNAPSE_ALLOW_DETERMINISTIC_EMBEDDING=true`.
  - **F-07:** `/readiness` performs a bounded live storage check, so a database
    lost after startup returns 503 instead of READY.
  - **F-08:** metric labels use route templates, unknown paths bucket to `other`,
    and series are TTL-pruned with a hard cardinality ceiling.
  - **F-09:** every gateway route handler is wrapped so async rejections reach a
    terminal error middleware; an unreachable engine becomes a consistent 503
    (never fabricated data) and the fetch timeout is cleared in `finally`.
- **License:** relicensed from MIT to proprietary ("All Rights Reserved",
  Copyright (c) 2026 Shivam Singh). Previously distributed MIT copies retain
  their MIT rights; new versions require permission (see `LICENSE`).
- **Security (RLS admin path):** the PostgreSQL row-level-security policy no
  longer relies on a `__synapse_admin__` GUC sentinel that any session could
  set. Policies are now gated on true role membership
  (`current_user = '<admin_role>'` with `pg_has_role` verification), and the
  tenant context is left unset for admins so the admin path is explicit and
  auditable. New live regression test:
  `test_admin_access_requires_admin_role_membership`.
- **Benchmark:** honest head-to-head benchmark harness against Mem0
  (`sdk/python/benchmark/bench_suite.py::run_mem0_benchmark`) measuring p50/p95/p99
  ingest+query latency, recall@k, and cross-tenant isolation leakage on matched
  corpora with deterministic embeddings. Skips gracefully when `mem0` is not
  installed so the suite stays dependency-optional.
  **Reference (single measured run: corpus 1,000 / needles 5 / top_k 10 / queries
  50 / seed 42, deterministic shared embedder, mem0 2.2.1):**
  synapse ingest p50 115.2 / p95 438.7 / p99 1196.1 ms (1,005 inserts; SQLite +
  Fernet encryption incl.) Â· synapse query p50 360.4 ms Â· mem0 ingest p50 12.4 /
  p95 38.4 / p99 237.5 ms (mean inflated by lazy warm-up; measured-only) Â· recall
  @10 78 % Â· MRR 0.744 Â· cross-tenant leaks 0 (both engines) Â· knapsack tokens
  saved 71.1 mean. Full record: `sdk/python/benchmark/benchmark_results.json`
  (`mem0_head_to_head` key). Honest by design: no LLM API keys, no projections,
  identical shared embeddings, no apples-to-oranges comparison (see
  `sdk/python/benchmark/README.md`).

- **Example:** complete `examples/project_aware_coding_assistant/` FastAPI app â€”
  project-scoped coding-assistant backend where every project is a Synapse-Memory
  tenant. Documents, snippets, and cross-project links live in app-owned SQLite
  tables; semantic memories go through `MemoryManager.ingest_with_deduplication`
  with `tenant_id=project.id`. Includes a 38-check `smoke_test.py` (TestClient)
  covering CRUD, dedup-merge, tenant isolation, search, and cascade deletes.
- **Packaging:** distribution renamed to `synapse-memory-engine` on PyPI (the
  `synapse-memory` name is owned by an unrelated project). The import package
  stays `synapse_memory`. Root `pyproject.toml` is now the
  `synapse-memory-workspace` tooling manifest; the published SDK lives in
  `sdk/python`. New tag-triggered publish workflow builds, fresh-venv-verifies
  and trusted-publishes the wheel (see `docs/publishing.md`).

- **Publication:** released `v1.3.1` to PyPI after the GitHub Actions workflow completed package build, metadata/version checks, a fresh-environment install, and trusted publishing.

## 1.2.0 â€” Production-hardening release (2026-10-15)
- NULL-safe hybrid RRF (`COALESCE` per channel) + lexical param-count fix.
- Combined-protection field encryption (`content` ciphertext + `content_plain`
  search projection); v4 migration backfills legacy rows only.
- Decay composition `S=R*D` preserved through `/query` (`retrieval_score` + `decay_multiplier`).
- Gateway fail-closed: liveness vs readiness, accurate 401/403/429/5xx, no fake successes.
- Thread-safe pooling (`ThreadedConnectionPool`, timeout, rollback-on-return).
- Helm split engine/gateway workloads + services; secrets out of ConfigMap.
- Helm P1-2 residual fixed: PostgreSQL is a DOCUMENTED external dependency (the inert
  `postgresql:` values subtree is gone; no undeclared chart dependencies); the gateway's
  `PYTHON_ENGINE_URL` is derived from the release fullname (the hardcoded
  `synapse-memory-engine` hostname did not match the Service that `helm install synapse`
  actually renders); kubelet `$(VAR)` expansion ordering fixed (`DB_PASSWORD`/`REDIS_PASSWORD`
  now precede their consumers â€” previously the literal `$(DB_PASSWORD)` shipped as the DSN
  password and fail-closed startup crash-looped); engine env parity with Compose
  (`REDIS_URL`, `RATE_LIMIT_PER_MIN`, `ALLOWED_ORIGINS`, `GEMINI_API_KEY`,
  `SYNAPSE_APPLY_DB_SCHEMA` â€” distributed rate limiting actually activates in k8s now);
  ports/URL track `config.pythonPort`; operator `NOTES.txt` checklist. 18 offline
  contract tests (`tests/test_helm_chart.py`).
- Phase 7.3 load & resilience suite (`tests/test_load_resilience.py`, 17 offline tests):
  parallel writers/readers lose nothing; a DB interruption raises fail-fast (no fake
  success, no partial rows) and the store recovers; slow embedding providers degrade
  latency without retry storms and repeated queries hit the embed cache; worker
  crash-restart preserves every row with idempotent migrations and `integrity_check ok`;
  1000-row corpus + tenant/category matrix keep search quality and isolation; HTTP
  read/write bursts, 100-item bulk (auto-prune bound â‰¤ 50 per tenant), and a full store
  outage on the real gateway (ingest 500s fail-closed, `/liveness` stays DB-independent,
  instant recovery).
- Strict API validation limits; generic auth-failure messages.
- Live `/metrics` (requests, latency, auth/429, ingest/retrieval, pool, packed tokens).
- Distributed rate limiting (`REDIS_URL` opt-in; in-process fallback, `RATE_LIMIT_WINDOW_SECONDS`).
- Least-privilege PostgreSQL roles: `scripts/provision_db_roles.py` creates/repairs a DML-only
  runtime role (non-owner, `NOBYPASSRLS`) + a migration role and fails closed unless the
  invariant verifies. New `SYNAPSE_APPLY_DB_SCHEMA=false` "migrate-then-run" engine mode;
  the engine refuses to start when the schema is missing instead of using in-memory storage.
  Tenant isolation is now regression-tested with the real runtime role.
- `SynapseClient` SDK (typed, retries, envelope-aware); version map below.
- Retrieval eval corpus + measured-only benchmarks; backup/recovery + quickstart docs.

### Compatibility
| Component | Version | Notes |
|---|---|---|
| Python SDK (`synapse-memory-engine`) | 1.2.0 | `SynapseClient`, `__version__ = "1.2.0"` |
| HTTP API compat | v1 | canonical `{success, data, request_id}` envelope; `/api/*` aliases stable |
| Engine / gateway images | 1.2.0 pair | must deploy matching tags |
| Helm chart | 0.1.0 (app 1.2.0) | chart version â‰  app version; see Chart.yaml |
| Schema | v4 ledger | forward-only; v4 adds `content_plain` |

### Known limitations
- Rate limiting is in-process by default; set `REDIS_URL` to enforce limits
  across all engine replicas (Redis sorted-set sliding window).
- Embeddings + tsvector are readable derivatives (field encryption covers `content`).
- Benchmarks in `bench_suite.py` include projections; `test_retrieval_eval.py` is measured-only.

## 0.1.0 â€” Initial prototype
- Pre-hardening baseline; do not use for production.
