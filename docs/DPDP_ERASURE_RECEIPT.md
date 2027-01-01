# DPDP Erasure Receipt v0 — Operator Guide

This feature adds subject-scoped deletion and a signed evidence receipt to Synapse Memory. It is technical infrastructure, not a legal certification or a guarantee about systems outside the configured database.

## Migration lineage and upgrade safety

The integrated migration sequence assigns one immutable purpose to each version:
v14 isolates API-key and authentication-audit tables, v15 updates database
authorization functions for granular scopes, and v16 adds immutable
subject-reference key-version bindings. The migration runner validates both
version numbers and recorded migration names. If a database records a
different migration name for an already-used version (for example, an
experimental v14 subject-key-binding migration), migration fails closed.
Do not edit `schema_migrations` by hand or continue with a mixed history.
Back up the database, verify the recorded version/name and existing table
schema, then use a reviewed recovery procedure that preserves existing
key-binding data while applying the missing v14/v15 controls and v16
migration. Re-run database-role provisioning and validate runtime RLS and
grants before restoring traffic.

## 1. Configure subject-reference keys

Generate at least 32 random bytes and base64-encode them:

```powershell
python -c "import secrets,base64; print(base64.b64encode(secrets.token_bytes(32)).decode())"
```

Configure the keyring as JSON. The first version is used for new records. All configured versions are used when locating records for both subject-scoped retrieval and deletion.

```text
SYNAPSE_SUBJECT_REF_KEYS={"v1":"<base64-encoded-32-byte-or-longer-secret>"}
SYNAPSE_SUBJECT_REF_CURRENT_VERSION=v1
SYNAPSE_SUBJECT_TOMBSTONE_KEY=<base64-encoded-stable-32-byte-or-longer-secret>
```

Generate the tombstone key independently using the same `secrets.token_bytes(32)` command. It must not be reused from the rotating subject-reference keyring. Back it up as a long-lived secret: losing or rotating it without a controlled tombstone migration would make existing erasure blocks undiscoverable. Do not rotate this key as part of ordinary subject-reference key rotation.

PostgreSQL deployments also require the independent tenant-context signing secret `SYNAPSE_TENANT_CONTEXT_HMAC_KEY`: generate 32 random bytes and encode them as exactly 64 hexadecimal characters (for example, `openssl rand -hex 32`). Inject the same value into the migration process and every engine replica, store it in the deployment secret manager, and preserve it across backup/restore. PostgreSQL stores a protected copy in `synapse_private.tenant_context_keys`; the runtime role can execute the verifier but must not read the key. A missing or mismatched value must fail startup/tenant-context verification closed. Do not rotate it independently of the database and all application replicas; use a coordinated, reviewed migration and rollout.

Schema migration v12 stores the tenant reference derived from this stable key in the per-tenant receipt-chain head. Existing bindings are backfilled from signed receipt payloads. The PostgreSQL migration requires the configured non-superuser migration role to own both receipt tables; within the same migration transaction it temporarily removes FORCE ROW LEVEL SECURITY while holding the table locks, reads all tenant histories, and restores FORCE before commit. It does not grant BYPASSRLS or change runtime policies. Conflicting tenant bindings, unbound legacy receipts, historical orphan chain heads, or unexpected table ownership stop the migration. A pre-v12 empty chain-head row with no receipt hash, receipt row, or tombstone is discarded because it carries no erasure history and can be safely rebound on first use. After migration, subject-attributed API ingestion and erasure fail closed when the configured key does not match the stored binding. Restore the original tombstone key; do not generate a replacement to get the service running. Re-run PostgreSQL role provisioning after migration so the runtime role has no direct UPDATE permission on the chain-head table.

