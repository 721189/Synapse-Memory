"""Schema v20: transactionally durable, idempotent API-key lifecycle operations."""

import os
import re
from typing import Any

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def _m20_create_operations_sqlite(cur: Any) -> None:
    """Create the durable operation ledger and bind audit rows to operations."""
    # The shared SQLite migration runner can initialize a fresh memory-store
    # database before SecurityManager has created its auth tables. Bootstrap
    # the audit table here as well so migration order is deterministic.
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS auth_audit_logs (
            id TEXT PRIMARY KEY,
            timestamp REAL NOT NULL,
            key_id TEXT,
            tenant_id TEXT,
            route TEXT NOT NULL,
            action TEXT NOT NULL,
            outcome TEXT NOT NULL,
            client_ip TEXT,
            metadata_json TEXT,
            operation_id TEXT
        )
        """
    )
    columns = {row[1] for row in cur.execute("PRAGMA table_info(auth_audit_logs)").fetchall()}
    if "operation_id" not in columns:
        cur.execute("ALTER TABLE auth_audit_logs ADD COLUMN operation_id TEXT")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS auth_key_operations (
            operation_id TEXT PRIMARY KEY,
            actor_key_id TEXT NOT NULL,
            organization_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            idempotency_hash TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            action TEXT NOT NULL CHECK (action IN ('API_KEY_CREATE', 'API_KEY_REVOKE', 'API_KEY_ROTATE')),
            outcome TEXT NOT NULL,
            target_key_id TEXT,
            replacement_key_id TEXT,
            result_json TEXT NOT NULL,
            secret_key_id TEXT,
            secret_nonce TEXT,
            secret_ciphertext TEXT,
            secret_expires_at REAL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            UNIQUE(actor_key_id, idempotency_hash)
        )
        """
    )
    cur.execute("DROP INDEX IF EXISTS idx_auth_audit_operation_id_unique")
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_auth_audit_operation_id_unique "
        "ON auth_audit_logs(operation_id, action, outcome) WHERE operation_id IS NOT NULL"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_auth_key_operations_tenant_created "
        "ON auth_key_operations(tenant_id, created_at DESC)"
    )
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_auth_key_operations_one_pending_rotation "
        "ON auth_key_operations(target_key_id) "
        "WHERE action = 'API_KEY_ROTATE' AND outcome = 'PENDING_CONFIRMATION'"
    )


