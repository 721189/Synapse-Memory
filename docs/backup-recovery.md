# Backup, Restore, Retention & Key Recovery

Supported configuration: PostgreSQL + pgvector (production), SQLite (development and local use).

## 1. What must be recoverable

A usable restore requires the database and the exact key material used by that database. Back up these items through protected, access-controlled secret-management procedures:

1. **Database data** — PostgreSQL custom-format dump (pg_dump -Fc) or a supported volume snapshot. SQLite deployments need a consistent database backup, not an ad-hoc copy while writes are active.
2. **Content encryption keyring** — the exact ordered `SYNAPSE_ENCRYPTION_KEYS` (or legacy `SYNAPSE_ENCRYPTION_KEY`) needed to decrypt every stored field. Preserve active and fallback keys alongside backups until no retained database or WAL/PITR copy depends on them.
3. **Subject-reference keyring** — SYNAPSE_SUBJECT_REF_KEYS and SYNAPSE_SUBJECT_REF_CURRENT_VERSION, including every retained historical key version required to find existing rows.
4. **Stable tombstone key** — SYNAPSE_SUBJECT_TOMBSTONE_KEY. This key must remain stable for the lifetime of erasure blocks. Losing or replacing it without a controlled migration can make tombstones undiscoverable and allow previously erased subjects to be reintroduced.
5. **Receipt-signing key** — SYNAPSE_ERASURE_SIGNING_KEY_ID and SYNAPSE_ERASURE_SIGNING_KEY, protected separately from application data. Restore the active private key only to trusted signing services.
6. **PostgreSQL tenant-context HMAC key** — the exact `SYNAPSE_TENANT_CONTEXT_HMAC_KEY` value (32 random bytes encoded as 64 hexadecimal characters). It is required for signed tenant RLS, subject-attribution deletion authorization, the v22 guarded trace-deletion function, the v23 guarded trace-evidence erasure function, and the v24 trace-metadata trigger's signed tenant check, and the v25 unattributed-audit helper's authenticated-call check. The database dump contains the protected verifier-side copy, but the application also needs the matching environment secret to sign tenant and transaction assertions. Restore the original value to the migration process and every engine replica before serving traffic; do not generate a replacement key on restore.
7. **Historical receipt-verification public keys** — retain public keys and key IDs for every signing key whose receipts must remain verifiable. Public keys are not secret, but their provenance and key-ID mapping must be protected against substitution.

Never store database dumps and all corresponding secrets together in a Git repository or a single unprotected location. Maintain tested recovery access without making secrets available to ordinary application operators.

## 2. Backup procedure

Example PostgreSQL dump:

~~~bash
pg_dump -Fc -U synapse_admin -h <host> synapse_cognitive > synapse_$(date +%F).dump
~~~

Back up the required secret material using your approved secret manager and backup process. Do not print secret values in CI logs, shell history, issue comments, or support bundles.

## 3. Restore drill

Restore into a clean, isolated target:

~~~bash
createdb -U synapse_admin synapse_restored
pg_restore -U synapse_admin -d synapse_restored synapse_YYYY-MM-DD.dump
export DATABASE_URL=postgresql://synapse_admin:***@host:5432/synapse_restored
# Restore the required secrets from the approved secret manager.
# Start the engine, apply pending migrations, then verify readiness and reads.
~~~

After restore, verify the migration ledger:

~~~sql
SELECT version, name FROM schema_migrations ORDER BY version;
~~~

