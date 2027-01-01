# Legacy encrypted-field reconciliation procedure

**Status:** evidence-gathering procedure for the unpublished 1.5.3 candidate.
This document does not authorize production mutation, plaintext disclosure,
or automated repair.

## Objective

Resolve records reported as `unreadable_or_ambiguous` without converting
corrupt ciphertext or ciphertext with a missing key into newly encrypted
garbage. The default action for every unresolved record is to preserve it
unchanged and stop automated rotation for the affected scope.

## What the current evidence can establish

| Inventory signal | What it establishes | What it does not establish |
|---|---|---|
| `active_key` | The field is a valid Fernet token readable by the active key. | That every backup or derivative is protected by that key. |
| `fallback_key` | The field is a valid Fernet token readable by a configured fallback key. | Which deployment originally wrote it or whether the fallback key can be retired. |
| `unreadable_or_ambiguous` | The configured keyring did not authenticate/decrypt the value. | Plaintext, corruption, wrong encoding, or missing-key ciphertext individually. |
| `missing` / `non_text` | The stored value is empty/null or not text. | Whether the value was intentionally absent or lost. |
| `content_plain` projection counts | A non-empty plaintext search projection exists, and whether it equals the stored `content`. | Whether the source content is legacy plaintext, whether it is corrupt, or whether it may be rewritten. |

The PostgreSQL inventory uses one read-only `REPEATABLE READ` transaction
for all keyset pages, so its aggregate counts describe one database snapshot.
SQLite inventory uses a read transaction when it owns the connection
transaction. Neither report includes memory identifiers or field contents.

## Historical migration v4 warning

Migration v4 backfilled `content_plain` using a historical prefix heuristic:
values beginning with `gAAAAA` were treated as Fernet tokens; other values
were copied into the plaintext search projection. That was a one-time
migration behavior, not a cryptographic classifier.

Do **not** reuse that prefix test to classify current `content` values.
A Fernet token must authenticate under a known key; a prefix is not proof.
Likewise, a v4 row in `schema_migrations` proves only that the migration ran,
not how an individual row was classified at that time. The migration did not
persist per-row provenance.

## Evidence collection sequence

1. **Freeze the scope.** Record backend, tenant scope, database identity,
   inventory timestamp, candidate commit, keyring fingerprints (never key
   material), and the operator authorizing the review.
2. **Take a restorable copy.** Verify an isolated restore before inspecting or
   changing records. Preserve the original backup and its encryption keys.
3. **Run the read-only inventory.** Use the exact configured runtime keyring.
   For PostgreSQL, use the least-privilege runtime DSN and one explicit tenant.
   Save the aggregate JSON output in an access-controlled incident/evidence
   location; do not attach plaintext, ciphertext, IDs, DSNs, or key material.
4. **Review key custody.** Confirm all historical key versions, KMS key
   references, secret-manager versions, deployment dates, and restore-only
   key archives. A missing key is a recovery problem, not a plaintext record.
5. **Review writer provenance.** Compare the row's trusted creation/update
   history (where available) with the exact SDK/application versions deployed,
   encryption configuration, migration history, and known import paths. Treat
   mutable timestamps and application-supplied metadata as corroboration, not
   sole proof.
6. **Compare isolated historical copies.** Where permitted, compare the
   candidate record across verified backups and replicas using a controlled
   process. Record only non-sensitive evidence such as authenticated-decrypt
   result, key fingerprint, source backup identity, and equality outcome.
7. **Assign a reviewed disposition.** Each record or bounded group must be
   classified by an authorized reviewer as one of:
   - authenticated ciphertext under active key;
   - authenticated ciphertext under a retained fallback key;
   - confirmed legacy plaintext, supported by independent provenance;
   - ciphertext recoverable only from a historical key/backup;
   - confirmed corruption or truncation;
   - unresolved / insufficient evidence.

No record may be classified as plaintext solely because Fernet decryption
failed, because it lacks the `gAAAAA` prefix, because `content_plain` equals
`content`, or because a migration version is present.


## Manifest-gated plaintext encryption prototype

The SDK now contains a separate low-level reconciliation API in
`synapse_memory.core.encryption_reconciliation`. It is intentionally not
wired into the general rotation command.

Each reviewed manifest entry contains only:

```json
{
  "id": "memory-record-id",
  "expected_content_sha256": "<lowercase SHA-256 of the exact stored content>",
  "evidence_ref": "security-review-ticket-or-evidence-record"
}
```

