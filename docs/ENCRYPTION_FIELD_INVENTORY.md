# Read-only encrypted-field inventory

The 1.5.3 candidate includes `synapse-memory-inventory-encryption`, a
read-only operator report for classifying the encrypted memory fields that the
rotation command manages.

## What it reports

- `active_key`: valid Fernet tokens decryptable by the first configured key.
- `fallback_key`: valid Fernet tokens decryptable by a later configured key.
- `unreadable_or_ambiguous`: values that cannot be decrypted by any configured
  key. **This category is not a plaintext count.** It can include legacy
  plaintext, corrupted ciphertext, wrong encoding, or ciphertext whose key is
  missing.
- `missing` and `non_text`: empty/null and non-text stored values.
- Both backends report the number of records with a non-empty `content_plain`
  search projection, plus how many projections exactly match or differ from
  the stored `content`. This is a reconciliation signal only: equality is not
  proof of legacy plaintext, and inequality is not proof of corruption. The
  projection is intentionally plaintext in the current schema and is not
  covered by Fernet rotation.

The PostgreSQL inventory uses one read-only `REPEATABLE READ` transaction
across all keyset pages, so its aggregate describes one consistent database
snapshot. SQLite uses a read transaction when the inventory owns the
connection transaction.

The command emits aggregate counts only. It does not emit memory IDs, tenant
IDs beyond the explicitly selected scope, field contents, ciphertext, or key
material. It does not update rows, run migrations, infer plaintext, or repair
unreadable values.

## Run

Install the SDK from the reviewed source tree:

```bash
pip install -e sdk/python
```

Configure the exact existing keyring used by the target database. The command
refuses to generate a development key.

SQLite, one tenant:

```bash
SYNAPSE_ENCRYPTION_KEYS="$ACTIVE_KEY,$FALLBACK_KEY" \
synapse-memory-inventory-encryption \
  --backend sqlite \
  --database-path /secure/path/synapse_memory.db \
  --tenant-id tenant_customer_a
```

SQLite, all tenants (explicit scope):

```bash
SYNAPSE_ENCRYPTION_KEYS="$ACTIVE_KEY,$FALLBACK_KEY" \
synapse-memory-inventory-encryption \
  --backend sqlite \
  --database-path /secure/path/synapse_memory.db \
  --all-tenants
```

PostgreSQL, exactly one tenant, using the least-privilege runtime DSN and
tenant-context HMAC key:

```bash
DATABASE_URL="$SYNAPSE_APP_DATABASE_URL" \
SYNAPSE_TENANT_CONTEXT_HMAC_KEY="$TENANT_CONTEXT_HMAC_KEY" \
SYNAPSE_ENCRYPTION_KEYS="$ACTIVE_KEY,$FALLBACK_KEY" \
synapse-memory-inventory-encryption \
  --backend postgres \
  --tenant-id tenant_customer_a
```

## Interpretation and safe remediation

A non-zero `unreadable_or_ambiguous` count is a stop condition for automated
rotation. Do not convert those values to Fernet ciphertext. First establish
their provenance using a separately approved, backed-up, tenant-scoped
reconciliation process. A failed decrypt is not evidence that a value is
plaintext.

A non-zero `plaintext_projection_records` count is expected when searchable
plaintext projection is enabled. `projection_matches_content` may help locate
rows affected by historical backfill, but it is not a classification or
permission to rewrite data. It is a separate data-at-rest and retention decision; the current rotation command does not encrypt that
projection, native vector embeddings, generated search vectors, backups, WAL,
PITR archives, replicas, or external caches.

This inventory is diagnostic evidence, not proof of legal erasure, complete
encryption at rest, or DPDP compliance. Run it against a verified backup or
approved read-only operational window first. Production use still requires
independent security review and an operator-approved data-reconciliation plan.

## Historical migration caution

Migration v4 used a one-time `gAAAAA` prefix heuristic to populate
`content_plain`. That heuristic is not a safe current classifier and did not
record per-row provenance. A v4 ledger entry proves only that the migration
ran, not how any individual record was classified. Never use prefix matching,
failed decryption, or projection equality as permission to rewrite a row.

See [Legacy Data Reconciliation](LEGACY_DATA_RECONCILIATION.md) for the
evidence sequence, disposition categories, and remediation authorization
requirements.
