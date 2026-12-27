"""Schema v25: make unattributed PostgreSQL auth-audit writes retry-safe.

This is a forward-only repair for the SECURITY DEFINER function introduced in
v14. Do not edit v14 in place: deployed databases have already recorded it.
"""

from __future__ import annotations

import os
import re
from typing import Any

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_FUNCTION_SIGNATURE = (
    "public.synapse_auth_append_unattributed("
    "text,double precision,text,text,text,text)"
)


def m25_idempotent_unattributed_audit_sqlite(cur: Any) -> None:
    """SQLite uses the idempotent INSERT in SecurityManager directly."""
    return


def m25_idempotent_unattributed_audit_postgres(
    cur: Any,
    expected_admin_role: str | None = None,
    runtime_role: str | None = None,
) -> None:
    """Replace and verify the migration-owned unattributed audit function."""
    admin = (
        expected_admin_role
        or os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")
    ).strip()
    runtime = (
        runtime_role
        or os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app")
    ).strip()
    if (
        not _IDENTIFIER_RE.fullmatch(admin)
        or not _IDENTIFIER_RE.fullmatch(runtime)
        or admin == runtime
    ):
        raise RuntimeError("v25 database roles are invalid or identical")

    cur.execute("SELECT session_user, current_user")
    identity = cur.fetchone()
    if not identity or identity[0] != admin or identity[1] != admin:
        raise RuntimeError("v25 requires the direct configured migration role")

    cur.execute(
        "SELECT tableowner FROM pg_catalog.pg_tables "
        "WHERE schemaname = 'public' AND tablename = 'auth_audit_logs'"
    )
    table_owner = cur.fetchone()
    if not table_owner or table_owner[0] != admin:
        raise RuntimeError(
            "v25 requires public.auth_audit_logs to be owned by the migration role"
        )

    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s)",
        (runtime,),
    )
    runtime_exists = cur.fetchone()
    if not runtime_exists or not bool(runtime_exists[0]):
        raise RuntimeError("v25 configured runtime database role does not exist")

    cur.execute(
        "SELECT pg_catalog.pg_get_userbyid(p.proowner) "
        "FROM pg_catalog.pg_proc p "
        "WHERE p.oid = pg_catalog.to_regprocedure(%s)",
        (_FUNCTION_SIGNATURE,),
    )
    existing_function = cur.fetchone()
    if not existing_function or existing_function[0] != admin:
        raise RuntimeError(
            "v25 requires the existing unattributed audit function to be migration-owned"
        )

    cur.execute(
        """
        CREATE OR REPLACE FUNCTION public.synapse_auth_append_unattributed(
            p_id text, p_timestamp double precision, p_route text,
            p_action text, p_outcome text, p_client_ip text
        )
        RETURNS boolean
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_unattributed_v25$
        DECLARE
            v_existing_matches boolean;
        BEGIN
            IF NOT public.synapse_auth_context_valid('*')
               OR p_timestamp IS NULL
               OR p_timestamp::text IN ('NaN', 'Infinity', '-Infinity')
               OR p_outcome IS NULL OR p_outcome NOT IN (
                    'DENIED_INVALID_KEY', 'DENIED_MISSING_TOKEN'
               )
               OR p_id IS NULL OR length(p_id) > 128
               OR p_route IS NULL OR length(p_route) > 256
               OR p_action IS NULL OR length(p_action) > 64
               OR (p_client_ip IS NOT NULL AND length(p_client_ip) > 64) THEN
                RETURN FALSE;
            END IF;

            -- A retry may arrive after PostgreSQL committed the first attempt
            -- but the client lost the acknowledgement. Ignore only a
            -- duplicate primary key; all other constraint failures still
            -- surface to the caller.
            INSERT INTO public.auth_audit_logs (
                id, timestamp, key_id, tenant_id, route, action, outcome,
                client_ip, metadata_json
            ) VALUES (
                p_id, p_timestamp, NULL, NULL, p_route, p_action, p_outcome,
                p_client_ip, NULL
            )
            ON CONFLICT (id) DO NOTHING;

            IF FOUND THEN
                RETURN TRUE;
            END IF;

            -- Do not treat an unrelated row reusing the ID as a successful
            -- replay. Return true only when every persisted event field
            -- matches the original unattributed event.
            SELECT EXISTS (
                SELECT 1
                FROM public.auth_audit_logs AS existing
                WHERE existing.id = p_id
                  AND existing.timestamp = p_timestamp
                  AND existing.key_id IS NULL
                  AND existing.tenant_id IS NULL
                  AND existing.route = p_route
                  AND existing.action = p_action
                  AND existing.outcome = p_outcome
                  AND existing.client_ip IS NOT DISTINCT FROM p_client_ip
                  AND existing.metadata_json IS NULL
                  AND existing.operation_id IS NULL
            ) INTO v_existing_matches;

            RETURN COALESCE(v_existing_matches, FALSE);
        END;
        $synapse_auth_unattributed_v25$;
        """
    )

    admin_ident = '"' + admin.replace('"', '""') + '"'
    runtime_ident = '"' + runtime.replace('"', '""') + '"'
    cur.execute(
        "ALTER FUNCTION public.synapse_auth_append_unattributed("
        "text, double precision, text, text, text, text) OWNER TO "
        + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_auth_append_unattributed("
        "text, double precision, text, text, text, text) FROM PUBLIC"
    )
    cur.execute(
        "GRANT EXECUTE ON FUNCTION public.synapse_auth_append_unattributed("
        "text, double precision, text, text, text, text) TO "
        + runtime_ident
    )

    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), "
        "p.proconfig, pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
        "FROM pg_catalog.pg_proc p "
        "WHERE p.oid = pg_catalog.to_regprocedure(%s)",
        (runtime, _FUNCTION_SIGNATURE),
    )
    verified = cur.fetchone()
    if (
        not verified
        or not bool(verified[0])
        or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or not bool(verified[3])
        or bool(verified[4])
    ):
        raise RuntimeError(
            "v25 unattributed audit function must be migration-owned, "
            "SECURITY DEFINER, fixed-search-path, runtime-executable, "
            "and not executable by PUBLIC"
        )
