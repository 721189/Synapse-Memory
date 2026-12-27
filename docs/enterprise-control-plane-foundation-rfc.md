# RFC: Kaelthorne Control-Plane Foundation

**Status:** Proposed — review required before implementation  
**Date:** 2026-12-27  
**Parent architecture:** [Enterprise Platform Architecture](./enterprise-platform-architecture.md)  
**Target:** Kaelthorne Control Plane (provisional product name); proprietary and separate from the open-source Synapse Memory SDK/engine  
**Change class:** Architecture/API/data-contract proposal only; no runtime behavior changes

**Brand context:** Kaelthorne Systems is the provisional company brand; Kaelthorne Control Plane is the working platform name. Synapse Memory retains its separate open-source identity, licensing and release lifecycle. See [Brand Foundation](brand/brand-foundation.md). The name has not been legally cleared or registered.

## 1. Decision summary

Create a separately deployable **Kaelthorne Control Plane** service for firm identity, organization/workspace/application administration, connector registration, and audit events.

The control plane is the authority for *who may administer a firm's resources*. The existing Synapse engine remains the authority for *who may access memory data and perform memory/erasure operations*. The control plane must not bypass engine authorization or create a second memory store.

The first implementation milestone is deliberately read-only with respect to customer memory: register an application and connector, then perform a non-destructive connector health/identity check. Deletion dispatch is explicitly out of scope for this RFC.

## 2. Current repository facts and constraints

The current repository has:
- A Python FastAPI engine and Python SDK under `sdk/python`.
- A Node/Express gateway in root `server.ts`, plus a React/Vite dashboard under `src/`.
- Existing API-key authorization primitives in `sdk/python/synapse_memory/core/auth.py`, including organization/project/tenant bindings, roles, scopes, and audit records.
- Existing tenant-scoped memory operations and PostgreSQL RLS / SQLite tenant enforcement.
- Existing dashboard API helpers that attach `X-Synapse-API-Key` and `X-Tenant-ID` from browser local storage.
- Demo-only routes in the gateway; production disables these by default.

Consequences:
1. Browser local storage and caller-provided `X-Tenant-ID` are not acceptable enterprise identity or authorization sources.
2. The existing gateway is not assumed to be a secure multi-organization control plane.
3. Existing engine API keys and roles should be reused only through explicit, documented machine-credential contracts; do not assume current `organization_id`, `project_id`, and `tenant_id` semantics are interchangeable.
4. Do not modify the engine's tenant-resolution behavior as a shortcut for firm administration.
5. No control-plane endpoint may expose raw memory content, prompts, or engine secrets.

## 3. Service boundary and deployment topology

### 3.1 Logical topology

```text
Firm user / enterprise IdP
        |
        | OIDC login; short-lived user session
        v
Enterprise UI
        |
        | user access token / session
        v
Enterprise Control Plane API
        |             |
        |             +---- Control-plane relational database
        |             |       organizations, memberships, resources,
        |             |       connector metadata, audit events
        |             |
        |             +---- Secret manager (secret references only)
        |
        | outbound, authenticated connector request
        v
Customer-configured Synapse Engine
        |
        +---- existing engine authentication, tenant resolution,
              database RLS / SQLite tenant predicates
```

The control plane is a separate logical and deployment boundary. It may share the repository and deployment tooling, but it must not be mounted as a privileged route inside the existing public memory gateway by default.

### 3.2 Technology decision

Do not select a new framework, ORM, or identity vendor in this RFC. First compare the repository's supported runtime/tooling, operational constraints, and maintenance cost. The service boundary and API contract must remain language/framework-neutral.

Use a dedicated control-plane database/schema with migrations owned by a migration identity and a least-privilege runtime database identity. Do not reuse the engine's memory tables or allow the control-plane runtime role to own schema objects. Whether this is a separate database or isolated schema is an implementation ADR decision based on hosting and blast-radius requirements.

## 4. Identity and authorization model

### 4.1 Human identity

- Authenticate firm users through OIDC-compatible identity providers.
- Validate issuer, audience, signature, expiry, nonce/state and authorized redirect URI.
- Resolve an immutable internal user ID from the validated identity; do not key memberships on mutable email addresses.
- Require organization membership for every organization-scoped operation.
- Do not accept organization/workspace membership from client-supplied claims unless the issuer and claim mapping are explicitly configured and validated.
- Support MFA/conditional access through the customer's IdP where available; document any limitations.