The drill creates a full copy of the source database, then revokes `CONNECT` from `PUBLIC` on that temporary database and grants it only to the privileged backup/restore role and the configured least-privilege runtime role before restoring the dump. The owner/superuser and runtime service can connect; other ordinary cluster roles remain blocked if cleanup fails. This is not a sanitization mechanism: continue to use a sanitized, disposable source database only.
The current schema version for this candidate is **27**. Migration v13 introduced signed tenant-context RLS; migrations v14–v21 added authentication isolation, key lifecycle, subject-attribution, receipt-trigger, durable-operation, and memory-lineage protections. Migration v22 moves PostgreSQL agent-run deletion behind a migration-owned `SECURITY DEFINER` function requiring signed, transaction-bound tenant context; the runtime role has no direct `DELETE` privilege on either trace table. Migration v23 moves PostgreSQL trace-evidence erasure behind a separate migration-owned `SECURITY DEFINER` function, validating the transaction-bound subject-erasure HMAC and signed tenant assertion while taking subject-inventory and trace-writer locks and verifying the post-check in the same transaction. The runtime role has `SELECT`/`INSERT` but no direct `UPDATE` on `agent_run_events`. Migration v24 adds a database-side metadata contract trigger for agent-run events. It rejects malformed or oversized metadata, duplicate JSON object keys, unsupported event fields, and unbound or cross-tenant memory evidence even when writes bypass the Python SDK. Migration v25 is a forward-only repair for the historical `synapse_auth_append_unattributed` helper: it verifies migration ownership and runtime-role existence, sets the function to migration-owned `SECURITY DEFINER` with exactly `search_path=pg_catalog`, grants execution only to the configured runtime role, revokes PUBLIC execution, and accepts an audit-ID retry only when every persisted event field (including null `operation_id`) matches. It does not rewrite migration v14 in place. Migration v26 installs a migration-owned, fixed-search-path `SECURITY DEFINER` function for scheduled API-key recovery-envelope cleanup. The function requires signed system context, uses the PostgreSQL clock as the expiry authority, caps each call at 1,000 rows, and grants execution only to the runtime role. The engine worker runs at startup and every five minutes, up to 1,000 rows per cycle; expiry blocks API recovery at 24 hours, while physical ciphertext removal is eventual during database outages or backlogs. Migration v27 adds `subject_refs_json` to each subject-erasure tombstone so a separately protected recovery bundle can identify every historical subject-reference version that must be scrubbed after restoring a pre-erasure backup. Existing tombstones receive an empty value and are deliberately rejected by recovery export until their complete scope can be established; the migration does not guess or reconstruct missing references. Migration v11 advances the per-tenant receipt-chain head from an owner-controlled database trigger when a signed receipt is inserted; the runtime role no longer receives direct `UPDATE` on `erasure_receipt_heads`. Migration v12 binds each tenant's receipt-chain head to the stable tombstone key and backfills that binding from existing signed receipts. Migration v13 replaces caller-controlled tenant-GUC RLS with a database-owned HMAC verifier bound to tenant ID, database name, authenticated login, backend PID and transaction ID. The verifier key is stored in private schema `synapse_private`, which the runtime role cannot read. Missing or mismatched HMAC keys, forged tenant values and replayed assertions fail closed. Conflicting historical tenant bindings stop the migration. The API fails closed when the configured tombstone key does not match stored history. Re-run `scripts/provision_db_roles.py` after applying migrations so the reduced runtime grants are applied. Do not hard-code an older expected version into operational checks; compare the restored database against the version required by the exact application build being deployed.

### Schema v23–v27 deployment and rollback precautions

Schemas v23 through v27 are forward-only security migrations. Their DDL, function ownership/ACL changes, trigger installation, and runtime privilege revocations are transactional; a migration error rolls the transaction back. There is no automatic down migration that safely restores the older direct-write privileges.

Use this rollout order:

1. Take and verify a recoverable database backup. Preserve the exact tenant-context HMAC secret and all subject-reference/tombstone keys needed by existing rows.
2. Deploy or prepare an application build that calls the v23 guarded trace-evidence scrub function and is compatible with the v24 database-side trace metadata trigger, the v25 retry-safe audit helper, and the v26 recovery-envelope purge. Drain or stop old erasure workers before changing the database privilege boundary; an older process that still issues direct trace-event UPDATE statements will fail closed after v23.
3. Apply migrations through schema v27 using the configured direct migration role, then rerun `scripts/provision_db_roles.py` using the configured role credentials. Verify the runtime role retains only the expected `SELECT`/`INSERT` privileges on `agent_run_events`; confirm the v24 trigger is migration-owned, fixed-search-path, always enabled, and not executable by `PUBLIC` or the runtime role; and confirm the v25 unattributed-audit function and v26 recovery-envelope purge function are migration-owned, `SECURITY DEFINER`, fixed-search-path, executable by the runtime role, and not executable by `PUBLIC`.
4. Verify the schema ledger is at version 27 (or the version required by the exact deployed build), run role-provisioning and runtime-readiness checks, and execute synthetic trace-metadata rejection and subject-erasure tests through the runtime role before restoring traffic.
5. Keep erasure requests paused until the compatible runtime is ready. Monitor failed erasure operations and the database privilege/startup checks during rollout.

