"""Schema v16: immutable tenant-scoped subject-reference key fingerprints."""

import os
import re
from typing import Any


def m16_subject_ref_key_bindings_sqlite(cur: Any) -> None:
    """Bind each tenant's key-version label to its immutable key fingerprint."""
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


def m16_subject_ref_key_bindings_postgres(
    cur: Any,
    expected_admin_role: str | None = None,
) -> None:
    """Create immutable key bindings under the signed tenant RLS boundary."""
    cur.execute("SELECT session_user, current_user")
    row = cur.fetchone()
    session_role, migration_role = row if row else (None, None)
    expected_admin = (
        expected_admin_role
        or os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")
    ).strip()
    if (
        not isinstance(migration_role, str)
        or migration_role != expected_admin
        or session_role != expected_admin
    ):
        raise RuntimeError("v16 subject-reference key bindings require the direct migration role")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS public.subject_ref_key_bindings (
            tenant_id VARCHAR(128) NOT NULL,
            key_version VARCHAR(32) NOT NULL,
            key_fingerprint VARCHAR(68) NOT NULL
                CHECK (key_fingerprint ~ '^kf1:[0-9a-f]{64}$'),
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