Keep retired key versions in the keyring until every record derived with them has been erased or deliberately migrated. Removing an old key too early makes those old subject references undiscoverable. Schema migration v16 persists a tenant-scoped HMAC fingerprint of each configured version's actual key bytes, keyed by the independent stable tombstone key. The service rejects ingestion/erasure when a version label is presented with different bytes. Rotate by adding a new label (for example `v2`) while retaining `v1`; remove `v1` only after all records and trace evidence derived from it have been migrated or erased. The first v16 rollout establishes initial fingerprints from the configured keyring, so verify historical key material before applying v16; it cannot retroactively detect a replacement made before fingerprints existed. The erasure service checks the tenant's stored memory references and trace evidence against the configured key versions before it can issue a `COMPLETED` receipt. If a stored reference uses a missing or malformed version, the operation fails closed and records a `PARTIAL` receipt with `subject_reference_key_version_missing`; restore the missing key version and retry. This check is intentionally conservative: an unknown version anywhere in that tenant's in-scope memory/trace data blocks completion because ownership cannot be proven.

## 2. Configure the Ed25519 receipt-signing key

Generate an Ed25519 key pair and print the raw private seed and public key as base64:

```powershell
python -c "import base64; from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey; from cryptography.hazmat.primitives.serialization import Encoding,PrivateFormat,PublicFormat,NoEncryption; k=Ed25519PrivateKey.generate(); print('PRIVATE='+base64.b64encode(k.private_bytes(Encoding.Raw,PrivateFormat.Raw,NoEncryption())).decode()); print('PUBLIC='+base64.b64encode(k.public_key().public_bytes(Encoding.Raw,PublicFormat.Raw)).decode())"
```

Set the private seed only as a protected server secret:

```text
SYNAPSE_ERASURE_SIGNING_KEY_ID=signing-v1
SYNAPSE_ERASURE_SIGNING_KEY=<base64-encoded-32-byte-private-seed>
# Optional JSON object mapping retired signing IDs to base64 raw public keys:
SYNAPSE_ERASURE_VERIFY_KEYS={"signing-v0":"<base64-encoded-32-byte-public-key>"}
```

The active public key is derived from the configured private seed automatically.
`SYNAPSE_ERASURE_VERIFY_KEYS` supplies verification-only public keys for receipts
signed by retired key IDs. It must be a JSON object with unique, safe key IDs
and base64-encoded 32-byte Ed25519 public keys (maximum 128 entries and 32 KiB).
Duplicate IDs, invalid base64, wrong key lengths, or a conflicting public key
for the active ID fail configuration. The public keys are not confidential, but their
integrity is security-sensitive: protect this setting from unauthorized edits.
Do not reuse the subject-reference HMAC key as the receipt-signing key.

### Signing-key rotation

1. Generate a new Ed25519 key pair and assign a new key ID. Keep the old
   private key protected until the rollout is complete; do not put it in the
   verification ring.
2. First distribute the new public key in `SYNAPSE_ERASURE_VERIFY_KEYS` to
   every engine replica while all replicas still sign with the old active key.
   This prepares every replica to verify receipts from either key.
3. After all replicas have the expanded verification ring, change the active
   `SYNAPSE_ERASURE_SIGNING_KEY_ID` and private seed to the new pair. During
   a rolling deployment, old and new replicas can both verify receipts created
   by either version.
4. Keep the old public key in the ring for as long as any stored receipt,
   tombstone retry, backup restore, or external verifier may need it. Remove
   it only after the corresponding receipt history has passed an approved
   retention/retirement process. The current receipt ledger is append-only and
   has no automated retention job, so do not assume an old public key is safe
   to remove.
5. Test a repeated erasure request for an already-erased subject and verify
   that it returns the original receipt hash and original signing-key ID.

The offline CLI still accepts one public key per invocation; use the public
key matching the receipt envelope's `signing_key_id`.

## 3. Associate memories with a subject

When ingesting a memory through the API, include the same stable, opaque external subject identifier:

```json
{
  "content": "A memory to associate with an external subject",
  "subject_id": "customer-record-opaque-id"
}
```