If application deployment fails after v23, v24, v25, v26 or v27 commits, do not roll the database schema or grant direct runtime write privileges back as a quick rollback. Prefer a forward-fix or a previously tested application build that supports the v23/v24 function and trigger contracts, the v25 audit-helper ACL contract, and the v26 recovery-purge function contract and the v27 tombstone recovery-scope schema. A database restore is a disaster-recovery action, not a routine code rollback: restoring a snapshot taken before a completed erasure can resurrect subject data and must not be performed without reconciling every erasure receipt/tombstone created after that snapshot. Never restore an older backup merely to recover deployment compatibility.

## 3b. Automated drill

~~~bash
python scripts/backup_restore_drill.py  # SQLite — runs anywhere
# PostgreSQL: use a sanitized, disposable test database, never production.
python scripts/backup_restore_drill.py --postgres --allow-source-clone
~~~

For the PostgreSQL drill, `DATABASE_URL` must authenticate as the privileged backup/restore operator and `SYNAPSE_APP_DATABASE_URL` must authenticate as the configured least-privilege runtime role to the same source database. The drill grants that runtime role `CONNECT` on the disposable clone, snapshots the synthetic subject while it still exists, performs erasure on the clone, exports a signed recovery bundle, restores the pre-erasure dump, and invokes replay through the runtime DSN. It then verifies the erased row is absent, an unrelated subject is intact, the signed receipt and tombstone were restored, and re-ingestion is blocked. It fails closed when the runtime DSN is missing or points at another server/database; it does not relax the v23 database function's session-role check, the v24 trace-event metadata trigger, or the v25 unattributed-audit function's role/ACL boundary.

**PostgreSQL safety warning:** the drill reads the entire database named by `DATABASE_URL` and restores it into a uniquely named, 128-bit-random disposable database. It performs a synthetic erasure/recovery check and removes only the scratch database created by that invocation. Before creation it verifies the random name is unused; if the `CREATE DATABASE` acknowledgement is lost, it checks whether the database exists and reconciles ownership. If that check itself fails, the drill reports the exact ambiguous scratch name and does not claim ownership or drop it. Cleanup errors are surfaced as a failed drill (rather than warnings or ignored temporary-directory cleanup). A host crash can still leave the temporary database behind; inspect the named target before removing it. The `--allow-source-clone` flag is a deliberate opt-in guard, not a sanitization or authorization check. The drill preserves URI query options such as `sslmode`, removes URI passwords from subprocess arguments, and uses a temporary owner-only libpq password file. The drill rejects any inherited `PGPASSWORD` variable. If a URI password is supplied, it is moved to a temporary owner-only libpq password file and never placed in subprocess arguments; the process environment is restored during cleanup. The target DSN removes any `dbname` query override so the generated disposable target database name remains authoritative; the source DSN retains its original connection options. URI query options are percent-decoded using libpq URI semantics (a literal `+` is not treated as a space), and hostless PostgreSQL URIs with a Unix-socket `host` option are supported. For safety, `oauth_client_secret` and `sslpassword` query parameters are rejected rather than exposed in subprocess argument lists; configure those credentials through an approved protected service or credential provider. Run this only against a sanitized, disposable test database with appropriately restricted credentials; do not point it at production or a database containing data you are not prepared to duplicate.

Exit code 0 = pass, 1 = a check failed, 2 = nothing runnable in this environment (reported, never a silent pass). The drill backs up a live store, restores it into a clean target, then verifies row counts (overall and per tenant), content decryption with the same key, schema migration state, and wrong-key failure behavior. The PostgreSQL path uses pg_dump -Fc / pg_restore and re-verifies via psycopg2; it skips cleanly when client tools or DATABASE_URL are absent.

