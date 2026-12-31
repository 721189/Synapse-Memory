"""Signed, tenant-scoped erasure ledger export and restore-time replay.

The recovery bundle is stored outside the database backup. Its HMAC key must
be independent of the database, subject-reference keys, tombstone key, and
receipt-signing key. Replay verifies the bundle and every signed receipt,
then reapplies deletion and trace scrubbing before restoring tombstones.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple

from synapse_memory.compliance.erasure_receipt import (
    ErasureReceiptSigner,
    subject_reference_set_sha256,
    verify_signed_receipt,
)
from synapse_memory.compliance.erasure_service import (
    ErasureOperationError,
    SubjectErasureService,
)
from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring


_KEY_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_BUNDLE_DOMAIN = b"synapse-memory:erasure-recovery-bundle:v1\x00"


class ErasureRecoveryError(RuntimeError):
    """Fail-closed error while exporting or replaying erasure state."""


class ErasureRecoveryBundleSigner:
    """HMAC-sign recovery bundles with a dedicated independent secret."""

    def __init__(self, key_id: str, key: bytes) -> None:
        if not isinstance(key_id, str) or not _KEY_ID_RE.fullmatch(key_id):
            raise ValueError("recovery bundle key ID is invalid")
        if not isinstance(key, bytes) or len(key) < 32:
            raise ValueError("recovery bundle key must contain at least 32 bytes")
        self.key_id = key_id
        self._key = bytes(key)

    @staticmethod
    def _canonical(bundle: Mapping[str, Any]) -> bytes:
        try:
            return json.dumps(
                dict(bundle),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8", errors="strict")
        except (TypeError, ValueError, UnicodeEncodeError) as exc:
            raise ErasureRecoveryError("bundle_serialization_invalid") from exc

    def sign(self, bundle: Mapping[str, Any]) -> Dict[str, Any]:
        canonical = self._canonical(bundle)
        digest = hashlib.sha256(canonical).hexdigest()
        message = _BUNDLE_DOMAIN + self.key_id.encode("ascii") + b"\x00" + canonical
        mac = hmac.new(self._key, message, hashlib.sha256).digest()
        return {
            "bundle": dict(bundle),
            "bundle_sha256": digest,
            "signature_algorithm": "HMAC-SHA256",
            "signing_key_id": self.key_id,
            "signature": base64.b64encode(mac).decode("ascii"),
        }

    def verify(self, envelope: Mapping[str, Any]) -> Dict[str, Any]:
        expected = {
            "bundle", "bundle_sha256", "signature_algorithm",
            "signing_key_id", "signature",
        }
        if not isinstance(envelope, Mapping) or set(envelope) != expected:
            raise ErasureRecoveryError("bundle_envelope_invalid")
        if envelope["signature_algorithm"] != "HMAC-SHA256":
            raise ErasureRecoveryError("bundle_signature_algorithm_invalid")
        if envelope["signing_key_id"] != self.key_id:
            raise ErasureRecoveryError("bundle_signing_key_id_mismatch")
        bundle = envelope["bundle"]
        if not isinstance(bundle, Mapping):
            raise ErasureRecoveryError("bundle_payload_invalid")
        canonical = self._canonical(bundle)
        digest = hashlib.sha256(canonical).hexdigest()
        if (
            not isinstance(envelope["bundle_sha256"], str)
            or not hmac.compare_digest(digest, envelope["bundle_sha256"])
        ):
            raise ErasureRecoveryError("bundle_digest_invalid")
        if not isinstance(envelope["signature"], str):
            raise ErasureRecoveryError("bundle_signature_invalid")
        try:
            supplied = base64.b64decode(envelope["signature"], validate=True)
        except (ValueError, TypeError):
            raise ErasureRecoveryError("bundle_signature_invalid") from None
        message = _BUNDLE_DOMAIN + self.key_id.encode("ascii") + b"\x00" + canonical
        expected_mac = hmac.new(self._key, message, hashlib.sha256).digest()
        if not hmac.compare_digest(supplied, expected_mac):
            raise ErasureRecoveryError("bundle_signature_invalid")
        return dict(bundle)


class ErasureRecoveryService:
    """Export and replay a tenant's complete erasure ledger.

    The destination must remain fenced from application writes until replay
    returns successfully. PostgreSQL replay uses the normal signed tenant
    context, runtime grants, and the same advisory-lock order as erasure.
    """

    def __init__(
        self,
        store: Any,
        keyring: SubjectReferenceKeyring,
        receipt_signer: ErasureReceiptSigner,
        bundle_signer: ErasureRecoveryBundleSigner,
    ) -> None:
        if not isinstance(keyring, SubjectReferenceKeyring):
            raise TypeError("keyring must be a SubjectReferenceKeyring")
        if not isinstance(receipt_signer, ErasureReceiptSigner):
            raise TypeError("receipt_signer must be an ErasureReceiptSigner")
        if not isinstance(bundle_signer, ErasureRecoveryBundleSigner):
            raise TypeError("bundle_signer must be an ErasureRecoveryBundleSigner")
        self.store = store
        self.keyring = keyring
        self.receipt_signer = receipt_signer
        self.bundle_signer = bundle_signer
        self.is_postgres = callable(getattr(store, "_set_tenant_context", None))
        self._erasure = SubjectErasureService(store, keyring, receipt_signer)

    @staticmethod
    def _row_value(row: Any, index: int, name: str) -> Any:
        return row[name] if hasattr(row, "keys") else row[index]

    @staticmethod
    def _text(value: Any) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, str):
            return value
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return str(value)

    def _placeholder(self) -> str:
        return "%s" if self.is_postgres else "?"

    def _open(self, tenant_id: str) -> Tuple[Any, Any]:
        if self.is_postgres and not getattr(self.store, "is_connected", False):
            raise ErasureRecoveryError("storage_unavailable")
        conn = self.store._get_connection()
        cur = None
        try:
            cur = conn.cursor()
            if self.is_postgres:
                self.store._set_tenant_context(cur, tenant_id)
            else:
                conn.execute("BEGIN IMMEDIATE")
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

    def _lock_recovery_scope(self, cur: Any, tenant_id: str, tombstones: List[Dict[str, Any]]) -> None:
        if not self.is_postgres:
            return
        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            ("synapse-memory:receipt-chain:" + tenant_id,),
        )
        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            ("synapse-memory:subject-inventory:" + tenant_id,),
        )
        for tombstone in sorted(tombstones, key=lambda item: item["tombstone_ref"]):
            scope = json.dumps(
                [tenant_id, tombstone["tombstone_ref"]],
                separators=(",", ":"),
            )
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                ("synapse-memory:tombstone:" + scope,),
            )
        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            ("synapse-memory:trace-tenant:" + tenant_id,),
        )

    def _read_state(self, cur: Any, tenant_id: str) -> Dict[str, Any]:
        p = self._placeholder()
        cur.execute(
            "SELECT last_receipt_hash, updated_at, tenant_ref "
            "FROM erasure_receipt_heads WHERE tenant_id = " + p,
            (tenant_id,),
        )
        head_row = cur.fetchone()
        head = None
        if head_row is not None:
            head = {
                "last_receipt_hash": self._text(self._row_value(head_row, 0, "last_receipt_hash")),
                "updated_at": self._text(self._row_value(head_row, 1, "updated_at")),
                "tenant_ref": self._text(self._row_value(head_row, 2, "tenant_ref")),
            }

        cur.execute(
            "SELECT receipt_id, payload_json, payload_sha256, signing_key_id, signature, created_at "
            "FROM erasure_receipts WHERE tenant_id = " + p,
            (tenant_id,),
        )
        receipts = []
        for row in cur.fetchall():
            payload_json = self._row_value(row, 1, "payload_json")
            if not isinstance(payload_json, str):
                payload_json = json.dumps(payload_json, sort_keys=True, separators=(",", ":"))
            receipts.append({
                "receipt_id": str(self._row_value(row, 0, "receipt_id")),
                "payload_json": payload_json,
                "payload_sha256": str(self._row_value(row, 2, "payload_sha256")),
                "signing_key_id": str(self._row_value(row, 3, "signing_key_id")),
                "signature": str(self._row_value(row, 4, "signature")),
                "created_at": self._text(self._row_value(row, 5, "created_at")),
            })

        cur.execute(
            "SELECT tombstone_ref, erased_at, receipt_hash, subject_refs_json "
            "FROM subject_erasure_tombstones WHERE tenant_id = " + p,
            (tenant_id,),
        )
        tombstones = []
        for row in cur.fetchall():
            tombstones.append({
                "tombstone_ref": str(self._row_value(row, 0, "tombstone_ref")),
                "erased_at": self._text(self._row_value(row, 1, "erased_at")),
                "receipt_hash": str(self._row_value(row, 2, "receipt_hash")),
                "subject_refs_json": str(self._row_value(row, 3, "subject_refs_json")),
            })

        cur.execute(
            "SELECT key_version, key_fingerprint, created_at "
            "FROM subject_ref_key_bindings WHERE tenant_id = " + p,
            (tenant_id,),
        )
        bindings = []
        for row in cur.fetchall():
            bindings.append({
                "key_version": str(self._row_value(row, 0, "key_version")),
                "key_fingerprint": str(self._row_value(row, 1, "key_fingerprint")),
                "created_at": self._text(self._row_value(row, 2, "created_at")),
            })

        receipts.sort(key=lambda item: (item["created_at"] or "", item["receipt_id"]))
        tombstones.sort(key=lambda item: str(item["tombstone_ref"] or ""))
        bindings.sort(key=lambda item: str(item["key_version"] or ""))
        return {
            "receipt_head": head,
            "receipts": receipts,
            "tombstones": tombstones,
            "subject_ref_key_bindings": bindings,
        }

    def _validate_payload(self, bundle: Mapping[str, Any]) -> Dict[str, Any]:
        required = {
            "schema_version", "tenant_id", "tenant_ref", "exported_at",
            "receipt_head", "receipts", "tombstones", "subject_ref_key_bindings",
        }
        if not isinstance(bundle, Mapping) or set(bundle) != required:
            raise ErasureRecoveryError("bundle_payload_schema_invalid")
        if isinstance(bundle["schema_version"], bool) or bundle["schema_version"] != 1:
            raise ErasureRecoveryError("bundle_schema_version_unsupported")
        tenant_id = bundle["tenant_id"]
        if not isinstance(tenant_id, str) or not tenant_id:
            raise ErasureRecoveryError("bundle_tenant_invalid")
        expected_tenant_ref = self.keyring.derive_tenant_ref(tenant_id)
        if bundle["tenant_ref"] != expected_tenant_ref:
            raise ErasureRecoveryError("bundle_tenant_binding_mismatch")
        if not isinstance(bundle["exported_at"], str):
            raise ErasureRecoveryError("bundle_export_timestamp_invalid")

        head = bundle["receipt_head"]
        if head is not None:
            if not isinstance(head, Mapping) or set(head) != {
                "last_receipt_hash", "updated_at", "tenant_ref"
            }:
                raise ErasureRecoveryError("bundle_receipt_head_invalid")
            if head["tenant_ref"] != expected_tenant_ref:
                raise ErasureRecoveryError("bundle_receipt_head_tenant_mismatch")
            last_hash = head["last_receipt_hash"]
            if last_hash is not None and (
                not isinstance(last_hash, str) or not _SHA256_RE.fullmatch(last_hash)
            ):
                raise ErasureRecoveryError("bundle_receipt_head_hash_invalid")
            if not isinstance(head["updated_at"], str):
                raise ErasureRecoveryError("bundle_receipt_head_timestamp_invalid")

        raw_receipts = bundle["receipts"]
        raw_tombstones = bundle["tombstones"]
        raw_bindings = bundle["subject_ref_key_bindings"]
        if not isinstance(raw_receipts, list):
            raise ErasureRecoveryError("bundle_receipts_invalid")
        if not isinstance(raw_tombstones, list):
            raise ErasureRecoveryError("bundle_tombstones_invalid")
        if not isinstance(raw_bindings, list):
            raise ErasureRecoveryError("bundle_key_bindings_invalid")
        by_hash: Dict[str, Dict[str, Any]] = {}
        children: Dict[Optional[str], str] = {}
        for raw in raw_receipts:
            if not isinstance(raw, Mapping) or set(raw) != {
                "receipt_id", "payload_json", "payload_sha256",
                "signing_key_id", "signature", "created_at",
            }:
                raise ErasureRecoveryError("bundle_receipt_record_invalid")
            if any(not isinstance(raw[field], str) for field in raw):
                raise ErasureRecoveryError("bundle_receipt_record_invalid")
            try:
                payload = json.loads(raw["payload_json"])
            except (TypeError, ValueError):
                raise ErasureRecoveryError("bundle_receipt_json_invalid") from None
            if not isinstance(payload, dict):
                raise ErasureRecoveryError("bundle_receipt_json_invalid")
            from synapse_memory.compliance.erasure_receipt import canonicalize_receipt_payload
            canonical = canonicalize_receipt_payload(payload).decode("utf-8")
            if canonical != raw["payload_json"] or payload.get("receipt_id") != raw["receipt_id"]:
                raise ErasureRecoveryError("bundle_receipt_canonicalization_invalid")
            digest = raw["payload_sha256"]
            if not _SHA256_RE.fullmatch(digest) or digest in by_hash:
                raise ErasureRecoveryError("bundle_receipt_hash_invalid")
            previous = payload.get("previous_receipt_hash")
            if previous is not None and (
                not isinstance(previous, str) or not _SHA256_RE.fullmatch(previous)
            ):
                raise ErasureRecoveryError("bundle_receipt_chain_link_invalid")
            if previous in children:
                raise ErasureRecoveryError("bundle_receipt_chain_branch")
            children[previous] = digest
            by_hash[digest] = dict(raw)

        ordered_receipts: List[Dict[str, Any]] = []
        previous_hash: Optional[str] = None
        if by_hash:
            if None not in children:
                raise ErasureRecoveryError("bundle_receipt_chain_root_missing")
            while previous_hash in children:
                digest = children[previous_hash]
                if digest in {item["payload_sha256"] for item in ordered_receipts}:
                    raise ErasureRecoveryError("bundle_receipt_chain_cycle")
                record = by_hash[digest]
                payload = json.loads(record["payload_json"])
                envelope = {
                    "payload": payload,
                    "payload_sha256": digest,
                    "signature_algorithm": "Ed25519",
                    "signing_key_id": record["signing_key_id"],
                    "signature": record["signature"],
                }
                verify_signed_receipt(
                    envelope,
                    self.receipt_signer.public_key_for(record["signing_key_id"]),
                    expected_previous_hash=previous_hash,
                    expected_tenant_ref=expected_tenant_ref,
                )
                ordered_receipts.append(record)
                previous_hash = digest
            if len(ordered_receipts) != len(by_hash):
                raise ErasureRecoveryError("bundle_receipt_chain_incomplete")

        terminal_hash = previous_hash if ordered_receipts else None
        if head is None:
            if ordered_receipts or raw_tombstones or raw_bindings:
                raise ErasureRecoveryError("bundle_receipt_head_missing")
        elif head["last_receipt_hash"] != terminal_hash:
            raise ErasureRecoveryError("bundle_receipt_head_mismatch")
        bindings_by_version: Dict[str, Dict[str, Any]] = {}
        for raw in raw_bindings:
            if not isinstance(raw, Mapping) or set(raw) != {
                "key_version", "key_fingerprint", "created_at"
            }:
                raise ErasureRecoveryError("bundle_key_binding_invalid")
            version = raw["key_version"]
            fingerprint = raw["key_fingerprint"]
            if (
                not isinstance(version, str)
                or version not in self.keyring.key_versions
                or not isinstance(fingerprint, str)
                or not re.fullmatch(r"kf1:[a-f0-9]{64}", fingerprint)
                or version in bindings_by_version
            ):
                raise ErasureRecoveryError("bundle_key_binding_invalid")
            expected_fingerprint = self.keyring.derive_key_fingerprint(tenant_id, version)
            if not hmac.compare_digest(fingerprint, expected_fingerprint):
                raise ErasureRecoveryError("bundle_key_binding_mismatch")
            if not isinstance(raw["created_at"], str):
                raise ErasureRecoveryError("bundle_key_binding_timestamp_invalid")
            bindings_by_version[version] = dict(raw)

        receipts_by_hash = {
            item["payload_sha256"]: item for item in ordered_receipts
        }
        seen_tombstones = set()
        tombstones: List[Dict[str, Any]] = []
        for raw in raw_tombstones:
            if not isinstance(raw, Mapping) or set(raw) != {
                "tombstone_ref", "erased_at", "receipt_hash", "subject_refs_json"
            }:
                raise ErasureRecoveryError("bundle_tombstone_invalid")
            tombstone_ref = raw["tombstone_ref"]
            receipt_hash = raw["receipt_hash"]
            if (
                not isinstance(tombstone_ref, str)
                or not SubjectReferenceKeyring.is_tombstone_reference(tombstone_ref)
                or tombstone_ref in seen_tombstones
                or not isinstance(receipt_hash, str)
                or receipt_hash not in receipts_by_hash
                or not isinstance(raw["erased_at"], str)
                or not isinstance(raw["subject_refs_json"], str)
            ):
                raise ErasureRecoveryError("bundle_tombstone_invalid")
            seen_tombstones.add(tombstone_ref)
            try:
                subject_refs = json.loads(raw["subject_refs_json"])
            except (TypeError, ValueError):
                raise ErasureRecoveryError("bundle_tombstone_subject_refs_invalid") from None
            if (
                not isinstance(subject_refs, list)
                or not subject_refs
                or any(
                    not isinstance(ref, str)
                    or not SubjectReferenceKeyring.is_reference(ref)
                    or ref.partition(":")[0] not in self.keyring.key_versions
                    for ref in subject_refs
                )
                or len(set(subject_refs)) != len(subject_refs)
            ):
                raise ErasureRecoveryError("bundle_tombstone_subject_refs_incomplete")
            receipt_payload = json.loads(receipts_by_hash[receipt_hash]["payload_json"])
            if (
                receipt_payload.get("status") != "COMPLETED"
                or receipt_payload.get("subject_ref") not in subject_refs
            ):
                raise ErasureRecoveryError("bundle_tombstone_receipt_mismatch")
            if (
                receipt_payload.get("schema_version") != 5
                or receipt_payload.get("subject_refs_sha256")
                != subject_reference_set_sha256(tuple(subject_refs))
                or receipt_payload.get("tombstone_ref") != tombstone_ref
            ):
                raise ErasureRecoveryError(
                    "bundle_tombstone_signed_binding_mismatch"
                )
            if any(ref.partition(":")[0] not in bindings_by_version for ref in subject_refs):
                raise ErasureRecoveryError("bundle_tombstone_key_binding_missing")
            tombstones.append(dict(raw))

        # Every completed operation must have exactly one tombstone, and each
        # tombstone must be the exact identifier signed by that completed receipt.
        # Partial receipts do not create tombstones and remain valid chain entries.
        completed_tombstone_refs = set()
        for record in ordered_receipts:
            receipt_payload = json.loads(record["payload_json"])
            if receipt_payload.get("status") != "COMPLETED":
                continue
            signed_tombstone_ref = receipt_payload.get("tombstone_ref")
            if (
                receipt_payload.get("schema_version") != 5
                or not isinstance(signed_tombstone_ref, str)
                or not SubjectReferenceKeyring.is_tombstone_reference(signed_tombstone_ref)
                or signed_tombstone_ref in completed_tombstone_refs
            ):
                raise ErasureRecoveryError(
                    "bundle_completed_receipt_tombstone_binding_invalid"
                )
            completed_tombstone_refs.add(signed_tombstone_ref)
        if completed_tombstone_refs != seen_tombstones:
            raise ErasureRecoveryError(
                "bundle_completed_receipt_tombstone_set_mismatch"
            )

        return {
            "tenant_id": tenant_id,
            "tenant_ref": expected_tenant_ref,
            "receipt_head": dict(head) if head is not None else None,
            "receipts": ordered_receipts,
            "tombstones": sorted(tombstones, key=lambda item: item["tombstone_ref"]),
            "subject_ref_key_bindings": list(bindings_by_version.values()),
        }

    def export_tenant_bundle(self, tenant_id: str) -> Dict[str, Any]:
        """Export the full tenant ledger as an externally signed recovery bundle."""
        if not isinstance(tenant_id, str) or not tenant_id:
            raise ValueError("tenant_id is invalid")
        conn = cur = None
        try:
            conn, cur = self._open(tenant_id)
            self._lock_recovery_scope(cur, tenant_id, [])
            state = self._read_state(cur, tenant_id)
            payload = {
                "schema_version": 1,
                "tenant_id": tenant_id,
                "tenant_ref": self.keyring.derive_tenant_ref(tenant_id),
                "exported_at": datetime.now(timezone.utc).isoformat(
                    timespec="microseconds"
                ).replace("+00:00", "Z"),
                **state,
            }
            validated = self._validate_payload(payload)
            # Sign the original canonical database snapshot only after every
            # receipt, chain link, tombstone and retained key binding is checked.
            return self.bundle_signer.sign({
                "schema_version": 1,
                "tenant_id": tenant_id,
                "tenant_ref": validated["tenant_ref"],
                "exported_at": payload["exported_at"],
                "receipt_head": payload["receipt_head"],
                "receipts": validated["receipts"],
                "tombstones": validated["tombstones"],
                "subject_ref_key_bindings": validated["subject_ref_key_bindings"],
            })
        except Exception as exc:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            if isinstance(exc, ErasureRecoveryError):
                raise
            raise ErasureRecoveryError("bundle_export_failed") from exc
        finally:
            if conn is not None:
                self._release(conn, cur)

    def _validate_current_prefix(
        self, tenant_id: str, current_state: Dict[str, Any], bundle: Mapping[str, Any]
    ) -> Dict[str, Any]:
        current_payload = {
            "schema_version": 1,
            "tenant_id": tenant_id,
            "tenant_ref": self.keyring.derive_tenant_ref(tenant_id),
            "exported_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            **current_state,
        }
        current = self._validate_payload(current_payload)
        expected = self._validate_payload(bundle)
        current_receipts = current["receipts"]
        expected_receipts = expected["receipts"]
        if len(current_receipts) > len(expected_receipts):
            raise ErasureRecoveryError("recovery_bundle_is_stale")
        for index, record in enumerate(current_receipts):
            if record != expected_receipts[index]:
                raise ErasureRecoveryError("restored_receipt_chain_is_not_a_bundle_prefix")

        expected_tombstones = {
            item["tombstone_ref"]: item for item in expected["tombstones"]
        }
        for item in current["tombstones"]:
            if expected_tombstones.get(item["tombstone_ref"]) != item:
                raise ErasureRecoveryError("restored_tombstone_not_in_bundle")

        expected_bindings = {
            item["key_version"]: item for item in expected["subject_ref_key_bindings"]
        }
        for item in current["subject_ref_key_bindings"]:
            if expected_bindings.get(item["key_version"]) != item:
                raise ErasureRecoveryError("restored_key_binding_not_in_bundle")

        return expected

    def _replay_tombstone_cleanup(
        self, cur: Any, tenant_id: str, tombstone: Dict[str, Any]
    ) -> Dict[str, int]:
        p = self._placeholder()
        subject_refs = tuple(json.loads(tombstone["subject_refs_json"]))
        if not subject_refs:
            raise ErasureRecoveryError("legacy_tombstone_missing_subject_reference_scope")
        refs = sorted(set(subject_refs))
        if len(refs) != len(subject_refs):
            raise ErasureRecoveryError("bundle_tombstone_subject_refs_invalid")

        marks = ", ".join(p for _ in refs)
        params: Tuple[Any, ...]
        if self.is_postgres:
            query = (
                "SELECT id, subject_ref FROM memories WHERE tenant_id = %s "
                "AND (subject_ref = ANY(%s) OR tombstone_ref = %s) ORDER BY id COLLATE \"C\" FOR UPDATE"
            )
            params = (tenant_id, refs, tombstone["tombstone_ref"])
        else:
            query = (
                "SELECT id, subject_ref FROM memories WHERE tenant_id = ? "
                f"AND (subject_ref IN ({marks}) OR tombstone_ref = ?) ORDER BY id"
            )
            params = (tenant_id, *refs, tombstone["tombstone_ref"])
        cur.execute(query, params)
        rows = cur.fetchall()
        memory_ids = []
        for row in rows:
            memory_id = str(self._row_value(row, 0, "id"))
            subject_ref = self._row_value(row, 1, "subject_ref")
            if (
                not isinstance(subject_ref, str)
                or subject_ref not in refs
            ):
                raise ErasureRecoveryError("restored_subject_attribution_inconsistent")
            memory_ids.append(memory_id)

        # The same transactional scrub path used by normal erasure handles
        # tenant-local lineage and trace references before memory deletion.
        pre_lineage = self._erasure._scrub_memory_lineage(cur, tenant_id)
        deleted_lineage = self._erasure._scrub_lineage_references_to_ids(
            cur, tenant_id, memory_ids
        )
        if self.is_postgres:
            # The v23 trace-scrub SECURITY DEFINER function and the attributed
            # memory DELETE trigger both require this transaction-bound grant.
            self.store._set_subject_erasure_delete_context(cur, tenant_id, tuple(refs))
        trace = self._erasure._scrub_trace_evidence(cur, tenant_id, memory_ids, tuple(refs))
        if memory_ids:
            if self.is_postgres:
                cur.execute(
                    "DELETE FROM memories WHERE tenant_id = %s "
                    "AND (subject_ref = ANY(%s) OR tombstone_ref = %s)",
                    (tenant_id, refs, tombstone["tombstone_ref"]),
                )
            else:
                cur.execute(
                    f"DELETE FROM memories WHERE tenant_id = ? "
                    f"AND (subject_ref IN ({marks}) OR tombstone_ref = ?)",
                    (tenant_id, *refs, tombstone["tombstone_ref"]),
                )
        if self.is_postgres:
            cur.execute(
                "SELECT COUNT(*) FROM memories WHERE tenant_id = %s "
                "AND (subject_ref = ANY(%s) OR tombstone_ref = %s)",
                (tenant_id, refs, tombstone["tombstone_ref"]),
            )
        else:
            cur.execute(
                f"SELECT COUNT(*) FROM memories WHERE tenant_id = ? "
                f"AND (subject_ref IN ({marks}) OR tombstone_ref = ?)",
                (tenant_id, *refs, tombstone["tombstone_ref"]),
            )
        remaining = int(cur.fetchone()[0])
        if remaining:
            raise ErasureRecoveryError("restored_subject_memory_remains")

        return {
            "memories_deleted": len(memory_ids),
            "lineage_references_removed": (
                int(pre_lineage["lineage_references_removed"]) + deleted_lineage
            ),
            "trace_events_updated": int(trace["updated_events"]),
            "trace_evidence_removed": int(trace["evidence_removed"]),
        }

    def replay_bundle(self, envelope: Mapping[str, Any], tenant_id: str) -> Dict[str, Any]:
        """Verify and idempotently replay the bundle before application writes."""
        bundle = self.bundle_signer.verify(envelope)
        expected = self._validate_payload(bundle)
        if (
            not isinstance(tenant_id, str)
            or not tenant_id
            or expected["tenant_id"] != tenant_id
        ):
            raise ErasureRecoveryError("bundle_tenant_mismatch")

        conn = cur = None
        try:
            conn, cur = self._open(tenant_id)
            self._lock_recovery_scope(cur, tenant_id, expected["tombstones"])
            current_state = self._read_state(cur, tenant_id)
            expected = self._validate_current_prefix(tenant_id, current_state, bundle)

            p = self._placeholder()
            # Immutable key bindings are restored before receipt and tombstone
            # rows; conflicting key material aborts the whole transaction.
            existing_versions = {
                item["key_version"] for item in current_state["subject_ref_key_bindings"]
            }
            bindings_added = 0
            for item in expected["subject_ref_key_bindings"]:
                if item["key_version"] in existing_versions:
                    continue
                cur.execute(
                    "INSERT INTO subject_ref_key_bindings "
                    "(tenant_id, key_version, key_fingerprint, created_at) "
                    f"VALUES ({p}, {p}, {p}, {p})",
                    (
                        tenant_id, item["key_version"], item["key_fingerprint"],
                        item["created_at"],
                    ),
                )
                bindings_added += 1

            head = current_state["receipt_head"]
            if head is None and expected["receipt_head"] is not None:
                now = datetime.now(timezone.utc).isoformat(
                    timespec="microseconds"
                ).replace("+00:00", "Z")
                cur.execute(
                    "INSERT INTO erasure_receipt_heads "
                    "(tenant_id, last_receipt_hash, updated_at, tenant_ref) "
                    f"VALUES ({p}, NULL, {p}, {p})",
                    (tenant_id, now, expected["tenant_ref"]),
                )
                current_head_hash = None
            else:
                current_head_hash = (
                    head["last_receipt_hash"] if head is not None else None
                )

            receipts_added = 0
            for item in expected["receipts"][len(current_state["receipts"]):]:
                payload = json.loads(item["payload_json"])
                if payload["previous_receipt_hash"] != current_head_hash:
                    raise ErasureRecoveryError("receipt_chain_replay_precondition_failed")
                cur.execute(
                    "INSERT INTO erasure_receipts "
                    "(tenant_id, receipt_id, payload_json, payload_sha256, "
                    "signing_key_id, signature, created_at) "
                    f"VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p})",
                    (
                        tenant_id, item["receipt_id"], item["payload_json"],
                        item["payload_sha256"], item["signing_key_id"],
                        item["signature"], item["created_at"],
                    ),
                )
                cur.execute(
                    "SELECT last_receipt_hash FROM erasure_receipt_heads "
                    f"WHERE tenant_id = {p}",
                    (tenant_id,),
                )
                row = cur.fetchone()
                current_head_hash = (
                    self._row_value(row, 0, "last_receipt_hash")
                    if row is not None else None
                )
                if current_head_hash != item["payload_sha256"]:
                    raise ErasureRecoveryError("receipt_chain_head_replay_failed")
                receipts_added += 1

            tombstones_added = 0
            totals = {
                "memories_deleted": 0,
                "lineage_references_removed": 0,
                "trace_events_updated": 0,
                "trace_evidence_removed": 0,
            }
            current_tombstones = {
                item["tombstone_ref"]: item for item in current_state["tombstones"]
            }
            for item in expected["tombstones"]:
                # Clean the restored copy even when its tombstone row is already
                # present; a stale memory row must never survive merely because
                # its block marker was restored from a later partial snapshot.
                result = self._replay_tombstone_cleanup(cur, tenant_id, item)
                for key in totals:
                    totals[key] += result[key]
                existing = current_tombstones.get(item["tombstone_ref"])
                if existing is not None:
                    if existing != item:
                        raise ErasureRecoveryError("restored_tombstone_conflicts_with_bundle")
                    continue
                cur.execute(
                    "INSERT INTO subject_erasure_tombstones "
                    "(tenant_id, tombstone_ref, erased_at, receipt_hash, subject_refs_json) "
                    f"VALUES ({p}, {p}, {p}, {p}, {p})",
                    (
                        tenant_id, item["tombstone_ref"], item["erased_at"],
                        item["receipt_hash"], item["subject_refs_json"],
                    ),
                )
                tombstones_added += 1

            cur.execute(
                "SELECT last_receipt_hash, tenant_ref FROM erasure_receipt_heads "
                f"WHERE tenant_id = {p}",
                (tenant_id,),
            )
            final_head = cur.fetchone()
            expected_hash = (
                expected["receipts"][-1]["payload_sha256"]
                if expected["receipts"] else None
            )
            if expected["receipt_head"] is not None:
                if (
                    final_head is None
                    or self._row_value(final_head, 0, "last_receipt_hash") != expected_hash
                    or self._row_value(final_head, 1, "tenant_ref") != expected["tenant_ref"]
                ):
                    raise ErasureRecoveryError("replayed_receipt_head_mismatch")
            conn.commit()
            return {
                "tenant_id": tenant_id,
                "receipts_added": receipts_added,
                "tombstones_added": tombstones_added,
                "key_bindings_added": bindings_added,
                **totals,
            }
        except Exception as exc:
            if conn is not None:
                try:
                    conn.rollback()
                except Exception:
                    pass
            if isinstance(exc, ErasureRecoveryError):
                raise
            if isinstance(exc, ErasureOperationError):
                raise ErasureRecoveryError(exc.code) from None
            raise ErasureRecoveryError("bundle_replay_failed") from exc
        finally:
            if conn is not None:
                self._release(conn, cur)
