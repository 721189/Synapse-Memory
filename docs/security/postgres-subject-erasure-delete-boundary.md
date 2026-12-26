# PostgreSQL subject-erasure database boundary

**Implementation status:** implemented in the current unmerged schema-v23 candidate.  
**Release status:** not independently reviewed; do not merge or release on the basis of author review and CI alone.

This document records the implemented database controls, their boundaries, and the evidence required for release. It supersedes the earlier implementation-design status.

## Security objective

A caller with only the configured PostgreSQL runtime credential must not hard-delete a subject-attributed memory outside the verified subject-erasure transaction, alter its subject/tombstone attribution, or rewrite retrieval evidence to conceal a surviving reference.

The database must verify the erasure capability using key material the runtime SQL role cannot read. Caller-set booleans, arbitrary custom GUCs, caller-writable receipt/tombstone rows, and Python-only checks are not authorization evidence.

## Implemented controls

### Schema v17 — transaction-bound subject attribution guard

Migration v17 installs `public.synapse_guard_subject_memory_attribution()` as a migration-owned `SECURITY DEFINER` trigger function with `search_path=pg_catalog`. The trigger is enabled ALWAYS on `public.memories` and has no PUBLIC execute grant.

The trigger has three responsibilities:

1. **Attributed INSERT:** when an insert carries subject/tombstone attribution, the trigger validates a domain-separated HMAC capability bound to database, authenticated login, backend PID, transaction ID, tenant, subject reference and tombstone reference. It takes the shared subject-inventory lock and the subject tombstone lock, then rejects re-ingestion if the matching tombstone exists.
2. **Attribution immutability:** updates that change `subject_ref` or `tombstone_ref` fail. This prevents clearing attribution before an otherwise ordinary DELETE.
3. **Attributed DELETE:** unattributed legacy rows can follow the ordinary deletion path. A row with subject attribution can be deleted only with a valid transaction-bound HMAC capability whose signed tenant matches `OLD.tenant_id` and whose canonical reference set contains `OLD.subject_ref`. Missing, malformed, replayed, forged or cross-tenant capabilities fail closed.

The HMAC key is read only by the migration-owned function from `synapse_private.tenant_context_keys`; the application runtime role cannot read the private schema/table or manage the trigger. The application erasure service signs the capability inside the already-open transaction and sets the corresponding transaction-local GUCs immediately before the subject-scoped DELETE.

### Schema v18 — optional strict-attribution INSERT policy

Migration v18 persists the effective `SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION` mode in a migration-owned private policy table. When strict mode is enabled, an ALWAYS-enabled migration-owned INSERT trigger rejects any memory without both `subject_ref` and `tombstone_ref`. The migration locks `public.memories` while validating historical rows and installing the trigger; malformed or unattributed legacy records cause the migration to abort rather than invent attribution.

The persisted mode is compared against the runtime and provisioning environment at startup. Changing only an environment variable fails closed. With strict mode disabled, compatibility remains available, but unattributed historical rows are outside the subject-level erasure guarantee.

### Schema v21 — memory lineage guard

Migration v21 prevents memory deletes or updates from leaving invalid/cross-subject lineage pointers. The application erasure service clears dangling/cross-subject pointers and references to the deletion set before hard deletion. SQLite and PostgreSQL both have regression coverage.

### Schema v22 — guarded trace-run deletion

Migration v22 installs `public.synapse_delete_agent_run(text,text)`, a migration-owned `SECURITY DEFINER` function with a fixed search path. It validates the signed tenant context and takes the tenant trace advisory lock inside the function. Direct runtime DELETE is revoked on `agent_runs` and `agent_run_events`; supported deletion uses the guarded function.

### Schema v23 — guarded trace-evidence erasure

Migration v23 installs `public.synapse_scrub_agent_run_evidence(text,text[],text[])`, a migration-owned `SECURITY DEFINER` function with a fixed search path. Its runtime entry point requires the configured runtime session role, a valid signed tenant context, and the same transaction-bound subject-erasure HMAC capability used by the v17 deletion trigger.

The function:

- validates canonical, duplicate-free subject references and caller memory-ID inventory;
- takes the exclusive subject-inventory advisory lock used by the insert barrier, then the tenant trace-writer lock;
- locks target memory rows and derives the authoritative deletion inventory inside PostgreSQL;
- locks trace rows and validates the JSON evidence shape, subject attribution, retained key versions, and lineage references;
- parses original `metadata_json` as PostgreSQL `json` before any `jsonb` conversion. A migration-owned, fixed-search-path, `SECURITY INVOKER` helper recursively rejects duplicate object keys so JSONB normalization cannot hide an earlier evidence value;
- rejects trace metadata larger than 256 KiB or more than 10,000 JSON nodes. These bounds apply before the initial parse and again during the persisted post-check; malformed, duplicate-key, oversized, or pathological metadata aborts the erasure transaction and yields a PARTIAL receipt rather than a false COMPLETED result;
- removes evidence for the signed subject set and references to the target memory IDs;
- re-reads persisted evidence in the same transaction and aborts unless its post-check finds zero remaining target hits.

