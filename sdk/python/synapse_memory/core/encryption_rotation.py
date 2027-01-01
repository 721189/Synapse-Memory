"""Failure-safe content encryption key rotation for memory stores.

The caller must deploy the same ordered keyring to every writer before running
this maintenance operation: new primary key first, all legacy keys afterward.
The operation re-encrypts SQLite content and embeddings, or PostgreSQL content.
PostgreSQL's content_plain search projection and vector column are intentionally
not encrypted by the current storage design and are not changed here.
"""

import re
from dataclasses import dataclass
from typing import Any, Optional


_TENANT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_PG_ROLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_MIN_BATCH_SIZE = 1
_MAX_BATCH_SIZE = 1000


class EncryptionRotationError(RuntimeError):
    """A rotation batch failed and was rolled back where possible."""


@dataclass(frozen=True)
class EncryptionRotationReport:
    backend: str
    tenant_id: Optional[str]
    active_key_fingerprint: str
    dry_run: bool
    scanned_records: int
    reencrypted_fields: int
    already_active_fields: int
    batches_processed: int


def _validate_batch_size(batch_size: int) -> int:
    if (
        not isinstance(batch_size, int)
        or isinstance(batch_size, bool)
        or not _MIN_BATCH_SIZE <= batch_size <= _MAX_BATCH_SIZE
    ):
        raise ValueError(
            f"batch_size must be an integer between {_MIN_BATCH_SIZE} and {_MAX_BATCH_SIZE}"
        )
    return batch_size


def _assert_postgres_runtime_role(cur: Any, store: Any) -> None:
    """Reject maintenance connections that can bypass the database tenant boundary."""
    runtime_role = getattr(store, "runtime_role", None)
    admin_role = getattr(store, "admin_role", None)
    if (
        not isinstance(runtime_role, str)
        or _PG_ROLE_RE.fullmatch(runtime_role) is None
        or runtime_role == admin_role
    ):
        raise EncryptionRotationError(
            "PostgreSQL rotation requires distinct configured runtime and migration roles."
        )

    cur.execute("SELECT session_user, current_user")
    identity = cur.fetchone()
    if (
        not identity
        or identity[0] != runtime_role
        or identity[1] != runtime_role
    ):
        raise EncryptionRotationError(
            "PostgreSQL rotation must connect directly as the configured runtime role."
        )

    cur.execute(
        "SELECT r.rolsuper, r.rolbypassrls, r.rolcreaterole, r.rolcreatedb, "
        "r.rolinherit, r.rolreplication, EXISTS ("
        "SELECT 1 FROM pg_catalog.pg_auth_members m WHERE m.member = r.oid) "
        "FROM pg_catalog.pg_roles r WHERE r.rolname = %s",
        (runtime_role,),
    )
    attributes = cur.fetchone()
    if attributes is None or any(bool(value) for value in attributes):
        raise EncryptionRotationError(
            "PostgreSQL rotation runtime role must be non-superuser, NOBYPASSRLS, "
            "NOINHERIT, non-replicating, non-privileged and have no role memberships."
        )

    cur.execute(
        "SELECT tableowner FROM pg_catalog.pg_tables "
        "WHERE schemaname = 'public' AND tablename = 'memories'"
    )
    owner = cur.fetchone()
    if owner is None or owner[0] == runtime_role:
        raise EncryptionRotationError(
            "PostgreSQL rotation runtime role must not own public.memories."
        )


def _get_provider(store: Any) -> Any:
    provider = getattr(store, "encryption_provider", None)
    if provider is None or not callable(getattr(provider, "reencrypt", None)):
        raise ValueError(
            "The store must use a FernetEncryptionProvider with ordered keyring support."
        )
    fingerprints = getattr(provider, "key_fingerprints", None)
    if not fingerprints:
        raise ValueError("The configured encryption provider has no active key fingerprint.")
    return provider


