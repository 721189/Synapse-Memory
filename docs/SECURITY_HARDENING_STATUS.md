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
| 5 | API authorization and delegation | Explicit key-management and audit scopes, workspace/project/tenant visibility, organization and platform-admin separation, system-only global audit, not-found equivalence tests. | Exact-head CI for the latest positive platform-admin cross-organization revoke/rotate regressions; independent authorization review. |
| 6 | Durable API-key lifecycle evidence | Transactional operation ledger and audit writes, encrypted expiring one-time-secret recovery, idempotent replay, concurrent duplicate create/revoke, failure injection and restart recovery in SQLite/PostgreSQL. | Exact-head CI for latest changes; independent state-machine/crash-boundary review; reconcile any reviewer findings. |
| 7 | Concurrency, crash recovery and failure injection | Concurrent create/revoke/rotation/purge, expiry/confirmation races, commit-acknowledgement loss, restart/replay and rollback regressions; PostgreSQL migration serialization. | Independent review of untested interleavings and real deployment/pool failure behavior. |
| 8 | Migration integrity and fail-closed startup | Transaction-scoped migration advisory lock, ledger recheck after serialization, canonical function-body/owner/search-path/ACL integrity checks, schema/role/trigger verification at startup. | Independent review of migration upgrade/rollback and restore compatibility across supported schema versions. |
| 9 | Operations, deployment and recovery | Recovery-key injection in engine only, DB/Redis TLS controls, backup/restore drills, private metrics scrape topology, fixed-cardinality security metrics, Grafana panels and Prometheus alert rules. | Content-encryption-key re-encryption/rotation is not implemented; receipt/tombstone retention policy is unapproved; Alertmanager/notification receivers are not configured. |
| 10 | Independent review and release approval | External review packet and this status ledger prepared; PR #155 records exact-head CI/test evidence and explicit exclusions. | Independent security, privacy/legal, operations and licensing sign-offs are **not obtained**. PR must remain draft and unmerged. |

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
