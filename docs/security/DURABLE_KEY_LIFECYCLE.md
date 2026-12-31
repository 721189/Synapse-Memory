# Durable API-Key Lifecycle Audit Protocol

Status: implemented design contract for API-key lifecycle migration v20 in the unmerged v1.5.3 / schema-v27 integration candidate  
Scope: API-key create, revoke, and rotate operations on SQLite and PostgreSQL  
Schema target: migration v20 implements the lifecycle ledger; the current integration candidate includes subsequent migrations through schema v27.

## 1. Security objective

A successful API-key mutation must have one durable, tenant-attributed operation record and one corresponding audit event committed in the same database transaction as the key-state mutation. A client retry after a lost response must resolve to the same operation, not silently create a second key or repeat a revoke/rotation.

The protocol must not persist plaintext API tokens, include credential material in audit metadata, or expose encrypted recovery material through operation-status APIs.

## 2. Historical failure mode and implemented correction

Before schema v20, the route could mutate a key and then queue its lifecycle audit event in a separate in-memory buffer. A process crash could leave a key mutation without durable audit evidence. For create and rotate, a crash after commit but before response delivery could also strand a one-time secret that could not be retrieved.

Schema v20 replaces that path in fail-closed mode. The create, revoke, and rotation lifecycle functions commit the key-state mutation, operation record, and linked audit evidence in the same transaction. They use actor-scoped idempotency and request fingerprints; create/rotate credentials are recoverable only through a bounded AES-256-GCM envelope. The legacy non-idempotent `generate_api_key()` and `revoke_api_key()` helpers are disabled when `fail_closed=True`. Exact retries resolve the committed operation instead of generating another credential or repeating the mutation.

This document remains the protocol/design contract. It does not claim independent security approval; the current implementation and regression evidence are tracked in `docs/security-review.md` and the integration PR.

## 3. Operation identity and idempotency

Every create, revoke, and rotate request must carry a caller-generated `Idempotency-Key` header (opaque, bounded length, high entropy). The service derives a one-way idempotency digest; it does not store the raw header.

The unique operation identity is scoped to the authenticated actor. An operation row records:
- operation ID;
- actor key ID, target organization and tenant;
- action and target/replacement key IDs;
- idempotency-key digest;
- canonical request fingerprint;
- committed result and timestamps;
- optional encrypted one-time secret, key version, and recovery expiry.

The canonical fingerprint covers action, target key ID where applicable, and all effective key metadata (organization, project, tenant, scopes, role, and expiry). Reusing an idempotency key with a different fingerprint returns HTTP 409 and does not mutate state.

## 4. Secret recovery without plaintext persistence

Create and rotate generate the credential once. Before the mutation transaction commits, the service encrypts the token with AES-256-GCM using a dedicated recovery key held outside the database (initial deployment contract: a 32-byte key supplied via secret manager/environment, with a key identifier persisted alongside ciphertext). Associated authenticated data binds ciphertext to operation ID, actor, tenant, action, and request fingerprint.

The database stores only nonce, ciphertext, and key identifier. The raw token is never placed in the operation result JSON, audit log, application log, or database in plaintext.