**Erasure recovery coverage:** both automated drills create and erase synthetic subjects before taking the recovery snapshot. The SQLite drill verifies the restored tombstone, stored receipt signature and tenant binding, and re-ingestion block. The PostgreSQL drill restores a source snapshot into a disposable target, performs a synthetic subject erasure there, takes a second backup of the erased state, recreates the target, and verifies that the restored memory count remains zero, the tombstone and signed tenant-bound receipt remain present and valid, the tombstone hash matches the receipt hash, and re-ingestion is blocked. This validates application-level recovery state for the tested schema and role topology; it does not prove physical erasure from WAL/PITR archives, replicas, external backups, or infrastructure snapshots. The drill uses synthetic tenant and subject IDs only.

Use synthetic tenant and subject IDs in a drill, never production subject identifiers.

## 3c. Pre-erasure restore and tombstone replay

A database backup can predate a completed subject erasure. Restoring that backup without reconciling later erasures can reintroduce deleted memory rows and retrieval evidence. The signed erasure receipt alone is not sufficient to perform a complete replay: recovery also needs the complete set of tenant-bound subject-reference versions used by that erasure. Schema v27 stores that set in `subject_erasure_tombstones.subject_refs_json`. New completed erasure receipts use signed receipt schema v5 and include both a SHA-256 digest of the canonical sorted subject-reference set and the exact tombstone reference. Recovery recomputes the digest, compares the signed tombstone identifier, and enforces a one-to-one set match between completed receipts and tombstone rows before trusting the bundle. This rejects a missing or substituted tombstone even when a new recovery-bundle HMAC is generated. The recovery-bundle HMAC authenticates the exported bundle but is not a substitute for the original-operation Ed25519 signature.

Before relying on this recovery path:

1. Keep the database backup and the recovery bundle in separate protected storage locations. The bundle is an additional recovery artifact, not a replacement for the backup.
2. Configure an `ErasureRecoveryBundleSigner` with a dedicated random key of at least 32 bytes. Its key and key ID must be backed up outside the database and must be independent of the content-encryption keys, subject-reference keys, stable tombstone key, PostgreSQL tenant-context HMAC key, and Ed25519 receipt-signing keys. The HMAC authenticates the bundle; it does not encrypt it. Protect the bundle as sensitive data because it contains tenant identifiers and pseudonymous references.
3. Export a full bundle for every tenant whose database could be restored. Export must fail closed if a receipt signature, chain link, tenant binding, key fingerprint, tombstone, or subject-reference scope cannot be verified. Do not skip a failed tenant and still declare the restore safe.

Example export from a trusted backup/recovery job (the key material is injected by the secret manager and must never be printed):

~~~python
from synapse_memory.compliance.erasure_recovery import (
    ErasureRecoveryBundleSigner,
    ErasureRecoveryService,
)

bundle_signer = ErasureRecoveryBundleSigner(
    recovery_key_id, recovery_hmac_key
)
recovery = ErasureRecoveryService(
    store, subject_reference_keyring, receipt_signer, bundle_signer
)
bundle = recovery.export_tenant_bundle(tenant_id)
# Write the signed JSON bundle to a protected external recovery location.
~~~

Restore procedure:

1. Stop and fence all application writers, background workers, scheduled jobs, and external ingestion paths. Keep the target unavailable to normal application traffic throughout replay. The recovery API does not independently pause your orchestrator or external writers.
2. Restore the selected database backup into an isolated target. Restore the exact content-encryption keyring, every subject-reference key version, stable tombstone key, receipt verification keys, PostgreSQL tenant-context HMAC key, database roles, and the independent recovery-bundle HMAC key.
3. Apply the migrations required by the exact application build (including v27 for this candidate) and run database role provisioning. Do not start normal writers.
4. For each tenant in the protected recovery manifest, load its signed bundle and call `replay_bundle(envelope, tenant_id)` with the tenant's restored database store. The service verifies the bundle HMAC, receipt signatures and complete chain, tenant binding, receipt-head position, immutable key fingerprints, and tombstone-to-receipt links. For each new completed tombstone it checks the reference-set digest and tombstone identifier embedded in the signed v5 receipt, then verifies that all completed receipts and tombstones match one-to-one. It then scrubs restored memory rows, memory lineage and agent-run evidence, replays receipt-chain entries, and inserts the append-only tombstones in one tenant-scoped transaction.
5. Treat any missing key, invalid signature, missing historical subject-reference key version, legacy tombstone without `subject_refs_json`, unexpected chain prefix, conflicting restored tombstone, or failed post-check as a hard restore failure. Keep writes fenced and investigate; never delete the marker or bypass the verification.
6. Re-run the recovery operation for every tenant if the recovery process was interrupted. Replay is designed to be idempotent. Verify the recovered tenant has no rows for erased subjects, no matching agent-run evidence, a receipt head matching the verified chain, and a tombstone that blocks re-ingestion. Confirm unrelated tenants and unrelated subjects are unchanged.
7. Only after every tenant replay and independent restore checks succeed may the operator remove the external write fence and restore traffic. Record the bundle IDs/hashes, database snapshot identity, migration version, per-tenant replay outcomes, and operator approval without logging raw subject identifiers or secret material.

`ErasureRecoveryService` currently rejects legacy tombstones whose `subject_refs_json` is empty. These entries were created before v27 and their complete historical lookup scope is not represented in the old tombstone row. The current implementation cannot safely invent the missing HMAC references; such tenants require a separately reviewed recovery plan and must not pass the automated replay gate. Bundle creation and replay use the normal signed tenant RLS context and runtime database permissions for PostgreSQL; use the direct migration role only for schema/role provisioning, not for ordinary replay.

The automated SQLite and PostgreSQL drills now take a backup before erasure, complete the erasure on the isolated source, export the signed tenant recovery bundle, restore the older backup, and replay the bundle through the database store. The PostgreSQL drill performs replay using the configured least-privilege runtime role against its disposable clone. These are executable regression drills; production cloud PITR, replicas, backup-vendor orchestration, external write fencing, and the operator's secret-recovery process still require a separately witnessed operational drill.

## 4. Retention and deletion

- clear_memories(tenant_id) deletes rows for that tenant; it is not a substitute for subject-scoped erasure and does not create a subject tombstone or signed erasure receipt.
- Subject-scoped erasure covers only the configured memory store and built-in agent-run retrieval evidence described in the [DPDP coverage matrix](DPDP_ERASURE_COVERAGE.md).
- Backups, snapshots, WAL/PITR archives, replicas, replication slots, application logs, external processors, caches outside the implemented transaction, and model weights are not purged by v0. Apply independent retention and expiry controls.
- Receipt and tombstone ledgers are append-only in v0 and contain pseudonymous references. Define a reviewed retention policy before production use.

## 5. Key rotation

### Subject-reference keyring

1. Add a new version to SYNAPSE_SUBJECT_REF_KEYS and set SYNAPSE_SUBJECT_REF_CURRENT_VERSION to the new version for new writes.
2. Keep old key versions available while records derived with them remain.
3. Do not rotate SYNAPSE_SUBJECT_TOMBSTONE_KEY as part of ordinary subject-reference rotation. It is deliberately stable and independent of the subject-reference keyring.

### Content encryption key

The 1.5.3 candidate implements an ordered Fernet keyring and a bounded
re-encryption CLI. It is not a blanket statement that every stored derivative
is encrypted: SQLite rotates encrypted content and embedding fields; PostgreSQL
rotates encrypted content only. PostgreSQL `content_plain`, vector embeddings,
and generated search indexes remain readable derivatives by design.

Do not perform a production rotation until the exact candidate commit passes
the Python and live PostgreSQL integration suites, and an isolated backup/restore
drill demonstrates recovery with the post-rotation key. Follow
[the content encryption key rotation procedure](CONTENT_ENCRYPTION_KEY_ROTATION.md).
Preserve old keys for any backup, WAL/PITR, replica or disaster-recovery copy
that may still contain ciphertext encrypted under them. Do not assume that
removing an old key from runtime configuration makes historical copies safe
to discard.

### Receipt-signing key

Use a controlled signing-key rotation procedure. Keep the public key and key ID for each retired signing key so historical receipts remain verifiable. Do not discard old public keys merely because a new private signing key is active.