The caller supplies one explicit tenant scope. The API requires a non-empty
manifest, rejects duplicate IDs, checks the exact content hash immediately
before encryption, refuses content that is already decryptable by the
configured keyring, and updates only the `content` field. The search
projection `content_plain` is preserved. SQLite uses bounded
`BEGIN IMMEDIATE` batches and compare-and-swap predicates. PostgreSQL uses
the direct least-privilege runtime identity, signed tenant context, row locks,
and compare-and-swap updates.

Apply mode additionally requires the exact active-key fingerprint captured by
the reviewed dry run, preventing a keyring change between preview and apply.
It also requires a transaction-bound `audit_writer`. It
receives the transaction connection (SQLite) or cursor (PostgreSQL) and
metadata containing tenant, record ID, evidence reference, operation, and
active-key fingerprint. The content hash is used for the compare-and-swap
check but is deliberately not copied into the application audit event, where
a hash of low-entropy personal content could enable dictionary guessing. It must write durable audit evidence
inside that same transaction and must not commit independently. If audit
writing fails, the data batch rolls back. Dry-run mode does not mutate rows
and does not require an audit writer.

**This is not a self-authenticating plaintext detector.** The manifest's
evidence reference is an operator attestation, not cryptographic proof that
the original value was plaintext. Failed decryption is only a necessary
technical condition; provenance review remains mandatory.

### Operator CLI

The unpublished 1.5.3 candidate includes
`synapse-memory-reconcile-legacy-plaintext`. It is tenant-scoped and
dry-run-first; it has no all-tenant mode. The CLI requires an existing
database and a pre-provisioned authentication audit schema. It uses a
fail-closed, validation-only `SecurityManager` and the existing
transaction-managed audit subsystem. It does not create or migrate the audit
schema during the operation.

SQLite example:

```bash
synapse-memory-reconcile-legacy-plaintext \
  --backend sqlite \
  --database-path ./synapse_memory.db \
  --tenant-id tenant-a \
  --manifest ./reviewed-manifest.json
```

PostgreSQL example (the DSN must identify the least-privilege runtime role):

```bash
synapse-memory-reconcile-legacy-plaintext \
  --backend postgres \
  --tenant-id tenant-a \
  --manifest ./reviewed-manifest.json
```

Review the JSON dry-run report and independently confirm the selected tenant,
candidate count, and active-key fingerprint. Only then repeat the same command
with `--apply --expected-active-key-fingerprint <fingerprint-from-dry-run>`.
Apply requires the fail-closed durable audit writer. The record update and
corresponding `auth_audit_logs` event commit in the same database transaction;
an audit failure rolls back that batch. The PostgreSQL implementation uses
signed auth-RLS context on the same connection and does not bypass tenant RLS.

The CLI and API remain engineering functionality in an unpublished release
candidate, not production approval. The live PostgreSQL integration suite and
SQLite integration suite exercise the transaction-bound audit path. A
deployment-specific operational run must still be reviewed and backed by a
verified restore point before any production mutation.

## Remediation authorization

- **Active/fallback ciphertext:** use the existing dry-run-first rotation
  procedure only after confirming all writers use the same ordered keyring.
- **Confirmed legacy plaintext:** prepare a separate, reviewed, tenant-scoped
  migration with a verified backup, explicit row-selection evidence,
  compare-and-swap protection, bounded transactions, and post-migration
  decrypt verification. Do not add this behavior to the general rotation
  command.
- **Missing-key ciphertext:** recover the historical key through approved
  secret-management and restore procedures. Never wrap the unreadable token
  as plaintext.
- **Corrupt/truncated ciphertext:** preserve the original value and evidence;
  recover from a verified backup or approved source. Do not silently overwrite.
- **Unresolved:** leave unchanged, retain the fallback material, and block
  rotation for the affected scope until resolved.

Any remediation implementation must have a separate change review and tests
covering backup restoration, idempotency, concurrent writes, tenant isolation,
audit evidence, and rollback behavior. A dry-run result is required before
apply; post-apply verification must use the intended new key alone.

## Explicit scope exclusions

The encrypted-field inventory and content rotation do not cover PostgreSQL
`content_plain`, native vector embeddings, generated search vectors, SQLite
WAL/journal remnants, PostgreSQL WAL/PITR, replicas, snapshots, backups,
application caches, external processors, logs, or client-side copies. These
need separate data-flow, encryption-at-rest, retention, and recovery reviews.

This procedure is engineering evidence only. It is not proof of complete
erasure, legal DPDP compliance, or production readiness.
