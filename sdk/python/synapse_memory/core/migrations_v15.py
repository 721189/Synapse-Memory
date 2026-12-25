"""PostgreSQL v15 migration: persist granular authorization scopes in the DB API."""

import os
from typing import Any


def m15_granular_auth_scopes_sqlite(cur: Any) -> None:
    """SQLite uses application authorization and has no SECURITY DEFINER API."""
    return


def m15_granular_auth_scopes_postgres(
    cur: Any,
    expected_admin_role: str | None = None,
    runtime_role: str | None = None,
) -> None:
    """Extend the v14 key-creation function for the granular scope vocabulary.

    This is a new forward migration rather than an edit to v14: databases that
    have already applied v14 must receive the updated function definition.
    CREATE OR REPLACE preserves the existing function owner and ACL.
    """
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
            "migration v15 must connect directly as the configured database admin role"
        )

    runtime_role = (
        runtime_role
        or os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app")
    ).strip()
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (runtime_role,))
    if cur.fetchone() is None:
        raise RuntimeError(
            f"configured runtime role {runtime_role!r} must exist before applying migration v15"
        )

    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_create_key(
            p_key_id text, p_key_hash text, p_name text, p_organization_id text,
            p_project_id text, p_tenant_id text, p_scopes text, p_role text,
            p_expires_at double precision, p_created_at double precision, p_owner_id text
        )
        RETURNS boolean
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_create$
        DECLARE
            v_scope text;
            v_scopes jsonb;
        BEGIN
            v_scope := NULLIF(pg_catalog.current_setting('app.auth_scope', true), '');
            IF p_key_id IS NULL OR length(p_key_id) > 128
               OR p_key_hash IS NULL OR length(p_key_hash) <> 64
               OR p_key_hash !~ '^[0-9a-f]+$'
               OR p_name IS NULL OR length(p_name) > 256
               OR p_organization_id IS NULL OR length(p_organization_id) > 128
               OR p_project_id IS NULL OR length(p_project_id) > 128
               OR p_tenant_id IS NULL OR length(p_tenant_id) > 128
               OR p_role IS NULL
               OR p_role NOT IN (
                   'platform_admin', 'organization_admin', 'workspace_admin',
                   'developer', 'service', 'viewer'
               )
               OR p_scopes IS NULL
               OR p_created_at IS NULL
               OR p_created_at::text IN ('NaN', 'Infinity', '-Infinity')
               OR (p_expires_at IS NOT NULL
                   AND p_expires_at::text IN ('NaN', 'Infinity', '-Infinity'))
               OR NOT public.synapse_auth_context_valid(p_organization_id) THEN
                RETURN FALSE;
            END IF;
            BEGIN
                v_scopes := p_scopes::jsonb;
            EXCEPTION WHEN OTHERS THEN
                RETURN FALSE;
            END;
            IF pg_catalog.jsonb_typeof(v_scopes) <> 'array'
               OR EXISTS (
                   SELECT 1
                   FROM pg_catalog.jsonb_array_elements_text(v_scopes) AS scope(value)
                   WHERE scope.value IS NULL OR scope.value NOT IN (
                       'admin', 'security:audit',
                       'auth:keys:list', 'auth:keys:create',
                       'auth:keys:revoke', 'auth:keys:rotate',
                       'security:audit:read', 'security:audit:export',
                       'security:audit:prune',
                       'memories:read', 'memories:write', 'memories:delete',
                       'memories:list', 'memories:trust',
                       'agent-runs:read', 'agent-runs:write', 'agent-runs:delete'
                   )
               ) THEN
                RETURN FALSE;
            END IF;
            IF (
                p_role = 'platform_admin'
                OR p_tenant_id = '*'
                OR v_scopes ?| ARRAY[
                    'admin', 'security:audit', 'memories:trust',
                    'auth:keys:list', 'auth:keys:create',
                    'auth:keys:revoke', 'auth:keys:rotate',
                    'security:audit:read', 'security:audit:export',
                    'security:audit:prune'
                ]
            ) AND v_scope IS DISTINCT FROM '*' THEN
                RETURN FALSE;
            END IF;
            INSERT INTO public.api_keys (
                key_id, key_hash, name, organization_id, project_id, tenant_id,
                scopes, role, is_active, expires_at, created_at, last_used_at, owner_id
            ) VALUES (
                p_key_id, p_key_hash, p_name, p_organization_id, p_project_id,
                p_tenant_id, p_scopes, p_role, 1, p_expires_at, p_created_at, NULL, p_owner_id
            );
            RETURN TRUE;
        END;
        $synapse_auth_create$;
    """)

    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_revoke_key(p_key_id text)
        RETURNS boolean
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_revoke$
        BEGIN
            UPDATE public.api_keys AS k
               SET is_active = 0
             WHERE k.key_id = p_key_id
               AND k.is_active = 1
               AND public.synapse_auth_context_valid(k.organization_id);
            RETURN FOUND;
        END;
        $synapse_auth_revoke$;
    """)

    # CREATE OR REPLACE must leave both functions migration-owned, fixed-path,
    # executable by the runtime role, and unavailable to PUBLIC.
    for signature in (
        "public.synapse_auth_create_key(text,text,text,text,text,text,text,text,double precision,double precision,text)",
        "public.synapse_auth_revoke_key(text)",
    ):
        cur.execute(
            "SELECT p.prosecdef, pg_get_userbyid(p.proowner), p.proconfig, "
            "has_function_privilege(%s, p.oid, 'EXECUTE'), "
            "EXISTS (SELECT 1 FROM aclexplode(COALESCE(p.proacl, "
            "acldefault('f', p.proowner))) acl "
            "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
            "FROM pg_proc p WHERE p.oid = to_regprocedure(%s)",
            (runtime_role, signature),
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
                f"v15 failed to preserve the migration-owned, fixed-search-path, "
                f"runtime-executable, non-PUBLIC function: {signature}"
            )