A local development identity provider may be used for tests only. Production must fail closed when identity configuration is absent or invalid.

### 4.2 Organization roles

Initial roles, with explicit allow-lists rather than an implicit rank-only model:

| Role | Workspace/application administration | Connector administration | Deletion workflow | Audit/evidence read |
|---|---:|---:|---:|---:|
| `organization_owner` | Yes | Yes | Yes | Yes |
| `security_admin` | Yes | Yes | Policy-gated | Yes |
| `workspace_admin` | Assigned workspaces | Assigned workspaces | Policy-gated | Assigned scope |
| `operator` | No | No | Future workflow scope | Own/assigned cases |
| `auditor` | No | No | No | Read-only assigned scope |
| `read_only` | No | No | No | Explicitly granted resources |

This is an initial policy proposal, not a claim that these roles are implemented. Authorization checks must evaluate action + resource + organization + workspace scope. Deny by default. Role inheritance, delegation and custom roles require separate review.

### 4.3 Machine identity

A connector is a machine principal bound to exactly one organization, workspace, application, environment and engine tenant mapping. It has a narrow capability set and a revocable credential.

- The control plane stores a secret-manager reference, never a raw connector secret.
- The connector credential is not exposed again after creation.
- Credential rotation creates a new credential version, verifies it, then revokes the previous version with a defined overlap window.
- The control plane never forwards a browser user's API key to the engine.
- The engine validates its own credential and tenant binding independently.
- A caller cannot override the mapped engine tenant with an arbitrary request header.

The precise engine credential format and scope names must be validated against the current auth implementation before coding the adapter.

## 5. Initial domain model

All IDs are opaque, server-generated identifiers. Every child resource carries an organization boundary, and workspace/application ownership is checked in the database transaction as well as in the service authorization layer.

### 5.1 Tables / aggregates

| Aggregate | Minimum fields | Invariants |
|---|---|---|
| `organizations` | id, display_name, status, created_at, updated_at | Status gates all child operations |
| `users` | id, issuer, subject, created_at, disabled_at | Unique (issuer, subject); email is profile data only |
| `memberships` | id, organization_id, user_id, role, status, created_at | Unique active membership per org/user; role is allow-listed |
| `workspaces` | id, organization_id, name, status, created_at | Unique normalized name per organization (if product requires) |
| `workspace_memberships` | workspace_id, user_id, role_override, status | Cannot grant beyond organization-level authority |
| `applications` | id, organization_id, workspace_id, name, environment, status | Workspace must belong to same organization |
| `connectors` | id, organization_id, workspace_id, application_id, engine_origin, engine_tenant_ref, secret_ref, status, created_at | Origin allow-list/SSRF controls; secret_ref opaque; tenant mapping server-owned |
| `connector_credentials` | id, connector_id, secret_version_ref, status, created_at, revoked_at | No secret value stored in database |
| `audit_events` | id, organization_id, actor_type, actor_id, action, resource_type, resource_id, outcome, request_id, occurred_at, metadata | Append-only to application roles; metadata allow-listed and PII-minimized |

Use foreign keys and composite constraints to prevent cross-organization references (for example, application.organization_id must equal workspace.organization_id). Enforce uniqueness and status transitions in transactions, not only application code.

### 5.2 Data classification

- **Public:** product metadata and published API schemas.
- **Customer confidential:** organization/workspace/application names, connector origins, membership and audit metadata.
- **Secrets:** OIDC client secrets, connector credentials, signing material. Store only in an approved secret manager; never in application logs, database rows, traces, or exported evidence.
- **Restricted personal data:** direct subject identifiers and memory content. The Stage 1 control plane does not need to ingest these.

Connector origins require SSRF defenses: HTTPS by default, reject loopback/link-local/private ranges unless an explicit self-hosted deployment policy allows them, resolve and revalidate DNS at connection time, restrict redirects, enforce egress controls, and set strict timeouts/response-size limits. A customer-supplied URL must never become an unrestricted server-side fetch primitive.

## 6. API contract (Stage 1 only)