A retry of the *same authorized mutation* with the same idempotency key and identical fingerprint may recover the same token while the bounded recovery window is open (at most 24 hours, and no longer than the key's own expiry). The API refuses recovery at or after expiry; it never regenerates a credential under the same idempotency key. The engine also runs a bounded background purge immediately at startup and every 5 minutes while running (up to ten batches of 100 operations per cycle). The purge clears expired CREATE envelopes and appends `API_KEY_CREATE:RECOVERY_EXPIRED`; for expired pending rotations it disables the replacement, marks the operation `EXPIRED`, clears the envelope, and appends `API_KEY_ROTATE:EXPIRED`. Each state change and audit insert share one database transaction. If the engine is offline or the bounded backlog is larger than one purge cycle, expired ciphertext can remain in the database until a later purge succeeds; the 24-hour guarantee is therefore an API recovery cutoff, not a guarantee of physical deletion at the exact expiry instant. Operation metadata remains queryable internally and the caller must explicitly create a new operation/credential. Recovery-key rotation uses the ordered `SYNAPSE_API_KEY_RECOVERY_KEYS`
environment variable. Its comma-separated `key-id:64-hex` entries are ordered
with the active encryption key first and decrypt-only fallback versions after
it. All engine replicas must receive the complete ring before the active key
is changed. Keep each previous version until no envelope references its key ID
and the purge backlog is drained. Removing a still-needed version makes exact
retries fail closed with a key-version-unavailable error; the service must not
generate a replacement token. The legacy single-key variables remain supported
when the ring is unset or empty.

If the recovery key is unavailable or cannot decrypt a committed operation, the key-management endpoint fails closed and never mints a second credential under the same idempotency key.

## 5. Transaction boundaries

### Create

Within one transaction:
1. Resolve the idempotency key under the authenticated actor and lock/check any existing operation.
2. Reject fingerprint mismatch; return the already-committed operation on exact retry.
3. Generate key ID, secret, and hash; encrypt the secret before persistence.
4. Insert the API-key row.
5. Insert the committed operation row with result metadata and encrypted secret envelope.
6. Insert exactly one `API_KEY_CREATE` audit event linked to the operation ID.
7. Commit, then return the token and operation metadata.

### Revoke

Within one transaction:
1. Resolve/lock the idempotency key and compare the request fingerprint.
2. On a new operation, update only the target key within the authorized organization and record whether it changed state.
3. Insert operation result and one linked `API_KEY_REVOKE` event.
4. Commit and return the stable operation result.

A retry returns the original result. It does not reinterpret an earlier successful revoke as a new mutation.

### Rotate: prepare, prove possession, confirm

Rotation is deliberately two-phase. A one-transaction create+revoke would still risk locking out the caller if the database commit succeeded but the HTTP response containing the replacement secret was lost.

**Prepare transaction**
1. Resolve/lock the idempotency key and compare request fingerprint.
2. For a new operation, verify and lock/check that the target key is active in the authorized organization and tenant.
3. Insert a replacement key with the same effective authority and expiry semantics.
4. Encrypt the replacement token and store its bounded recovery envelope in the operation record.
5. Insert the operation with outcome `PENDING_CONFIRMATION` and one linked `API_KEY_ROTATE:PENDING_CONFIRMATION` audit event.
6. Commit and return the replacement token plus operation ID. The old key remains active.

**Confirmation transaction**
1. Authenticate the request using the replacement token. The manager additionally requires the authenticated key ID to equal the operation's replacement key ID.
2. Lock the original key first, then the operation; verify the expected organization/tenant and pending state.
3. Revoke the old key and transition the operation to `ROTATED`.
4. Clear the encrypted one-time secret envelope and append a second linked `API_KEY_ROTATE:ROTATED` audit event.
5. Commit. Duplicate confirmation is idempotent and returns the already-confirmed result.

If the original key was revoked by another actor before confirmation, the transaction deactivates the replacement, marks the operation `ABORTED`, clears the recovery envelope, and appends `API_KEY_ROTATE:ABORTED`. The API returns a conflict; the revoked original key is not restored.

An exact retry of the prepare request with the same idempotency key and fingerprint returns the same replacement token during the recovery window. If the response was lost, the old key remains active, so the client can retry preparation and then confirm possession. The replacement key is initially given a temporary expiry no later than the recovery deadline; confirmation restores the original expiry semantics recorded in the operation metadata. A new rotation request first locks and inspects any pending rotation for the same target: an unexpired pending operation returns a conflict without creating another replacement; an expired one is revoked, its envelope is cleared, the operation is marked `EXPIRED`, and an expiry audit event is committed before the new prepare. The old key remains active.

## 6. Persistence and database privilege model

Schema v20 introduces an operation table and links lifecycle audit rows to operation IDs. The operation record must be immutable in its identity/fingerprint/action fields; only its lifecycle outcome/timestamp and encrypted-secret fields may change through validated functions. An operation may have multiple audit rows for distinct lifecycle outcomes (for example, rotation prepared and later confirmed).

SQLite uses a single `BEGIN IMMEDIATE` transaction for mutation, operation and audit inserts. Concurrency tests must cover competing idempotency keys and duplicate retries.

PostgreSQL must preserve the existing runtime/admin split:
- runtime must not receive table ownership, superuser, BYPASSRLS or broad DDL rights;
- the operation table is admin-owned, RLS-enabled and FORCE ROW LEVEL SECURITY;
- RLS uses the existing signed transaction-bound organization/tenant context;
- narrowly scoped SECURITY DEFINER functions (migration-owned, `search_path=pg_catalog`, no PUBLIC EXECUTE) perform atomic key + operation + audit writes;
- function arguments are validated and all tenant/org checks are performed inside the database boundary;
- operation lookup and recovery are similarly tenant-scoped and actor-bound;
- startup validation checks table owner, RLS flags, policy expression, function owner/path/ACL, and exact runtime privileges.

Do not grant runtime direct read access to encrypted-secret columns. Prefer dedicated functions that return only metadata or the encrypted envelope to the same actor after validating the signed context; plaintext decryption remains in the application process.

## 7. Failure and recovery semantics

| Failure point | Required state |
|---|---|
| Before transaction | No operation, key mutation or audit row |
| During key insert/update | Full rollback |
| During operation insert | Full rollback |
| During audit insert | Full rollback |
| During commit with confirmed rollback | No mutation; retry may execute |
| Commit outcome uncertain | Resolve by actor + idempotency digest before retry; never create a second operation |
| After commit, before HTTP response | Exact retry returns the committed result and same token within recovery window |
| Recovery key missing/invalid | No new mutation; fail closed |
| Secret recovery window expired | Metadata-only result; never regenerate under same idempotency key |

Each write path must distinguish a verified rollback from an unknown commit outcome. Connection loss during commit must be resolved by a fresh connection and idempotency lookup before reporting failure or retrying the mutation.

## 8. Test matrix

Both backends must cover:
- same idempotency key + same request returns one operation and one key;
- same idempotency key + changed payload returns 409 with no mutation;
- concurrent duplicate requests create exactly one operation/key and one audit event;
- cross-organization reuse cannot inspect or mutate another actor's operation;
- create/revoke/rotate mutation and audit event commit or roll back together;
- injected failures before/after each insert/update and at commit;
- simulated process restart followed by exact retry;
- encrypted token round-trip; ciphertext tamper, wrong AAD, missing key and expired recovery all fail closed;
- status lookup never returns token, nonce, ciphertext or recovery key material;
- audit rows contain no token, token hash, encryption key or ciphertext;
- rotation never leaves both old and replacement keys active after commit, nor revokes the old key if replacement creation rolls back;
- retention clears ciphertext but preserves immutable operation/audit metadata.

PostgreSQL tests must additionally exercise RLS under forged GUC, wrong tenant/org, runtime-role direct table access, SECURITY DEFINER owner/search-path/PUBLIC EXECUTE checks, and admin-role maintenance operations.

## 9. Administrative and maintenance-path audit

The implementation author has completed a source-level review of the current bootstrap,
key lifecycle, audit read/export/prune, role-provisioning, expiry, and cleanup paths.
Regression tests cover system-principal separation, idempotent mutation, cross-tenant
access, expiry/confirmation races, and forced-RLS ownership. This is not independent
assurance; the reviewer who did not author the implementation must repeat and challenge
this analysis before release.

- root/bootstrap key creation and environment master-key validation/revocation;
- direct `SecurityManager.generate_api_key`, `revoke_api_key`, and `list_api_keys` call sites;
- audit read/export/prune authorization and actor/tenant attribution;
- migrations, retention jobs, cleanup, bulk revocation and support tooling;
- runtime/admin role membership and privileges on all key/operation/audit tables;
- operation-secret retention and key-version rotation.

Maintenance mutation must either use the same operation/audit transaction protocol or be explicitly recorded as a privileged system operation with a durable audit row.

## 10. Rollout and release gates

1. Apply schema v20 using the configured migration/admin identity; runtime startup fails closed if v20 is absent or its ACL/RLS/function validation fails.
2. Provision the recovery-key secret before enabling create/rotate recovery.
3. Deploy code in compatibility mode only after migrations are present; mutation routes must not fall back to the old buffered lifecycle audit path.
4. Verify SQLite and PostgreSQL crash/retry suites plus the full CI matrix.
5. Obtain an independent security review from a reviewer who did not author this implementation. Do not merge or release on the basis of author self-review alone.

This document is the design contract. Any deviation must be recorded explicitly with threat analysis and updated tests before implementation is considered complete.