def _m20_create_operations_postgres(
    cur: Any,
    expected_admin_role: str | None = None,
    runtime_role: str | None = None,
) -> None:
    """Create a migration-owned operation ledger and narrow SECDEF interfaces."""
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
        or not _IDENT_RE.fullmatch(migration_role)
    ):
        raise RuntimeError(
            "migration v20 must connect directly as the configured database admin role"
        )

    runtime = (
        runtime_role
        or os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app")
    ).strip()
    if not _IDENT_RE.fullmatch(runtime):
        raise RuntimeError("migration v20 received an invalid runtime role identifier")
    cur.execute(
        "SELECT rolsuper, rolbypassrls FROM pg_catalog.pg_roles WHERE rolname = %s",
        (migration_role,),
    )
    owner_attributes = cur.fetchone()
    if owner_attributes is None or bool(owner_attributes[0]) or bool(owner_attributes[1]):
        raise RuntimeError(
            "migration v20 owner must be neither SUPERUSER nor BYPASSRLS; "
            "SECURITY DEFINER functions must remain subject to operation-ledger RLS"
        )

    cur.execute("SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s", (runtime,))
    if cur.fetchone() is None:
        raise RuntimeError("configured PostgreSQL runtime role must exist before migration v20")

    cur.execute(
        "ALTER TABLE public.auth_audit_logs "
        "ADD COLUMN IF NOT EXISTS operation_id VARCHAR(128)"
    )
    cur.execute("""
        CREATE TABLE IF NOT EXISTS public.auth_key_operations (
            operation_id VARCHAR(128) PRIMARY KEY,
            actor_key_id VARCHAR(128) NOT NULL,
            organization_id VARCHAR(128) NOT NULL,
            tenant_id VARCHAR(128) NOT NULL,
            idempotency_hash VARCHAR(64) NOT NULL,
            request_hash VARCHAR(64) NOT NULL,
            action VARCHAR(64) NOT NULL
                CHECK (action IN ('API_KEY_CREATE', 'API_KEY_REVOKE', 'API_KEY_ROTATE')),
            outcome VARCHAR(64) NOT NULL,
            target_key_id VARCHAR(128),
            replacement_key_id VARCHAR(128),
            result_json TEXT NOT NULL,
            secret_key_id VARCHAR(64),
            secret_nonce VARCHAR(64),
            secret_ciphertext TEXT,
            secret_expires_at DOUBLE PRECISION,
            created_at DOUBLE PRECISION NOT NULL,
            updated_at DOUBLE PRECISION NOT NULL,
            CONSTRAINT auth_key_operations_actor_idempotency_unique
                UNIQUE (actor_key_id, idempotency_hash)
        )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_auth_key_operations_tenant_created "
        "ON public.auth_key_operations(tenant_id, created_at DESC)"
    )
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_auth_key_operations_one_pending_rotation "
        "ON public.auth_key_operations(target_key_id) "
        "WHERE action = 'API_KEY_ROTATE' AND outcome = 'PENDING_CONFIRMATION'"
    )
    cur.execute("DROP INDEX IF EXISTS public.idx_auth_audit_operation_id_unique")
    cur.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_auth_audit_operation_id_unique "
        "ON public.auth_audit_logs(operation_id, action, outcome) WHERE operation_id IS NOT NULL"
    )

    # Runtime gets no direct table privileges. Only the migration-owned functions
    # below can read/write operation envelopes, and they check signed org context.
    cur.execute("ALTER TABLE public.auth_key_operations ENABLE ROW LEVEL SECURITY")
    # The SECURITY DEFINER functions execute as this table owner. FORCE is
    # therefore essential: without it PostgreSQL silently bypasses this policy.
    cur.execute("ALTER TABLE public.auth_key_operations FORCE ROW LEVEL SECURITY")
    cur.execute("DROP POLICY IF EXISTS auth_key_operations_tenant_policy ON public.auth_key_operations")
    cur.execute("""
        CREATE POLICY auth_key_operations_tenant_policy
        ON public.auth_key_operations
        FOR ALL
        USING (public.synapse_auth_context_valid(organization_id))
        WITH CHECK (public.synapse_auth_context_valid(organization_id))
    """)
    cur.execute("ALTER TABLE public.auth_key_operations OWNER TO " + migration_role)
    cur.execute("REVOKE ALL PRIVILEGES ON TABLE public.auth_key_operations FROM PUBLIC")
    cur.execute("REVOKE ALL PRIVILEGES ON TABLE public.auth_key_operations FROM " + runtime)
    cur.execute(
        "REVOKE ALL (operation_id, actor_key_id, organization_id, tenant_id, "
        "idempotency_hash, request_hash, action, outcome, target_key_id, "
        "replacement_key_id, result_json, secret_key_id, secret_nonce, "
        "secret_ciphertext, secret_expires_at, created_at, updated_at) "
        "ON TABLE public.auth_key_operations FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL (operation_id, actor_key_id, organization_id, tenant_id, "
        "idempotency_hash, request_hash, action, outcome, target_key_id, "
        "replacement_key_id, result_json, secret_key_id, secret_nonce, "
        "secret_ciphertext, secret_expires_at, created_at, updated_at) "
        "ON TABLE public.auth_key_operations FROM " + runtime
    )

    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_lookup_key_operation(
            p_actor_key_id text, p_idempotency_hash text,
            p_organization_id text, p_tenant_id text
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_operation_lookup$
        DECLARE
            v_operation public.auth_key_operations%ROWTYPE;
            v_now double precision;
        BEGIN
            IF p_actor_key_id IS NULL OR length(p_actor_key_id) > 128
               OR p_idempotency_hash IS NULL OR p_idempotency_hash !~ '^[0-9a-f]{64}$'
               OR p_organization_id IS NULL OR length(p_organization_id) > 128
               OR p_tenant_id IS NULL OR length(p_tenant_id) > 128
               OR NOT public.synapse_auth_context_valid(p_organization_id) THEN
                RETURN NULL;
            END IF;
            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE actor_key_id = p_actor_key_id
               AND idempotency_hash = p_idempotency_hash;
            IF NOT FOUND THEN
                RETURN NULL;
            END IF;
            IF v_operation.organization_id <> p_organization_id
               OR v_operation.tenant_id <> p_tenant_id THEN
                RETURN pg_catalog.jsonb_build_object('scope_conflict', TRUE);
            END IF;
            IF v_operation.action = 'API_KEY_CREATE'
               AND v_operation.outcome = 'CREATED'
               AND v_operation.secret_ciphertext IS NOT NULL
               AND (
                    v_operation.secret_expires_at IS NULL
                    OR v_operation.secret_expires_at <=
                       EXTRACT(EPOCH FROM pg_catalog.clock_timestamp())
               ) THEN
                v_now := EXTRACT(EPOCH FROM pg_catalog.clock_timestamp());
                UPDATE public.auth_key_operations
                   SET secret_key_id = NULL,
                       secret_nonce = NULL,
                       secret_ciphertext = NULL,
                       secret_expires_at = NULL,
                       updated_at = v_now
                 WHERE operation_id = v_operation.operation_id
                   AND secret_ciphertext IS NOT NULL
                RETURNING * INTO v_operation;
                IF FOUND THEN
                    INSERT INTO public.auth_audit_logs (
                        id, timestamp, key_id, tenant_id, route, action,
                        outcome, client_ip, metadata_json, operation_id
                    ) VALUES (
                        'audit_' || v_operation.operation_id || '_recovery_expired',
                        v_now, v_operation.actor_key_id, v_operation.tenant_id,
                        '/api/auth/keys/create/recovery-expire',
                        'API_KEY_CREATE', 'API_KEY_CREATE:RECOVERY_EXPIRED',
                        NULL,
                        pg_catalog.jsonb_build_object(
                            'operation_id', v_operation.operation_id,
                            'target_key_id', v_operation.target_key_id,
                            'reason', 'recovery_window_expired'
                        )::text,
                        v_operation.operation_id
                    );
                END IF;
            END IF;
            RETURN pg_catalog.jsonb_build_object(
                'operation_id', v_operation.operation_id,
                'actor_key_id', v_operation.actor_key_id,
                'organization_id', v_operation.organization_id,
                'tenant_id', v_operation.tenant_id,
                'idempotency_hash', v_operation.idempotency_hash,
                'request_hash', v_operation.request_hash,
                'action', v_operation.action,
                'outcome', v_operation.outcome,
                'target_key_id', v_operation.target_key_id,
                'replacement_key_id', v_operation.replacement_key_id,
                'result_json', v_operation.result_json,
                'secret_key_id', v_operation.secret_key_id,
                'secret_nonce', v_operation.secret_nonce,
                'secret_ciphertext', v_operation.secret_ciphertext,
                'secret_expires_at', v_operation.secret_expires_at,
                'created_at', v_operation.created_at
            );
        END;
        $synapse_auth_operation_lookup$;
    """)

    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_record_key_operation(
            p_operation_id text, p_actor_key_id text,
            p_organization_id text, p_tenant_id text,
            p_idempotency_hash text, p_request_hash text,
            p_action text, p_outcome text, p_target_key_id text,
            p_replacement_key_id text, p_result_json text,
            p_secret_key_id text, p_secret_nonce text,
            p_secret_ciphertext text, p_secret_expires_at double precision,
            p_route text, p_client_ip text, p_timestamp double precision
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_operation_record$
        DECLARE
            v_existing public.auth_key_operations%ROWTYPE;
            v_inserted_id text;
            v_key_count integer;
        BEGIN
            IF p_operation_id IS NULL OR length(p_operation_id) > 128
               OR p_actor_key_id IS NULL OR length(p_actor_key_id) > 128
               OR p_organization_id IS NULL OR length(p_organization_id) > 128
               OR p_tenant_id IS NULL OR length(p_tenant_id) > 128
               OR p_idempotency_hash IS NULL OR p_idempotency_hash !~ '^[0-9a-f]{64}$'
               OR p_request_hash IS NULL OR p_request_hash !~ '^[0-9a-f]{64}$'
               OR p_action IS NULL
               OR p_action NOT IN ('API_KEY_CREATE', 'API_KEY_REVOKE', 'API_KEY_ROTATE')
               OR p_outcome IS NULL OR length(p_outcome) > 64
               OR p_result_json IS NULL OR length(p_result_json) > 8192
               OR p_route IS NULL OR length(p_route) > 256
               OR (p_client_ip IS NOT NULL AND length(p_client_ip) > 64)
               OR p_timestamp IS NULL
               OR p_timestamp::text IN ('NaN', 'Infinity', '-Infinity')
               OR (p_secret_expires_at IS NOT NULL AND
                   p_secret_expires_at::text IN ('NaN', 'Infinity', '-Infinity'))
               OR NOT public.synapse_auth_context_valid(p_organization_id) THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;
            IF (p_secret_ciphertext IS NULL) <> (p_secret_nonce IS NULL)
               OR (p_secret_ciphertext IS NULL) <> (p_secret_key_id IS NULL)
               OR (p_action IN ('API_KEY_CREATE', 'API_KEY_ROTATE') AND p_secret_ciphertext IS NULL)
               OR (p_action = 'API_KEY_REVOKE' AND p_secret_ciphertext IS NOT NULL)
               OR (p_secret_ciphertext IS NOT NULL AND (
                    p_secret_expires_at IS NULL
                    OR p_secret_expires_at <= p_timestamp
                    OR p_secret_expires_at > p_timestamp + 86400
                    OR p_secret_nonce !~ '^[A-Za-z0-9_=-]{16,64}
               )) THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;

            -- Ensure the affected key rows really belong to the signed org and
            -- the exact tenant being attributed. This rejects mismatched
            -- actor-supplied tenant metadata before audit evidence is written.
            IF p_action = 'API_KEY_CREATE' THEN
                SELECT count(*) INTO v_key_count
                  FROM public.api_keys k
                 WHERE k.key_id = p_target_key_id
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id;
                IF v_key_count <> 1 OR p_replacement_key_id IS NOT NULL THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
            ELSIF p_action = 'API_KEY_REVOKE' THEN
                SELECT count(*) INTO v_key_count
                  FROM public.api_keys k
                 WHERE k.key_id = p_target_key_id
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id;
                IF v_key_count <> 1 OR p_replacement_key_id IS NOT NULL
                   OR p_secret_ciphertext IS NOT NULL THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
            ELSE
                PERFORM 1
                  FROM public.api_keys k
                 WHERE k.key_id = p_target_key_id
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id
                   AND k.is_active = 1
                 FOR UPDATE;
                IF NOT FOUND THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
                SELECT * INTO v_existing
                  FROM public.auth_key_operations
                 WHERE action = 'API_KEY_ROTATE'
                   AND outcome = 'PENDING_CONFIRMATION'
                   AND target_key_id = p_target_key_id
                   AND organization_id = p_organization_id
                   AND tenant_id = p_tenant_id
                 FOR UPDATE;
                IF FOUND THEN
                    IF v_existing.secret_expires_at IS NULL
                       OR v_existing.secret_expires_at <= p_timestamp THEN
                        UPDATE public.api_keys
                           SET is_active = 0
                         WHERE key_id = v_existing.replacement_key_id
                           AND organization_id = p_organization_id
                           AND tenant_id = p_tenant_id
                           AND is_active = 1;
                        UPDATE public.auth_key_operations
                           SET outcome = 'EXPIRED',
                               secret_key_id = NULL,
                               secret_nonce = NULL,
                               secret_ciphertext = NULL,
                               secret_expires_at = NULL,
                               updated_at = p_timestamp
                         WHERE operation_id = v_existing.operation_id
                           AND outcome = 'PENDING_CONFIRMATION';
                        INSERT INTO public.auth_audit_logs (
                            id, timestamp, key_id, tenant_id, route, action,
                            outcome, client_ip, metadata_json, operation_id
                        ) VALUES (
                            'audit_' || v_existing.operation_id || '_expired',
                            p_timestamp, v_existing.actor_key_id, p_tenant_id,
                            '/api/auth/keys/rotate/expire',
                            'API_KEY_ROTATE', 'API_KEY_ROTATE:EXPIRED',
                            NULL,
                            pg_catalog.jsonb_build_object(
                                'operation_id', v_existing.operation_id,
                                'target_key_id', v_existing.target_key_id,
                                'replacement_key_id', v_existing.replacement_key_id
                            )::text,
                            v_existing.operation_id
                        );
                    ELSE
                        RETURN pg_catalog.jsonb_build_object('pending_conflict', TRUE);
                    END IF;
                END IF;
                SELECT count(*) INTO v_key_count
                  FROM public.api_keys k
                 WHERE k.key_id IN (p_target_key_id, p_replacement_key_id)
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id
                   AND k.is_active = 1;
                IF v_key_count <> 2 OR p_target_key_id IS NULL
                   OR p_replacement_key_id IS NULL OR p_target_key_id = p_replacement_key_id THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
            END IF;

            INSERT INTO public.auth_key_operations (
                operation_id, actor_key_id, organization_id, tenant_id,
                idempotency_hash, request_hash, action, outcome,
                target_key_id, replacement_key_id, result_json,
                secret_key_id, secret_nonce, secret_ciphertext,
                secret_expires_at, created_at, updated_at
            ) VALUES (
                p_operation_id, p_actor_key_id, p_organization_id, p_tenant_id,
                p_idempotency_hash, p_request_hash, p_action, p_outcome,
                p_target_key_id, p_replacement_key_id, p_result_json,
                p_secret_key_id, p_secret_nonce, p_secret_ciphertext,
                p_secret_expires_at, p_timestamp, p_timestamp
            )
            ON CONFLICT (actor_key_id, idempotency_hash) DO NOTHING
            RETURNING operation_id INTO v_inserted_id;

            IF v_inserted_id IS NULL THEN
                SELECT * INTO v_existing
                  FROM public.auth_key_operations
                 WHERE actor_key_id = p_actor_key_id
                   AND idempotency_hash = p_idempotency_hash;
                IF NOT FOUND OR v_existing.organization_id <> p_organization_id
                   OR v_existing.tenant_id <> p_tenant_id THEN
                    RETURN pg_catalog.jsonb_build_object('scope_conflict', TRUE);
                END IF;
                RETURN pg_catalog.jsonb_build_object(
                    'created', FALSE,
                    'operation_id', v_existing.operation_id,
                    'request_hash', v_existing.request_hash,
                    'action', v_existing.action,
                    'outcome', v_existing.outcome,
                    'target_key_id', v_existing.target_key_id,
                    'replacement_key_id', v_existing.replacement_key_id,
                    'result_json', v_existing.result_json,
                    'secret_key_id', v_existing.secret_key_id,
                    'secret_nonce', v_existing.secret_nonce,
                    'secret_ciphertext', v_existing.secret_ciphertext,
                    'secret_expires_at', v_existing.secret_expires_at
                );
            END IF;

            INSERT INTO public.auth_audit_logs (
                id, timestamp, key_id, tenant_id, route, action, outcome,
                client_ip, metadata_json, operation_id
            ) VALUES (
                'audit_' || p_operation_id, p_timestamp, p_actor_key_id,
                p_tenant_id, p_route, p_action, p_action || ':' || p_outcome,
                p_client_ip,
                pg_catalog.jsonb_build_object(
                    'operation_id', p_operation_id,
                    'target_key_id', p_target_key_id,
                    'replacement_key_id', p_replacement_key_id
                )::text,
                p_operation_id
            );
            RETURN pg_catalog.jsonb_build_object(
                'created', TRUE,
                'operation_id', p_operation_id,
                'request_hash', p_request_hash,
                'action', p_action,
                'outcome', p_outcome,
                'target_key_id', p_target_key_id,
                'replacement_key_id', p_replacement_key_id,
                'result_json', p_result_json,
                'secret_key_id', p_secret_key_id,
                'secret_nonce', p_secret_nonce,
                'secret_ciphertext', p_secret_ciphertext,
                'secret_expires_at', p_secret_expires_at
            );
        END;
        $synapse_auth_operation_record$;
    """)

    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_confirm_key_rotation(
            p_operation_id text, p_replacement_key_id text,
            p_replacement_key_hash text, p_organization_id text, p_tenant_id text,
            p_timestamp double precision, p_route text, p_client_ip text
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_rotation_confirm$
        DECLARE
            v_operation public.auth_key_operations%ROWTYPE;
            v_changed boolean := false;
            v_target_expiry double precision;
            v_target_active integer;
        BEGIN
            IF p_operation_id IS NULL OR length(p_operation_id) > 128
               OR p_replacement_key_id IS NULL OR length(p_replacement_key_id) > 128
               OR p_replacement_key_hash IS NULL OR p_replacement_key_hash !~ '^[0-9a-f]{64}$'
               OR p_organization_id IS NULL OR length(p_organization_id) > 128
               OR p_tenant_id IS NULL OR length(p_tenant_id) > 128
               OR p_timestamp IS NULL
               OR p_timestamp::text IN ('NaN', 'Infinity', '-Infinity')
               OR p_route IS NULL OR length(p_route) > 256
               OR (p_client_ip IS NOT NULL AND length(p_client_ip) > 64)
               OR NOT public.synapse_auth_context_valid(p_organization_id) THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;

            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            IF v_operation.replacement_key_id <> p_replacement_key_id THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;

            -- Lock the original key before the operation row. Rotation prepare
            -- uses the same order, preventing confirm/prepare lock inversion.
            v_target_active := NULL;
            SELECT is_active INTO v_target_active
              FROM public.api_keys
             WHERE key_id = v_operation.target_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;

            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            IF v_operation.replacement_key_id <> p_replacement_key_id THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;
            PERFORM 1 FROM public.api_keys
             WHERE key_id = p_replacement_key_id
               AND key_hash = p_replacement_key_hash
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;
            IF v_operation.outcome = 'ROTATED' THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'ROTATED',
                    'operation_id', v_operation.operation_id,
                    'old_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                );
            END IF;
            IF v_operation.outcome <> 'PENDING_CONFIRMATION' THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', v_operation.outcome,
                    'operation_id', v_operation.operation_id
                );
            END IF;
            IF v_target_active IS DISTINCT FROM 1 THEN
                UPDATE public.api_keys
                   SET is_active = 0
                 WHERE key_id = v_operation.replacement_key_id
                   AND organization_id = p_organization_id
                   AND tenant_id = p_tenant_id
                   AND is_active = 1;
                UPDATE public.auth_key_operations
                   SET outcome = 'ABORTED',
                       secret_key_id = NULL, secret_nonce = NULL,
                       secret_ciphertext = NULL, secret_expires_at = NULL,
                       updated_at = p_timestamp
                 WHERE operation_id = p_operation_id
                   AND outcome = 'PENDING_CONFIRMATION';
                INSERT INTO public.auth_audit_logs (
                    id, timestamp, key_id, tenant_id, route, action, outcome,
                    client_ip, metadata_json, operation_id
                ) VALUES (
                    'audit_' || p_operation_id || '_aborted', p_timestamp,
                    p_replacement_key_id, p_tenant_id, p_route,
                    'API_KEY_ROTATE', 'API_KEY_ROTATE:ABORTED', p_client_ip,
                    pg_catalog.jsonb_build_object(
                        'operation_id', p_operation_id,
                        'target_key_id', v_operation.target_key_id,
                        'replacement_key_id', v_operation.replacement_key_id,
                        'reason', 'original_key_revoked_before_confirmation'
                    )::text, p_operation_id
                );
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'ABORTED',
                    'operation_id', p_operation_id,
                    'old_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                );
            END IF;
            IF v_operation.secret_expires_at IS NULL
               OR p_timestamp >= v_operation.secret_expires_at THEN
                UPDATE public.api_keys
                   SET is_active = 0
                 WHERE key_id = v_operation.replacement_key_id
                   AND organization_id = p_organization_id
                   AND tenant_id = p_tenant_id
                   AND is_active = 1;
                UPDATE public.auth_key_operations
                   SET outcome = 'EXPIRED',
                       secret_key_id = NULL, secret_nonce = NULL,
                       secret_ciphertext = NULL, secret_expires_at = NULL,
                       updated_at = p_timestamp
                 WHERE operation_id = p_operation_id;
                INSERT INTO public.auth_audit_logs (
                    id, timestamp, key_id, tenant_id, route, action, outcome,
                    client_ip, metadata_json, operation_id
                ) VALUES (
                    'audit_' || p_operation_id || '_expired', p_timestamp,
                    v_operation.actor_key_id, p_tenant_id, p_route,
                    'API_KEY_ROTATE', 'API_KEY_ROTATE:EXPIRED', p_client_ip,
                    pg_catalog.jsonb_build_object(
                        'operation_id', p_operation_id,
                        'target_key_id', v_operation.target_key_id,
                        'replacement_key_id', v_operation.replacement_key_id
                    )::text, p_operation_id
                );
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'EXPIRED',
                    'operation_id', p_operation_id,
                    'old_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                );
            END IF;

            v_target_expiry := NULLIF(
                v_operation.result_json::jsonb ->> 'expires_at', ''
            )::double precision;
            UPDATE public.api_keys
               SET expires_at = v_target_expiry
             WHERE key_id = v_operation.replacement_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;
            UPDATE public.api_keys
               SET is_active = 0
             WHERE key_id = v_operation.target_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1;
            v_changed := FOUND;
            IF NOT v_changed THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;

            UPDATE public.auth_key_operations
               SET outcome = 'ROTATED',
                   secret_key_id = NULL, secret_nonce = NULL,
                   secret_ciphertext = NULL, secret_expires_at = NULL,
                   updated_at = p_timestamp
             WHERE operation_id = p_operation_id;
            INSERT INTO public.auth_audit_logs (
                id, timestamp, key_id, tenant_id, route, action, outcome,
                client_ip, metadata_json, operation_id
            ) VALUES (
                'audit_' || p_operation_id || '_confirmed', p_timestamp,
                p_replacement_key_id, p_tenant_id, p_route,
                'API_KEY_ROTATE', 'API_KEY_ROTATE:ROTATED', p_client_ip,
                pg_catalog.jsonb_build_object(
                    'operation_id', p_operation_id,
                    'target_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                )::text, p_operation_id
            );
            RETURN pg_catalog.jsonb_build_object(
                'status', 'ROTATED',
                'operation_id', p_operation_id,
                'old_key_id', v_operation.target_key_id,
                'replacement_key_id', v_operation.replacement_key_id
            );
        END;
        $synapse_auth_rotation_confirm$;
    """)

    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_expire_pending_key_rotation(
            p_operation_id text, p_organization_id text, p_tenant_id text,
            p_timestamp double precision, p_route text, p_client_ip text
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_rotation_expire$
        DECLARE
            v_operation public.auth_key_operations%ROWTYPE;
        BEGIN
            IF p_operation_id IS NULL OR length(p_operation_id) > 128
               OR p_organization_id IS NULL OR length(p_organization_id) > 128
               OR p_tenant_id IS NULL OR length(p_tenant_id) > 128
               OR p_timestamp IS NULL
               OR p_timestamp::text IN ('NaN', 'Infinity', '-Infinity')
               OR p_route IS NULL OR length(p_route) > 256
               OR (p_client_ip IS NOT NULL AND length(p_client_ip) > 64)
               OR NOT public.synapse_auth_context_valid(p_organization_id) THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;
            -- Match the prepare/confirm lock order: original key first,
            -- operation row second, replacement key last. Taking the operation
            -- lock first here can deadlock with confirmation under contention.
            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            PERFORM 1
              FROM public.api_keys
             WHERE key_id = v_operation.target_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;
            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            IF v_operation.outcome <> 'PENDING_CONFIRMATION' THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', v_operation.outcome,
                    'operation_id', v_operation.operation_id
                );
            END IF;
            IF v_operation.secret_expires_at IS NOT NULL
               AND p_timestamp < v_operation.secret_expires_at THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'PENDING_CONFIRMATION',
                    'operation_id', v_operation.operation_id
                );
            END IF;

            UPDATE public.api_keys
               SET is_active = 0
             WHERE key_id = v_operation.replacement_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1;
            UPDATE public.auth_key_operations
               SET outcome = 'EXPIRED',
                   secret_key_id = NULL, secret_nonce = NULL,
                   secret_ciphertext = NULL, secret_expires_at = NULL,
                   updated_at = p_timestamp
             WHERE operation_id = p_operation_id
               AND outcome = 'PENDING_CONFIRMATION';
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;
            INSERT INTO public.auth_audit_logs (
                id, timestamp, key_id, tenant_id, route, action, outcome,
                client_ip, metadata_json, operation_id
            ) VALUES (
                'audit_' || p_operation_id || '_expired', p_timestamp,
                v_operation.actor_key_id, p_tenant_id, p_route,
                'API_KEY_ROTATE', 'API_KEY_ROTATE:EXPIRED', p_client_ip,
                pg_catalog.jsonb_build_object(
                    'operation_id', p_operation_id,
                    'target_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                )::text, p_operation_id
            );
            RETURN pg_catalog.jsonb_build_object(
                'status', 'EXPIRED',
                'operation_id', p_operation_id,
                'old_key_id', v_operation.target_key_id,
                'replacement_key_id', v_operation.replacement_key_id
            );
        END;
        $synapse_auth_rotation_expire$;
    """)

    function_specs = (
        (
            "synapse_auth_lookup_key_operation",
            "text, text, text, text",
        ),
        (
            "synapse_auth_record_key_operation",
            "text, text, text, text, text, text, text, text, text, text, text, "
            "text, text, text, double precision, text, text, double precision",
        ),
        (
            "synapse_auth_confirm_key_rotation",
            "text, text, text, text, text, double precision, text, text",
        ),
        (
            "synapse_auth_expire_pending_key_rotation",
            "text, text, text, double precision, text, text",
        ),
    )
    for function_name, identity_args in function_specs:
        signature = f"public.{function_name}({identity_args})"
        cur.execute(f"ALTER FUNCTION {signature} OWNER TO " + migration_role)
        cur.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        cur.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO " + runtime)

    # Verify the runtime cannot bypass the functions, and every entry point is
    # migration-owned, SECURITY DEFINER, fixed-path and non-PUBLIC.
    cur.execute(
        "SELECT has_table_privilege(%s, 'public.auth_key_operations', 'SELECT'), "
        "has_table_privilege(%s, 'public.auth_key_operations', 'INSERT'), "
        "has_table_privilege(%s, 'public.auth_key_operations', 'UPDATE'), "
        "has_table_privilege(%s, 'public.auth_key_operations', 'DELETE')",
        (runtime, runtime, runtime, runtime),
    )
    privileges = cur.fetchone()
    if not privileges or any(bool(value) for value in privileges):
        raise RuntimeError("v20 unexpectedly grants runtime direct access to auth_key_operations")

    for function_name, identity_args in function_specs:
        signature = f"public.{function_name}({identity_args})"
        cur.execute(
            "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
            "has_function_privilege(%s, p.oid, 'EXECUTE'), "
            "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
            "pg_catalog.acldefault('f', p.proowner))) acl "
            "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
            "FROM pg_catalog.pg_proc p WHERE p.oid = pg_catalog.to_regprocedure(%s)",
            (runtime, signature),
        )
        fn = cur.fetchone()
        if (
            not fn or not bool(fn[0]) or fn[1] != migration_role
            or list(fn[2] or []) != ["search_path=pg_catalog"]
            or not bool(fn[3]) or bool(fn[4])
        ):
            raise RuntimeError(
                f"v20 function failed owner/path/ACL validation: {signature}"
            )

    cur.execute(
        "SELECT c.relowner = r.oid, c.relrowsecurity, c.relforcerowsecurity "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_roles r ON r.rolname = %s "
        "WHERE c.oid = 'public.auth_key_operations'::pg_catalog.regclass",
        (migration_role,),
    )
    table_state = cur.fetchone()
    if not table_state or not bool(table_state[0]) or not bool(table_state[1]) or not bool(table_state[2]):
        raise RuntimeError("v20 operation table owner or RLS configuration is invalid")

                    OR length(p_secret_ciphertext) < 16
                    OR length(p_secret_ciphertext) > 4096
                    OR p_secret_ciphertext !~ '^[A-Za-z0-9_=-]+
               )) THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;

            -- Ensure the affected key rows really belong to the signed org and
            -- the exact tenant being attributed. This rejects mismatched
            -- actor-supplied tenant metadata before audit evidence is written.
            IF p_action = 'API_KEY_CREATE' THEN
                SELECT count(*) INTO v_key_count
                  FROM public.api_keys k
                 WHERE k.key_id = p_target_key_id
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id;
                IF v_key_count <> 1 OR p_replacement_key_id IS NOT NULL THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
            ELSIF p_action = 'API_KEY_REVOKE' THEN
                SELECT count(*) INTO v_key_count
                  FROM public.api_keys k
                 WHERE k.key_id = p_target_key_id
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id;
                IF v_key_count <> 1 OR p_replacement_key_id IS NOT NULL
                   OR p_secret_ciphertext IS NOT NULL THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
            ELSE
                PERFORM 1
                  FROM public.api_keys k
                 WHERE k.key_id = p_target_key_id
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id
                   AND k.is_active = 1
                 FOR UPDATE;
                IF NOT FOUND THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
                SELECT * INTO v_existing
                  FROM public.auth_key_operations
                 WHERE action = 'API_KEY_ROTATE'
                   AND outcome = 'PENDING_CONFIRMATION'
                   AND target_key_id = p_target_key_id
                   AND organization_id = p_organization_id
                   AND tenant_id = p_tenant_id
                 FOR UPDATE;
                IF FOUND THEN
                    IF v_existing.secret_expires_at IS NULL
                       OR v_existing.secret_expires_at <= p_timestamp THEN
                        UPDATE public.api_keys
                           SET is_active = 0
                         WHERE key_id = v_existing.replacement_key_id
                           AND organization_id = p_organization_id
                           AND tenant_id = p_tenant_id
                           AND is_active = 1;
                        UPDATE public.auth_key_operations
                           SET outcome = 'EXPIRED',
                               secret_key_id = NULL,
                               secret_nonce = NULL,
                               secret_ciphertext = NULL,
                               secret_expires_at = NULL,
                               updated_at = p_timestamp
                         WHERE operation_id = v_existing.operation_id
                           AND outcome = 'PENDING_CONFIRMATION';
                        INSERT INTO public.auth_audit_logs (
                            id, timestamp, key_id, tenant_id, route, action,
                            outcome, client_ip, metadata_json, operation_id
                        ) VALUES (
                            'audit_' || v_existing.operation_id || '_expired',
                            p_timestamp, v_existing.actor_key_id, p_tenant_id,
                            '/api/auth/keys/rotate/expire',
                            'API_KEY_ROTATE', 'API_KEY_ROTATE:EXPIRED',
                            NULL,
                            pg_catalog.jsonb_build_object(
                                'operation_id', v_existing.operation_id,
                                'target_key_id', v_existing.target_key_id,
                                'replacement_key_id', v_existing.replacement_key_id
                            )::text,
                            v_existing.operation_id
                        );
                    ELSE
                        RETURN pg_catalog.jsonb_build_object('pending_conflict', TRUE);
                    END IF;
                END IF;
                SELECT count(*) INTO v_key_count
                  FROM public.api_keys k
                 WHERE k.key_id IN (p_target_key_id, p_replacement_key_id)
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id
                   AND k.is_active = 1;
                IF v_key_count <> 2 OR p_target_key_id IS NULL
                   OR p_replacement_key_id IS NULL OR p_target_key_id = p_replacement_key_id THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
            END IF;

            INSERT INTO public.auth_key_operations (
                operation_id, actor_key_id, organization_id, tenant_id,
                idempotency_hash, request_hash, action, outcome,
                target_key_id, replacement_key_id, result_json,
                secret_key_id, secret_nonce, secret_ciphertext,
                secret_expires_at, created_at, updated_at
            ) VALUES (
                p_operation_id, p_actor_key_id, p_organization_id, p_tenant_id,
                p_idempotency_hash, p_request_hash, p_action, p_outcome,
                p_target_key_id, p_replacement_key_id, p_result_json,
                p_secret_key_id, p_secret_nonce, p_secret_ciphertext,
                p_secret_expires_at, p_timestamp, p_timestamp
            )
            ON CONFLICT (actor_key_id, idempotency_hash) DO NOTHING
            RETURNING operation_id INTO v_inserted_id;

            IF v_inserted_id IS NULL THEN
                SELECT * INTO v_existing
                  FROM public.auth_key_operations
                 WHERE actor_key_id = p_actor_key_id
                   AND idempotency_hash = p_idempotency_hash;
                IF NOT FOUND OR v_existing.organization_id <> p_organization_id
                   OR v_existing.tenant_id <> p_tenant_id THEN
                    RETURN pg_catalog.jsonb_build_object('scope_conflict', TRUE);
                END IF;
                RETURN pg_catalog.jsonb_build_object(
                    'created', FALSE,
                    'operation_id', v_existing.operation_id,
                    'request_hash', v_existing.request_hash,
                    'action', v_existing.action,
                    'outcome', v_existing.outcome,
                    'target_key_id', v_existing.target_key_id,
                    'replacement_key_id', v_existing.replacement_key_id,
                    'result_json', v_existing.result_json,
                    'secret_key_id', v_existing.secret_key_id,
                    'secret_nonce', v_existing.secret_nonce,
                    'secret_ciphertext', v_existing.secret_ciphertext,
                    'secret_expires_at', v_existing.secret_expires_at
                );
            END IF;

            INSERT INTO public.auth_audit_logs (
                id, timestamp, key_id, tenant_id, route, action, outcome,
                client_ip, metadata_json, operation_id
            ) VALUES (
                'audit_' || p_operation_id, p_timestamp, p_actor_key_id,
                p_tenant_id, p_route, p_action, p_action || ':' || p_outcome,
                p_client_ip,
                pg_catalog.jsonb_build_object(
                    'operation_id', p_operation_id,
                    'target_key_id', p_target_key_id,
                    'replacement_key_id', p_replacement_key_id
                )::text,
                p_operation_id
            );
            RETURN pg_catalog.jsonb_build_object(
                'created', TRUE,
                'operation_id', p_operation_id,
                'request_hash', p_request_hash,
                'action', p_action,
                'outcome', p_outcome,
                'target_key_id', p_target_key_id,
                'replacement_key_id', p_replacement_key_id,
                'result_json', p_result_json,
                'secret_key_id', p_secret_key_id,
                'secret_nonce', p_secret_nonce,
                'secret_ciphertext', p_secret_ciphertext,
                'secret_expires_at', p_secret_expires_at
            );
        END;
        $synapse_auth_operation_record$;
    """)

    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_confirm_key_rotation(
            p_operation_id text, p_replacement_key_id text,
            p_replacement_key_hash text, p_organization_id text, p_tenant_id text,
            p_timestamp double precision, p_route text, p_client_ip text
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_rotation_confirm$
        DECLARE
            v_operation public.auth_key_operations%ROWTYPE;
            v_changed boolean := false;
            v_target_expiry double precision;
            v_target_active integer;
        BEGIN
            IF p_operation_id IS NULL OR length(p_operation_id) > 128
               OR p_replacement_key_id IS NULL OR length(p_replacement_key_id) > 128
               OR p_replacement_key_hash IS NULL OR p_replacement_key_hash !~ '^[0-9a-f]{64}$'
               OR p_organization_id IS NULL OR length(p_organization_id) > 128
               OR p_tenant_id IS NULL OR length(p_tenant_id) > 128
               OR p_timestamp IS NULL
               OR p_timestamp::text IN ('NaN', 'Infinity', '-Infinity')
               OR p_route IS NULL OR length(p_route) > 256
               OR (p_client_ip IS NOT NULL AND length(p_client_ip) > 64)
               OR NOT public.synapse_auth_context_valid(p_organization_id) THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;

            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            IF v_operation.replacement_key_id <> p_replacement_key_id THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;

            -- Lock the original key before the operation row. Rotation prepare
            -- uses the same order, preventing confirm/prepare lock inversion.
            v_target_active := NULL;
            SELECT is_active INTO v_target_active
              FROM public.api_keys
             WHERE key_id = v_operation.target_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;

            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            IF v_operation.replacement_key_id <> p_replacement_key_id THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;
            PERFORM 1 FROM public.api_keys
             WHERE key_id = p_replacement_key_id
               AND key_hash = p_replacement_key_hash
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;
            IF v_operation.outcome = 'ROTATED' THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'ROTATED',
                    'operation_id', v_operation.operation_id,
                    'old_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                );
            END IF;
            IF v_operation.outcome <> 'PENDING_CONFIRMATION' THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', v_operation.outcome,
                    'operation_id', v_operation.operation_id
                );
            END IF;
            IF v_target_active IS DISTINCT FROM 1 THEN
                UPDATE public.api_keys
                   SET is_active = 0
                 WHERE key_id = v_operation.replacement_key_id
                   AND organization_id = p_organization_id
                   AND tenant_id = p_tenant_id
                   AND is_active = 1;
                UPDATE public.auth_key_operations
                   SET outcome = 'ABORTED',
                       secret_key_id = NULL, secret_nonce = NULL,
                       secret_ciphertext = NULL, secret_expires_at = NULL,
                       updated_at = p_timestamp
                 WHERE operation_id = p_operation_id
                   AND outcome = 'PENDING_CONFIRMATION';
                INSERT INTO public.auth_audit_logs (
                    id, timestamp, key_id, tenant_id, route, action, outcome,
                    client_ip, metadata_json, operation_id
                ) VALUES (
                    'audit_' || p_operation_id || '_aborted', p_timestamp,
                    p_replacement_key_id, p_tenant_id, p_route,
                    'API_KEY_ROTATE', 'API_KEY_ROTATE:ABORTED', p_client_ip,
                    pg_catalog.jsonb_build_object(
                        'operation_id', p_operation_id,
                        'target_key_id', v_operation.target_key_id,
                        'replacement_key_id', v_operation.replacement_key_id,
                        'reason', 'original_key_revoked_before_confirmation'
                    )::text, p_operation_id
                );
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'ABORTED',
                    'operation_id', p_operation_id,
                    'old_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                );
            END IF;
            IF v_operation.secret_expires_at IS NULL
               OR p_timestamp >= v_operation.secret_expires_at THEN
                UPDATE public.api_keys
                   SET is_active = 0
                 WHERE key_id = v_operation.replacement_key_id
                   AND organization_id = p_organization_id
                   AND tenant_id = p_tenant_id
                   AND is_active = 1;
                UPDATE public.auth_key_operations
                   SET outcome = 'EXPIRED',
                       secret_key_id = NULL, secret_nonce = NULL,
                       secret_ciphertext = NULL, secret_expires_at = NULL,
                       updated_at = p_timestamp
                 WHERE operation_id = p_operation_id;
                INSERT INTO public.auth_audit_logs (
                    id, timestamp, key_id, tenant_id, route, action, outcome,
                    client_ip, metadata_json, operation_id
                ) VALUES (
                    'audit_' || p_operation_id || '_expired', p_timestamp,
                    v_operation.actor_key_id, p_tenant_id, p_route,
                    'API_KEY_ROTATE', 'API_KEY_ROTATE:EXPIRED', p_client_ip,
                    pg_catalog.jsonb_build_object(
                        'operation_id', p_operation_id,
                        'target_key_id', v_operation.target_key_id,
                        'replacement_key_id', v_operation.replacement_key_id
                    )::text, p_operation_id
                );
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'EXPIRED',
                    'operation_id', p_operation_id,
                    'old_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                );
            END IF;

            v_target_expiry := NULLIF(
                v_operation.result_json::jsonb ->> 'expires_at', ''
            )::double precision;
            UPDATE public.api_keys
               SET expires_at = v_target_expiry
             WHERE key_id = v_operation.replacement_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;
            UPDATE public.api_keys
               SET is_active = 0
             WHERE key_id = v_operation.target_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1;
            v_changed := FOUND;
            IF NOT v_changed THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;

            UPDATE public.auth_key_operations
               SET outcome = 'ROTATED',
                   secret_key_id = NULL, secret_nonce = NULL,
                   secret_ciphertext = NULL, secret_expires_at = NULL,
                   updated_at = p_timestamp
             WHERE operation_id = p_operation_id;
            INSERT INTO public.auth_audit_logs (
                id, timestamp, key_id, tenant_id, route, action, outcome,
                client_ip, metadata_json, operation_id
            ) VALUES (
                'audit_' || p_operation_id || '_confirmed', p_timestamp,
                p_replacement_key_id, p_tenant_id, p_route,
                'API_KEY_ROTATE', 'API_KEY_ROTATE:ROTATED', p_client_ip,
                pg_catalog.jsonb_build_object(
                    'operation_id', p_operation_id,
                    'target_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                )::text, p_operation_id
            );
            RETURN pg_catalog.jsonb_build_object(
                'status', 'ROTATED',
                'operation_id', p_operation_id,
                'old_key_id', v_operation.target_key_id,
                'replacement_key_id', v_operation.replacement_key_id
            );
        END;
        $synapse_auth_rotation_confirm$;
    """)

    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_expire_pending_key_rotation(
            p_operation_id text, p_organization_id text, p_tenant_id text,
            p_timestamp double precision, p_route text, p_client_ip text
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_rotation_expire$
        DECLARE
            v_operation public.auth_key_operations%ROWTYPE;
        BEGIN
            IF p_operation_id IS NULL OR length(p_operation_id) > 128
               OR p_organization_id IS NULL OR length(p_organization_id) > 128
               OR p_tenant_id IS NULL OR length(p_tenant_id) > 128
               OR p_timestamp IS NULL
               OR p_timestamp::text IN ('NaN', 'Infinity', '-Infinity')
               OR p_route IS NULL OR length(p_route) > 256
               OR (p_client_ip IS NOT NULL AND length(p_client_ip) > 64)
               OR NOT public.synapse_auth_context_valid(p_organization_id) THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;
            -- Match the prepare/confirm lock order: original key first,
            -- operation row second, replacement key last. Taking the operation
            -- lock first here can deadlock with confirmation under contention.
            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            PERFORM 1
              FROM public.api_keys
             WHERE key_id = v_operation.target_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;
            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            IF v_operation.outcome <> 'PENDING_CONFIRMATION' THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', v_operation.outcome,
                    'operation_id', v_operation.operation_id
                );
            END IF;
            IF v_operation.secret_expires_at IS NOT NULL
               AND p_timestamp < v_operation.secret_expires_at THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'PENDING_CONFIRMATION',
                    'operation_id', v_operation.operation_id
                );
            END IF;

            UPDATE public.api_keys
               SET is_active = 0
             WHERE key_id = v_operation.replacement_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1;
            UPDATE public.auth_key_operations
               SET outcome = 'EXPIRED',
                   secret_key_id = NULL, secret_nonce = NULL,
                   secret_ciphertext = NULL, secret_expires_at = NULL,
                   updated_at = p_timestamp
             WHERE operation_id = p_operation_id
               AND outcome = 'PENDING_CONFIRMATION';
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;
            INSERT INTO public.auth_audit_logs (
                id, timestamp, key_id, tenant_id, route, action, outcome,
                client_ip, metadata_json, operation_id
            ) VALUES (
                'audit_' || p_operation_id || '_expired', p_timestamp,
                v_operation.actor_key_id, p_tenant_id, p_route,
                'API_KEY_ROTATE', 'API_KEY_ROTATE:EXPIRED', p_client_ip,
                pg_catalog.jsonb_build_object(
                    'operation_id', p_operation_id,
                    'target_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                )::text, p_operation_id
            );
            RETURN pg_catalog.jsonb_build_object(
                'status', 'EXPIRED',
                'operation_id', p_operation_id,
                'old_key_id', v_operation.target_key_id,
                'replacement_key_id', v_operation.replacement_key_id
            );
        END;
        $synapse_auth_rotation_expire$;
    """)

    function_specs = (
        (
            "synapse_auth_lookup_key_operation",
            "text, text, text, text",
        ),
        (
            "synapse_auth_record_key_operation",
            "text, text, text, text, text, text, text, text, text, text, text, "
            "text, text, text, double precision, text, text, double precision",
        ),
        (
            "synapse_auth_confirm_key_rotation",
            "text, text, text, text, text, double precision, text, text",
        ),
        (
            "synapse_auth_expire_pending_key_rotation",
            "text, text, text, double precision, text, text",
        ),
    )
    for function_name, identity_args in function_specs:
        signature = f"public.{function_name}({identity_args})"
        cur.execute(f"ALTER FUNCTION {signature} OWNER TO " + migration_role)
        cur.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        cur.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO " + runtime)

    # Verify the runtime cannot bypass the functions, and every entry point is
    # migration-owned, SECURITY DEFINER, fixed-path and non-PUBLIC.
    cur.execute(
        "SELECT has_table_privilege(%s, 'public.auth_key_operations', 'SELECT'), "
        "has_table_privilege(%s, 'public.auth_key_operations', 'INSERT'), "
        "has_table_privilege(%s, 'public.auth_key_operations', 'UPDATE'), "
        "has_table_privilege(%s, 'public.auth_key_operations', 'DELETE')",
        (runtime, runtime, runtime, runtime),
    )
    privileges = cur.fetchone()
    if not privileges or any(bool(value) for value in privileges):
        raise RuntimeError("v20 unexpectedly grants runtime direct access to auth_key_operations")

    for function_name, identity_args in function_specs:
        signature = f"public.{function_name}({identity_args})"
        cur.execute(
            "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
            "has_function_privilege(%s, p.oid, 'EXECUTE'), "
            "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
            "pg_catalog.acldefault('f', p.proowner))) acl "
            "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
            "FROM pg_catalog.pg_proc p WHERE p.oid = pg_catalog.to_regprocedure(%s)",
            (runtime, signature),
        )
        fn = cur.fetchone()
        if (
            not fn or not bool(fn[0]) or fn[1] != migration_role
            or list(fn[2] or []) != ["search_path=pg_catalog"]
            or not bool(fn[3]) or bool(fn[4])
        ):
            raise RuntimeError(
                f"v20 function failed owner/path/ACL validation: {signature}"
            )

    cur.execute(
        "SELECT c.relowner = r.oid, c.relrowsecurity, c.relforcerowsecurity "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_roles r ON r.rolname = %s "
        "WHERE c.oid = 'public.auth_key_operations'::pg_catalog.regclass",
        (migration_role,),
    )
    table_state = cur.fetchone()
    if not table_state or not bool(table_state[0]) or not bool(table_state[1]) or not bool(table_state[2]):
        raise RuntimeError("v20 operation table owner or RLS configuration is invalid")

                    OR p_secret_key_id !~ '^[A-Za-z0-9_.-]{1,64}
               )) THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;

            -- Ensure the affected key rows really belong to the signed org and
            -- the exact tenant being attributed. This rejects mismatched
            -- actor-supplied tenant metadata before audit evidence is written.
            IF p_action = 'API_KEY_CREATE' THEN
                SELECT count(*) INTO v_key_count
                  FROM public.api_keys k
                 WHERE k.key_id = p_target_key_id
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id;
                IF v_key_count <> 1 OR p_replacement_key_id IS NOT NULL THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
            ELSIF p_action = 'API_KEY_REVOKE' THEN
                SELECT count(*) INTO v_key_count
                  FROM public.api_keys k
                 WHERE k.key_id = p_target_key_id
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id;
                IF v_key_count <> 1 OR p_replacement_key_id IS NOT NULL
                   OR p_secret_ciphertext IS NOT NULL THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
            ELSE
                PERFORM 1
                  FROM public.api_keys k
                 WHERE k.key_id = p_target_key_id
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id
                   AND k.is_active = 1
                 FOR UPDATE;
                IF NOT FOUND THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
                SELECT * INTO v_existing
                  FROM public.auth_key_operations
                 WHERE action = 'API_KEY_ROTATE'
                   AND outcome = 'PENDING_CONFIRMATION'
                   AND target_key_id = p_target_key_id
                   AND organization_id = p_organization_id
                   AND tenant_id = p_tenant_id
                 FOR UPDATE;
                IF FOUND THEN
                    IF v_existing.secret_expires_at IS NULL
                       OR v_existing.secret_expires_at <= p_timestamp THEN
                        UPDATE public.api_keys
                           SET is_active = 0
                         WHERE key_id = v_existing.replacement_key_id
                           AND organization_id = p_organization_id
                           AND tenant_id = p_tenant_id
                           AND is_active = 1;
                        UPDATE public.auth_key_operations
                           SET outcome = 'EXPIRED',
                               secret_key_id = NULL,
                               secret_nonce = NULL,
                               secret_ciphertext = NULL,
                               secret_expires_at = NULL,
                               updated_at = p_timestamp
                         WHERE operation_id = v_existing.operation_id
                           AND outcome = 'PENDING_CONFIRMATION';
                        INSERT INTO public.auth_audit_logs (
                            id, timestamp, key_id, tenant_id, route, action,
                            outcome, client_ip, metadata_json, operation_id
                        ) VALUES (
                            'audit_' || v_existing.operation_id || '_expired',
                            p_timestamp, v_existing.actor_key_id, p_tenant_id,
                            '/api/auth/keys/rotate/expire',
                            'API_KEY_ROTATE', 'API_KEY_ROTATE:EXPIRED',
                            NULL,
                            pg_catalog.jsonb_build_object(
                                'operation_id', v_existing.operation_id,
                                'target_key_id', v_existing.target_key_id,
                                'replacement_key_id', v_existing.replacement_key_id
                            )::text,
                            v_existing.operation_id
                        );
                    ELSE
                        RETURN pg_catalog.jsonb_build_object('pending_conflict', TRUE);
                    END IF;
                END IF;
                SELECT count(*) INTO v_key_count
                  FROM public.api_keys k
                 WHERE k.key_id IN (p_target_key_id, p_replacement_key_id)
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id
                   AND k.is_active = 1;
                IF v_key_count <> 2 OR p_target_key_id IS NULL
                   OR p_replacement_key_id IS NULL OR p_target_key_id = p_replacement_key_id THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
            END IF;

            INSERT INTO public.auth_key_operations (
                operation_id, actor_key_id, organization_id, tenant_id,
                idempotency_hash, request_hash, action, outcome,
                target_key_id, replacement_key_id, result_json,
                secret_key_id, secret_nonce, secret_ciphertext,
                secret_expires_at, created_at, updated_at
            ) VALUES (
                p_operation_id, p_actor_key_id, p_organization_id, p_tenant_id,
                p_idempotency_hash, p_request_hash, p_action, p_outcome,
                p_target_key_id, p_replacement_key_id, p_result_json,
                p_secret_key_id, p_secret_nonce, p_secret_ciphertext,
                p_secret_expires_at, p_timestamp, p_timestamp
            )
            ON CONFLICT (actor_key_id, idempotency_hash) DO NOTHING
            RETURNING operation_id INTO v_inserted_id;

            IF v_inserted_id IS NULL THEN
                SELECT * INTO v_existing
                  FROM public.auth_key_operations
                 WHERE actor_key_id = p_actor_key_id
                   AND idempotency_hash = p_idempotency_hash;
                IF NOT FOUND OR v_existing.organization_id <> p_organization_id
                   OR v_existing.tenant_id <> p_tenant_id THEN
                    RETURN pg_catalog.jsonb_build_object('scope_conflict', TRUE);
                END IF;
                RETURN pg_catalog.jsonb_build_object(
                    'created', FALSE,
                    'operation_id', v_existing.operation_id,
                    'request_hash', v_existing.request_hash,
                    'action', v_existing.action,
                    'outcome', v_existing.outcome,
                    'target_key_id', v_existing.target_key_id,
                    'replacement_key_id', v_existing.replacement_key_id,
                    'result_json', v_existing.result_json,
                    'secret_key_id', v_existing.secret_key_id,
                    'secret_nonce', v_existing.secret_nonce,
                    'secret_ciphertext', v_existing.secret_ciphertext,
                    'secret_expires_at', v_existing.secret_expires_at
                );
            END IF;

            INSERT INTO public.auth_audit_logs (
                id, timestamp, key_id, tenant_id, route, action, outcome,
                client_ip, metadata_json, operation_id
            ) VALUES (
                'audit_' || p_operation_id, p_timestamp, p_actor_key_id,
                p_tenant_id, p_route, p_action, p_action || ':' || p_outcome,
                p_client_ip,
                pg_catalog.jsonb_build_object(
                    'operation_id', p_operation_id,
                    'target_key_id', p_target_key_id,
                    'replacement_key_id', p_replacement_key_id
                )::text,
                p_operation_id
            );
            RETURN pg_catalog.jsonb_build_object(
                'created', TRUE,
                'operation_id', p_operation_id,
                'request_hash', p_request_hash,
                'action', p_action,
                'outcome', p_outcome,
                'target_key_id', p_target_key_id,
                'replacement_key_id', p_replacement_key_id,
                'result_json', p_result_json,
                'secret_key_id', p_secret_key_id,
                'secret_nonce', p_secret_nonce,
                'secret_ciphertext', p_secret_ciphertext,
                'secret_expires_at', p_secret_expires_at
            );
        END;
        $synapse_auth_operation_record$;
    """)

    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_confirm_key_rotation(
            p_operation_id text, p_replacement_key_id text,
            p_replacement_key_hash text, p_organization_id text, p_tenant_id text,
            p_timestamp double precision, p_route text, p_client_ip text
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_rotation_confirm$
        DECLARE
            v_operation public.auth_key_operations%ROWTYPE;
            v_changed boolean := false;
            v_target_expiry double precision;
            v_target_active integer;
        BEGIN
            IF p_operation_id IS NULL OR length(p_operation_id) > 128
               OR p_replacement_key_id IS NULL OR length(p_replacement_key_id) > 128
               OR p_replacement_key_hash IS NULL OR p_replacement_key_hash !~ '^[0-9a-f]{64}$'
               OR p_organization_id IS NULL OR length(p_organization_id) > 128
               OR p_tenant_id IS NULL OR length(p_tenant_id) > 128
               OR p_timestamp IS NULL
               OR p_timestamp::text IN ('NaN', 'Infinity', '-Infinity')
               OR p_route IS NULL OR length(p_route) > 256
               OR (p_client_ip IS NOT NULL AND length(p_client_ip) > 64)
               OR NOT public.synapse_auth_context_valid(p_organization_id) THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;

            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            IF v_operation.replacement_key_id <> p_replacement_key_id THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;

            -- Lock the original key before the operation row. Rotation prepare
            -- uses the same order, preventing confirm/prepare lock inversion.
            v_target_active := NULL;
            SELECT is_active INTO v_target_active
              FROM public.api_keys
             WHERE key_id = v_operation.target_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;

            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            IF v_operation.replacement_key_id <> p_replacement_key_id THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;
            PERFORM 1 FROM public.api_keys
             WHERE key_id = p_replacement_key_id
               AND key_hash = p_replacement_key_hash
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;
            IF v_operation.outcome = 'ROTATED' THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'ROTATED',
                    'operation_id', v_operation.operation_id,
                    'old_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                );
            END IF;
            IF v_operation.outcome <> 'PENDING_CONFIRMATION' THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', v_operation.outcome,
                    'operation_id', v_operation.operation_id
                );
            END IF;
            IF v_target_active IS DISTINCT FROM 1 THEN
                UPDATE public.api_keys
                   SET is_active = 0
                 WHERE key_id = v_operation.replacement_key_id
                   AND organization_id = p_organization_id
                   AND tenant_id = p_tenant_id
                   AND is_active = 1;
                UPDATE public.auth_key_operations
                   SET outcome = 'ABORTED',
                       secret_key_id = NULL, secret_nonce = NULL,
                       secret_ciphertext = NULL, secret_expires_at = NULL,
                       updated_at = p_timestamp
                 WHERE operation_id = p_operation_id
                   AND outcome = 'PENDING_CONFIRMATION';
                INSERT INTO public.auth_audit_logs (
                    id, timestamp, key_id, tenant_id, route, action, outcome,
                    client_ip, metadata_json, operation_id
                ) VALUES (
                    'audit_' || p_operation_id || '_aborted', p_timestamp,
                    p_replacement_key_id, p_tenant_id, p_route,
                    'API_KEY_ROTATE', 'API_KEY_ROTATE:ABORTED', p_client_ip,
                    pg_catalog.jsonb_build_object(
                        'operation_id', p_operation_id,
                        'target_key_id', v_operation.target_key_id,
                        'replacement_key_id', v_operation.replacement_key_id,
                        'reason', 'original_key_revoked_before_confirmation'
                    )::text, p_operation_id
                );
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'ABORTED',
                    'operation_id', p_operation_id,
                    'old_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                );
            END IF;
            IF v_operation.secret_expires_at IS NULL
               OR p_timestamp >= v_operation.secret_expires_at THEN
                UPDATE public.api_keys
                   SET is_active = 0
                 WHERE key_id = v_operation.replacement_key_id
                   AND organization_id = p_organization_id
                   AND tenant_id = p_tenant_id
                   AND is_active = 1;
                UPDATE public.auth_key_operations
                   SET outcome = 'EXPIRED',
                       secret_key_id = NULL, secret_nonce = NULL,
                       secret_ciphertext = NULL, secret_expires_at = NULL,
                       updated_at = p_timestamp
                 WHERE operation_id = p_operation_id;
                INSERT INTO public.auth_audit_logs (
                    id, timestamp, key_id, tenant_id, route, action, outcome,
                    client_ip, metadata_json, operation_id
                ) VALUES (
                    'audit_' || p_operation_id || '_expired', p_timestamp,
                    v_operation.actor_key_id, p_tenant_id, p_route,
                    'API_KEY_ROTATE', 'API_KEY_ROTATE:EXPIRED', p_client_ip,
                    pg_catalog.jsonb_build_object(
                        'operation_id', p_operation_id,
                        'target_key_id', v_operation.target_key_id,
                        'replacement_key_id', v_operation.replacement_key_id
                    )::text, p_operation_id
                );
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'EXPIRED',
                    'operation_id', p_operation_id,
                    'old_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                );
            END IF;

            v_target_expiry := NULLIF(
                v_operation.result_json::jsonb ->> 'expires_at', ''
            )::double precision;
            UPDATE public.api_keys
               SET expires_at = v_target_expiry
             WHERE key_id = v_operation.replacement_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;
            UPDATE public.api_keys
               SET is_active = 0
             WHERE key_id = v_operation.target_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1;
            v_changed := FOUND;
            IF NOT v_changed THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;

            UPDATE public.auth_key_operations
               SET outcome = 'ROTATED',
                   secret_key_id = NULL, secret_nonce = NULL,
                   secret_ciphertext = NULL, secret_expires_at = NULL,
                   updated_at = p_timestamp
             WHERE operation_id = p_operation_id;
            INSERT INTO public.auth_audit_logs (
                id, timestamp, key_id, tenant_id, route, action, outcome,
                client_ip, metadata_json, operation_id
            ) VALUES (
                'audit_' || p_operation_id || '_confirmed', p_timestamp,
                p_replacement_key_id, p_tenant_id, p_route,
                'API_KEY_ROTATE', 'API_KEY_ROTATE:ROTATED', p_client_ip,
                pg_catalog.jsonb_build_object(
                    'operation_id', p_operation_id,
                    'target_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                )::text, p_operation_id
            );
            RETURN pg_catalog.jsonb_build_object(
                'status', 'ROTATED',
                'operation_id', p_operation_id,
                'old_key_id', v_operation.target_key_id,
                'replacement_key_id', v_operation.replacement_key_id
            );
        END;
        $synapse_auth_rotation_confirm$;
    """)

    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_expire_pending_key_rotation(
            p_operation_id text, p_organization_id text, p_tenant_id text,
            p_timestamp double precision, p_route text, p_client_ip text
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_rotation_expire$
        DECLARE
            v_operation public.auth_key_operations%ROWTYPE;
        BEGIN
            IF p_operation_id IS NULL OR length(p_operation_id) > 128
               OR p_organization_id IS NULL OR length(p_organization_id) > 128
               OR p_tenant_id IS NULL OR length(p_tenant_id) > 128
               OR p_timestamp IS NULL
               OR p_timestamp::text IN ('NaN', 'Infinity', '-Infinity')
               OR p_route IS NULL OR length(p_route) > 256
               OR (p_client_ip IS NOT NULL AND length(p_client_ip) > 64)
               OR NOT public.synapse_auth_context_valid(p_organization_id) THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;
            -- Match the prepare/confirm lock order: original key first,
            -- operation row second, replacement key last. Taking the operation
            -- lock first here can deadlock with confirmation under contention.
            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            PERFORM 1
              FROM public.api_keys
             WHERE key_id = v_operation.target_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;
            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            IF v_operation.outcome <> 'PENDING_CONFIRMATION' THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', v_operation.outcome,
                    'operation_id', v_operation.operation_id
                );
            END IF;
            IF v_operation.secret_expires_at IS NOT NULL
               AND p_timestamp < v_operation.secret_expires_at THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'PENDING_CONFIRMATION',
                    'operation_id', v_operation.operation_id
                );
            END IF;

            UPDATE public.api_keys
               SET is_active = 0
             WHERE key_id = v_operation.replacement_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1;
            UPDATE public.auth_key_operations
               SET outcome = 'EXPIRED',
                   secret_key_id = NULL, secret_nonce = NULL,
                   secret_ciphertext = NULL, secret_expires_at = NULL,
                   updated_at = p_timestamp
             WHERE operation_id = p_operation_id
               AND outcome = 'PENDING_CONFIRMATION';
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;
            INSERT INTO public.auth_audit_logs (
                id, timestamp, key_id, tenant_id, route, action, outcome,
                client_ip, metadata_json, operation_id
            ) VALUES (
                'audit_' || p_operation_id || '_expired', p_timestamp,
                v_operation.actor_key_id, p_tenant_id, p_route,
                'API_KEY_ROTATE', 'API_KEY_ROTATE:EXPIRED', p_client_ip,
                pg_catalog.jsonb_build_object(
                    'operation_id', p_operation_id,
                    'target_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                )::text, p_operation_id
            );
            RETURN pg_catalog.jsonb_build_object(
                'status', 'EXPIRED',
                'operation_id', p_operation_id,
                'old_key_id', v_operation.target_key_id,
                'replacement_key_id', v_operation.replacement_key_id
            );
        END;
        $synapse_auth_rotation_expire$;
    """)

    function_specs = (
        (
            "synapse_auth_lookup_key_operation",
            "text, text, text, text",
        ),
        (
            "synapse_auth_record_key_operation",
            "text, text, text, text, text, text, text, text, text, text, text, "
            "text, text, text, double precision, text, text, double precision",
        ),
        (
            "synapse_auth_confirm_key_rotation",
            "text, text, text, text, text, double precision, text, text",
        ),
        (
            "synapse_auth_expire_pending_key_rotation",
            "text, text, text, double precision, text, text",
        ),
    )
    for function_name, identity_args in function_specs:
        signature = f"public.{function_name}({identity_args})"
        cur.execute(f"ALTER FUNCTION {signature} OWNER TO " + migration_role)
        cur.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        cur.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO " + runtime)

    # Verify the runtime cannot bypass the functions, and every entry point is
    # migration-owned, SECURITY DEFINER, fixed-path and non-PUBLIC.
    cur.execute(
        "SELECT has_table_privilege(%s, 'public.auth_key_operations', 'SELECT'), "
        "has_table_privilege(%s, 'public.auth_key_operations', 'INSERT'), "
        "has_table_privilege(%s, 'public.auth_key_operations', 'UPDATE'), "
        "has_table_privilege(%s, 'public.auth_key_operations', 'DELETE')",
        (runtime, runtime, runtime, runtime),
    )
    privileges = cur.fetchone()
    if not privileges or any(bool(value) for value in privileges):
        raise RuntimeError("v20 unexpectedly grants runtime direct access to auth_key_operations")

    for function_name, identity_args in function_specs:
        signature = f"public.{function_name}({identity_args})"
        cur.execute(
            "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
            "has_function_privilege(%s, p.oid, 'EXECUTE'), "
            "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
            "pg_catalog.acldefault('f', p.proowner))) acl "
            "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
            "FROM pg_catalog.pg_proc p WHERE p.oid = pg_catalog.to_regprocedure(%s)",
            (runtime, signature),
        )
        fn = cur.fetchone()
        if (
            not fn or not bool(fn[0]) or fn[1] != migration_role
            or list(fn[2] or []) != ["search_path=pg_catalog"]
            or not bool(fn[3]) or bool(fn[4])
        ):
            raise RuntimeError(
                f"v20 function failed owner/path/ACL validation: {signature}"
            )

    cur.execute(
        "SELECT c.relowner = r.oid, c.relrowsecurity, c.relforcerowsecurity "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_roles r ON r.rolname = %s "
        "WHERE c.oid = 'public.auth_key_operations'::pg_catalog.regclass",
        (migration_role,),
    )
    table_state = cur.fetchone()
    if not table_state or not bool(table_state[0]) or not bool(table_state[1]) or not bool(table_state[2]):
        raise RuntimeError("v20 operation table owner or RLS configuration is invalid")

               )) THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;

            -- Ensure the affected key rows really belong to the signed org and
            -- the exact tenant being attributed. This rejects mismatched
            -- actor-supplied tenant metadata before audit evidence is written.
            IF p_action = 'API_KEY_CREATE' THEN
                SELECT count(*) INTO v_key_count
                  FROM public.api_keys k
                 WHERE k.key_id = p_target_key_id
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id;
                IF v_key_count <> 1 OR p_replacement_key_id IS NOT NULL THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
            ELSIF p_action = 'API_KEY_REVOKE' THEN
                SELECT count(*) INTO v_key_count
                  FROM public.api_keys k
                 WHERE k.key_id = p_target_key_id
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id;
                IF v_key_count <> 1 OR p_replacement_key_id IS NOT NULL
                   OR p_secret_ciphertext IS NOT NULL THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
            ELSE
                PERFORM 1
                  FROM public.api_keys k
                 WHERE k.key_id = p_target_key_id
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id
                   AND k.is_active = 1
                 FOR UPDATE;
                IF NOT FOUND THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
                SELECT * INTO v_existing
                  FROM public.auth_key_operations
                 WHERE action = 'API_KEY_ROTATE'
                   AND outcome = 'PENDING_CONFIRMATION'
                   AND target_key_id = p_target_key_id
                   AND organization_id = p_organization_id
                   AND tenant_id = p_tenant_id
                 FOR UPDATE;
                IF FOUND THEN
                    IF v_existing.secret_expires_at IS NULL
                       OR v_existing.secret_expires_at <= p_timestamp THEN
                        UPDATE public.api_keys
                           SET is_active = 0
                         WHERE key_id = v_existing.replacement_key_id
                           AND organization_id = p_organization_id
                           AND tenant_id = p_tenant_id
                           AND is_active = 1;
                        UPDATE public.auth_key_operations
                           SET outcome = 'EXPIRED',
                               secret_key_id = NULL,
                               secret_nonce = NULL,
                               secret_ciphertext = NULL,
                               secret_expires_at = NULL,
                               updated_at = p_timestamp
                         WHERE operation_id = v_existing.operation_id
                           AND outcome = 'PENDING_CONFIRMATION';
                        INSERT INTO public.auth_audit_logs (
                            id, timestamp, key_id, tenant_id, route, action,
                            outcome, client_ip, metadata_json, operation_id
                        ) VALUES (
                            'audit_' || v_existing.operation_id || '_expired',
                            p_timestamp, v_existing.actor_key_id, p_tenant_id,
                            '/api/auth/keys/rotate/expire',
                            'API_KEY_ROTATE', 'API_KEY_ROTATE:EXPIRED',
                            NULL,
                            pg_catalog.jsonb_build_object(
                                'operation_id', v_existing.operation_id,
                                'target_key_id', v_existing.target_key_id,
                                'replacement_key_id', v_existing.replacement_key_id
                            )::text,
                            v_existing.operation_id
                        );
                    ELSE
                        RETURN pg_catalog.jsonb_build_object('pending_conflict', TRUE);
                    END IF;
                END IF;
                SELECT count(*) INTO v_key_count
                  FROM public.api_keys k
                 WHERE k.key_id IN (p_target_key_id, p_replacement_key_id)
                   AND k.organization_id = p_organization_id
                   AND k.tenant_id = p_tenant_id
                   AND k.is_active = 1;
                IF v_key_count <> 2 OR p_target_key_id IS NULL
                   OR p_replacement_key_id IS NULL OR p_target_key_id = p_replacement_key_id THEN
                    RETURN pg_catalog.jsonb_build_object('invalid_target', TRUE);
                END IF;
            END IF;

            INSERT INTO public.auth_key_operations (
                operation_id, actor_key_id, organization_id, tenant_id,
                idempotency_hash, request_hash, action, outcome,
                target_key_id, replacement_key_id, result_json,
                secret_key_id, secret_nonce, secret_ciphertext,
                secret_expires_at, created_at, updated_at
            ) VALUES (
                p_operation_id, p_actor_key_id, p_organization_id, p_tenant_id,
                p_idempotency_hash, p_request_hash, p_action, p_outcome,
                p_target_key_id, p_replacement_key_id, p_result_json,
                p_secret_key_id, p_secret_nonce, p_secret_ciphertext,
                p_secret_expires_at, p_timestamp, p_timestamp
            )
            ON CONFLICT (actor_key_id, idempotency_hash) DO NOTHING
            RETURNING operation_id INTO v_inserted_id;

            IF v_inserted_id IS NULL THEN
                SELECT * INTO v_existing
                  FROM public.auth_key_operations
                 WHERE actor_key_id = p_actor_key_id
                   AND idempotency_hash = p_idempotency_hash;
                IF NOT FOUND OR v_existing.organization_id <> p_organization_id
                   OR v_existing.tenant_id <> p_tenant_id THEN
                    RETURN pg_catalog.jsonb_build_object('scope_conflict', TRUE);
                END IF;
                RETURN pg_catalog.jsonb_build_object(
                    'created', FALSE,
                    'operation_id', v_existing.operation_id,
                    'request_hash', v_existing.request_hash,
                    'action', v_existing.action,
                    'outcome', v_existing.outcome,
                    'target_key_id', v_existing.target_key_id,
                    'replacement_key_id', v_existing.replacement_key_id,
                    'result_json', v_existing.result_json,
                    'secret_key_id', v_existing.secret_key_id,
                    'secret_nonce', v_existing.secret_nonce,
                    'secret_ciphertext', v_existing.secret_ciphertext,
                    'secret_expires_at', v_existing.secret_expires_at
                );
            END IF;

            INSERT INTO public.auth_audit_logs (
                id, timestamp, key_id, tenant_id, route, action, outcome,
                client_ip, metadata_json, operation_id
            ) VALUES (
                'audit_' || p_operation_id, p_timestamp, p_actor_key_id,
                p_tenant_id, p_route, p_action, p_action || ':' || p_outcome,
                p_client_ip,
                pg_catalog.jsonb_build_object(
                    'operation_id', p_operation_id,
                    'target_key_id', p_target_key_id,
                    'replacement_key_id', p_replacement_key_id
                )::text,
                p_operation_id
            );
            RETURN pg_catalog.jsonb_build_object(
                'created', TRUE,
                'operation_id', p_operation_id,
                'request_hash', p_request_hash,
                'action', p_action,
                'outcome', p_outcome,
                'target_key_id', p_target_key_id,
                'replacement_key_id', p_replacement_key_id,
                'result_json', p_result_json,
                'secret_key_id', p_secret_key_id,
                'secret_nonce', p_secret_nonce,
                'secret_ciphertext', p_secret_ciphertext,
                'secret_expires_at', p_secret_expires_at
            );
        END;
        $synapse_auth_operation_record$;
    """)

    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_confirm_key_rotation(
            p_operation_id text, p_replacement_key_id text,
            p_replacement_key_hash text, p_organization_id text, p_tenant_id text,
            p_timestamp double precision, p_route text, p_client_ip text
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_rotation_confirm$
        DECLARE
            v_operation public.auth_key_operations%ROWTYPE;
            v_changed boolean := false;
            v_target_expiry double precision;
            v_target_active integer;
        BEGIN
            IF p_operation_id IS NULL OR length(p_operation_id) > 128
               OR p_replacement_key_id IS NULL OR length(p_replacement_key_id) > 128
               OR p_replacement_key_hash IS NULL OR p_replacement_key_hash !~ '^[0-9a-f]{64}$'
               OR p_organization_id IS NULL OR length(p_organization_id) > 128
               OR p_tenant_id IS NULL OR length(p_tenant_id) > 128
               OR p_timestamp IS NULL
               OR p_timestamp::text IN ('NaN', 'Infinity', '-Infinity')
               OR p_route IS NULL OR length(p_route) > 256
               OR (p_client_ip IS NOT NULL AND length(p_client_ip) > 64)
               OR NOT public.synapse_auth_context_valid(p_organization_id) THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;

            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            IF v_operation.replacement_key_id <> p_replacement_key_id THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;

            -- Lock the original key before the operation row. Rotation prepare
            -- uses the same order, preventing confirm/prepare lock inversion.
            v_target_active := NULL;
            SELECT is_active INTO v_target_active
              FROM public.api_keys
             WHERE key_id = v_operation.target_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;

            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            IF v_operation.replacement_key_id <> p_replacement_key_id THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;
            PERFORM 1 FROM public.api_keys
             WHERE key_id = p_replacement_key_id
               AND key_hash = p_replacement_key_hash
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;
            IF v_operation.outcome = 'ROTATED' THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'ROTATED',
                    'operation_id', v_operation.operation_id,
                    'old_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                );
            END IF;
            IF v_operation.outcome <> 'PENDING_CONFIRMATION' THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', v_operation.outcome,
                    'operation_id', v_operation.operation_id
                );
            END IF;
            IF v_target_active IS DISTINCT FROM 1 THEN
                UPDATE public.api_keys
                   SET is_active = 0
                 WHERE key_id = v_operation.replacement_key_id
                   AND organization_id = p_organization_id
                   AND tenant_id = p_tenant_id
                   AND is_active = 1;
                UPDATE public.auth_key_operations
                   SET outcome = 'ABORTED',
                       secret_key_id = NULL, secret_nonce = NULL,
                       secret_ciphertext = NULL, secret_expires_at = NULL,
                       updated_at = p_timestamp
                 WHERE operation_id = p_operation_id
                   AND outcome = 'PENDING_CONFIRMATION';
                INSERT INTO public.auth_audit_logs (
                    id, timestamp, key_id, tenant_id, route, action, outcome,
                    client_ip, metadata_json, operation_id
                ) VALUES (
                    'audit_' || p_operation_id || '_aborted', p_timestamp,
                    p_replacement_key_id, p_tenant_id, p_route,
                    'API_KEY_ROTATE', 'API_KEY_ROTATE:ABORTED', p_client_ip,
                    pg_catalog.jsonb_build_object(
                        'operation_id', p_operation_id,
                        'target_key_id', v_operation.target_key_id,
                        'replacement_key_id', v_operation.replacement_key_id,
                        'reason', 'original_key_revoked_before_confirmation'
                    )::text, p_operation_id
                );
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'ABORTED',
                    'operation_id', p_operation_id,
                    'old_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                );
            END IF;
            IF v_operation.secret_expires_at IS NULL
               OR p_timestamp >= v_operation.secret_expires_at THEN
                UPDATE public.api_keys
                   SET is_active = 0
                 WHERE key_id = v_operation.replacement_key_id
                   AND organization_id = p_organization_id
                   AND tenant_id = p_tenant_id
                   AND is_active = 1;
                UPDATE public.auth_key_operations
                   SET outcome = 'EXPIRED',
                       secret_key_id = NULL, secret_nonce = NULL,
                       secret_ciphertext = NULL, secret_expires_at = NULL,
                       updated_at = p_timestamp
                 WHERE operation_id = p_operation_id;
                INSERT INTO public.auth_audit_logs (
                    id, timestamp, key_id, tenant_id, route, action, outcome,
                    client_ip, metadata_json, operation_id
                ) VALUES (
                    'audit_' || p_operation_id || '_expired', p_timestamp,
                    v_operation.actor_key_id, p_tenant_id, p_route,
                    'API_KEY_ROTATE', 'API_KEY_ROTATE:EXPIRED', p_client_ip,
                    pg_catalog.jsonb_build_object(
                        'operation_id', p_operation_id,
                        'target_key_id', v_operation.target_key_id,
                        'replacement_key_id', v_operation.replacement_key_id
                    )::text, p_operation_id
                );
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'EXPIRED',
                    'operation_id', p_operation_id,
                    'old_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                );
            END IF;

            v_target_expiry := NULLIF(
                v_operation.result_json::jsonb ->> 'expires_at', ''
            )::double precision;
            UPDATE public.api_keys
               SET expires_at = v_target_expiry
             WHERE key_id = v_operation.replacement_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;
            UPDATE public.api_keys
               SET is_active = 0
             WHERE key_id = v_operation.target_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1;
            v_changed := FOUND;
            IF NOT v_changed THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;

            UPDATE public.auth_key_operations
               SET outcome = 'ROTATED',
                   secret_key_id = NULL, secret_nonce = NULL,
                   secret_ciphertext = NULL, secret_expires_at = NULL,
                   updated_at = p_timestamp
             WHERE operation_id = p_operation_id;
            INSERT INTO public.auth_audit_logs (
                id, timestamp, key_id, tenant_id, route, action, outcome,
                client_ip, metadata_json, operation_id
            ) VALUES (
                'audit_' || p_operation_id || '_confirmed', p_timestamp,
                p_replacement_key_id, p_tenant_id, p_route,
                'API_KEY_ROTATE', 'API_KEY_ROTATE:ROTATED', p_client_ip,
                pg_catalog.jsonb_build_object(
                    'operation_id', p_operation_id,
                    'target_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                )::text, p_operation_id
            );
            RETURN pg_catalog.jsonb_build_object(
                'status', 'ROTATED',
                'operation_id', p_operation_id,
                'old_key_id', v_operation.target_key_id,
                'replacement_key_id', v_operation.replacement_key_id
            );
        END;
        $synapse_auth_rotation_confirm$;
    """)

    cur.execute("""
        CREATE OR REPLACE FUNCTION public.synapse_auth_expire_pending_key_rotation(
            p_operation_id text, p_organization_id text, p_tenant_id text,
            p_timestamp double precision, p_route text, p_client_ip text
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_rotation_expire$
        DECLARE
            v_operation public.auth_key_operations%ROWTYPE;
        BEGIN
            IF p_operation_id IS NULL OR length(p_operation_id) > 128
               OR p_organization_id IS NULL OR length(p_organization_id) > 128
               OR p_tenant_id IS NULL OR length(p_tenant_id) > 128
               OR p_timestamp IS NULL
               OR p_timestamp::text IN ('NaN', 'Infinity', '-Infinity')
               OR p_route IS NULL OR length(p_route) > 256
               OR (p_client_ip IS NOT NULL AND length(p_client_ip) > 64)
               OR NOT public.synapse_auth_context_valid(p_organization_id) THEN
                RETURN pg_catalog.jsonb_build_object('denied', TRUE);
            END IF;
            -- Match the prepare/confirm lock order: original key first,
            -- operation row second, replacement key last. Taking the operation
            -- lock first here can deadlock with confirmation under contention.
            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            PERFORM 1
              FROM public.api_keys
             WHERE key_id = v_operation.target_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;
            SELECT * INTO v_operation
              FROM public.auth_key_operations
             WHERE operation_id = p_operation_id
               AND action = 'API_KEY_ROTATE'
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('not_found', TRUE);
            END IF;
            IF v_operation.outcome <> 'PENDING_CONFIRMATION' THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', v_operation.outcome,
                    'operation_id', v_operation.operation_id
                );
            END IF;
            IF v_operation.secret_expires_at IS NOT NULL
               AND p_timestamp < v_operation.secret_expires_at THEN
                RETURN pg_catalog.jsonb_build_object(
                    'status', 'PENDING_CONFIRMATION',
                    'operation_id', v_operation.operation_id
                );
            END IF;

            UPDATE public.api_keys
               SET is_active = 0
             WHERE key_id = v_operation.replacement_key_id
               AND organization_id = p_organization_id
               AND tenant_id = p_tenant_id
               AND is_active = 1;
            UPDATE public.auth_key_operations
               SET outcome = 'EXPIRED',
                   secret_key_id = NULL, secret_nonce = NULL,
                   secret_ciphertext = NULL, secret_expires_at = NULL,
                   updated_at = p_timestamp
             WHERE operation_id = p_operation_id
               AND outcome = 'PENDING_CONFIRMATION';
            IF NOT FOUND THEN
                RETURN pg_catalog.jsonb_build_object('conflict', TRUE);
            END IF;
            INSERT INTO public.auth_audit_logs (
                id, timestamp, key_id, tenant_id, route, action, outcome,
                client_ip, metadata_json, operation_id
            ) VALUES (
                'audit_' || p_operation_id || '_expired', p_timestamp,
                v_operation.actor_key_id, p_tenant_id, p_route,
                'API_KEY_ROTATE', 'API_KEY_ROTATE:EXPIRED', p_client_ip,
                pg_catalog.jsonb_build_object(
                    'operation_id', p_operation_id,
                    'target_key_id', v_operation.target_key_id,
                    'replacement_key_id', v_operation.replacement_key_id
                )::text, p_operation_id
            );
            RETURN pg_catalog.jsonb_build_object(
                'status', 'EXPIRED',
                'operation_id', p_operation_id,
                'old_key_id', v_operation.target_key_id,
                'replacement_key_id', v_operation.replacement_key_id
            );
        END;
        $synapse_auth_rotation_expire$;
    """)

    function_specs = (
        (
            "synapse_auth_lookup_key_operation",
            "text, text, text, text",
        ),
        (
            "synapse_auth_record_key_operation",
            "text, text, text, text, text, text, text, text, text, text, text, "
            "text, text, text, double precision, text, text, double precision",
        ),
        (
            "synapse_auth_confirm_key_rotation",
            "text, text, text, text, text, double precision, text, text",
        ),
        (
            "synapse_auth_expire_pending_key_rotation",
            "text, text, text, double precision, text, text",
        ),
    )
    for function_name, identity_args in function_specs:
        signature = f"public.{function_name}({identity_args})"
        cur.execute(f"ALTER FUNCTION {signature} OWNER TO " + migration_role)
        cur.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        cur.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO " + runtime)

    # Verify the runtime cannot bypass the functions, and every entry point is
    # migration-owned, SECURITY DEFINER, fixed-path and non-PUBLIC.
    cur.execute(
        "SELECT has_table_privilege(%s, 'public.auth_key_operations', 'SELECT'), "
        "has_table_privilege(%s, 'public.auth_key_operations', 'INSERT'), "
        "has_table_privilege(%s, 'public.auth_key_operations', 'UPDATE'), "
        "has_table_privilege(%s, 'public.auth_key_operations', 'DELETE')",
        (runtime, runtime, runtime, runtime),
    )
    privileges = cur.fetchone()
    if not privileges or any(bool(value) for value in privileges):
        raise RuntimeError("v20 unexpectedly grants runtime direct access to auth_key_operations")

    for function_name, identity_args in function_specs:
        signature = f"public.{function_name}({identity_args})"
        cur.execute(
            "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
            "has_function_privilege(%s, p.oid, 'EXECUTE'), "
            "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
            "pg_catalog.acldefault('f', p.proowner))) acl "
            "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
            "FROM pg_catalog.pg_proc p WHERE p.oid = pg_catalog.to_regprocedure(%s)",
            (runtime, signature),
        )
        fn = cur.fetchone()
        if (
            not fn or not bool(fn[0]) or fn[1] != migration_role
            or list(fn[2] or []) != ["search_path=pg_catalog"]
            or not bool(fn[3]) or bool(fn[4])
        ):
            raise RuntimeError(
                f"v20 function failed owner/path/ACL validation: {signature}"
            )

    cur.execute(
        "SELECT c.relowner = r.oid, c.relrowsecurity, c.relforcerowsecurity "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_roles r ON r.rolname = %s "
        "WHERE c.oid = 'public.auth_key_operations'::pg_catalog.regclass",
        (migration_role,),
    )
    table_state = cur.fetchone()
    if not table_state or not bool(table_state[0]) or not bool(table_state[1]) or not bool(table_state[2]):
        raise RuntimeError("v20 operation table owner or RLS configuration is invalid")