Base path: `/control/v1`. JSON requests and responses. Every response includes a server-generated `request_id`. Use a consistent problem/error envelope with stable machine-readable `code`; do not leak internal exception details.

| Method + path | Purpose | Required authorization |
|---|---|---|
| `GET /me` | Resolve current user and organization memberships | Authenticated user |
| `POST /organizations` | Create organization (if self-service onboarding is approved) | Authenticated user + verified onboarding policy |
| `GET /organizations/{org_id}` | Read organization metadata | Active org membership |
| `POST /organizations/{org_id}/workspaces` | Create workspace | organization_owner or security_admin |
| `GET /organizations/{org_id}/workspaces` | List visible workspaces | Active org membership; scope filtered |
| `POST /organizations/{org_id}/applications` | Register application/environment | Workspace admin for target workspace |
| `GET /organizations/{org_id}/applications` | List visible applications | Active membership; scope filtered |
| `POST /organizations/{org_id}/connectors` | Register connector | Workspace admin for target application |
| `GET /organizations/{org_id}/connectors` | List connector metadata | Explicit connector visibility |
| `POST /organizations/{org_id}/connectors/{connector_id}/health-check` | Non-destructive engine identity/health check | Workspace admin or security_admin |
| `POST /organizations/{org_id}/connectors/{connector_id}/rotate` | Rotate connector credential | security_admin or organization_owner; step-up auth |

No delete-case, erasure dispatch, receipt ingestion, billing, or generic proxy endpoint is introduced in Stage 1.

### 6.1 Request conventions

- Mutating POST requests require an `Idempotency-Key` (random, high-entropy, bounded length) and a canonical request-body hash.
- Reuse of a key with the same request hash returns the original result; reuse with a different hash returns HTTP 409.
- IDs in paths are untrusted selectors; every lookup re-checks organization and workspace ownership.
- Pagination is cursor-based, bounded, and stable; never return all rows by default.
- Reject unknown fields on security-sensitive request models.
- Use explicit allow-lists for sort/filter fields.
- Apply request size limits, rate limits and timeouts.
- Return 401 for missing/invalid authentication, 403 for authenticated but unauthorized actions, 404 for resources outside the caller's visible scope where existence disclosure is not needed, 409 for state/idempotency conflicts, 422 for invalid input, and 503 for unavailable dependencies.

### 6.2 Connector health-check response

The health check must be non-destructive and must not return credentials or memory data. Proposed response:

```json
{
  "connector_id": "con_opaque",
  "status": "healthy",
  "checked_at": "2026-12-27T00:00:00Z",
  "engine_identity": {
    "tenant_binding_verified": true,
    "capabilities": ["health.read", "memory.erase.receipt.verify"]
  },
  "request_id": "req_opaque"
}
```

The capability list must be populated only from authenticated engine evidence, not from client claims. Do not return engine tenant identifiers if they are considered sensitive in the deployment.

## 7. Tenant isolation design

Use defense in depth:

1. Authentication middleware validates the user and resolves internal identity.
2. Authorization middleware resolves active organization membership and resource scope.
3. Repository methods require a server-created organization context object; no method accepts a bare caller-provided org ID as sufficient authorization.
4. SQL queries include organization predicates and use composite foreign keys to prevent cross-org relationships.
5. Database row-level security is evaluated as an additional guard where supported. The runtime role must not own protected tables and must not have `BYPASSRLS`.
6. Set transaction-local organization context only from authenticated server state; clear it automatically at transaction end. Never trust a session-level tenant setting on pooled connections.
7. Cross-organization access tests run against the real production database engine, not only SQLite or mocked repositories.
8. Background jobs carry a signed/validated organization + resource reference and re-authorize at execution time; they must not accept arbitrary tenant IDs from queue payloads.

RLS is not a substitute for application authorization, and application predicates are not a substitute for database isolation.

## 8. Audit events

Audit events are written in the same transaction as the state change whenever possible. If an action spans an external system, persist a durable intent event before dispatch and an outcome event after reconciliation.

Required fields: actor type/id, organization, action, resource type/id, outcome, timestamp, request/correlation ID, and a constrained metadata object. Do not store access tokens, connector secrets, raw subject identifiers, memory content, request bodies, or arbitrary exception strings.

