# Security Hardening Programme — Status Ledger

**Snapshot date:** 2026-12-30  
**Candidate:** Synapse Memory 1.5.3 integration, PR #155  
**Current disposition:** Draft / not approved for production or release

This ledger tracks implementation evidence separately from independent assurance and operational approval. A green workflow means the tested commit passed that workflow; it does not prove every deployment, legal duty or attack path is safe.

## Workstream status

| # | Workstream | Candidate implementation/evidence | Remaining gate |
|---:|---|---|---|
| 1 | Tenant isolation | Tenant-scoped storage, tenant/workspace key visibility checks, cross-tenant PostgreSQL regressions, post-delete tenant-bound evidence. | Independent cross-tenant review, including pool reuse, direct SQL and concurrent writes. |
| 2 | Signed RLS context | Transaction-bound HMAC assertion bound to tenant, database, session login, backend PID and transaction ID; raw GUC values are not authorization; fail-closed behavior and replay tests. | Independent cryptographic and PostgreSQL policy/function review; secret rotation remains coordinated maintenance. |
| 3 | Database privilege boundaries | Distinct bootstrap/migration/runtime roles, runtime direct auth-table access revoked, exact-hash lookup function, function owner/ACL/search-path checks, no unexpected memberships, default-deny grants. | Independent privilege/role-escalation review and deployment verification against each customer database. |
| 4 | DPDP subject erasure | Tenant/subject-bound tombstones, transactional in-scope memory and built-in trace cleanup, post-checks, signed receipts, offline verifier, concurrency/replay and recovery-drill tests. | Approve retention basis/duration; external processor, backup/WAL/PITR, replicas, logs, model weights and physical media remain outside the current guarantee. |
| 5 | API authorization and delegation | Explicit key-management and audit scopes, workspace/project/tenant visibility, organization and platform-admin separation, system-only global audit, not-found equivalence tests, and positive cross-organization platform-admin revoke plus real two-phase rotation/confirmation API regressions. Both new route-level tests passed on source/test head `8610c346e53480a68383fe8ebe66013884afad2b` under Python 3.10/3.11/3.12. | Independent authorization review of role delegation, target lookup, global key-management scope and system-only audit. |
| 6 | Durable API-key lifecycle evidence | Transactional operation ledger and audit writes, encrypted expiring one-time-secret recovery, idempotent replay, concurrent duplicate create/revoke, failure injection and restart recovery in SQLite/PostgreSQL. The exact source/test head `8610c346e53480a68383fe8ebe66013884afad2b` passed the full required CI, Python matrix and PostgreSQL integration suite. | Independent state-machine/crash-boundary review; reconcile any reviewer findings. |
| 7 | Concurrency, crash recovery and failure injection | Concurrent create/revoke/rotation/purge, expiry/confirmation races, commit-acknowledgement loss, restart/replay and rollback regressions; PostgreSQL migration serialization. | Independent review of untested interleavings and real deployment/pool failure behavior. |
| 8 | Migration integrity and fail-closed startup | Transaction-scoped migration advisory lock, ledger recheck after serialization, canonical function-body/owner/search-path/ACL integrity checks, schema/role/trigger verification at startup. | Independent review of migration upgrade/rollback and restore compatibility across supported schema versions. |
| 9 | Operations, deployment and recovery | Recovery-key injection in engine only, DB/Redis TLS controls, dry-run-first content-key re-encryption, backup/restore drills, private metrics scrape topology, fixed-cardinality security metrics, Grafana panels and Prometheus alert rules. | Independent review and witnessed PostgreSQL backup/PITR/key-retention rehearsal remain; receipt/tombstone retention policy is unapproved; Alertmanager/notification receivers are not configured. |
| 10 | Independent review and release approval | External review packet and this status ledger prepared; PR #155 records exact-head CI/test evidence and explicit exclusions. | Independent security, privacy/legal, operations and licensing sign-offs are **not obtained**. PR must remain draft and unmerged. |

## Latest exact-head verification (2026-12-30)

The source and test candidate at `8610c346e53480a68383fe8ebe66013884afad2b` completed all three required workflows:

