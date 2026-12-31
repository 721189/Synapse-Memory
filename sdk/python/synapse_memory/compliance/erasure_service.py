"""Atomic subject erasure, trace-evidence scrubbing, and signed receipt ledger."""
from __future__ import annotations

import hmac
import json
import uuid
from datetime import datetime, timezone

from typing import Any, Dict, List, Optional, Tuple

from synapse_memory.compliance.erasure_receipt import (
    ErasureReceiptSigner,
    ReceiptVerificationError,
    build_receipt_payload,
    canonicalize_receipt_payload,
    verify_signed_receipt,
    subject_reference_set_sha256,
)
from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring


class ErasureOperationError(RuntimeError):
    """Controlled erasure failure; messages never include subject identifiers."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class SubjectErasureService:
    """Execute subject deletion and append its receipt in one DB transaction.

    SQLite uses BEGIN IMMEDIATE; PostgreSQL locks the tenant's receipt-chain head
    row. Memory deletion, retrieval-evidence scrubbing, post-checks, receipt
    insertion, and chain-head advancement commit or roll back together.
    """

    def __init__(self, store: Any, keyring: SubjectReferenceKeyring, signer: ErasureReceiptSigner):
        if not isinstance(keyring, SubjectReferenceKeyring):
            raise TypeError("keyring must be a SubjectReferenceKeyring")
        if not isinstance(signer, ErasureReceiptSigner):
            raise TypeError("signer must be an ErasureReceiptSigner")
        self.store = store
        self.keyring = keyring
        self.signer = signer
        self.is_postgres = callable(getattr(store, "_set_tenant_context", None))

    def erase_subject(self, tenant_id: str, subject_id: str) -> Dict[str, Any]:
        """Erase one subject and return a signed COMPLETED or PARTIAL receipt."""
        if not isinstance(tenant_id, str) or not tenant_id:
            raise ValueError("tenant_id must be a non-empty string")
        # Verify stable tenant and subject-key bindings before deriving
        # candidates. A reused version label with different bytes must never
        # degrade into a zero-hit COMPLETED receipt.
        self.verify_tombstone_key_continuity(tenant_id)
        refs = self.keyring.derive_candidates(tenant_id, subject_id)
        tombstone_ref = self.keyring.derive_tombstone_ref(tenant_id, subject_id)
        requested_at = datetime.now(timezone.utc)
        # Use one receipt identifier across the transaction and recovery path.
        # If COMMIT succeeds server-side but its acknowledgement is lost, the
        # follow-up transaction can find and verify the already committed receipt
        # instead of appending a contradictory PARTIAL receipt.
        receipt_id = "ers_" + uuid.uuid4().hex
        try:
            receipt = self._execute_transaction(
                tenant_id, refs, tombstone_ref, requested_at, receipt_id
            )
            return {
                "status": receipt["payload"]["status"],
                "receipt": receipt,
                "receipt_hash": receipt["payload_sha256"],
            }
        except Exception as exc:
            if isinstance(exc, ErasureOperationError) and exc.code in {
                "tombstone_key_mismatch", "subject_reference_key_mismatch"
            }:
                # Do not sign a receipt under a key configuration that failed
                # its persisted continuity check.
                raise
            if isinstance(exc, ErasureOperationError):
                code = exc.code
            elif isinstance(exc, ReceiptVerificationError):
                code = "verification_failed"
            else:
                code = "operation_failed"
            try:
                receipt = self._record_partial_receipt(
                    tenant_id, refs[0], requested_at, code, receipt_id
                )
            except Exception:
                raise ErasureOperationError("receipt_persistence_failed") from None
            return {
                "status": receipt["payload"]["status"],
                "receipt": receipt,
                "receipt_hash": receipt["payload_sha256"],
            }

    def _open(self, tenant_id: str) -> Tuple[Any, Any]:
        if self.is_postgres and not getattr(self.store, "is_connected", False):
            raise ErasureOperationError("storage_unavailable")
        conn = self.store._get_connection()
        cur = None
        try:
            cur = conn.cursor()
            if self.is_postgres:
                self.store._set_tenant_context(cur, tenant_id)
            else:
                conn.execute("BEGIN IMMEDIATE;")
            return conn, cur
        except Exception:
            try:
                if cur is not None:
                    cur.close()
            except Exception:
                pass
            if self.is_postgres:
                self.store._return_connection(conn)
            elif getattr(self.store, "db_path", None) != ":memory:":
                try:
                    conn.close()
                except Exception:
                    pass
            raise

    def _release(self, conn: Any, cur: Any) -> None:
        try:
            if cur is not None:
                cur.close()
        except Exception:
            pass
        if self.is_postgres:
            self.store._return_connection(conn)
        elif getattr(self.store, "db_path", None) != ":memory:":
            try:
                conn.close()
            except Exception:
                pass

    def _placeholder(self) -> str:
        return "%s" if self.is_postgres else "?"

    def _lock_chain_head(self, cur: Any, tenant_id: str) -> Optional[str]:
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        expected_tenant_ref = self.keyring.derive_tenant_ref(tenant_id)
        if self.is_postgres:
            # Serialize all receipt-chain writers for this tenant without
            # requiring SELECT FOR UPDATE / UPDATE privileges on the
            # append-only receipt-head table. The v11 SECURITY DEFINER trigger
            # performs the actual head advance after the receipt INSERT.
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"synapse-memory:receipt-chain:{tenant_id}",),
            )
        # Do not recreate a missing chain head over existing erasure history:
        # that would silently bind old tombstones to whichever key happens to
        # be configured now.
        if self.is_postgres:
            cur.execute(
                "SELECT tenant_ref FROM erasure_receipt_heads WHERE tenant_id = %s",
                (tenant_id,),
            )
        else:
            cur.execute(
                "SELECT tenant_ref FROM erasure_receipt_heads WHERE tenant_id = ?",
                (tenant_id,),
            )
        existing_head = cur.fetchone()
        if existing_head is None:
            cur.execute(
                f"SELECT 1 FROM subject_erasure_tombstones WHERE tenant_id = {self._placeholder()} LIMIT 1",
                (tenant_id,),
            )
            has_tombstones = cur.fetchone() is not None
            cur.execute(
                f"SELECT 1 FROM erasure_receipts WHERE tenant_id = {self._placeholder()} LIMIT 1",
                (tenant_id,),
            )
            has_receipts = cur.fetchone() is not None
            if has_tombstones or has_receipts:
                raise ErasureOperationError("tombstone_key_mismatch")
            if self.is_postgres:
                cur.execute(
                    "INSERT INTO erasure_receipt_heads "
                    "(tenant_id, last_receipt_hash, updated_at, tenant_ref) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (tenant_id) DO NOTHING",
                    (tenant_id, None, now, expected_tenant_ref),
                )
            else:
                cur.execute(
                    "INSERT OR IGNORE INTO erasure_receipt_heads "
                    "(tenant_id, last_receipt_hash, updated_at, tenant_ref) VALUES (?, ?, ?, ?)",
                    (tenant_id, None, now, expected_tenant_ref),
                )
        if self.is_postgres:
            cur.execute(
                "SELECT last_receipt_hash, tenant_ref FROM erasure_receipt_heads "
                "WHERE tenant_id = %s",
                (tenant_id,),
            )
        else:
            cur.execute(
                "SELECT last_receipt_hash, tenant_ref FROM erasure_receipt_heads WHERE tenant_id = ?",
                (tenant_id,),
            )
        row = cur.fetchone()
        if row is None:
            raise ErasureOperationError("storage_unavailable")
        previous = self._row_value(row, 0, "last_receipt_hash")
        stored_tenant_ref = self._row_value(row, 1, "tenant_ref")
        if (
            not isinstance(stored_tenant_ref, str)
            or not hmac.compare_digest(stored_tenant_ref, expected_tenant_ref)
        ):
            raise ErasureOperationError("tombstone_key_mismatch")
        return str(previous) if previous is not None else None

    def verify_tombstone_key_continuity(self, tenant_id: str) -> None:
        """Bind a tenant on first attributed use and reject later stable-key changes."""
        conn = cur = None
        try:
            conn, cur = self._open(tenant_id)
            p = "%s" if self.is_postgres else "?"
            expected = self.keyring.derive_tenant_ref(tenant_id)
            if self.is_postgres:
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"synapse-memory:receipt-chain:{tenant_id}",),
                )
            cur.execute(
                f"SELECT tenant_ref FROM erasure_receipt_heads WHERE tenant_id = {p}",
                (tenant_id,),
            )
            head = cur.fetchone()
            if head is None:
                # A receipt/tombstone without a head indicates legacy or
                # manually modified history. Never initialize a new binding
                # over that state, because it could conceal a lost key.
                cur.execute(
                    f"SELECT 1 FROM subject_erasure_tombstones WHERE tenant_id = {p} LIMIT 1",
                    (tenant_id,),
                )
                has_tombstones = cur.fetchone() is not None
                cur.execute(
                    f"SELECT 1 FROM erasure_receipts WHERE tenant_id = {p} LIMIT 1",
                    (tenant_id,),
                )
                has_receipts = cur.fetchone() is not None
                if has_tombstones or has_receipts:
                    raise ErasureOperationError("tombstone_key_mismatch")
                now = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
                if self.is_postgres:
                    cur.execute(
                        "INSERT INTO erasure_receipt_heads "
                        "(tenant_id, last_receipt_hash, updated_at, tenant_ref) "
                        "VALUES (%s, %s, %s, %s) ON CONFLICT (tenant_id) DO NOTHING",
                        (tenant_id, None, now, expected),
                    )
                    cur.execute(
                        "SELECT tenant_ref FROM erasure_receipt_heads WHERE tenant_id = %s",
                        (tenant_id,),
                    )
                else:
                    cur.execute(
                        "INSERT OR IGNORE INTO erasure_receipt_heads "
                        "(tenant_id, last_receipt_hash, updated_at, tenant_ref) VALUES (?, ?, ?, ?)",
                        (tenant_id, None, now, expected),
                    )
                    cur.execute(
                        "SELECT tenant_ref FROM erasure_receipt_heads WHERE tenant_id = ?",
                        (tenant_id,),
                    )
                head = cur.fetchone()
            stored = self._row_value(head, 0, "tenant_ref") if head is not None else None
            if (
                not isinstance(stored, str)
                or not hmac.compare_digest(stored, expected)
            ):
                raise ErasureOperationError("tombstone_key_mismatch")

            # Bind every configured subject-reference key version to its
            # actual bytes. Version labels are immutable per tenant; rotation
            # adds a new label and retains old labels until their data is gone.
            cur.execute(
                f"SELECT key_version, key_fingerprint FROM subject_ref_key_bindings "
                f"WHERE tenant_id = {p}",
                (tenant_id,),
            )
            existing_bindings = {
                str(self._row_value(row, 0, "key_version")):
                str(self._row_value(row, 1, "key_fingerprint"))
                for row in cur.fetchall()
            }
            now = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
            for version in self.keyring.key_versions:
                expected_fingerprint = self.keyring.derive_key_fingerprint(tenant_id, version)
                existing_fingerprint = existing_bindings.get(version)
                if existing_fingerprint is not None:
                    if not hmac.compare_digest(existing_fingerprint, expected_fingerprint):
                        raise ErasureOperationError("subject_reference_key_mismatch")
                    continue

                if self.is_postgres:
                    cur.execute(
                        "INSERT INTO subject_ref_key_bindings "
                        "(tenant_id, key_version, key_fingerprint, created_at) "
                        "VALUES (%s, %s, %s, %s) ON CONFLICT (tenant_id, key_version) DO NOTHING",
                        (tenant_id, version, expected_fingerprint, now),
                    )
                    cur.execute(
                        "SELECT key_fingerprint FROM subject_ref_key_bindings "
                        "WHERE tenant_id = %s AND key_version = %s",
                        (tenant_id, version),
                    )
                else:
                    cur.execute(
                        "INSERT OR IGNORE INTO subject_ref_key_bindings "
                        "(tenant_id, key_version, key_fingerprint, created_at) "
                        "VALUES (?, ?, ?, ?)",
                        (tenant_id, version, expected_fingerprint, now),
                    )
                    cur.execute(
                        "SELECT key_fingerprint FROM subject_ref_key_bindings "
                        "WHERE tenant_id = ? AND key_version = ?",
                        (tenant_id, version),
                    )
                inserted_or_existing = cur.fetchone()
                persisted_fingerprint = (
                    self._row_value(inserted_or_existing, 0, "key_fingerprint")
                    if inserted_or_existing is not None else None
                )
                if (
                    not isinstance(persisted_fingerprint, str)
                    or not hmac.compare_digest(persisted_fingerprint, expected_fingerprint)
                ):
                    raise ErasureOperationError("subject_reference_key_mismatch")
            conn.commit()
        except ErasureOperationError:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        except Exception:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise ErasureOperationError("storage_unavailable") from None
        finally:
            if conn is not None:
                self._release(conn, cur)

    def _append_receipt(self, cur: Any, tenant_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        p = self._placeholder()
        receipt = self.signer.sign(payload)
        canonical = canonicalize_receipt_payload(payload).decode("utf-8")
        cur.execute(
            f"INSERT INTO erasure_receipts "
            f"(tenant_id, receipt_id, payload_json, payload_sha256, signing_key_id, signature, created_at) "
            f"VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p})",
            (
                tenant_id,
                payload["receipt_id"],
                canonical,
                receipt["payload_sha256"],
                receipt["signing_key_id"],
                receipt["signature"],
                payload["completed_at"],
            ),
        )
        # Migration v11 advances the chain head from an owner-controlled
        # AFTER INSERT trigger. The runtime role therefore needs no UPDATE
        # privilege on erasure_receipt_heads.
        cur.execute(
            f"SELECT last_receipt_hash FROM erasure_receipt_heads WHERE tenant_id = {p}",
            (tenant_id,),
        )
        head_row = cur.fetchone()
        head_hash = (
            self._row_value(head_row, 0, "last_receipt_hash")
            if head_row is not None else None
        )
        if head_hash != receipt["payload_sha256"]:
            raise ErasureOperationError("receipt_persistence_failed")
        return receipt

    @staticmethod
    def _row_value(row: Any, index: int, name: str) -> Any:
        return row[name] if hasattr(row, "keys") else row[index]

    def _validate_subject_key_inventory(self, cur: Any, tenant_id: str) -> None:
        """Fail closed if persisted subject refs need a key version we no longer retain.

        The inventory is tenant-scoped and runs inside the same transaction as
        deletion. An unknown version anywhere in this tenant means we cannot
        prove that the requested subject is fully discoverable, so no erasure
        may be reported as COMPLETED until the key inventory is repaired.
        """
        p = self._placeholder()
        cur.execute(
            f"SELECT DISTINCT subject_ref FROM memories "
            f"WHERE tenant_id = {p} AND subject_ref IS NOT NULL",
            (tenant_id,),
        )
        known_versions = set(self.keyring.key_versions)
        for row in cur.fetchall():
            reference = self._row_value(row, 0, "subject_ref")
            if not SubjectReferenceKeyring.is_reference(reference):
                raise ErasureOperationError("subject_reference_key_version_missing")
            version = reference.partition(":")[0]
            if version not in known_versions:
                raise ErasureOperationError("subject_reference_key_version_missing")

    def _scrub_trace_evidence(
        self, cur: Any, tenant_id: str, memory_ids: List[str],
        subject_refs: Tuple[str, ...],
    ) -> Dict[str, int]:
        if self.is_postgres:
            # PostgreSQL v23 deliberately denies runtime UPDATE on trace events.
            # The migration-owned SECURITY DEFINER function verifies the same
            # transaction-bound HMAC capability used by the memory DELETE trigger,
            # derives the live target inventory itself, and commits its scrub in
            # this caller-owned transaction.
            cur.execute(
                "SELECT attempted_events, updated_events, evidence_removed, "
                "lineage_references_removed, remaining_hits "
                "FROM public.synapse_scrub_agent_run_evidence(%s, %s, %s)",
                (
                    tenant_id,
                    list(sorted(set(subject_refs))),
                    memory_ids,
                ),
            )
            row = cur.fetchone()
            if row is None:
                raise ErasureOperationError("verification_failed")
            values = (
                {key: row[key] for key in row.keys()}
                if hasattr(row, "keys")
                else dict(zip(
                    (
                        "attempted_events", "updated_events", "evidence_removed",
                        "lineage_references_removed", "remaining_hits",
                    ),
                    row,
                ))
            )
            result = {key: int(value) for key, value in values.items()}
            if result["remaining_hits"] != 0:
                raise ErasureOperationError("verification_failed")
            return result

        # SQLite performs the same strict parsing, scrubbing, and post-check
        # within BEGIN IMMEDIATE; it does not use PostgreSQL privilege functions.
        # Subject references are persisted in new trace evidence so cleanup still
        # works after the corresponding memory row has already been hard-deleted.
        p = self._placeholder()
        query = (
            f"SELECT run_id, sequence_number, metadata_json FROM agent_run_events "
            f"WHERE tenant_id = {p} ORDER BY run_id, sequence_number"
        )
        if self.is_postgres:
            query += " FOR UPDATE"
        cur.execute(query, (tenant_id,))
        rows = cur.fetchall()
        deleted_ids = set(memory_ids)
        deleted_subject_refs = set(subject_refs)

        # Legacy trace evidence written before subject_ref attribution may still
        # be resolved through its live memory row. If that row is already gone,
        # its owner is unknowable: fail closed rather than issue a false COMPLETE.
        legacy_memory_refs = set()
        for row in rows:
            raw = self._row_value(row, 2, "metadata_json") or "{}"
            try:
                metadata = json.loads(raw)
            except (TypeError, ValueError):
                raise ErasureOperationError("trace_metadata_invalid") from None
            if not isinstance(metadata, dict):
                raise ErasureOperationError("trace_metadata_invalid")
            evidence = metadata.get("memory_evidence", [])
            if not isinstance(evidence, list):
                raise ErasureOperationError("trace_metadata_invalid")
            for item in evidence:
                if not isinstance(item, dict):
                    raise ErasureOperationError("trace_metadata_invalid")
                persisted_subject_ref = item.get("subject_ref")
                if persisted_subject_ref is not None:
                    if (
                        not SubjectReferenceKeyring.is_reference(persisted_subject_ref)
                        or persisted_subject_ref.partition(":")[0] not in self.keyring.key_versions
                    ):
                        raise ErasureOperationError("subject_reference_key_version_missing")
                    continue
                for key in ("memory_id", "supersedes", "superseded_by"):
                    value = item.get(key)
                    if isinstance(value, str) and value not in deleted_ids:
                        legacy_memory_refs.add(value)

        existing_legacy_refs: set[str] = set()
        legacy_refs = sorted(legacy_memory_refs)
        for offset in range(0, len(legacy_refs), 500):
            batch = legacy_refs[offset:offset + 500]
            marks = ", ".join(p for _ in batch)
            cur.execute(
                f"SELECT id FROM memories WHERE tenant_id = {p} AND id IN ({marks})",
                (tenant_id, *batch),
            )
            existing_legacy_refs.update(
                str(self._row_value(row, 0, "id")) for row in cur.fetchall()
            )
        if legacy_memory_refs - existing_legacy_refs:
            raise ErasureOperationError("trace_attribution_unverifiable")

        updated_events = 0
        evidence_removed = 0
        lineage_references_removed = 0
        for row in rows:
            run_id = self._row_value(row, 0, "run_id")
            sequence = self._row_value(row, 1, "sequence_number")
            raw = self._row_value(row, 2, "metadata_json") or "{}"
            try:
                metadata = json.loads(raw)
            except (TypeError, ValueError):
                raise ErasureOperationError("trace_metadata_invalid") from None
            if not isinstance(metadata, dict):
                raise ErasureOperationError("trace_metadata_invalid")
            evidence = metadata.get("memory_evidence", [])
            if not isinstance(evidence, list):
                raise ErasureOperationError("trace_metadata_invalid")
            retained = []
            removed = 0
            lineage_removed = 0
            for item in evidence:
                if not isinstance(item, dict):
                    raise ErasureOperationError("trace_metadata_invalid")
                if (
                    item.get("memory_id") in deleted_ids
                    or item.get("subject_ref") in deleted_subject_refs
                ):
                    removed += 1
                    continue
                cleaned = dict(item)
                for lineage_key in ("supersedes", "superseded_by"):
                    if cleaned.get(lineage_key) in deleted_ids:
                        cleaned.pop(lineage_key, None)
                        lineage_removed += 1
                retained.append(cleaned)
            if not removed and not lineage_removed:
                continue
            metadata["memory_evidence"] = retained
            serialized = json.dumps(
                metadata, ensure_ascii=False, sort_keys=True,
                separators=(",", ":"), allow_nan=False,
            )
            cur.execute(
                f"UPDATE agent_run_events SET metadata_json = {p} "
                f"WHERE tenant_id = {p} AND run_id = {p} AND sequence_number = {p}",
                (serialized, tenant_id, run_id, sequence),
            )
            if cur.rowcount != 1:
                raise ErasureOperationError("verification_failed")
            updated_events += 1
            evidence_removed += removed
            lineage_references_removed += lineage_removed

        # Independent post-check: scan the persisted metadata again in the same
        # transaction and count every remaining reference to the deleted IDs.
        cur.execute(query, (tenant_id,))
        remaining_hits = 0
        for row in cur.fetchall():
            raw = self._row_value(row, 2, "metadata_json") or "{}"
            try:
                metadata = json.loads(raw)
                evidence = metadata.get("memory_evidence", []) if isinstance(metadata, dict) else None
            except (TypeError, ValueError):
                raise ErasureOperationError("trace_metadata_invalid")
            if not isinstance(evidence, list):
                raise ErasureOperationError("trace_metadata_invalid")
            remaining_hits += sum(
                1 for item in evidence
                if isinstance(item, dict) and (
                    item.get("memory_id") in deleted_ids
                    or item.get("subject_ref") in deleted_subject_refs
                    or item.get("supersedes") in deleted_ids
                    or item.get("superseded_by") in deleted_ids
                )
            )
        if remaining_hits:
            raise ErasureOperationError("verification_failed")
        return {
            "attempted_events": len(rows),
            "updated_events": updated_events,
            "evidence_removed": evidence_removed,
            "lineage_references_removed": lineage_references_removed,
            "remaining_hits": remaining_hits,
        }

    def _scrub_lineage_references_to_ids(
        self, cur: Any, tenant_id: str, memory_ids: List[str]
    ) -> int:
        """Clear every lineage pointer to rows before their DELETE triggers run."""
        p = self._placeholder()
        removed = 0
        for offset in range(0, len(memory_ids), 500):
            batch = memory_ids[offset:offset + 500]
            marks = ", ".join(p for _ in batch)
            cur.execute(
                f"UPDATE memories SET supersedes = NULL "
                f"WHERE tenant_id = {p} AND supersedes IN ({marks})",
                (tenant_id, *batch),
            )
            removed += max(0, int(cur.rowcount))
            cur.execute(
                f"UPDATE memories SET superseded_by = NULL "
                f"WHERE tenant_id = {p} AND superseded_by IN ({marks})",
                (tenant_id, *batch),
            )
            removed += max(0, int(cur.rowcount))
        return removed

    def _scrub_memory_lineage(self, cur: Any, tenant_id: str) -> Dict[str, int]:
        """Remove dangling or cross-subject lineage references within this tenant."""
        p = "%s" if self.is_postgres else "?"
        if self.is_postgres:
            subject_match = "target.tombstone_ref IS NOT DISTINCT FROM memory.tombstone_ref"
        else:
            subject_match = "target.tombstone_ref IS memory.tombstone_ref"

        invalid_supersedes = (
            "memory.supersedes IS NOT NULL AND NOT EXISTS ("
            "SELECT 1 FROM memories AS target WHERE target.tenant_id = memory.tenant_id "
            f"AND target.id = memory.supersedes AND target.id <> memory.id AND {subject_match})"
        )
        invalid_superseded_by = (
            "memory.superseded_by IS NOT NULL AND NOT EXISTS ("
            "SELECT 1 FROM memories AS target WHERE target.tenant_id = memory.tenant_id "
            f"AND target.id = memory.superseded_by AND target.id <> memory.id AND {subject_match})"
        )
        cur.execute(
            f"SELECT COALESCE(SUM("
            f"CASE WHEN {invalid_supersedes} THEN 1 ELSE 0 END + "
            f"CASE WHEN {invalid_superseded_by} THEN 1 ELSE 0 END"
            f"), 0) FROM memories AS memory WHERE memory.tenant_id = {p}",
            (tenant_id,),
        )
        lineage_references_removed = int(cur.fetchone()[0])

        # Clear both lineage columns in one UPDATE. The database trigger checks
        # the complete NEW row, so sequential updates could expose the other
        # still-dangling pointer and correctly reject the intermediate state.
        update_subject_match = (
            "target.tombstone_ref IS NOT DISTINCT FROM memories.tombstone_ref"
            if self.is_postgres
            else "target.tombstone_ref IS memories.tombstone_ref"
        )
        cur.execute(
            f"UPDATE memories SET "
            f"supersedes = CASE WHEN supersedes IS NOT NULL AND NOT EXISTS ("
            f"SELECT 1 FROM memories AS target WHERE target.tenant_id = memories.tenant_id "
            f"AND target.id = memories.supersedes AND target.id <> memories.id AND {update_subject_match}) "
            f"THEN NULL ELSE supersedes END, "
            f"superseded_by = CASE WHEN superseded_by IS NOT NULL AND NOT EXISTS ("
            f"SELECT 1 FROM memories AS target WHERE target.tenant_id = memories.tenant_id "
            f"AND target.id = memories.superseded_by AND target.id <> memories.id AND {update_subject_match}) "
            f"THEN NULL ELSE superseded_by END "
            f"WHERE tenant_id = {p} AND ("
            f"(supersedes IS NOT NULL AND NOT EXISTS ("
            f"SELECT 1 FROM memories AS target WHERE target.tenant_id = memories.tenant_id "
            f"AND target.id = memories.supersedes AND {update_subject_match})) OR "
            f"(superseded_by IS NOT NULL AND NOT EXISTS ("
            f"SELECT 1 FROM memories AS target WHERE target.tenant_id = memories.tenant_id "
            f"AND target.id = memories.superseded_by AND {update_subject_match})))",
            (tenant_id,),
        )

        cur.execute(
            f"SELECT COUNT(*) FROM memories AS memory "
            f"WHERE memory.tenant_id = {p} AND ("
            f"({invalid_supersedes}) OR ({invalid_superseded_by}))",
            (tenant_id,),
        )
        remaining = int(cur.fetchone()[0])
        if remaining:
            raise ErasureOperationError("verification_failed")
        return {
            "lineage_references_removed": lineage_references_removed,
            "remaining_lineage_references": remaining,
        }

    def _execute_transaction(
        self, tenant_id: str, subject_refs: Tuple[str, ...],
        tombstone_ref: str, requested_at: datetime, receipt_id: str
    ) -> Dict[str, Any]:
        conn = cur = None
        try:
            conn, cur = self._open(tenant_id)
            previous_hash = self._lock_chain_head(cur, tenant_id)
            if self.is_postgres:
                # Exclude every subject-attributed memory writer for this tenant
                # while inventorying key versions. A per-subject lock alone is
                # insufficient because the inventory scan is tenant-wide.
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"synapse-memory:subject-inventory:{tenant_id}",),
                )
                # Stable tombstone lock shared with every subject-attributed insert.
                lock_scope = json.dumps([tenant_id, tombstone_ref], separators=(",", ":"))
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"synapse-memory:tombstone:{lock_scope}",),
                )
                # A completed tombstone is the durable idempotency record. It
                # is checked while holding the same locks as subject writers,
                # so retries after a client/process restart return the original
                # verified receipt instead of appending a second completion.
                cur.execute(
                    "SELECT receipt_hash, subject_refs_json FROM subject_erasure_tombstones "
                    "WHERE tenant_id = %s AND tombstone_ref = %s",
                    (tenant_id, tombstone_ref),
                )
                existing_tombstone = cur.fetchone()
                if existing_tombstone is not None:
                    existing_hash = self._row_value(
                        existing_tombstone, 0, "receipt_hash"
                    )
                    existing_receipt = self._load_receipt_by_hash(
                        cur, tenant_id, existing_hash
                    )
                    existing_receipt = self._verify_existing_completed_tombstone(
                        existing_receipt,
                        tombstone_ref,
                        self._row_value(existing_tombstone, 1, "subject_refs_json"),
                    )
                    # This is a read-only idempotent replay. Roll back to release
                    # the transaction/advisory locks; committing adds an
                    # unnecessary failure point that could turn a lost COMMIT
                    # acknowledgement into a false PARTIAL receipt.
                    conn.rollback()
                    return existing_receipt
                # Inventory validation must happen AFTER the subject lock: an
                # older worker may still write a retained key version between
                # an unlocked scan and the erasure lock otherwise.
                self._validate_subject_key_inventory(cur, tenant_id)
                # TraceStore write sessions acquire this same tenant-scoped
                # lock before inserting events. Hold it through scrub + post-check.
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"synapse-memory:trace-tenant:{tenant_id}",),
                )
                cur.execute(
                    'SELECT id FROM memories WHERE tenant_id = %s AND subject_ref = ANY(%s) ORDER BY id COLLATE "C" FOR UPDATE',
                    (tenant_id, list(subject_refs)),
                )
            else:
                # SQLite BEGIN IMMEDIATE serializes subject writers and makes
                # the tombstone a durable idempotency marker across restarts.
                cur.execute(
                    "SELECT receipt_hash, subject_refs_json FROM subject_erasure_tombstones "
                    "WHERE tenant_id = ? AND tombstone_ref = ?",
                    (tenant_id, tombstone_ref),
                )
                existing_tombstone = cur.fetchone()
                if existing_tombstone is not None:
                    existing_hash = self._row_value(
                        existing_tombstone, 0, "receipt_hash"
                    )
                    existing_receipt = self._load_receipt_by_hash(
                        cur, tenant_id, existing_hash
                    )
                    existing_receipt = self._verify_existing_completed_tombstone(
                        existing_receipt,
                        tombstone_ref,
                        self._row_value(existing_tombstone, 1, "subject_refs_json"),
                    )
                    # This is a read-only idempotent replay. Roll back to release
                    # the transaction/advisory locks; committing adds an
                    # unnecessary failure point that could turn a lost COMMIT
                    # acknowledgement into a false PARTIAL receipt.
                    conn.rollback()
                    return existing_receipt
                # SQLite BEGIN IMMEDIATE was acquired in _open, so no writer can
                # add a new key-version row during this inventory check.
                self._validate_subject_key_inventory(cur, tenant_id)
                marks = ", ".join("?" for _ in subject_refs)
                cur.execute(
                    f"SELECT id FROM memories WHERE tenant_id = ? AND subject_ref IN ({marks}) ORDER BY id",
                    (tenant_id, *subject_refs),
                )
            memory_ids = [str(self._row_value(row, 0, "id")) for row in cur.fetchall()]

            # Clear pre-existing dangling/cross-subject pointers first, then
            # references to the deletion set. Both must happen before DELETE:
            # migration v21 rejects any delete that would orphan lineage.
            pre_lineage = self._scrub_memory_lineage(cur, tenant_id)
            deleted_lineage_references = self._scrub_lineage_references_to_ids(
                cur, tenant_id, memory_ids
            )

            # Establish the signed subject-erasure capability before any destructive
            # operation. PostgreSQL validates this capability again in the database.
            if self.is_postgres:
                self.store._set_subject_erasure_delete_context(
                    cur, tenant_id, tuple(sorted(set(subject_refs)))
                )

            # Scrub trace evidence while the subject's memory rows still exist.
            # This is required to attribute legacy evidence without subject_ref;
            # after hard deletion, missing legacy IDs must fail closed.
            trace = self._scrub_trace_evidence(cur, tenant_id, memory_ids, subject_refs)

            if self.is_postgres:
                cur.execute(
                    "DELETE FROM memories WHERE tenant_id = %s AND subject_ref = ANY(%s)",
                    (tenant_id, list(subject_refs)),
                )
            else:
                marks = ", ".join("?" for _ in subject_refs)
                cur.execute(
                    f"DELETE FROM memories WHERE tenant_id = ? AND subject_ref IN ({marks})",
                    (tenant_id, *subject_refs),
                )
            deleted_count = max(0, int(cur.rowcount))
            if self.is_postgres:
                cur.execute(
                    "SELECT COUNT(*) FROM memories WHERE tenant_id = %s AND subject_ref = ANY(%s)",
                    (tenant_id, list(subject_refs)),
                )
            else:
                marks = ", ".join("?" for _ in subject_refs)
                cur.execute(
                    f"SELECT COUNT(*) FROM memories WHERE tenant_id = ? AND subject_ref IN ({marks})",
                    (tenant_id, *subject_refs),
                )
            remaining_count = int(cur.fetchone()[0])
            if remaining_count or deleted_count != len(memory_ids):
                raise ErasureOperationError("verification_failed")

            memory_lineage = self._scrub_memory_lineage(cur, tenant_id)
            memory_lineage["lineage_references_removed"] += (
                pre_lineage["lineage_references_removed"] + deleted_lineage_references
            )
            completed_at = datetime.now(timezone.utc)
            payload = build_receipt_payload(
                tenant_ref=self.keyring.derive_tenant_ref(tenant_id),
                subject_ref=subject_refs[0],
                status="COMPLETED",
                memory_target={
                    "target": "memory_store", "status": "VERIFIED",
                    "attempted_count": len(memory_ids),
                    "deleted_count": deleted_count,
                    "remaining_count": remaining_count,
                    **memory_lineage,
                },
                trace_target={
                    "target": "agent_run_evidence", "status": "VERIFIED",
                    **trace,
                },
                previous_receipt_hash=previous_hash,
                requested_at=requested_at,
                completed_at=completed_at,
                receipt_id=receipt_id,
                subject_refs_sha256=subject_reference_set_sha256(subject_refs),
                tombstone_ref=tombstone_ref,
            )
            receipt = self._append_receipt(cur, tenant_id, payload)
            if self.is_postgres:
                cur.execute(
                    "INSERT INTO subject_erasure_tombstones "
                    "(tenant_id, tombstone_ref, erased_at, receipt_hash, subject_refs_json) "
                    "VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT (tenant_id, tombstone_ref) DO NOTHING",
                    (
                        tenant_id, tombstone_ref, completed_at.isoformat(),
                        receipt["payload_sha256"],
                        json.dumps(list(subject_refs), separators=(",", ":")),
                    ),
                )
            else:
                cur.execute(
                    "INSERT OR IGNORE INTO subject_erasure_tombstones "
                    "(tenant_id, tombstone_ref, erased_at, receipt_hash, subject_refs_json) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        tenant_id, tombstone_ref, completed_at.isoformat(),
                        receipt["payload_sha256"],
                        json.dumps(list(subject_refs), separators=(",", ":")),
                    ),
                )
            conn.commit()
            return receipt
        except Exception as exc:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            if isinstance(exc, ErasureOperationError):
                raise
            if isinstance(exc, ReceiptVerificationError):
                raise ErasureOperationError("verification_failed") from None
            raise ErasureOperationError("operation_failed") from None
        finally:
            if conn is not None:
                self._release(conn, cur)

    def _verify_existing_completed_tombstone(
        self,
        receipt: Optional[Dict[str, Any]],
        tombstone_ref: str,
        subject_refs_json: Any,
    ) -> Dict[str, Any]:
        """Verify the receipt and scope linked by an existing tombstone row."""
        if receipt is None or receipt["payload"].get("status") != "COMPLETED":
            raise ErasureOperationError("receipt_persistence_failed")
        payload = receipt["payload"]
        schema_version = payload.get("schema_version")
        if schema_version == 5:
            if payload.get("tombstone_ref") != tombstone_ref:
                raise ErasureOperationError("receipt_persistence_failed")
            try:
                subject_refs = json.loads(subject_refs_json)
            except (TypeError, ValueError):
                raise ErasureOperationError("receipt_persistence_failed") from None
            if (
                not isinstance(subject_refs, list)
                or not subject_refs
                or any(
                    not SubjectReferenceKeyring.is_reference(ref)
                    for ref in subject_refs
                )
                or len(set(subject_refs)) != len(subject_refs)
                or payload.get("subject_ref") not in subject_refs
            ):
                raise ErasureOperationError("receipt_persistence_failed")
            try:
                expected_digest = subject_reference_set_sha256(tuple(subject_refs))
            except (TypeError, ValueError):
                raise ErasureOperationError("receipt_persistence_failed") from None
            if payload.get("subject_refs_sha256") != expected_digest:
                raise ErasureOperationError("receipt_persistence_failed")
        else:
            # Only schema v5 binds both the complete subject-reference set and
            # the exact tombstone ID. Older and unknown schemas cannot authorize
            # an idempotent completed-erasure response.
            raise ErasureOperationError("receipt_persistence_failed")
        return receipt

    def _load_receipt_by_hash(
        self, cur: Any, tenant_id: str, receipt_hash: str
    ) -> Optional[Dict[str, Any]]:
        """Load and verify the receipt named by a durable erasure tombstone."""
        p = self._placeholder()
        cur.execute(
            f"SELECT payload_json, payload_sha256, signing_key_id, signature "
            f"FROM erasure_receipts WHERE tenant_id = {p} AND payload_sha256 = {p}",
            (tenant_id, receipt_hash),
        )
        row = cur.fetchone()
        if row is None:
            return None
        payload_json = self._row_value(row, 0, "payload_json")
        payload = json.loads(payload_json) if isinstance(payload_json, str) else payload_json
        receipt = {
            "payload": payload,
            "payload_sha256": self._row_value(row, 1, "payload_sha256"),
            "signature_algorithm": "Ed25519",
            "signing_key_id": self._row_value(row, 2, "signing_key_id"),
            "signature": self._row_value(row, 3, "signature"),
        }
        verify_signed_receipt(
            receipt,
            self.signer.public_key_for(receipt["signing_key_id"]),
            expected_tenant_ref=self.keyring.derive_tenant_ref(tenant_id),
        )
        return receipt

    def _load_receipt_by_id(
        self, cur: Any, tenant_id: str, receipt_id: str
    ) -> Optional[Dict[str, Any]]:
        """Load and cryptographically verify a receipt after an uncertain COMMIT."""
        p = self._placeholder()
        cur.execute(
            f"SELECT payload_json, payload_sha256, signing_key_id, signature "
            f"FROM erasure_receipts WHERE tenant_id = {p} AND receipt_id = {p}",
            (tenant_id, receipt_id),
        )
        row = cur.fetchone()
        if row is None:
            return None
        payload_json = self._row_value(row, 0, "payload_json")
        payload = json.loads(payload_json) if isinstance(payload_json, str) else payload_json
        receipt = {
            "payload": payload,
            "payload_sha256": self._row_value(row, 1, "payload_sha256"),
            "signature_algorithm": "Ed25519",
            "signing_key_id": self._row_value(row, 2, "signing_key_id"),
            "signature": self._row_value(row, 3, "signature"),
        }
        if payload.get("receipt_id") != receipt_id:
            raise ErasureOperationError("receipt_persistence_failed")
        verify_signed_receipt(
            receipt,
            self.signer.public_key_for(receipt["signing_key_id"]),
            expected_tenant_ref=self.keyring.derive_tenant_ref(tenant_id),
        )
        return receipt

    def _record_partial_receipt(
        self, tenant_id: str, subject_ref: str, requested_at: datetime,
        error_code: str, receipt_id: str
    ) -> Dict[str, Any]:
        conn = cur = None
        try:
            conn, cur = self._open(tenant_id)
            previous_hash = self._lock_chain_head(cur, tenant_id)
            # The prior transaction may have committed even if its client lost
            # the COMMIT acknowledgement. Re-check only after acquiring the same
            # tenant chain lock, which serializes this check with that outcome.
            committed = self._load_receipt_by_id(cur, tenant_id, receipt_id)
            if committed is not None:
                return committed
            payload = build_receipt_payload(
                tenant_ref=self.keyring.derive_tenant_ref(tenant_id),
                subject_ref=subject_ref,
                status="PARTIAL",
                memory_target={
                    "target": "memory_store", "status": "FAILED",
                    "attempted_count": None, "deleted_count": None, "remaining_count": None,
                    "lineage_references_removed": None,
                    "remaining_lineage_references": None,
                },
                trace_target={
                    "target": "agent_run_evidence", "status": "FAILED",
                    "attempted_events": None, "updated_events": None,
                    "evidence_removed": None, "lineage_references_removed": None,
                    "remaining_hits": None,
                },
                previous_receipt_hash=previous_hash,
                requested_at=requested_at,
                completed_at=datetime.now(timezone.utc),
                receipt_id=receipt_id,
                error_codes=(error_code if error_code in {
                    "storage_unavailable", "trace_metadata_invalid",
                    "verification_failed", "receipt_persistence_failed",
                    "trace_attribution_unverifiable", "subject_reference_key_version_missing",
                    "operation_failed",
                } else "operation_failed",),
            )
            receipt = self._append_receipt(cur, tenant_id, payload)
            conn.commit()
            return receipt
        except Exception:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            if conn is not None:
                self._release(conn, cur)
