# Content encryption key rotation

**Status:** 1.5.3 candidate implementation; do not use for a production rotation
until the exact candidate commit passes CI and a disposable restore/rotation drill.

This procedure changes the active Fernet key used for encrypted memory fields.
It is not a key-management service and does not rotate PostgreSQL volume keys,
backup encryption keys, tenant-context HMAC keys, subject-reference keys,
tombstone keys, receipt-signing keys, API-key recovery keys, or provider keys.

## Storage boundary

The rotation command handles only fields encrypted by the current memory-store
Fernet provider:

| Backend | Re-encrypted fields | Not changed |
|---|---|---|
| SQLite | `memories.content` and `memories.embedding` | Other database files, WAL/journal remnants, backups, external caches |
| PostgreSQL | `memories.content` | `content_plain` search projection, native vector `embedding`, generated search vector, backups, WAL/PITR, replicas |

The PostgreSQL searchable projection is intentionally plaintext when
`SYNAPSE_STORE_SEARCHABLE_PLAINTEXT=true` (the current default). PostgreSQL
embeddings and search indexes are also readable derivatives in the current
design. This procedure does not provide encryption at rest for those columns;
use database/volume encryption and assess the searchable-plaintext trade-off
separately.

## Required rollout order

1. **Take and verify a restorable backup.** Back up the database and the exact
   currently active encryption key. Confirm that an isolated restore can read
   representative records before changing key configuration.
2. **Generate a new Fernet key** using a trusted secret-management process.
   Keep the raw key out of source control, shell history, logs, and issue
   trackers. Record its SHA-256 fingerprint through the dry-run output.
3. **Stage the ordered keyring on every writer.** Configure
   `SYNAPSE_ENCRYPTION_KEYS=<new-active>,<old-key-1>,<old-key-2>` in the secret
   manager. The first key encrypts new writes; every following key is read-only
   fallback material for existing ciphertext. Deploy and restart every API,
   worker, ingestion process and maintenance writer with exactly the same
   ordering before starting the sweep.
4. **Stop or fence any older writer.** A replica still encrypting with the old
   key can write a row after the rotation cursor has passed it. Do not run the
   sweep while any old-key-only writer can accept writes. If all writers cannot
   be upgraded atomically, use an approved maintenance window or write fence.
5. **Run a dry run first.** Review the active key fingerprint, tenant scope,
   row count and estimated encrypted-field count. The command is non-mutating
   unless `--apply` is explicitly supplied.
6. **Apply in bounded transactions.** Each batch commits independently. A
   failed batch rolls back; previously committed batches remain valid. Re-run
   the same command with the same ordered keyring to resume. The operation is
   idempotent: fields already encrypted by the active key are left byte-for-byte
   unchanged.
7. **Verify using only the new key.** After every target scope reports no
   re-encryption work remaining, run a second dry run with
   `SYNAPSE_ENCRYPTION_KEYS=<new-active>` only. A successful complete scan
   confirms that every targeted encrypted field can be decrypted using the new
   key alone. If it fails, restore the old fallback keyring and rerun the
   rotation. Also run application read/write smoke tests and an isolated restore
   test using the post-rotation key.
8. **Retain old key material for historical recovery.** Do not destroy an old
   key while any backup, snapshot, WAL/PITR archive, replica, disaster-recovery
   copy, or offline database can still contain ciphertext encrypted with it.
   Keep any required legacy key in a separately protected restore-only archive.
   Remove it from normal runtime configuration only after the data and backup
   retention owners approve retirement.

## Commands

From a checkout of the exact reviewed 1.5.3 candidate, install the CLI
from the SDK source. Include the PostgreSQL extra when using PostgreSQL:

```bash
# SQLite
pip install -e sdk/python

# PostgreSQL
pip install -e "sdk/python[pgvector]"
```

The command is `synapse-memory-rotate-encryption`. It never prints memory IDs,
plaintext, ciphertext, database credentials, or key bytes.

### SQLite

Preview one tenant:

```bash
SYNAPSE_ENCRYPTION_KEYS="$NEW_KEY,$OLD_KEY" \
synapse-memory-rotate-encryption \
  --backend sqlite \
  --database-path /secure/path/synapse_memory.db \
  --tenant-id tenant_customer_a \
  --batch-size 100
```

