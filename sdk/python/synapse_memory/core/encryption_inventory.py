"""Read-only inventory of encrypted memory fields.

Unreadable values are deliberately reported as ambiguous: the inventory cannot
prove whether they are legacy plaintext, corrupted ciphertext, or ciphertext
whose key is missing. It never emits row identifiers or field contents.
"""
from dataclasses import asdict, dataclass
from typing import Any, Dict, Optional

from .encryption_rotation import (
    _assert_postgres_runtime_role,
    _get_provider,
    _validate_batch_size,
    _TENANT_ID_RE,
)


@dataclass(frozen=True)
class EncryptionInventoryReport:
    backend: str
    tenant_id: Optional[str]
    scanned_records: int
    encrypted_fields: Dict[str, int]
    plaintext_projection_records: int = 0
    projection_matches_content: int = 0
    projection_differs_from_content: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _empty_counts() -> Dict[str, int]:
    return {
        "active_key": 0,
        "fallback_key": 0,
        "unreadable_or_ambiguous": 0,
        "missing": 0,
        "non_text": 0,
    }


def _classify(provider: Any, value: Any, counts: Dict[str, int]) -> None:
    if value is None or value == "":
        counts["missing"] += 1
        return
    if not isinstance(value, str):
        counts["non_text"] += 1
        return
    try:
        _, changed = provider.reencrypt(value)
    except Exception:
        # Do not infer plaintext: this may be corruption or a missing key.
        counts["unreadable_or_ambiguous"] += 1
        return
    counts["fallback_key" if changed else "active_key"] += 1


def inventory_sqlite_store(
    store: Any, *, tenant_id: Optional[str] = None, batch_size: int = 100
) -> EncryptionInventoryReport:
    """Inventory SQLite content/embedding encryption without modifying rows."""
    batch_size = _validate_batch_size(batch_size)
    if tenant_id is not None and (
        not isinstance(tenant_id, str) or _TENANT_ID_RE.fullmatch(tenant_id) is None
    ):
        raise ValueError("tenant_id must be a valid 1-128 character tenant identifier.")
    provider = _get_provider(store)
    counts = _empty_counts()
    scanned = 0
    projection_records = 0
    projection_matches = 0
    projection_differs = 0
    last_id = None
    conn = store._get_connection()
    owns_snapshot = not getattr(conn, "in_transaction", False)
    try:
        if owns_snapshot:
            conn.execute("BEGIN")
        while True:
            clauses: list[str] = []
            params: list[Any] = []
            if tenant_id is not None:
                clauses.append("tenant_id = ?")
                params.append(tenant_id)
            if last_id is not None:
                clauses.append("id > ?")
                params.append(last_id)
            query = (
                "SELECT id, content, embedding, content_plain FROM memories"
                + (" WHERE " + " AND ".join(clauses) if clauses else "")
                + " ORDER BY id ASC LIMIT ?"
            )
            params.append(batch_size)
            rows = conn.execute(query, tuple(params)).fetchall()
            if not rows:
                break
            for row in rows:
                _classify(provider, row[1], counts)
                _classify(provider, row[2], counts)
                if row[3] is not None and row[3] != "":
                    projection_records += 1
                    if row[3] == row[1]:
                        projection_matches += 1
                    else:
                        projection_differs += 1
            scanned += len(rows)
            last_id = str(rows[-1][0])
            if len(rows) < batch_size:
                break
    finally:
        if owns_snapshot:
            conn.rollback()
        # File-backed SQLite stores create a fresh connection per operation.
        # Close this inventory-owned handle explicitly; :memory: uses the
        # store's shared connection and must remain open.
        if getattr(store, "db_path", None) != ":memory:":
            conn.close()
    return EncryptionInventoryReport(
        backend="sqlite", tenant_id=tenant_id, scanned_records=scanned,
        encrypted_fields=counts,
        plaintext_projection_records=projection_records,
        projection_matches_content=projection_matches,
        projection_differs_from_content=projection_differs,
    )


def inventory_postgres_tenant(
    store: Any, *, tenant_id: str, batch_size: int = 100
) -> EncryptionInventoryReport:
    """Inventory one PostgreSQL tenant under a repeatable-read runtime snapshot.

    A single read-only transaction spans all keyset pages. This prevents a
    changing tenant corpus from being counted across different snapshots.
    """
    batch_size = _validate_batch_size(batch_size)
    if not isinstance(tenant_id, str) or _TENANT_ID_RE.fullmatch(tenant_id) is None:
        raise ValueError("A valid tenant_id is required for PostgreSQL inventory.")
    provider = _get_provider(store)
    if not getattr(store, "_connected", False):
        raise ValueError("PostgreSQL inventory requires a connected runtime store.")

    counts = _empty_counts()
    scanned = 0
    projection_records = 0
    projection_matches = 0
    projection_differs = 0
    last_id = None
    conn = store._get_connection()
    try:
        with conn.cursor() as cur:
            # This must be the first statement: PostgreSQL fixes the transaction
            # snapshot on the first query. READ ONLY also makes the inventory's
            # non-mutating contract explicit at the database boundary.
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            _assert_postgres_runtime_role(cur, store)
            store._set_tenant_context(cur, tenant_id)
            while True:
                params: list[Any] = [tenant_id]
                query = (
                    "SELECT id, content, content_plain FROM public.memories "
                    "WHERE tenant_id = %s"
                )
                if last_id is not None:
                    query += ' AND id COLLATE "C" > %s'
                    params.append(last_id)
                query += ' ORDER BY id COLLATE "C" ASC LIMIT %s'
                params.append(batch_size)
                cur.execute(query, tuple(params))
                rows = cur.fetchall()
                for row in rows:
                    _classify(provider, row[1], counts)
                    if row[2] is not None and row[2] != "":
                        projection_records += 1
                        if row[2] == row[1]:
                            projection_matches += 1
                        else:
                            projection_differs += 1
                if rows:
                    last_id = str(rows[-1][0])
                    scanned += len(rows)
                if len(rows) < batch_size:
                    break
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        store._return_connection(conn)

    return EncryptionInventoryReport(
        backend="postgres", tenant_id=tenant_id, scanned_records=scanned,
        encrypted_fields=counts,
        plaintext_projection_records=projection_records,
        projection_matches_content=projection_matches,
        projection_differs_from_content=projection_differs,
    )
