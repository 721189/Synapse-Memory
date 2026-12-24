"""Schema migration v16: immutable subject-reference key-version bindings.

This migration follows PostgreSQL auth isolation (v14) and granular auth
scopes (v15). It persists a tenant-scoped fingerprint for each configured
subject-reference key version so an operator cannot silently replace key
material while reusing the same version label.
"""

from typing import Any


def m16_subject_ref_key_bindings_sqlite(cur: Any) -> None:
    """Create append-only tenant-scoped key-version fingerprints in SQLite."""
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS subject_ref_key_bindings (
            tenant_id VARCHAR(128) NOT NULL,
            key_version VARCHAR(32) NOT NULL,
            key_fingerprint VARCHAR(68) NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (tenant_id, key_version),
            CHECK (
                length(key_fingerprint) = 68
                AND substr(key_fingerprint, 1, 4) = 'kf1:'
                AND substr(key_fingerprint, 5) NOT GLOB '*[^0-9a-f]*'
            )
        );
        """
    )
    cur.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_subject_ref_key_bindings_no_update
        BEFORE UPDATE ON subject_ref_key_bindings
        BEGIN
            SELECT RAISE(ABORT, 'subject-reference key bindings are append-only');
        END;
        """
    )
    cur.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_subject_ref_key_bindings_no_delete
        BEFORE DELETE ON subject_ref_key_bindings
        BEGIN
            SELECT RAISE(ABORT, 'subject-reference key bindings are append-only');
        END;
        """
    )


def m16_subject_ref_key_bindings_postgres(cur: Any) -> None:
    """Create immutable key-version fingerprints protected by signed tenant RLS."""
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS public.subject_ref_key_bindings (
            tenant_id VARCHAR(128) NOT NULL,
            key_version VARCHAR(32) NOT NULL,
            key_fingerprint VARCHAR(68) NOT NULL
                CHECK (length(key_fingerprint) = 68 AND left(key_fingerprint, 4) = 'kf1:'),
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (tenant_id, key_version)
        );
        """
    )
    cur.execute("ALTER TABLE public.subject_ref_key_bindings ENABLE ROW LEVEL SECURITY")
    cur.execute("ALTER TABLE public.subject_ref_key_bindings FORCE ROW LEVEL SECURITY")
    cur.execute(
        "DROP POLICY IF EXISTS subject_ref_key_bindings_tenant_policy "
        "ON public.subject_ref_key_bindings"
    )
    cur.execute(
        """
        CREATE POLICY subject_ref_key_bindings_tenant_policy
        ON public.subject_ref_key_bindings FOR ALL
        USING (public.synapse_tenant_context_valid(tenant_id))
        WITH CHECK (public.synapse_tenant_context_valid(tenant_id))
        """
    )
