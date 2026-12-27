# ADR-001: Isolate the enterprise control-plane database

- **Status:** Accepted for the Stage 1 design
- **Date:** 2026-12-27
- **Scope:** Proprietary Synapse Memory enterprise control plane
- **Related:** `docs/enterprise-control-plane-foundation-rfc.md`, `docs/enterprise-platform-architecture.md`

## Context

The open-source Synapse Memory engine already owns its persistence lifecycle. Its Python SDK supports SQLite and PostgreSQL, its PostgreSQL store provisions engine tables and row-level security in the `public` schema, and its role-provisioning workflow establishes engine-specific migration and runtime roles. The Node gateway is a mixed product/demo gateway and is not a suitable home for privileged enterprise administration.

The enterprise control plane has a different security and lifecycle boundary. It stores firm identity, memberships, workspaces, application registrations, connector metadata, secret references and administrative audit records. It must not become a second owner of memory data or share the engine's database credentials.

The repository containing the engine is public and licensed as open source. The enterprise control-plane implementation, dashboard, hosted operations and commercial workflows are proprietary product code. Those source files must live in a separate private repository; this public repository may contain reviewed architecture, API contracts and engine-facing integration documentation only.

## Decision

### 1. Separate PostgreSQL database

The control plane will use a dedicated PostgreSQL database, logically separate from every Synapse engine database.

- The database may initially share a managed PostgreSQL cluster with an engine deployment where operationally appropriate, but it must be a distinct database with independent credentials, migrations, backup/restore policy and retention configuration.
- The control plane must not create tables in the engine's `public` schema, reuse its migration ledger, or depend on engine schema internals.
- The control plane will not store memory content, embeddings, prompts, model outputs or copies of customer memory records. It stores only the minimum metadata needed to administer connectors and prove the outcome of supported workflows.
- The control plane communicates with the engine through a versioned, authenticated adapter/API contract. It never connects to the engine database using a customer-facing control-plane credential.

A dedicated database is chosen over a dedicated schema because it gives an explicit boundary for credentials, migration ownership, backup/restore, operational access and future customer-specific deployment without relying on schema conventions inside an existing engine database.

### 2. Independent database roles

The control-plane database will use distinct principals:

| Principal | Responsibility | Prohibited capabilities |
|---|---|---|
| DBA/bootstrap | Initial database creation and role provisioning | Not used by the running service |
| Control-plane migrator | Owns control-plane schema objects and applies reviewed migrations | Not used for request handling |
| Control-plane runtime | Executes application queries under least privilege | No ownership, DDL, role creation, superuser or `BYPASSRLS` |
| Read-only operations role | Optional, separately provisioned operational inspection | No writes or access to secret values |

Runtime and migrator credentials must be separate from all engine credentials. The runtime role must not be a member of the migrator role. Table and sequence grants must be explicit and verified after migrations. Default privileges alone are not accepted as proof that existing objects have the intended grants.

### 3. Tenant ownership and relational integrity

The initial hosted deployment will use one control-plane database for multiple organizations. Customer-per-database is not required for the first pilot; it remains a future isolation option for dedicated deployments.

Every organization-owned row will carry a non-null organization key. Relationships between organization, workspace, application, connector and related resources will be protected by composite unique constraints and composite foreign keys so that a child cannot reference a parent belonging to another organization.

Application authorization remains mandatory on every read and write. PostgreSQL row-level security is an additional isolation barrier, not a replacement for application authorization or a defense against arbitrary SQL execution under a compromised application role.

The request boundary must derive organization and workspace access from a verified human or machine principal and server-side membership/resource records. A caller-supplied organization header, tenant identifier, URL parameter or browser state is never an authorization source.

RLS context, where used, must be set transaction-locally by a narrowly defined database access layer and cleared by rollback/transaction completion before a pooled connection is reused. A custom PostgreSQL setting is not cryptographic proof of identity: the service must prevent untrusted query construction and must not expose arbitrary SQL access.

### 4. Migration and runtime lifecycle

- Control-plane migrations are forward-only, versioned and immutable after release.
- Migrations run as the non-superuser migrator, never as the runtime role.
- The migrator must not have `SUPERUSER` or `BYPASSRLS`; object ownership is intentional and documented.
- Runtime startup validates the expected schema and privileges and fails closed on mismatch. It does not silently create or repair schema objects.
- Migration tests cover clean install, upgrade from the previous version, repeated invocation, concurrent startup protection, privilege checks and backup/restore.
- PostgreSQL is the initial supported control-plane database. The engine's SQLite compatibility is not inherited by the enterprise control plane.

### 5. Audit and secret handling

Audit events are organization-scoped, append-only through the normal application role, and must not contain credentials, secret values, raw memory content or unnecessary personal data. The first release must state the actual integrity and retention guarantees; append-only grants alone must not be described as protection from a database administrator.

Connector credentials are stored in a dedicated secret manager. The database stores opaque secret references and non-secret metadata only. Secret rotation must be an explicit lifecycle with verification and audit events.

## Consequences

**Benefits**

- Clear separation between the open-source engine and proprietary enterprise product.
- Independent credentials, migrations, backup/restore and operational controls.
- Lower coupling between product identity data and engine internals.
- A practical path from shared hosted tenancy to dedicated customer deployments.
- Easier threat modeling because the control-plane database is a distinct trust boundary.

**Costs and constraints**

- An additional database lifecycle and connection pool must be operated.
- Cross-system workflows require API contracts and explicit failure/reconciliation behavior; they cannot rely on cross-database transactions.
- Control-plane migrations, role provisioning and isolation tests must be created and maintained separately.
- The product cannot claim tenant isolation merely because RLS is enabled; the full identity-to-query path must be tested.

## Implementation boundary

Implement the proprietary control-plane service, database migrations, runtime authorization and dashboard only in a private enterprise-product repository. This public repository remains the open-source engine and contains only reviewed public contracts, compatibility requirements and documentation needed to integrate safely.

Before implementation, the private repository's first database change must include:

1. A PostgreSQL-only migration baseline and version ledger owned by the migrator.
2. Organization, user-identity, membership, workspace, application and connector tables.
3. Composite foreign keys and uniqueness constraints that enforce same-organization relationships.
4. RLS policies and explicit migrator/runtime role provisioning.
5. Negative integration tests proving cross-organization reads and writes are denied using the real runtime role.
6. A clean-install, upgrade, repeated-migration and connection-pool context-reset test.

## Rejected alternatives

- **Reuse the engine's `public` schema:** rejected because it couples two products and permission/migration lifecycles.
- **Add a control-plane schema to the engine database:** rejected for the same credential and operational coupling, even if schema-qualified grants are used.
- **Put proprietary service code in this public repository:** rejected because it violates the product's open-source/proprietary separation.
- **Use a database per organization immediately:** deferred; unnecessary operational complexity for the first pilot. The architecture must not prevent dedicated databases later.