The runtime role has SELECT/INSERT on `agent_run_events`, but no direct UPDATE, DELETE, TRUNCATE, REFERENCES or TRIGGER privilege. It may execute only the narrow v23 scrub function for evidence mutation. The duplicate-key helper is migration-owned, SECURITY INVOKER, fixed-search-path, and not executable by the runtime role or PUBLIC; it is callable by the scrubber under its migration-owner execution context. Startup and role-provisioning checks verify both functions' ownership/security attributes, scrubber runtime EXECUTE, helper non-executability, private-key isolation, bounded JSON validation, and the absence of direct runtime UPDATE.

### Transaction order

The supported service executes these steps in one transaction:

1. Acquire the receipt-chain, subject-inventory, subject-tombstone and trace-writer locks in the established order.
2. Validate retained subject-reference key versions and derive the complete subject-reference candidate set.
3. Select and lock matching memory rows.
4. Scrub trace evidence through the v23 guarded function (PostgreSQL) or the strict transaction-level implementation (SQLite).
5. Clear pre-existing dangling/cross-subject memory lineage and references to the deletion set.
6. Delete matching memories under the v17 signed database capability.
7. Verify zero remaining memory/trace references; write the tombstone and signed receipt; advance the receipt chain.
8. Commit the complete erasure operation or roll it back.

The trigger/function boundary does not itself create receipts or tombstones. Those remain the responsibility of the enclosing erasure transaction and its signed receipt-chain protocol.

## Adversarial regression evidence

Live PostgreSQL tests run with the provisioned least-privilege runtime role and include:

- `test_runtime_role_direct_delete_refuses_subject_attributed_memory`;
- `test_runtime_role_raw_sql_cannot_delete_subject_attributed_memory`;
- `test_runtime_role_cannot_strip_subject_attribution_before_delete`;
- `test_capability_for_one_subject_cannot_delete_another_subject`;
- `test_subject_erasure_capability_cannot_be_replayed_in_another_transaction`;
- `test_runtime_role_bulk_clear_refuses_subject_attributed_memory`;
- `test_runtime_role_erasure_blocks_reingestion_and_is_tenant_scoped`;
- `test_trace_append_waiting_behind_erasure_cannot_restore_stale_evidence`;
- `test_trace_append_committing_before_erasure_is_scrubbed_atomically`;
- `test_runtime_update_is_denied_but_signed_subject_erasure_succeeds`,
  `test_scrubber_rejects_forgery_wrong_tenant_and_unbound_memory_ids`,
  `test_scrubber_rejects_duplicate_raw_json_keys_before_jsonb_normalization`,
  `test_scrubber_bounds_raw_trace_metadata_size`, and
  `test_scrubber_is_idempotent_within_one_erasure_transaction` in
  `test_pgvector_v23_erasure_boundary.py`.

The current integration candidate's CI run also exercises the Python 3.10/3.11/3.12 suites, PostgreSQL integration, role provisioning/startup checks, backup/restore erasure recovery, fault injection, secret scan, wheel install and Docker validation. CI success is evidence for those tested paths; it is not a substitute for an independent security review.

## Rollout and compatibility constraints

- Apply schema migrations with the configured direct migration role; runtime startup must remain fail-closed if the required migration, function owner, search path, signature verifier, private key, RLS policy or privilege contract is absent.
- Re-run `scripts/provision_db_roles.py` after migrations to enforce the reduced runtime grants. Do not give the runtime role schema ownership, trigger-management rights, private-schema usage, or migration-role membership.
- Keep `SYNAPSE_TENANT_CONTEXT_HMAC_KEY` identical across migration and runtime environments. The database retains its verifier-side copy; restore the matching application secret before serving traffic.
- Keep `SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION` identical in migration, runtime and provisioning environments. Changing the persisted v18 policy requires a separately reviewed administrative migration.
- SQLite remains supported with transaction-level application guards; the PostgreSQL-specific triggers, RLS and role privileges do not apply to SQLite.
- This boundary does not constrain a compromised database superuser/migration role or a compromised application process that can access the HMAC secret. It also does not claim physical erasure from WAL/PITR archives, replicas, external backups, application logs, or external processors; see `docs/backup-recovery.md` and `docs/DPDP_ERASURE_COVERAGE.md`.

## Remaining release gates

- Complete any remaining CI jobs on the exact release-candidate head and fix all failures.
- The author-maintained admin/maintenance source review is recorded in
  `docs/security-review.md`; the independent reviewer must challenge the
  bootstrap, emergency-key, lifecycle, retention, cleanup and provisioning paths.
- Obtain an independent security review from a reviewer who did not author these controls, including database migration rollout/recovery, trigger/function bodies, runtime roles, tenant RLS, lifecycle operations and DPDP erasure.
- Keep PR #153 draft and unmerged until the independent review findings are resolved and explicit maintainer approval is given.