The API derives both a versioned tenant-scoped `subject_ref` and a stable tenant-scoped `tombstone_ref` at the trusted boundary. The raw identifier and both derivation inputs are not stored in the memory row or receipt. Subject-attributed writes require both references; a subject reference without its tombstone reference is rejected. Do not use an email address or phone number unless the integrating application deliberately chooses it as its opaque stable identifier and protects it in transit; prefer an internal random subject ID. Synapse does not normalize identifiers, so use the same exact identifier for ingestion and deletion.

Records ingested without `subject_id` remain unclassified and cannot be found by a subject-scoped deletion request. For a deployment that processes only data covered by its subject-erasure workflow, enable strict attribution:

```text
SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION=true
```

Strict mode fails startup unless the subject-reference keyring, stable tombstone key, and Ed25519 receipt-signing key are configured. It rejects API ingestion without `subject_id`, bulk-ingestion items without their own `subject_id`, unclassified calls made directly through `MemoryManager`, and unclassified inserts made directly through the SQLite/PostgreSQL store APIs. The HTTP API and configured `MemoryManager` also verify the tenant's persisted stable-key binding before subject-attributed writes. Integrations that call low-level storage methods directly must call `SubjectErasureService.verify_tombstone_key_continuity(tenant_id)` before writing; the storage backend does not hold the tombstone secret and cannot recompute that binding itself. Generic deployments leave the setting unset/false and retain backward-compatible unclassified ingestion. Applications with separate/custom storage writers must enforce the same attribution and key-continuity policy in those writers.

Subject-attributed writes fail closed when PostgreSQL is unavailable because an in-process fallback cache cannot verify the durable tombstone ledger.

Python SDK callers can use the same association consistently:

```python
client.create_memory("A memory", subject_id="customer-record-opaque-id")
result = client.retrieve("What do we know?", subject_id="customer-record-opaque-id")
receipt_result = client.erase_subject("customer-record-opaque-id")
```

## 4. Request deletion

The endpoint is:

```http
POST /api/memories/erase-subject
```

It requires the `memories:delete` API scope. Example body:

```json
{
  "subject_id": "customer-record-opaque-id"
}
```

Tenant identity is resolved from the authenticated API key. A caller cannot widen the deletion scope by supplying another tenant. The identifier is in the request body rather than the URL to avoid putting it in ordinary access-log paths.

A successful response contains a signed receipt with status `COMPLETED`. A recoverable operation failure may return a signed `PARTIAL` receipt. If the database is unavailable and no receipt can be durably written, the API returns an error instead of claiming success.

The response also includes `operation_audit_persisted`. This indicates whether the supplementary `auth_audit_logs` row containing the receipt ID and payload hash was committed before the HTTP response. A value of `false` does not reverse a completed erasure or invalidate its signed receipt; it means the separate operational audit row could not be committed at response time and remains queued for retry. The signed erasure receipt is the authoritative durable evidence.

New receipts use schema version 3. The `memory_store` target records both the
number of memory-lineage references removed and the remaining invalid lineage
references; a `VERIFIED` target requires the latter to be zero. Erasure clears
dangling or cross-subject lineage pointers in surviving memories within the
tenant. New lineage writes are restricted to memories with the same subject
binding. The offline verifier continues to accept valid schema-v1 and schema-v2
receipts for backward compatibility.

## 5. Verify a receipt offline

Save the returned `receipt` object as a JSON file and save the base64 public key in a separate text file. Then run:

```powershell
synapse-memory-verify-erasure-receipt .\receipt.json --public-key .\erasure-public-key.txt
```

To verify that a receipt links to a known prior receipt, supply its payload hash:

```powershell
synapse-memory-verify-erasure-receipt .\receipt-2.json --public-key .\erasure-public-key.txt --expected-previous-hash <prior-payload-sha256>
```

The verifier checks the strict receipt schema, canonical payload digest, Ed25519 signature (including the signing-key ID), and optional previous-hash link. A signature authenticates the receipt; it does not independently prove physical deletion.