- Synapse CI/CD Matrix Pipeline — run [52809617964](https://github.com/721189/Synapse-Memory/actions/runs/52809617964): **success**.
- License and SDK Distribution Check — run [52809617825](https://github.com/721189/Synapse-Memory/actions/runs/52809617825): **success**. SDK wheel and sdist Apache-2.0 metadata checks passed; the resolved dependency-license inventory was uploaded as artifact **18265451748** (SHA-256 `398a064f9e7bb3b8dcbf2868102262334f0e070013d5575b3e38ce4e012c52d9`).
- MCP Registry metadata validation — run [52809617851](https://github.com/721189/Synapse-Memory/actions/runs/52809617851): **success**.

Test evidence on that exact source/test head:

- Python 3.10: **823 passed, 124 skipped, 90 subtests passed**.
- Python 3.11: **840 passed, 123 skipped, 90 subtests passed**.
- Python 3.12: **840 passed, 123 skipped, 90 subtests passed**.
- PostgreSQL integration: **123 passed, 1 skipped, 31 subtests passed**.
- Both platform-admin cross-organization HTTP regressions passed on all three Python versions. Rotation exercises the actual durable prepare/confirm flow and verifies old-key revocation only after replacement proof of possession.
- Python lint/type checks, Node 20/22, Docker builds and scans, Compose deployment/split-image smoke, Helm, production startup guard, secret scan, deterministic reliability fault injection, wheel/erasure CLI smoke, version/docs validation, PostgreSQL backup/restore drill, and Prometheus config/rules validation passed.
- The measured retrieval benchmark and semantic retrieval/packing evaluation jobs were **skipped by workflow policy** and are not counted as passes.

This evidence applies to the source/test head above. The current PR head after this ledger-only documentation update must receive fresh exact-head CI before the PR is described as fully green. These results remain engineering evidence, not independent security assurance, legal advice or DPDP compliance certification.

## Required evidence before changing status

For every workstream, retain:

- The exact commit SHA reviewed.
- Test/workflow run IDs for that SHA, not a previous head.
- Reproduction or verification steps, including environment and role used.
- Any skipped jobs/tests, explicitly labelled as skipped rather than passed.
- Residual assumptions, exclusions and operational dependencies.
- Reviewer findings, remediation commits and retest evidence.

## Release blockers

1. **Independent security review:** signed tenant RLS, runtime-role privileges, SECURITY DEFINER owners/ACLs, auth scopes, API-key transaction state machine, erasure/replay and restore behavior must be reviewed by someone independent of the implementation.
2. **Privacy/legal review:** approve controller/processor responsibilities, lawful basis and retention for pseudonymous receipts/tombstones; verify claims against the coverage matrix.
3. **Content encryption key rotation:** the 1.5.3 candidate now contains ordered multi-key decryption, bounded batch re-encryption for SQLite/PostgreSQL, and a dry-run-first CLI. It is not assurance-complete: exact-head CI, a disposable backup/restore rotation drill, operational review and explicit backup/WAL key-retention handling are still required. Do not use it for production key retirement until those gates pass.
4. **Receipt/tombstone retention:** no automatic retention/expiry workflow exists. Do not introduce destructive cleanup until an approved policy defines duration, legal holds, verification requirements and key-retirement dependencies.
5. **Erasure exclusions:** backups, snapshots, WAL/PITR archives, replicas, external processors, logs, external caches and model weights require independent controls/adapters.
6. **Alert delivery:** Prometheus evaluates rules and Grafana displays signals, but no Alertmanager receiver/email/chat/paging route is configured here.
7. **Licensing:** optional dependency/artifact scopes requiring manual or qualified review must be resolved before their redistribution.
8. **Release approval:** no merge, tag, PyPI publication or MCP publication without explicit approval after the above gates are cleared.

## Decision rule

A workstream may be marked **implementation complete** only when its acceptance criteria are mapped to source and reproducible tests on the exact candidate head. It may be marked **assurance complete** only after the independent reviewer signs the relevant scope. It may be marked **release cleared** only after required privacy, operations, licensing and maintainer approvals are recorded.

Current programme state: implementation is materially advanced, but independent assurance and the listed operational gates remain open.


## Production content-encryption-key resolution finding

The internal source review of PR #155 head `fa954597925a5cb60c3196b959bf5fcbf2f4a5ef` confirmed that the key manager did not enforce its documented production rule: when configured key sources were absent or treated as empty, it could read or generate the development-local `SYNAPSE_KEY_FILE` (default `.synapse_key`) even when the API had detected `NODE_ENV=production`. A blank mounted secret could therefore reach the local fallback. In a replicated deployment, local filesystems need not contain the same key.

The remediation in the follow-up candidate makes `NODE_ENV=production` fail closed unless an explicit environment key, secret file, or configured KMS provider supplies the encryption key. An explicitly configured but unreadable/empty secret file now raises instead of falling through. Local keyfile loading and automatic generation remain development-only. The development path also refuses unreadable/empty existing keyfiles and fails if it cannot persist a generated key rather than returning an ephemeral key.

**Verification status: implementation and automated validation passed on the exact source/test commit `3a6aebf48f547b66fe2cde8e5e0d133321478d61`.** All five regression tests passed on Python 3.10, 3.11 and 3.12. The exact-head Synapse CI/CD Matrix Pipeline passed (run [52820254580](https://github.com/721189/Synapse-Memory/actions/runs/52820254580)); the License and SDK Distribution Check passed (run [52820254651](https://github.com/721189/Synapse-Memory/actions/runs/52820254651)); and MCP Registry metadata validation passed (run [52820254613](https://github.com/721189/Synapse-Memory/actions/runs/52820254613)). PostgreSQL integration, standard and split-image Compose smoke, Docker image scans, Helm validation, startup guard, secret scan, wheel/erasure CLI smoke, SDK metadata and dependency-license inventory passed. Python results: 3.10 `828 passed, 124 skipped`; 3.11 `845 passed, 123 skipped`; 3.12 `845 passed, 123 skipped`. The measured retrieval benchmark and semantic retrieval/packing evaluation jobs were skipped by workflow policy and are not counted as passes.

This closes the specific implementation finding for this candidate; it does **not** establish independent security assurance, external KMS correctness, or consistency of operator-supplied keys across replicas. The configured key source and key material lifecycle still require deployment validation and independent review.


## Internal security review — migration identity and public readiness (2026-12-31)

### PostgreSQL migration identity boundary

The internal review found that the role-provisioning preflight verified `current_user` and role attributes but did not verify the authenticated `session_user`. The SDK schema initializer also lacked an independent direct-login guard before its initial DDL. This allowed a privileged login using PostgreSQL role-startup settings to appear as the configured migration role during the preflight.

The candidate now:
- Requires both `session_user` and `current_user` to equal the configured migration role in the provisioning preflight.
- Rechecks both identities inside the SDK schema initializer before DDL whenever production/fail-closed mode is active.
- Rejects superuser, BYPASSRLS, CREATEROLE, CREATEDB, INHERIT, REPLICATION, and unexpected role memberships.
- Preserves fail-closed behavior in both the general initializer and migration exception paths.
- Adds regressions for privileged-login impersonation in the provisioning preflight and production schema initializer; both pass on Python 3.10, 3.11 and 3.12.

### Public gateway readiness minimization

The anonymous gateway `/api/ready` previously proxied the engine's `/health` payload, exposing aggregate indexed-memory count and internal backend/security details. It now calls the bounded engine `/readiness` probe and returns only `status`, `service`, and `python_engine`. Anonymous engine-probe exemptions are exact-path checks for `/health` and `/readiness`, not broad prefixes. Three Node regression tests verify response minimization, error sanitization, and exact-path anonymous probe handling. The gateway image explicitly copies the new readiness helper.

### Exact-head verification

Source head: `a2aed6c9fe16be8ff6c2760a02cac3b983112ecd`.

All three required workflows passed:
- Synapse CI/CD Matrix Pipeline — [run 52823778371](https://github.com/721189/Synapse-Memory/actions/runs/52823778371): success.
- License and SDK Distribution Check — [run 52823778191](https://github.com/721189/Synapse-Memory/actions/runs/52823778191): success.
- MCP Registry metadata validation — [run 52823778433](https://github.com/721189/Synapse-Memory/actions/runs/52823778433): success.

Test evidence:
- Python 3.10: `830 passed, 124 skipped, 90 subtests passed`.
- Python 3.11: `847 passed, 123 skipped, 90 subtests passed`.
- Python 3.12: `847 passed, 123 skipped, 90 subtests passed`.
- PostgreSQL integration: `123 passed, 1 skipped, 31 subtests passed`.
- Node 20 and Node 22: the three new readiness security tests, TypeScript lint, and production bundle build passed.
- Docker builds and scans, standard Compose deployment smoke, split engine/gateway Compose validation and image scans, Helm validation, production startup guard, secret scan, reliability fault injection, version checks, wheel/erasure CLI smoke, SDK Apache-2.0 metadata, and resolved dependency-license inventory passed.
- The measured retrieval benchmark and semantic retrieval/packing evaluation jobs were skipped by release-PR workflow policy; they are not counted as passes.

## Transactional destructive-action audit

The destructive API operations now write their supplementary action-audit event through the same storage connection and transaction as the mutation:

- Ordinary memory row deletion (MEMORY_ROW_DELETE).
- Memory retraction (MEMORY_RETRACT).
- Tenant memory clear (MEMORIES_CLEAR) and the legacy compatibility clear (LEGACY_TENANT_MEMORY_CLEAR).
- Built-in agent-run trace deletion (AGENT_RUN_DELETE), preserving the existing tenant-scoped PostgreSQL SECURITY DEFINER delete function.

The API callback verifies that the audit manager and storage backend are configured for the same physical SQLite file or PostgreSQL DSN. SQLite in-memory mode and mismatched database configurations fail closed. The callback passes the storage connection into transaction-managed audit persistence; it does not commit independently and it does not queue a failed action event for later replay. Any audit insert error aborts the storage transaction, so the mutation is rolled back. PostgreSQL continues to apply the existing signed memory-tenant context and signed auth-audit context in the same database transaction; runtime-role integration covers this coexistence without widening table privileges.

Audit evidence stores fixed resource categories and FastAPI route templates rather than concrete memory/run IDs or request URLs. This avoids identifier leakage and respects the 64-character audit outcome column even when identifiers are 128 characters.

This is per-request atomicity for the currently co-located store and audit database. It is not a generalized outbox for separate databases and does not add an operation-ID replay ledger to these routes. The data mutations are repeat-safe, but a repeated request may generate a separate audit record. If the memory store and audit store are separated in a future architecture, a durable outbox/operation ledger with reconciliation and explicit unknown outcomes is required.

Regression coverage includes successful delete/retract/clear audit commits, callback-failure rollback for each mutation, 128-character memory identifiers, route-template/resource minimization, PostgreSQL runtime-role audit insertion and rollback, and trace-deletion rollback. This is implementation/CI evidence, not independent assurance. Recheck the exact PR head and CI results when the independent review begins.

### Remaining gates (unchanged)

These internal fixes and automated checks are not independent human security assurance. The tenant/RLS, database privilege, authorization, API-key lifecycle and erasure boundaries still require review by a qualified reviewer who did not implement the system. The supplementary authentication-audit retry buffer for ordinary authentication/security events remains process-local and can lose a failed event if the process exits before retry. The five destructive action paths documented above now write their action evidence inside the domain mutation transaction; this narrower guarantee does not make the general authentication-audit buffer durable. Content-encryption-key rotation is now implemented with dry-run-first SQLite/PostgreSQL batch tooling and a backup/restore drill; exact-head validation, legacy-data reconciliation, PostgreSQL operator restore evidence and independent review remain open. Receipt/tombstone retention policy, backup/WAL/PITR and external-processor deletion boundaries, operational recovery proof, privacy/legal review, Alertmanager routing and final maintainer approval also remain open.

PR #155 remains open and draft. No merge, tag, SDK 1.5.3 publication or MCP publication is authorized by this verification.


### Exact-head verification — 2026-12-31

Source/test head: `03f399711adc5087d39fc7d5f303627bca5e4595`.

All required checks on this exact head completed with **21 successes, 2 policy skips, and 0 failures**. The measured retrieval benchmark and semantic retrieval/packing evaluation were skipped and are not counted as passes.

Test evidence:
- Python 3.10: `841 passed, 125 skipped, 90 subtests passed`.
- Python 3.11: `858 passed, 124 skipped, 90 subtests passed`.
- Python 3.12: `858 passed, 124 skipped, 90 subtests passed`.
- PostgreSQL integration: `124 passed, 1 skipped, 31 subtests passed`.

All three Python lint/type-check jobs passed. Node 20/22, standard Compose smoke, split-image Compose smoke and both image scans, Docker validation, Helm, production startup guard, secret scan, reliability fault injection, version consistency, SDK wheel/erasure CLI smoke, SDK Apache-2.0 metadata, official MCP publisher validation, and the resolved dependency-license inventory passed.

Workflow evidence:
- Synapse CI/CD Matrix Pipeline — [run 52833105584](https://github.com/721189/Synapse-Memory/actions/runs/52833105584): success.
- License and SDK Distribution Check — [run 52833105577](https://github.com/721189/Synapse-Memory/actions/runs/52833105577): success.
- MCP Registry metadata validation — [run 52833105576](https://github.com/721189/Synapse-Memory/actions/runs/52833105576): success.

The resolved dependency-license inventory is [artifact 18273884031](https://github.com/721189/Synapse-Memory/actions/runs/52833105577/artifacts/18273884031), SHA-256 `3717fac1c3b93164f159f113cf7281bd8060d4d98234087a0a03b3e35bc25bc8`.

This establishes automated engineering validation for the exact source/test candidate only. It does not satisfy independent human security review, privacy/legal review, operations/recovery acceptance, licensing sign-off, or maintainer release approval. Any subsequent source/test change requires fresh exact-head verification.


## Encryption inventory and legacy-data reconciliation update

The candidate adds a read-only operator inventory for SQLite and PostgreSQL.
It classifies content/embedding fields as active-key, fallback-key,
unreadable-or-ambiguous, missing or non-text. It never calls unreadable values
plaintext and never mutates rows. PostgreSQL inventory is restricted to one
tenant under the runtime role and signed tenant context. SQLite inventory uses
a read snapshot and explicitly closes file-backed handles.

The report also counts non-empty `content_plain` projections and reports
whether each projection equals or differs from the stored content. These are
reconciliation signals only, not proof of legacy plaintext or corruption.
The historical v4 migration's `gAAAAA` prefix heuristic remains in already
deployed migration history; it must not be reused as a classifier or as
authorization for destructive repair. No automatic rewrite of ambiguous rows
is permitted.

The inventory CLI refuses to generate a development key and refuses to
create a missing SQLite database. PostgreSQL requires one explicit tenant and
the least-privilege runtime DSN. It does not inventory PostgreSQL vector
embeddings, backups, WAL/PITR archives, replicas, external caches or processors;
those remain separate assurance and retention boundaries.

Latest inventory implementation commits are recorded in PR #155. The
source/test candidate has changed since the previous exact-head snapshot above.
Do not reuse that older CI result as evidence for the current candidate. Fresh
exact-head CI is required before calling this work validated.

## Current recovery, monitoring and licensing gate update — 2026-12-31

**Latest fully validated source/test head:** `5f8dd2963f216655340119c7040cb5037a0f9d99`. PR #155 remains open and draft.

### Restore-time erasure replay

- Schema v27 stores the complete historical subject-reference set on each new tombstone. Existing rows receive an empty value; the system does not fabricate historical references.
- New completed erasure receipts use signed receipt schema v5, which binds a canonical SHA-256 digest of the complete subject-reference set and the exact tombstone reference. Recovery recomputes the digest, checks the signed tombstone identifier, and requires a one-to-one match between completed receipts and tombstone rows. Missing, substituted or extra tombstones are rejected even when a newly generated recovery-bundle HMAC is valid. The separate recovery-bundle HMAC is not treated as proof of the original erasure scope.
- Signed tenant recovery bundles include the receipt chain/head, tombstones, subject-reference scope and immutable key bindings. Replay validates bundle MAC, receipt signatures/chain, tenant binding, chain-prefix consistency, key fingerprints and receipt-to-tombstone scope before transactional cleanup.
- Replay scrubs resurrected memory rows, lineage references and built-in agent-run evidence before restoring the receipt/tombstone ledger. SQLite and disposable PostgreSQL pre-erasure restore drills both passed on the exact source/test head. The PostgreSQL drill restored a pre-erasure dump and replayed through the configured least-privilege runtime role; it reported `pre_erasure_replay=valid receipt_signature=valid reingestion=blocked`.
- Replay preserves unrelated subject/tenant data and is tested for idempotent retries. The API does not stop external writers: operators must keep API writers, workers, scheduled jobs and all external ingestion fenced until every tenant's bundle has replayed and post-checks pass.
- Pre-v27 tombstones with empty `subject_refs_json` remain unexportable/unreplayable automatically. They need a separately reviewed recovery plan. The automated path must not guess missing reference versions.

### Exact-head automated evidence

On source/test head `5f8dd2963f216655340119c7040cb5037a0f9d99`, all three required workflows succeeded:

- Synapse CI/CD Matrix Pipeline — [run 52969613715](https://github.com/721189/Synapse-Memory/actions/runs/52969613715): **success**.
- License and SDK Distribution Check — [run 52969613712](https://github.com/721189/Synapse-Memory/actions/runs/52969613712): **success**.
- MCP Registry metadata validation — [run 52969613716](https://github.com/721189/Synapse-Memory/actions/runs/52969613716): **success**.

Test results:
- Python 3.10: `896 passed, 131 skipped, 93 subtests passed`.
- Python 3.11: `913 passed, 130 skipped, 93 subtests passed`.
- Python 3.12: `913 passed, 130 skipped, 93 subtests passed`.
- PostgreSQL integration: `130 passed, 1 skipped, 31 subtests passed`.
- Python lint/type checks on 3.10, 3.11 and 3.12 passed.
- Node 20/22 builds, standard Compose smoke, split engine/gateway Compose smoke, Docker validation, Helm, production startup guard, secret scan, deterministic reliability fault injection, version consistency and wheel/erasure/rotation CLI smoke passed.
- Prometheus alert syntax validation passed. The two retrieval evaluation jobs were skipped by PR workflow policy; they are not passes.

The PostgreSQL workflow additionally ran `scripts/backup_restore_drill.py --postgres --allow-source-clone`. Both SQLite and the disposable PostgreSQL recovery drills passed, with the PostgreSQL drill confirming the receipt signature and re-ingestion block after restoring the pre-erasure state.

### Monitoring and operations

The Prometheus rules now include:
- Engine scrape target down for two minutes.
- Database pool at 90% or more for five minutes.
- 5xx request ratio above 5% for five minutes, gated by a minimum request rate.
- Existing subject-erasure, audit-persistence, API-key lifecycle, recovery purge and missing-security-metric alerts.

The rules use bounded engine metrics and passed `promtool` validation in deployment smoke. The bundled stack still does **not** configure an Alertmanager notification receiver or paging/email/chat route. Prometheus cannot report its own outage; the monitoring stack must be monitored externally. No alert delivery is claimed until a receiver is configured and a witnessed notification test is recorded.

### Dependency licensing review

The resolved dependency artifact from run 52969613712 is [artifact 18331472084](https://github.com/721189/Synapse-Memory/actions/runs/52969613712/artifacts/18331472084), SHA-256 `9abd59496bc995e19f2fabf4cd73d039004b0744b8b27848acc96266e15596f3`. Its Python all-extras inventory contains 131 distribution records and flags 15 NVIDIA proprietary-labelled distributions plus `cuda-toolkit==13.2.2` with `UNKNOWN`. The Node inventory contains 184 third-party records plus the first-party private gateway workspace record. The Apache-2.0 SDK wheel/sdist metadata job passed.

The optional local-model/GPU dependency graph remains blocked from redistribution until component-level NVIDIA terms, source URLs and notice obligations are reviewed. This is not evidence that the default SDK wheel or default engine image contains CUDA binaries. Other manual review items include the LGPL-with-exception PostgreSQL driver, MPL/dual-license packages, and bundled SciPy/GCC runtime notices.

A workflow gap was identified: the Python inventory did not explicitly install the separate MCP and development extras and did not separate base SDK dependencies from optional extras. The candidate workflow now creates isolated core-only and `[all,mcp,dev]` reports, including license files. The 5f8dd artifact remains a valid historical `[all]` snapshot only. Both reports from the subsequent workflow head must be reviewed before licensing is marked complete.

### Remaining non-engineering approvals and production limits

1. A qualified reviewer independent of the implementation must assess tenant isolation, signed RLS context, PostgreSQL privileges, authorization/API-key lifecycle, erasure scope, v4 signature binding, recovery-bundle integrity and restore concurrency.
2. The controller and qualified privacy/legal reviewer must approve the purpose, lawful basis, access, retention and retirement treatment for receipts, tombstones, reference keys, recovery bundles, backups/WAL/PITR and authentication/security logs. No numeric retention period has been selected.
3. An operator must witness a provider-level backup/PITR/replica restore, exercise external secret recovery and writer fencing, test notification delivery, and document rollback/incident ownership. The disposable CI drill does not certify the production cloud backup provider or external ingestion orchestration.
4. Legacy pre-v27 tombstones require an approved migration/recovery approach; they cannot pass the new automated replay flow.
5. Optional GPU/local-model redistribution is not licensed-cleared. Any image that includes the flagged NVIDIA/CUDA components remains on hold pending qualified review and notice handling.

**Disposition:** implementation evidence materially improved and exact-head automated validation passed on 5f8dd. PR #155 remains draft, unmerged and not approved for customer production or release. The later workflow/docs update that expands the Python license inventory to `[all,mcp,dev]` requires its own fresh exact-head checks.


### Exact-head automated evidence — 2026-12-31 (commit 13e1951)

The following required workflows completed successfully on exact source/test head `13e195128002d0755b9a679823950f04bb9e40bf`:

- Synapse CI/CD Matrix Pipeline — [run 52974724965](https://github.com/721189/Synapse-Memory/actions/runs/52974724965): success; every executed job succeeded.
- License and SDK Distribution Check — [run 52974725020](https://github.com/721189/Synapse-Memory/actions/runs/52974725020): success; dependency inventories uploaded and SDK wheel/sdist Apache-2.0 metadata checks passed.
- MCP Registry metadata validation — [run 52974724995](https://github.com/721189/Synapse-Memory/actions/runs/52974724995): success.

Exact test summaries from the workflow logs:
- Python 3.10: `900 passed, 131 skipped, 93 subtests passed`.
- Python 3.11: `917 passed, 130 skipped, 93 subtests passed`.
- Python 3.12: `917 passed, 130 skipped, 93 subtests passed`.
- PostgreSQL integration: `130 passed, 1 skipped, 31 subtests passed`.
- Python lint/type/security checks on 3.10, 3.11 and 3.12 passed. Node 20/22 builds, Docker validation and image scans, split engine/gateway Compose smoke, standard Compose smoke, Helm validation, production startup guard, secret scan, deterministic fault injection, wheel/CLI smoke, documentation validation and Prometheus rule validation passed.
- The two retrieval evaluation jobs were skipped by PR workflow policy; they are not passing results.

The exact-head license artifact is [18334705172](https://github.com/721189/Synapse-Memory/actions/runs/52974725020/artifacts/18334705172), SHA-256 `e5f10b3bb6216e40a136a26e0f3d8d22b5327bf1c66e97d9251000872c3819be`. It contains 23 base Python records, 154 all-extras Python records, and 185 Node records (184 third-party plus the private gateway workspace). The base Python inventory has no unknown/proprietary-labelled packages; the all-extras inventory retains 15 NVIDIA-associated proprietary-labelled distributions and `cuda-toolkit==13.2.2` marked `UNKNOWN`. Optional GPU/local-model redistribution remains blocked pending component-level legal review. See [licensing.md](licensing.md) for the full triage.

This evidence applies only to commit `13e1951`. Any subsequent documentation or source commit requires fresh exact-head CI before its result can be treated as current. Automated CI does not satisfy independent security, privacy/legal, operations/recovery or licensing sign-off. PR #155 remains draft and is not approved for customer production or release.


### Maintainer review observation — production Compose database TLS opt-out

A source/configuration review identified a fail-closed configuration gap: the bundled engine service sets `NODE_ENV=production` while defaulting `SYNAPSE_REQUIRE_DB_TLS` to `false` for the private Compose PostgreSQL service. The original guard honored that false override without checking the DSN target. A follow-up hardening change now parses production DSNs when TLS is explicitly disabled and permits only the bundled `postgres-pgvector` service name or explicit loopback hosts (`localhost`, `127.0.0.1`, `::1`) for local single-host/CI databases; it rejects DSN `hostaddr`/`service` fields and the `PGHOSTADDR`/`PGSERVICE` environment overrides. External production endpoints must set `SYNAPSE_REQUIRE_DB_TLS=true` and `sslmode=verify-full`.

Regression tests cover remote-host rejection, acceptance of the bundled Compose service name and explicit loopback hosts, rejection of DSN/environment `hostaddr` and `service` indirection, preservation of non-production opt-out behavior, and the existing verify-full requirement. The exact-head CI matrix on `b613cec` ran the parser-backed and environment-routing regressions on Python 3.10, 3.11 and 3.12; all passed. The live Compose smoke and split-image deployment validation also passed on that head. This is engineering evidence, not proof that DNS/network routing is private; reviewer/operator must still verify the Compose network boundary and deployment DNS configuration. The exact host-name check does not prove that DNS/network routing is private; reviewer/operator must still verify the Compose network boundary and deployment DNS configuration.

### Maintainer authorization review — legacy non-concrete hierarchy bindings

A source review found two related fail-open behaviors in API-key lifecycle authorization. First, `check_hierarchy()` skipped project/tenant comparisons when the caller's stored binding was empty or `*` (and skipped organization comparison for wildcard/empty/system organization values). Second, `_authorize_api_key_target()` filled missing target organization/project/tenant values from the caller's record. A malformed legacy/imported target row could therefore look as though it belonged to the caller's concrete scope. For workspace administrators, a wildcard or missing project binding could bypass the project boundary when tenant IDs are reused across projects.

The candidate now fails closed for non-platform callers unless their own organization, project and tenant bindings are concrete. Organization administrators retain organization-wide project/tenant administration through their explicit role path; platform administrators retain the global recovery path. The lifecycle target authorization helper now rejects any non-platform target with an empty or wildcard organization/project/tenant value and no longer substitutes the caller's values into a malformed target row.

Regression coverage was added for empty and wildcard caller bindings in all three hierarchy dimensions, and for empty/wildcard target bindings across workspace-admin and organization-admin callers. These regressions passed in Python 3.10, 3.11 and 3.12 on exact source/test head `b613cec`. Existing malformed legacy key rows should be inventoried and reissued with concrete bindings or revoked by an authorized platform administrator; this patch does not mass-modify stored keys.

### Maintainer review observation — production Compose Redis TLS opt-out

The bundled engine service sets `NODE_ENV=production` and defaults `SYNAPSE_REQUIRE_REDIS_TLS=false` because its Redis endpoint is the `redis-state` service on the private single-host Compose bridge. The original Redis policy accepted this explicit false override for any `redis://` hostname, so repointing `REDIS_URL` to a remote/shared Redis endpoint while retaining the opt-out could allow plaintext transport.

The guard now parses the URL under a production false override and accepts only the bundled `redis-state` service name or explicit loopback hosts (`localhost`, `127.0.0.1`, `::1`). Remote hostnames are rejected unless `SYNAPSE_REQUIRE_REDIS_TLS=true` and `REDIS_URL` uses `rediss://`; certificate and hostname verification downgrade parameters remain rejected. Regression tests cover remote rejection, the bundled-service/loopback allowlist, invalid hosts and IPv6 URL handling. All passed in Python 3.10, 3.11 and 3.12 on exact source/test head `b613cec`. An independent operator must still verify that DNS/network routing keeps the bundled service alias on the private Compose bridge.


### Latest exact-head verification — 2026-12-31 (source/test head b613cec)

All three required workflows completed successfully on exact source/test head `b613cec32479af9218e17fdf7821a17bdbbe9832`:

- Synapse CI/CD Matrix Pipeline — [run 52984664516](https://github.com/721189/Synapse-Memory/actions/runs/52984664516): success; all executed jobs passed, including standard and split-image Compose smoke.
- License and SDK Distribution Check — [run 52984664619](https://github.com/721189/Synapse-Memory/actions/runs/52984664619): success; both resolved dependency inventory and SDK wheel/sdist Apache-2.0 metadata jobs passed.
- MCP Registry metadata validation — [run 52984664791](https://github.com/721189/Synapse-Memory/actions/runs/52984664791): success.

Exact test summaries from the workflow logs:
- Python 3.10: `909 passed, 131 skipped, 125 subtests passed`.
- Python 3.11: `926 passed, 130 skipped, 125 subtests passed`.
- Python 3.12: `926 passed, 130 skipped, 125 subtests passed`.
- PostgreSQL integration: `130 passed, 1 skipped, 31 subtests passed`.

Python lint/type/security checks on 3.10, 3.11 and 3.12 passed. Node 20/22 builds, Docker image validation and scans, standard Compose smoke, split engine/gateway image builds and scans, split Compose validation, Helm validation, production startup guard, secret scan, deterministic reliability fault injection, SDK wheel/erasure/rotation CLI smoke, version consistency and Prometheus rule validation passed. The two retrieval-evaluation jobs were skipped by PR workflow policy; they are not passing results.

The exact-head dependency inventory is [artifact 18337328547](https://github.com/721189/Synapse-Memory/actions/runs/52984664619/artifacts/18337328547), SHA-256 `c1ed9d17d70d72344a1faff910e85c0485feca57183740ec1198f1c7c23e6189`. It contains 23 base Python records, 154 all-extras Python records and 185 Node records (184 third-party plus the private gateway workspace). The base Python inventory has no unknown/proprietary-labelled packages; the all-extras inventory retains 15 NVIDIA-associated proprietary-labelled distributions and `cuda-toolkit==13.2.2` marked `UNKNOWN`. Optional GPU/local-model redistribution remains blocked pending component-level licensing review. See [licensing.md](licensing.md) for the full triage.

CI evidence validates the source/test head above. The subsequent commit for this documentation refresh does not modify source or tests; retain the distinction between the tested source/test commit and the newer documentation-only PR head. Automated checks do not satisfy independent security, controller/privacy/legal, operations/recovery or licensing sign-off. PR #155 remains draft and is not approved for customer production or release.


### API-key recovery-key rotation — versioned fallback ring implemented and validated

The lifecycle secret envelope now supports the ordered `SYNAPSE_API_KEY_RECOVERY_KEYS` format (`key-id:64-hex,key-id:64-hex`). The first version encrypts new envelopes; decrypt selects the exact key ID persisted with each operation. The existing `SYNAPSE_API_KEY_RECOVERY_KEY` and `SYNAPSE_API_KEY_RECOVERY_KEY_ID` remain supported as a legacy single-version fallback. Ring parsing rejects malformed entries, duplicate IDs, duplicate key material and more than eight configured versions.

SQLite and live PostgreSQL regressions exercise the operational rotation sequence: an old envelope remains recoverable when the ring adds a new active key plus the old fallback; new operations use the new active version; removing the old version before purge causes a key-version-unavailable failure without generating another key or changing operation counts. Compose and Helm now pass the ordered key ring as a secret. All engine replicas must receive the complete ring before switching the active first entry; previous versions may be removed only after no retained envelope references them and purge backlog is drained. Exact-head CI passed on source/test head `92dc441`; see the latest verification record below.


### Latest exact-head automated evidence — 2026-12-31 (source/test head 92dc441)

All three required workflows completed successfully on exact PR #155 head `92dc441f19a5ca6244def8ae81bb7461fa3e5773`:

- Synapse CI/CD Matrix Pipeline — [run 52987528870](https://github.com/721189/Synapse-Memory/actions/runs/52987528870): success; every executed job passed.
- License and SDK Distribution Check — [run 52987528873](https://github.com/721189/Synapse-Memory/actions/runs/52987528873): success; SDK distribution and dependency inventory jobs passed.
- MCP Registry metadata validation — [run 52987528853](https://github.com/721189/Synapse-Memory/actions/runs/52987528853): success.

Exact test summaries:
- Python 3.10: `912 passed, 132 skipped, 130 subtests passed`.
- Python 3.11: `929 passed, 131 skipped, 130 subtests passed`.
- Python 3.12: `929 passed, 131 skipped, 130 subtests passed`.
- PostgreSQL integration: `131 passed, 1 skipped, 31 subtests passed`.

Python lint/type/security checks on 3.10, 3.11 and 3.12 passed. Node 20/22 builds, Docker validation, split engine/gateway image builds and scans, standard Compose smoke, split Compose validation, Helm validation, production startup guard, secret scan, deterministic reliability fault injection, SDK wheel/erasure/rotation CLI smoke, version consistency and Prometheus rule validation passed. The two retrieval-evaluation jobs were skipped by workflow policy and are not passes.

The new recovery-key ring regressions passed: SQLite tests verified malformed/duplicate/oversized-ring rejection, exact replay of an old envelope using its retained version, new writes using the first configured version, and fail-closed retry behavior when the needed fallback is removed. The live PostgreSQL runtime-role integration test passed the same version-selection and missing-fallback checks. The Helm contract test, Compose/Helm secret wiring, and documented staged rollout are included on this head.

The exact-head dependency inventory is [artifact 18337844373](https://github.com/721189/Synapse-Memory/actions/runs/52987528873/artifacts/18337844373), SHA-256 `4cc0ff29742dd4475bd459e2ead8c999967f18132b323032e3f5291278235bc3`. It contains 23 base Python records, 154 expanded Python records and 185 Node records. Base Python has no unknown/proprietary-labelled packages; the all-extras graph retains 15 NVIDIA-associated proprietary-labelled packages and `cuda-toolkit==13.2.2` marked `UNKNOWN`. Optional GPU/local-model redistribution remains on hold pending qualified licensing review.

The results above apply to source/test head `92dc441`. A documentation-only follow-up commit will not change source/tests, but will require its own required CI checks before its status is described as green. Automated CI does not satisfy independent security review, controller/privacy/legal approval, production-operator restore/notification testing, or qualified licensing sign-off. PR #155 remains draft and unapproved for customer production or release.


### Final PR-head verification — 2026-12-31 (PR head 7d951d2)

The final branch head `7d951d2e1764410865e9c4082380bfd7027738b9` passed all three required workflows:

- Synapse CI/CD Matrix Pipeline — [run 52989263115](https://github.com/721189/Synapse-Memory/actions/runs/52989263115): success; every executed job passed.
- License and SDK Distribution Check — [run 52989263128](https://github.com/721189/Synapse-Memory/actions/runs/52989263128): success; SDK metadata and resolved dependency inventory passed.
- MCP Registry metadata validation — [run 52989263154](https://github.com/721189/Synapse-Memory/actions/runs/52989263154): success.

The exact Python summaries were unchanged from source/test head `92dc441`: Python 3.10 `912 passed, 132 skipped, 130 subtests passed`; Python 3.11 `929 passed, 131 skipped, 130 subtests passed`; Python 3.12 `929 passed, 131 skipped, 130 subtests passed`; PostgreSQL integration `131 passed, 1 skipped, 31 subtests passed`. All Python lint/type/security jobs, Node 20/22, Docker validation, standard/split Compose, engine/gateway image builds/scans, Helm, startup guard, secret scan, reliability fault injection, wheel/CLI smoke, version consistency and Prometheus validation passed. The two retrieval evaluation jobs were skipped by policy.

The final commit after `92dc441` changes only `deploy/.env.example` and operational/review/licensing documentation; no source or tests changed. This preserves the distinction between source/test validation on `92dc441` and final PR-head verification on `7d951d2`. Maintainer CI remains separate from independent security, privacy/legal, operations and licensing approval.


### Current exact-head verification before Alertmanager integration follow-up — 2026-12-31

PR #155 head `1badce4f4762e6fbebdf2cc6504cc1e80aa05067` was rechecked immediately before the alert-delivery integration changes in this follow-up. All three required pull-request workflows completed successfully on that exact head:

- Synapse CI/CD Matrix Pipeline — [run 52989946532](https://github.com/721189/Synapse-Memory/actions/runs/52989946532): success.
- License and SDK Distribution Check — [run 52989946553](https://github.com/721189/Synapse-Memory/actions/runs/52989946553): success.
- MCP Registry metadata validation — [run 52989946577](https://github.com/721189/Synapse-Memory/actions/runs/52989946577): success.

The matrix contained 18 successful jobs, 2 policy-skipped jobs and 0 failures. The exact logged test summaries were Python 3.10 `912 passed, 132 skipped`; Python 3.11 `929 passed, 131 skipped`; Python 3.12 `929 passed, 131 skipped`; PostgreSQL integration `131 passed, 1 skipped, 31 subtests passed`. Node 20/22 builds, Python lint/type/security checks, PostgreSQL/pgvector integration, Compose and split-image smoke, Helm, Docker validation/scans, production startup guard, secret scan, reliability fault injection, wheel/CLI smoke, version consistency and Prometheus configuration/rule validation passed.

The two extended evaluation jobs were skipped by the PR-event policy, not passed:
- Reproducible Retrieval Benchmark (measured).
- Semantic Retrieval + Packing Evaluation.

The manual workflow input already exists. To run the extended tier against this branch, a maintainer with Actions permission can execute:

```bash
gh workflow run ci.yml --repo 721189/Synapse-Memory \
  --ref release/1.5.3-main-integration-2026-12-27 \
  -f full_validation=true
```

Then record the resulting run ID, exact head SHA, both evaluation artifacts and any failures. A workflow-dispatch capability was not available through the connected repository actions in this session, so no manual run is claimed here.

The exact-head dependency inventory was uploaded by run 52989946553 as artifact [18339344085](https://github.com/721189/Synapse-Memory/actions/runs/52989946553/artifacts/18339344085), with GitHub artifact digest `sha256:9237f4541f78e1018e1d2cc72fd0ae24a076723e33e1e0b76fd1599a409b4d30`. This is an artifact digest, not a qualified licensing approval. Optional GPU/local-model redistribution and qualified component-level licensing review remain gated.

This section records the verified baseline before the Alertmanager integration follow-up below. The follow-up changes observability configuration, CI validation and documentation; its own exact-head checks must pass before the updated branch is treated as validated.


### Alertmanager notification path and exact-head verification — 2026-12-31

The candidate now provides an optional notification-delivery path without pretending that a provider endpoint or credentials exist in source control:

- `deploy/observability/docker-compose.alertmanager.yml` adds a private-network Alertmanager service and switches Prometheus to the Alertmanager-aware config when explicitly enabled.
- `deploy/observability/prometheus/prometheus.alertmanager.yml` targets the Alertmanager service by internal Docker DNS name.
- `deploy/observability/alertmanager/alertmanager.yml.example` is a syntax-checked webhook template using the reserved `.invalid` domain. It is not a production receiver until the operator supplies a real HTTPS destination and any provider credentials through a private config file.
- `docs/ALERTMANAGER_OPERATIONS.md` documents private file custody, validation, startup, active-target checks, synthetic firing/resolved notification tests, receiver failure testing and independent monitoring of Prometheus/Alertmanager.
- CI validates both Prometheus configurations and alert rules with `promtool`, the example receiver with `amtool`, and the optional Compose overlay with the base stack.
- The default observability stack remains unchanged and still does not deliver notifications until the operator deliberately enables the overlay with a real receiver.

Exact PR #155 head `c937d2cac0b55ec4c1e48eaf3cea26cf3395b49c` passed all three required workflows:

- Synapse CI/CD Matrix Pipeline — [run 52995042038](https://github.com/721189/Synapse-Memory/actions/runs/52995042038): **success**, 19 jobs successful and 2 retrieval-evaluation jobs skipped by policy.
- License and SDK Distribution Check — [run 52995042023](https://github.com/721189/Synapse-Memory/actions/runs/52995042023): **success**.
- MCP Registry metadata validation — [run 52995042007](https://github.com/721189/Synapse-Memory/actions/runs/52995042007): **success**.

Exact test summaries from workflow logs:
- Python 3.10: `912 passed, 132 skipped`.
- Python 3.11: `929 passed, 131 skipped`.
- Python 3.12: `929 passed, 131 skipped`.
- PostgreSQL integration: `131 passed, 1 skipped, 31 subtests passed`.

The deployment smoke passed both the base observability Compose validation and the optional Alertmanager overlay/configuration checks. Prometheus config, Alertmanager-aware Prometheus config, Prometheus rules and the Alertmanager receiver template were all accepted by their respective validators. Split engine/gateway builds, Compose validation and both image scans passed.

The extended measured retrieval benchmark and semantic retrieval/packing evaluation remain **skipped**, not passed. The CI workflow exposes a manual `workflow_dispatch` input `full_validation=true`; the connected GitHub actions in this session do not expose a workflow-dispatch operation. The command to run them against this branch is documented in `sdk/python/benchmark/README.md`.

The exact-head dependency inventory for this run is artifact [18341343320](https://github.com/721189/Synapse-Memory/actions/runs/52995042023/artifacts/18341343320), GitHub archive digest `sha256:66671c20c838fbb2ace35d9577d2181e8f40f15c0dd787836ae5352f812dcf04`. This is an inventory artifact/digest, not qualified legal licensing approval.

The workflow result applies to source/test/docs head `c937d2c`. This status-ledger update is documentation-only; its new head must be rechecked before being described as exact-head green. Human review, live receiver delivery, production restore/PITR rehearsal, privacy/legal retention approval, qualified license sign-off and maintainer release approval remain separate gates.
