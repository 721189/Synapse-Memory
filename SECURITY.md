# Security Policy

## Reporting a Vulnerability

We take the security of the Synapse Cognitive Substrate seriously. If you discover or suspect a security vulnerability, **please do not open a public GitHub issue**. Publicly disclosing flaws puts all downstream production deployments at risk.

Instead, please report vulnerabilities through one of our private channels:

1. **GitHub Private Vulnerability Reporting (Preferred)**: Navigate to the [Security Advisories page](https://github.com/721189/Synapse-Memory/security/advisories) and select **"Report a vulnerability"** to open a confidential discussion directly with the core maintainers.
2. **Dedicated Security Contact**: Send a detailed report directly to:
   - **`singhshivam20009@gmail.com`**
   - For sensitive cryptographic or multi-tenant isolation vulnerabilities, please include reproduction steps, expected vs. actual behavior, and affected versions.

### What to Include
To help us triage and resolve the issue quickly, please include:
- A description of the vulnerability and its potential impact.
- Step-by-step reproduction instructions or a minimal Proof-of-Concept (PoC) script.
- Affected versions, OS, Python/Node runtime environment, and dependency tree.
- Any suggested mitigations or candidate patches.

### Response Timelines
- **Initial Acknowledgment**: Within 24â€“48 hours.
- **Triage & Severity Assessment**: Within 5 business days.
- **Coordinated Patch & Public Advisory**: Target within 30 days of confirmed reproduction, following standard Coordinated Vulnerability Disclosure (CVD) practices.

## Supported Versions

| Version | Status | Guidance |
| :--- | :--- | :--- |
| `1.5.2` (current published SDK) | Current release; pre-production caveats remain | Published to PyPI on 2026-12-07 under Apache 2.0. The release workflow verifies package build, metadata/version consistency, fresh-environment installation, and trusted publishing. Workload-specific validation, an independent security review, and customer usage remain outstanding. |
| `1.4.0` | Legacy; original artifact terms remain in force | This published artifact retains the proprietary terms included at release. The later Apache 2.0 licensing change does not apply retroactively. Review its release notes before upgrading. |
| `1.3.x` | Legacy | Superseded by later releases. Review the release notes and deployment prerequisites before upgrading. |
| `1.2.x` | Legacy | No new feature work; upgrade only after checking the release notes and deployment prerequisites. |
| `0.1.x` | Legacy | Critical fixes only where feasible. |
| `< 0.1.0` | End of life | Upgrade after reviewing schema/data migration requirements. |

## Security Architecture & Best Practices

1. **Cryptographic Key Management**:
   - Never commit `SYNAPSE_ENCRYPTION_KEY` or other encryption secrets to source control.
   - Production processes (`NODE_ENV=production`) fail closed unless an explicit encryption key is supplied through `SYNAPSE_ENCRYPTION_KEYS`, `SYNAPSE_ENCRYPTION_KEY`, `SYNAPSE_ENCRYPTION_KEY_B64_FILE`, or a configured KMS provider. An empty or unreadable configured key file is a startup error; production never reads or generates the local `.synapse_key` development fallback.
   - The implemented KMS loader hooks are AWS KMS and HashiCorp Vault; a controlled secret-file loader is also available. Install the corresponding optional provider dependency and validate its credentials/permissions during deployment.
   - The local `SYNAPSE_KEY_FILE` / `.synapse_key` fallback is development-only. Restrict its permissions (`chmod 600`) and persist it across development restarts.
   - Back up production key material separately from data; key loss can make ciphertext unrecoverable (see `docs/backup-recovery.md`).
2. **Multi-Tenant Memory Isolation (PostgreSQL â€” proven, not assumed)**:
   - In shared cluster deployments, always enforce tenant boundary verification in API gateways.
   - The engine applies `ENABLE` + `FORCE ROW LEVEL SECURITY` and a
     `tenant_isolation_policy` on `memories`. Every tenant table delegates
     `USING` and `WITH CHECK` to `public.synapse_tenant_context_valid(tenant_id)`.
     A raw `app.current_tenant` GUC is never an identity or authorization proof;
     missing, empty, malformed, forged, or replayed context returns no rows and
     rejects writes (fail closed).
   - **Required production topology — migrate-then-run:** the bootstrap
     superuser, schema-migration role, and runtime role must be distinct. Use the
     bootstrap DSN only to install extensions and provision roles; use the
     non-superuser migration DSN for DDL; use the DML-only runtime DSN for traffic.
     ```bash
     # Keep role passwords in a mode-0600 libpq passfile, not in DSNs.
     install -m 600 /dev/null "$HOME/.pgpass"
     cat > "$HOME/.pgpass" <<'EOF'
     host:5432:db:postgres:<bootstrap-password>
     host:5432:db:synapse_admin:<migration-password>
     host:5432:db:synapse_app:<runtime-password>
     EOF
     export PGPASSFILE="$HOME/.pgpass"
     # Three distinct roles; URLs contain usernames but no passwords.
     export SYNAPSE_BOOTSTRAP_DATABASE_URL="postgresql://postgres@host:5432/db?sslmode=verify-full"
     export SYNAPSE_MIGRATION_DATABASE_URL="postgresql://synapse_admin@host:5432/db?sslmode=verify-full"
     export SYNAPSE_API_KEY="<generated-root-api-key>"
     export SYNAPSE_ENCRYPTION_KEY="<generated-fernet-key>"
     export SYNAPSE_TENANT_CONTEXT_HMAC_KEY="$(openssl rand -hex 32)"
     export SYNAPSE_ADMIN_DB_PASSWORD="<migration-password>"
     export SYNAPSE_APP_DB_PASSWORD="<runtime-password>"
     # Production PostgreSQL: require CA and hostname verification on every DSN.
     export SYNAPSE_REQUIRE_DB_TLS=true
     python scripts/provision_db_roles.py \
       --runtime-role synapse_app --admin-role synapse_admin \
       --runtime-password "$SYNAPSE_APP_DB_PASSWORD" \
       --admin-password "$SYNAPSE_ADMIN_DB_PASSWORD" --apply-migrations

     # The engine then uses only the runtime DSN:
     export DATABASE_URL="postgresql://synapse_app@host:5432/db?sslmode=verify-full"
     export SYNAPSE_APPLY_DB_SCHEMA=false
     ```
     The script installs pgvector/pg_trgm/pgcrypto using the bootstrap connection, creates
     the roles, applies schema through SYNAPSE_MIGRATION_DATABASE_URL, creates
     the auth schema/root key, then reapplies runtime DML grants. It rejects a
     configuration where bootstrap and migration roles are the same.
   
   - The runtime role must authenticate directly as the configured runtime login:
     startup requires both PostgreSQL `session_user` and `current_user` to equal
     that role. Startup also verifies `NOSUPERUSER`, `NOBYPASSRLS`,
     `NOCREATEROLE`, `NOCREATEDB`, `LOGIN`, `NOINHERIT`, `NOREPLICATION`,
     non-ownership of tenant tables, no schema `CREATE`, no forbidden table
     privileges, and **no direct or indirect role memberships** (which could
     enable `SET ROLE` even with `NOINHERIT`). The provisioner and engine both
     verify the least-privilege contract.
   - Production API processes using PostgreSQL (`pgvector` or `auto` with a
     configured database URL) default to and require
     `SYNAPSE_APPLY_DB_SCHEMA=false`: schema DDL/migrations run separately under
     the migration role, and API traffic connects with the DML-only runtime DSN.
   - Production PostgreSQL connections require `sslmode=verify-full` on the
     runtime, bootstrap, and migration DSNs. This verifies both the certificate
     chain and server hostname; `sslmode=require` and `verify-ca` are insufficient.
     Set `sslrootcert` to the trusted CA bundle path for private database CAs, or
     install the CA in the system trust store. The Helm engine enforces this by
     default. The single-host Compose stack explicitly disables the check only
     for its private bridge-network PostgreSQL service; do not copy that exception
     to a remote or shared database deployment. `SYNAPSE_REQUIRE_DB_TLS` defaults
     to true when `NODE_ENV=production`; set it false only for an isolated trusted
     network with an accepted compensating control.
   - Production Redis connections require `rediss://`. The Redis client is
     configured with certificate and hostname verification, and URL query
     parameters that disable either check are rejected. `SYNAPSE_REQUIRE_REDIS_TLS`
     defaults to true when `NODE_ENV=production`; set it false only for an
     isolated trusted network with an accepted compensating control. Helm uses
     `rediss://` and enforces this policy. The single-host Compose stack opts out
     only for its private bridge-network Redis service; do not copy that exception
     to remote or shared Redis deployments.
     Explicitly enabling in-process schema bootstrap in production PostgreSQL
     fails startup. Production SQLite keeps its normal schema initialization.
     The runtime process refuses to start with a missing/incompatible schema
     rather than silently falling back to an in-memory cache.
   - Fail-closed mode also refuses to start if the PostgreSQL driver is missing;
     it cannot silently convert a PostgreSQL deployment into the offline cache.
   - **Signed tenant-context RLS (schema migration v13):**
     Every tenant-scoped table (`memories`, agent-run summaries/events, receipt heads/receipts, and subject-erasure tombstones) uses the database verifier `public.synapse_tenant_context_valid(tenant_id)` in both `USING` and `WITH CHECK`. A raw `app.current_tenant` GUC is not an identity and cannot grant access.
     - **Assertion construction:** The application signs a canonical message containing the database name, authenticated PostgreSQL login, backend PID, current transaction ID, and tenant ID using HMAC-SHA256.
     - **Database verification:** A `SECURITY DEFINER` function with a fixed `search_path` recomputes the signature using a 32-byte key stored in `synapse_private.tenant_context_keys`. The runtime role can execute the verifier but has no schema or table access to the key.
     - **Forgery and replay resistance:** Changing the tenant GUC invalidates the signature. Reusing a captured signature on another backend or in a later transaction also fails. Missing, malformed, unavailable, or mismatched context returns false (fail closed).
     - **Administrative cross-tenant access:** The verifier grants unscoped access only when the authenticated PostgreSQL session login is the configured migration/admin role and the explicit admin-bypass setting is enabled. The runtime role has no direct or indirect role membership that would permit `SET ROLE` into a privileged role; startup checks `session_user` as well as `current_user`.
     - **Required secret:** Set `SYNAPSE_TENANT_CONTEXT_HMAC_KEY` to exactly 64 hexadecimal characters (32 random bytes), generated for example with `openssl rand -hex 32`. The same value must be injected into every engine replica and the schema-migration process. Never commit it. The database stores a protected copy; startup fails if the configured value does not match. Do not rotate it without a coordinated maintenance migration and simultaneous application rollout.
     - **Migration-role database privilege:** The bootstrap provisioner grants `CREATE` on the current database to the configured migration/admin role so it can own the private `synapse_private` schema. The runtime role does not receive database-level `CREATE`; provisioning verifies that boundary.
     - **Required extension:** Install PostgreSQL `pgcrypto` as part of bootstrap provisioning alongside `vector` and `pg_trgm`.

    - **API-key and auth-audit isolation (schema migration v14):**
      - The runtime role receives no table-level or column-level privileges on `public.api_keys`. It cannot enumerate, insert, update, revoke, or delete key rows through raw SQL.
      - Authentication uses a narrowly scoped `SECURITY DEFINER` exact-SHA-256-hash lookup. The function returns matching key metadata but never returns the stored hash; API tokens are generated from 256 bits of randomness.
      - Key creation, last-used updates, revocation, and listing run through migration-role-owned functions with fixed `search_path = pg_catalog`. Listing is bound to a signed organization scope; global listing requires an explicit signed wildcard scope from an authorized platform administrator.
      - A key with `tenant_id="*"` can select any tenant only when the request supplies an explicit tenant ID. Issuing that cross-tenant binding is reserved to the canonical `platform_admin`; organization administrators cannot mint or rotate wildcard-bound keys. PostgreSQL enforces the same boundary by requiring a signed wildcard context in both the v14 and v15 key-creation function definitions. A wildcard tenant binding does not itself grant key-management or audit scopes.
      - `public.auth_audit_logs` uses signed tenant RLS. The runtime role receives only `SELECT` and `INSERT`; direct `UPDATE` and `DELETE` are revoked. Retention deletion runs through a narrow function that rechecks signed tenant scope for each row. Retention cutoffs reject NaN and infinite values at the API, store, and SQL layers; negative windows retain the legacy zero-day behavior.
      - Unauthenticated invalid/missing-token events use a bounded function that requires a signed wildcard context and accepts only those two outcomes. It cannot accept a caller-selected tenant, key ID, or metadata; such rows have a NULL tenant.
      - Platform-wide API-key administration and infrastructure/system audit access are distinct: the `org_root/proj_root` platform-admin binding can administer keys globally, but it does not thereby receive global audit access. Global audit reads/retention remain restricted to system principals.
      - Startup verifies migration-role ownership, RLS enablement with the expected owner-bypass mode, exactly one expected policy per table, fixed-search-path SECURITY DEFINER function ownership/grants, no PUBLIC function execution, and no table/column privileges (including TRUNCATE, REFERENCES, or TRIGGER) that widen runtime access.
      - PostgreSQL schema creation and root-key bootstrap are admin-only: a non-validation startup must connect directly as the configured migration role. The runtime role must use validate_schema_only mode after migration.
      - The v14 migration verifies that `SYNAPSE_TENANT_CONTEXT_HMAC_KEY` matches the key already held in `synapse_private.tenant_context_keys`; changing that value requires coordinated rotation.
      - **Subject-reference key continuity (schema migration v16):** the new `public.subject_ref_key_bindings` table stores tenant-scoped HMAC fingerprints of configured key-version bytes, keyed by the independent tombstone key. The runtime role receives only SELECT/INSERT under signed tenant RLS; direct UPDATE/DELETE are revoked. Verify all historical key material before the first v16 rollout; adding a new key version is the supported rotation path.
      - The migration runner validates the recorded name for every known applied schema version before applying anything else. A version/name mismatch (including the former competing v14 subject-key migration) fails closed; do not edit the ledger or mark migrations applied manually without a reviewed recovery plan.
      - This database-role/RLS boundary is PostgreSQL-specific. SQLite retains application-level authorization and relies on strict OS file permissions, encrypted backups, and protection of the database file; SQLite does not provide equivalent per-role SQL isolation.
     - **Structural controls:** The runtime role must still have `FORCE ROW LEVEL SECURITY`, `NOSUPERUSER`, `NOBYPASSRLS`, no table ownership, and no privileged role memberships. The engine and provisioning script verify these properties.
   - Isolation is regression-tested with the **actual runtime role** (not an admin/DBA), over raw
     SQL and through the engine store: cross-tenant reads/writes, missing/forged/replayed
     context, login identity, role attributes and memberships, DDL/`TRUNCATE` denial,
     and tenant-scoped delete. See `tests/test_pgvector_integration.py::TestRuntimeRoleIsolation`,
     the startup-guard regressions in `tests/test_pgvector.py`, and the offline
     provisioning-contract tests in `tests/test_db_role_provisioning.py`.
3. **Data Protection Model (combined protection)**:
   | Layer | `content` column | `content_plain` | tsvector / embeddings | Volume/Database |
   |---|---|---|---|---|
   | Storage | Fernet field-encrypted (AES-128-CBC + HMAC-SHA256) | Stored plaintext search projection (written alongside `content` at ingest; readable by design for lexical/FTS search) | Readable search derivative (tsvector built from `content_plain`; embedding vectors) | Full disk / managed-DB encryption |
   | Access | Requires key (KMS/Vault / local key file) | Always readable (search projection) | Always readable | Operator-enforced |
   | Use case | Regulated data at rest | Full-text & vector search only | Obfuscated retrieval | At-rest coverage |
   | Notes | `content_plain` is stored plaintext â€” database dumps and backups expose it; protect with DB access controls + volume encryption, not field encryption | | | |
   - Volume/database encryption must be enabled by the operator for at-rest coverage.
   - **Database dump exposure:** `pg_dump` / logical backups expose `content_plain`, `search_vector`, and `embedding` in readable form; only `content` is Fernet ciphertext. Treat dumps as regulated-data artifacts: encrypt at rest, restrict restore access, and never ship dumps to untrusted environments. Encryption keys must be backed up separately from data (key loss = unrecoverable ciphertext; see `docs/backup-recovery.md`).
4. **Model & Ingestion Sanitization**:
   - Run untrusted third-party prompts through the built-in PII and prompt injection quarantine scrubber (`/api/security/scrub`) before indexing into cognitive graphs.
5. **Operational Security**:
   - Auth failures return generic messages (no internal reason leakage); audit log retains detail.
   - Rate limiting is in-process by default; set `REDIS_URL` for cluster-wide enforcement across replicas.
    - Use the durable API-key lifecycle protocol below. Create, revoke, and
      rotate require the same `Idempotency-Key` on retries. Rotation is
      prepare/confirm: keep the original key active until the exact replacement
      credential proves possession; only the confirmation transaction revokes
      the original key.


## Durable API-key lifecycle operations

API-key create, revoke, and rotate require an `Idempotency-Key` header (16–200
printable characters). Reuse the exact same header after a timeout or 503; do
not generate a new value until the prior operation has been resolved. The
database persists the key mutation, operation record and lifecycle audit row in
one transaction. Reusing the same key with a different request is rejected.

Rotation uses a prepare/confirm flow. Prepare returns a replacement credential
and operation ID while leaving the old key active. The caller must use the
replacement credential to call
`POST /api/auth/keys/operations/{operation_id}/confirm`. Confirmation revokes
the old key and writes a second audit event atomically. If the prepare response
is lost, retry with the same Idempotency-Key to recover the same replacement
credential during the recovery window. Unconfirmed replacements have a
maximum 24-hour validity window. A bounded background worker purges expired
create envelopes and expires pending rotations at startup and every five minutes
while the engine is running. During an outage or purge backlog, physical cleanup
may occur later; expiry blocks API recovery but is not exact-time byte deletion.

Prefer `SYNAPSE_API_KEY_RECOVERY_KEYS` for versioned recovery-key rotation.
Its value is an ordered, comma-separated list of `key-id:64-hex` entries; for
example, `v2:<64-hex-new>,v1:<64-hex-previous>`. The first entry encrypts new
one-time response envelopes. All listed versions can decrypt envelopes whose
stored `secret_key_id` matches that entry. Deploy the ring to every engine
replica before changing the first (active) entry. Retain previous versions
until their envelopes have been physically purged and the cleanup backlog is
drained; expiry blocks recovery but does not guarantee immediate physical
deletion while the engine is offline.

The legacy `SYNAPSE_API_KEY_RECOVERY_KEY` (32-byte/64-hex secret) and
`SYNAPSE_API_KEY_RECOVERY_KEY_ID` remain supported when the new ring is unset
or empty. Never remove an old key version while any operation may still require
it: missing versions fail closed and the service never mints a replacement token
for the same idempotency key. Never put recovery key material in source control
or logs.

## Operational limits you must plan for

These are deliberate, documented trade-offs — not bugs. Size your deployment
against them.

| Limit | Behaviour | How to tighten |
|---|---|---|
| **Revocation across replicas** | `revoke_api_key()` evicts the local cache immediately. Other replicas re-read the database at most `SYNAPSE_AUTH_REVALIDATE_SECONDS` (default **5s**) later, because cached keys are periodically revalidated. | Set `SYNAPSE_AUTH_REVALIDATE_SECONDS` to 0.5 for near-immediate propagation (costs one key lookup per request per replica). |
| **Audit durability** | In production/fail-closed mode, each authentication/access audit row emitted by `SecurityManager` is synchronously committed before the audit call returns. If the audit write cannot be committed, the API returns a sanitized HTTP 503. Authentication failures happen before route work, but an audit write after a memory mutation can fail after that mutation has committed; in those cases the HTTP response reports an unknown outcome, not rollback. Inspect current state before retrying. A crash before the audit commit completes can still interrupt an in-flight request; the guarantee is commit-before-acknowledgement, not a transaction spanning arbitrary application side effects. Unauthenticated failure events remain subject to the documented per-IP rate-limit/audit caps. Non-fail-closed deployments retain the process-local batch buffer, so unflushed rows can be lost on abrupt termination. API-key create/revoke/rotate and audit-retention pruning continue to persist their linked audit evidence in the same transaction as the mutation. | Enable the documented fail-closed production configuration. Use a separate protected log sink or export pipeline when independent retention, tamper resistance, or archival is required; a database commit alone does not provide those properties. |
| **Per-IP state** | Failure windows and audit caps are bounded (`_MAX_TRACKED_IPS`, 8192 sources) and expire with the rate-limit window. | Lower the cap if you front the engine with a known number of proxies; ensure `X-Forwarded-For` is set by a trusted proxy, otherwise all traffic shares one bucket. |
| **Searchable plaintext** | `content_plain` (and the tsvector built from it) is plaintext so lexical search works. A database dump exposes memory text. | `SYNAPSE_STORE_SEARCHABLE_PLAINTEXT=false` stores no plaintext and disables lexical/FTS matching. |
| **Deterministic embeddings** | The hash provider is not semantic; production refuses to start with it unless `SYNAPSE_ALLOW_DETERMINISTIC_EMBEDDING=true`. | Use `gemini`, `openai` or `sentence-transformers`; `/readiness` reports `embedding_is_semantic`. |
| **Per-tenant corpus size** | Ingest and pruning are O(n) in the tenant/category set; the default cap is 50 records. | See `docs/capacity.md`. Large tenants need SQL-side candidate selection, which is not implemented yet. |

## Assurance status (be explicit with customers)

- **Independent security review: not yet performed.** The threat model below is
  the maintainers' own; do not treat it as third-party assurance.
- **Load and outage behaviour** is covered by `tests/test_load_resilience.py`
  (parallel writers/readers, database interruption, restart durability) — these
  run against SQLite and a live pgvector instance in CI.
- **Backup/restore** is covered by `tests/test_backup_restore_drill.py`; rehearse
  it against YOUR storage before relying on it.
- **Deployment wiring** is covered by `scripts/deploy_smoke.py` (real Compose
  stack, authenticated write/read, teardown).
- **Performance numbers**: see `docs/capacity.md`. Measure at your workload size
  before making latency/throughput claims; only `sdk/python/benchmark/` results
  committed to the repo count as evidence.
