# PostgreSQL subject-erasure deletion boundary

**Status:** design decision for implementation; not an implemented control.  
**Finding:** PR #144 protects supported application paths, but the runtime role can still issue raw SQL DELETE against `public.memories`. The database must enforce the subject-erasure invariant independently of the Python storage layer.

## Security objective

A caller with only the configured PostgreSQL runtime credential must not hard-delete a subject-attributed memory outside the verified subject-erasure transaction. The supported erasure workflow must continue to delete matching memories inside the same transaction that scrubs trace evidence, verifies the result, writes the tombstone, and persists the signed receipt.

The database boundary must not trust a caller-set boolean/custom GUC, caller-writable receipt/tombstone rows, or a Python-only guard. Custom GUCs may carry a capability, but the database must cryptographically verify it using a key the runtime SQL role cannot read.

## Existing controls to reuse

The current schema already provisions:

- `synapse_private.tenant_context_keys`, owned by the migration role and unreadable by the runtime role;
- `public.synapse_tenant_context_valid(text)`, a fixed-search-path `SECURITY DEFINER` verifier;
- `pgcrypto.hmac` in the extension's discovered schema;
- `SYNAPSE_TENANT_CONTEXT_HMAC_KEY`, shared by the application and migration process;
- a separate non-superuser migration role and runtime role;
- signed tenant RLS context bound to authenticated login, backend PID, transaction ID, database, and tenant.

Do not introduce a second secret or assume `pgcrypto` lives in `public`. The migration must discover and safely qualify the extension schema, as the existing signed-tenant migration does.

## Selected implementation shape

Use a database trigger that requires domain-separated, transaction-bound HMAC capabilities for attributed INSERT and DELETE, and makes attribution immutable on UPDATE. Treat either non-NULL `subject_ref` or `tombstone_ref` as attributed; malformed half-attributed rows must fail closed. For attributed INSERT, the trigger must also acquire the same tenant-inventory and tombstone advisory locks as the application/erasure workflow and check the append-only tombstone ledger before accepting the row. This prevents raw SQL from bypassing the erasure race barrier or re-ingesting a tombstoned subject pair.

1. Add a forward-only schema migration (next schema version; never edit released migrations).
2. Create a migration-owned, fixed-search-path `SECURITY DEFINER` trigger function. It reads the key only from `synapse_private.tenant_context_keys`, and calls the discovered/qualified `pgcrypto.hmac` function.
3. On INSERT, require `subject_ref` and `tombstone_ref` to be either both NULL or both present with their strict versioned formats. For attributed inserts, verify transaction-local capability fields:
   - `app.subject_attribution_tenant`;
   - `app.subject_attribution_subject_ref`;
   - `app.subject_attribution_tombstone_ref`;
   - `app.subject_attribution_signature`.
   Then acquire the tenant-inventory shared advisory lock followed by the tombstone exclusive advisory lock, using exactly the lock keys already used by the application and erasure service, and reject a matching row in `public.subject_erasure_tombstones`. On UPDATE, reject any change to either attribution field. On DELETE, allow an ordinary row only when both fields are NULL; reject malformed partial attribution, and for a fully attributed row read transaction-local capability fields:
   - `app.subject_erasure_tenant`;
   - `app.subject_erasure_subject_refs` (canonical newline-delimited set);
   - `app.subject_erasure_signature`.
4. Each signed message must encode every UTF-8 field as `<byte-length>:<field>` with no ambiguous separators. Use separate versioned purpose strings for INSERT and DELETE. Both capabilities bind `current_database()`, `session_user`, `pg_backend_pid()`, the current transaction ID, and tenant ID. The INSERT capability additionally binds the exact subject-reference and tombstone-reference pair; the DELETE capability binds the complete, sorted, duplicate-free subject-reference set, newline-delimited with no embedded newlines.
5. The trigger validates the signature, validates every reference's strict format, and requires both `OLD.tenant_id` to equal the signed tenant and `OLD.subject_ref` to be a member of the signed set. Invalid, absent, malformed, cross-tenant, stale, or forged capability fails closed with a generic database exception.
6. Implement the guard as a BEFORE INSERT OR UPDATE OF `subject_ref`, `tombstone_ref` OR DELETE trigger. INSERT validation prevents raw SQL from creating half-attributed rows; UPDATE immutability prevents clearing or changing attribution before deletion. Enable the trigger ALWAYS and keep it owned by the migration role.
7. The PostgreSQL memory writer obtains backend PID and transaction ID inside its already-open transaction, signs the exact tenant/subject/tombstone tuple using the existing configured key, and sets the four INSERT GUCs transaction-locally immediately before its INSERT. The erasure service similarly signs its canonical subject-reference set and sets the three DELETE GUCs immediately before its existing subject-scoped DELETE. The trigger verifies each capability. No durable capability table or caller-writable receipt row is involved.
8. Keep the existing RLS boundary and privilege model. Direct runtime DELETE may remain granted for unattributed rows, but it must not be sufficient to delete an attributed row. Runtime must not gain access to the private schema/key, trigger-management privileges, or the migration role.
9. Update role provisioning and runtime startup verification to assert the trigger/function owner, SECURITY DEFINER, fixed search path, ALWAYS-enabled trigger, absence of PUBLIC execute where applicable, private-key unreadability, and expected effective privileges.
10. The trigger must not create receipts or tombstones. Those remain the responsibility of the existing atomic subject-erasure transaction; the database capability is only an authorization proof for its memory DELETE step.