def _rotate_field(provider: Any, ciphertext: Any) -> tuple[str, bool]:
    if not isinstance(ciphertext, str):
        raise EncryptionRotationError(
            "A stored encrypted field is not text; the batch cannot be safely rotated."
        )
    try:
        updated, changed = provider.reencrypt(ciphertext)
    except Exception:
        raise EncryptionRotationError(
            "A stored encrypted field could not be decrypted by the configured keyring; "
            "the current batch was not committed."
        ) from None
    if not isinstance(updated, str) or not isinstance(changed, bool):
        raise EncryptionRotationError(
            "The encryption provider returned an invalid re-encryption result."
        )
    return updated, changed


def rotate_sqlite_store(
    store: Any,
    *,
    tenant_id: Optional[str] = None,
    batch_size: int = 100,
    dry_run: bool = True,
) -> EncryptionRotationReport:
    """Rotate SQLite memory content and embedding ciphertext in bounded batches.

    If tenant_id is omitted, the operation covers all SQLite tenants. The CLI
    requires an explicit all-tenants acknowledgement for that scope; callers
    using this function directly are responsible for scope selection.
    """
    batch_size = _validate_batch_size(batch_size)
    if tenant_id is not None and (
        not isinstance(tenant_id, str) or _TENANT_ID_RE.fullmatch(tenant_id) is None
    ):
        raise ValueError("tenant_id must be a valid 1-128 character tenant identifier.")

    provider = _get_provider(store)
    database_path = str(getattr(store, "db_path", ""))
    if not database_path:
        raise ValueError("The supplied store is not a configured SQLite memory store.")

    scanned_records = 0
    reencrypted_fields = 0
    already_active_fields = 0
    batches_processed = 0
    last_id: Optional[str] = None

    while True:
        conn = store._get_connection()
        batch_scanned = 0
        batch_reencrypted = 0
        batch_already_active = 0
        try:
            conn.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
            params: list[Any] = []
            clauses: list[str] = []
            if tenant_id is not None:
                clauses.append("tenant_id = ?")
                params.append(tenant_id)
            if last_id is not None:
                clauses.append("id > ?")
                params.append(last_id)
            query = (
                "SELECT id, tenant_id, content, embedding FROM memories"
                + (" WHERE " + " AND ".join(clauses) if clauses else "")
                + " ORDER BY id ASC LIMIT ?"
            )
            params.append(batch_size)
            rows = conn.execute(query, tuple(params)).fetchall()

            if not rows:
                conn.rollback()
                break

            for row in rows:
                memory_id = row[0]
                row_tenant = row[1]
                old_content = row[2]
                old_embedding = row[3]
                new_content, content_changed = _rotate_field(provider, old_content)
                new_embedding, embedding_changed = _rotate_field(
                    provider, old_embedding
                )
                batch_scanned += 1
                batch_reencrypted += int(content_changed) + int(embedding_changed)
                batch_already_active += int(not content_changed) + int(not embedding_changed)

                if not dry_run and (content_changed or embedding_changed):
                    cursor = conn.execute(
                        "UPDATE memories SET content = ?, embedding = ? "
                        "WHERE id = ? AND tenant_id = ? AND content = ? AND embedding = ?",
                        (
                            new_content,
                            new_embedding,
                            memory_id,
                            row_tenant,
                            old_content,
                            old_embedding,
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise EncryptionRotationError(
                            "A memory row changed during rotation; "
                            "the current batch was rolled back."
                        )

            if dry_run:
                conn.rollback()
            else:
                conn.commit()

            scanned_records += batch_scanned
            reencrypted_fields += batch_reencrypted
            already_active_fields += batch_already_active
            batches_processed += 1
            last_id = str(rows[-1][0])
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            if isinstance(exc, EncryptionRotationError):
                raise
            raise EncryptionRotationError(
                "SQLite encryption rotation failed; the current batch was rolled back. "
                "Previously committed batches can be safely resumed."
            ) from None
        finally:
            if database_path != ":memory:":
                try:
                    conn.close()
                except Exception:
                    pass

    return EncryptionRotationReport(
        backend="sqlite",
        tenant_id=tenant_id,
        active_key_fingerprint=provider.key_fingerprints[0],
        dry_run=dry_run,
        scanned_records=scanned_records,
        reencrypted_fields=reencrypted_fields,
        already_active_fields=already_active_fields,
        batches_processed=batches_processed,
    )


def rotate_postgres_tenant(
    store: Any,
    *,
    tenant_id: str,
    batch_size: int = 100,
    dry_run: bool = True,
) -> EncryptionRotationReport:
    """Rotate encrypted PostgreSQL memory content for exactly one tenant.

    Uses the store's runtime database connection and signed transaction-bound
    tenant context. It deliberately does not request a cross-tenant RLS bypass.
    The PostgreSQL vector and content_plain search projection are not encrypted
    fields in the current schema and are not modified by this operation.
    """
    batch_size = _validate_batch_size(batch_size)
    if not isinstance(tenant_id, str) or _TENANT_ID_RE.fullmatch(tenant_id) is None:
        raise ValueError("A valid tenant_id is required for PostgreSQL key rotation.")
    provider = _get_provider(store)
    if not getattr(store, "_connected", False):
        raise ValueError(
            "PostgreSQL key rotation requires a connected store using the runtime DSN."
        )

    scanned_records = 0
    reencrypted_fields = 0
    already_active_fields = 0
    batches_processed = 0
    last_id: Optional[str] = None

    while True:
        conn = store._get_connection()
        batch_scanned = 0
        batch_reencrypted = 0
        batch_already_active = 0
        try:
            with conn.cursor() as cur:
                _assert_postgres_runtime_role(cur, store)
                store._set_tenant_context(cur, tenant_id)
                params: list[Any] = [tenant_id]
                query = (
                    "SELECT id, content FROM public.memories "
                    "WHERE tenant_id = %s"
                )
                if last_id is not None:
                    query += ' AND id COLLATE "C" > %s'
                    params.append(last_id)
                query += ' ORDER BY id COLLATE "C" ASC LIMIT %s FOR UPDATE'
                params.append(batch_size)
                cur.execute(query, tuple(params))
                rows = cur.fetchall()

                if not rows:
                    conn.rollback()
                    break

                for memory_id, old_content in rows:
                    new_content, changed = _rotate_field(provider, old_content)
                    batch_scanned += 1
                    if changed:
                        batch_reencrypted += 1
                    else:
                        batch_already_active += 1

                    if not dry_run and changed:
                        cur.execute(
                            "UPDATE public.memories SET content = %s "
                            "WHERE tenant_id = %s AND id = %s AND content = %s",
                            (new_content, tenant_id, memory_id, old_content),
                        )
                        if cur.rowcount != 1:
                            raise EncryptionRotationError(
                                "A memory row changed during rotation; "
                                "the current batch was rolled back."
                            )

            if dry_run:
                conn.rollback()
            else:
                conn.commit()

            scanned_records += batch_scanned
            reencrypted_fields += batch_reencrypted
            already_active_fields += batch_already_active
            batches_processed += 1
            last_id = str(rows[-1][0])
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            if isinstance(exc, EncryptionRotationError):
                raise
            raise EncryptionRotationError(
                "PostgreSQL encryption rotation failed; the current batch was rolled back. "
                "Previously committed batches can be safely resumed."
            ) from None
        finally:
            store._return_connection(conn)

    return EncryptionRotationReport(
        backend="postgres",
        tenant_id=tenant_id,
        active_key_fingerprint=provider.key_fingerprints[0],
        dry_run=dry_run,
        scanned_records=scanned_records,
        reencrypted_fields=reencrypted_fields,
        already_active_fields=already_active_fields,
        batches_processed=batches_processed,
    )
