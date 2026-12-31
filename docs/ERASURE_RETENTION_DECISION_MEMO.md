# Erasure Evidence Retention — Controller and Privacy Decision Memo

**Candidate:** Synapse Memory 1.5.3 / PR #155 (draft)  
**Candidate schema:** v27  
**Decision status:** NOT APPROVED — no retention duration or legal basis is selected by this engineering memo.  
**Decision owners:** Data controller / accountable product owner, with qualified privacy/legal review; database/security operations must confirm technical feasibility.

## 1. Purpose and decision boundary

This memo separates the technical retention constraints from the policy decisions that the controller must make. It is intended to support a documented decision on the retention, access, deletion and key-retirement treatment of erasure receipts, subject-erasure tombstones, receipt-chain metadata, recovery artifacts, backups and authentication/security audit events.

It is not a legal opinion, does not determine a lawful basis, and does not claim DPDP compliance. Pseudonymous values, hashes and linked evidence may still be personal data depending on the surrounding information and means reasonably available to identify a person.

No numeric retention period is proposed here. A period must not be selected merely because it is convenient for database operations or because the current implementation has no expiry job.

## 2. Evidence classes are not interchangeable

| Evidence class | What it does | Technical dependency | Current behavior |
|---|---|---|---|
| Signed erasure receipt | Records a completed/partial/failed operation and links it into a tenant receipt chain | Ed25519 signing key ID, retained public verification keys, chain head and prior hashes | Append-only; no automated expiry or pruning |
| Subject-erasure tombstone | Prevents future ingestion for a previously erased subject | Stable tombstone HMAC key and the tenant-bound subject-reference set | Append-only; no unblock/expiry API |
| Subject-reference key binding | Establishes which HMAC key versions were active for a tenant | Historical subject-reference keys and key fingerprints | Append-only; required to verify and locate old reference versions |
| Content-encryption key versions | Decrypt retained memory content/embeddings and backups during rotation/recovery | Ordered encryption keyring and tested restore path | Rotation/re-encryption tooling exists; old keys must remain available while data or backups still use them |
| Recovery bundle | Carries a tenant's receipt chain, tombstones, subject-reference scope and key bindings across pre-erasure restores | Dedicated HMAC bundle-signing key, receipt verification keys and protected external storage | New v27 recovery path; bundle is authenticated, not encrypted |
| Backup / snapshot / WAL / PITR / replica | May contain a point-in-time copy from before an erasure | Backup expiry, WAL/PITR retention, replica lag, key availability and replay process | Outside the receipt's physical-erasure claim; restore must replay later erasures before writes |
| Authentication/security audit events | Record access and security operations, separately from the signed erasure chain | Auth database retention and audit integrity controls | Governed separately; supplementary erasure audit is not a replacement for the signed receipt |

## 3. Decisions required from the controller

The accountable controller and privacy/legal reviewer should explicitly record the answers below for each evidence class. “Keep forever” and “delete immediately” must not be defaulted without examining the purpose, necessity, consequences and applicable legal obligations.

### A. Signed erasure receipts

Decide:
- The documented purpose for retaining a receipt after the deletion operation completes.
- Whether the receipt's pseudonymous subject reference and event metadata are necessary for that purpose.
- Who may verify/read receipts, who may export them, and whether access needs a separate system-level permission.
- The approved retention trigger and duration (for example, a defined period after completion, or an event-based period tied to a documented claim/dispute/audit purpose).
- How legal holds, complaints, investigations and subject requests pause or alter deletion.
- Whether and when receipt-chain compaction is allowed.

Technical constraint: receipt rows are append-only and linked by previous hashes. A plain SQL delete breaks verifiability. Any future compaction must produce a signed, tenant-bound checkpoint that commits to the retained range, first/last receipt identity, terminal hash, checkpoint key ID and verification method. A checkpoint design and independent verification tests must exist before any receipt-pruning job is enabled.

### B. Subject-erasure tombstones

Decide:
- The purpose and lawful retention basis for preserving a pseudonymous block after the erasure event.
- Whether the block should remain while any in-scope restore source can reintroduce the erased data.
- How to treat tombstones after all backups, WAL/PITR archives, replicas, snapshots and external restore sources that predate the erasure have expired or been securely retired.
- Who may access tombstone references and how those references are protected.
- Whether there are any approved conditions under which a tombstone can be retired, and what proof must be recorded first.

Technical constraint: expiring a tombstone while an older restore source can still be replayed may allow erased content to re-enter the system. The implementation has no tombstone expiry/unblock API and must remain that way until policy, restore horizons, signed recovery checkpoints and adversarial tests have been approved. A tombstone must not be deleted merely because its receipt reaches a chosen age.

### C. Subject-reference key versions, bindings and stable tombstone key

Decide:
- How long historical subject-reference keys and key-version bindings must remain available to find and scrub all records created under older versions.
- Who controls access to these keys, how they are escrowed/backed up, and how access is logged.
- What controlled migration is required before key rotation or retirement.
- Whether the stable tombstone key may be rotated only by a migration that preserves every existing tombstone's discoverability.

Technical constraint: the recovery bundle contains the complete subject-reference set captured at erasure time. Schema v27 records it on new tombstones. Existing pre-v27 tombstones receive an empty scope and the automated replay path rejects them; the system must not invent historical references. The stable tombstone key and historical subject-reference keys remain necessary for existing data and restore sources until a separately reviewed migration proves otherwise.

### D. Backup, WAL, PITR, replicas and recovery artifacts

