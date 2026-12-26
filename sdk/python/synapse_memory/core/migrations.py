"""
Lightweight, dependency-free forward-only schema migrations for SynapseMemory.

Why not Alembic: the engine must stay importable and runnable with zero external
services (SQLite) and a minimal dependency footprint. This runner is versioned,
idempotent, and records applied versions in a `schema_migrations` ledger table so
a team can audit exactly which schema state a database is in. It supports both
SQLite (local/dev) and PostgreSQL (team/prod) via a tiny dialect shim.

Adding a migration:
  1. Append a Migration(version=N, name=..., sqlite=..., postgres=...) to MIGRATIONS.
  2. Bump CURRENT_SCHEMA_VERSION to N.
Never edit an already-released migration — add a new one.
"""

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, List, Optional

from .migrations_v14 import (
    m14_auth_table_isolation_postgres,
    m14_auth_table_isolation_sqlite,
)
from .migrations_v15 import (
    m15_granular_auth_scopes_postgres,
    m15_granular_auth_scopes_sqlite,
)
from .migrations_v16 import (
    m16_subject_ref_key_bindings_postgres,
    m16_subject_ref_key_bindings_sqlite,
)
from .migrations_v17 import (
    m17_subject_attribution_delete_guard_postgres,
    m17_subject_attribution_delete_guard_sqlite,
)
from .migrations_v18 import (
    m18_subject_attribution_policy_postgres,
    m18_subject_attribution_policy_sqlite,
)
from .migrations_v20 import (
    _m20_create_operations_postgres,
    _m20_create_operations_sqlite,
)
from .migrations_v21 import (
    m21_memory_lineage_guard_postgres,
    m21_memory_lineage_guard_sqlite,
)

logger = logging.getLogger("SynapseMigrations")

# Ledger + metadata columns tracked on the memories table so embedding-model
# upgrades (e.g. 128-d hash -> 384-d MiniLM) are explicit, not silent.
CURRENT_SCHEMA_VERSION = 21


@dataclass
class Migration:
    version: int
    name: str
    # Callables receive a cursor + a `p` placeholder ('?' for sqlite, '%s' for pg)
    sqlite: Optional[Callable[..., None]] = None
    postgres: Optional[Callable[..., None]] = None


def _column_exists(cur: Any, table: str, column: str) -> bool:
    """Dialect-aware column existence probe (PostgreSQL then SQLite)."""
    try:
        cur.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_name=%s AND column_name=%s",
            (table, column),
        )
        if cur.fetchone():
            return True
        return False
    except Exception:
        # SQLite has no information_schema; fall through to PRAGMA.
        pass
    try:
        cur.execute(f"PRAGMA table_info({table});")
        for row in cur.fetchall():
            if isinstance(row, dict):
                if row.get("name") == column:
                    return True
            elif len(row) > 1 and row[1] == column:
                return True
        return False
    except Exception:
        return False


def _add_column_if_missing(cur: Any, table: str, column: str, coltype: str) -> None:
    """Idempotent ADD COLUMN that works on both SQLite and PostgreSQL.

    Only a real duplicate-column condition counts as success. Any other failure
    — missing privileges, invalid DDL, lock timeout, schema drift — is re-raised
    so ``fail_closed=True`` aborts startup instead of recording a migration
    version for a column that was never created (F-12).
    """
    if _column_exists(cur, table, column):
        return
    try:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype};")
    except Exception:
        # Re-probe: a concurrent replica may have added it, in which case this
        # is genuinely done. Otherwise the failure is real and must propagate.
        if _column_exists(cur, table, column):
            return
        raise


def _m1_embedding_metadata(cur: Any) -> None:
    """v1: Track embedding dimension + model version per memory row."""
    _add_column_if_missing(cur, "memories", "embedding_dimension", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(cur, "memories", "model_version", "VARCHAR(64) NOT NULL DEFAULT 'unknown'")


def _m2_migration_ledger(cur: Any) -> None:
    """v2: Audit ledger of applied schema versions (created here, not via ADD COLUMN)."""
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name VARCHAR(128) NOT NULL,
            applied_at DOUBLE PRECISION NOT NULL
        );
        """
    )


def _m3_backfill_dimension(cur: Any) -> None:
    """v3: Backfill embedding_dimension for rows written before tracking existed."""
    # Rows with dimension 0 keep 0 (unknown); a later re-embed pass fills them.
    cur.execute("UPDATE memories SET embedding_dimension = 0 WHERE embedding_dimension IS NULL;")


def _m4_content_plain_search_projection(cur: Any) -> None:
    """v4: Combined-protection search projection for field-encrypted content.

    Adds `content_plain` (searchable projection feeding the tsvector index).
    Existing rows backfill `content_plain` from `content` ONLY when that
    column still holds plaintext — i.e. rows written before P0-2 field
    encryption. Rows already holding Fernet ciphertext are left untouched
    (re-encrypting ciphertext would destroy recoverability); operators must
    run the documented key-rotation/re-encryption sweep for those.
    Detection heuristic: Fernet tokens are urlsafe-base64 starting with
    'gAAAAA'; anything else is treated as legacy plaintext.
    """
    _add_column_if_missing(cur, "memories", "content_plain", "TEXT NOT NULL DEFAULT ''")
    cur.execute(
        "UPDATE memories SET content_plain = content "
        "WHERE (content_plain IS NULL OR content_plain = '') "
        "AND content NOT LIKE 'gAAAAA%';"
    )


def _m5_supersession_chain(cur: Any) -> None:
    """v5: Deduplication supersession lineage (MERGE keeps both rows).

    `supersedes` points from the successor (new) row to the row it replaced;
    `superseded_by` points from the replaced (old) row to its successor.
    """
    _add_column_if_missing(cur, "memories", "supersedes", "VARCHAR(128)")
    _add_column_if_missing(cur, "memories", "superseded_by", "VARCHAR(128)")


def _m6_agent_run_traces_sqlite(cur: Any) -> None:
    """v6: Tenant-scoped run summaries and metadata-only event history (SQLite)."""
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_runs (
            tenant_id TEXT NOT NULL,
            run_id TEXT NOT NULL,
            schema_version INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'created',
            started_at REAL NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            event_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (tenant_id, run_id)
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_run_events (
            tenant_id TEXT NOT NULL,
            run_id TEXT NOT NULL,
            sequence_number INTEGER NOT NULL,
            event_id TEXT NOT NULL,
            schema_version INTEGER NOT NULL DEFAULT 1,
            event_type TEXT NOT NULL,
            timestamp REAL NOT NULL,
            run_status TEXT NOT NULL,
            step_index INTEGER,
            tool_call_index INTEGER,
            tool_name TEXT,
            tool_fingerprint VARCHAR(64),
            reason VARCHAR(128),
            error_type VARCHAR(128),
            metadata_json TEXT NOT NULL DEFAULT '{}',
            recorded_at REAL NOT NULL,
            PRIMARY KEY (tenant_id, run_id, sequence_number),
            UNIQUE (tenant_id, run_id, event_id),
            FOREIGN KEY (tenant_id, run_id)
                REFERENCES agent_runs(tenant_id, run_id) ON DELETE CASCADE
        );
        """
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_runs_tenant_updated "
        "ON agent_runs(tenant_id, updated_at DESC);"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_events_tenant_run "
        "ON agent_run_events(tenant_id, run_id, sequence_number);"
    )