The capability is short-lived and transaction-bound, not a persistent erasure receipt. Domain separation is mandatory so a tenant-context signature cannot be reused as an erasure capability. The capability's subject-reference set must be sorted and duplicate-free; each subject reference must match the strict versioned HMAC reference format and contain no newline.

## Required regression and adversarial tests

- Raw INSERT as runtime role cannot create a half-attributed row, malformed reference, or complete attributed pair without a valid INSERT capability.
- Attributed INSERT takes the same tenant-inventory and tombstone locks as erasure and fails if its tombstone already exists.
- A raw SQL attributed INSERT racing an erasure either commits before the erasure inventory scan or waits and is rejected after the tombstone commits.
- Raw `DELETE FROM public.memories ...` as runtime role fails for a subject-attributed row without a capability.
- Raw SQL cannot bypass the INSERT or DELETE guards by setting arbitrary/forged `app.*` GUC values.
- Raw SQL cannot bypass the guard by updating `subject_ref` or `tombstone_ref` to NULL or another value before deleting.
- A valid capability works only for the exact tenant, subject-reference set, database, authenticated login, backend PID, and transaction ID for which it was issued.
- Replaying a capability in another transaction or backend fails.
- A capability for one subject cannot delete another subject's rows; duplicate, reordered, empty, malformed, and newline-containing inputs are explicitly tested.
- The authorized erasure service deletes only matching tenant + subject-reference rows and reports an accurate count.
- The existing erasure transaction still rolls back memory deletion if trace scrubbing, post-check, receipt insertion, or tombstone insertion fails.
- A successful erasure still atomically deletes memories, scrubs trace evidence, verifies zero remaining references, inserts the tombstone and signed receipt, and advances the receipt chain.
- Ordinary unattributed single-row and bulk deletion continue to work.
- Provisioning is idempotent and fails closed if the trigger/function owner, security attributes, trigger enablement, extension, key, or effective privileges are unexpected.

## Rollout and compatibility constraints

- The migration and role-provisioning changes must be ordered so the trigger exists and is verified before the new runtime is declared protected.
- Existing installations must not be left in a half-migrated state. The migration must be transactional and fail closed if the private key or pgcrypto dependency is unavailable.
- The deployment runbook must describe the required migration, role-provisioning rerun, runtime restart, rollback considerations, and minimum supported PostgreSQL/pgcrypto behavior.
- SQLite behavior is unchanged by this PostgreSQL-specific database trigger; its transaction-level application guards remain covered separately.
- The migration role and database owner are trusted control-plane principals. This control closes the raw-SQL bypass available to the application runtime credential; it does not claim to constrain a compromised database administrator or compromised application process holding the HMAC secret.

## Release gate

This design document does not close the finding. Closure requires implementation, source review, live PostgreSQL tests using the provisioned runtime role, migration/provisioning verification, failure-injection coverage for transaction atomicity, and an independent security review. Do not merge or release on the basis of unit tests or a successful migration alone.

## Implementation tracking

The database-boundary design in this document is implemented by the migration-owned PostgreSQL guard in draft PR [#146](https://github.com/721189/Synapse-Memory/pull/146). The follow-on strict-attribution boundary is tracked in draft PR [#147](https://github.com/721189/Synapse-Memory/pull/147). This design document is not itself evidence of release readiness: implementation CI, runtime-role PostgreSQL adversarial tests, and independent security review remain required before release.
