"""Explicitly authorized, compare-and-swap migration of confirmed legacy plaintext.

This is deliberately separate from key rotation. A failed decrypt is never
sufficient evidence that a value is plaintext: each candidate must be named
in an operator-reviewed manifest with a content hash and evidence reference.
"""

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from .encryption_rotation import (
    EncryptionRotationError,
    _assert_postgres_runtime_role,
    _get_provider,
    _validate_batch_size,
    _TENANT_ID_RE,
)


_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_EVIDENCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/#-]{0,255}$")


class LegacyPlaintextReconciliationError(RuntimeError):
    """A reviewed legacy-plaintext migration could not safely proceed."""


@dataclass(frozen=True)
class LegacyPlaintextReconciliationReport:
    backend: str
    tenant_id: str
    active_key_fingerprint: str
    dry_run: bool
    candidates: int
    eligible: int
    encrypted: int
    batches_processed: int


def _validate_manifest(
    manifest: Sequence[Mapping[str, Any]], tenant_id: str
) -> list[dict[str, str]]:
    if not isinstance(manifest, Sequence) or isinstance(manifest, (str, bytes)):
        raise ValueError("manifest must be a sequence of reviewed candidate records")
    if not isinstance(tenant_id, str) or _TENANT_ID_RE.fullmatch(tenant_id) is None:
        raise ValueError("A valid tenant_id is required.")
    if not manifest:
        raise ValueError("manifest must contain at least one reviewed candidate.")
    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in manifest:
        if not isinstance(item, Mapping):
            raise ValueError("Every manifest entry must be an object.")
        memory_id = item.get("id")
        expected_hash = item.get("expected_content_sha256")
        evidence_ref = item.get("evidence_ref")
        if not isinstance(memory_id, str) or not memory_id or len(memory_id) > 128:
            raise ValueError("Every manifest entry requires a valid memory id.")
        if memory_id in seen:
            raise ValueError("Duplicate memory ids are not permitted in the manifest.")
        if not isinstance(expected_hash, str) or _SHA256_RE.fullmatch(expected_hash) is None:
            raise ValueError("Every manifest entry requires a lowercase SHA-256 content hash.")
        if not isinstance(evidence_ref, str) or _EVIDENCE_RE.fullmatch(evidence_ref) is None:
            raise ValueError("Every manifest entry requires a non-empty evidence reference.")
        seen.add(memory_id)
        normalized.append({
            "id": memory_id,
            "expected_content_sha256": expected_hash,
            "evidence_ref": evidence_ref,
        })
    return normalized


def _require_confirmed_plaintext(provider: Any, content: Any, expected_hash: str) -> str:
    if not isinstance(content, str):
        raise LegacyPlaintextReconciliationError(
            "Candidate content is not text; no data was changed."
        )
    actual_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    if actual_hash != expected_hash:
        raise LegacyPlaintextReconciliationError(
            "Candidate content changed since evidence collection; no data was changed."
        )
    try:
        provider.decrypt(content)
    except ValueError:
        # This is only a necessary condition. The reviewed manifest is the
        # operator's provenance assertion; failed decryption alone is not proof.
        return content
    raise LegacyPlaintextReconciliationError(
        "Candidate is decryptable with the configured keyring; use key rotation instead."
    )


