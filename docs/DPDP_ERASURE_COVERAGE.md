# DPDP Erasure v0 — Deletion Coverage and Evidence Matrix

**Status:** Engineering scope record for the 1.5.3 candidate  
**Applies to:** Configured SQLite and PostgreSQL memory stores and the built-in agent-run trace store.

This is an engineering coverage statement, not a legal conclusion or certification.

## PostgreSQL tenant isolation prerequisite

Schema migration v13 uses signed tenant-context assertions for every tenant-scoped PostgreSQL RLS policy. The assertion binds tenant ID, database name, authenticated database login, backend PID and transaction ID. The HMAC key is stored in a private schema and is not readable by the runtime role. A raw `app.current_tenant` GUC is not an authenticated identity. Deployment and recovery must preserve the exact `SYNAPSE_TENANT_CONTEXT_HMAC_KEY` across the database and every engine replica; see `SECURITY.md` and `docs/backup-recovery.md`.

## Coverage matrix

| Data surface | v0 behavior | Evidence / boundary |
|---|---|---|
| Memory records in the configured store | Deletes rows for the authenticated tenant and every retained subject-reference key version, including superseded rows carrying the subject reference. | Transactional delete and real remaining-row count are required for COMPLETED. |
| Encrypted memory content | Removed with the matching memory row. | Row deletion is not physical media sanitization. |
| Plaintext search projection (content_plain) | Removed with the matching memory row. | It is a column on the memory row, not a separately managed external index. |
| Embedding/vector columns stored on the memory row | Removed with the matching memory row. | Separate vector services or external indexes are not covered unless independently integrated and verified. |
| Built-in agent-run retrieval evidence | Removes matching memory_evidence entries by memory ID or subject reference and removes matching supersedes/superseded_by lineage references. Performs an in-transaction post-check. | Run/event history and unrelated evidence remain. |
| Legacy trace evidence without subject_ref | Attempts ownership resolution through surviving memory rows. | If an orphan cannot be attributed safely, the operation fails closed and returns PARTIAL; it does not guess ownership. |
| Re-ingestion after successful erasure | Blocks subject-attributed writes using a stable tenant-scoped tombstone reference. | Tombstone checks share the storage transaction/lock boundary with single and bulk ingestion. The dedicated tombstone key must remain stable and recoverable. |
| Erasure receipts and tombstones | Retained as append-only, pseudonymous audit/blocking records. | They are not erased by the subject-erasure operation. Their retention basis and duration require an approved policy. |
| In-process embedding cache | The 1.5.3 candidate removes the built-in `EmbeddingManager` plaintext-keyed LRU cache; original text and embedding results are not retained by that cache. | This takes effect only after all workers upgrade and restart. Application, SDK, proxy, provider, or custom caches outside the engine remain excluded and need a separately verified invalidation adapter. |
| Backups, snapshots, WAL/PITR archives, replicas and replication slots | Not purged by v0. | Row-level SQL deletion does not sanitize historical database copies or physical storage remnants. |
| Application logs, external processors, analytics stores and model weights | Not purged by v0. | The integrating controller must inventory and operate those systems separately. |
| Custom storage writers / external vector stores | Not automatically covered. | Custom writers must enforce subject attribution and tombstone checks; external stores need a separately implemented and verified adapter. |

## Operations that are not subject erasure

The following compatibility/lifecycle endpoints have narrower semantics and do not produce a subject-erasure receipt:

- `DELETE /api/memories/{memory_id}` deletes one memory row only. It does not scrub matching agent-run evidence or create a subject tombstone.
- `POST /api/memories/clear` and legacy `POST /api/security/gdpr-delete` clear the authenticated tenant's memory rows only. They do not establish per-subject erasure or re-ingestion blocks.
- `DELETE /api/agent-runs/{run_id}` deletes that run's trace history only; it does not erase associated memory records.

These endpoints now identify their narrower scope in their responses. Do not treat them as substitutes for `POST /api/memories/erase-subject`. Deleting a memory row before subject-scoped erasure can leave legacy trace evidence without a surviving owner; the later subject-erasure operation deliberately returns PARTIAL rather than guessing which subject owned that orphan.

## Completion semantics

A COMPLETED receipt means the configured in-scope memory-store deletion and built-in trace-evidence cleanup completed and their implemented post-checks found no remaining matching rows or evidence references in those targets.

A COMPLETED receipt does not mean every copy across the controller's technology estate has been erased; backups, replicas, WAL/PITR archives, logs, external processors or model weights have been purged; physical media remnants have been sanitized; or legal obligations have been met.

Any configured target that fails or cannot be verified must produce PARTIAL or an operation error, never a false COMPLETED result.

## Operational prerequisites

1. Configure the subject-reference keyring, stable tombstone key, and Ed25519 receipt signer.
2. Keep all subject-reference key versions needed to locate existing records. Erasure fails closed with a signed PARTIAL receipt if an in-scope memory or trace reference uses an unknown/missing key version. Do not rotate the tombstone key during ordinary key rotation.
3. Enable SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION=true when all newly ingested data must be subject-attributable. Custom writers must independently enforce the same rule.
4. Back up and recover the encryption key, subject-reference keyring, stable tombstone key, receipt-signing private key, and historical receipt-verification public keys through protected secret-management procedures.
5. Define retention and expiry procedures for backups, replicas, logs, receipts and tombstones before production use.
6. Re-run PostgreSQL role provisioning after schema migrations, and verify the runtime role has no unintended direct role memberships.

## Regression evidence

Relevant automated coverage:
- sdk/python/tests/test_subject_erasure_service.py
- sdk/python/tests/test_subject_erasure_storage.py
- sdk/python/tests/test_subject_erasure_concurrency.py
- sdk/python/tests/test_subject_erasure_traces.py
- sdk/python/tests/test_erasure_receipt.py
- sdk/python/tests/test_db_role_provisioning.py

The suite uses deterministic synthetic records. Passing it is implementation evidence, not independent production-workload validation.

See the [operator guide](DPDP_ERASURE_RECEIPT.md) and [backup and recovery](backup-recovery.md) for configuration and recovery instructions.
