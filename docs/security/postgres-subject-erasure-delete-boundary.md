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

Use a database trigger that verifies a domain-separated, transaction-bound HMAC capability before allowing DELETE of any row with non-NULL `subject_ref`. This preserves the existing supported store behavior while closing the raw-SQL bypass.

1. Add a forward-only schema migration (next schema version; never edit released migrations).
2. Create a migration-owned, fixed-search-path `SECURITY DEFINER` trigger function. It reads the key only from `synapse_private.tenant_context_keys`, and calls the discovered/qualified `pgcrypto.hmac` function.
3. For a DELETE where `OLD.subject_ref IS NOT NULL`, the trigger reads transaction-local capability fields:
   - `app.subject_erasure_tenant`;
   - `app.subject_erasure_subject_refs` (canonical newline-delimited set);
   - `app.subject_erasure_signature`.
4. The signed message must use an unambiguous canonical encoding and bind:
   - a dedicated versioned purpose string (not the tenant-RLS message);
   - `current_database()`;
   - `session_user`;
   - `pg_backend_pid()`;
   - the current transaction ID;
   - tenant ID;
   - the complete, sorted, duplicate-free subject-reference set.
5. The trigger validates the signature, validates every reference's strict format, and requires both `OLD.tenant_id` to equal the signed tenant and `OLD.subject_ref` to be a member of the signed set. Invalid, absent, malformed, cross-tenant, stale, or forged capability fails closed with a generic database exception.
6. Add a companion BEFORE UPDATE guard that makes `subject_ref` and `tombstone_ref` immutable. Otherwise a runtime caller could set `subject_ref = NULL` and then delete the row, bypassing a DELETE-only guard. The trigger must be enabled ALWAYS and owned by the migration role.
7. The Python erasure service obtains backend PID and transaction ID inside its already-open transaction, constructs the exact canonical message, signs it using the existing configured key, and sets the three GUCs transaction-locally immediately before its existing subject-scoped DELETE. The trigger verifies the capability for each deleted row. No durable capability table or caller-writable receipt row is involved.
8. Keep the existing RLS boundary and privilege model. Direct runtime DELETE may remain granted for unattributed rows, but it must not be sufficient to delete an attributed row. Runtime must not gain access to the private schema/key, trigger-management privileges, or the migration role.
9. Update role provisioning and runtime startup verification to assert the trigger/function owner, SECURITY DEFINER, fixed search path, ALWAYS-enabled trigger, absence of PUBLIC execute where applicable, private-key unreadability, and expected effective privileges.
10. The trigger must not create receipts or tombstones. Those remain the responsibility of the existing atomic subject-erasure transaction; the database capability is only an authorization proof for its memory DELETE step.

The capability is short-lived and transaction-bound, not a persistent erasure receipt. Domain separation is mandatory so a tenant-context signature cannot be reused as an erasure capability. The capability's subject-reference set must be sorted and duplicate-free; each subject reference must match the strict versioned HMAC reference format and contain no newline.

## Required regression and adversarial tests

- Raw `DELETE FROM public.memories ...` as runtime role fails for a subject-attributed row without a capability.
- Raw SQL cannot bypass the guard by setting arbitrary/forged `app.*` GUC values.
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

## v18 strict-attribution database boundary

Migration v18 closes the remaining raw-SQL INSERT bypass when strict subject attribution is enabled. It persists the effective mode in `synapse_private.subject_attribution_policy`, owned by the configured migration role and unreadable by the runtime role. A separate `BEFORE INSERT` trigger is enabled ALWAYS, runs as the migration role with a fixed `pg_catalog` search path, and rejects rows missing either `subject_ref` or `tombstone_ref` when strict mode is active. A narrowly scoped SECURITY DEFINER read-only function lets runtime startup and the role-provisioning verifier compare the persisted policy with `SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION` without exposing the private table.

The migration takes an ACCESS EXCLUSIVE lock on `public.memories` while checking legacy rows and installing the policy/trigger, preventing a raw insert from racing the transition. If strict mode is requested and any existing row has a NULL or malformed subject/tombstone reference, the migration aborts. Operators must explicitly reconcile or erase those records before retrying; the migration never fabricates attribution or silently marks historical rows as covered. With strict mode disabled, compatibility behavior remains available and unattributed records remain outside the subject-erasure guarantee.

The v18 integration regression uses the real runtime role to attempt a raw SQL INSERT with both attribution columns NULL. Run it against a dedicated strict-mode PostgreSQL test database with `SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION=true`. Do not use a database containing production or irreplaceable data for this test.

The v18 policy is fixed when migration v18 is applied. Keep `SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION` identical in migration, runtime, and provisioning environments; changing only the environment variable causes runtime startup and provisioning verification to fail closed. Changing the persisted policy later requires a separately reviewed, maintenance-safe administrative migration; do not edit the private policy table manually.

The migration and runtime startup also compare the stored trigger function source with the canonical enforcement body; role provisioning independently checks the required policy lookup, strict-mode predicate, attribution-field checks, and fail-closed exception path. Metadata-only checks are insufficient because a trigger function can retain its owner, ACL, and fixed `search_path` while its body is weakened.
