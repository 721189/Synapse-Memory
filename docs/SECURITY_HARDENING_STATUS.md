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
| 9 | Operations, deployment and recovery | Recovery-key injection in engine only, DB/Redis TLS controls, backup/restore drills, private metrics scrape topology, fixed-cardinality security metrics, Grafana panels and Prometheus alert rules. | Content-encryption-key re-encryption/rotation is not implemented; receipt/tombstone retention policy is unapproved; Alertmanager/notification receivers are not configured. |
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
3. **Content encryption key rotation:** there is no built-in safe re-encryption workflow. Do not rotate by replacing the active key; deployments with a periodic-rotation requirement must wait for a reviewed migration/recovery tool.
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
