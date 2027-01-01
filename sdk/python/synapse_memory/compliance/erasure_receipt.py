"""Strict, PII-minimized Ed25519 erasure receipt signing and verification.

The receipt schema intentionally uses only fixed ASCII object keys, strings,
booleans/null, arrays, and safe-range integers. Its canonical JSON encoding is
therefore the RFC 8785 profile for this constrained schema; floating-point
values and arbitrary extension fields are rejected.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Mapping, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring

_SIGNING_KEY_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_PAYLOAD_KEYS_V1 = {
    "schema_version", "receipt_id", "subject_ref", "requested_at",
    "completed_at", "status", "targets", "exclusions", "error_codes",
    "previous_receipt_hash",
}
_PAYLOAD_KEYS_V2 = _PAYLOAD_KEYS_V1 | {"tenant_ref"}
_PAYLOAD_KEYS_V3 = _PAYLOAD_KEYS_V2
_PAYLOAD_KEYS_V4 = _PAYLOAD_KEYS_V3 | {"subject_refs_sha256"}
_PAYLOAD_KEYS_V5 = _PAYLOAD_KEYS_V4 | {"tombstone_ref"}
_TENANT_REF_RE = re.compile(r"^tr1:[a-f0-9]{64}$")
_MEMORY_TARGET_KEYS = {
    "target", "status", "attempted_count", "deleted_count", "remaining_count",
}
_MEMORY_TARGET_KEYS_V3 = _MEMORY_TARGET_KEYS | {
    "lineage_references_removed", "remaining_lineage_references",
}
_TRACE_TARGET_KEYS = {
    "target", "status", "attempted_events", "updated_events",
    "evidence_removed", "lineage_references_removed", "remaining_hits",
}
_ALLOWED_ERROR_CODES = {
    "storage_unavailable", "trace_metadata_invalid", "verification_failed",
    "receipt_persistence_failed", "trace_attribution_unverifiable",
    "subject_reference_key_version_missing", "operation_failed",
}
_ALLOWED_EXCLUSIONS = {
    "backups", "external_processors", "replicas", "model_weights",
    "application_logs", "infrastructure_snapshots", "unclassified_legacy_records",
}


class ReceiptVerificationError(ValueError):
    """Raised when a receipt is malformed or its signature is invalid."""


def _signature_message(canonical_payload: bytes, key_id: str) -> bytes:
    """Bind the signing-key identifier to the signed receipt envelope."""
    return (
        b"synapse-memory:erasure-receipt:v1" + bytes((0,))
        + key_id.encode("ascii")
        + bytes((0,))
        + canonical_payload
    )


def _raw_ed25519_public_bytes(public_key: Ed25519PublicKey) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate key IDs instead of silently accepting the last value."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate verification key ID")
        result[key] = value
    return result


class ErasureReceiptSigner:
    """Hold one Ed25519 signing key; signing keys are separate from HMAC keys."""

    def __init__(
        self,
        key_id: str,
        private_key: Ed25519PrivateKey,
        verification_keys: Optional[Mapping[str, Ed25519PublicKey]] = None,
    ) -> None:
        if not isinstance(key_id, str) or not _SIGNING_KEY_ID_RE.fullmatch(key_id):
            raise ValueError("signing key ID must be a safe 1-128 character identifier")
        if not isinstance(private_key, Ed25519PrivateKey):
            raise TypeError("private_key must be an Ed25519PrivateKey")
        if verification_keys is not None and not isinstance(verification_keys, Mapping):
            raise TypeError(
                "verification_keys must map key IDs to Ed25519 public keys"
            )

        self.key_id = key_id
        self._private_key = private_key
        self._verification_keys: dict[str, Ed25519PublicKey] = {}

        active_public_key = private_key.public_key()
        for historical_key_id, public_key in (verification_keys or {}).items():
            if (
                not isinstance(historical_key_id, str)
                or not _SIGNING_KEY_ID_RE.fullmatch(historical_key_id)
            ):
                raise ValueError(
                    "verification key IDs must be safe 1-128 character identifiers"
                )
            if not isinstance(public_key, Ed25519PublicKey):
                raise TypeError(
                    "verification key values must be Ed25519PublicKey instances"
                )
            self._verification_keys[historical_key_id] = public_key

        configured_active = self._verification_keys.get(key_id)
        if configured_active is not None and (
            _raw_ed25519_public_bytes(configured_active)
            != _raw_ed25519_public_bytes(active_public_key)
        ):
            raise ValueError(
                "active signing key ID conflicts with its configured verification key"
            )
        self._verification_keys[key_id] = active_public_key

    def public_key_for(self, key_id: str) -> Ed25519PublicKey:
        """Resolve a receipt's verification key by its signed key identifier."""
        if not isinstance(key_id, str) or not _SIGNING_KEY_ID_RE.fullmatch(key_id):
            raise ReceiptVerificationError("invalid receipt signing key ID")
        public_key = self._verification_keys.get(key_id)
        if public_key is None:
            raise ReceiptVerificationError(
                "receipt signing key is not configured for verification"
            )
        return public_key

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "ErasureReceiptSigner":
        """Load a base64-encoded 32-byte Ed25519 private seed from explicit config."""
        env = os.environ if environ is None else environ
        key_id = env.get("SYNAPSE_ERASURE_SIGNING_KEY_ID", "")
        encoded = env.get("SYNAPSE_ERASURE_SIGNING_KEY", "")
        if not key_id or not encoded:
            raise RuntimeError(
                "SYNAPSE_ERASURE_SIGNING_KEY_ID and SYNAPSE_ERASURE_SIGNING_KEY are required"
            )
        try:
            raw = base64.b64decode(encoded, validate=True)
            private_key = Ed25519PrivateKey.from_private_bytes(raw)
        except (ValueError, TypeError) as exc:
            raise RuntimeError(
                "SYNAPSE_ERASURE_SIGNING_KEY must be base64 for a 32-byte Ed25519 private seed"
            ) from exc

        verification_keys: dict[str, Ed25519PublicKey] = {}
        encoded_verification_keys = env.get("SYNAPSE_ERASURE_VERIFY_KEYS", "").strip()
        if encoded_verification_keys:
            try:
                if len(encoded_verification_keys) > 32768:
                    raise ValueError("verification key set exceeds 32 KiB")
                parsed = json.loads(
                    encoded_verification_keys,
                    object_pairs_hook=_reject_duplicate_json_keys,
                )
                if not isinstance(parsed, dict) or len(parsed) > 128:
                    raise ValueError(
                        "verification key set must be an object of at most 128 entries"
                    )
                for verify_key_id, public_key_b64 in parsed.items():
                    if (
                        not isinstance(verify_key_id, str)
                        or not _SIGNING_KEY_ID_RE.fullmatch(verify_key_id)
                        or not isinstance(public_key_b64, str)
                    ):
                        raise ValueError("verification key set contains an invalid entry")
                    public_key_bytes = base64.b64decode(public_key_b64, validate=True)
                    if len(public_key_bytes) != 32:
                        raise ValueError("Ed25519 public keys must contain exactly 32 bytes")
                    verification_keys[verify_key_id] = Ed25519PublicKey.from_public_bytes(
                        public_key_bytes
                    )
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                raise RuntimeError(
                    "SYNAPSE_ERASURE_VERIFY_KEYS must be a JSON object mapping safe key IDs "
                    "to base64-encoded 32-byte Ed25519 public keys"
                ) from exc

        return cls(key_id, private_key, verification_keys=verification_keys)

    def public_key_bytes(self) -> bytes:
        return _raw_ed25519_public_bytes(self._private_key.public_key())

    def sign(self, payload: Mapping[str, Any]) -> dict:
        """Validate and sign one receipt payload."""
        canonical = canonicalize_receipt_payload(payload)
        digest = hashlib.sha256(canonical).hexdigest()
        signature = self._private_key.sign(_signature_message(canonical, self.key_id))
        return {
            "payload": dict(payload),
            "payload_sha256": digest,
            "signature_algorithm": "Ed25519",
            "signing_key_id": self.key_id,
            "signature": base64.b64encode(signature).decode("ascii"),
        }


