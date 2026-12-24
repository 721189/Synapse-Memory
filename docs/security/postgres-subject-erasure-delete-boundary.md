# PostgreSQL subject-erasure deletion boundary

**Status:** design decision for implementation; not an implemented control.  
**Finding:** the runtime role currently has direct `DELETE` on `public.memories`. PR #144 adds application-layer guards, but raw SQL using the runtime credential can bypass them. This finding remains open until the database privilege and integration-test acceptance criteria below are met.

## Security objective

A credential limited to the configured PostgreSQL runtime role must not be able to hard-delete subject-attributed rows through arbitrary SQL. The supported subject-erasure workflow must still delete the requested rows inside the same transaction that scrubs trace evidence, verifies the result, writes the tombstone, and persists the signed receipt.

The database boundary must not trust a caller-set custom GUC, a caller-writable receipt/tombstone row, a caller-supplied boolean, or a Python-only guard.

## Existing controls to reuse

The current schema already provisions:

- `synapse_private.tenant_context_keys`, owned by the migration role and unreadable by the runtime role;
- `public.synapse_tenant_context_valid(text)`, a fixed-search-path `SECURITY DEFINER` verifier;
- `pgcrypto.hmac` in the extension's discovered schema;
- a configured `SYNAPSE_TENANT_CONTEXT_HMAC_KEY` shared by the application and migration process;
- a separate non-superuser migration role and runtime role;
- signed tenant RLS context bound to the authenticated session, backend PID, transaction ID, database, and tenant.

Do not introduce a second secret or assume `pgcrypto` lives in `public`. The migration must discover and safely qualify the extension schema, as the existing signed-tenant migration does.

## Selected implementation shape

Use a narrowly scoped, migration-owned PostgreSQL function as the only runtime-authorized subject-memory deletion path:

1. Add a forward-only schema migration (next schema version; never edit released migrations).
2. Create a `SECURITY DEFINER` function such as `public.erase_subject_memories(text, text[], text)`. It must have a fixed `search_path = pg_catalog`, be owned by the configured migration role, have EXECUTE revoked from PUBLIC, and be executable by the configured runtime role only.
3. The function reads the HMAC key from `synapse_private.tenant_context_keys` and verifies a domain-separated capability signature using the discovered `pgcrypto.hmac` function. The signed message must bind, in an unambiguous canonical encoding:
   - a dedicated versioned purpose string (not the tenant-RLS message);
   - `current_database()`;
   - `session_user`;
   - `pg_backend_pid()`;
   - the current transaction ID;
   - the tenant ID;
   - the complete, sorted, duplicate-free subject-reference set.
4. Reject missing/invalid transaction IDs, malformed or empty reference arrays, duplicate references, malformed signatures, wrong caller role, and signature mismatches with a generic database error. Do not expose key material or signature input in errors.
5. The function performs the scoped DELETE itself and returns only the affected-row count. The runtime role receives no direct DELETE privilege on `public.memories`. It retains the SELECT/INSERT/UPDATE privileges needed by the ordinary store.
6. The Python erasure service obtains backend PID and transaction ID inside its already-open transaction, constructs the exact canonical capability message, signs it using the existing configured key, and calls the function where it currently issues the subject-scoped DELETE. The call remains inside the same transaction; trace scrub, independent post-check, receipt, tombstone, and commit/rollback order must remain unchanged.
7. Ordinary non-subject deletion remains available only for unattributed rows. Because runtime no longer has direct DELETE, decide and implement its narrowly scoped path as part of the same change (e.g. a separate SECURITY DEFINER function that rejects any row with non-NULL `subject_ref`). Do not silently break ordinary deletion APIs or give them a broad deletion capability.
8. Update role provisioning and runtime startup verification to assert that effective runtime DELETE privilege is absent, the erasure function has the expected owner/security/search-path/EXECUTE grants, PUBLIC cannot execute it, and the private key remains unreadable.
9. Add live PostgreSQL tests authenticated as the actual runtime role for both adversarial and authorized paths.

The HMAC is a short-lived, transaction-bound authorization proof, not a persistent erasure receipt. The durable receipt remains the existing signed, append-only receipt ledger. Domain separation is mandatory so a tenant-context signature cannot be reused as an erasure capability.

## Required regression and adversarial tests

- Raw `DELETE FROM public.memories ...` as runtime role fails at the PostgreSQL privilege boundary, for both attributed and unattributed rows.
- Raw `DELETE` cannot be enabled by setting arbitrary `app.*` GUC values, inserting forged receipt/tombstone records, or calling the erasure function with a fabricated signature.
- A valid capability works only for the exact tenant, subject-reference set, database, runtime login, backend PID, and transaction ID it was issued for.
- Replaying a capability in another transaction or backend fails.
- A capability for one subject cannot delete another subject's rows; duplicate, reordered, empty, and malformed input behavior is explicitly tested.
- The authorized erasure function deletes only matching tenant + subject-reference rows and returns an accurate count.
- The existing erasure transaction still rolls back memory deletion if trace scrubbing, post-check, receipt insertion, or tombstone insertion fails.
- A successful erasure still atomically deletes memories, scrubs trace evidence, verifies zero remaining references, inserts the tombstone and signed receipt, and advances the receipt chain.
- Ordinary unattributed single-row and bulk deletion continue to work through a separately constrained database path.
- Provisioning is idempotent and fails closed if any unexpected grant, ownership, function attribute, extension, key mismatch, or PUBLIC execution privilege is detected.

## Rollout and compatibility constraints

- Migration and role-provisioning changes must be ordered so the function exists and is verified before direct runtime DELETE is revoked.
- The deployment runbook must describe the required migration, role-provisioning rerun, runtime restart, rollback considerations, and minimum supported PostgreSQL/pgcrypto behavior.
- Existing installations must not be left in a half-migrated state where the erasure service is unable to delete but the runtime role has already lost its authorized path.
- SQLite behavior is unchanged by this PostgreSQL-specific privilege boundary; its transaction-level application guards remain covered separately.
- The migration role and database owner are trusted control-plane principals. This change specifically closes the raw-SQL bypass available to the application runtime credential; it does not claim to constrain a compromised database administrator.

## Release gate

This design document does not close the finding. Closure requires implementation, source review, live PostgreSQL tests using the provisioned runtime role, migration/provisioning verification, failure-injection coverage for transaction atomicity, and an independent security review. Do not merge or release on the basis of unit tests or a successful migration alone.
