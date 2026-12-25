"""PostgreSQL v14 migration: isolate API-key and authentication audit data."""

import os
import re
from typing import Any


def m14_auth_table_isolation_sqlite(cur: Any) -> None:
    """SQLite has no PostgreSQL RLS/role boundary; preserve its existing behavior."""
    return


def m14_auth_table_isolation_postgres(cur: Any) -> None:
    """Protect auth tables with signed RLS and narrowly scoped SECURITY DEFINER APIs."""
    cur.execute("SELECT current_user")
    row = cur.fetchone()
    migration_role = row[0] if row else None
    if not isinstance(migration_role, str) or not re.fullmatch(
        r"[A-Za-z_][A-Za-z0-9_]{0,62}", migration_role
    ):
        raise RuntimeError("cannot resolve a safe migration role for auth-table isolation")

    runtime_role = os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app").strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", runtime_role):
        raise RuntimeError("SYNAPSE_DB_RUNTIME_ROLE is not a safe PostgreSQL role identifier")
    if runtime_role == migration_role:
        raise RuntimeError("migration and runtime database roles must be distinct")
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (runtime_role,))
    runtime_role_exists = cur.fetchone() is not None
    context_key = os.environ.get("SYNAPSE_TENANT_CONTEXT_HMAC_KEY", "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", context_key):
        raise RuntimeError(
            "SYNAPSE_TENANT_CONTEXT_HMAC_KEY must contain 64 hexadecimal characters "
            "before applying migration v14."
        )

    cur.execute("""
        CREATE TABLE IF NOT EXISTS public.api_keys (
            key_id VARCHAR(128) PRIMARY KEY,
            key_hash VARCHAR(128) NOT NULL UNIQUE,
            name VARCHAR(256) NOT NULL,
            organization_id VARCHAR(128) NOT NULL,
            project_id VARCHAR(128) NOT NULL,
            tenant_id VARCHAR(128) NOT NULL,
            scopes TEXT NOT NULL,
            role VARCHAR(64) NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            expires_at DOUBLE PRECISION,
            created_at DOUBLE PRECISION NOT NULL,
            last_used_at DOUBLE PRECISION,
            owner_id TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS public.auth_audit_logs (
            id VARCHAR(128) PRIMARY KEY,
            timestamp DOUBLE PRECISION NOT NULL,
            key_id VARCHAR(128),
            tenant_id VARCHAR(128),
            route VARCHAR(256) NOT NULL,
            action VARCHAR(64) NOT NULL,
            outcome VARCHAR(64) NOT NULL,
            client_ip VARCHAR(64),
            metadata_json TEXT
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_keys_hash ON public.api_keys(key_hash)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_keys_tenant ON public.api_keys(tenant_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_audit_time ON public.auth_audit_logs(timestamp DESC)")
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_audit_tenant_time "
        "ON public.auth_audit_logs(tenant_id, timestamp DESC)"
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
        raise RuntimeError("PostgreSQL pgcrypto extension is required for auth-table isolation")
    cur.execute(
        "SELECT hmac_key FROM synapse_private.tenant_context_keys WHERE singleton = TRUE"
    )
    stored_context_key = cur.fetchone()
    if not stored_context_key or bytes(stored_context_key[0]) != bytes.fromhex(context_key):
        raise RuntimeError(
            "database tenant-context HMAC key does not match configured secret; "
            "coordinate rotation across all application instances before migration v14."
        )
    crypto_schema = '"' + extension_schema.replace('"', '""') + '"'
    role_ident = '"' + migration_role.replace('"', '""') + '"'
    runtime_ident = '"' + runtime_role.replace('"', '""') + '"'

    context_function = """
        CREATE OR REPLACE FUNCTION public.synapse_auth_context_valid(p_scope_id text)
        RETURNS boolean
        LANGUAGE plpgsql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_context$
        DECLARE
            v_scope text;
            v_signature text;
            v_key bytea;
            v_message text;
            v_signature_bytes bytea;
            v_expected bytea;
            v_mismatch integer := 0;
            v_index integer;
        BEGIN
            v_scope := NULLIF(pg_catalog.current_setting('app.auth_scope', true), '');
            v_signature := pg_catalog.current_setting('app.auth_scope_signature', true);
            IF v_scope IS NULL OR p_scope_id IS NULL
               OR (v_scope <> '*' AND p_scope_id IS DISTINCT FROM v_scope)
               OR v_signature IS NULL OR length(v_signature) <> 64
               OR v_signature !~ '^[0-9a-f]+$' THEN
                RETURN FALSE;
            END IF;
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
                'synapse-memory-auth-v1' || pg_catalog.chr(10)
                || pg_catalog.current_database() || pg_catalog.chr(10)
                || session_user || pg_catalog.chr(10)
                || pg_catalog.pg_backend_pid()::text || pg_catalog.chr(10)
                || pg_catalog.pg_current_xact_id_if_assigned()::text || pg_catalog.chr(10)
                || v_scope;
            v_signature_bytes := pg_catalog.decode(v_signature, 'hex');
            v_expected := __CRYPTO_SCHEMA__.hmac(
                pg_catalog.convert_to(v_message, 'UTF8'), v_key, 'sha256'
            );
            IF pg_catalog.octet_length(v_signature_bytes) <> 32
               OR pg_catalog.octet_length(v_expected) <> 32 THEN
                RETURN FALSE;
            END IF;
            FOR v_index IN 0..31 LOOP
                v_mismatch := v_mismatch
                    | (pg_catalog.get_byte(v_signature_bytes, v_index)
                       # pg_catalog.get_byte(v_expected, v_index));
            END LOOP;
            RETURN v_mismatch = 0;
        EXCEPTION WHEN OTHERS THEN
            RETURN FALSE;
        END;
        $synapse_auth_context$;
    """.replace("__CRYPTO_SCHEMA__", crypto_schema)
    cur.execute(context_function)

    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_has_any_keys()
        RETURNS boolean
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_has_any$
            SELECT EXISTS (SELECT 1 FROM public.api_keys)
        $synapse_auth_has_any$;
    """)
    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_lookup_key(p_key_hash text)
        RETURNS TABLE (
            key_id varchar(128), name varchar(256), organization_id varchar(128),
            project_id varchar(128), tenant_id varchar(128), scopes text,
            "role" varchar(64), is_active integer, expires_at double precision,
            created_at double precision, last_used_at double precision, owner_id text
        )
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_lookup$
        BEGIN
            IF p_key_hash IS NULL OR length(p_key_hash) <> 64
               OR p_key_hash !~ '^[0-9a-f]+$' THEN
                RETURN;
            END IF;
            RETURN QUERY
            SELECT k.key_id, k.name, k.organization_id, k.project_id, k.tenant_id,
                   k.scopes, k.role, k.is_active, k.expires_at, k.created_at,
                   k.last_used_at, k.owner_id
            FROM public.api_keys AS k
            WHERE k.key_hash = p_key_hash
            LIMIT 1;
        END;
        $synapse_auth_lookup$;
    """)
    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_list_keys(p_organization_id text DEFAULT NULL)
        RETURNS TABLE (
            key_id varchar(128), name varchar(256), organization_id varchar(128),
            project_id varchar(128), tenant_id varchar(128), scopes text,
            "role" varchar(64), is_active integer, expires_at double precision,
            created_at double precision, last_used_at double precision, owner_id text
        )
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_list$
            SELECT k.key_id, k.name, k.organization_id, k.project_id, k.tenant_id,
                   k.scopes, k.role, k.is_active, k.expires_at, k.created_at,
                   k.last_used_at, k.owner_id
            FROM public.api_keys AS k
            WHERE (p_organization_id IS NULL OR k.organization_id = p_organization_id)
              AND public.synapse_auth_context_valid(k.organization_id)
            ORDER BY k.created_at DESC
        $synapse_auth_list$;
    """)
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
                       'admin', 'security:audit', 'auth:keys:create',
                       'auth:keys:rotate', 'auth:keys:revoke', 'memories:read',
                       'memories:write', 'memories:delete', 'memories:list',
                       'memories:trust', 'agent-runs:read', 'agent-runs:write',
                       'agent-runs:delete'
                   )
               ) THEN
                RETURN FALSE;
            END IF;
            IF (
                p_role = 'platform_admin'
                OR p_tenant_id = '*'
                OR v_scopes ?| ARRAY['admin', 'security:audit', 'memories:trust']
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
        CREATE OR REPLACE FUNCTION public.synapse_auth_touch_key(
            p_key_hash text, p_last_used_at double precision
        )
        RETURNS boolean
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_touch$
        BEGIN
            IF p_key_hash IS NULL OR length(p_key_hash) <> 64
               OR p_last_used_at IS NULL
               OR p_last_used_at::text IN ('NaN', 'Infinity', '-Infinity') THEN
                RETURN FALSE;
            END IF;
            UPDATE public.api_keys AS k
               SET last_used_at = p_last_used_at
             WHERE k.key_hash = p_key_hash
               AND k.is_active = 1
               AND (k.expires_at IS NULL OR k.expires_at > p_last_used_at)
               AND public.synapse_auth_context_valid(k.organization_id);
            RETURN FOUND;
        END;
        $synapse_auth_touch$;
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
               AND public.synapse_auth_context_valid(k.organization_id);
            RETURN FOUND;
        END;
        $synapse_auth_revoke$;
    """)
    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_append_unattributed(
            p_id text, p_timestamp double precision, p_route text,
            p_action text, p_outcome text, p_client_ip text
        )
        RETURNS boolean
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_unattributed$
        BEGIN
            IF NOT public.synapse_auth_context_valid('*')
               OR p_timestamp IS NULL
               OR p_timestamp::text IN ('NaN', 'Infinity', '-Infinity')
               OR p_outcome IS NULL OR p_outcome NOT IN (
                'DENIED_INVALID_KEY', 'DENIED_MISSING_TOKEN'
            ) OR p_id IS NULL OR length(p_id) > 128
               OR p_route IS NULL OR length(p_route) > 256
               OR p_action IS NULL OR length(p_action) > 64
               OR (p_client_ip IS NOT NULL AND length(p_client_ip) > 64) THEN
                RETURN FALSE;
            END IF;
            INSERT INTO public.auth_audit_logs (
                id, timestamp, key_id, tenant_id, route, action, outcome,
                client_ip, metadata_json
            ) VALUES (
                p_id, p_timestamp, NULL, NULL, p_route, p_action, p_outcome,
                p_client_ip, NULL
            );
            RETURN TRUE;
        END;
        $synapse_auth_unattributed$;
    """)
    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_prune_audit_logs(
            p_tenant_id text, p_before double precision
        )
        RETURNS bigint
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_prune$
        DECLARE
            v_deleted bigint;
        BEGIN
            IF p_before IS NULL OR p_before::text IN ('NaN', 'Infinity', '-Infinity') THEN
                RAISE EXCEPTION 'audit retention cutoff must be finite'
                    USING ERRCODE = '22023';
            END IF;
            DELETE FROM public.auth_audit_logs AS a
             WHERE a.timestamp < p_before
               AND (
                   (a.tenant_id IS NULL AND public.synapse_auth_context_valid('*'))
                   OR public.synapse_auth_context_valid(a.tenant_id)
               )
               AND (p_tenant_id IS NULL OR p_tenant_id = '*' OR a.tenant_id = p_tenant_id);
            GET DIAGNOSTICS v_deleted = ROW_COUNT;
            RETURN v_deleted;
        END;
        $synapse_auth_prune$;
    """)

    cur.execute("ALTER TABLE public.api_keys ENABLE ROW LEVEL SECURITY")
    cur.execute("ALTER TABLE public.api_keys NO FORCE ROW LEVEL SECURITY")
    # Remove every prior policy, not only this migration's known names.
    # A legacy permissive policy would be OR-combined with the new restrictive
    # policy and silently widen access.
    cur.execute("""
        DO $synapse_drop_auth_policies$
        DECLARE
            policy_row record;
        BEGIN
            FOR policy_row IN
                SELECT n.nspname, t.relname, p.polname
                FROM pg_policy p
                JOIN pg_class t ON t.oid = p.polrelid
                JOIN pg_namespace n ON n.oid = t.relnamespace
                WHERE n.nspname = 'public'
                  AND t.relname IN ('api_keys', 'auth_audit_logs')
            LOOP
                EXECUTE format(
                    'DROP POLICY %I ON %I.%I',
                    policy_row.polname,
                    policy_row.nspname,
                    policy_row.relname
                );
            END LOOP;
        END;
        $synapse_drop_auth_policies$;
    """)
    cur.execute("DROP POLICY IF EXISTS auth_api_keys_org_policy ON public.api_keys")
    cur.execute("""
        CREATE POLICY auth_api_keys_org_policy ON public.api_keys
        FOR ALL
        USING (public.synapse_auth_context_valid(organization_id))
        WITH CHECK (public.synapse_auth_context_valid(organization_id))
    """)
    cur.execute("ALTER TABLE public.auth_audit_logs ENABLE ROW LEVEL SECURITY")
    cur.execute("ALTER TABLE public.auth_audit_logs NO FORCE ROW LEVEL SECURITY")
    cur.execute("DROP POLICY IF EXISTS auth_audit_logs_tenant_policy ON public.auth_audit_logs")
    cur.execute("""
        CREATE POLICY auth_audit_logs_tenant_policy ON public.auth_audit_logs
        FOR ALL
        USING (
            (tenant_id IS NULL AND public.synapse_auth_context_valid('*'))
            OR public.synapse_auth_context_valid(tenant_id)
        )
        WITH CHECK (tenant_id IS NOT NULL AND public.synapse_auth_context_valid(tenant_id))
    """)

    cur.execute("ALTER TABLE public.api_keys OWNER TO " + role_ident)
    cur.execute("ALTER TABLE public.auth_audit_logs OWNER TO " + role_ident)
    function_specs = (
        ("synapse_auth_context_valid", "text"),
        ("synapse_auth_has_any_keys", ""),
        ("synapse_auth_lookup_key", "text"),
        ("synapse_auth_list_keys", "text"),
        ("synapse_auth_create_key", "text, text, text, text, text, text, text, text, double precision, double precision, text"),
        ("synapse_auth_touch_key", "text, double precision"),
        ("synapse_auth_revoke_key", "text"),
        ("synapse_auth_append_unattributed", "text, double precision, text, text, text, text"),
        ("synapse_auth_prune_audit_logs", "text, double precision"),
    )
    for function_name, identity_args in function_specs:
        cur.execute(f"ALTER FUNCTION public.{function_name}({identity_args}) OWNER TO {role_ident}")
        cur.execute(f"REVOKE ALL ON FUNCTION public.{function_name}({identity_args}) FROM PUBLIC")
        if runtime_role_exists:
            cur.execute(
                f"GRANT EXECUTE ON FUNCTION public.{function_name}({identity_args}) "
                f"TO {runtime_ident}"
            )

        # Verify every privileged entry point after CREATE/ALTER/GRANT. A
        # successful DDL statement is not sufficient evidence that the final
        # owner, fixed search_path, or PUBLIC ACL is safe.
        signature = f"public.{function_name}({identity_args})"
        execution_role = runtime_role if runtime_role_exists else migration_role
        cur.execute(
            "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), "
            "p.proconfig, pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
            "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
            "pg_catalog.acldefault('f', p.proowner))) acl "
            "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
            "FROM pg_catalog.pg_proc p WHERE p.oid = pg_catalog.to_regprocedure(%s)",
            (execution_role, signature),
        )
        function_state = cur.fetchone()
        if (
            not function_state
            or not bool(function_state[0])
            or function_state[1] != migration_role
            or list(function_state[2] or []) != ["search_path=pg_catalog"]
            or not bool(function_state[3])
            or bool(function_state[4])
        ):
            raise RuntimeError(
                "v14 auth function failed owner/path/execute/PUBLIC ACL verification: "
                + signature
            )

    cur.execute("REVOKE ALL PRIVILEGES ON TABLE public.api_keys FROM PUBLIC")
    cur.execute("REVOKE ALL PRIVILEGES ON TABLE public.auth_audit_logs FROM PUBLIC")
    cur.execute(
        'REVOKE ALL (key_id, key_hash, name, organization_id, project_id, tenant_id, '
        'scopes, "role", is_active, expires_at, created_at, last_used_at, owner_id) '
        'ON TABLE public.api_keys FROM PUBLIC'
    )
    cur.execute(
        "REVOKE ALL (id, timestamp, key_id, tenant_id, route, action, outcome, client_ip, metadata_json) "
        "ON TABLE public.auth_audit_logs FROM PUBLIC"
    )
    if runtime_role_exists:
        cur.execute("REVOKE ALL PRIVILEGES ON TABLE public.api_keys FROM " + runtime_ident)
        cur.execute("REVOKE ALL PRIVILEGES ON TABLE public.auth_audit_logs FROM " + runtime_ident)
        cur.execute(
            'REVOKE ALL (key_id, key_hash, name, organization_id, project_id, tenant_id, '
            'scopes, "role", is_active, expires_at, created_at, last_used_at, owner_id) '
            'ON TABLE public.api_keys FROM ' + runtime_ident
        )
        cur.execute(
            "REVOKE ALL (id, timestamp, key_id, tenant_id, route, action, outcome, client_ip, metadata_json) "
            "ON TABLE public.auth_audit_logs FROM " + runtime_ident
        )
        cur.execute(
            "GRANT SELECT, INSERT ON TABLE public.auth_audit_logs TO " + runtime_ident
        )