def _require_exact_keys(value: Mapping[str, Any], expected: set, name: str) -> None:
    if not isinstance(value, Mapping) or set(value.keys()) != expected:
        raise ValueError(f"{name} has missing or unsupported fields")


def _validate_timestamp(value: Any, field: str) -> None:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError(f"{field} must be an ISO-8601 UTC timestamp ending in Z")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid ISO-8601 UTC timestamp") from exc
    if parsed.utcoffset() is None:
        raise ValueError(f"{field} must include a UTC offset")


def validate_receipt_payload(payload: Mapping[str, Any]) -> None:
    """Validate the complete fixed receipt schema before canonicalization."""
    if not isinstance(payload, Mapping):
        raise ValueError("receipt payload must be an object")
    version = payload.get("schema_version")
    expected_keys = (
        _PAYLOAD_KEYS_V1 if version == 1
        else _PAYLOAD_KEYS_V2 if version == 2
        else _PAYLOAD_KEYS_V3 if version == 3
        else _PAYLOAD_KEYS_V4 if version == 4
        else _PAYLOAD_KEYS_V5 if version == 5
        else None
    )
    if expected_keys is None or isinstance(version, bool):
        raise ValueError("unsupported receipt schema_version")
    _require_exact_keys(payload, expected_keys, "receipt payload")
    if version in {2, 3, 4, 5} and (
        not isinstance(payload["tenant_ref"], str)
        or not _TENANT_REF_RE.fullmatch(payload["tenant_ref"])
    ):
        raise ValueError("tenant_ref must be a versioned pseudonymous tenant binding")
    if version in {4, 5} and (
        not isinstance(payload["subject_refs_sha256"], str)
        or not _SHA256_RE.fullmatch(payload["subject_refs_sha256"])
    ):
        raise ValueError("subject_refs_sha256 must be a lowercase SHA-256 digest")
    if version == 5 and (
        not isinstance(payload["tombstone_ref"], str)
        or not SubjectReferenceKeyring.is_tombstone_reference(payload["tombstone_ref"])
    ):
        raise ValueError("tombstone_ref must be a versioned HMAC tombstone reference")
    receipt_id = payload["receipt_id"]
    if not isinstance(receipt_id, str) or not re.fullmatch(r"ers_[a-f0-9]{32}", receipt_id):
        raise ValueError("receipt_id must be a generated erasure receipt identifier")
    if not SubjectReferenceKeyring.is_reference(payload["subject_ref"]):
        raise ValueError("subject_ref must be a versioned HMAC reference")
    _validate_timestamp(payload["requested_at"], "requested_at")
    _validate_timestamp(payload["completed_at"], "completed_at")
    if not isinstance(payload["status"], str) or payload["status"] not in {"COMPLETED", "PARTIAL"}:
        raise ValueError("status must be COMPLETED or PARTIAL")
    previous = payload["previous_receipt_hash"]
    if previous is not None and (
        not isinstance(previous, str) or not _SHA256_RE.fullmatch(previous)
    ):
        raise ValueError("previous_receipt_hash must be null or a SHA-256 digest")

    targets = payload["targets"]
    if not isinstance(targets, list) or len(targets) != 2:
        raise ValueError("targets must contain memory_store and agent_run_evidence")
    seen = set()
    for target in targets:
        if not isinstance(target, Mapping):
            raise ValueError("each target must be an object")
        name = target.get("target")
        count_keys: tuple[str, ...]
        if name == "memory_store":
            if version in {3, 4, 5}:
                _require_exact_keys(target, _MEMORY_TARGET_KEYS_V3, "memory_store target")
                count_keys = (
                    "attempted_count", "deleted_count", "remaining_count",
                    "lineage_references_removed", "remaining_lineage_references",
                )
            else:
                _require_exact_keys(target, _MEMORY_TARGET_KEYS, "memory_store target")
                count_keys = ("attempted_count", "deleted_count", "remaining_count")
        elif name == "agent_run_evidence":
            _require_exact_keys(target, _TRACE_TARGET_KEYS, "agent_run_evidence target")
            count_keys = (
                "attempted_events", "updated_events", "evidence_removed",
                "lineage_references_removed", "remaining_hits",
            )
        else:
            raise ValueError("receipt contains an unsupported target")
        if name in seen:
            raise ValueError("receipt target names must be unique")
        seen.add(name)
        if not isinstance(target["status"], str) or target["status"] not in {"VERIFIED", "FAILED", "UNAVAILABLE"}:
            raise ValueError("target status is invalid")
        for key in count_keys:
            value = target[key]
            if value is None and target["status"] != "VERIFIED":
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > 9007199254740991:
                raise ValueError(f"{key} must be a non-negative safe integer")
        if target["status"] == "VERIFIED" and any(target[key] is None for key in count_keys):
            raise ValueError("verified targets must include every count and post-check value")
        if target["status"] == "VERIFIED" and name == "memory_store":
            if (
                target["deleted_count"] != target["attempted_count"]
                or target["remaining_count"] != 0
                or (
                    version in {3, 4, 5}
                    and target["remaining_lineage_references"] != 0
                )
            ):
                raise ValueError(
                    "verified memory_store counts must prove complete deletion and clean lineage"
                )
        if target["status"] == "VERIFIED" and name == "agent_run_evidence":
            if (
                target["updated_events"] > target["attempted_events"]
                or target["remaining_hits"] != 0
            ):
                raise ValueError("verified agent_run_evidence counts must prove a clean post-check")
    if seen != {"memory_store", "agent_run_evidence"}:
        raise ValueError("receipt must include both required targets")

    if payload["status"] == "COMPLETED" and any(t["status"] != "VERIFIED" for t in targets):
        raise ValueError("COMPLETED receipts require every target to be VERIFIED")
    error_codes = payload["error_codes"]
    if (
        not isinstance(error_codes, list)
        or any(not isinstance(item, str) or item not in _ALLOWED_ERROR_CODES for item in error_codes)
        or len(set(error_codes)) != len(error_codes)
    ):
        raise ValueError("error_codes must be unique controlled error labels")
    if payload["status"] == "COMPLETED" and error_codes:
        raise ValueError("COMPLETED receipts cannot contain error codes")
    if (
        payload["status"] == "PARTIAL"
        and all(target["status"] == "VERIFIED" for target in targets)
        and not error_codes
    ):
        raise ValueError("PARTIAL receipts must identify an incomplete target or controlled error")

    exclusions = payload["exclusions"]
    if (
        not isinstance(exclusions, list)
        or any(not isinstance(item, str) or item not in _ALLOWED_EXCLUSIONS for item in exclusions)
        or len(set(exclusions)) != len(exclusions)
    ):
        raise ValueError("exclusions must be unique controlled coverage labels")