The application database role receives INSERT/SELECT as required but no UPDATE/DELETE on audit rows. Retention, export, cryptographic chaining, and external immutable archival are separate design decisions; append-only application permissions alone do not prove tamper-proof storage against database administrators.

## 9. Operational requirements

- TLS for all external traffic; service-to-service authentication for internal calls.
- Explicit CORS allow-list; no wildcard credentials.
- Secure, HttpOnly, SameSite cookies for browser sessions if cookie auth is selected; CSRF protection for state-changing cookie-authenticated requests.
- CSP and standard security headers for the enterprise UI.
- Central secret manager, rotation, access logging and break-glass procedure.
- Structured logs with request IDs and redaction; no auth headers or secrets.
- Metrics for request rate, latency, auth denials, connector health, DB pool saturation and audit-write failures.
- Health endpoints distinguish liveness from readiness; readiness fails when required dependencies are unavailable.
- Database migration identity is separate from runtime identity.
- Backups encrypted; restore drill and retention policy documented.
- Egress policy restricts connector destinations.
- Incident runbook covers compromised user session, compromised connector credential, tenant-isolation incident, secret-manager outage and audit-write failure.

## 10. Test strategy and acceptance gates

### Unit tests
- Role/action/resource matrix: allow and deny cases.
- OIDC claim validation and invalid issuer/audience/expiry.
- Organization context cannot be constructed from request body/header alone.
- Idempotency same-key/same-payload and same-key/different-payload behavior.
- Connector URL validation, DNS rebinding/redirect defenses and timeout/size limits.
- Audit metadata allow-list and secret/PII redaction.

### Integration tests
- Two organizations, multiple workspaces, applications and users.
- Cross-org read/write attempts for every resource route.
- Cross-workspace access attempts for scoped roles.
- Connector health-check with valid, revoked, expired and wrong-tenant credentials.
- Credential rotation interrupted at each transition.
- Concurrent resource creation and idempotent request races.
- Transaction rollback does not leave an orphaned audit success event.
- Connection-pool reuse cannot retain another organization's RLS context.
- Runtime DB role cannot UPDATE/DELETE audit rows or bypass RLS.

### Stage 1 release gate

Do not enable a customer pilot until:
- OpenAPI schema and authorization matrix are reviewed.
- Cross-organization and cross-workspace negative tests pass against PostgreSQL with the production role topology.
- OIDC/session security review passes.
- Connector SSRF and secret-handling tests pass.
- Migration/backup/restore and credential-rotation drills pass.
- Audit events are durable and redact secrets.
- Independent security review has no unresolved critical/high finding.

## 11. Implementation sequence

1. **Contract freeze:** review this RFC, agree identity provider assumptions, choose database isolation topology, and publish OpenAPI schemas.
2. **Service skeleton:** add a separate service package and deployment target; no routes beyond liveness/readiness until security middleware and configuration are in place.
3. **Identity and authorization:** OIDC integration, internal users, organizations, memberships, role/action policy, and organization context.
4. **Persistence and audit:** migrations, composite foreign keys, RLS policy, least-privilege runtime role, append-only audit writes.
5. **Resource registry:** workspaces, applications, connectors and secret references.
6. **Safe connectivity:** connector URL/egress controls, machine credential adapter and non-destructive health check.
7. **Gate review:** run PostgreSQL isolation, auth, SSRF, rotation, restore and full CI suites; obtain independent review.

Do not start deletion orchestration until Stage 1 is accepted and the engine adapter contract is validated against the current release candidate.

## 12. Open decisions requiring explicit review

- Which OIDC providers must be supported for the first pilot?
- Is organization onboarding self-service, invitation-only, or provisioned by the operator?
- Control-plane database topology: resolved by [ADR-001](decisions/ADR-001-control-plane-database-isolation.md): use a dedicated PostgreSQL database with independent migration and runtime roles.
- Which secret manager is available in the target hosting environment?
- Can the current engine issue connector credentials with the required narrow scope, expiry and rotation semantics, or is a backward-compatible engine change required?
- What customer-hosted engine network patterns must be supported, and what egress policy is acceptable?
- What is the initial audit retention policy and which immutable archive, if any, is required?

These decisions must be recorded before implementation. Do not silently choose defaults that weaken isolation or create an unsupported product promise.
