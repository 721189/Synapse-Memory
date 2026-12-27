# Backup, Restore, Retention & Encryption-Key Custody

**Current storage schema:** v7 (`CURRENT_SCHEMA_VERSION` in
`sdk/python/synapse_memory/core/migrations.py`). Check the ledger in the
database you are backing up; do not assume a restored database has the same
schema level as the application image.

This guide covers PostgreSQL + pgvector (production) and SQLite (local
development). PostgreSQL backups require separate bootstrap/DBA, migration,
and runtime roles. Never run a restore drill against a production database.

## 1. What must be backed up

1. **Database data and schema** — use a PostgreSQL custom-format dump
   (`pg_dump -Fc`) or a storage snapshot with a tested consistency procedure.
   The dump includes `schema_migrations`; verify it after restore.
2. **The exact Fernet key** — preserve the precise value supplied through
   `SYNAPSE_ENCRYPTION_KEY`, `SYNAPSE_ENCRYPTION_KEY_B64_FILE`, or the
   configured KMS/Vault hook. Losing or changing the key makes existing
   `content` ciphertext unreadable. Store key material separately from data.
3. **Deployment/recovery configuration** — record the application and image
   versions, embedding provider/model/dimension, PostgreSQL/pgvector versions,
   role names, non-secret environment settings, and migration history needed
   to recreate the service.

**Important data-protection limit:** only the `content` field is Fernet
field-encrypted. `content_plain`, the PostgreSQL full-text search vector, and
embedding vectors are readable database values. A logical dump or backup
therefore contains memory text and derived data. Encrypt backup artifacts,
restrict access, and restore only into trusted environments. See
[`SECURITY.md`](../SECURITY.md).

## 2. Create a backup

Use a role with the required read privileges. The example assumes a separate
operator/migration credential; do not expose the runtime `synapse_app`
credential outside the service.

```bash
umask 077
pg_dump -Fc \
  --host=<host> --username=<backup-or-migration-role> \
  --dbname=synapse_cognitive \
  --file="synapse_$(date -u +%Y%m%dT%H%M%SZ).dump"
```

Store the dump in an encrypted, access-controlled backup destination. Store
the encryption key in a separate secret-management system. Do not place
credentials or key material in shell history, CI logs, Git, or the dump
directory. Test that the dump is non-empty and record its checksum and
creation timestamp.

Record the migration level:

```sql
SELECT max(version) AS schema_version FROM schema_migrations;
```

The current source schema is v7. A database below the version required by
the deployed application must be migrated through the supported migration
path before it receives traffic.

## 3. Restore into a clean target

Use a **new, empty target database**. Do not drop or overwrite an existing
database to make a restore succeed.

1. Have the DBA/bootstrap role create the target database and install the
   required extensions (including `vector` and `pg_trgm`) using a
   pgvector-compatible PostgreSQL service.
2. Provision the bootstrap, migration, and runtime roles using
   [the operations runbook](ops-runbook.md). Role definitions and cluster
   roles are not a substitute for a database dump; ensure the required roles
   exist before restoring objects with ownership/ACL metadata.
3. Restore the dump using the migration/restore role with the permissions
   required for the dumped schema and objects:

   ```bash
   pg_restore --host=<host> --username=<migration-role> \
     --dbname=<new-empty-database> --no-owner --no-privileges \
     synapse_YYYYMMDDTHHMMSSZ.dump
   ```

   Use `--no-owner --no-privileges` only when your deployment deliberately
   reapplies ownership and grants through `scripts/provision_db_roles.py`.
   Otherwise restore with a role mapping and ownership plan appropriate to
   the target cluster. Do not restore as the DML-only runtime role.
4. Reapply/verify the least-privilege role grants using the deployment's
   provisioning procedure. Start the engine with
   `SYNAPSE_APPLY_DB_SCHEMA=false` and the runtime DSN only after schema
   migration and role verification have succeeded.
5. Supply the **same encryption key** used by the source database. Verify
   engine `GET /readiness` returns `READY`, then perform a controlled read
   of known test data and confirm that encrypted content decrypts correctly.
6. Confirm the schema ledger:

   ```sql
   SELECT max(version) AS schema_version FROM schema_migrations;
   ```

   Compare the result with the migration version required by the deployed
   source. The current repository schema is v7.