def reconcile_sqlite_legacy_plaintext(
    store: Any,
    *,
    tenant_id: str,
    manifest: Sequence[Mapping[str, Any]],
    batch_size: int = 100,
    dry_run: bool = True,
    audit_writer: Callable[[Any, Mapping[str, str]], None] | None = None,
    expected_active_key_fingerprint: str | None = None,
) -> LegacyPlaintextReconciliationReport:
    """Encrypt only manifest-approved SQLite content with hash/CAS protection.

    Apply requires an audit_writer that writes the supplied metadata using the
    same transaction connection. The callback must not commit independently.
    """
    batch_size = _validate_batch_size(batch_size)
    entries = _validate_manifest(manifest, tenant_id)
    provider = _get_provider(store)
    if not dry_run and not callable(audit_writer):
        raise ValueError("Apply requires a transaction-bound durable audit_writer.")
    if not dry_run and (
        not isinstance(expected_active_key_fingerprint, str)
        or not hmac.compare_digest(
            expected_active_key_fingerprint, provider.active_key_fingerprint
        )
    ):
        raise ValueError("Apply requires the active key fingerprint from the reviewed dry run.")
    if not getattr(store, "db_path", None):
        raise ValueError("A configured SQLite store is required.")
    eligible = 0
    encrypted = 0
    batches = 0
    for offset in range(0, len(entries), batch_size):
        batch = entries[offset:offset + batch_size]
        conn = store._get_connection()
        try:
            conn.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
            for item in batch:
                row = conn.execute(
                    "SELECT content FROM memories WHERE id = ? AND tenant_id = ?",
                    (item["id"], tenant_id),
                ).fetchone()
                if row is None:
                    raise LegacyPlaintextReconciliationError(
                        "A reviewed candidate is missing or outside the selected tenant."
                    )
                plaintext = _require_confirmed_plaintext(
                    provider, row[0], item["expected_content_sha256"]
                )
                ciphertext = provider.encrypt(plaintext)
                if not dry_run:
                    updated = conn.execute(
                        "UPDATE memories SET content = ? "
                        "WHERE id = ? AND tenant_id = ? AND content = ?",
                        (ciphertext, item["id"], tenant_id, plaintext),
                    )
                    if updated.rowcount != 1:
                        raise LegacyPlaintextReconciliationError(
                            "A candidate changed during reconciliation; batch rolled back."
                        )
                    assert audit_writer is not None
                    audit_writer(conn, {
                        "operation": "legacy_plaintext_encrypted",
                        "tenant_id": tenant_id,
                        "memory_id": item["id"],
                        "evidence_ref": item["evidence_ref"],
                        "active_key_fingerprint": provider.key_fingerprints[0],
                    })
                eligible += 1
                encrypted += int(not dry_run)
            if dry_run:
                conn.rollback()
            else:
                conn.commit()
            batches += 1
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            if isinstance(exc, LegacyPlaintextReconciliationError):
                raise
            raise LegacyPlaintextReconciliationError(
                "SQLite legacy-plaintext reconciliation failed; current batch rolled back."
            ) from None
        finally:
            if getattr(store, "db_path", None) != ":memory:":
                conn.close()
    return LegacyPlaintextReconciliationReport(
        backend="sqlite", tenant_id=tenant_id,
        active_key_fingerprint=provider.key_fingerprints[0],
        dry_run=dry_run, candidates=len(entries), eligible=eligible,
        encrypted=encrypted, batches_processed=batches,
    )