## 6. Storage and deployment notes

- Schema migration v8 adds nullable `subject_ref` and its tenant index.
- Schema migration v9 adds the per-tenant receipt-chain head and append-only receipt ledger.
- Schema migration v10 adds the stable tombstone reference to memories and a tenant-isolated, append-only `subject_erasure_tombstones` ledger.
- Schema migration v11 advances the per-tenant receipt-chain head through an owner-controlled database trigger after receipt insertion; the runtime role does not directly update chain-head rows.
- Schema migration v12 binds each receipt-chain head to the stable tombstone key using signed receipt history; the PostgreSQL backfill temporarily relaxes FORCE RLS only for the table-owning migration role and restores it in the same transaction.
- Schema migration v16 adds the tenant-scoped append-only `subject_ref_key_bindings` table. Re-run `scripts/provision_db_roles.py` after migration so the runtime role receives SELECT/INSERT only under signed tenant RLS.
- Subject-scoped retrieval events persist each evidence item's tenant-scoped pseudonymous `subject_ref` (never the raw external subject ID). Erasure scrubs evidence by both memory ID and subject reference, so a trace remains attributable even if its memory row was hard-deleted earlier.
- A successful erasure atomically commits memory deletion, trace-evidence scrubbing, the signed receipt, and the tombstone. Later writes for the same stable tombstone reference are rejected, including after ordinary subject-reference key rotation.
- Legacy trace evidence without a `subject_ref` can be resolved while its referenced memory row still exists. If a legacy memory/lineage reference is already orphaned, its subject cannot be established; the operation returns a signed `PARTIAL` receipt with `trace_attribution_unverifiable` rather than claiming completion. Reconcile such records using an independently trusted lineage source before retrying.
- The tombstone ledger is append-only. There is no normal restore/unblock API in v0; do not delete tombstones manually to permit re-ingestion.
- PostgreSQL runtime roles need the updated table grants. In migrate-then-run deployments, rerun `scripts/provision_db_roles.py` after migrations so the runtime role receives the explicit receipt-head and append-only receipt privileges.
- Memory deletion, removal of matching subject-attributed evidence and memory-ID lineage references, post-checks, receipt insertion, and chain-head advancement share one database transaction. The trace post-check also verifies that no evidence still carries the erased subject reference.
- v0 does not purge backups, replicas, infrastructure snapshots, application logs, external processors, or model weights. These remain explicit receipt exclusions and require separate controls.
- SQLite row deletion does not guarantee secure erasure from WAL files, backups, filesystem snapshots, or storage media. Use the receipt's exclusions and your own retention/backup procedures when assessing coverage.
- Tombstones contain stable pseudonymous references and receipt hashes. They are not anonymous data. Their long-lived blocking purpose must be assessed in the controller's retention policy and with qualified counsel; v0 does not establish a legal retention basis or implement expiry.

## 7. Receipt retention

The receipt ledger is append-only in v0 and stores the pseudonymous subject_ref for audit linkage. That value is still pseudonymous personal data, not anonymous data. v0 does not implement a retention schedule or purge workflow for receipts. Define and approve a retention policy before production use; do not assume the ledger can be retained indefinitely or is exempt from applicable retention and deletion obligations.

For the complete target-by-target deletion coverage, exclusions, and completion semantics, see [DPDP Erasure v0 — Deletion Coverage and Evidence Matrix](DPDP_ERASURE_COVERAGE.md).


For the technical dependencies, restore-order constraints, and controller
decisions that must precede any expiry or compaction implementation, see
[Erasure Evidence and Tombstone Retention Framework](ERASURE_EVIDENCE_RETENTION_FRAMEWORK.md).

See also [ERASURE_RETENTION_DECISION_MEMO.md](ERASURE_RETENTION_DECISION_MEMO.md) for the controller decision record covering receipt/tombstone retention and key/backup dependencies; no retention period is approved by engineering.
