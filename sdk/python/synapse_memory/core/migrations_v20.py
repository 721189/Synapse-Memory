"""PostgreSQL v20 migration: atomic API-key rotation."""

import os
from typing import Any


_ROTATE_SIGNATURE = (
    "public.synapse_auth_rotate_key(text,text,text,double precision,double precision)"
)


def m20_atomic_key_rotation_sqlite(cur: Any) -> None:
    """SQLite rotation is implemented as one application-managed transaction."""
    return


def m20_atomic_key_rotation_postgres(
    cur: Any,
    expected_admin_role: str | None = None,
    runtime_role: str | None = None,
) -> None:
    """Install a least-privilege SECURITY DEFINER operation for atomic rotation."""
    cur.execute("SELECT session_user, current_user")
    row = cur.fetchone()
    session_role, migration_role = row if row else (None, None)
    expected_admin = (
        expected_admin_role
        or os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")
    ).strip()
    if (
        not isinstance(migration_role, str)
        or not migration_role
        or migration_role != expected_admin
        or session_role != expected_admin
    ):
        raise RuntimeError(
            "migration v20 must connect directly as the configured database admin role"
        )

    runtime_role = (
        runtime_role
        or os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app")
    ).strip()
    cur.execute("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s", (runtime_role,))
    if cur.fetchone() is None:
        raise RuntimeError(
            f"configured runtime role {runtime_role!r} must exist before applying migration v20"
        )

    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_rotate_key(
            p_old_key_id text,
            p_new_key_id text,
            p_new_key_hash text,
            p_new_expires_at double precision,
            p_created_at double precision
        )
        RETURNS boolean
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_rotate$
        DECLARE
            v_old public.api_keys%ROWTYPE;
        BEGIN
            IF p_old_key_id IS NULL OR length(p_old_key_id) > 128
               OR p_new_key_id IS NULL OR length(p_new_key_id) > 128
               OR p_old_key_id = p_new_key_id
               OR p_new_key_hash IS NULL OR length(p_new_key_hash) <> 64
               OR p_new_key_hash !~ '^[0-9a-f]+$'
               OR p_created_at IS NULL
               OR p_created_at::text IN ('NaN', 'Infinity', '-Infinity')
               OR (p_new_expires_at IS NOT NULL
                   AND p_new_expires_at::text IN ('NaN', 'Infinity', '-Infinity')) THEN
                RETURN FALSE;
            END IF;

            SELECT k.* INTO v_old
              FROM public.api_keys AS k
             WHERE k.key_id = p_old_key_id
               AND k.is_active = 1
               AND public.synapse_auth_context_valid(k.organization_id)
             FOR UPDATE;

            IF NOT FOUND THEN
                RETURN FALSE;
            END IF;

            -- Rotation may shorten an existing lifetime but must never extend it.
            -- An unbounded key remains unbounded; expired keys cannot be rotated.
            IF (v_old.expires_at IS NULL AND p_new_expires_at IS NOT NULL)
               OR (v_old.expires_at IS NOT NULL
                   AND (p_new_expires_at IS NULL
                        OR p_new_expires_at > v_old.expires_at))
               OR (v_old.expires_at IS NOT NULL
                   AND v_old.expires_at <= p_created_at) THEN
                RETURN FALSE;
            END IF;

            INSERT INTO public.api_keys (
                key_id, key_hash, name, organization_id, project_id, tenant_id,
                scopes, role, is_active, expires_at, created_at, last_used_at, owner_id
            ) VALUES (
                p_new_key_id, p_new_key_hash, v_old.name, v_old.organization_id,
                v_old.project_id, v_old.tenant_id, v_old.scopes, v_old.role,
                1, p_new_expires_at, p_created_at, NULL, v_old.owner_id
            );

            UPDATE public.api_keys
               SET is_active = 0
             WHERE key_id = p_old_key_id
               AND is_active = 1;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'API key rotation lost its locked active target';
            END IF;
            RETURN TRUE;
        END;
        $synapse_auth_rotate$;
    """)

    role_ident = '"' + runtime_role.replace('"', '""') + '"'
    admin_ident = '"' + migration_role.replace('"', '""') + '"'
    cur.execute(f"ALTER FUNCTION {_ROTATE_SIGNATURE} OWNER TO {admin_ident}")
    cur.execute(f"REVOKE ALL ON FUNCTION {_ROTATE_SIGNATURE} FROM PUBLIC")
    cur.execute(f"GRANT EXECUTE ON FUNCTION {_ROTATE_SIGNATURE} TO {role_ident}")

    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
        "FROM pg_catalog.pg_proc p WHERE p.oid = pg_catalog.to_regprocedure(%s)",
        (runtime_role, _ROTATE_SIGNATURE),
    )
    function = cur.fetchone()
    config = function[2] if function else None
    if (
        not function
        or not bool(function[0])
        or function[1] != migration_role
        or list(config or []) != ["search_path=pg_catalog"]
        or not bool(function[3])
        or bool(function[4])
    ):
        raise RuntimeError(
            "v20 failed to establish the migration-owned, fixed-search-path, "
            "runtime-executable, non-PUBLIC rotation function"
        )
