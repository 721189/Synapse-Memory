# Erasure evidence and tombstone retention decision framework

**Status:** engineering decision framework; no retention period or legal basis is
selected here. Production use remains blocked until the controller's retention
policy and restore obligations are approved by qualified reviewers.

## Why receipts and tombstones are separate

Synapse maintains two different kinds of evidence:

- **Erasure receipts** are signed, append-only evidence of an operation and its
  configured verification results. The payload contains a tenant-scoped
  pseudonymous subject reference and a chain link. A signature authenticates
  the recorded payload; it does not prove physical erasure from excluded
  systems.
- **Tombstones** are stable, tenant-scoped pseudonymous references used to
  block future ingestion for an erased subject. They are an enforcement
  control, not merely an audit record. Removing one can allow a later write
  for the same subject to be accepted.

They must not share one retention rule. A receipt may have a controller-defined
evidence-retention period; a tombstone may need to remain effective for as long
as any recoverable copy of the erased data could be restored or reintroduced.

## Data inventory and technical dependencies

| Data/control | Current behavior | Retirement dependency |
|---|---|---|
| `erasure_receipts` | Append-only signed receipt ledger; payload includes a pseudonymous subject reference and previous-receipt hash. No automated retention job. | A future pruning design needs a verifiable signed checkpoint/compaction protocol. Deleting arbitrary rows breaks historical chain verification. |
| `subject_erasure_tombstones` | Append-only tenant-scoped tombstone ledger; no normal unblock/expiry API. | Do not expire while any backup, WAL/PITR point, replica, snapshot, or external restore source can reintroduce the erased subject's data. Restore must reapply tombstones before serving writes. |
| `erasure_receipt_heads` | Stores the latest receipt-chain hash and tenant binding. | Retain while any receipt history or tombstone depends on the tenant's chain/key binding. A chain checkpoint design must define how the head advances after compaction. |
| Subject-reference HMAC key versions | Versioned keyring; old versions are needed to locate and erase records created under them. | Retain until no in-scope memory or trace evidence references that version and no supported restore can reintroduce such references. |
| Stable tombstone key | Independent long-lived key used to derive stable tombstone references and tenant bindings. | Do not rotate or discard without a reviewed migration that preserves discoverability of every existing tombstone. |
| Receipt-signing private key | Signs new receipts; active key ID is embedded in the signed envelope. | Retire signing capability only after operational signing/rollback needs are resolved. |
| Receipt verification public keys | Verification-only ring supports historical receipt signatures. | Retain while any stored receipt, retained backup, external verifier, or restore process may need to verify a receipt signed by that key. |
| Backups, WAL/PITR, replicas, snapshots | Outside the receipt transaction's physical-erasure guarantee. | Define a maximum restore horizon and a restore-time tombstone replay/control procedure before setting tombstone expiry. |
| `auth_audit_logs` | Separate operational authentication/action audit store with append-only restrictions in PostgreSQL. | Govern separately from signed erasure receipts; avoid duplicating raw subject identifiers or memory content. |

## Non-negotiable safety constraints

1. **No automatic receipt or tombstone expiry is enabled.** Do not add a TTL, scheduled delete, or manual purge command until the policy and chain/recovery consequences are approved.
2. **Tombstone retention must cover the restore horizon.** If an old backup can be restored after a tombstone has expired, the erased subject's data may become writable again. The restore procedure must restore or replay the tombstone state before application traffic is enabled.
3. **Receipt pruning requires chain continuity.** A future implementation must preserve verifiable evidence of the pruned prefix, for example through a signed checkpoint that records the tenant binding, last included receipt hash, range, and checkpoint key ID. A plain SQL delete is not acceptable.
4. **Key retirement follows data retirement.** Removing a subject-reference key before all references are migrated/erased can make records undiscoverable. Removing a receipt verification key before its receipts are retired can make evidence unverifiable.
5. **Pseudonymous does not mean anonymous.** Tombstones, receipt payloads, hashes, and stable references can remain personal data when they can be linked or used to single out a person.
6. **Do not equate a receipt with physical erasure.** Backups, WAL/PITR, replicas, snapshots, external processors, application logs, model weights, and client-side copies require separate controls and evidence.

## Required controller and operator decisions

Before production approval, record decisions for each item below in the controller's privacy/retention register:

- Purpose and lawful basis for retaining signed erasure evidence.
- Whether receipt payloads need the subject reference, or whether a future minimized checkpoint/receipt format can satisfy the purpose with less linkability.
- Receipt retention period, start event, legal holds, exceptions, and approved disposition method.
- Tombstone retention trigger and end condition, tied to backup/WAL/PITR/replica expiry and restore replay guarantees.
- Maximum backup retention and the maximum age of a restore point that can be promoted into service.
- Restore sequence proving tombstones and key material are available before writes are enabled.
- Retention of verification public keys and any external verifier copies.
- Key rotation, compromise, loss, and recovery procedures for the stable tombstone key and subject-reference keyring.
- Access controls, audit access, and secure disposition of retired evidence.

No duration is prescribed by this engineering document. The correct periods depend on the controller's purposes, applicable obligations, contracts, backup design, and operational restore horizon; obtain qualified privacy/legal approval.

## Restore and recovery acceptance test

A future retention implementation must not be approved until an isolated restore drill demonstrates:

1. Restore a backup that predates a completed erasure.
2. Restore the exact stable tombstone key, subject-reference key versions, receipt verification keys, and tenant-context signing configuration.
3. Verify the restored receipt chain and the stable tenant binding.
4. Replay or reconcile the tombstone ledger before enabling application writes.
5. Attempt to re-ingest the erased subject and prove the database/application rejects it.
6. Verify unrelated tenant data remains available and no unrelated tombstone is applied.
7. Record the restore point, tombstone replay result, receipt verification result, and post-check evidence without exporting raw subject identifiers or memory content.

## Current release disposition

- Receipt and tombstone ledgers are append-only; no automated retention/expiry workflow exists.
- There is no normal restore/unblock API for tombstones.
- The stable tombstone key and historical subject-reference key versions must be preserved.
- The receipt verification-key ring must retain public keys for all receipts still operationally relevant.
- Production retention periods, legal basis, legal holds, and approved deletion/compaction workflows remain unresolved.

This framework is engineering evidence, not a legal opinion or a declaration of
DPDP compliance.
