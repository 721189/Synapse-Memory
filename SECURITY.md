# Security Policy

## Reporting a Vulnerability

We take the security of the Synapse Memory project seriously. If you discover or suspect a security vulnerability, **please do not open a public GitHub issue**. Publicly disclosing flaws puts all downstream production deployments at risk.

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

The published SDK version and the repository's current source revision are
separate identifiers. The source tree may contain changes made after the
latest PyPI release; verify the exact package version or image tag deployed.

| Version | Status | Guidance |
| :--- | :--- | :--- |
| `1.5.2` (current published SDK) | Current published release; pre-production caveats remain | Published to PyPI on 2026-12-07 under Apache 2.0. The current `main` source contains later unreleased commits; do not assume every source-tree fix is in the 1.5.2 wheel. Workload-specific validation, an independent security review, and customer usage remain outstanding. |
| `1.4.0` | Legacy; original artifact terms remain in force | This published artifact retains the proprietary terms included at release. The later Apache 2.0 licensing change does not apply retroactively. Review its release notes before upgrading. |
| `1.3.x` | Legacy | Superseded by later releases. Review the release notes and deployment prerequisites before upgrading. |
| `1.2.x` | Legacy | No new feature work; upgrade only after checking the release notes and deployment prerequisites. |
| `0.1.x` | Legacy | Critical fixes only where feasible. |
| `< 0.1.0` | End of life | Upgrade after reviewing schema/data migration requirements. |

## Security Architecture & Best Practices

1. **Cryptographic Key Management**:
   - Never commit `SYNAPSE_ENCRYPTION_KEY` to source control.
   - Use dedicated KMS/Vault providers (AWS KMS, GCP Cloud KMS, HashiCorp Vault) to inject 32-byte Fernet keys into containers at runtime.
   - Ensure secure file permissions (`chmod 600 .synapse_key`) when using local filesystem fallback keys.
   - Back up the key separately from data; key loss = unrecoverable ciphertext (see `docs/backup-recovery.md`).
2. **Multi-Tenant Memory Isolation (PostgreSQL â€” proven, not assumed)**:
   - In shared cluster deployments, always enforce tenant boundary verification in API gateways.
   - The engine applies `ENABLE` + `FORCE ROW LEVEL SECURITY` and a `tenant_isolation_policy`
     on `memories`. RLS is permissive-by-role: a query is filtered by
     `app.current_tenant`, and an empty context returns **zero rows** (fail closed).
   - **Required production topology — migrate-then-run:** the bootstrap
     superuser, schema-migration role, and runtime role must be distinct. Use the
     bootstrap DSN only to install extensions and provision roles; use the
     non-superuser migration DSN for DDL; use the DML-only runtime DSN for traffic.
     ```bash
     # Three distinct roles/passwords.
     export SYNAPSE_BOOTSTRAP_DATABASE_URL="postgresql://postgres:<bootstrap-password>@host:5432/db"
     export SYNAPSE_MIGRATION_DATABASE_URL="postgresql://synapse_admin:<migration-password>@host:5432/db"
     export SYNAPSE_API_KEY="<generated-root-api-key>"
     export SYNAPSE_ENCRYPTION_KEY="<generated-fernet-key>"
     export SYNAPSE_ADMIN_DB_PASSWORD="<migration-password>"
     export SYNAPSE_APP_DB_PASSWORD="<runtime-password>"
     python scripts/provision_db_roles.py \
       --runtime-role synapse_app --admin-role synapse_admin \
       --runtime-password "$SYNAPSE_APP_DB_PASSWORD" \
       --admin-password "$SYNAPSE_ADMIN_DB_PASSWORD" --apply-migrations

     # The engine then uses only the runtime DSN:
     export DATABASE_URL="postgresql://synapse_app:<runtime-password>@host:5432/db"
     export SYNAPSE_APPLY_DB_SCHEMA=false
     ```
     The script installs pgvector/pg_trgm using the bootstrap connection, creates
     the roles, applies schema through SYNAPSE_MIGRATION_DATABASE_URL, creates
     the auth schema/root key, then reapplies runtime DML grants. It rejects a
     configuration where bootstrap and migration roles are the same.
   
   - The runtime role is verified to be **NOT a superuser, NOT `BYPASSRLS`, NOT the table
     owner, has no schema `CREATE`/`TRUNCATE`/`REFERENCES`/`TRIGGER`**, and is **not a member
     of the migration role**. The script exits non-zero if any of that is untrue.
   - Because a non-owner role cannot run DDL, the engine must be started with
     `SYNAPSE_APPLY_DB_SCHEMA=false`. It then refuses to start if `memories` is missing
     rather than silently falling back to in-memory storage.
   - **Row-Level Security (RLS) Policy Mechanics (schema v7):**
     The PostgreSQL RLS policy `tenant_isolation_policy` on `memories`, `agent_runs`, and `agent_run_events` enforces tenant isolation:
     `tenant_id = NULLIF(current_setting('app.current_tenant', true), '') AND tenant_id IS NOT NULL`
     with identical `USING` and `WITH CHECK` clauses.
     - **Reads (`SELECT`):** Rows belonging to other tenants (or all rows if `app.current_tenant` is empty/unset) are filtered out by the `USING` clause, returning zero unauthorized rows.
     - **Writes (`INSERT`/`UPDATE`):** Any attempt to insert or update a row with a mismatched `tenant_id` violates the `WITH CHECK` clause and fails closed by raising SQLSTATE `42501` (`InsufficientPrivilege`).
     - **Administrative Cross-Tenant Access:** Intentional cross-tenant administrative operations (e.g. maintenance `clear_memories()`, corpus re-embedding) require both that the database session user is the configured admin role (`current_user = '<admin_role>'`) AND that an explicit bypass setting is enabled (`current_setting('app.admin_bypass_rls', true) = 'on'`). A non-empty tenant GUC alone never grants cross-tenant access. Runtime roles (`synapse_app`) are structurally denied from using this bypass.
     - **Limitations:** RLS enforcement relies on the runtime connection having `FORCE ROW LEVEL SECURITY`, `NOSUPERUSER`, `NOBYPASSRLS`, and not owning the `memories` table. The engine validates these structural invariants on startup when `apply_schema=false`.
   - Isolation is regression-tested with the **actual runtime role** (not an admin/DBA), over raw
     SQL and through the engine store: cross-tenant reads, missing context, cross-tenant
     writes, DDL/`TRUNCATE` denial, and tenant-scoped delete. See
     `tests/test_pgvector_integration.py::TestRuntimeRoleIsolation` plus the offline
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
4. **Input handling and PII masking**:
   - `/api/security/scrub` is a best-effort regex-v2 masking helper for selected common patterns. It is not a prompt-injection detector, quarantine system, complete DLP product, or security boundary. It can miss sensitive data and can also redact ordinary text. Do not submit secrets on the assumption that every occurrence will be found; apply application-specific validation and redaction before indexing.
