# KAELTHORNE SYSTEMS — Enterprise Platform Architecture

**Status:** Proposed architecture baseline; implementation must follow the contracts and gates below.  
**Date:** 2026-12-27  
**Repository baseline:** `main` at `e7ca213810db52c52e0c868cf90129976227757c`  
**Scope:** Proprietary enterprise platform under the provisional Kaelthorne Systems brand, integrated with Synapse Memory. This document does not change the open-source SDK's name, license or product boundary.

## 1. Product decision

Build **Kaelthorne Control Plane**, a proprietary enterprise control plane for AI-system governance and operational assurance. Its first commercial workflow is **verifiable data-subject erasure and audit evidence for connected AI applications**.

The customer is an AI company or firm operating one or more AI applications. The buyer needs to know which application/workspace is in scope, initiate and track a deletion request, verify the connected Synapse-managed memory has no remaining subject-linked records, and retain tamper-evident evidence of what the system did and did not verify.

The product is not a generic compliance dashboard and must not claim that a receipt alone proves deletion from backups, WAL/PITR, replicas, model weights, provider logs, processors, or systems outside the configured integration boundary.

## 2. Brand and product identity

The proposed company brand is **Kaelthorne Systems** and the working platform name is **Kaelthorne Control Plane**. This is a provisional working identity, not a claim of incorporation, trademark registration or domain ownership. See [Brand Foundation](brand/brand-foundation.md) for positioning and clearance gates.

Synapse Memory remains the separately named open-source SDK/engine integrated by the proprietary platform. Do not rename its repository, PyPI distribution, Python package, license or release train.

## 3. Product and IP boundary

| Layer | Ownership | Responsibilities | Explicit exclusions |
|---|---|---|---|
| Synapse Memory SDK / engine | Open source | Memory storage, retrieval, tenant-scoped operations, subject erasure primitives, signed erasure receipts, offline verification | Hosted multi-firm administration, billing, proprietary workflow orchestration |
| Enterprise control plane | Proprietary | Organization/workspace administration, application inventory, connector configuration, deletion case management, policy configuration, evidence views/exports, enterprise RBAC and audit UI | Reimplementing the memory engine or bypassing its authorization boundary |
| Hosted operations | Proprietary service | Tenant provisioning, service health, support workflows, key custody integration, metering, backups and operational controls | Representing infrastructure-level deletion beyond what each provider can prove |

The commercial platform consumes stable SDK/API contracts. It must not fork or privately patch the open-source engine to make enterprise features work. Any generally useful engine capability belongs in the public core; hosted orchestration, firm workflow, UI, and administration remain proprietary.

## 4. Existing repository capabilities to reuse

The repository already contains important building blocks: Python SDK and FastAPI engine; Node gateway and React UI; API-key scopes and tenant resolution; PostgreSQL RLS and SQLite tenant predicates; metadata-only agent-run trace APIs; security audit records; subject-scoped erasure and signed Ed25519 receipts in the 1.5.3 candidate; and Compose/Helm deployment assets.

Reuse these seams. Do not create a second memory store, a second tenant authorization system, or a parallel receipt format in the enterprise layer. The control plane owns firm workflows; the engine remains authoritative for memory operations and erasure outcomes.

The current main branch is the architecture baseline. The 1.5.3 candidate is still a draft release PR and must not be treated as merged or published.

## 5. Core domain model

Use explicit organization and resource boundaries. Names below are conceptual; finalize physical schema only after the API and threat-model reviews.

- **Organization** — paying customer/legal entity and top-level isolation boundary.
- **Workspace** — logical business unit or team within an organization.
- **Application** — registered AI product/environment (for example, staging or production) with an explicit data-processing boundary.
- **Connector** — authenticated link from an application to a Synapse engine deployment; stores secret references, never plaintext credentials.
- **Subject reference** — tenant-scoped pseudonymous identifier used to locate subject-associated data. Avoid collecting direct identifiers unless a documented workflow strictly requires them.
- **Deletion case** — immutable request identity, requester/authorization metadata, scope, lifecycle state, deadlines and correlation IDs.
- **Execution attempt** — idempotent invocation against one connector and one declared data scope.
- **Erasure receipt** — signed engine evidence, linked by receipt ID, signing-key ID and digest; preserve the original signed payload or an integrity-verifiable reference according to retention policy.
- **Verification result** — post-delete verification outcome, timestamp, verifier version and explicit coverage/limitations.
- **Audit event** — append-only record of actor, action, resource, outcome and correlation ID; never place raw personal data, secrets, or memory content in the event.