Decide:
- The approved retention period and deletion process for each backup class, WAL archive, snapshot, replica and external restore copy.
- Whether each backup is encrypted, where encryption keys are held, who can restore it and how restores are logged.
- The latest point in time from which an erasure can still be resurrected by a restore.
- The approved external storage location, access policy, encryption and retention for recovery bundles.
- Who owns a restore rehearsal and who approves release of the write fence after all tenant replays succeed.

Technical constraint: restoring a pre-erasure backup requires replay of the newer signed tenant recovery bundle for every tenant before normal writes or external ingestion are enabled. The bundle HMAC key must be independent of content-encryption, subject-reference, tombstone, tenant-context and receipt-signing keys. The bundle is authenticated but not encrypted, so store it as sensitive information in a separately protected location. The current replay API does not pause or fence writers; deployment orchestration must do that.

### E. Receipt-signing and recovery-bundle keys

Decide:
- How long public receipt-verification keys and key-ID mappings must be retained.
- When a private receipt-signing key can be retired from signing use, while still preserving verification of historical receipts.
- How the recovery-bundle HMAC key is backed up and how bundle-key rotation retains old verification keys for every still-recoverable bundle.
- What happens if any key is lost, suspected compromised or unavailable during a restore.

Technical constraint: retiring a key while any retained receipt, recovery bundle, backup or restore process depends on it can make evidence unverifiable or recovery impossible. Key retirement must be tied to verified expiry/retirement of all dependent artifacts, not only current live-database rows.

### F. Authentication/security audit logs

Decide separately:
- The purpose, access policy, retention duration and deletion/hold procedure for authentication/access logs and security-event audit records.
- Whether the supplementary audit event associated with an erasure receipt has a distinct operational purpose and how it is reconciled with the signed receipt.
- What audit evidence must remain after the subject content and subject-reference lookup material are removed.

Technical constraint: authentication/security audit logs are separate from the erasure receipt chain. Do not assume receipt retention automatically determines audit-log retention, or vice versa.

## 4. Retention scenarios the reviewer must test

1. **Normal operation:** an erasure completes, a signed receipt and tombstone are committed, and a later ingestion attempt is rejected.
2. **Pre-erasure restore:** restore an older backup containing the subject, verify every tenant's recovery bundle, replay it before writes, and demonstrate that erased content and built-in trace evidence are absent.
3. **Long-lived restore source:** retain an older backup/WAL copy beyond the nominal receipt period; confirm tombstones and historical keys are not prematurely retired.
4. **Expired restore source:** demonstrate that every source capable of resurrecting the data is expired/retired and the evidence for that fact is recorded before considering tombstone retirement.
5. **Missing key or invalid bundle:** keep writes fenced, fail closed, preserve incident evidence and do not bypass signature or scope verification.
6. **Legal hold:** verify that an approved hold can pause the applicable retention action without silently changing the signed receipt or weakening tenant isolation.
7. **Receipt compaction:** if a future policy permits pruning, independently verify the signed checkpoint and all retained chain proofs before any receipt rows are deleted.

Use synthetic data only. A successful unit/integration test is not proof that a production backup provider, replica topology or legal hold workflow behaves the same way.

## 5. Required decision record

The controller should approve one row per evidence class. Do not merge unlike classes into one blanket retention period.

| Evidence class | Purpose / basis approved | Retention duration or retirement trigger | Legal-hold treatment | Access owner | Deletion / compaction method | Approver and date |
|---|---|---|---|---|---|---|
| Signed erasure receipts | Pending | Pending | Pending | Pending | Signed checkpoint required before pruning | Pending |
| Subject-erasure tombstones | Pending | Pending; must cover all restore sources that could resurrect erased data | Pending | Pending | No expiry API until approved | Pending |
| Subject-reference keys and bindings | Pending | Pending | Pending | Pending | Controlled migration and proof of no remaining dependency | Pending |
| Content-encryption keys | Pending | Pending | Pending | Pending | Retire only after live data and every retained backup/WAL dependency are re-encrypted or expired | Pending |
| Recovery bundles and HMAC keys | Pending | Pending | Pending | Pending | Retire only after all restore dependencies and bundles expire | Pending |
| Database backups / WAL / PITR / replicas | Pending | Pending | Pending | Pending | Provider-specific verified destruction/expiry | Pending |
| Authentication/security audit logs | Pending | Pending | Pending | Pending | Separately governed audit retention workflow | Pending |

### Approval checklist

- [ ] Controller has documented the purpose and necessity of each retained evidence class.
- [ ] Qualified privacy/legal reviewer has reviewed applicable obligations, lawful basis, transparency and data-subject handling.
- [ ] Backup, WAL/PITR, replica and external restore horizons are known and consistent with tombstone/key retention.
- [ ] Receipt-chain proof and any future compaction design are independently verifiable.
- [ ] Key retirement dependencies and recovery-bundle key custody are documented.
- [ ] Legal-hold process and evidence of hold/release are defined.
- [ ] Operational owners and escalation contacts are assigned.
- [ ] The approved policy has an effective date, version, review date and change-control process.

## 6. Current engineering default and release impact

Until the above decisions are recorded:
- Do not add receipt or tombstone expiry jobs, TTL columns, purge commands or administrative unblock endpoints.
- Keep receipt-chain heads, subject-reference key bindings and the stable tombstone key intact.
- Keep recovery bundles and their independent HMAC keys protected for the full approved restore horizon.
- Keep application writes fenced during restore and do not restore traffic until every tenant's signed bundle replay and post-check succeeds.
- Do not claim physical erasure from backups, WAL/PITR, replicas or external processors based only on the application receipt.
- Keep PR #155 draft and unmerged. This memo does not supply controller approval or qualified legal sign-off.

**Decision:** Pending controller and qualified privacy/legal review. No retention period is selected by engineering.