def reconcile_postgres_legacy_plaintext(
    store: Any,
    *,
    tenant_id: str,
    manifest: Sequence[Mapping[str, Any]],
    batch_size: int = 100,
    dry_run: bool = True,
    audit_writer: Callable[[Any, Mapping[str, str]], None] | None = None,
    expected_active_key_fingerprint: str | None = None,
) -> LegacyPlaintextReconciliationReport:
    """Encrypt manifest-approved PostgreSQL content under signed tenant RLS.

    Apply requires an audit_writer that writes through the transaction cursor.
    The callback must not commit independently.
    """
    batch_size = _validate_batch_size(batch_size)
    entries = _validate_manifest(manifest, tenant_id)
    provider = _get_provider(store)
    if not dry_run and not callable(audit_writer):
        raise ValueError("Apply requires a transaction-bound durable audit_writer.")
    if not dry_run and (
        not isinstance(expected_active_key_fingerprint, str)
        or not hmac.compare_digest(
            expected_active_key_fingerprint, provider.active_key_fingerprint
        )
    ):
        raise ValueError("Apply requires the active key fingerprint from the reviewed dry run.")
    if not getattr(store, "_connected", False):
        raise ValueError("A connected PostgreSQL runtime store is required.")
    eligible = 0
    encrypted = 0
    batches = 0
    for offset in range(0, len(entries), batch_size):
        batch = entries[offset:offset + batch_size]
        conn = store._get_connection()
        try:
            with conn.cursor() as cur:
                _assert_postgres_runtime_role(cur, store)
                store._set_tenant_context(cur, tenant_id)
                for item in batch:
                    cur.execute(
                        "SELECT content FROM public.memories "
                        "WHERE tenant_id = %s AND id = %s FOR UPDATE",
                        (tenant_id, item["id"]),
                    )
                    row = cur.fetchone()
                    if row is None:
                        raise LegacyPlaintextReconciliationError(
                            "A reviewed candidate is missing or outside the selected tenant."
                        )
                    plaintext = _require_confirmed_plaintext(
                        provider, row[0], item["expected_content_sha256"]
                    )
                    ciphertext = provider.encrypt(plaintext)
                    if not dry_run:
                        cur.execute(
                            "UPDATE public.memories SET content = %s "
                            "WHERE tenant_id = %s AND id = %s AND content = %s",
                            (ciphertext, tenant_id, item["id"], plaintext),
                        )
                        if cur.rowcount != 1:
                            raise LegacyPlaintextReconciliationError(
                                "A candidate changed during reconciliation; batch rolled back."
                            )
                        assert audit_writer is not None
                        audit_writer(cur, {
                            "operation": "legacy_plaintext_encrypted",
                            "tenant_id": tenant_id,
                            "memory_id": item["id"],
                            "evidence_ref": item["evidence_ref"],
                            "active_key_fingerprint": provider.key_fingerprints[0],
                        })
                    eligible += 1
                    encrypted += int(not dry_run)
            if dry_run:
                conn.rollback()
            else:
                conn.commit()
            batches += 1
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            if isinstance(exc, LegacyPlaintextReconciliationError):
                raise
            if isinstance(exc, EncryptionRotationError):
                raise LegacyPlaintextReconciliationError(
                    "PostgreSQL runtime authorization failed; no data was changed."
                ) from None
            raise LegacyPlaintextReconciliationError(
                "PostgreSQL legacy-plaintext reconciliation failed; current batch rolled back."
            ) from None
        finally:
            store._return_connection(conn)
    return LegacyPlaintextReconciliationReport(
        backend="postgres", tenant_id=tenant_id,
        active_key_fingerprint=provider.key_fingerprints[0],
        dry_run=dry_run, candidates=len(entries), eligible=eligible,
        encrypted=encrypted, batches_processed=batches,
    )


def build_legacy_plaintext_audit_writer(security_manager: Any) -> Callable[[Any, Mapping[str, str]], None]:
    """Bind reconciliation writes to Synapse's transaction-managed auth audit log.

    The reconciliation API passes a SQLite connection or a PostgreSQL cursor.
    PostgreSQL cursors expose their owning connection; the SecurityManager then
    sets the signed auth-RLS context and inserts the audit row on that same
    connection without committing it independently.
    """
    if not bool(getattr(security_manager, "fail_closed", False)):
        raise ValueError("A fail-closed SecurityManager is required for durable reconciliation audit.")
    log_audit = getattr(security_manager, "_log_audit", None)
    if not callable(log_audit):
        raise TypeError("security_manager must provide the transaction-managed audit interface.")

    def write(connection_or_cursor: Any, event: Mapping[str, str]) -> None:
        connection = getattr(connection_or_cursor, "connection", connection_or_cursor)
        metadata = {
            "memory_id": event["memory_id"],
            "evidence_ref": event["evidence_ref"],
            "active_key_fingerprint": event["active_key_fingerprint"],
        }
        log_audit(
            None,
            event["tenant_id"],
            "/internal/encryption/legacy-plaintext-reconciliation",
            "LEGACY_PLAINTEXT_RECONCILIATION",
            "SUCCESS",
            None,
            metadata_json=json.dumps(
                metadata, sort_keys=True, separators=(",", ":"), allow_nan=False
            ),
            connection=connection,
            transaction_managed=True,
        )

    return write