def subject_reference_set_sha256(subject_refs: Tuple[str, ...]) -> str:
    """Hash the canonical complete set of unique versioned subject references."""
    if (
        not isinstance(subject_refs, (tuple, list))
        or not subject_refs
        or any(
            not isinstance(reference, str)
            or not SubjectReferenceKeyring.is_reference(reference)
            for reference in subject_refs
        )
        or len(set(subject_refs)) != len(subject_refs)
    ):
        raise ValueError("subject reference set must contain unique versioned references")
    canonical = json.dumps(
        sorted(subject_refs),
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8", errors="strict")
    return hashlib.sha256(canonical).hexdigest()


def canonicalize_receipt_payload(payload: Mapping[str, Any]) -> bytes:
    """Return canonical UTF-8 JSON bytes for the constrained receipt schema."""
    validate_receipt_payload(payload)
    try:
        encoded = json.dumps(
            dict(payload),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        return encoded.encode("utf-8", errors="strict")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ValueError("receipt payload is not in the supported canonical JSON profile") from exc


def build_receipt_payload(
    *,
    tenant_ref: str,
    subject_ref: str,
    status: str,
    memory_target: Mapping[str, Any],
    trace_target: Mapping[str, Any],
    previous_receipt_hash: Optional[str],
    requested_at: Optional[datetime] = None,
    completed_at: Optional[datetime] = None,
    receipt_id: Optional[str] = None,
    exclusions: Tuple[str, ...] = (
        "backups", "external_processors", "replicas", "model_weights",
        "application_logs", "infrastructure_snapshots", "unclassified_legacy_records",
    ),
    error_codes: Tuple[str, ...] = (),
    subject_refs_sha256: Optional[str] = None,
    tombstone_ref: Optional[str] = None,
) -> dict:
    """Build a strict receipt payload from verified operation results."""
    now = datetime.now(timezone.utc)
    requested = requested_at or now
    completed = completed_at or now

    def timestamp(value: datetime) -> str:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("receipt timestamps must be timezone-aware")
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")

    payload = {
        "schema_version": (
            5 if subject_refs_sha256 is not None and tombstone_ref is not None
            else 4 if subject_refs_sha256 is not None
            else 3
        ),
        "receipt_id": receipt_id or ("ers_" + uuid.uuid4().hex),
        "tenant_ref": tenant_ref,
        "subject_ref": subject_ref,
        "requested_at": timestamp(requested),
        "completed_at": timestamp(completed),
        "status": status,
        "targets": [dict(memory_target), dict(trace_target)],
        "exclusions": list(exclusions),
        "error_codes": list(error_codes),
        "previous_receipt_hash": previous_receipt_hash,
    }
    if subject_refs_sha256 is not None:
        payload["subject_refs_sha256"] = subject_refs_sha256
    if tombstone_ref is not None:
        payload["tombstone_ref"] = tombstone_ref
    validate_receipt_payload(payload)
    return payload


def verify_signed_receipt(
    receipt: Mapping[str, Any],
    public_key: Ed25519PublicKey,
    *,
    expected_previous_hash: Optional[str] = None,
    expected_tenant_ref: Optional[str] = None,
) -> str:
    """Verify schema, digest, signature, and optional tenant and chain binding.

    Returns the verified payload SHA-256 digest (the receipt's chain hash).
    """
    envelope_keys = {
        "payload", "payload_sha256", "signature_algorithm",
        "signing_key_id", "signature",
    }
    _require_exact_keys(receipt, envelope_keys, "receipt envelope")
    if receipt["signature_algorithm"] != "Ed25519":
        raise ReceiptVerificationError("unsupported receipt signature algorithm")
    key_id = receipt["signing_key_id"]
    if not isinstance(key_id, str) or not _SIGNING_KEY_ID_RE.fullmatch(key_id):
        raise ReceiptVerificationError("invalid signing key ID")
    try:
        canonical = canonicalize_receipt_payload(receipt["payload"])
        digest = hashlib.sha256(canonical).hexdigest()
        if not isinstance(receipt["payload_sha256"], str) or not hmac_compare(
            digest, receipt["payload_sha256"]
        ):
            raise ReceiptVerificationError("receipt payload digest does not match")
        signature = base64.b64decode(receipt["signature"], validate=True)
        public_key.verify(signature, _signature_message(canonical, key_id))
    except InvalidSignature as exc:
        raise ReceiptVerificationError("receipt signature is invalid") from exc
    except (ValueError, TypeError, KeyError) as exc:
        if isinstance(exc, ReceiptVerificationError):
            raise
        raise ReceiptVerificationError("receipt is malformed") from exc

    payload = receipt["payload"]
    if expected_tenant_ref is not None:
        if not isinstance(expected_tenant_ref, str) or not _TENANT_REF_RE.fullmatch(expected_tenant_ref):
            raise ReceiptVerificationError("expected tenant reference is invalid")
        if payload["schema_version"] not in {2, 3, 4, 5}:
            raise ReceiptVerificationError(
                "legacy schema-v1 receipt does not contain a verifiable tenant binding"
            )
        if payload["tenant_ref"] != expected_tenant_ref:
            raise ReceiptVerificationError("receipt tenant reference does not match the expected tenant")

    previous = payload["previous_receipt_hash"]
    if expected_previous_hash is not None and previous != expected_previous_hash:
        raise ReceiptVerificationError("receipt chain link does not match the expected previous hash")
    return digest


def hmac_compare(left: str, right: str) -> bool:
    """Constant-time compare for fixed-length hexadecimal digests."""
    import hmac

    return hmac.compare_digest(left, right)
