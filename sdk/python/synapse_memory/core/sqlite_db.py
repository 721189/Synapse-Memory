import json
import math
import os
import re
import sqlite3
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

from synapse_memory.core.temporal import is_retrieval_eligible, validate_as_of
from synapse_memory.core.exceptions import SubjectErasureRequiredError
from synapse_memory.core.encryption import (
    FernetEncryptionProvider,
)


class _AutoClosingConnection(sqlite3.Connection):
    """SQLite connection whose context manager COMMITS/ROLLS BACK and CLOSES.

    Stock sqlite3 ``with conn:`` only commits or rolls back but leaves the file
    handle open — on Windows that locks test .db files (PermissionError on
    cleanup) and leaks WAL handles under FastAPI workers. This subclass closes
    the handle on ``__exit__`` unless the instance is flagged
    ``_sqlite_keep_open`` (used by SQLiteMemoryStore for its long-lived
    ``:memory:`` connection).
    """

    def __exit__(self, exc_type, exc_val, exc_tb):  # type: ignore
        # Commit (or roll back) on context exit, then close the handle UNLESS
        # this is the store's cached ':memory:' connection. SQLite ':memory:'
        # databases are per-connection, so that one must stay open for the
        # lifetime of the store (closing it would discard the schema and every
        # migration). File-based connections always close here so Windows test
        # teardown can delete the .db / -wal / -shm files without PermissionError.
        try:
            if exc_type is None:
                try:
                    self.commit()
                except Exception:
                    pass
            else:
                try:
                    self.rollback()
                except Exception:
                    pass
        finally:
            # Skip closing the flagged long-lived ':memory:' connection so its
            # schema and migrations survive this `with`; close everything else.
            if not getattr(self, '_sqlite_keep_open', False):
                try:
                    self.close()
                except Exception:
                    pass
        return False