5. **Operational Security**:
   - Auth failures return generic messages (no internal reason leakage); audit log retains detail.
   - Rate limiting is in-process by default; set `REDIS_URL` for cluster-wide enforcement across replicas.
   - Rotate API keys via create â†’ migrate â†’ revoke; revoke takes effect immediately.


## Operational limits you must plan for

These are deliberate, documented trade-offs — not bugs. Size your deployment
against them.

| Limit | Behaviour | How to tighten |
|---|---|---|
| **Revocation across replicas** | `revoke_api_key()` evicts the local cache immediately. Other replicas re-read the database at most `SYNAPSE_AUTH_REVALIDATE_SECONDS` (default **5s**) later, because cached keys are periodically revalidated. | Set `SYNAPSE_AUTH_REVALIDATE_SECONDS` to 0.5 for near-immediate propagation (costs one key lookup per request per replica). |
| **Audit durability** | Ordinary audit events are buffered in process memory. A batch is flushed when it reaches 50 entries or when the 2-second threshold has elapsed **and another event is appended**; there is no independent timer. `SecurityManager.close()` attempts a final flush during graceful shutdown. SIGKILL, process crash, or power loss can lose a pending batch. The API-key create/revoke/rotate endpoints are a deliberate exception: they write the key mutation, operation-ledger row, and linked audit row in one database transaction, and return success only after the commit path resolves. | For ordinary HTTP audit events, a success response is not proof of durable commit; export to a durable sink when required. For key create/revoke/rotate, require an `Idempotency-Key` and reuse the same value after a timeout/503. Create/rotate recovery secrets are AES-256-GCM encrypted and recoverable for at most 24 hours; after expiry they are not regenerated. The rotation flow is prepare/confirm, and the old key remains active until the replacement proves possession. See the [API-key lifecycle runbook](docs/ops-runbook.md#4a-api-key-rotation-prepare--confirm). The candidate implementation still requires independent security review before being treated as production-approved. |
| **Per-IP state** | Failure windows and audit caps are bounded (`_MAX_TRACKED_IPS`, 8192 sources) and expire with the rate-limit window. | Lower the cap if you front the engine with a known number of proxies; if traffic is behind a proxy, configure Uvicorn/ingress proxy-header trust correctly so `request.client.host` reflects the real client; do not trust spoofable forwarded headers from arbitrary sources. |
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
