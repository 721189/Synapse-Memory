"""Schema v26: bounded cleanup of expired API-key recovery envelopes.

The application already refuses recovery after the envelope expiry. This
migration adds a least-privilege global maintenance function so stale ciphertext
is removed even when the original idempotency key is never retried.
"""

from __future__ import annotations

import os
import re
from typing import Any

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_FUNCTION_SIGNATURE = "public.synapse_auth_purge_expired_key_recovery_secrets(double precision,integer)"


def m26_expired_key_recovery_cleanup_sqlite(cur: Any) -> None:
    """SQLite uses the transactional cleanup implemented by SecurityManager."""
    return


def m26_expired_key_recovery_cleanup_postgres(
    cur: Any,
    expected_admin_role: str | None = None,
    runtime_role: str | None = None,
) -> None:
    """Install and verify the migration-owned, signed-system-scope purge function."""
    admin = (
        expected_admin_role
        or os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")
    ).strip()
    runtime = (
        runtime_role
        or os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app")
    ).strip()
    if not _IDENTIFIER_RE.fullmatch(admin) or not _IDENTIFIER_RE.fullmatch(runtime) or admin == runtime:
        raise RuntimeError("v26 database roles are invalid or identical")

    cur.execute("SELECT session_user, current_user")
    identity = cur.fetchone()
    if not identity or identity[0] != admin or identity[1] != admin:
        raise RuntimeError("v26 requires the direct configured migration role")

    for table_name in ("auth_key_operations", "auth_audit_logs", "api_keys"):
        cur.execute(
            "SELECT tableowner FROM pg_catalog.pg_tables "
            "WHERE schemaname = 'public' AND tablename = %s",
            (table_name,),
        )
        owner = cur.fetchone()
        if not owner or owner[0] != admin:
            raise RuntimeError(
                "v26 requires public." + table_name + " to be owned by the migration role"
            )

    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s)",
        (runtime,),
    )
    runtime_exists = cur.fetchone()
    if not runtime_exists or not bool(runtime_exists[0]):
        raise RuntimeError("v26 configured runtime database role does not exist")

    cur.execute(
        "SELECT pg_catalog.pg_get_userbyid(p.proowner) "
        "FROM pg_catalog.pg_proc p WHERE p.oid = pg_catalog.to_regprocedure(%s)",
        (_FUNCTION_SIGNATURE,),
    )
    existing = cur.fetchone()
    if existing and existing[0] != admin:
        raise RuntimeError("v26 existing cleanup function is not migration-owned")

    cur.execute(
        """
        CREATE OR REPLACE FUNCTION public.synapse_auth_purge_expired_key_recovery_secrets(
            p_now double precision, p_batch_size integer
        )
        RETURNS integer
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_auth_recovery_purge_v26$
        DECLARE
            v_operation public.auth_key_operations%ROWTYPE;
            v_candidate record;
            v_count integer := 0;
            v_target_exists boolean;
            v_create_batch_size integer;
            v_rotation_batch_size integer;
            v_now double precision;
        BEGIN
            IF NOT public.synapse_auth_context_valid('*') THEN
                RAISE EXCEPTION 'signed system auth context is required'
                    USING ERRCODE = '42501';
            END IF;
            IF p_now IS NULL
               OR p_now::text IN ('NaN', 'Infinity', '-Infinity')
               OR p_batch_size IS NULL
               OR p_batch_size < 1 OR p_batch_size > 1000 THEN
                RAISE EXCEPTION 'invalid recovery cleanup parameters'
                    USING ERRCODE = '22023';
            END IF;

            -- The database clock is authoritative; do not let a runtime caller
            -- advance expiry by supplying a future timestamp parameter.
            v_create_batch_size := (p_batch_size + 1) / 2;
            v_now := EXTRACT(EPOCH FROM pg_catalog.clock_timestamp());

            -- Create envelopes are independently expirable. Lock operation rows
            -- with SKIP LOCKED so several engine replicas can run this sweep.
            FOR v_operation IN
                SELECT *
                  FROM public.auth_key_operations
                 WHERE action = 'API_KEY_CREATE'
                   AND outcome = 'CREATED'
                   AND secret_ciphertext IS NOT NULL
                   AND secret_expires_at <= v_now
                 ORDER BY secret_expires_at, created_at, operation_id
                 LIMIT v_create_batch_size
                 FOR UPDATE SKIP LOCKED
            LOOP
                UPDATE public.auth_key_operations
                   SET secret_key_id = NULL,
                       secret_nonce = NULL,
                       secret_ciphertext = NULL,
                       secret_expires_at = NULL,
                       updated_at = v_now
                 WHERE operation_id = v_operation.operation_id
                   AND action = 'API_KEY_CREATE'
                   AND outcome = 'CREATED'
                   AND secret_ciphertext IS NOT NULL
                   AND secret_expires_at <= v_now
                RETURNING * INTO v_operation;
                IF FOUND THEN
                    INSERT INTO public.auth_audit_logs (
                        id, timestamp, key_id, tenant_id, route, action,
                        outcome, client_ip, metadata_json, operation_id
                    ) VALUES (
                        'audit_' || v_operation.operation_id || '_recovery_expired',
                        v_now, v_operation.actor_key_id, v_operation.tenant_id,
                        '/api/auth/keys/recovery-expire',
                        'API_KEY_CREATE', 'API_KEY_CREATE:RECOVERY_EXPIRED',
                        NULL,
                        pg_catalog.jsonb_build_object(
                            'operation_id', v_operation.operation_id,
                            'target_key_id', v_operation.target_key_id,
                            'reason', 'recovery_window_expired'
                        )::text,
                        v_operation.operation_id
                    );
                    v_count := v_count + 1;
                END IF;
            END LOOP;

            -- Share one total batch budget. If fewer CREATE envelopes were found
            -- than their reserved half, rotations may use the unused capacity.
            v_rotation_batch_size := GREATEST(p_batch_size - v_count, 0);

            -- Rotation uses the same lock order as prepare/confirm: original
            -- key first, then operation, then replacement. A concurrent confirm
            -- or another purge worker either wins cleanly or is skipped.
            FOR v_candidate IN
                SELECT operation_id, target_key_id, organization_id, tenant_id
                  FROM public.auth_key_operations
                 WHERE action = 'API_KEY_ROTATE'
                   AND outcome = 'PENDING_CONFIRMATION'
                   AND secret_ciphertext IS NOT NULL
                   AND secret_expires_at <= v_now
                 ORDER BY secret_expires_at, created_at, operation_id
                 LIMIT v_rotation_batch_size
            LOOP
                SELECT EXISTS (
                    SELECT 1 FROM public.api_keys
                     WHERE key_id = v_candidate.target_key_id
                       AND organization_id = v_candidate.organization_id
                       AND tenant_id = v_candidate.tenant_id
                ) INTO v_target_exists;

                IF v_target_exists THEN
                    PERFORM 1
                      FROM public.api_keys
                     WHERE key_id = v_candidate.target_key_id
                       AND organization_id = v_candidate.organization_id
                       AND tenant_id = v_candidate.tenant_id
                     FOR UPDATE SKIP LOCKED;
                    IF NOT FOUND THEN
                        CONTINUE;
                    END IF;
                END IF;

                SELECT * INTO v_operation
                  FROM public.auth_key_operations
                 WHERE operation_id = v_candidate.operation_id
                   AND organization_id = v_candidate.organization_id
                   AND tenant_id = v_candidate.tenant_id
                   AND action = 'API_KEY_ROTATE'
                   AND outcome = 'PENDING_CONFIRMATION'
                   AND secret_ciphertext IS NOT NULL
                   AND secret_expires_at <= v_now
                 FOR UPDATE SKIP LOCKED;
                IF NOT FOUND THEN
                    CONTINUE;
                END IF;

                UPDATE public.api_keys
                   SET is_active = 0
                 WHERE key_id = v_operation.replacement_key_id
                   AND organization_id = v_operation.organization_id
                   AND tenant_id = v_operation.tenant_id
                   AND is_active = 1;

                UPDATE public.auth_key_operations
                   SET outcome = 'EXPIRED',
                       secret_key_id = NULL,
                       secret_nonce = NULL,
                       secret_ciphertext = NULL,
                       secret_expires_at = NULL,
                       updated_at = v_now
                 WHERE operation_id = v_operation.operation_id
                   AND outcome = 'PENDING_CONFIRMATION'
                   AND secret_expires_at <= v_now
                RETURNING * INTO v_operation;
                IF FOUND THEN
                    INSERT INTO public.auth_audit_logs (
                        id, timestamp, key_id, tenant_id, route, action,
                        outcome, client_ip, metadata_json, operation_id
                    ) VALUES (
                        'audit_' || v_operation.operation_id || '_expired',
                        v_now, v_operation.actor_key_id, v_operation.tenant_id,
                        '/api/auth/keys/rotate/expire',
                        'API_KEY_ROTATE', 'API_KEY_ROTATE:EXPIRED',
                        NULL,
                        pg_catalog.jsonb_build_object(
                            'operation_id', v_operation.operation_id,
                            'target_key_id', v_operation.target_key_id,
                            'replacement_key_id', v_operation.replacement_key_id,
                            'reason', 'recovery_window_expired'
                        )::text,
                        v_operation.operation_id
                    );
                    v_count := v_count + 1;
                END IF;
            END LOOP;

            RETURN v_count;
        END;
        $synapse_auth_recovery_purge_v26$;
        """
    )

    admin_ident = '"' + admin.replace('"', '""') + '"'
    runtime_ident = '"' + runtime.replace('"', '""') + '"'
    cur.execute(
        "ALTER FUNCTION public.synapse_auth_purge_expired_key_recovery_secrets("
        "double precision, integer) OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_auth_purge_expired_key_recovery_secrets("
        "double precision, integer) FROM PUBLIC"
    )
    cur.execute(
        "GRANT EXECUTE ON FUNCTION public.synapse_auth_purge_expired_key_recovery_secrets("
        "double precision, integer) TO " + runtime_ident
    )

    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
        "FROM pg_catalog.pg_proc p WHERE p.oid = pg_catalog.to_regprocedure(%s)",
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
            "v26 recovery cleanup function must be migration-owned, SECURITY DEFINER, "
            "fixed-search-path, runtime-executable, and not executable by PUBLIC"
        )