class SQLiteMemoryStore:
    """
    Sovereign SQLite persistence backend with mandatory authenticated encryption at rest
    and database-level multi-tenant isolation.
    """

    def __init__(
        self,
        db_path: str = "synapse_memory.db",
        encryption_provider: Optional[Any] = None,
        fail_closed: bool = False
    ):
        self.db_path = db_path
        # Parity with PGVectorMemoryStore: strict callers (tests, provisioning)
        # may demand that schema bootstrap errors raise instead of warn.
        self.fail_closed = fail_closed
        if encryption_provider is not None:
            self.encryption_provider = encryption_provider
        else:
            # Load the complete ordered keyring: first key encrypts, all keys
            # remain available for reads during a staged re-encryption rollout.
            self.encryption_provider = FernetEncryptionProvider()
        self._conn: Optional[sqlite3.Connection] = None  # cached shared connection for ':memory:'
        self._initialize_database()

    def _get_connection(self) -> sqlite3.Connection:
        # SQLite ':memory:' is per-connection, so the schema created during
        # _initialize_database must live on ONE shared connection. Cache a
        # single connection only for ':memory:' stores; file-based stores use a
        # fresh connection per query so that test teardown can remove the DB
        # file cleanly.
        if self.db_path == ":memory:" and self._conn is not None:
            return self._conn
        conn = sqlite3.connect(
            self.db_path,
            timeout=10.0,
            check_same_thread=False,
            factory=_AutoClosingConnection,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
        except Exception:
            pass
        if self.db_path == ":memory:":
            self._conn = conn
            setattr(conn, "_sqlite_keep_open", True)
        return conn

    def close(self) -> None:
        """Release the cached connection and checkpoint WAL sidecars.

        File-based stores open a short-lived connection to run a WAL
        checkpoint so no ``-wal``/``-shm`` files linger after tests or
        shutdown; ':memory:' stores skip that (there is nothing on disk).
        Either way the cached ':memory:' connection is then torn down.
        """
        try:
            if self.db_path != ":memory:":
                conn = sqlite3.connect(self.db_path, timeout=5.0)
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                    conn.commit()
                finally:
                    conn.close()
        except Exception:
            pass
        finally:
            self._close_conn()

    def _close_conn(self) -> None:
        """Close the store's cached ':memory:' connection, if one exists."""
        conn = self._conn
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            self._conn = None

    def _return_connection(self, conn: Any) -> None:
        """Pool-compatible no-op.

        SQLiteMemoryStore owns a single cached ':memory:' connection instead of
        an external pool, so there is nothing to return. Exposing this method
        lets ``run_migrations(..., owns_connection=False)`` hand the connection
        back without closing it, keeping the ':memory:' schema alive.
        """
        pass

    def _initialize_database(self) -> None:
        """Creates the memory table with tenant isolation and index constraints on creation."""
        conn = self._get_connection()
        cursor = conn.cursor()
        cursor.execute("""
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    content TEXT NOT NULL,
                    category TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    created_at REAL NOT NULL,
                    last_accessed_at REAL NOT NULL,
                    access_count INTEGER NOT NULL,
                    token_cost INTEGER NOT NULL,
                    embedding TEXT,
                    feedback_multiplier REAL NOT NULL,
                    supersedes VARCHAR(128),
                    superseded_by VARCHAR(128),
                    source_type VARCHAR(64) NOT NULL DEFAULT 'unspecified',
                    source_id VARCHAR(256),
                    observed_at REAL,
                    valid_from REAL,
                    valid_until REAL,
                    trust_level VARCHAR(32) NOT NULL DEFAULT 'unverified',
                    supersession_reason VARCHAR(128),
                    retracted_at REAL,
                    retraction_reason VARCHAR(128)
                )
            """)

        # Migration check: Ensure tenant_id column exists if the table was
        # created by an older schema version.
        cursor.execute("PRAGMA table_info(memories)")
        columns = [info[1] for info in cursor.fetchall()]
        if "tenant_id" not in columns:
            cursor.execute(
                "ALTER TABLE memories ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'"
            )

        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_tenant ON memories(tenant_id)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_tenant_category ON memories(tenant_id, category)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_category ON memories(category)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_created_at ON memories(created_at)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_last_accessed ON memories(last_accessed_at)"
        )
        conn.commit()

        # Apply forward-only schema migrations (adds embedding_dimension /
        # model_version + migration ledger). Idempotent + versioned.
        # ':memory:' is per-connection in SQLite, so the schema created during
        # _initialize_database lives on our cached connection and must survive
        # this run of migrations. Pass owns_connection=False so the cached
        # connection is NOT closed here.
        from synapse_memory.core.migrations import run_migrations
        if self.db_path == ":memory:":
            run_migrations(
                self._get_connection,
                is_postgres=False,
                fail_closed=self.fail_closed,
                owns_connection=False,
                close_on_exit=False,
            )
        else:
            # File-based stores hand run_migrations a callable that returns the
            # schema-init connection and let it own+close it. This also lets
            # test teardown remove the DB file cleanly.
            run_migrations(
                lambda: conn,
                is_postgres=False,
                fail_closed=self.fail_closed,
            )

    def insert_memory(self, memory: Dict[str, Any]) -> None:
        """Inserts a structured memory node into the SQLite table with tenant isolation."""
        content = self.encryption_provider.encrypt(memory["content"])
        embedding = self.encryption_provider.encrypt(
            json.dumps(memory.get("embedding", []))
        )
        tenant_id = memory.get("tenant_id")
        if tenant_id is None:
            tenant_id = memory.get("tenantId")
        if tenant_id is None:
            tenant_id = "default"
        if not isinstance(tenant_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", tenant_id):
            raise ValueError("tenant_id must match [A-Za-z0-9_.-] and be 1-128 characters")
        lineage_refs = []
        for lineage_field in ("supersedes", "superseded_by"):
            lineage_id = memory.get(lineage_field)
            if lineage_id is None:
                continue
            if (
                not isinstance(lineage_id, str)
                or re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", lineage_id) is None
            ):
                raise ValueError(f"{lineage_field} must be a safe memory identifier")
            if lineage_id == memory.get("id"):
                raise ValueError(f"{lineage_field} cannot reference the memory itself")
            lineage_refs.append(lineage_id)
        subject_ref = memory.get("subject_ref")
        tombstone_ref = memory.get("tombstone_ref")
        require_attribution_value = (
            os.environ.get("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION", "false")
            .strip().lower()
        )
        if require_attribution_value not in {
            "", "0", "1", "false", "true", "no", "yes", "off", "on"
        }:
            raise ValueError("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION must be a boolean value")
        require_attribution = require_attribution_value in {"1", "true", "yes", "on"}
        if require_attribution and (subject_ref is None or tombstone_ref is None):
            raise ValueError(
                "subject_ref and tombstone_ref are required because subject attribution is enforced"
            )
        if (subject_ref is None) != (tombstone_ref is None):
            raise ValueError("subject_ref and tombstone_ref must be supplied together")
        if subject_ref is not None and (
            not isinstance(subject_ref, str)
            or re.fullmatch(r"[A-Za-z0-9_-]{1,32}:[a-f0-9]{64}", subject_ref) is None
        ):
            raise ValueError("subject_ref must be a versioned HMAC reference")
        if tombstone_ref is not None and (
            not isinstance(tombstone_ref, str)
            or re.fullmatch(r"t1:[a-f0-9]{64}", tombstone_ref) is None
        ):
            raise ValueError("tombstone_ref must be a stable HMAC erasure reference")

        with self._get_connection() as conn:
            # Acquire SQLite's write reservation before the insert. Erasure uses
            # the same BEGIN IMMEDIATE boundary, so an insert cannot slip between
            # its subject lookup, delete, and post-check.
            conn.execute("BEGIN IMMEDIATE;")
            cursor = conn.cursor()
            # Lineage pointers are integrity-bearing references. They must
            # resolve inside this tenant AND to the same subject binding.
            for lineage_id in lineage_refs:
                cursor.execute(
                    "SELECT tombstone_ref FROM memories "
                    "WHERE id = ? AND tenant_id = ?",
                    (lineage_id, tenant_id),
                )
                lineage_target = cursor.fetchone()
                if lineage_target is None:
                    raise RuntimeError("memory_lineage_tenant_violation")
                if lineage_target[0] != tombstone_ref:
                    raise RuntimeError("memory_lineage_subject_violation")
            if tombstone_ref is not None:
                cursor.execute(
                    "SELECT 1 FROM subject_erasure_tombstones WHERE tenant_id = ? AND tombstone_ref = ?",
                    (tenant_id, tombstone_ref),
                )
                if cursor.fetchone() is not None:
                    raise RuntimeError("subject_erased")
            cursor.execute("""
                INSERT INTO memories (
                    id, tenant_id, subject_ref, tombstone_ref, content, category, confidence, created_at,
                    last_accessed_at, access_count, token_cost,
                    embedding, feedback_multiplier, embedding_dimension, model_version,
                    supersedes, superseded_by, source_type, source_id, observed_at,
                    valid_from, valid_until, trust_level, supersession_reason,
                    retracted_at, retraction_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    subject_ref = excluded.subject_ref,
                    tombstone_ref = excluded.tombstone_ref,
                    content = excluded.content,
                    category = excluded.category,
                    confidence = excluded.confidence,
                    created_at = excluded.created_at,
                    last_accessed_at = excluded.last_accessed_at,
                    access_count = excluded.access_count,
                    token_cost = excluded.token_cost,
                    embedding = excluded.embedding,
                    feedback_multiplier = excluded.feedback_multiplier,
                    embedding_dimension = excluded.embedding_dimension,
                    model_version = excluded.model_version,
                    supersedes = excluded.supersedes,
                    superseded_by = excluded.superseded_by,
                    source_type = excluded.source_type,
                    source_id = excluded.source_id,
                    observed_at = excluded.observed_at,
                    valid_from = excluded.valid_from,
                    valid_until = excluded.valid_until,
                    trust_level = excluded.trust_level,
                    supersession_reason = excluded.supersession_reason,
                    retracted_at = excluded.retracted_at,
                    retraction_reason = excluded.retraction_reason
                WHERE memories.tenant_id = excluded.tenant_id
            """, (
                memory["id"],
                tenant_id,
                subject_ref,
                tombstone_ref,
                content,
                memory["category"],
                memory["confidence"],
                memory["created_at"],
                memory.get("last_accessed_at", memory["created_at"]),
                memory.get("access_count", 0),
                memory["token_cost"],
                embedding,
                memory.get("feedback_multiplier", 1.0),
                memory.get("embedding_dimension", len(memory.get("embedding", []))),
                memory.get("model_version", "unknown"),
                memory.get("supersedes"),
                memory.get("superseded_by"),
                memory.get("source_type", "unspecified"),
                memory.get("source_id"),
                memory.get("observed_at"),
                memory.get("valid_from"),
                memory.get("valid_until"),
                memory.get("trust_level", "unverified"),
                memory.get("supersession_reason"),
                memory.get("retracted_at"),
                memory.get("retraction_reason"),
            ))
            if cursor.rowcount == 0:
                raise RuntimeError("memory_id_conflict")
            conn.commit()

    def mark_superseded(self, memory_id: str, superseded_by: str, tenant_id: Optional[str] = None) -> None:
        """Stamp `superseded_by` on an old memory that a dedup MERGE replaced.

        Scoped to ``tenant_id`` when supplied: unlike PostgreSQL (where RLS
        enforces the boundary), SQLite has no row-level security, so the tenant
        predicate must be part of the statement itself. Without it a supersede
        issued in one tenant could rewrite another tenant's row.
        """
        for value, field_name in ((memory_id, "memory_id"), (superseded_by, "superseded_by")):
            if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value) is None:
                raise ValueError(f"{field_name} must be a safe memory identifier")
        if superseded_by == memory_id:
            raise ValueError("superseded_by cannot reference the memory itself")
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if tenant_id is not None:
                cursor.execute(
                    """
                    UPDATE memories
                    SET superseded_by = ?
                    WHERE id = ? AND tenant_id = ?
                      AND EXISTS (
                          SELECT 1 FROM memories AS successor
                          WHERE successor.id = ?
                            AND successor.tenant_id = memories.tenant_id
                            AND successor.tombstone_ref IS memories.tombstone_ref
                      )
                    """,
                    (superseded_by, memory_id, tenant_id, superseded_by),
                )
            else:
                cursor.execute(
                    """
                    UPDATE memories
                    SET superseded_by = ?
                    WHERE id = ?
                      AND EXISTS (
                          SELECT 1 FROM memories AS successor
                          WHERE successor.id = ?
                            AND successor.tenant_id = memories.tenant_id
                            AND successor.tombstone_ref IS memories.tombstone_ref
                      )
                    """,
                    (superseded_by, memory_id, superseded_by),
                )
            conn.commit()

    def get_all_memories(
        self, tenant_id: Optional[str] = None, include_superseded: bool = False
    ) -> List[Dict[str, Any]]:
        """Retrieves memories with deserialized embeddings, optionally scoped to tenant_id.

        Superseded rows (dedup MERGE lineage) are hidden by default: they remain
        for audit/lineage only and must never be served to retrieval. Capacity
        pruning passes include_superseded=True so stale rows stay evictable.
        """
        query = "SELECT * FROM memories"
        clauses: List[str] = []
        params: List[Any] = []
        if tenant_id is not None:
            clauses.append("tenant_id = ?")
            params.append(tenant_id)
        if not include_superseded:
            clauses.append("superseded_by IS NULL")
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, tuple(params))
            rows = cursor.fetchall()

            memories = []
            for row in rows:
                mem = dict(row)
                mem["content"] = self.encryption_provider.decrypt(mem["content"])
                mem["embedding"] = json.loads(
                    self.encryption_provider.decrypt(mem["embedding"])
                )
                memories.append(mem)
            return memories

    def get_memory_by_id(self, memory_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Retrieves a single memory node by its unique primary key ID and optional tenant scope."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if tenant_id is not None:
                cursor.execute(
                    "SELECT * FROM memories WHERE id = ? AND tenant_id = ?",
                    (memory_id, tenant_id)
                )
            else:
                cursor.execute("SELECT * FROM memories WHERE id = ?", (memory_id,))
            row = cursor.fetchone()
            if row:
                mem = dict(row)
                mem["content"] = self.encryption_provider.decrypt(mem["content"])
                mem["embedding"] = json.loads(
                    self.encryption_provider.decrypt(mem["embedding"])
                )
                return mem
            return None

    def update_access_count(
        self, memory_id: str, count_increment: int = 1, tenant_id: Optional[str] = None
    ) -> None:
        """Increases the usage metrics for Ebbinghaus stabilization weight tracking."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if tenant_id is not None:
                cursor.execute("""
                    UPDATE memories
                    SET access_count = access_count + ?, last_accessed_at = ?
                    WHERE id = ? AND tenant_id = ?
                """, (count_increment, time.time(), memory_id, tenant_id))
            else:
                cursor.execute("""
                    UPDATE memories
                    SET access_count = access_count + ?, last_accessed_at = ?
                    WHERE id = ?
                """, (count_increment, time.time(), memory_id))
            conn.commit()

    def update_confidence(
        self, memory_id: str, new_confidence: float, tenant_id: Optional[str] = None
    ) -> None:
        """Saves mutated confidence values resulting from active RLAIF feedback."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if tenant_id is not None:
                cursor.execute("""
                    UPDATE memories
                    SET confidence = ?
                    WHERE id = ? AND tenant_id = ?
                """, (new_confidence, memory_id, tenant_id))
            else:
                cursor.execute("""
                    UPDATE memories
                    SET confidence = ?
                    WHERE id = ?
                """, (new_confidence, memory_id))
            conn.commit()

    def retract_memory(
        self,
        memory_id: str,
        tenant_id: str,
        reason: str,
        retracted_at: Optional[float] = None,
        audit_callback: Optional[Callable[[Any, Any], None]] = None,
    ) -> bool:
        """Mark a memory retracted without erasing its audit lineage."""
        if not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,127}", reason):
            raise ValueError("reason must be a controlled lowercase snake_case code")
        timestamp = time.time() if retracted_at is None else retracted_at
        if (
            isinstance(timestamp, bool)
            or not isinstance(timestamp, (int, float))
            or not math.isfinite(timestamp)
            or timestamp < 0
        ):
            raise ValueError("retracted_at must be a finite non-negative timestamp")
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """UPDATE memories
                   SET retracted_at = ?, retraction_reason = ?
                   WHERE id = ? AND tenant_id = ? AND retracted_at IS NULL""",
                (timestamp, reason, memory_id, tenant_id),
            )
            changed = cursor.rowcount > 0
            if changed and audit_callback is not None:
                audit_callback(conn, changed)
            conn.commit()
            return changed

    def delete_subject_memories(self, tenant_id: str, subject_refs: List[str]) -> Dict[str, Any]:
        """Delete all rows for one subject within one tenant and verify the result.

        Returns internal memory IDs for dependent trace-evidence cleanup. The
        caller must not expose those IDs in a receipt or public response.
        """
        from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring

        if not isinstance(tenant_id, str) or not tenant_id:
            raise ValueError("tenant_id must be a non-empty string")
        refs = tuple(dict.fromkeys(subject_refs or []))
        if not refs or any(not SubjectReferenceKeyring.is_reference(ref) for ref in refs):
            raise ValueError("subject_refs must contain valid versioned HMAC references")
        placeholders = ", ".join("?" for _ in refs)
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT id FROM memories WHERE tenant_id = ? AND subject_ref IN ({placeholders})",
                (tenant_id, *refs),
            )
            memory_ids = [str(row[0]) for row in cursor.fetchall()]
            lineage_references_removed = 0
            for offset in range(0, len(memory_ids), 500):
                batch = memory_ids[offset:offset + 500]
                marks = ", ".join("?" for _ in batch)
                cursor.execute(
                    f"UPDATE memories SET supersedes = NULL "
                    f"WHERE tenant_id = ? AND supersedes IN ({marks})",
                    (tenant_id, *batch),
                )
                lineage_references_removed += max(0, int(cursor.rowcount))
                cursor.execute(
                    f"UPDATE memories SET superseded_by = NULL "
                    f"WHERE tenant_id = ? AND superseded_by IN ({marks})",
                    (tenant_id, *batch),
                )
                lineage_references_removed += max(0, int(cursor.rowcount))
            cursor.execute(
                f"DELETE FROM memories WHERE tenant_id = ? AND subject_ref IN ({placeholders})",
                (tenant_id, *refs),
            )
            deleted_count = max(0, int(cursor.rowcount))
            cursor.execute(
                f"SELECT COUNT(*) FROM memories WHERE tenant_id = ? AND subject_ref IN ({placeholders})",
                (tenant_id, *refs),
            )
            post_check_hits = int(cursor.fetchone()[0])
            if post_check_hits != 0 or deleted_count != len(memory_ids):
                raise RuntimeError("Subject deletion post-check failed.")
            return {
                "deleted_count": deleted_count,
                "post_check_hits": post_check_hits,
                "memory_ids": memory_ids,
                "lineage_references_removed": lineage_references_removed,
            }

    def delete_memory(
        self,
        memory_id: str,
        tenant_id: Optional[str] = None,
        audit_callback: Optional[Callable[[Any, Any], None]] = None,
    ) -> bool:
        """Hard-delete an ordinary memory, refusing subject-attributed records."""
        with self._get_connection() as conn:
            # Serialize the attribution check with concurrent writes. A generic
            # delete must never race a subject-attributed insert into the gap
            # between checking the row and deleting it.
            conn.execute("BEGIN IMMEDIATE;")
            cursor = conn.cursor()
            if tenant_id is not None:
                cursor.execute(
                    "SELECT tenant_id, subject_ref FROM memories WHERE id = ? AND tenant_id = ?",
                    (memory_id, tenant_id),
                )
            else:
                cursor.execute(
                    "SELECT tenant_id, subject_ref FROM memories WHERE id = ?",
                    (memory_id,),
                )
            row = cursor.fetchone()
            if row is not None and row[1] is not None:
                raise SubjectErasureRequiredError(
                    "Subject-attributed memories require the verified subject-erasure workflow."
                )
            if row is not None:
                row_tenant = str(row[0])
                cursor.execute(
                    "UPDATE memories SET supersedes = NULL "
                    "WHERE tenant_id = ? AND supersedes = ?",
                    (row_tenant, memory_id),
                )
                cursor.execute(
                    "UPDATE memories SET superseded_by = NULL "
                    "WHERE tenant_id = ? AND superseded_by = ?",
                    (row_tenant, memory_id),
                )
                cursor.execute(
                    "DELETE FROM memories WHERE id = ? AND tenant_id = ?",
                    (memory_id, row_tenant),
                )
            deleted = row is not None
            if audit_callback is not None:
                audit_callback(conn, deleted)
            conn.commit()
            return deleted

    def clear_memories(
        self,
        tenant_id: Optional[str] = None,
        audit_callback: Optional[Callable[[Any, Any], None]] = None,
    ) -> int:
        """Clear ordinary memories, refusing to bypass subject-erasure controls."""
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            cursor = conn.cursor()
            if tenant_id is not None:
                cursor.execute(
                    "SELECT 1 FROM memories WHERE tenant_id = ? AND subject_ref IS NOT NULL LIMIT 1",
                    (tenant_id,),
                )
            else:
                cursor.execute(
                    "SELECT 1 FROM memories WHERE subject_ref IS NOT NULL LIMIT 1"
                )
            if cursor.fetchone() is not None:
                raise SubjectErasureRequiredError(
                    "Subject-attributed memories require the verified subject-erasure workflow."
                )
            if tenant_id is not None:
                cursor.execute(
                    "UPDATE memories SET supersedes = NULL, superseded_by = NULL "
                    "WHERE tenant_id = ?",
                    (tenant_id,),
                )
                cursor.execute("DELETE FROM memories WHERE tenant_id = ?", (tenant_id,))
            else:
                cursor.execute(
                    "UPDATE memories SET supersedes = NULL, superseded_by = NULL"
                )
                cursor.execute("DELETE FROM memories")
            deleted_count = cursor.rowcount
            if audit_callback is not None:
                audit_callback(conn, deleted_count)
            conn.commit()
            return deleted_count

    def get_memories_by_category(
        self, category: str, tenant_id: Optional[str] = None, include_superseded: bool = False
    ) -> List[Dict[str, Any]]:
        """Retrieves memories filtered by category, utilizing the category index.

        Superseded rows are hidden by default (see get_all_memories).
        """
        query = "SELECT * FROM memories WHERE category = ?"
        params: List[Any] = [category]
        if tenant_id is not None:
            query += " AND tenant_id = ?"
            params.append(tenant_id)
        if not include_superseded:
            query += " AND superseded_by IS NULL"
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, tuple(params))
            rows = cursor.fetchall()

            memories = []
            for row in rows:
                mem = dict(row)
                mem["content"] = self.encryption_provider.decrypt(mem["content"])
                mem["embedding"] = json.loads(
                    self.encryption_provider.decrypt(mem["embedding"])
                )
                memories.append(mem)
            return memories

    def vector_search(
        self,
        query_vec: List[float],
        top_k: int = 10,
        category: Optional[str] = None,
        tenant_id: Optional[str] = None,
        temporal_as_of: Optional[float] = None,
        subject_ref: Optional[Union[str, Sequence[str]]] = None,
        subject_scoped: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Dense retrieval over the SQLite corpus using cosine similarity.

        NOTE: SQLite is a single-node dev/local backend. This is an exact O(N)
        in-memory scan, not an approximate HNSW index. For team/production scale
        use the pgvector backend which pushes `embedding <=> query` down to SQL.
        Results match the PGVectorMemoryStore.vector_search contract:
        each node carries `cosine_similarity` and `relevance_score`.
        """
        as_of = validate_as_of(time.time() if temporal_as_of is None else temporal_as_of)
        memories = (
            self.get_memories_by_category(category, tenant_id=tenant_id)
            if category
            else self.get_all_memories(tenant_id=tenant_id)
        )
        subject_refs = set(subject_ref) if isinstance(subject_ref, (list, tuple, set)) else {subject_ref}
        memories = [
            m for m in memories
            if is_retrieval_eligible(m, as_of)
            and (not subject_scoped or m.get("subject_ref") in subject_refs)
        ]

        mag_q = sum(a * a for a in query_vec) ** 0.5
        results: List[Dict[str, Any]] = []
        for mem in memories:
            vec = mem.get("embedding", [])
            if vec and len(vec) == len(query_vec):
                dot = sum(a * b for a, b in zip(query_vec, vec))
                mag_v = sum(b * b for b in vec) ** 0.5
                sim = dot / (mag_q * mag_v) if mag_q * mag_v > 0 else 0.0
            else:
                sim = 0.0
            mem_copy = mem.copy()
            mem_copy["cosine_similarity"] = sim
            mem_copy["relevance_score"] = sim
            results.append(mem_copy)

        results.sort(key=lambda x: x["cosine_similarity"], reverse=True)
        return results[:top_k]

    def lexical_search(
        self,
        query: str,
        top_k: int = 100,
        category: Optional[str] = None,
        tenant_id: Optional[str] = None,
        temporal_as_of: Optional[float] = None,
        subject_ref: Optional[Union[str, Sequence[str]]] = None,
        subject_scoped: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Sparse (lexical) retrieval over the SQLite corpus using token-overlap
        ranking — the exact-scan analogue of PostgreSQL tsvector GIN ranking.
        Matches the PGVectorMemoryStore.lexical_search contract: each node
        carries `lexical_rank` and `relevance_score`.
        """
        as_of = time.time() if temporal_as_of is None else temporal_as_of
        memories = (
            self.get_memories_by_category(category, tenant_id=tenant_id)
            if category
            else self.get_all_memories(tenant_id=tenant_id)
        )
        subject_refs = set(subject_ref) if isinstance(subject_ref, (list, tuple, set)) else {subject_ref}
        memories = [
            m for m in memories
            if is_retrieval_eligible(m, as_of)
            and (not subject_scoped or m.get("subject_ref") in subject_refs)
        ]

        query_terms = set(query.lower().split())
        if not query_terms:
            return []

        results: List[Dict[str, Any]] = []
        for mem in memories:
            words = set(str(mem.get("content", "")).lower().split())
            overlap = len(query_terms.intersection(words))
            if overlap > 0:
                mem_copy = mem.copy()
                mem_copy["lexical_rank"] = float(overlap) / float(len(query_terms))
                mem_copy["relevance_score"] = mem_copy["lexical_rank"]
                results.append(mem_copy)

        results.sort(key=lambda x: x.get("lexical_rank", 0.0), reverse=True)
        return results[:top_k]

    def count_memories(self, tenant_id: Optional[str] = None) -> int:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if tenant_id is not None:
                cursor.execute(
                    "SELECT count(*) FROM memories WHERE tenant_id = ?", (tenant_id,)
                )
            else:
                cursor.execute("SELECT count(*) FROM memories")
            return int(cursor.fetchone()[0])

    def count_active_memories(self, tenant_id: Optional[str] = None) -> int:
        """Count of retrieval-visible (non-superseded) memories."""
        query = "SELECT count(*) FROM memories WHERE superseded_by IS NULL"
        params: List[Any] = []
        if tenant_id is not None:
            query += " AND tenant_id = ?"
            params.append(tenant_id)
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, tuple(params))
            return int(cursor.fetchone()[0])

    def query_candidates(
        self,
        category: Optional[str] = None,
        tenant_id: Optional[str] = None,
        min_confidence: float = 0.0,
        limit: int = 100,
        order_by: str = "last_accessed_at DESC"
    ) -> List[Dict[str, Any]]:
        """
        Retrieves a bounded candidate set directly using SQL indexes
        instead of loading the entire corpus into application memory.
        """
        query = "SELECT * FROM memories WHERE confidence >= ? AND superseded_by IS NULL"
        params: List[Any] = [min_confidence]
        if tenant_id is not None:
            query += " AND tenant_id = ?"
            params.append(tenant_id)
        if category:
            query += " AND category = ?"
            params.append(category)

        safe_orders = {
            "last_accessed_at DESC": "last_accessed_at DESC",
            "created_at DESC": "created_at DESC",
            "access_count DESC": "access_count DESC",
            "confidence DESC": "confidence DESC"
        }
        order_clause = safe_orders.get(order_by, "last_accessed_at DESC")
        query += f" ORDER BY {order_clause} LIMIT ?"
        params.append(limit)

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, tuple(params))
            rows = cursor.fetchall()
            memories = []
            for row in rows:
                mem = dict(row)
                mem["content"] = self.encryption_provider.decrypt(mem["content"])
                mem["embedding"] = json.loads(
                    self.encryption_provider.decrypt(mem["embedding"])
                )
                memories.append(mem)
            return memories
