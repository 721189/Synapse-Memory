# Independent Security Review Packet — Synapse Memory 1.5.3 candidate

**Review target:** [PR #155 — release(1.5.3) integration](https://github.com/721189/Synapse-Memory/pull/155)  
**Candidate schema:** v27  
**Review type requested:** Independent application, database, privacy-engineering and deployment security assessment  
**Maintainer status:** Draft integration candidate; not approved for production or release

This packet is an engineering handoff for a reviewer who is independent of the implementation author. It is not a penetration-test report, certification, legal opinion, or claim of DPDP compliance. Review the exact PR head and deployment configuration visible when the review begins. Do not rely on historical CI results for a later commit.

## 1. Requested reviewer outcome

Please review the candidate's security properties and record:

1. The exact commit SHA, test/deployment configuration and schema state reviewed.
2. Threat model assumptions and trust boundaries that are valid, invalid or incomplete.
3. Reproducible findings, severity, preconditions, impact, exploitability and evidence.
4. Required remediation and a retest result for every finding.
5. Explicit residual risks accepted or rejected by the reviewer.
6. Whether the reviewed commit is suitable for merge, and separately whether it is suitable for any specified production data class.

A general statement such as “looks secure” is not sufficient. Please test the boundaries below directly where feasible.

## 2. System and data-flow scope

The candidate includes a Python memory engine, Node gateway, SQLite and PostgreSQL/pgvector storage modes, API-key authentication and administration, signed PostgreSQL tenant context, subject-scoped erasure, signed erasure receipts, built-in agent-run trace evidence, audit records, and bounded API-key recovery-envelope cleanup.

The candidate's principal trust boundaries are:

- **Client/gateway to engine:** authenticated API-key identity, explicit tenant selection, scope checks, request validation and rate limiting.
- **Engine to PostgreSQL:** distinct bootstrap, migration and runtime database identities; runtime credentials must not own security objects or gain elevated role membership.
- **Engine to tenant RLS:** transaction-bound HMAC assertions; raw session GUCs are not identity proof.
- **Runtime role to auth tables:** narrowly scoped database functions rather than direct API-key/audit-table access.
- **Lifecycle operation to response:** durable operation ledger and audit evidence, idempotency, encrypted short-lived one-time-secret recovery.
- **Erasure request to durable evidence:** tenant/subject attribution, tombstone, transactionally bounded deletion and verification, signed receipt.
- **Deployment/operator to secrets and backups:** coordinated key distribution, restore order, role provisioning, retention and response procedures.

The reviewer should treat all stored content, tenant IDs, subject references, keys, receipts, audit entries, logs and backup copies as potentially sensitive.

## 3. Required security invariants to verify

### A. Tenant isolation and signed RLS context

- Every tenant-scoped PostgreSQL table must enforce the intended RLS policy for both reads and writes.
- The signed context must bind tenant, database, authenticated login, backend PID and transaction ID.
- Missing, forged, modified, stale or cross-transaction assertions must fail closed.
- A caller must not obtain cross-tenant access by changing a GUC, switching roles, using a pooled connection, invoking a SECURITY DEFINER function directly, or exploiting an owner/privilege misconfiguration.
- Pool rollback failures must not return a contaminated connection to another request.

### B. Database privilege and function boundaries

- Bootstrap, migration and runtime roles must remain distinct.
- Runtime identity must have no superuser/BYPASSRLS/CREATEROLE/CREATEDB privileges, unexpected membership, schema CREATE, protected table ownership, or direct security-table privileges.
- Exact-hash authentication must return only the intended minimal key metadata and never expose stored key hashes through general enumeration.
- SECURITY DEFINER functions must have verified owners, fixed search paths, narrow execute grants, safe argument validation, and no unintended PUBLIC/runtime grant.
- Default privileges must keep future tables, sequences and functions deny-by-default for runtime and PUBLIC.
- The system-maintenance path must require a valid, transaction-bound system assertion and must not be reachable by ordinary platform or workspace administrators.

### C. API authorization and delegation

- Generic memory `admin` must not imply key-management or audit capabilities.
- Workspace administrators must remain confined to their workspace/project and tenant.
- Organization administrators must remain within their organization.
- Platform administrators may have the explicitly granted global key-management capabilities, but must not thereby gain global audit access.
- Global audit operations must require both a system principal and the operation-specific audit scope.
- Cross-boundary key targets must not disclose existence through different endpoint responses from nonexistent targets.
- Delegation must not permit a caller to mint a stronger key, wildcard tenant authority, or a system principal.
- Every non-platform caller's own organization/project/tenant binding and every non-platform lifecycle target's stored organization/project/tenant binding must be concrete; legacy empty or `*` bindings must not be treated as an implicit wildcard or silently replaced with the caller's binding. Organization administrators may span projects/tenants only within their organization, while platform administrators retain the explicit global recovery path.

### D. API-key lifecycle durability

Review create, revoke, rotation preparation, rotation confirmation, recovery and expiry as one state machine.

- The key mutation, operation state and durable lifecycle audit evidence must be transactionally coherent.
- A failed audit insert must not result in an unaccounted mutation.
- Retries must be idempotent across connection loss, commit-acknowledgement loss and process restart.
- One-time credentials must not be stored in plaintext; recovery must be time-bounded, tenant-bound and unavailable after expiry.
- A client must be able to resolve an unknown response outcome using the same idempotency key/operation ID without generating a second credential or mutation.
- Concurrent duplicate requests, concurrent purge workers, expiry and confirmation races must not create conflicting terminal states.
- Verify failure injection at pre-mutation, post-mutation, audit insert, commit, response construction and restart boundaries for both SQLite and PostgreSQL.

### E. DPDP subject-scoped erasure and evidence

- Erasure must use an authenticated tenant plus subject attribution; caller-controlled tenant values must not broaden scope.
- The transaction must remove matching in-scope memory rows, plaintext projection/vector data on those rows, and configured built-in trace evidence.
- Post-checks must not report COMPLETED when any in-scope matching row/reference remains or cannot be attributed safely.
- Tombstones must block re-ingestion across single and bulk writer paths under the same transaction/locking boundary.
- Receipt signing, verification-key rotation, tombstone key stability, retry after restart and ambiguous commit handling must be reviewed.
- Review both SQLite application-enforced boundaries and PostgreSQL database-enforced triggers/functions/RLS.
- Verify that pseudonymous receipt/tombstone records are not described as erased by the same operation they prove.

## 4. Representative implementation and regression evidence

The following paths are a map for review, not a substitute for independently reproducing the claims.

| Security area | Source / tests to inspect |
|---|---|
| Auth scopes, list filtering, target authorization and rejection of legacy unbound key rows | `sdk/python/synapse_memory/api/fastapi_server.py`; `sdk/python/synapse_memory/core/auth.py`; `sdk/python/tests/test_authz_granular_scopes.py`; `sdk/python/tests/test_auth_multitenancy.py` |
| API-key transaction ledger and SQLite failure injection | `sdk/python/tests/test_key_operation_ledger.py` |
| Destructive memory/trace operation audit atomicity and failure rollback | `sdk/python/synapse_memory/api/fastapi_server.py`; `sdk/python/synapse_memory/core/auth.py`; `sdk/python/synapse_memory/core/sqlite_db.py`; `sdk/python/synapse_memory/core/pgvector_db.py`; `sdk/python/synapse_memory/core/run_trace_store.py`; `sdk/python/tests/test_transactional_destructive_audit.py`; `sdk/python/tests/test_subject_attribution_policy.py`; `sdk/python/tests/test_run_trace_store.py`; `sdk/python/tests/test_pgvector_integration.py` |
| Live PostgreSQL API-key, signed-context, RLS and cross-tenant tests | `sdk/python/tests/test_key_operation_postgres.py` |
| Runtime role plan, SQL grants, ownership and privilege verification | `scripts/provision_db_roles.py`; `sdk/python/tests/test_db_role_provisioning.py` |
| Subject erasure and receipt lifecycle | `sdk/python/synapse_memory/compliance/erasure_service.py`; `sdk/python/synapse_memory/compliance/erasure_receipt.py`; `sdk/python/tests/test_subject_erasure_service.py`; `test_subject_erasure_storage.py`; `test_subject_erasure_concurrency.py`; `test_subject_erasure_traces.py`; `test_erasure_receipt.py` |
| PostgreSQL migration definitions and function integrity checks | `sdk/python/synapse_memory/core/migrations_v13.py` through current schema migration; `sdk/python/synapse_memory/core/postgres_security.py`; relevant migration and startup tests |
| Backup/restore and erasure recovery drill | `sdk/python/synapse_memory/compliance/erasure_recovery.py`; `sdk/python/synapse_memory/core/migrations_v27.py`; `scripts/backup_restore_drill.py`; `sdk/python/tests/test_erasure_recovery.py`; `docs/backup-recovery.md` |
| Metrics, alerting and private scrape boundary | `sdk/python/synapse_memory/api/fastapi_server.py`; `deploy/observability/prometheus/prometheus.yml`; `deploy/observability/prometheus/alerts.yml`; Grafana dashboard JSON; `docs/ops-runbook.md` |
| Deployment secret injection and process topology | `deploy/docker-compose.yml`; `deploy/helm-chart/templates/deployment.yaml`; `deploy/helm-chart/templates/service.yaml`; Helm/Compose contract tests |
| Privacy scope and release gates | `docs/DPDP_ERASURE_COVERAGE.md`; `docs/privacy-data-flow-review.md`; `docs/release-checklist.md`; `SECURITY.md` |

The API-key recovery-key rotation review must verify that every replica has the complete ordered ring before the active key changes, that decryption selects only the persisted `secret_key_id`, and that fallback retirement is blocked until no retained envelope references the key ID and the purge backlog is drained. Mixed-version rollout and missing-fallback fail-closed regressions are included in the current candidate.

Representative regression names include:

- `test_runtime_role_auth_tables_require_signed_context_but_exact_hash_lookup_works`
- `test_signed_runtime_context_cannot_cross_org_keys_or_tenant_audit_operations`
- `test_legacy_admin_scope_cannot_access_privileged_routes`
- `test_workspace_admin_listing_is_project_and_tenant_scoped`
- `test_workspace_admin_cannot_revoke_or_rotate_keys_outside_project_tenant_boundary`
- `test_platform_admin_with_audit_scope_still_cannot_access_global_audit`
- `test_system_principal_with_explicit_audit_scopes_can_read_export_and_prune`
- `test_destructive_action_audit_uses_route_template_and_generic_resource`
- `test_memory_delete_and_action_audit_commit_in_one_sqlite_transaction`
- `test_memory_delete_rolls_back_when_transactional_action_audit_fails`
- `test_memory_retract_and_audit_commit_together_or_roll_back_together`
- `test_memory_clear_and_audit_commit_together_or_roll_back_together`
- `test_destructive_action_audit_shares_signed_tenant_transaction`
- `test_delete_run_audit_callback_failure_rolls_back_trace_deletion`
- `test_rotation_confirmation_audit_insert_failure_rolls_back_key_transition`
- `test_rotation_response_construction_failure_after_commit_recovers_after_restart`
- `test_concurrent_duplicate_create_commits_one_key_operation_and_audit`
- `test_concurrent_duplicate_revoke_commits_one_operation_and_audit`
- `test_completed_tombstone_replay_does_not_create_partial_receipt_on_commit_ack_loss`
- `test_concurrent_recovery_purge_workers_do_not_double_process_operations`

Please inspect current file/test contents and exact commit history; test names can be moved or changed.

## 5. DPDP and operational guarantee boundaries

The current erasure claim is limited to the configured SQLite/PostgreSQL memory store and the built-in agent-run trace store covered by the implementation and post-checks.

The candidate does **not** claim automatic erasure from:

- Database backups, snapshots, WAL/PITR archives, replicas or replication slots.
- External processors, analytics stores, client-side SDK copies, proxy logs or custom caches.
- Model weights or downstream model-training artifacts.
- Physical storage remnants or independently managed infrastructure copies.

Receipts and tombstones are retained pseudonymous records and are not currently covered by an automated retention/expiry workflow. A controller/operator must establish a reviewed lawful basis, duration, access policy and deletion/retirement process before production use.

The candidate now includes ordered content-encryption-key rotation tooling: the active key is first in the keyring, retained fallback keys support reads during migration, and bounded idempotent re-encryption is available through a dry-run-first CLI with an explicit reviewed active-key fingerprint. SQLite rotates memory content and embeddings; PostgreSQL rotates memory content. Automated SQLite restore/interruption coverage and PostgreSQL runtime-role interrupted-batch coverage exist. Review the code and tests independently before using it to retire a key. A real PostgreSQL backup/PITR restore, WAL/replica key-retention exercise, and external KMS/secret-manager validation remain operator-owned gates. Do not replace `SYNAPSE_ENCRYPTION_KEY` with a new value as a substitute for re-encryption.

The supplementary authentication audit path for ordinary authentication/security events can still have an in-process retry queue after a failed database commit. A process loss before a successful retry can lose a queued event. The destructive memory and trace actions use transaction-managed audit callbacks tied to the mutation connection; independently verify that this is true for every listed route and that a callback failure cannot leave a mutation committed. Review this narrower guarantee separately from general audit-buffer durability.

The Prometheus metrics endpoint is unauthenticated for scrape/probe integration and must remain on a private network. Metrics are process-local and reset on restart; every engine replica must be scraped. This repository's monitoring stack evaluates Prometheus rules but does not configure an Alertmanager receiver or notification channel.

## 6. Deployment and recovery review

Please verify on a disposable, sanitized environment:

- Fresh migrate-then-run PostgreSQL deployment with distinct bootstrap, migration and DML-only runtime credentials.
- Correct TLS/CA/hostname verification on remote PostgreSQL and Redis deployments.
- Explicitly assess the Compose database TLS exception: `deploy/docker-compose.yml` sets `NODE_ENV=production` and defaults `SYNAPSE_REQUIRE_DB_TLS` to `false` for the bundled `postgres-pgvector` service. The current guard parses DSNs under this opt-out and permits only the bundled `postgres-pgvector` service name or explicit loopback hosts (`localhost`, `127.0.0.1`, `::1`), rejecting DSN `hostaddr`/`service` fields and `PGHOSTADDR`/`PGSERVICE` environment overrides; external/shared PostgreSQL must use `SYNAPSE_REQUIRE_DB_TLS=true` and `sslmode=verify-full`. Independently verify that DNS and network routing keep the service name on the isolated Compose bridge, that loopback is genuinely local in each production runtime, and that no deployment profile can route these names externally. This is a maintainer hardening change, not independent assurance or proof of current network isolation.
- Explicitly assess the Compose Redis TLS exception: `deploy/docker-compose.yml` sets `NODE_ENV=production` and defaults `SYNAPSE_REQUIRE_REDIS_TLS` to `false` for the bundled `redis-state` service. The guard now permits this plaintext exception only for the exact `redis-state` hostname or loopback (`localhost`, `127.0.0.1`, `::1`), and rejects remote Redis hostnames; remote/shared Redis must use `SYNAPSE_REQUIRE_REDIS_TLS=true` and `rediss://` with certificate and hostname verification. Independently verify that DNS and network routing keep the service name on the isolated Compose bridge and that loopback is local in the deployed runtime. This is a maintainer hardening change, not independent assurance or proof of current network isolation.
- All replicas receive the same required HMAC/reference/tombstone/signing/recovery secrets and the intended key IDs.
- Runtime startup refuses unsafe schema/role/trigger/function drift.
- A pre-erasure backup is restored in isolation with the exact corresponding content-encryption, subject-reference, stable tombstone, receipt-verification, tenant-context and independent recovery-bundle keys.
- The signed recovery bundle is replayed for every tenant before writes are re-enabled; the replay removes resurrected rows and built-in trace evidence, restores receipt-chain/tombstone/key-binding state, and preserves unrelated tenant/subject data.
- Legacy tombstones migrated with an empty `subject_refs_json` are rejected by automated export/replay until their historical subject-reference scope is established through a separately reviewed recovery plan.
- The recovery API does not fence writers itself; the operator/orchestrator must keep API writers, workers, scheduled jobs and external ingestion paths stopped until all tenant replays and independent post-checks succeed.
- Recovery purge operates only under signed system context and is bounded, observable and retry-safe.
- Engine port 8008 and unauthenticated metrics routes remain inaccessible from the public network.
- Incident procedures preserve evidence, isolate compromised replicas and coordinate API-key/HMAC-key rotation without introducing tenant-context split-brain.

Do not use production personal data in review drills.

## 7. Release blockers that must not be waived implicitly

- Independent human security review and disposition of findings.
- Privacy/legal review of controller/processor responsibilities, lawful basis, pseudonymous references, receipt/tombstone retention and the exact erasure claim.
- Approved policy and implementation for receipt/tombstone retention and expiry.
- Exact-head validation and independent review of the content-encryption-key rotation/inventory tooling, plus a witnessed PostgreSQL operator backup/PITR restore drill and explicit backup/WAL key-retention policy.
- Exact-head validation and independent review of signed pre-erasure restore replay, including least-privilege PostgreSQL replay and externally enforced writer fencing.
- Qualified licensing review for optional dependencies and any artifact distribution scope that is not covered by the standard SDK/image inventory.
- Exact-head required CI and deployment validation after every security-related change.
- Explicit maintainer approval before merge/tag/publication.

## 8. Programme status ledger

The current implementation and release-gate status for all ten hardening
workstreams is tracked in [SECURITY_HARDENING_STATUS.md](SECURITY_HARDENING_STATUS.md).
Use it as an index only; verify the current source and exact candidate commit.

## 9. Reviewer report template

Please attach a report containing:

- Reviewer name/organization and relevant independence/conflict statement.
- Date, commit SHA, schema version and deployment profile reviewed.
- Scope and methodology (source review, static analysis, test review, live PostgreSQL testing, penetration testing, restore drills).
- Findings table: ID, severity, affected component, preconditions, impact, evidence/reproduction, remediation, retest result.
- Areas not tested and why.
- Residual risks and deployment restrictions.
- Final recommendation: reject / remediation required / approve for merge only / approve for a named production profile.

| Sign-off | Reviewer | Date | Decision | Evidence/report |
|---|---|---|---|---|
| Security | Pending | Pending | Pending | Pending |
| Privacy / legal | Pending | Pending | Pending | Pending |
| Operations / recovery | Pending | Pending | Pending | Pending |
| Licensing | Pending | Pending | Pending | Pending |

**Current state:** all sign-off rows are intentionally pending. Maintainer-authored tests and CI do not satisfy independent review. Keep PR #155 in draft and do not merge, tag or publish until the required approvals and release gates are explicitly completed.


## 10. Current candidate verification snapshot

Source/test head independently reproducible by the reviewer: `92dc441f19a5ca6244def8ae81bb7461fa3e5773`.

All three required workflows completed successfully on that exact head:

- Synapse CI/CD Matrix Pipeline — [run 52987528870](https://github.com/721189/Synapse-Memory/actions/runs/52987528870): success; all executed jobs passed.
- License and SDK Distribution Check — [run 52987528873](https://github.com/721189/Synapse-Memory/actions/runs/52987528873): success; dependency inventory and SDK distribution jobs passed.
- MCP Registry metadata validation — [run 52987528853](https://github.com/721189/Synapse-Memory/actions/runs/52987528853): success.

Exact test summaries:
- Python 3.10: `912 passed, 132 skipped, 130 subtests passed`.
- Python 3.11: `929 passed, 131 skipped, 130 subtests passed`.
- Python 3.12: `929 passed, 131 skipped, 130 subtests passed`.
- PostgreSQL integration: `131 passed, 1 skipped, 31 subtests passed`.

Python lint/type/security checks on all supported CI versions passed. Node 20/22 builds, Docker validation and image scans, standard and split-image Compose smoke, Helm, production startup guard, secret scan, deterministic fault injection, SDK wheel/erasure/rotation CLI smoke, version consistency and Prometheus rule validation passed. The measured retrieval benchmark and semantic retrieval/packing evaluation jobs were skipped by PR workflow policy and are not counted as passes.

The exact-head regression set now includes:
- Production PostgreSQL and Redis plaintext-opt-out boundaries, including DSN/environment routing overrides.
- Concrete organization/project/tenant binding requirements for non-platform principals and API-key lifecycle targets.
- Versioned API-key recovery-key rotation: exact stored-key-ID decrypt selection, active-first encryption, old-envelope retry under retained fallback versions, malformed-ring rejection, and fail-closed behavior when a still-required fallback is removed. The SQLite and live PostgreSQL runtime-role recovery-key ring tests passed on this head.
- Helm and Compose secret wiring for the versioned key ring.

Final PR-head follow-up: the branch later advanced to `7d951d2e1764410865e9c4082380bfd7027738b9` with only `deploy/.env.example` and operational/review/licensing documentation changes. All three required workflows passed on that exact final head: [matrix run 52989263115](https://github.com/721189/Synapse-Memory/actions/runs/52989263115), [license/SDK run 52989263128](https://github.com/721189/Synapse-Memory/actions/runs/52989263128), and [MCP run 52989263154](https://github.com/721189/Synapse-Memory/actions/runs/52989263154). The source/test code remains the exact tested `92dc441` candidate; the final-head inventory is [artifact 18338938249](https://github.com/721189/Synapse-Memory/actions/runs/52989263128/artifacts/18338938249), SHA-256 `e16f69cc87793f1b080289d723590280febd642103af67ac8a65ad607cecc7a8`.

The exact-head dependency inventory is [artifact 18337844373](https://github.com/721189/Synapse-Memory/actions/runs/52987528873/artifacts/18337844373), SHA-256 `4cc0ff29742dd4475bd459e2ead8c999967f18132b323032e3f5291278235bc3`. It contains 23 base Python records, 154 all-extras Python records and 185 Node records (184 third-party plus the private first-party gateway workspace). The base Python inventory has no unknown/proprietary-labelled distributions. The all-extras inventory reports 15 NVIDIA-associated proprietary-labelled distributions and `cuda-toolkit==13.2.2` as `UNKNOWN`; optional GPU/local-model redistribution remains on hold pending qualified component-level review. See `docs/licensing.md` for the exact package triage.

These are maintainer CI results and do not satisfy independent review. The reviewer must record the actual commit reviewed and reproduce the relevant tests/source analysis independently. Reviewer sign-offs remain pending; keep PR #155 in draft and do not merge, tag or publish until the independent security, privacy/legal, operations/recovery, licensing and maintainer approval gates are explicitly resolved.


## 11. Content-encryption rotation and read-only inventory review

The candidate now includes ordered-key re-encryption for SQLite content and
embeddings and PostgreSQL content, with bounded batches, dry-run default,
explicit active-key fingerprint confirmation for apply, and resumable
idempotent batches. A SQLite backup/restore drill covers pre-rotation restore,
interrupted batch resume, post-rotation restore with the new key alone, and
failure when the retired key is absent. PostgreSQL integration covers an
interrupted batch and resume under the runtime role. A real PostgreSQL
backup/PITR restore and key-retention exercise still requires an operator-owned
disposable environment.

The read-only `synapse-memory-inventory-encryption` CLI is intended to precede
legacy-data remediation. It reports active/fallback-key decryptability,
unreadable-or-ambiguous values, missing/non-text values, and plaintext search
projection counts. It does not label unreadable values as plaintext and does
not update rows. PostgreSQL scope is one tenant under signed RLS and the
least-privilege runtime role. SQLite uses a consistent read snapshot.

Please review:
- Whether inventory queries preserve the same tenant and privilege boundary
  as ordinary runtime reads.
- Whether any historical row formats or migration versions are omitted.
- Whether content/embedding values have representations outside the inventory
  (including vector columns, content_plain, tsvector/search derivatives,
  caches, WAL/PITR and replicas).
- Whether rotation's backup, key-retention, crash-recovery and rollback
  assumptions hold for the named deployment topology.
- Whether unreadable/ambiguous data can be safely triaged without converting
  corrupted ciphertext or missing-key ciphertext into plaintext.

The historical v4 `gAAAAA` prefix heuristic is not a trustworthy classifier.
Do not approve automated cleanup based on that prefix, projection equality, or
a failed decrypt alone. Require a backed-up, tenant-scoped, evidence-preserving
reconciliation procedure and explicit customer/data-owner authorization before
any destructive transformation.

These are maintainer-implemented controls, not independent findings closure.
Record the exact reviewed head and repeat the tests on that head. All reviewer
sign-offs remain pending.

## 12. Current recovery and operations changes for reviewer attention (2026-12-31)

The current candidate moves the schema to v27. Migration v27 adds `subject_refs_json` to `subject_erasure_tombstones`; normal erasure writes the complete set of configured subject-reference versions in the same transaction as the signed receipt and tombstone. The migration gives existing rows an empty default and does not fabricate historical references.

`ErasureRecoveryService` exports a tenant-scoped recovery bundle authenticated by a dedicated HMAC-SHA256 key (minimum 32 bytes). The bundle includes the receipt chain/head, tombstones and their reference sets, and immutable subject-reference-key fingerprints/bindings. Export verifies receipt signatures and tenant binding. Replay verifies the bundle MAC, receipt signatures/chain, tenant binding, target-chain prefix, key bindings and tombstone/receipt relationships; it scrubs restored memory, lineage and built-in trace evidence before restoring receipt/tombstone state in one tenant-scoped transaction. PostgreSQL replay uses the ordinary signed tenant context and runtime role; it does not request RLS bypass.

Reviewer-specific questions:

- Verify HMAC bundle key separation, lifecycle, backup access, key loss, bundle authenticity, confidentiality at rest and replay rollback behavior. HMAC authenticates but does **not** encrypt the bundle.
- Verify that every completed tombstone is bound to the complete reference scope and exact tombstone ID by the signed v5 receipt, and that missing, substituted or extra tombstones cannot be re-exported or replayed even with a valid newly generated bundle HMAC.
- Verify receipt-chain prefix handling, duplicate/branch/cycle rejection, idempotency, stale bundle refusal, conflict detection, multi-tenant isolation, lock ordering and replay under concurrent writers (the operator is expected to keep writers fenced).
- Verify every relevant trace/lineage table and attribution path is covered by the scrub and post-check, including records with incomplete or inconsistent subject attribution.
- Verify PostgreSQL replay with the least-privilege runtime role, transaction-bound subject-delete authorization and trace scrub function. The current disposable integration drill is engineering evidence, not a witnessed production backup/PITR exercise.
- Verify the migration/restore compatibility sequence and the treatment of pre-v27 tombstones. Automated replay deliberately rejects empty historical reference sets; assess whether a separate migration/forensic reconstruction is justified and safe for any existing tenant.
- Verify that the external operator fence covers API requests, background workers, scheduled tasks, batch writers, webhooks and all external ingestion paths before the database is made writable.

The automated SQLite and disposable PostgreSQL drills now take a database backup before erasure, export the signed recovery bundle after source erasure, restore the earlier backup and replay the bundle. The PostgreSQL path is intended to execute replay through the configured least-privilege runtime role. The exact-head CI for source/test head `92dc441` is recorded in Section 10. Reviewers must still reproduce the relevant tests and source checks for the commit they actually review; maintainer CI is not independent assurance.

Operational alert rules now include engine scrape unavailability, sustained 5xx rate and database-pool saturation in addition to erasure, audit, API-key lifecycle and purge alerts. Prometheus/Grafana still do not configure a notification receiver in the bundled stack; reviewers should assess the externally managed Alertmanager/notification route and the ability to monitor Prometheus itself.

The current Node lockfile metadata has 277 package entries with populated license expressions. The separate Python all-extras dependency inventory is generated by CI. Historical inventories identified proprietary/unknown NVIDIA CUDA components in the optional local-model/GPU dependency graph; do not approve redistribution of those images until component-level license/EULA, source URL and notice obligations are resolved.

**Current candidate state remains draft and unapproved.** These changes do not satisfy independent security, controller/privacy, operations, licensing or maintainer sign-off.


## 13. Alert delivery and independent observability review (2026-12-31)

The candidate includes an optional Alertmanager overlay. The default Prometheus/Grafana stack evaluates and displays the fixed-cardinality rules but does not deliver notifications. The overlay adds a private-network Alertmanager service, replaces the Prometheus configuration with one targeting the Alertmanager service name, and requires an operator-supplied private config file. The committed sample uses a reserved `.invalid` URL and is for syntax validation only; it is not a live destination.

Please review:
- Confirm that the real operator-supplied webhook/receiver supports the Alertmanager generic webhook payload or is backed by a correctly configured adapter.
- Verify TLS validation, receiver authentication, secret-file permissions, Docker mount path, config reload/restart behavior, failure retries, resolved notifications and escalation policy.
- Verify the Alertmanager API/UI and management port are not publicly exposed; only the loopback host binding should be used unless a separately authenticated ingress is approved.
- Verify Prometheus is configured with the Alertmanager target only when the overlay is active and that an unavailable Alertmanager is visible as an alert-delivery failure.
- Verify Prometheus and Alertmanager themselves are monitored from a genuinely independent system; they cannot reliably alert on their own outage.
- Witness an approved synthetic firing alert and its resolved notification at the real receiver. A successful `promtool`, `amtool` or Compose syntax check is configuration evidence only; it does not prove delivery.
- Keep receiver endpoints and credentials out of the repository, CI logs, PR comments and ordinary support bundles.

Exact maintainer validation for this follow-up is recorded in `docs/SECURITY_HARDENING_STATUS.md` for PR head `c937d2cac0b55ec4c1e48eaf3cea26cf3395b49c`. These changes do not satisfy independent operational review or witnessed production notification delivery.