def _m6_agent_run_traces_postgres(cur: Any) -> None:
    """v6: Tenant-scoped run summaries and event history protected by forced RLS."""
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_runs (
            tenant_id VARCHAR(128) NOT NULL,
            run_id VARCHAR(128) NOT NULL,
            schema_version INTEGER NOT NULL DEFAULT 1,
            status VARCHAR(32) NOT NULL DEFAULT 'created',
            started_at DOUBLE PRECISION NOT NULL,
            created_at DOUBLE PRECISION NOT NULL,
            updated_at DOUBLE PRECISION NOT NULL,
            event_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (tenant_id, run_id)
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_run_events (
            tenant_id VARCHAR(128) NOT NULL,
            run_id VARCHAR(128) NOT NULL,
            sequence_number BIGINT NOT NULL,
            event_id VARCHAR(128) NOT NULL,
            schema_version INTEGER NOT NULL DEFAULT 1,
            event_type VARCHAR(64) NOT NULL,
            timestamp DOUBLE PRECISION NOT NULL,
            run_status VARCHAR(32) NOT NULL,
            step_index INTEGER,
            tool_call_index INTEGER,
            tool_name VARCHAR(128),
            tool_fingerprint VARCHAR(64),
            reason VARCHAR(128),
            error_type VARCHAR(128),
            metadata_json TEXT NOT NULL DEFAULT '{}',
            recorded_at DOUBLE PRECISION NOT NULL,
            PRIMARY KEY (tenant_id, run_id, sequence_number),
            UNIQUE (tenant_id, run_id, event_id),
            FOREIGN KEY (tenant_id, run_id)
                REFERENCES agent_runs(tenant_id, run_id) ON DELETE CASCADE
        );
        """
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_runs_tenant_updated "
        "ON agent_runs(tenant_id, updated_at DESC);"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_agent_events_tenant_run "
        "ON agent_run_events(tenant_id, run_id, sequence_number);"
    )
    # RLS is the database boundary; every app query additionally supplies tenant_id.
    for table, policy in (
        ("agent_runs", "agent_runs_tenant_policy"),
        ("agent_run_events", "agent_run_events_tenant_policy"),
    ):
        cur.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        cur.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;")
        cur.execute(f"DROP POLICY IF EXISTS {policy} ON {table};")
        cur.execute(
            f"""
            CREATE POLICY {policy} ON {table}
            FOR ALL
            USING (
                tenant_id = NULLIF(current_setting('app.current_tenant', true), '')
                AND tenant_id IS NOT NULL
            )
            WITH CHECK (
                tenant_id = NULLIF(current_setting('app.current_tenant', true), '')
                AND tenant_id IS NOT NULL
            );
            """
        )


def _m7_memory_provenance(cur: Any) -> None:
    """v7: Explicit source, temporal validity, trust, and retraction metadata."""
    columns = (
        ("source_type", "VARCHAR(64) NOT NULL DEFAULT 'unspecified'"),
        ("source_id", "VARCHAR(256)"),
        ("observed_at", "DOUBLE PRECISION"),
        ("valid_from", "DOUBLE PRECISION"),
        ("valid_until", "DOUBLE PRECISION"),
        ("trust_level", "VARCHAR(32) NOT NULL DEFAULT 'unverified'"),
        ("supersession_reason", "VARCHAR(128)"),
        ("retracted_at", "DOUBLE PRECISION"),
        ("retraction_reason", "VARCHAR(128)"),
    )
    for column, coltype in columns:
        _add_column_if_missing(cur, "memories", column, coltype)


def _m8_subject_reference(cur: Any) -> None:
    """v8: Optional tenant-scoped pseudonymous data-subject reference."""
    _add_column_if_missing(cur, "memories", "subject_ref", "VARCHAR(97)")
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_tenant_subject_ref "
        "ON memories(tenant_id, subject_ref);"
    )


def _m9_erasure_receipt_ledger_sqlite(cur: Any) -> None:
    """v9: Append-only signed erasure receipts and per-tenant chain heads."""
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS erasure_receipt_heads (
            tenant_id TEXT PRIMARY KEY,
            last_receipt_hash VARCHAR(64),
            updated_at TEXT NOT NULL
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS erasure_receipts (
            tenant_id TEXT NOT NULL,
            receipt_id VARCHAR(128) NOT NULL,
            payload_json TEXT NOT NULL,
            payload_sha256 VARCHAR(64) NOT NULL,
            signing_key_id VARCHAR(128) NOT NULL,
            signature TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (tenant_id, receipt_id),
            UNIQUE (tenant_id, payload_sha256)
        );
        """
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_erasure_receipts_tenant_created "
        "ON erasure_receipts(tenant_id, created_at DESC);"
    )
    cur.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_erasure_receipts_no_update
        BEFORE UPDATE ON erasure_receipts
        BEGIN
            SELECT RAISE(ABORT, 'erasure receipts are append-only');
        END;
        """
    )
    cur.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_erasure_receipts_no_delete
        BEFORE DELETE ON erasure_receipts
        BEGIN
            SELECT RAISE(ABORT, 'erasure receipts are append-only');
        END;
        """
    )


def _m9_erasure_receipt_ledger_postgres(cur: Any) -> None:
    """v9: Append-only signed erasure receipts and per-tenant chain heads with RLS."""
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS erasure_receipt_heads (
            tenant_id VARCHAR(128) PRIMARY KEY,
            last_receipt_hash VARCHAR(64),
            updated_at TEXT NOT NULL
        );
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS erasure_receipts (
            tenant_id VARCHAR(128) NOT NULL,
            receipt_id VARCHAR(128) NOT NULL,
            payload_json TEXT NOT NULL,
            payload_sha256 VARCHAR(64) NOT NULL,
            signing_key_id VARCHAR(128) NOT NULL,
            signature TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (tenant_id, receipt_id),
            UNIQUE (tenant_id, payload_sha256)
        );
        """
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_erasure_receipts_tenant_created "
        "ON erasure_receipts(tenant_id, created_at DESC);"
    )
    for table, policy in (
        ("erasure_receipt_heads", "erasure_receipt_heads_tenant_policy"),
        ("erasure_receipts", "erasure_receipts_tenant_policy"),
    ):
        cur.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        cur.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;")
        cur.execute(f"DROP POLICY IF EXISTS {policy} ON {table};")
        cur.execute(
            f"""
            CREATE POLICY {policy} ON {table}
            FOR ALL
            USING (
                tenant_id = NULLIF(current_setting('app.current_tenant', true), '')
                AND tenant_id IS NOT NULL
            )
            WITH CHECK (
                tenant_id = NULLIF(current_setting('app.current_tenant', true), '')
                AND tenant_id IS NOT NULL
            );
            """
        )
    cur.execute(
        """
        CREATE OR REPLACE FUNCTION prevent_erasure_receipt_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'erasure receipts are append-only';
        END;
        $$;
        """
    )
    cur.execute("DROP TRIGGER IF EXISTS trg_erasure_receipts_no_update ON erasure_receipts;")
    cur.execute(
        "CREATE TRIGGER trg_erasure_receipts_no_update BEFORE UPDATE ON erasure_receipts "
        "FOR EACH ROW EXECUTE FUNCTION prevent_erasure_receipt_mutation();"
    )
    cur.execute("DROP TRIGGER IF EXISTS trg_erasure_receipts_no_delete ON erasure_receipts;")
    cur.execute(
        "CREATE TRIGGER trg_erasure_receipts_no_delete BEFORE DELETE ON erasure_receipts "
        "FOR EACH ROW EXECUTE FUNCTION prevent_erasure_receipt_mutation();"
    )


def _m10_subject_erasure_tombstones_sqlite(cur: Any) -> None:
    """v10: Stable subject erasure blocks, independent of rotating subject refs."""
    _add_column_if_missing(cur, "memories", "tombstone_ref", "VARCHAR(67)")
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_tenant_tombstone_ref "
        "ON memories(tenant_id, tombstone_ref);"
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS subject_erasure_tombstones (
            tenant_id TEXT NOT NULL,
            tombstone_ref VARCHAR(67) NOT NULL,
            erased_at TEXT NOT NULL,
            receipt_hash VARCHAR(64) NOT NULL,
            PRIMARY KEY (tenant_id, tombstone_ref)
        );
        """
    )
    cur.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_subject_erasure_tombstones_no_update
        BEFORE UPDATE ON subject_erasure_tombstones
        BEGIN
            SELECT RAISE(ABORT, 'subject erasure tombstones are append-only');
        END;
        """
    )
    cur.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_subject_erasure_tombstones_no_delete
        BEFORE DELETE ON subject_erasure_tombstones
        BEGIN
            SELECT RAISE(ABORT, 'subject erasure tombstones are append-only');
        END;
        """
    )