Preview all SQLite tenants only when the operator has explicitly selected that
scope:

```bash
SYNAPSE_ENCRYPTION_KEYS="$NEW_KEY,$OLD_KEY" \
synapse-memory-rotate-encryption \
  --backend sqlite \
  --database-path /secure/path/synapse_memory.db \
  --all-tenants \
  --batch-size 100
```

After reviewing the preview, apply using the exact fingerprint shown by that
dry run:

```bash
SYNAPSE_ENCRYPTION_KEYS="$NEW_KEY,$OLD_KEY" \
synapse-memory-rotate-encryption \
  --backend sqlite \
  --database-path /secure/path/synapse_memory.db \
  --all-tenants \
  --batch-size 100 \
  --apply \
  --expected-active-key-fingerprint <sha256-fingerprint>
```

### PostgreSQL

The command uses the runtime database DSN, not a superuser or migration-role
credential. Configure `DATABASE_URL` (or `POSTGRES_URL`) for the least-privilege
runtime login and provide the matching
`SYNAPSE_TENANT_CONTEXT_HMAC_KEY`. The store is opened with schema changes
disabled. Run one explicit tenant at a time:

```bash
DATABASE_URL="$SYNAPSE_APP_DATABASE_URL" \
SYNAPSE_TENANT_CONTEXT_HMAC_KEY="$TENANT_CONTEXT_HMAC_KEY" \
SYNAPSE_ENCRYPTION_KEYS="$NEW_KEY,$OLD_KEY" \
synapse-memory-rotate-encryption \
  --backend postgres \
  --tenant-id tenant_customer_a \
  --batch-size 100
```

Use the same command with `--apply` and
`--expected-active-key-fingerprint <sha256-fingerprint>` after reviewing the
dry-run output. Repeat for each tenant included in the rotation request. The
PostgreSQL command cannot select all tenants and does not request a cross-tenant
RLS bypass.

### Primary-key-only verification

After the apply pass, use only the new key and run a dry run over the same
scope. Example for PostgreSQL:

```bash
DATABASE_URL="$SYNAPSE_APP_DATABASE_URL" \
SYNAPSE_TENANT_CONTEXT_HMAC_KEY="$TENANT_CONTEXT_HMAC_KEY" \
SYNAPSE_ENCRYPTION_KEYS="$NEW_KEY" \
synapse-memory-rotate-encryption \
  --backend postgres \
  --tenant-id tenant_customer_a \
  --batch-size 100
```

A completed scan with zero re-encrypted fields confirms the selected encrypted
content fields are readable by the new key. Do not remove historical keys from
the restore archive based only on this database scan; backup and WAL/PITR
retention must be considered separately.

## Failure and recovery behavior

- Default behavior is dry-run. Mutation requires `--apply` and the expected
  active-key fingerprint.
- Batch size is bounded to 1–1000 records.
- A corrupt token or token unreadable by every configured key aborts the
  current batch. The command does not treat unknown data as plaintext.
- Legacy plaintext rows are not migrated by this command. Migration v4 can
  backfill the PostgreSQL `content_plain` search projection from pre-P0-2
  plaintext, but that projection backfill does not itself encrypt the original
  `content` value. If any legacy plaintext value remains in an encrypted
  field, rotation fails closed. Inventory and reconcile those rows through a
  separately reviewed data-migration procedure; do not infer plaintext merely
  because decryption failed, since a corrupted ciphertext must not be silently
  wrapped as valid content.
- PostgreSQL uses the signed tenant context, row locks and compare-and-swap
  updates under the runtime role. SQLite uses a write transaction and
  compare-and-swap updates.
- Previously committed batches remain rotated after a later failure. Re-running
  with the same ordered keyring resumes safely.
- On key loss or an unexpected decrypt failure, stop writes and restore the
  matching database plus keyring from the verified backup. Never replace the
  old key with a new key and hope the data can be recovered.

This command is an in-place re-encryption tool, not cryptographic erasure.
Historical copies and plaintext derivatives retain their own lifecycle and
retention requirements.
