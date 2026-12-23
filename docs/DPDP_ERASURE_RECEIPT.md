# DPDP Erasure Receipt v0 — Operator Guide

This feature adds subject-scoped deletion and a signed evidence receipt to Synapse Memory. It is technical infrastructure, not a legal certification or a guarantee about systems outside the configured database and built-in trace store.

## 1. Configure subject-reference keys

Generate at least 32 random bytes and base64-encode them:

~~~powershell
python -c "import secrets,base64; print(base64.b64encode(secrets.token_bytes(32)).decode())"
~~~

Configure the keyring as JSON. The first version is used for new records. All configured versions are used when locating records for both subject-scoped retrieval and deletion.

~~~text
SYNAPSE_SUBJECT_REF_KEYS={"v1":"<base64-encoded-32-byte-or-longer-secret>"}
SYNAPSE_SUBJECT_REF_CURRENT_VERSION=v1
SYNAPSE_SUBJECT_TOMBSTONE_KEY=<base64-encoded-stable-32-byte-or-longer-secret>
~~~

Generate the tombstone key independently using the same secrets.token_bytes(32) command. It must not be reused from the rotating subject-reference keyring. Back it up as a long-lived secret: losing or rotating it without a controlled tombstone migration would make existing erasure blocks undiscoverable. Do not rotate this key as part of ordinary subject-reference key rotation.

Schema migration v13 also requires a separate PostgreSQL tenant-context HMAC key. Set `SYNAPSE_TENANT_CONTEXT_HMAC_KEY` to the same 64-hex-character value (32 random bytes) on the migration process and all engine replicas. The database stores a protected copy in `synapse_private.tenant_context_keys`; the runtime role can execute the verifier but cannot read the key. Restore the exact key after a database restore. Do not rotate it independently of the database and every application replica.

Schema migration v12 stores the tenant reference derived from this stable key in the per-tenant receipt-chain head. Existing bindings are backfilled from signed receipt payloads. The PostgreSQL migration requires the configured non-superuser migration role to own both receipt tables; within the same migration transaction it temporarily removes FORCE ROW LEVEL SECURITY while holding the table locks, reads all tenant histories, and restores FORCE before commit. It does not grant BYPASSRLS or change runtime policies. Conflicting tenant bindings, unbound legacy receipts, historical orphan chain heads, or unexpected table ownership stop the migration. A pre-v12 empty chain-head row with no receipt hash, receipt row, or tombstone is discarded because it carries no erasure history and can be safely rebound on first use. After migration, subject-attributed API ingestion and erasure fail closed when the configured key does not match the stored binding. Restore the original tombstone key; do not generate a replacement to get the service running. Re-run PostgreSQL role provisioning after migration so the runtime role has no direct UPDATE permission on the chain-head table.

Keep retired key versions in the keyring until every record derived with them has been erased or deliberately migrated. Removing an old key too early makes those old subject references undiscoverable. The erasure service checks the tenant's stored memory references and trace evidence against the configured key versions before it can issue a `COMPLETED` receipt. If a stored reference uses a missing or malformed version, the operation fails closed and records a `PARTIAL` receipt with `subject_reference_key_version_missing`; restore the missing key version and retry. This check is intentionally conservative: an unknown version anywhere in that tenant's in-scope memory/trace data blocks completion because ownership cannot be proven.

## 2. Configure the Ed25519 receipt-signing key

Generate an Ed25519 key pair and print the raw private seed and public key as base64:

~~~powershell
python -c "import base64; from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey; from cryptography.hazmat.primitives.serialization import Encoding,PrivateFormat,PublicFormat,NoEncryption; k=Ed25519PrivateKey.generate(); print('PRIVATE='+base64.b64encode(k.private_bytes(Encoding.Raw,PrivateFormat.Raw,NoEncryption())).decode()); print('PUBLIC='+base64.b64encode(k.public_key().public_bytes(Encoding.Raw,PublicFormat.Raw)).decode())"
~~~

Set the private seed only as a protected server secret:

~~~text
SYNAPSE_ERASURE_SIGNING_KEY_ID=signing-v1
SYNAPSE_ERASURE_SIGNING_KEY=<base64-encoded-32-byte-private-seed>
~~~

Keep the public key separately and distribute it to receipt verifiers. Retain historical public keys for as long as receipts signed by their corresponding private keys must remain verifiable. Do not reuse the subject-reference HMAC key as the signing key.

## 3. Associate memories with a subject

When ingesting a memory through the API, include the same stable, opaque external subject identifier:

~~~json
{
  "content": "A memory to associate with an external subject",
  "subject_id": "customer-record-opaque-id"
}
~~~

The API derives both a versioned tenant-scoped subject_ref and a stable tenant-scoped tombstone_ref at the trusted boundary. The raw identifier and both derivation inputs are not stored in the memory row or receipt. Subject-attributed writes require both references; a subject reference without its tombstone reference is rejected. Prefer an internal random subject ID. Synapse does not normalize identifiers, so use the same exact identifier for ingestion and deletion.

Records ingested without subject_id remain unclassified and cannot be found by a subject-scoped deletion request. For a deployment that processes only data covered by its subject-erasure workflow, enable strict attribution:

~~~text
SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION=true
~~~

Strict mode fails startup unless the subject-reference keyring, stable tombstone key, and Ed25519 receipt-signing key are configured. It rejects API ingestion without `subject_id`, bulk-ingestion items without their own `subject_id`, unclassified calls made directly through `MemoryManager`, and unclassified inserts made directly through the SQLite/PostgreSQL store APIs. The HTTP API and configured `MemoryManager` also verify the tenant's persisted stable-key binding before subject-attributed writes. Integrations that call low-level storage methods directly must call `SubjectErasureService.verify_tombstone_key_continuity(tenant_id)` before writing; the storage backend does not hold the tombstone secret and cannot recompute that binding itself. Generic deployments leave the setting unset/false and retain backward-compatible unclassified ingestion. Applications with separate/custom storage writers must enforce the same attribution and key-continuity policy in those writers.

Subject-attributed writes fail closed when PostgreSQL is unavailable because an in-process fallback cache cannot verify the durable tombstone ledger.

Python SDK callers can use the same association consistently:

~~~python
client.create_memory("A memory", subject_id="customer-record-opaque-id")
result = client.retrieve("What do we know?", subject_id="customer-record-opaque-id")
receipt_result = client.erase_subject("customer-record-opaque-id")
~~~

## 4. Request deletion

The endpoint is:

~~~http
POST /api/memories/erase-subject
~~~

It requires the memories:delete API scope. Tenant identity is resolved from the authenticated API key. A caller cannot widen the deletion scope by supplying another tenant. The identifier is in the request body rather than the URL to avoid putting it in ordinary access-log paths.

A successful response contains a signed receipt with status COMPLETED. A recoverable operation failure may return a signed PARTIAL receipt. If the database is unavailable and no receipt can be durably written, the API returns an error instead of claiming success.

The response also includes `operation_audit_persisted`. This indicates whether the supplementary `auth_audit_logs` row containing the receipt ID and payload hash was committed before the HTTP response. A value of `false` does not reverse a completed erasure or invalidate its signed receipt; it means the separate operational audit row could not be committed at response time and remains queued for retry. The signed erasure receipt is the authoritative durable evidence.

## 5. Verify a receipt offline

Save the returned receipt object as a JSON file and save the base64 public key in a separate text file. Then run:

~~~powershell
synapse-memory-verify-erasure-receipt .\receipt.json --public-key .\erasure-public-key.txt
~~~

To verify that a receipt links to a known prior receipt, supply its payload hash:

~~~powershell
synapse-memory-verify-erasure-receipt .\receipt-2.json --public-key .\erasure-public-key.txt --expected-previous-hash <prior-payload-sha256>
~~~

Schema-v2 receipts include a signed pseudonymous tenant_ref. For a tenant-specific archive, derive the expected value inside the trusted environment that holds the stable tombstone key, then pass it to the verifier. Do not put the raw tenant ID in an archive or receipt:

~~~python
from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring

keyring = SubjectReferenceKeyring.from_env()
expected_tenant_ref = keyring.derive_tenant_ref("internal-tenant-id")
print(expected_tenant_ref)
~~~

~~~powershell
synapse-memory-verify-erasure-receipt .\receipt.json --public-key .\erasure-public-key.txt --expected-tenant-ref tr1:<64-hex-digest>
~~~

The verifier checks the strict receipt schema, canonical payload digest, Ed25519 signature (including the signing-key ID), and optional previous-hash and expected-tenant links. Supplying --expected-tenant-ref verifies the signed tenant association for schema-v2 receipts. Legacy schema-v1 receipts remain signature-verifiable for compatibility, but cannot satisfy an expected-tenant check because they contain no signed tenant binding.

A signature authenticates the receipt; it does not independently prove physical deletion or deletion outside the documented in-scope targets.

## 6. Storage and deployment notes

- Schema migration v8 adds nullable subject_ref and its tenant index.
- Schema migration v9 adds the per-tenant receipt-chain head and append-only receipt ledger.
- Schema migration v10 adds the stable tombstone reference to memories and a tenant-isolated, append-only `subject_erasure_tombstones` ledger.
- Schema migration v11 advances the per-tenant receipt-chain head through an owner-controlled database trigger after receipt insertion; the runtime role does not directly update chain-head rows.
- Schema migration v12 binds each receipt-chain head to the stable tombstone key using signed receipt history; the PostgreSQL backfill temporarily relaxes FORCE RLS only for the table-owning migration role and restores it in the same transaction.
- Subject-scoped retrieval events persist each evidence item's tenant-scoped pseudonymous `subject_ref` (never the raw external subject ID). Erasure scrubs evidence by both memory ID and subject reference, so a trace remains attributable even if its memory row was hard-deleted earlier.
- A successful erasure atomically commits memory deletion, trace-evidence scrubbing, the signed receipt, and the tombstone. Later writes for the same stable tombstone reference are rejected, including after ordinary subject-reference key rotation.
- Legacy trace evidence without a subject_ref can be resolved while its referenced memory row still exists. If a legacy memory/lineage reference is already orphaned, its subject cannot be established; the operation returns a signed PARTIAL receipt with trace_attribution_unverifiable rather than claiming completion.
- The tombstone ledger is append-only. There is no normal restore/unblock API in v0; do not delete tombstones manually to permit re-ingestion.
- PostgreSQL runtime roles need the updated table grants. In migrate-then-run deployments, rerun scripts/provision_db_roles.py after migrations so the runtime role receives explicit receipt-head, append-only receipt and tombstone privileges.
- Memory deletion, removal of matching subject-attributed evidence and memory-ID lineage references, post-checks, receipt insertion, and chain-head advancement share one database transaction. The trace post-check also verifies that no evidence still carries the erased subject reference.
- v0 does not purge backups, replicas, infrastructure snapshots, application logs, external processors, or model weights. These remain explicit coverage exclusions and require separate controls.
- SQLite row deletion does not guarantee secure erasure from WAL files, backups, filesystem snapshots, or storage media. PostgreSQL row deletion does not sanitize dead tuples, WAL/PITR archives, replication slots, replicas, backups, or infrastructure snapshots.
- Tombstones and receipt subject/tenant references are pseudonymous/linkable data, not anonymous data. Their retention and purge obligations must be assessed under the controller's approved policy and with qualified counsel; v0 does not implement expiry.

## 7. Receipt retention

The receipt ledger is append-only in v0 and stores pseudonymous references for tenant and subject audit linkage. v0 does not implement a retention schedule or purge workflow for receipts or tombstones. Define and approve a retention policy before production use; do not assume the ledger can be retained indefinitely or is exempt from applicable retention and deletion obligations.

For the complete target-by-target coverage statement, see [DPDP Erasure v0 — Deletion Coverage and Evidence Matrix](DPDP_ERASURE_COVERAGE.md).