def _m10_subject_erasure_tombstones_postgres(cur: Any) -> None:
    """v10: Tenant-isolated, append-only subject erasure blocks."""
    _add_column_if_missing(cur, "memories", "tombstone_ref", "VARCHAR(67)")
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_memories_tenant_tombstone_ref "
        "ON memories(tenant_id, tombstone_ref);"
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS subject_erasure_tombstones (
            tenant_id VARCHAR(128) NOT NULL,
            tombstone_ref VARCHAR(67) NOT NULL,
            erased_at TEXT NOT NULL,
            receipt_hash VARCHAR(64) NOT NULL,
            PRIMARY KEY (tenant_id, tombstone_ref)
        );
        """
    )
    cur.execute("ALTER TABLE subject_erasure_tombstones ENABLE ROW LEVEL SECURITY;")
    cur.execute("ALTER TABLE subject_erasure_tombstones FORCE ROW LEVEL SECURITY;")
    cur.execute("DROP POLICY IF EXISTS subject_erasure_tombstones_tenant_policy ON subject_erasure_tombstones;")
    cur.execute(
        """
        CREATE POLICY subject_erasure_tombstones_tenant_policy
        ON subject_erasure_tombstones FOR ALL
        USING (
            tenant_id = NULLIF(current_setting('app.current_tenant', true), '')
            AND tenant_id IS NOT NULL
        )
        WITH CHECK (
            tenant_id = NULLIF(current_setting('app.current_tenant', true), '')
            AND tenant_id IS NOT NULL
        );
        """
    )
    cur.execute(
        """
        CREATE OR REPLACE FUNCTION prevent_subject_erasure_tombstone_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'subject erasure tombstones are append-only';
        END;
        $$;
        """
    )
    cur.execute("DROP TRIGGER IF EXISTS trg_subject_erasure_tombstones_no_update ON subject_erasure_tombstones;")
    cur.execute(
        "CREATE TRIGGER trg_subject_erasure_tombstones_no_update "
        "BEFORE UPDATE ON subject_erasure_tombstones FOR EACH ROW "
        "EXECUTE FUNCTION prevent_subject_erasure_tombstone_mutation();"
    )
    cur.execute("DROP TRIGGER IF EXISTS trg_subject_erasure_tombstones_no_delete ON subject_erasure_tombstones;")
    cur.execute(
        "CREATE TRIGGER trg_subject_erasure_tombstones_no_delete "
        "BEFORE DELETE ON subject_erasure_tombstones FOR EACH ROW "
        "EXECUTE FUNCTION prevent_subject_erasure_tombstone_mutation();"
    )


def _m11_receipt_head_advance_sqlite(cur: Any) -> None:
    """v11: Advance the per-tenant chain head only as a side effect of receipt insertion."""
    cur.execute("DROP TRIGGER IF EXISTS trg_erasure_receipts_advance_head;")
    cur.execute(
        """
        CREATE TRIGGER trg_erasure_receipts_advance_head
        AFTER INSERT ON erasure_receipts
        BEGIN
            UPDATE erasure_receipt_heads
            SET last_receipt_hash = NEW.payload_sha256,
                updated_at = NEW.created_at
            WHERE tenant_id = NEW.tenant_id;
            SELECT CASE WHEN changes() != 1
                THEN RAISE(ABORT, 'erasure receipt chain head is missing')
            END;
        END;
        """
    )


def _m11_receipt_head_advance_postgres(cur: Any) -> None:
    """v11: Move receipt-head mutation into an owner-controlled insert trigger."""
    cur.execute("SELECT current_user")
    role_row = cur.fetchone()
    migration_role = role_row[0] if role_row else None
    if not isinstance(migration_role, str) or not migration_role:
        raise RuntimeError("v11 cannot resolve the receipt trigger migration owner")
    cur.execute(
        """
        CREATE OR REPLACE FUNCTION public.advance_erasure_receipt_head()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $receipt_head$
        BEGIN
            UPDATE public.erasure_receipt_heads
            SET last_receipt_hash = NEW.payload_sha256,
                updated_at = NEW.created_at
            WHERE tenant_id = NEW.tenant_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'erasure receipt chain head is missing';
            END IF;
            RETURN NEW;
        END;
        $receipt_head$;
        """
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.advance_erasure_receipt_head() FROM PUBLIC;"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
        "FROM pg_catalog.pg_proc p "
        "WHERE p.oid = 'public.advance_erasure_receipt_head()'::pg_catalog.regprocedure"
    )
    receipt_function = cur.fetchone()
    if (
        not receipt_function
        or not bool(receipt_function[0])
        or receipt_function[1] != migration_role
        or list(receipt_function[2] or []) != ["search_path=pg_catalog"]
        or bool(receipt_function[3])
    ):
        raise RuntimeError(
            "v11 receipt-head trigger function ownership, fixed search_path, "
            "or PUBLIC execute invariant failed"
        )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_erasure_receipts_advance_head ON public.erasure_receipts;"
    )
    cur.execute(
        """
        CREATE TRIGGER trg_erasure_receipts_advance_head
        AFTER INSERT ON public.erasure_receipts
        FOR EACH ROW
        EXECUTE FUNCTION public.advance_erasure_receipt_head();
        """
    )


def _m12_tombstone_tenant_key_binding_sqlite(cur: Any) -> None:
    """v12: Persist the tombstone-key tenant binding in the receipt-chain head."""
    _add_column_if_missing(cur, "erasure_receipt_heads", "tenant_ref", "VARCHAR(68)")
    cur.execute(
        "SELECT tenant_id, payload_json FROM erasure_receipts "
        "ORDER BY tenant_id, created_at DESC"
    )
    bindings: dict[str, str] = {}
    while True:
        rows = cur.fetchmany(1000)
        if not rows:
            break
        for row in rows:
            tenant_id, raw_payload = row[0], row[1]
            try:
                payload = json.loads(raw_payload)
            except (TypeError, ValueError) as exc:
                raise RuntimeError("cannot backfill receipt tenant-key binding from invalid payload") from exc
            tenant_ref = payload.get("tenant_ref") if isinstance(payload, dict) else None
            if (
                not isinstance(tenant_ref, str)
                or len(tenant_ref) != 68
                or not tenant_ref.startswith("tr1:")
                or any(character not in "0123456789abcdef" for character in tenant_ref[4:])
            ):
                raise RuntimeError("cannot backfill receipt tenant-key binding from a legacy/unbound receipt")
            previous = bindings.setdefault(tenant_id, tenant_ref)
            if previous != tenant_ref:
                raise RuntimeError("receipt history contains multiple tenant-key bindings")
    for tenant_id, tenant_ref in bindings.items():
        cur.execute(
            "UPDATE erasure_receipt_heads SET tenant_ref = ? "
            "WHERE tenant_id = ? AND tenant_ref IS NULL",
            (tenant_ref, tenant_id),
        )
        if cur.rowcount != 1:
            raise RuntimeError("receipt chain head is missing during tenant-key binding migration")
    # A pre-v12 first-use check could create an empty receipt-chain head
    # before any erasure existed. Such a row carries no historical binding;
    # remove it so the first post-migration subject write can bind it safely.
    # Never remove a head with a receipt hash, receipt row, or tombstone.
    cur.execute(
        """
        DELETE FROM erasure_receipt_heads
        WHERE tenant_ref IS NULL
          AND last_receipt_hash IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM erasure_receipts r
              WHERE r.tenant_id = erasure_receipt_heads.tenant_id
          )
          AND NOT EXISTS (
              SELECT 1 FROM subject_erasure_tombstones t
              WHERE t.tenant_id = erasure_receipt_heads.tenant_id
          )
        """
    )
    cur.execute(
        "SELECT tenant_id FROM erasure_receipt_heads WHERE tenant_ref IS NULL LIMIT 1"
    )
    if cur.fetchone() is not None:
        raise RuntimeError(
            "receipt chain head has history but no tenant-bound receipt from which to recover its stable key binding"
        )
    cur.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_erasure_receipt_heads_tenant_ref_insert
        BEFORE INSERT ON erasure_receipt_heads
        WHEN NEW.tenant_ref IS NULL
        BEGIN
            SELECT RAISE(ABORT, 'receipt chain head requires a tenant-key binding');
        END;
        """
    )
    cur.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_erasure_receipt_heads_tenant_ref_update
        BEFORE UPDATE OF tenant_ref ON erasure_receipt_heads
        WHEN NEW.tenant_ref IS NULL
        BEGIN
            SELECT RAISE(ABORT, 'receipt chain head requires a tenant-key binding');
        END;
        """
    )


def _m12_tombstone_tenant_key_binding_postgres(cur: Any) -> None:
    """v12: Persist the tombstone-key tenant binding in the receipt-chain head."""
    _add_column_if_missing(cur, "erasure_receipt_heads", "tenant_ref", "VARCHAR(68)")

    # Both tables use FORCE ROW LEVEL SECURITY. This migration must inspect
    # receipt history across all tenants; an unset app.current_tenant would
    # otherwise make a non-superuser migration role see zero rows. Temporarily
    # remove FORCE (not ENABLE) while holding ACCESS EXCLUSIVE locks, and only
    # when the migration role owns both tables. The migration is transactional:
    # any failure rolls back these DDL changes as well as the backfill.
    cur.execute("SELECT current_user")
    role_row = cur.fetchone()
    migration_role = role_row[0] if role_row else None
    if not migration_role:
        raise RuntimeError("cannot resolve migration role for receipt tenant-key backfill")

    tables = (
        "erasure_receipts",
        "erasure_receipt_heads",
        "subject_erasure_tombstones",
    )
    for table in tables:
        cur.execute(
            "SELECT c.relrowsecurity, c.relforcerowsecurity, pg_get_userbyid(c.relowner) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relname = %s",
            (table,),
        )
        table_row = cur.fetchone()
        if (
            table_row is None
            or not bool(table_row[0])
            or not bool(table_row[1])
            or table_row[2] != migration_role
        ):
            raise RuntimeError(
                f"v12 receipt tenant-key backfill requires {migration_role!r} "
                f"to own public.{table} with ENABLE and FORCE ROW LEVEL SECURITY"
            )

    try:
        for table in tables:
            cur.execute(f"ALTER TABLE public.{table} NO FORCE ROW LEVEL SECURITY")

        cur.execute(
            "SELECT tenant_id, payload_json FROM erasure_receipts "
            "ORDER BY tenant_id, created_at DESC"
        )
        bindings: dict[str, str] = {}
        while True:
            rows = cur.fetchmany(1000)
            if not rows:
                break
            for row in rows:
                tenant_id, raw_payload = row[0], row[1]
                try:
                    payload = json.loads(raw_payload)
                except (TypeError, ValueError) as exc:
                    raise RuntimeError(
                        "cannot backfill receipt tenant-key binding from invalid payload"
                    ) from exc
                tenant_ref = payload.get("tenant_ref") if isinstance(payload, dict) else None
                if (
                    not isinstance(tenant_ref, str)
                    or len(tenant_ref) != 68
                    or not tenant_ref.startswith("tr1:")
                    or any(character not in "0123456789abcdef" for character in tenant_ref[4:])
                ):
                    raise RuntimeError(
                        "cannot backfill receipt tenant-key binding from a legacy/unbound receipt"
                    )
                previous = bindings.setdefault(tenant_id, tenant_ref)
                if previous != tenant_ref:
                    raise RuntimeError("receipt history contains multiple tenant-key bindings")

        for tenant_id, tenant_ref in bindings.items():
            cur.execute(
                "UPDATE erasure_receipt_heads SET tenant_ref = %s "
                "WHERE tenant_id = %s AND tenant_ref IS NULL",
                (tenant_ref, tenant_id),
            )
            if cur.rowcount != 1:
                raise RuntimeError(
                    "receipt chain head is missing during tenant-key binding migration"
                )

        # Empty, never-erased heads created by a pre-v12 first-use check
        # have no receipt history and no tombstones. Remove only those rows;
        # all heads with any erasure history must be backfilled or fail closed.
        cur.execute(
            """
            DELETE FROM erasure_receipt_heads h
            WHERE h.tenant_ref IS NULL
              AND h.last_receipt_hash IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM erasure_receipts r
                  WHERE r.tenant_id = h.tenant_id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM subject_erasure_tombstones t
                  WHERE t.tenant_id = h.tenant_id
              )
            """
        )
        cur.execute(
            "SELECT tenant_id FROM erasure_receipt_heads WHERE tenant_ref IS NULL LIMIT 1"
        )
        if cur.fetchone() is not None:
            raise RuntimeError(
                "receipt chain head has history but no tenant-bound receipt from which to recover its stable key binding"
            )
        cur.execute(
            "ALTER TABLE public.erasure_receipt_heads "
            "ALTER COLUMN tenant_ref SET NOT NULL"
        )
    finally:
        # Restore forced RLS before the surrounding migration transaction can
        # commit. On failure, run_migrations rolls back the entire transaction.
        for table in tables:
            cur.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")


def _m13_signed_tenant_context_sqlite(cur: Any) -> None:
    """v13: PostgreSQL-only signed tenant context; SQLite has no RLS surface."""
    return


def _m13_signed_tenant_context_postgres(cur: Any) -> None:
    """v13: Replace caller-controlled tenant GUC policies with signed assertions."""
    cur.execute("SELECT current_user")
    role_row = cur.fetchone()
    migration_role = role_row[0] if role_row else None
    if not isinstance(migration_role, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", migration_role):
        raise RuntimeError("cannot resolve a safe migration role for signed tenant context")

    runtime_role = os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app").strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", runtime_role):
        raise RuntimeError("SYNAPSE_DB_RUNTIME_ROLE is not a safe PostgreSQL role identifier")
    raw_context_key = os.environ.get("SYNAPSE_TENANT_CONTEXT_HMAC_KEY", "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", raw_context_key):
        raise RuntimeError(
            "SYNAPSE_TENANT_CONTEXT_HMAC_KEY must contain 64 hexadecimal characters "
            "(32 random bytes) before applying migration v13."
        )
    context_key = bytes.fromhex(raw_context_key)

    # The migration runs as the schema owner; only that role can read this
    # table. The runtime role receives no schema/table privileges.
    cur.execute("CREATE SCHEMA IF NOT EXISTS synapse_private")
    cur.execute("REVOKE ALL ON SCHEMA synapse_private FROM PUBLIC")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS synapse_private.tenant_context_keys (
            singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton IS TRUE),
            hmac_key BYTEA NOT NULL CHECK (octet_length(hmac_key) = 32),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cur.execute("REVOKE ALL ON TABLE synapse_private.tenant_context_keys FROM PUBLIC")
    cur.execute(
        "INSERT INTO synapse_private.tenant_context_keys (singleton, hmac_key) "
        "VALUES (TRUE, %s) ON CONFLICT (singleton) DO NOTHING",
        (context_key,),
    )
    cur.execute(
        "SELECT hmac_key FROM synapse_private.tenant_context_keys WHERE singleton = TRUE"
    )
    configured_key = cur.fetchone()
    if not configured_key or bytes(configured_key[0]) != context_key:
        raise RuntimeError(
            "database tenant-context HMAC key does not match configured secret; "
            "coordinate rotation across all application instances before migration."
        )

    cur.execute(
        "SELECT n.nspname FROM pg_extension e "
        "JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = 'pgcrypto'"
    )
    extension_row = cur.fetchone()
    extension_schema = extension_row[0] if extension_row else None
    if not isinstance(extension_schema, str) or not re.fullmatch(
        r"[A-Za-z_][A-Za-z0-9_]{0,62}", extension_schema
    ):
        raise RuntimeError("PostgreSQL pgcrypto extension is required for signed tenant RLS")
    crypto_schema = '"' + extension_schema.replace('"', '""') + '"'
    role_ident = '"' + migration_role.replace('"', '""') + '"'
    cur.execute(
        "SELECT has_schema_privilege(%s, %s, 'USAGE'), "
        "has_function_privilege(%s, %s, 'EXECUTE')",
        (
            migration_role,
            extension_schema,
            migration_role,
            extension_schema + ".hmac(bytea,bytea,text)",
        ),
    )
    crypto_privileges = cur.fetchone()
    if (
        not crypto_privileges
        or not bool(crypto_privileges[0])
        or not bool(crypto_privileges[1])
    ):
        raise RuntimeError(
            "migration role must be able to execute pgcrypto.hmac in its extension schema"
        )

    cur.execute(
        "SELECT n.nspowner = r.oid FROM pg_namespace n "
        "JOIN pg_roles r ON r.rolname = %s WHERE n.nspname = 'synapse_private'",
        (migration_role,),
    )
    schema_owner = cur.fetchone()
    if not schema_owner or not bool(schema_owner[0]):
        raise RuntimeError("synapse_private must be owned by the migration role; rerun DB provisioning")

    cur.execute(
        "SELECT pg_get_userbyid(c.relowner) FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'synapse_private' AND c.relname = 'tenant_context_keys' AND c.relkind = 'r'"
    )
    key_owner = cur.fetchone()
    if not key_owner or key_owner[0] != migration_role:
        raise RuntimeError("synapse_private.tenant_context_keys must be migration-role owned")
    cur.execute(
        "SELECT octet_length(hmac_key) FROM synapse_private.tenant_context_keys WHERE singleton = TRUE"
    )
    key_row = cur.fetchone()
    if not key_row or key_row[0] != 32:
        raise RuntimeError(
            "signed tenant context key is missing; provision a 32-byte "
            "SYNAPSE_TENANT_CONTEXT_HMAC_KEY before applying migration v13"
        )

    admin_literal = migration_role.replace("'", "''")
    cur.execute(
        f"""
        CREATE OR REPLACE FUNCTION public.synapse_tenant_context_valid(p_tenant_id text)
        RETURNS boolean
        LANGUAGE plpgsql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_tenant_context$
        DECLARE
            v_tenant text;
            v_signature text;
            v_key bytea;
            v_message text;
            v_signature_bytes bytea;
            v_expected bytea;
            v_mismatch integer := 0;
            v_index integer;
        BEGIN
            IF session_user = '{admin_literal}'
               AND pg_catalog.current_setting('app.admin_bypass_rls', true) = 'on' THEN
                RETURN TRUE;
            END IF;
            v_tenant := NULLIF(pg_catalog.current_setting('app.current_tenant', true), '');
            v_signature := pg_catalog.current_setting('app.tenant_context_signature', true);
            IF v_tenant IS NULL OR p_tenant_id IS DISTINCT FROM v_tenant
               OR v_signature IS NULL OR v_signature !~ '^[0-9a-f]{{64}}$' THEN
                RETURN FALSE;
            END IF;
            -- The application assigns the XID before setting the local GUC.
            -- IF_ASSIGNED keeps the verifier STABLE and rejects raw SQL callers.
            IF pg_catalog.pg_current_xact_id_if_assigned() IS NULL THEN
                RETURN FALSE;
            END IF;
            SELECT hmac_key INTO v_key
            FROM synapse_private.tenant_context_keys
            WHERE singleton = TRUE;
            IF v_key IS NULL OR pg_catalog.octet_length(v_key) <> 32 THEN
                RETURN FALSE;
            END IF;
            v_message :=
                'synapse-memory-tenant-v2' || pg_catalog.chr(10)
                || pg_catalog.current_database() || pg_catalog.chr(10)
                || session_user || pg_catalog.chr(10)
                || pg_catalog.pg_backend_pid()::text || pg_catalog.chr(10)
                || pg_catalog.pg_current_xact_id_if_assigned()::text || pg_catalog.chr(10)
                || v_tenant;
            v_signature_bytes := pg_catalog.decode(v_signature, 'hex');
            v_expected := {crypto_schema}.hmac(
                pg_catalog.convert_to(v_message, 'UTF8'), v_key, 'sha256'
            );
            IF pg_catalog.octet_length(v_signature_bytes) <> 32
               OR pg_catalog.octet_length(v_expected) <> 32 THEN
                RETURN FALSE;
            END IF;
            -- Fixed-iteration comparison avoids an early-exit string equality check.
            FOR v_index IN 0..31 LOOP
                v_mismatch := v_mismatch | (
                    pg_catalog.get_byte(v_signature_bytes, v_index)
                    # pg_catalog.get_byte(v_expected, v_index)
                );
            END LOOP;
            RETURN v_mismatch = 0;
        EXCEPTION WHEN OTHERS THEN
            RETURN FALSE;
        END;
        $synapse_tenant_context$;
        """
    )
    cur.execute(
        "ALTER FUNCTION public.synapse_tenant_context_valid(text) OWNER TO " + role_ident
    )
    cur.execute("REVOKE ALL ON FUNCTION public.synapse_tenant_context_valid(text) FROM PUBLIC")
    cur.execute(
        "GRANT EXECUTE ON FUNCTION public.synapse_tenant_context_valid(text) TO " + role_ident
    )
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (runtime_role,))
    runtime_exists = cur.fetchone() is not None
    if runtime_exists:
        runtime_ident = '"' + runtime_role.replace('"', '""') + '"'
        cur.execute(
            "GRANT EXECUTE ON FUNCTION public.synapse_tenant_context_valid(text) TO "
            + runtime_ident
        )
        cur.execute("REVOKE ALL ON SCHEMA synapse_private FROM " + runtime_ident)
        cur.execute("REVOKE ALL ON TABLE synapse_private.tenant_context_keys FROM " + runtime_ident)

    cur.execute("REVOKE ALL ON SCHEMA synapse_private FROM PUBLIC")
    cur.execute("REVOKE ALL ON TABLE synapse_private.tenant_context_keys FROM PUBLIC")

    for table, policy in (
        ("memories", "tenant_isolation_policy"),
        ("agent_runs", "agent_runs_tenant_policy"),
        ("agent_run_events", "agent_run_events_tenant_policy"),
        ("erasure_receipt_heads", "erasure_receipt_heads_tenant_policy"),
        ("erasure_receipts", "erasure_receipts_tenant_policy"),
        ("subject_erasure_tombstones", "subject_erasure_tombstones_tenant_policy"),
    ):
        cur.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        cur.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
        cur.execute(f"DROP POLICY IF EXISTS {policy} ON public.{table}")
        cur.execute(
            f"CREATE POLICY {policy} ON public.{table} FOR ALL "
            "USING (public.synapse_tenant_context_valid(tenant_id)) "
            "WITH CHECK (public.synapse_tenant_context_valid(tenant_id))"
        )

    if runtime_exists:
        cur.execute(
            "SELECT p.prosecdef, pg_get_userbyid(p.proowner), p.proconfig, "
            "has_schema_privilege(%s, 'synapse_private', 'USAGE'), "
            "has_table_privilege(%s, 'synapse_private.tenant_context_keys', 'SELECT'), "
            "has_function_privilege(%s, 'public.synapse_tenant_context_valid(text)', 'EXECUTE') "
            "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = 'public' AND p.proname = 'synapse_tenant_context_valid' "
            "AND pg_get_function_identity_arguments(p.oid) = 'p_tenant_id text'",
            (runtime_role, runtime_role, runtime_role),
        )
        verification = cur.fetchone()
        verifier_config = verification[2] if verification else None
        if (
            not verification
            or not bool(verification[0])
            or verification[1] != migration_role
            or list(verifier_config or []) != ["search_path=pg_catalog"]
            or bool(verification[3])
            or bool(verification[4])
            or not bool(verification[5])
        ):
            raise RuntimeError(
                "signed tenant-context verifier ownership, search_path, execute, or private-key "
                "privilege invariant failed"
            )


def _m19_receipt_trigger_search_path_sqlite(cur: Any) -> None:
    """v19: PostgreSQL SECURITY DEFINER hardening has no SQLite equivalent."""
    return


def _m19_receipt_trigger_search_path_postgres(cur: Any) -> None:
    """v19: Pin the existing receipt-head SECURITY DEFINER function to pg_catalog."""
    cur.execute("SELECT current_user")
    role_row = cur.fetchone()
    migration_role = role_row[0] if role_row else None
    if not isinstance(migration_role, str) or not migration_role:
        raise RuntimeError("v19 cannot resolve the receipt trigger migration role")

    cur.execute(
        "SELECT pg_catalog.pg_get_userbyid(p.proowner), p.prosecdef "
        "FROM pg_catalog.pg_proc p "
        "WHERE p.oid = 'public.advance_erasure_receipt_head()'::pg_catalog.regprocedure"
    )
    function_row = cur.fetchone()
    if (
        not function_row
        or function_row[0] != migration_role
        or not bool(function_row[1])
    ):
        raise RuntimeError(
            "v19 requires the migration role to own the SECURITY DEFINER "
            "receipt-head trigger function; run database role provisioning first"
        )

    cur.execute(
        "ALTER FUNCTION public.advance_erasure_receipt_head() "
        "SET search_path TO pg_catalog"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.advance_erasure_receipt_head() FROM PUBLIC"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
        "FROM pg_catalog.pg_proc p "
        "WHERE p.oid = 'public.advance_erasure_receipt_head()'::pg_catalog.regprocedure"
    )
    verified = cur.fetchone()
    if (
        not verified
        or not bool(verified[0])
        or verified[1] != migration_role
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3])
    ):
        raise RuntimeError(
            "v19 receipt-head trigger function failed SECURITY DEFINER, "
            "ownership, fixed search_path, or PUBLIC EXECUTE verification"
        )


def _m22_tenant_bound_agent_run_deletion_sqlite(cur: Any) -> None:
    """v22: SQLite retains transactional tenant-scoped run deletion."""
    return


def _m22_tenant_bound_agent_run_deletion_postgres(
    cur: Any, expected_admin_role: str | None = None
) -> None:
    """v22: move PostgreSQL run deletion behind a signed-tenant SECURITY DEFINER API."""
    expected_admin = expected_admin_role or os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")
    cur.execute("SELECT session_user, current_user")
    row = cur.fetchone()
    session_role, migration_role = row if row else (None, None)
    if (
        not isinstance(expected_admin, str)
        or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", expected_admin)
        or session_role != expected_admin
        or migration_role != expected_admin
    ):
        raise RuntimeError("v22 requires the direct configured migration role")
    runtime_role = os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app").strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", runtime_role):
        raise RuntimeError("SYNAPSE_DB_RUNTIME_ROLE is not a safe role identifier")
    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relname = 'agent_runs' AND c.relkind = 'r')"
    )
    if not cur.fetchone()[0]:
        raise RuntimeError("public.agent_runs must exist before migration v22")
    # Remove inherited destructive access as well as the runtime role's direct
    # grant. The provisioning step subsequently restores only the explicit
    # SELECT/INSERT/UPDATE allowlist for the two trace tables.
    cur.execute(
        "REVOKE DELETE ON TABLE public.agent_runs, public.agent_run_events FROM PUBLIC"
    )
    cur.execute(
        """
        CREATE OR REPLACE FUNCTION public.synapse_delete_agent_run(
            p_tenant_id text, p_run_id text
        )
        RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_delete_agent_run$
        BEGIN
            IF p_tenant_id IS NULL
               OR p_tenant_id !~ '^[A-Za-z0-9_.-]{1,128}
    Migration(1, "embedding_metadata", _m1_embedding_metadata, _m1_embedding_metadata),
    Migration(2, "migration_ledger", _m2_migration_ledger, _m2_migration_ledger),
    Migration(3, "backfill_dimension", _m3_backfill_dimension, _m3_backfill_dimension),
    Migration(4, "content_plain_search_projection", _m4_content_plain_search_projection, _m4_content_plain_search_projection),
    Migration(5, "supersession_chain", _m5_supersession_chain, _m5_supersession_chain),
    Migration(6, "agent_run_traces", _m6_agent_run_traces_sqlite, _m6_agent_run_traces_postgres),
    Migration(7, "memory_provenance", _m7_memory_provenance, _m7_memory_provenance),
    Migration(8, "subject_reference", _m8_subject_reference, _m8_subject_reference),
    Migration(9, "erasure_receipt_ledger", _m9_erasure_receipt_ledger_sqlite, _m9_erasure_receipt_ledger_postgres),
    Migration(10, "subject_erasure_tombstones", _m10_subject_erasure_tombstones_sqlite, _m10_subject_erasure_tombstones_postgres),
    Migration(11, "receipt_head_trigger", _m11_receipt_head_advance_sqlite, _m11_receipt_head_advance_postgres),
    Migration(12, "tombstone_tenant_key_binding", _m12_tombstone_tenant_key_binding_sqlite, _m12_tombstone_tenant_key_binding_postgres),
    Migration(13, "signed_tenant_context_rls", _m13_signed_tenant_context_sqlite, _m13_signed_tenant_context_postgres),
    Migration(14, "auth_table_isolation", m14_auth_table_isolation_sqlite, m14_auth_table_isolation_postgres),
    Migration(15, "granular_auth_scopes", m15_granular_auth_scopes_sqlite, m15_granular_auth_scopes_postgres),
    Migration(16, "subject_ref_key_bindings", m16_subject_ref_key_bindings_sqlite, m16_subject_ref_key_bindings_postgres),
    Migration(17, "subject_attribution_delete_guard", m17_subject_attribution_delete_guard_sqlite, m17_subject_attribution_delete_guard_postgres),
    Migration(18, "database_subject_attribution_policy", m18_subject_attribution_policy_sqlite, m18_subject_attribution_policy_postgres),
    Migration(19, "receipt_trigger_fixed_search_path", _m19_receipt_trigger_search_path_sqlite, _m19_receipt_trigger_search_path_postgres),
    Migration(20, "durable_api_key_lifecycle_operations", _m20_create_operations_sqlite, _m20_create_operations_postgres),
    Migration(21, "same_subject_memory_lineage_guard", m21_memory_lineage_guard_sqlite, m21_memory_lineage_guard_postgres),
    Migration(22, "tenant_bound_agent_run_deletion", _m22_tenant_bound_agent_run_deletion_sqlite, _m22_tenant_bound_agent_run_deletion_postgres),
]


