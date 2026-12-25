# Backup, Restore, Retention & Key Recovery (Phase 4 / 7.4)

Supported configuration: PostgreSQL + pgvector (prod), SQLite (dev only).

## 1. What to back up

A usable restore requires the database plus every key that protects data or
erasure evidence. Back up these independently from the database dump:

1. **Postgres data** — `pg_dump -Fc` (preferred) or volume snapshot.
2. **Encryption key** — the exact `SYNAPSE_ENCRYPTION_KEY` (Fernet, urlsafe-base64).
   Without it, `content` ciphertext is unrecoverable. Reads fail safe (`RuntimeError`).
3. **Tenant-context HMAC key** — `SYNAPSE_TENANT_CONTEXT_HMAC_KEY` (32 random
   bytes, 64 hex characters). It is required for signed tenant RLS and the v17
   subject-attribution DELETE capability. The application and migration
   environment must use the exact same value as the database key store.
4. **Subject-reference keyring** — `SYNAPSE_SUBJECT_REF_KEYS` and
   `SYNAPSE_SUBJECT_REF_CURRENT_VERSION`. Preserve every retired key version
   until all rows and trace evidence derived from it are erased or migrated.
5. **Stable tombstone key** — `SYNAPSE_SUBJECT_TOMBSTONE_KEY`. This key is
   independent of every subject-reference key and must remain stable for the
   lifetime of erasure blocks.
6. **Receipt signing key** — `SYNAPSE_ERASURE_SIGNING_KEY` and
   `SYNAPSE_ERASURE_SIGNING_KEY_ID`. Preserve the corresponding public keys
   and key IDs separately so historical receipts remain verifiable after
   signing-key rotation.
- **Strict-attribution policy:** `SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION` must match the mode persisted in `synapse_private.subject_attribution_policy`. The policy table is included in the database backup; restore the exact environment setting before runtime startup. The schema ledger must report v18. When strict mode is enabled, migration v18 refuses to proceed until all pre-existing memory rows have well-formed subject and tombstone references; reconcile legacy rows explicitly before migration rather than fabricating attribution. This preflight checks presence and syntax, not historical subject-to-key provenance. Retain every subject-reference key version represented in stored rows; the erasure workflow fails closed if a required version is unavailable.

7. **Schema ledger** — `schema_migrations` rides inside the dump; verify
   `SELECT version FROM schema_migrations;` after restore (expect v18).

Never commit these secrets or store them beside the database dump. A data-only
restore is incomplete if the application cannot decrypt memories, validate
tenant context, resolve historical subject references, preserve tombstone
blocks, or continue the signed receipt chain.

## 2. Backup procedure
```bash
pg_dump -Fc -U synapse_admin -h <host> synapse_cognitive > synapse_$(date +%F).dump
# Store the dump AND the key in separate secret stores (never together in git).
```

## 3. Restore drill (clean environment)
```bash
createdb -U synapse_admin synapse_restored
pg_restore -U synapse_admin -d synapse_restored synapse_YYYY-MM-DD.dump
export DATABASE_URL=postgresql://synapse_admin:***@host:5432/synapse_restored
export SYNAPSE_ENCRYPTION_KEY='<restored key>'
export SYNAPSE_TENANT_CONTEXT_HMAC_KEY='<restored 64-hex key>'
export SYNAPSE_SUBJECT_REF_KEYS='<restored JSON/base64 key map>'
export SYNAPSE_SUBJECT_REF_CURRENT_VERSION='<restored current version>'
export SYNAPSE_SUBJECT_TOMBSTONE_KEY='<restored base64 key>'
export SYNAPSE_ERASURE_SIGNING_KEY='<restored base64 Ed25519 seed>'
export SYNAPSE_ERASURE_SIGNING_KEY_ID='<restored signing key ID>'
# Restore the exact historical key material before serving erasure requests.
# Engine boots, runs pending migrations, /readiness returns READY,
# and a spot-check read decrypts correctly.
```

## 3b. Automated drill (executable)
```bash
python scripts/backup_restore_drill.py             # SQLite — runs anywhere
python scripts/backup_restore_drill.py --postgres  # + pg_dump/pg_restore/psql
```
Exit code `0` = pass, `1` = a check failed, `2` = nothing runnable in this
environment (reported, never a silent pass). The drill backs up a live store,
restores it into a **clean** target, then verifies: row counts (overall and per
tenant), that content decrypts with the **same** key, that the
`schema_migrations` ledger is at the current version, and that a **wrong** key
fails safe (raises) instead of returning garbage. The PostgreSQL path shells out
to `pg_dump -Fc` / `pg_restore` and re-verifies via `psycopg2`; it SKIPs cleanly
when the client tools or `DATABASE_URL` are absent.

## 4. Retention & deletion
- `clear_memories(tenant_id)` deletes ordinary, unattributed rows for that
  tenant and returns the actual deleted count. It refuses the operation if
  subject-attributed rows are present; use the verified
  `POST /api/memories/erase-subject` workflow for those records.
- Legacy GDPR delete (`/api/security/gdpr-delete`) follows the same restriction
  and is not a substitute for subject-scoped erasure.
- No background hard-delete job ships; retention windows are operator policy.

## 5. Key rotation (no silent re-encryption)
1. Deploy new key as `SYNAPSE_ENCRYPTION_KEY_NEXT`.
2. Run the re-encryption sweep: read each row with old key, write with new key
   (same pattern as `reembed_all_memories`, batched + committed per batch).
3. Promote the new key, keep the old for one backup cycle, then destroy.
4. `content_plain` is re-derived from decrypted plaintext during the sweep.

Changing strict-attribution mode after migration v18 is not an environment-only toggle. Runtime startup and provisioning intentionally fail closed on a mismatch; use a separately reviewed administrative migration to change the persisted policy.
