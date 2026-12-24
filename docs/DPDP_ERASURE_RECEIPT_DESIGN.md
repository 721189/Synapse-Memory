# DPDP Erasure Receipt v0 — Architecture Decision Record

**Status:** In implementation on `feat/dpdp-erasure-receipt`  
**Target package release:** `synapse-memory-engine 1.5.3`  
**Decision scope:** Subject association, deletion boundary, verification, and receipt evidence.

## 1. Product boundary

Synapse Memory will provide technical deletion operations and verifiable evidence about the operations it actually performed. It is not a Consent Manager, legal-compliance certification, or substitute for an organization's legal assessment.

A valid receipt proves the integrity and origin of the recorded operation. It does not independently prove that every copy in backups, external processors, logs, model weights, or infrastructure outside the configured adapters has been erased.

## 2. Subject association

- Keep `tenant_id` as the isolation boundary.
- Add a nullable `subject_ref` to memory rows and an index on `(tenant_id, subject_ref)`.
- The raw subject identifier is an opaque identifier supplied by the integrating application. It is accepted transiently at a trusted API boundary and is never stored in a memory row, receipt, or application log.
- Derive a deterministic, tenant-scoped reference using HMAC-SHA256 with domain separation. Store a versioned representation such as `v1:<hex-digest>`.
- Derive a second, stable tenant-scoped `tombstone_ref` using a dedicated HMAC-SHA256 key that is independent of the rotating subject-reference keyring. Its key must be backed up and retained for the lifetime of erasure blocks.
- Subject-attributed writes must carry both references. The database storage layer checks the tombstone ledger inside the same transaction/lock boundary as the insert. A subject reference without a tombstone reference is rejected.
- Subject-reference key rotation must not change the tombstone reference. Rotating the dedicated tombstone key is not supported without a separate, controlled tombstone migration.
- Use a versioned key ring, not an unkeyed hash. Subject-scoped retrieval and deletion requests must derive candidate references for every retained key version so they can find rows written before key rotation. Operators must retain old derivation keys until references have been migrated or the associated data has been erased.
- Treat each key-version label as immutable per tenant. Schema migration v16 persists a tenant-scoped HMAC fingerprint of each version's actual key bytes, keyed by the independent stable tombstone key. Reusing a label with different bytes fails closed before ingestion or erasure; legitimate rotation adds a new label while retaining old versions. The first v16 rollout establishes initial fingerprints from configured secrets, so operators must verify historical key material before applying that migration.
- Do not infer a subject from `source_id`, content, email-like strings, or other memory fields.
- Existing rows remain unclassified (`subject_ref IS NULL`). They cannot be reported as erased by a subject-scoped operation.
- Deployments that require every newly ingested memory to be attributable enable `SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION=true`. Startup then requires the subject-reference/tombstone keyring and receipt-signing key; the HTTP ingestion route, `MemoryManager`, and SQLite/PostgreSQL store insertion methods reject writes without both derived references. Generic deployments remain backward-compatible when the setting is false. Custom writers outside these boundaries must enforce the same policy themselves.

The core storage and manager layers receive only the derived `subject_ref` and `tombstone_ref`; only the trusted API boundary handles the raw subject identifier. Direct SDK integrations must use the same derivation helper and protect both key materials as secrets.

## 3. Deletion contract

- Provide a dedicated subject-scoped deletion operation. Never reuse tenant-wide `clear_memories`.
- Require an authenticated administrative scope and resolve the tenant from the authenticated principal. A caller-supplied tenant value must not widen access.
- Delete only rows matching both the effective tenant and one of the derived subject references.
- Include superseded memory rows; they are still retained personal data.
- Execute deletion and its post-delete verification in one database transaction where the backend supports it.
- Acquire the same stable tombstone lock used by ingestion, then atomically commit the tombstone, deletion, trace scrub, post-check, signed receipt, and chain-head update. A failed operation rolls back the tombstone as well as the deletion.
- Reject later subject-attributed writes for an existing tombstone. PostgreSQL disconnected fallback must reject subject-attributed writes because it cannot verify the authoritative ledger.
- Tombstones are append-only and remain active indefinitely in v0. No ordinary restore/unblock operation is provided.
- Verify with a real count query for all candidate references. A zero count is required for a successful memory-store result.
- Storage unavailability, partial adapter coverage, or failed verification must never be reported as successful completion.
- SQLite WAL files, filesystem snapshots, backups, replicas, and external processors are outside the guarantees of a row-level SQL delete unless separately configured and verified.
- In PostgreSQL, `DELETE` removes matching rows logically but does not sanitize dead tuples or guarantee removal from WAL, PITR archives, replication slots, replicas, backups, or infrastructure snapshots. Those copies remain outside the v0 erasure guarantee and must be covered by separate retention and infrastructure controls.
- Legacy rows without a subject reference remain unclassified; the system must not infer their subject or claim they were erased by a subject-scoped request.