A deletion case may span multiple applications/connectors. Its aggregate status must not hide a failed or unknown child execution.

## 5. Trust boundaries and security invariants

1. **Organization isolation:** every control-plane query and mutation is scoped by authenticated organization context. A caller-supplied organization/workspace ID is a selector, never proof of authority.
2. **Engine authorization remains authoritative:** the control plane uses narrowly scoped, per-connector service credentials. It cannot elevate a customer user by forwarding arbitrary tenant headers or by using a global engine credential.
3. **Signed context:** connector calls bind organization, workspace, application and engine tenant identity through server-side mapping and authenticated context. Reject ambiguous or caller-overridable mappings.
4. **Least privilege:** separate customer roles (organization owner, security admin, operator, auditor, read-only) from machine connector scopes. Administrative operations require explicit authorization and durable audit events.
5. **Secret handling:** store references to managed secrets; redact credentials from logs, traces, exports and errors. Rotate/revoke connector credentials without losing historical evidence.
6. **Evidence integrity:** verify receipt signatures against the receipt's signing-key ID; store digest and verification metadata; do not rewrite a signed receipt to fit the platform's schema.
7. **Idempotency:** every external deletion execution has a stable idempotency key. A timeout after dispatch must enter an ambiguous/reconciling state, not trigger an unsafe duplicate side effect.
8. **Honest states:** use `PENDING`, `IN_PROGRESS`, `COMPLETED`, `PARTIAL`, `FAILED`, and `UNKNOWN` as distinct states. Never convert missing evidence, unavailable historical keys, or an unreachable connector into success.
9. **Data minimization:** the platform stores opaque subject references and evidence metadata by default, not prompts, memory content, raw tool arguments, or unnecessary direct identifiers.
10. **Retention and deletion:** define retention for case metadata, audit events, receipts and backups independently. A customer deletion request must not silently erase the evidence required to explain the deletion; the policy and legal basis for retaining minimal evidence must be explicit and reviewed.

## 6. First end-to-end customer workflows

### Workflow A — Register an AI application

1. Organization owner creates a workspace.
2. Operator registers an application and environment.
3. Operator connects a Synapse engine endpoint using a least-privilege credential.
4. Control plane performs a non-destructive connectivity and authorization check.
5. The platform records the engine tenant mapping and connector health without exposing secrets.

### Workflow B — Execute and prove a deletion request

1. Authorized operator creates a deletion case and supplies the approved pseudonymous subject reference and scope.
2. API validates organization membership, application access, authorization basis metadata and idempotency key.
3. Orchestrator creates one execution per in-scope connector and dispatches the engine's subject-erasure operation.
4. Engine returns a signed receipt; control plane verifies signature/key identity and persists a digest-linked evidence record.
5. Control plane runs or requests post-delete verification and records its coverage.
6. Aggregate case state is derived from all child executions. Partial, failed, and unknown outcomes remain visible.
7. Auditor exports a case report containing timeline, receipt verification, post-check results, scope, limitations and correlation IDs.

### Workflow C — Audit and investigate

1. Auditor filters cases by application, status, time range and opaque case ID.
2. Auditor views actor/action history and per-connector execution outcomes.
3. Auditor verifies a receipt or downloads an evidence bundle.
4. Every export is itself audited; access is read-only and tenant-scoped.

## 7. Proposed API contract boundaries

The first API should be versioned and organization-scoped. Illustrative routes:

| Route | Purpose | Authorization boundary |
|---|---|---|
| `POST /v1/workspaces` | Create workspace | Organization owner |
| `POST /v1/applications` | Register application/environment | Workspace admin |
| `POST /v1/connectors` | Register engine connector | Workspace admin; secret reference only |
| `POST /v1/deletion-cases` | Create deletion case | Authorized operator; idempotency required |
| `GET /v1/deletion-cases/{case_id}` | Read case and child outcomes | Case visibility within organization |
| `POST /v1/deletion-cases/{case_id}/execute` | Dispatch/reconcile executions | Explicit operator scope |
| `GET /v1/deletion-cases/{case_id}/evidence` | Retrieve evidence metadata/bundle | Auditor or security admin |
| `POST /v1/receipts/verify` | Verify supplied/linked receipt | Auditor; verification-only |
| `GET /v1/audit-events` | Search organization audit events | Security admin/auditor |

These are design contracts, not implemented routes. Before implementation, publish OpenAPI schemas for request/response bodies, error codes, pagination, idempotency semantics, and authorization requirements. The public engine's existing erasure endpoints and receipt format remain the downstream contract; do not invent a parallel engine API.

## 9. Five engineering work packages

1. **Architecture and threat model:** approve product boundary, domain model, trust boundaries, abuse cases, data classification, and retention/evidence policy. Deliver ADRs and reviewed sequence diagrams.
2. **Control-plane foundation:** implement organization/workspace/application identity, RBAC, tenant-scoped persistence, audit events, secret references, and connector health. No deletion dispatch yet.
3. **Erasure orchestration:** implement deletion cases, idempotent execution attempts, retry/reconciliation state machine, engine adapter, receipt signature verification, and post-delete verification.
4. **Evidence and firm workflows:** implement case timeline, evidence bundle/export, auditor permissions, searchable audit history, retention controls, and operational runbooks.
5. **Pilot hardening and commercial readiness:** threat-model testing, cross-tenant negative tests, backup/restore and key-rotation drills, observability, incident response, support workflow, pilot acceptance criteria, and independent security review.

Do not collapse these into a single release. Each package has its own acceptance gate.

## 10. Three delivery stages

### Stage 1 — Foundation (prove safe boundaries)

Deliver organization/workspace/application model, authentication/RBAC, tenant isolation, connector registration, secret references, audit events, and read-only connector health.

**Exit gate:** automated cross-organization isolation tests; authorization matrix tests; secrets absent from logs; migration/backup/restore verified; API contract reviewed.

### Stage 2 — Core value (prove deletion workflow)

Deliver deletion case lifecycle, per-connector orchestration, idempotent retries/reconciliation, signed receipt verification, post-delete checks, and honest partial/unknown outcomes.

**Exit gate:** end-to-end tests for success, partial failure, timeout-after-dispatch, duplicate submission, signer rotation, missing historical key, connector outage, and restart recovery. Every outcome must be explainable from persisted evidence.

### Stage 3 — Firm operations (prove it can be operated)

Deliver auditor UX, evidence export, retention controls, access/export audit, operational dashboards, incident/support runbooks, and a controlled design-partner pilot.

**Exit gate:** independent security review findings resolved; pilot data boundary and authorization approved; measurable customer acceptance criteria met; no unsupported compliance or physical-erasure claims.

## 11. Non-goals for the first commercial release

- General-purpose AI observability or agent orchestration.
- A replacement for customer identity providers, SIEM, data catalogues, or legal case-management systems.
- Automatic deletion from systems not connected and explicitly covered by an adapter.
- Claims of complete deletion from backups, replicas, provider logs, processors, or model weights without separate verified integrations.
- Customer billing/subscription automation before the core workflow has demonstrated paid demand.
- Cross-customer analytics or data pooling.
- A public dashboard bundled into the open-source SDK.

## 12. Immediate implementation sequence

The database boundary is decided in [ADR-001](decisions/ADR-001-control-plane-database-isolation.md): the proprietary control plane uses its own PostgreSQL database, migration principal and runtime principal. It does not share the engine's `public` schema, migration ledger or database credentials.

Implementation of the control-plane service, migrations, authorization and dashboard belongs in a **separate private enterprise-product repository**. This public repository remains the open-source engine and publishes only reviewed contracts and integration requirements. The first private implementation milestone is the PostgreSQL foundation: organization-scoped schema, composite relational constraints, RLS, least-privilege roles, and real-runtime cross-organization negative tests.

Keep this work separate from the 1.5.3 engine release candidate. Do not merge the architecture docs into `main` until the product boundary, contracts and database decision have been reviewed.