## 4. Automated backup/restore drills

The executable drill has two different assurance levels:

```bash
python scripts/backup_restore_drill.py

# Prepare $HOME/.pgpass securely with a matching entry:
# <host>:5432:*:<operator>:<password>
# Keep the password out of shell commands/history and restrict the file to 0600.
chmod 600 "$HOME/.pgpass"
export PGPASSFILE="$HOME/.pgpass"
export SYNAPSE_DRILL_DATABASE_URL="postgresql://<operator>@<host>:5432/<source-database>?sslmode=require"
python scripts/backup_restore_drill.py --postgres
```

The PostgreSQL DSN must be credential-free. The script rejects passwords in
URI user-info or a password query parameter because pg_dump and psql receive
DSNs in process arguments. Use a mode-0600 libpq password file instead.
The wildcard database field in .pgpass is needed because the drill restores
into a newly generated scratch database name.
If the password contains `:` or `\\`, escape that character with a backslash
in the `.pgpass` entry as required by libpq. Keep the file owner-readable only.

- The **SQLite drill** creates synthetic records, backs up and restores a
  clean database, checks total/per-tenant row counts, verifies content
  decrypts with the same key, checks the migration ledger, and confirms a
  wrong key fails safely.
- The **PostgreSQL drill** uses `pg_dump` / `pg_restore` to create a uniquely
  named scratch database, then verifies row counts and the migration ledger.
  It requires `pg_dump`, `pg_restore`, `psql`, `psycopg2`, and a role with
  sufficient privileges to create, connect to, restore into, and drop that
  scratch database. It does not independently verify PostgreSQL ciphertext
  decryption; perform the application-level read in step 5 above.
- The PostgreSQL drill removes only the scratch database it created. It never
  drops a fixed/shared database name. If cleanup fails, the script reports a
  failure and prints the scratch database name so an operator can remove it
  deliberately.
- Run the PostgreSQL drill only against a disposable test cluster or a
  dedicated recovery-test environment with a reviewed cleanup policy. Do not
  point it at production: it creates and drops a database and requires
  `CREATEDB` privileges.

Exit codes: `0` means all checks that were actually run passed; `1` means a
check failed; `2` means no drill could run. A PostgreSQL SKIP is reported
explicitly and is **not** represented as a PostgreSQL pass. A successful
SQLite-only run does not prove PostgreSQL backup/restore readiness.

## 5. Retention and deletion

- `clear_memories(tenant_id)` / `POST /api/memories/clear` hard-deletes
  memories belonging to the resolved tenant and returns the affected count.
- `POST /api/security/gdpr-delete` uses the tenant-scoped deletion path and
  records a security audit event.
- Agent-run traces have separate tenant-scoped deletion via
  `DELETE /api/agent-runs/{run_id}`.
- No automatic hard-delete or retention scheduler is shipped. Configure and
  test an operator-managed retention process if required. Do not confuse
  soft retraction (which removes a memory from normal retrieval) with physical
  deletion.

Normal audit logging is buffered; a successful API response does not mean
every buffered audit row has already been committed. See
[`SECURITY.md`](../SECURITY.md) for the flush and crash-loss limits.

## 6. Encryption-key changes and rotation limitations

**There is currently no supported in-place data-encryption-key rotation
command or automatic re-encryption workflow.** Do not rely on
`SYNAPSE_ENCRYPTION_KEY_NEXT`; the application does not consume that variable.
Do not assume `SYNAPSE_ENCRYPTION_KEYS` enables multi-key decryption:
the current store encryption provider uses one selected Fernet key.

Changing the configured key while an existing database contains ciphertext
encrypted with the old key can make that content unreadable. Until a
versioned, tested re-encryption tool and recovery procedure are released:

- Keep the exact existing key stable for the lifetime of the encrypted data.
- Back up the database and key independently, and verify both can be restored.
- Do not replace the key as a routine rotation action.
- For suspected key compromise, isolate the deployment and obtain a reviewed
  incident/re-encryption plan before changing key configuration or data.
- Treat a provider/KMS master-key rotation as distinct from changing the
  Fernet data-encryption key; confirm the provider returns the exact same
  Fernet data key before proceeding.