## 4. Related agent-run evidence

Agent-run retrieval events can retain memory IDs in their `memory_evidence` metadata. The implementation must inspect the trace schema and define a deterministic cleanup/redaction operation for references to deleted memory IDs. It must not delete unrelated run history or claim that arbitrary historical metadata has been erased. Trace cleanup must be included in the operation result and receipt as a separate target.

## 5. Receipt contract

The receipt is a strict, versioned, PII-minimized data structure. It may contain:
- receipt schema version and opaque receipt ID;
- tenant-scoped pseudonymous subject reference and key version;
- request and completion timestamps;
- operation status (`COMPLETED` or `PARTIAL`);
- per-target attempted/deleted/remaining counts and verification result;
- controlled error codes (never raw exception strings);
- explicit exclusions and their configured retention/processing status;
- previous receipt hash, canonical payload digest, signing-key ID, and signature.

It must not contain raw subject identifiers, names, email addresses, phone numbers, prompts, transcripts, memory content, IP addresses, or arbitrary caller-supplied payloads.

Canonicalize the fixed receipt payload using the implementation's constrained canonical-JSON profile before hashing. Do not treat this as a general-purpose RFC 8785 implementation for arbitrary JSON values unless full RFC 8785 conformance is separately established. Hash with SHA-256, chain receipts per tenant, and sign with Ed25519. Chain-head updates require tenant-scoped serialization/locking to prevent concurrent forks. Signing keys must be separate from subject-reference HMAC keys.

## 6. Status semantics

- `COMPLETED`: every configured in-scope target was attempted, its deletion operation succeeded, and its post-check verified zero remaining matches.
- `PARTIAL`: any configured target failed, was unavailable, was skipped, or could not be verified; any declared exclusions remain explicit.
- Unconfigured targets are not silently counted as successful. The receipt must identify coverage limitations.
- A cryptographic signature authenticates the receipt; it does not establish legal sufficiency or independently attest to physical erasure.

## 7. Implementation sequence

1. Add subject-reference derivation and key-version handling with unit tests.
2. Add forward-only schema migration v8 and storage support for `subject_ref` in SQLite and PostgreSQL.
3. Add stable tombstone derivation, migration v10, and tenant-isolated append-only tombstone storage.
4. Thread both derived references through every ingestion outcome (CREATE, MERGE, REJECT).
5. Implement tenant-scoped subject deletion and real post-checks for both stores.
6. Inspect and implement related trace-reference cleanup.
7. Implement the strict receipt schema, the constrained canonical-JSON profile used by the verifier, Ed25519 signing, and tenant-serialized hash chaining.
8. Implement an offline verifier and end-to-end tests.

## 8. Explicit non-goals for v0

No backup purging, external processor orchestration, model-weight unlearning, KMS/HSM integration, scheduled PDF evidence packs, or legal certification. These are explicit coverage exclusions unless a separately verified adapter is added.


## 9. Operational retention caveat

The v0 receipt ledger is append-only and stores the pseudonymous subject_ref so the signed deletion event can be associated with the subject reference that was processed. That reference remains linkable within the tenant and should be treated as pseudonymous personal data, not anonymous data. The v0 implementation does not define or enforce a receipt-retention period or a retention purge workflow. Operators must define an approved retention policy before production use; do not assume receipts may be retained indefinitely or that the ledger itself is exempt from applicable deletion/retention obligations.