def _applied_versions(cur: Any) -> set:
    try:
        cur.execute("SELECT version FROM schema_migrations;")
        rows = cur.fetchall()
        return {int(r[0] if isinstance(r, (tuple, list)) else r["version"]) for r in rows}
    except Exception:
        # Ledger table doesn't exist yet -> nothing applied.
        return set()


def _validate_applied_migration_names(cur: Any) -> None:
    """Reject a ledger whose version was previously assigned to another migration.

    A version collision between independently developed branches must never
    silently skip a required schema change. This check is deliberately
    unconditional: an ambiguous schema history is unsafe even in best-effort mode.
    """
    cur.execute("SELECT version, name FROM schema_migrations;")
    rows = cur.fetchall()
    expected = {migration.version: migration.name for migration in MIGRATIONS}
    for row in rows:
        version = int(row[0] if isinstance(row, (tuple, list)) else row["version"])
        name = row[1] if isinstance(row, (tuple, list)) else row["name"]
        expected_name = expected.get(version)
        if expected_name is None:
            raise RuntimeError(
                f"Schema migration history contains unknown version v{version} "
                f"({name!r}); this runtime is older than the database schema."
            )
        if name != expected_name:
            raise RuntimeError(
                f"Schema migration history conflict at v{version}: "
                f"ledger records {name!r}, expected {expected_name!r}. "
                "Stop deployment and reconcile the database history manually."
            )


