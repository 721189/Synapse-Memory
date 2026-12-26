"""Tenant-scoped, versioned HMAC references for data subjects.

Raw subject identifiers are accepted only as transient inputs. This module
never persists or logs them; callers must pass only derived references to
storage layers.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import struct
from typing import Mapping, Optional, Tuple

_VERSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_DOMAIN = b"synapse-memory:subject-reference\x00"


class SubjectReferenceConfigurationError(RuntimeError):
    """Raised when subject-reference key material is absent or invalid."""


def _reject_duplicate_json_keys(pairs):
    """Reject ambiguous duplicate subject-reference key-version labels."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate subject-reference key version")
        result[key] = value
    return result


class SubjectReferenceKeyring:
    """Derive deterministic, tenant-bound subject references with HMAC-SHA256.

    The keys mapping uses stable key-version labels. Every key must be at
    least 32 bytes. Keep retired keys available until rows derived with them
    have been migrated or erased; derive_candidates computes a lookup
    reference for every retained version. Durable erasure protection also
    requires a separate, non-rotating tombstone_key of at least 32 bytes.
    """

    def __init__(
        self,
        keys: Mapping[str, bytes],
        current_version: str,
        tombstone_key: Optional[bytes] = None,
    ) -> None:
        if not isinstance(keys, Mapping) or not keys:
            raise ValueError("at least one subject-reference key is required")
        if not isinstance(current_version, str) or not _VERSION_RE.fullmatch(current_version):
            raise ValueError("current_version must be a 1-32 character key-version label")
        normalized = {}
        for version, key in keys.items():
            if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
                raise ValueError("key versions must be 1-32 character alphanumeric labels")
            if not isinstance(key, bytes) or len(key) < 32:
                raise ValueError("each subject-reference key must contain at least 32 bytes")
            normalized[version] = bytes(key)
        if current_version not in normalized:
            raise ValueError("current_version is not present in the configured keyring")
        if tombstone_key is not None and (
            not isinstance(tombstone_key, bytes) or len(tombstone_key) < 32
        ):
            raise ValueError("tombstone_key must contain at least 32 bytes")
        if tombstone_key is not None and any(
            hmac.compare_digest(tombstone_key, key) for key in normalized.values()
        ):
            raise ValueError(
                "tombstone_key must be independent of every subject-reference key"
            )
        self._keys = normalized
        self.current_version = current_version
        # This key is deliberately independent of the rotating subject-ref
        # keyring. It must remain stable for the lifetime of erasure blocks.
        self._tombstone_key = bytes(tombstone_key) if tombstone_key is not None else None

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "SubjectReferenceKeyring":
        """Load a JSON version-to-base64-key map from explicit environment config.

        Required variables:
          SYNAPSE_SUBJECT_REF_KEYS='{"v1":"<base64-encoded-secret>"}'
          SYNAPSE_SUBJECT_REF_CURRENT_VERSION='v1'
          SYNAPSE_SUBJECT_TOMBSTONE_KEY='<base64-encoded-stable-secret>'

        The tombstone key is independent of the rotating subject-ref keys and
        must be backed up and retained for as long as erasure blocks are active.

        There is deliberately no generated or development fallback: using an
        ephemeral key would make later deletion lookups impossible.
        """
        env = os.environ if environ is None else environ
        raw_keys = env.get("SYNAPSE_SUBJECT_REF_KEYS", "")
        current = env.get("SYNAPSE_SUBJECT_REF_CURRENT_VERSION", "")
        if not raw_keys or not current:
            raise SubjectReferenceConfigurationError(
                "SYNAPSE_SUBJECT_REF_KEYS and SYNAPSE_SUBJECT_REF_CURRENT_VERSION are required"
            )
        raw_tombstone_key = env.get("SYNAPSE_SUBJECT_TOMBSTONE_KEY", "")
        if not raw_tombstone_key:
            raise SubjectReferenceConfigurationError(
                "SYNAPSE_SUBJECT_TOMBSTONE_KEY is required for durable erasure protection"
            )
        try:
            if len(raw_keys) > 32768:
                raise ValueError("subject-reference key map exceeds 32 KiB")
            tombstone_key = base64.b64decode(raw_tombstone_key, validate=True)
            encoded = json.loads(
                raw_keys,
                object_pairs_hook=_reject_duplicate_json_keys,
            )
            if not isinstance(encoded, dict) or not encoded or len(encoded) > 128:
                raise ValueError(
                    "key map must be a non-empty JSON object of at most 128 versions"
                )
            decoded = {
                version: base64.b64decode(value, validate=True)
                for version, value in encoded.items()
                if isinstance(value, str)
            }
            if len(decoded) != len(encoded):
                raise ValueError("every key value must be a base64 string")
            return cls(decoded, current, tombstone_key=tombstone_key)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise SubjectReferenceConfigurationError(
                "Subject-reference and tombstone environment keys must be valid base64; "
                "each decoded secret must contain at least 32 bytes"
            ) from exc

    @property
    def key_versions(self) -> Tuple[str, ...]:
        """Configured versions, with the current write version first."""
        return (self.current_version,) + tuple(
            version for version in self._keys if version != self.current_version
        )

    @staticmethod
    def _encode_component(value: str, field_name: str, max_bytes: int) -> bytes:
        if not isinstance(value, str) or not value:
            raise ValueError(f"{field_name} must be a non-empty string")
        try:
            encoded = value.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            raise ValueError(f"{field_name} must be valid UTF-8 text") from exc
        if len(encoded) > max_bytes or b"\x00" in encoded:
            raise ValueError(f"{field_name} is too long or contains a forbidden NUL byte")
        return encoded

    def _derive(self, tenant_id: str, subject_id: str, version: str) -> str:
        tenant = self._encode_component(tenant_id, "tenant_id", 128)
        subject = self._encode_component(subject_id, "subject_id", 1024)
        version_bytes = version.encode("ascii")
        message = (
            _DOMAIN
            + struct.pack("!I", len(version_bytes)) + version_bytes
            + struct.pack("!I", len(tenant)) + tenant
            + struct.pack("!I", len(subject)) + subject
        )
        digest = hmac.new(self._keys[version], message, hashlib.sha256).hexdigest()
        return f"{version}:{digest}"

    def derive(self, tenant_id: str, subject_id: str) -> str:
        """Derive the reference used for new records under the current key."""
        return self._derive(tenant_id, subject_id, self.current_version)

    def derive_candidates(self, tenant_id: str, subject_id: str) -> Tuple[str, ...]:
        """Derive references for all retained versions for deletion lookup."""
        return tuple(
            self._derive(tenant_id, subject_id, version)
            for version in self.key_versions
        )

    def derive_key_fingerprint(self, tenant_id: str, version: str) -> str:
        """Return a stable, tenant-bound fingerprint of one key version's bytes.

        The fingerprint is keyed with the independent tombstone key, so the
        database stores neither the subject-reference secret nor an unkeyed
        hash that could be used to test guesses about operator key material.
        A version label is immutable once bound for a tenant.
        """
        if self._tombstone_key is None:
            raise SubjectReferenceConfigurationError(
                "a stable tombstone key is required for subject-reference key binding"
            )
        if not isinstance(version, str) or version not in self._keys:
            raise ValueError("version must identify a configured subject-reference key")
        tenant = self._encode_component(tenant_id, "tenant_id", 128)
        version_bytes = self._encode_component(version, "key version", 32)
        key = self._keys[version]
        message = (
            b"synapse-memory:subject-ref-key-binding:v1\x00"
            + struct.pack("!I", len(tenant)) + tenant
            + struct.pack("!I", len(version_bytes)) + version_bytes
            + struct.pack("!I", len(key)) + key
        )
        return "kf1:" + hmac.new(
            self._tombstone_key, message, hashlib.sha256
        ).hexdigest()

    def derive_tenant_ref(self, tenant_id: str) -> str:
        """Return a stable, pseudonymous tenant binding for signed receipts."""
        if self._tombstone_key is None:
            raise SubjectReferenceConfigurationError(
                "a stable tombstone key is required for receipt tenant binding"
            )
        tenant = self._encode_component(tenant_id, "tenant_id", 128)
        message = b"synapse-memory:erasure-receipt-tenant\\x00" + struct.pack("!I", len(tenant)) + tenant
        return "tr1:" + hmac.new(self._tombstone_key, message, hashlib.sha256).hexdigest()

    def derive_tombstone_ref(self, tenant_id: str, subject_id: str) -> str:
        """Derive a stable tenant-bound erasure-block reference.

        Unlike ``subject_ref``, this reference never changes during ordinary
        subject-reference key rotation. Its dedicated key must be retained.
        """
        if self._tombstone_key is None:
            raise SubjectReferenceConfigurationError(
                "a stable tombstone key is required for durable erasure protection"
            )
        tenant = self._encode_component(tenant_id, "tenant_id", 128)
        subject = self._encode_component(subject_id, "subject_id", 1024)
        message = (
            b"synapse-memory:subject-erasure-tombstone\x00"
            + struct.pack("!I", len(tenant)) + tenant
            + struct.pack("!I", len(subject)) + subject
        )
        return "t1:" + hmac.new(
            self._tombstone_key, message, hashlib.sha256
        ).hexdigest()

    @staticmethod
    def is_tombstone_reference(value: object) -> bool:
        return bool(
            isinstance(value, str)
            and re.fullmatch(r"t1:[a-f0-9]{64}", value)
        )

    @staticmethod
    def is_reference(value: object) -> bool:
        """Return whether a value has the strict persisted reference format."""
        if not isinstance(value, str):
            return False
        version, separator, digest = value.partition(":")
        return bool(
            separator
            and _VERSION_RE.fullmatch(version)
            and re.fullmatch(r"[a-f0-9]{64}", digest)
        )