def run_migrations(
    get_connection: Callable[[], Any],
    is_postgres: bool,
    fail_closed: bool = False,
    close_on_exit: bool = True,
    owns_connection: bool = True,
    admin_role: Optional[str] = None,
    runtime_role: Optional[str] = None,
) -> int:
    """Apply all pending forward migrations. Returns count applied. Idempotent.

    Args:
        get_connection: Callable returning a fresh connection for this run.
        is_postgres: Dialect to apply (SQLite vs PostgreSQL).
        fail_closed: Raise on migration failure instead of skipping.
        close_on_exit: If True (default), the connection is released when the run
            finishes. Set False only when the caller keeps the connection alive
            and reuses it afterwards, e.g. SQLiteMemoryStore caching its
            schema-init ':memory:' connection.
        owns_connection: If True (default), treat the returned connection as
            freshly-owned (non-pooled) and close it in the finally block. Set
            False when the connection belongs to an external pool that must be
            returned, not closed. Existing callers can rely on the default True
            (fresh connection). PGVectorMemoryStore passes a pooled connection
            and sets this False.

        The connection is closed only when ``owns_connection`` AND
        ``close_on_exit`` are both True. Otherwise it is handed back through the
        factory owner's ``_return_connection`` hook (when present) or closed as
        a last-resort fallback.
    """
    applied_total = 0
    conn = get_connection()
    should_close = owns_connection and close_on_exit
    try:
        cur = conn.cursor()
        # The ledger (v2) must exist before we can read it; bootstrap directly.
        _m2_migration_ledger(cur)
        conn.commit()

        done = _applied_versions(cur)
        _validate_applied_migration_names(cur)
        for migration in MIGRATIONS:
            if migration.version in done:
                continue
            fn = migration.postgres if is_postgres else migration.sqlite
            if fn is None:
                continue
            try:
                # SQLite's Python driver does not implicitly begin a transaction
                # for DDL. Explicitly begin each migration so schema changes and
                # the schema_migrations ledger row commit or roll back together.
                if not is_postgres:
                    conn.execute("BEGIN")
                elif bool(getattr(conn, "autocommit", False)):
                    # PostgreSQL migration DDL and data backfills must be atomic
                    # even when the caller supplies an autocommit connection.
                    cur.execute("BEGIN")
                if is_postgres and migration.version == 15:
                    fn(
                        cur,
                        expected_admin_role=admin_role,
                        runtime_role=runtime_role,
                    )
                elif is_postgres and migration.version == 16:
                    fn(cur, expected_admin_role=admin_role)
                elif is_postgres and migration.version in (17, 21, 22):
                    fn(cur, expected_admin_role=admin_role)
                elif is_postgres and migration.version in (18, 20):
                    fn(
                        cur,
                        expected_admin_role=admin_role,
                        runtime_role=runtime_role,
                    )
                else:
                    fn(cur)
                cur.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (%s, %s, %s);"
                    if is_postgres
                    else "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?);",
                    (migration.version, migration.name, time.time()),
                )
                conn.commit()
                applied_total += 1
                logger.info("Applied migration v%d: %s", migration.version, migration.name)
            except Exception as e:
                conn.rollback()
                if fail_closed:
                    raise RuntimeError(f"Migration v{migration.version} failed: {e}") from e
                logger.warning("Migration v%d (%s) skipped: %s", migration.version, migration.name, e)
    finally:
        try:
            if should_close:
                conn.close()
            else:
                # Return pooled connections to the pool instead of closing.
                try:
                    conn.rollback()
                except Exception:
                    pass
                try:
                    owner = getattr(get_connection, "__self__", None)
                    if owner is not None:
                        owner._return_connection(conn)
                    else:
                        conn.close()
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
        except Exception:
            pass
    return applied_total

               OR p_run_id IS NULL
               OR p_run_id !~ '^[A-Za-z0-9._:-]{1,128}
    Migration(1, "embedding_metadata", _m1_embedding_metadata, _m1_embedding_metadata),
    Migration(2, "migration_ledger", _m2_migration_ledger, _m2_migration_ledger),
    Migration(3, "backfill_dimension", _m3_backfill_dimension, _m3_backfill_dimension),
    Migration(4, "content_plain_search_projection", _m4_content_plain_search_projection, _m4_content_plain_search_projection),
    Migration(5, "supersession_chain", _m5_supersession_chain, _m5_supersession_chain),
    Migration(6, "agent_run_traces", _m6_agent_run_traces_sqlite, _m6_agent_run_traces_postgres),
    Migration(7, "memory_provenance", _m7_memory_provenance, _m7_memory_provenance),
    Migration(8, "subject_reference", _m8_subject_reference, _m8_subject_reference),
    Migration(9, "erasure_receipt_ledger", _m9_erasure_receipt_ledger_sqlite, _m9_erasure_receipt_ledger_postgres),
    Migration(10, "subject_erasure_tombstones", _m10_subject_erasure_tombstones_sqlite, _m10_subject_erasure_tombstones_postgres),
    Migration(11, "receipt_head_trigger", _m11_receipt_head_advance_sqlite, _m11_receipt_head_advance_postgres),
    Migration(12, "tombstone_tenant_key_binding", _m12_tombstone_tenant_key_binding_sqlite, _m12_tombstone_tenant_key_binding_postgres),
    Migration(13, "signed_tenant_context_rls", _m13_signed_tenant_context_sqlite, _m13_signed_tenant_context_postgres),
    Migration(14, "auth_table_isolation", m14_auth_table_isolation_sqlite, m14_auth_table_isolation_postgres),
    Migration(15, "granular_auth_scopes", m15_granular_auth_scopes_sqlite, m15_granular_auth_scopes_postgres),
    Migration(16, "subject_ref_key_bindings", m16_subject_ref_key_bindings_sqlite, m16_subject_ref_key_bindings_postgres),
    Migration(17, "subject_attribution_delete_guard", m17_subject_attribution_delete_guard_sqlite, m17_subject_attribution_delete_guard_postgres),
    Migration(18, "database_subject_attribution_policy", m18_subject_attribution_policy_sqlite, m18_subject_attribution_policy_postgres),
    Migration(19, "receipt_trigger_fixed_search_path", _m19_receipt_trigger_search_path_sqlite, _m19_receipt_trigger_search_path_postgres),
    Migration(20, "durable_api_key_lifecycle_operations", _m20_create_operations_sqlite, _m20_create_operations_postgres),
    Migration(21, "same_subject_memory_lineage_guard", m21_memory_lineage_guard_sqlite, m21_memory_lineage_guard_postgres),
]


def _applied_versions(cur: Any) -> set:
    try:
        cur.execute("SELECT version FROM schema_migrations;")
        rows = cur.fetchall()
        return {int(r[0] if isinstance(r, (tuple, list)) else r["version"]) for r in rows}
    except Exception:
        # Ledger table doesn't exist yet -> nothing applied.
        return set()


def _validate_applied_migration_names(cur: Any) -> None:
    """Reject a ledger whose version was previously assigned to another migration.

    A version collision between independently developed branches must never
    silently skip a required schema change. This check is deliberately
    unconditional: an ambiguous schema history is unsafe even in best-effort mode.
    """
    cur.execute("SELECT version, name FROM schema_migrations;")
    rows = cur.fetchall()
    expected = {migration.version: migration.name for migration in MIGRATIONS}
    for row in rows:
        version = int(row[0] if isinstance(row, (tuple, list)) else row["version"])
        name = row[1] if isinstance(row, (tuple, list)) else row["name"]
        expected_name = expected.get(version)
        if expected_name is None:
            raise RuntimeError(
                f"Schema migration history contains unknown version v{version} "
                f"({name!r}); this runtime is older than the database schema."
            )
        if name != expected_name:
            raise RuntimeError(
                f"Schema migration history conflict at v{version}: "
                f"ledger records {name!r}, expected {expected_name!r}. "
                "Stop deployment and reconcile the database history manually."
            )


def run_migrations(
    get_connection: Callable[[], Any],
    is_postgres: bool,
    fail_closed: bool = False,
    close_on_exit: bool = True,
    owns_connection: bool = True,
    admin_role: Optional[str] = None,
    runtime_role: Optional[str] = None,
) -> int:
    """Apply all pending forward migrations. Returns count applied. Idempotent.

    Args:
        get_connection: Callable returning a fresh connection for this run.
        is_postgres: Dialect to apply (SQLite vs PostgreSQL).
        fail_closed: Raise on migration failure instead of skipping.
        close_on_exit: If True (default), the connection is released when the run
            finishes. Set False only when the caller keeps the connection alive
            and reuses it afterwards, e.g. SQLiteMemoryStore caching its
            schema-init ':memory:' connection.
        owns_connection: If True (default), treat the returned connection as
            freshly-owned (non-pooled) and close it in the finally block. Set
            False when the connection belongs to an external pool that must be
            returned, not closed. Existing callers can rely on the default True
            (fresh connection). PGVectorMemoryStore passes a pooled connection
            and sets this False.

        The connection is closed only when ``owns_connection`` AND
        ``close_on_exit`` are both True. Otherwise it is handed back through the
        factory owner's ``_return_connection`` hook (when present) or closed as
        a last-resort fallback.
    """
    applied_total = 0
    conn = get_connection()
    should_close = owns_connection and close_on_exit
    try:
        cur = conn.cursor()
        # The ledger (v2) must exist before we can read it; bootstrap directly.
        _m2_migration_ledger(cur)
        conn.commit()

        done = _applied_versions(cur)
        _validate_applied_migration_names(cur)
        for migration in MIGRATIONS:
            if migration.version in done:
                continue
            fn = migration.postgres if is_postgres else migration.sqlite
            if fn is None:
                continue
            try:
                # SQLite's Python driver does not implicitly begin a transaction
                # for DDL. Explicitly begin each migration so schema changes and
                # the schema_migrations ledger row commit or roll back together.
                if not is_postgres:
                    conn.execute("BEGIN")
                elif bool(getattr(conn, "autocommit", False)):
                    # PostgreSQL migration DDL and data backfills must be atomic
                    # even when the caller supplies an autocommit connection.
                    cur.execute("BEGIN")
                if is_postgres and migration.version == 15:
                    fn(
                        cur,
                        expected_admin_role=admin_role,
                        runtime_role=runtime_role,
                    )
                elif is_postgres and migration.version == 16:
                    fn(cur, expected_admin_role=admin_role)
                elif is_postgres and migration.version in (17, 21):
                    fn(cur, expected_admin_role=admin_role)
                elif is_postgres and migration.version in (18, 20):
                    fn(
                        cur,
                        expected_admin_role=admin_role,
                        runtime_role=runtime_role,
                    )
                else:
                    fn(cur)
                cur.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (%s, %s, %s);"
                    if is_postgres
                    else "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?);",
                    (migration.version, migration.name, time.time()),
                )
                conn.commit()
                applied_total += 1
                logger.info("Applied migration v%d: %s", migration.version, migration.name)
            except Exception as e:
                conn.rollback()
                if fail_closed:
                    raise RuntimeError(f"Migration v{migration.version} failed: {e}") from e
                logger.warning("Migration v%d (%s) skipped: %s", migration.version, migration.name, e)
    finally:
        try:
            if should_close:
                conn.close()
            else:
                # Return pooled connections to the pool instead of closing.
                try:
                    conn.rollback()
                except Exception:
                    pass
                try:
                    owner = getattr(get_connection, "__self__", None)
                    if owner is not None:
                        owner._return_connection(conn)
                    else:
                        conn.close()
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
        except Exception:
            pass
    return applied_total

               OR pg_catalog.current_setting('app.current_tenant', true)
                    IS DISTINCT FROM p_tenant_id
               OR NOT public.synapse_tenant_context_valid(p_tenant_id) THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'agent run deletion requires a valid signed tenant context';
            END IF;
            DELETE FROM public.agent_runs
            WHERE tenant_id = p_tenant_id AND run_id = p_run_id;
            RETURN FOUND;
        END;
        $synapse_delete_agent_run$;
        """
    )
    role_ident = '"' + migration_role.replace('"', '""') + '"'
    runtime_ident = '"' + runtime_role.replace('"', '""') + '"'
    cur.execute("ALTER FUNCTION public.synapse_delete_agent_run(text,text) OWNER TO " + role_ident)
    cur.execute("REVOKE ALL ON FUNCTION public.synapse_delete_agent_run(text,text) FROM PUBLIC")
    cur.execute("GRANT EXECUTE ON FUNCTION public.synapse_delete_agent_run(text,text) TO " + runtime_ident)
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
        "FROM pg_catalog.pg_proc p "
        "WHERE p.oid = pg_catalog.to_regprocedure('public.synapse_delete_agent_run(text,text)')",
        (runtime_role,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != migration_role
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or not bool(verified[3]) or bool(verified[4])
    ):
        raise RuntimeError(
            "v22 run-deletion function must be migration-owned, SECURITY DEFINER, "
            "fixed-search-path, runtime-executable, and not executable by PUBLIC"
        )


MIGRATIONS: List[Migration] = [
    Migration(1, "embedding_metadata", _m1_embedding_metadata, _m1_embedding_metadata),
    Migration(2, "migration_ledger", _m2_migration_ledger, _m2_migration_ledger),
    Migration(3, "backfill_dimension", _m3_backfill_dimension, _m3_backfill_dimension),
    Migration(4, "content_plain_search_projection", _m4_content_plain_search_projection, _m4_content_plain_search_projection),
    Migration(5, "supersession_chain", _m5_supersession_chain, _m5_supersession_chain),
    Migration(6, "agent_run_traces", _m6_agent_run_traces_sqlite, _m6_agent_run_traces_postgres),
    Migration(7, "memory_provenance", _m7_memory_provenance, _m7_memory_provenance),
    Migration(8, "subject_reference", _m8_subject_reference, _m8_subject_reference),
    Migration(9, "erasure_receipt_ledger", _m9_erasure_receipt_ledger_sqlite, _m9_erasure_receipt_ledger_postgres),
    Migration(10, "subject_erasure_tombstones", _m10_subject_erasure_tombstones_sqlite, _m10_subject_erasure_tombstones_postgres),
    Migration(11, "receipt_head_trigger", _m11_receipt_head_advance_sqlite, _m11_receipt_head_advance_postgres),
    Migration(12, "tombstone_tenant_key_binding", _m12_tombstone_tenant_key_binding_sqlite, _m12_tombstone_tenant_key_binding_postgres),
    Migration(13, "signed_tenant_context_rls", _m13_signed_tenant_context_sqlite, _m13_signed_tenant_context_postgres),
    Migration(14, "auth_table_isolation", m14_auth_table_isolation_sqlite, m14_auth_table_isolation_postgres),
    Migration(15, "granular_auth_scopes", m15_granular_auth_scopes_sqlite, m15_granular_auth_scopes_postgres),
    Migration(16, "subject_ref_key_bindings", m16_subject_ref_key_bindings_sqlite, m16_subject_ref_key_bindings_postgres),
    Migration(17, "subject_attribution_delete_guard", m17_subject_attribution_delete_guard_sqlite, m17_subject_attribution_delete_guard_postgres),
    Migration(18, "database_subject_attribution_policy", m18_subject_attribution_policy_sqlite, m18_subject_attribution_policy_postgres),
    Migration(19, "receipt_trigger_fixed_search_path", _m19_receipt_trigger_search_path_sqlite, _m19_receipt_trigger_search_path_postgres),
    Migration(20, "durable_api_key_lifecycle_operations", _m20_create_operations_sqlite, _m20_create_operations_postgres),
    Migration(21, "same_subject_memory_lineage_guard", m21_memory_lineage_guard_sqlite, m21_memory_lineage_guard_postgres),
]


def _applied_versions(cur: Any) -> set:
    try:
        cur.execute("SELECT version FROM schema_migrations;")
        rows = cur.fetchall()
        return {int(r[0] if isinstance(r, (tuple, list)) else r["version"]) for r in rows}
    except Exception:
        # Ledger table doesn't exist yet -> nothing applied.
        return set()


def _validate_applied_migration_names(cur: Any) -> None:
    """Reject a ledger whose version was previously assigned to another migration.

    A version collision between independently developed branches must never
    silently skip a required schema change. This check is deliberately
    unconditional: an ambiguous schema history is unsafe even in best-effort mode.
    """
    cur.execute("SELECT version, name FROM schema_migrations;")
    rows = cur.fetchall()
    expected = {migration.version: migration.name for migration in MIGRATIONS}
    for row in rows:
        version = int(row[0] if isinstance(row, (tuple, list)) else row["version"])
        name = row[1] if isinstance(row, (tuple, list)) else row["name"]
        expected_name = expected.get(version)
        if expected_name is None:
            raise RuntimeError(
                f"Schema migration history contains unknown version v{version} "
                f"({name!r}); this runtime is older than the database schema."
            )
        if name != expected_name:
            raise RuntimeError(
                f"Schema migration history conflict at v{version}: "
                f"ledger records {name!r}, expected {expected_name!r}. "
                "Stop deployment and reconcile the database history manually."
            )


def run_migrations(
    get_connection: Callable[[], Any],
    is_postgres: bool,
    fail_closed: bool = False,
    close_on_exit: bool = True,
    owns_connection: bool = True,
    admin_role: Optional[str] = None,
    runtime_role: Optional[str] = None,
) -> int:
    """Apply all pending forward migrations. Returns count applied. Idempotent.

    Args:
        get_connection: Callable returning a fresh connection for this run.
        is_postgres: Dialect to apply (SQLite vs PostgreSQL).
        fail_closed: Raise on migration failure instead of skipping.
        close_on_exit: If True (default), the connection is released when the run
            finishes. Set False only when the caller keeps the connection alive
            and reuses it afterwards, e.g. SQLiteMemoryStore caching its
            schema-init ':memory:' connection.
        owns_connection: If True (default), treat the returned connection as
            freshly-owned (non-pooled) and close it in the finally block. Set
            False when the connection belongs to an external pool that must be
            returned, not closed. Existing callers can rely on the default True
            (fresh connection). PGVectorMemoryStore passes a pooled connection
            and sets this False.

        The connection is closed only when ``owns_connection`` AND
        ``close_on_exit`` are both True. Otherwise it is handed back through the
        factory owner's ``_return_connection`` hook (when present) or closed as
        a last-resort fallback.
    """
    applied_total = 0
    conn = get_connection()
    should_close = owns_connection and close_on_exit
    try:
        cur = conn.cursor()
        # The ledger (v2) must exist before we can read it; bootstrap directly.
        _m2_migration_ledger(cur)
        conn.commit()

        done = _applied_versions(cur)
        _validate_applied_migration_names(cur)
        for migration in MIGRATIONS:
            if migration.version in done:
                continue
            fn = migration.postgres if is_postgres else migration.sqlite
            if fn is None:
                continue
            try:
                # SQLite's Python driver does not implicitly begin a transaction
                # for DDL. Explicitly begin each migration so schema changes and
                # the schema_migrations ledger row commit or roll back together.
                if not is_postgres:
                    conn.execute("BEGIN")
                elif bool(getattr(conn, "autocommit", False)):
                    # PostgreSQL migration DDL and data backfills must be atomic
                    # even when the caller supplies an autocommit connection.
                    cur.execute("BEGIN")
                if is_postgres and migration.version == 15:
                    fn(
                        cur,
                        expected_admin_role=admin_role,
                        runtime_role=runtime_role,
                    )
                elif is_postgres and migration.version == 16:
                    fn(cur, expected_admin_role=admin_role)
                elif is_postgres and migration.version in (17, 21):
                    fn(cur, expected_admin_role=admin_role)
                elif is_postgres and migration.version in (18, 20):
                    fn(
                        cur,
                        expected_admin_role=admin_role,
                        runtime_role=runtime_role,
                    )
                else:
                    fn(cur)
                cur.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (%s, %s, %s);"
                    if is_postgres
                    else "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?);",
                    (migration.version, migration.name, time.time()),
                )
                conn.commit()
                applied_total += 1
                logger.info("Applied migration v%d: %s", migration.version, migration.name)
            except Exception as e:
                conn.rollback()
                if fail_closed:
                    raise RuntimeError(f"Migration v{migration.version} failed: {e}") from e
                logger.warning("Migration v%d (%s) skipped: %s", migration.version, migration.name, e)
    finally:
        try:
            if should_close:
                conn.close()
            else:
                # Return pooled connections to the pool instead of closing.
                try:
                    conn.rollback()
                except Exception:
                    pass
                try:
                    owner = getattr(get_connection, "__self__", None)
                    if owner is not None:
                        owner._return_connection(conn)
                    else:
                        conn.close()
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
        except Exception:
            pass
    return applied_total
