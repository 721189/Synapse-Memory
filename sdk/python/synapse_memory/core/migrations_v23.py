"""Schema v23: enforce subject-scoped trace evidence cleanup in PostgreSQL."""

import os
import re
from typing import Any

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def m23_trace_evidence_scrub_sqlite(cur: Any) -> None:
    """SQLite keeps its single-writer transactional evidence scrub implementation."""
    return


def m23_trace_evidence_scrub_postgres(
    cur: Any,
    expected_admin_role: str | None = None,
    runtime_role: str | None = None,
) -> None:
    """Move evidence mutation behind a transaction-bound, tenant-scoped DB capability."""
    expected_admin = (expected_admin_role or os.environ.get(
        "SYNAPSE_DB_ADMIN_ROLE", "synapse_admin"
    )).strip()
    expected_runtime = (runtime_role or os.environ.get(
        "SYNAPSE_DB_RUNTIME_ROLE", "synapse_app"
    )).strip()
    if (
        not _IDENTIFIER_RE.fullmatch(expected_admin)
        or not _IDENTIFIER_RE.fullmatch(expected_runtime)
        or expected_admin == expected_runtime
    ):
        raise RuntimeError("v23 database roles are invalid or identical")

    cur.execute("SELECT session_user, current_user")
    identity = cur.fetchone()
    if not identity or identity[0] != expected_admin or identity[1] != expected_admin:
        raise RuntimeError("v23 requires the direct configured migration role")

    cur.execute(
        "SELECT n.nspname FROM pg_catalog.pg_extension e "
        "JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace "
        "WHERE e.extname = 'pgcrypto'"
    )
    extension_row = cur.fetchone()
    extension_schema = extension_row[0] if extension_row else None
    if not isinstance(extension_schema, str) or not _IDENTIFIER_RE.fullmatch(extension_schema):
        raise RuntimeError("PostgreSQL pgcrypto extension is required for migration v23")
    crypto_schema = '"' + extension_schema.replace('"', '""') + '"'

    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relname = 'agent_run_events' AND c.relkind = 'r'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' AND c.relkind = 'r'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'synapse_private' AND c.relname = 'tenant_context_keys' AND c.relkind = 'r')"
    )
    objects = cur.fetchone()
    if not objects or not all(bool(value) for value in objects):
        raise RuntimeError("v23 requires trace, memory, and private tenant-key tables")
    cur.execute(
        "SELECT tableowner FROM pg_catalog.pg_tables "
        "WHERE schemaname = 'public' AND tablename = 'agent_run_events'"
    )
    trace_owner = cur.fetchone()
    if not trace_owner or trace_owner[0] != expected_admin:
        raise RuntimeError(
            "v23 requires public.agent_run_events to be owned by the migration role"
        )

    role_ident = '"' + expected_admin.replace('"', '""') + '"'
    runtime_ident = '"' + expected_runtime.replace('"', '""') + '"'
    runtime_literal = "'" + expected_runtime.replace("'", "''") + "'"

    function_sql = f"""
        CREATE OR REPLACE FUNCTION public.synapse_scrub_agent_run_evidence(
            p_tenant_id text,
            p_subject_refs text[],
            p_memory_ids text[]
        )
        RETURNS TABLE (
            attempted_events integer,
            updated_events integer,
            evidence_removed integer,
            lineage_references_removed integer,
            remaining_hits integer
        )
        LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_scrub_agent_run_evidence$
        DECLARE
            v_context_tenant text;
            v_refs_text text;
            v_signature text;
            v_xid text;
            v_key bytea;
            v_message text;
            v_expected bytea;
            v_signature_bytes bytea;
            v_mismatch integer := 0;
            v_index integer;
            v_refs text[];
            v_sorted_refs text[];
            v_allowed_versions text[];
            v_sorted_memory_ids text[];
            v_db_memory_ids text[];
            v_event record;
            v_metadata jsonb;
            v_evidence jsonb;
            v_item jsonb;
            v_clean_item jsonb;
            v_clean_evidence jsonb;
            v_memory_id text;
            v_subject_ref text;
            v_stored_subject_ref text;
            v_lineage_subject_ref text;
            v_memory_found boolean;
            v_lineage_id text;
            v_lineage_key text;
            v_updated integer;
            v_attempted integer := 0;
            v_updated_events integer := 0;
            v_evidence_removed integer := 0;
            v_lineage_removed integer := 0;
            v_remaining_hits integer := 0;
        BEGIN
            IF p_tenant_id IS NULL
               OR p_tenant_id !~ '^[A-Za-z0-9_.-]{{1,128}}$'
               OR pg_catalog.current_setting('app.current_tenant', true)
                    IS DISTINCT FROM p_tenant_id
               OR session_user::text IS DISTINCT FROM {runtime_literal}
               OR NOT public.synapse_tenant_context_valid(p_tenant_id) THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'trace evidence scrub requires a valid signed tenant context';
            END IF;

            v_context_tenant := pg_catalog.current_setting('app.subject_erasure_tenant', true);
            v_refs_text := pg_catalog.current_setting('app.subject_erasure_subject_refs', true);
            v_signature := pg_catalog.current_setting('app.subject_erasure_signature', true);
            v_xid := pg_catalog.pg_current_xact_id_if_assigned()::text;
            IF v_context_tenant IS DISTINCT FROM p_tenant_id
               OR v_refs_text IS NULL OR v_refs_text = ''
               OR v_signature IS NULL OR v_signature !~ '^[a-f0-9]{{64}}$'
               OR v_xid IS NULL
               OR p_subject_refs IS NULL
               OR p_memory_ids IS NULL THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'trace evidence scrub requires a valid subject-erasure capability';
            END IF;

            v_refs := pg_catalog.string_to_array(v_refs_text, pg_catalog.chr(10));
            IF v_refs IS NULL OR pg_catalog.cardinality(v_refs) = 0
               OR EXISTS (
                    SELECT 1 FROM pg_catalog.unnest(v_refs) AS refs(ref)
                    WHERE ref IS NULL OR ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               ) THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-erasure capability references are invalid';
            END IF;
            SELECT pg_catalog.array_agg(ref ORDER BY ref COLLATE "C")
            INTO v_sorted_refs
            FROM (
                SELECT DISTINCT ref COLLATE "C" AS ref
                FROM pg_catalog.unnest(v_refs) AS refs(ref)
            ) AS canonical_refs;
            IF pg_catalog.cardinality(v_sorted_refs) <> pg_catalog.cardinality(v_refs)
               OR pg_catalog.array_to_string(v_sorted_refs, pg_catalog.chr(10)) <> v_refs_text
               OR p_subject_refs IS DISTINCT FROM v_sorted_refs THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'requested subject references do not match the signed capability';
            END IF;
            SELECT pg_catalog.array_agg(version ORDER BY version COLLATE "C")
            INTO v_allowed_versions
            FROM (
                SELECT DISTINCT pg_catalog.split_part(ref, ':', 1) AS version
                FROM pg_catalog.unnest(v_sorted_refs) AS refs(ref)
            ) AS configured_versions;

            IF v_allowed_versions IS NULL OR pg_catalog.cardinality(v_allowed_versions) = 0 THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-erasure capability has no configured key versions';
            END IF;

            IF EXISTS (
                SELECT 1 FROM pg_catalog.unnest(p_memory_ids) AS ids(memory_id)
                WHERE memory_id IS NULL OR memory_id !~ '^[A-Za-z0-9._:-]{{1,128}}$'
            ) THEN
                RAISE EXCEPTION USING ERRCODE = '22023',
                    MESSAGE = 'trace evidence scrub memory inventory is invalid';
            END IF;
            SELECT COALESCE(
                pg_catalog.array_agg(memory_id ORDER BY memory_id COLLATE "C"),
                ARRAY[]::text[]
            )
            INTO v_sorted_memory_ids
            FROM (
                SELECT DISTINCT memory_id
                FROM pg_catalog.unnest(p_memory_ids) AS ids(memory_id)
            ) AS canonical_ids;
            IF pg_catalog.cardinality(v_sorted_memory_ids) IS DISTINCT FROM
               pg_catalog.cardinality(p_memory_ids)
               OR p_memory_ids IS DISTINCT FROM v_sorted_memory_ids THEN
                RAISE EXCEPTION USING ERRCODE = '22023',
                    MESSAGE = 'trace evidence scrub memory inventory is not canonical';
            END IF;

            v_message :=
                pg_catalog.octet_length(pg_catalog.convert_to(
                    'synapse-memory-subject-erasure-delete-v1', 'UTF8'
                ))::text || ':' || 'synapse-memory-subject-erasure-delete-v1'
                || pg_catalog.octet_length(pg_catalog.convert_to(
                    pg_catalog.current_database()::text, 'UTF8'
                ))::text || ':' || pg_catalog.current_database()::text
                || pg_catalog.octet_length(pg_catalog.convert_to(
                    session_user::text, 'UTF8'
                ))::text || ':' || session_user::text
                || pg_catalog.octet_length(pg_catalog.convert_to(
                    pg_catalog.pg_backend_pid()::text, 'UTF8'
                ))::text || ':' || pg_catalog.pg_backend_pid()::text
                || pg_catalog.octet_length(pg_catalog.convert_to(v_xid, 'UTF8'))::text
                || ':' || v_xid
                || pg_catalog.octet_length(pg_catalog.convert_to(v_context_tenant, 'UTF8'))::text
                || ':' || v_context_tenant
                || pg_catalog.octet_length(pg_catalog.convert_to(v_refs_text, 'UTF8'))::text
                || ':' || v_refs_text;

            SELECT hmac_key INTO v_key
            FROM synapse_private.tenant_context_keys
            WHERE singleton = TRUE;
            IF v_key IS NULL OR pg_catalog.octet_length(v_key) <> 32 THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-erasure authorization is unavailable';
            END IF;
            EXECUTE 'SELECT {crypto_schema}.hmac(pg_catalog.convert_to($1, ''UTF8''), $2, ''sha256'')'
                INTO v_expected USING v_message, v_key;
            v_signature_bytes := pg_catalog.decode(v_signature, 'hex');
            IF pg_catalog.octet_length(v_expected) <> 32
               OR pg_catalog.octet_length(v_signature_bytes) <> 32 THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-erasure capability is invalid';
            END IF;
            FOR v_index IN 0..31 LOOP
                v_mismatch := v_mismatch | (
                    pg_catalog.get_byte(v_signature_bytes, v_index)
                    # pg_catalog.get_byte(v_expected, v_index)
                );
            END LOOP;
            IF v_mismatch <> 0 THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-erasure capability is invalid';
            END IF;

            -- Serialize even direct function calls with subject-attributed
            -- ingestion before checking the live inventory. Normal erasure
            -- already holds this lock; transaction advisory locks are reentrant.
            PERFORM pg_catalog.pg_advisory_xact_lock(
                pg_catalog.hashtextextended(
                    'synapse-memory:subject-inventory:' || p_tenant_id, 0
                )
            );

            -- Bind the caller's candidate inventory to the actual live memory
            -- rows. No caller-supplied ID can authorize an unrelated evidence edit.
            SELECT COALESCE(
                pg_catalog.array_agg(m.id::text ORDER BY m.id::text COLLATE "C"),
                ARRAY[]::text[]
            )
            INTO v_db_memory_ids
            FROM public.memories AS m
            WHERE m.tenant_id::text COLLATE "C" = p_tenant_id COLLATE "C"
              AND m.subject_ref::text COLLATE "C" = ANY(v_sorted_refs);
            IF v_db_memory_ids IS DISTINCT FROM p_memory_ids THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'memory inventory does not match the signed subject scope';
            END IF;

            -- Serialize direct calls with the normal trace writers as well.
            PERFORM pg_catalog.pg_advisory_xact_lock(
                pg_catalog.hashtextextended(
                    'synapse-memory:trace-tenant:' || p_tenant_id, 0
                )
            );

            FOR v_event IN
                SELECT e.run_id, e.sequence_number, e.metadata_json
                FROM public.agent_run_events AS e
                WHERE e.tenant_id::text COLLATE "C" = p_tenant_id COLLATE "C"
                ORDER BY e.run_id, e.sequence_number
                FOR UPDATE
            LOOP
                v_attempted := v_attempted + 1;
                BEGIN
                    v_metadata := v_event.metadata_json::jsonb;
                EXCEPTION WHEN invalid_text_representation THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'stored trace metadata is invalid; erasure aborted';
                END;
                IF pg_catalog.jsonb_typeof(v_metadata) IS DISTINCT FROM 'object' THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'stored trace metadata is invalid; erasure aborted';
                END IF;
                IF v_metadata ? 'memory_evidence' THEN
                    v_evidence := v_metadata -> 'memory_evidence';
                    IF pg_catalog.jsonb_typeof(v_evidence) IS DISTINCT FROM 'array' THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'stored trace evidence is invalid; erasure aborted';
                    END IF;
                ELSE
                    v_evidence := '[]'::jsonb;
                END IF;

                v_clean_evidence := '[]'::jsonb;
                FOR v_item IN
                    SELECT element FROM pg_catalog.jsonb_array_elements(v_evidence) AS items(element)
                LOOP
                    IF pg_catalog.jsonb_typeof(v_item) IS DISTINCT FROM 'object' THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'stored trace evidence item is invalid; erasure aborted';
                    END IF;
                    IF pg_catalog.jsonb_typeof(v_item -> 'memory_id') IS DISTINCT FROM 'string' THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'stored trace memory reference is invalid; erasure aborted';
                    END IF;
                    v_memory_id := v_item ->> 'memory_id';
                    IF v_memory_id !~ '^[A-Za-z0-9._:-]{{1,128}}$' THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'stored trace memory reference is invalid; erasure aborted';
                    END IF;

                    v_subject_ref := NULL;
                    v_stored_subject_ref := NULL;
                    v_memory_found := false;
                    IF v_item ? 'subject_ref' AND pg_catalog.jsonb_typeof(v_item -> 'subject_ref') <> 'null' THEN
                        IF pg_catalog.jsonb_typeof(v_item -> 'subject_ref') IS DISTINCT FROM 'string'
                           OR (v_item ->> 'subject_ref') !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}
                    IF v_item ? 'supersedes' AND pg_catalog.jsonb_typeof(v_item -> 'supersedes') <> 'null' THEN
                        IF pg_catalog.jsonb_typeof(v_item -> 'supersedes') IS DISTINCT FROM 'string'
                           OR (v_item ->> 'supersedes') !~ '^[A-Za-z0-9._:-]{{1,128}}
                    IF v_memory_id = ANY(v_db_memory_ids)
                       OR v_subject_ref = ANY(v_sorted_refs) THEN
                        v_evidence_removed := v_evidence_removed + 1;
                        CONTINUE;
                    END IF;

                    v_clean_item := v_item;
                    FOREACH v_lineage_key IN ARRAY ARRAY['supersedes', 'superseded_by'] LOOP
                        IF v_clean_item ? v_lineage_key
                           AND pg_catalog.jsonb_typeof(v_clean_item -> v_lineage_key) <> 'null'
                           AND (v_clean_item ->> v_lineage_key) = ANY(v_db_memory_ids) THEN
                            v_clean_item := v_clean_item - v_lineage_key;
                            v_lineage_removed := v_lineage_removed + 1;
                        END IF;
                    END LOOP;
                    v_clean_evidence := v_clean_evidence || pg_catalog.jsonb_build_array(v_clean_item);
                END LOOP;

                IF v_clean_evidence IS DISTINCT FROM v_evidence THEN
                    v_metadata := pg_catalog.jsonb_set(
                        v_metadata, '{{memory_evidence}}', v_clean_evidence, true
                    );
                    UPDATE public.agent_run_events
                    SET metadata_json = v_metadata::text
                    WHERE tenant_id = p_tenant_id
                      AND run_id = v_event.run_id
                      AND sequence_number = v_event.sequence_number;
                    GET DIAGNOSTICS v_updated = ROW_COUNT;
                    IF v_updated <> 1 THEN
                        RAISE EXCEPTION USING ERRCODE = '40001',
                            MESSAGE = 'trace evidence changed during erasure';
                    END IF;
                    v_updated_events := v_updated_events + 1;
                END IF;
            END LOOP;

            -- Re-read persisted rows inside this transaction. Malformed JSON or
            -- any surviving target reference aborts the entire erasure transaction.
            FOR v_event IN
                SELECT e.run_id, e.sequence_number, e.metadata_json
                FROM public.agent_run_events AS e
                WHERE e.tenant_id::text COLLATE "C" = p_tenant_id COLLATE "C"
                ORDER BY e.run_id, e.sequence_number
            LOOP
                BEGIN
                    v_metadata := v_event.metadata_json::jsonb;
                EXCEPTION WHEN invalid_text_representation THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'trace post-check metadata is invalid';
                END;
                IF pg_catalog.jsonb_typeof(v_metadata) IS DISTINCT FROM 'object' THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'trace post-check metadata is invalid';
                END IF;
                v_evidence := COALESCE(v_metadata -> 'memory_evidence', '[]'::jsonb);
                IF pg_catalog.jsonb_typeof(v_evidence) IS DISTINCT FROM 'array' THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'trace post-check evidence is invalid';
                END IF;
                FOR v_item IN
                    SELECT element FROM pg_catalog.jsonb_array_elements(v_evidence) AS items(element)
                LOOP
                    IF pg_catalog.jsonb_typeof(v_item) IS DISTINCT FROM 'object' THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'trace post-check evidence item is invalid';
                    END IF;
                    IF (
                        pg_catalog.jsonb_typeof(v_item -> 'memory_id') = 'string'
                        AND (v_item ->> 'memory_id') = ANY(v_db_memory_ids)
                    ) OR (
                        pg_catalog.jsonb_typeof(v_item -> 'subject_ref') = 'string'
                        AND (v_item ->> 'subject_ref') = ANY(v_sorted_refs)
                    ) OR (
                        pg_catalog.jsonb_typeof(v_item -> 'supersedes') = 'string'
                        AND (v_item ->> 'supersedes') = ANY(v_db_memory_ids)
                    ) OR (
                        pg_catalog.jsonb_typeof(v_item -> 'superseded_by') = 'string'
                        AND (v_item ->> 'superseded_by') = ANY(v_db_memory_ids)
                    ) THEN
                        v_remaining_hits := v_remaining_hits + 1;
                    END IF;
                END LOOP;
            END LOOP;

            IF v_remaining_hits <> 0 THEN
                RAISE EXCEPTION USING ERRCODE = '40001',
                    MESSAGE = 'trace evidence scrub post-check failed';
            END IF;

            RETURN QUERY SELECT
                v_attempted, v_updated_events, v_evidence_removed,
                v_lineage_removed, v_remaining_hits;
        END;
        $synapse_scrub_agent_run_evidence$;
    """
    cur.execute(function_sql)
    cur.execute(
        "ALTER FUNCTION public.synapse_scrub_agent_run_evidence(text,text[],text[]) OWNER TO "
        + role_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_scrub_agent_run_evidence(text,text[],text[]) FROM PUBLIC"
    )
    cur.execute(
        "GRANT EXECUTE ON FUNCTION public.synapse_scrub_agent_run_evidence(text,text[],text[]) TO "
        + runtime_ident
    )
    cur.execute(
        "REVOKE UPDATE ON TABLE public.agent_run_events FROM PUBLIC, " + runtime_ident
    )

    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "pg_catalog.has_table_privilege(%s, 'public.agent_run_events', 'UPDATE') "
        "FROM pg_catalog.pg_proc p "
        "WHERE p.oid = pg_catalog.to_regprocedure("
        "'public.synapse_scrub_agent_run_evidence(text,text[],text[])')",
        (expected_runtime, expected_runtime),
    )
    verified = cur.fetchone()
    if (
        not verified
        or not bool(verified[0])
        or verified[1] != expected_admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or not bool(verified[3])
        or bool(verified[4])
        or bool(verified[5])
    ):
        raise RuntimeError(
            "v23 trace scrub function must be migration-owned, SECURITY DEFINER, "
            "fixed-search-path, runtime-executable, not PUBLIC-executable, and "
            "runtime direct UPDATE on agent_run_events must be revoked"
        )
 THEN
                            RAISE EXCEPTION USING ERRCODE = '22023',
                                MESSAGE = 'stored trace lineage reference is invalid; erasure aborted';
                        END IF;
                        v_lineage_id := v_item ->> 'supersedes';
                        IF NOT (v_lineage_id = ANY(v_db_memory_ids)) THEN
                            SELECT m.subject_ref::text INTO v_lineage_subject_ref
                            FROM public.memories AS m
                            WHERE m.tenant_id::text COLLATE "C" = p_tenant_id COLLATE "C"
                              AND m.id::text COLLATE "C" = v_lineage_id COLLATE "C"
                            FOR KEY SHARE;
                            IF NOT FOUND
                               OR v_lineage_subject_ref IS DISTINCT FROM v_subject_ref THEN
                                RAISE EXCEPTION USING ERRCODE = '22023',
                                    MESSAGE = 'trace lineage attribution cannot be verified; erasure aborted';
                            END IF;
                        END IF;
                    END IF;
                    IF v_item ? 'superseded_by' AND pg_catalog.jsonb_typeof(v_item -> 'superseded_by') <> 'null' THEN
                        IF pg_catalog.jsonb_typeof(v_item -> 'superseded_by') IS DISTINCT FROM 'string'
                           OR (v_item ->> 'superseded_by') !~ '^[A-Za-z0-9._:-]{{1,128}}
                    IF v_memory_id = ANY(v_db_memory_ids)
                       OR v_subject_ref = ANY(v_sorted_refs) THEN
                        v_evidence_removed := v_evidence_removed + 1;
                        CONTINUE;
                    END IF;

                    v_clean_item := v_item;
                    FOREACH v_lineage_key IN ARRAY ARRAY['supersedes', 'superseded_by'] LOOP
                        IF v_clean_item ? v_lineage_key
                           AND pg_catalog.jsonb_typeof(v_clean_item -> v_lineage_key) <> 'null'
                           AND (v_clean_item ->> v_lineage_key) = ANY(v_db_memory_ids) THEN
                            v_clean_item := v_clean_item - v_lineage_key;
                            v_lineage_removed := v_lineage_removed + 1;
                        END IF;
                    END LOOP;
                    v_clean_evidence := v_clean_evidence || pg_catalog.jsonb_build_array(v_clean_item);
                END LOOP;

                IF v_clean_evidence IS DISTINCT FROM v_evidence THEN
                    v_metadata := pg_catalog.jsonb_set(
                        v_metadata, '{memory_evidence}', v_clean_evidence, true
                    );
                    UPDATE public.agent_run_events
                    SET metadata_json = v_metadata::text
                    WHERE tenant_id = p_tenant_id
                      AND run_id = v_event.run_id
                      AND sequence_number = v_event.sequence_number;
                    GET DIAGNOSTICS v_updated = ROW_COUNT;
                    IF v_updated <> 1 THEN
                        RAISE EXCEPTION USING ERRCODE = '40001',
                            MESSAGE = 'trace evidence changed during erasure';
                    END IF;
                    v_updated_events := v_updated_events + 1;
                END IF;
            END LOOP;

            -- Re-read persisted rows inside this transaction. Malformed JSON or
            -- any surviving target reference aborts the entire erasure transaction.
            FOR v_event IN
                SELECT e.run_id, e.sequence_number, e.metadata_json
                FROM public.agent_run_events AS e
                WHERE e.tenant_id::text COLLATE "C" = p_tenant_id COLLATE "C"
                ORDER BY e.run_id, e.sequence_number
            LOOP
                BEGIN
                    v_metadata := v_event.metadata_json::jsonb;
                EXCEPTION WHEN invalid_text_representation THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'trace post-check metadata is invalid';
                END;
                IF pg_catalog.jsonb_typeof(v_metadata) IS DISTINCT FROM 'object' THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'trace post-check metadata is invalid';
                END IF;
                v_evidence := COALESCE(v_metadata -> 'memory_evidence', '[]'::jsonb);
                IF pg_catalog.jsonb_typeof(v_evidence) IS DISTINCT FROM 'array' THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'trace post-check evidence is invalid';
                END IF;
                FOR v_item IN
                    SELECT element FROM pg_catalog.jsonb_array_elements(v_evidence) AS items(element)
                LOOP
                    IF pg_catalog.jsonb_typeof(v_item) IS DISTINCT FROM 'object' THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'trace post-check evidence item is invalid';
                    END IF;
                    IF (
                        pg_catalog.jsonb_typeof(v_item -> 'memory_id') = 'string'
                        AND (v_item ->> 'memory_id') = ANY(v_db_memory_ids)
                    ) OR (
                        pg_catalog.jsonb_typeof(v_item -> 'subject_ref') = 'string'
                        AND (v_item ->> 'subject_ref') = ANY(v_sorted_refs)
                    ) OR (
                        pg_catalog.jsonb_typeof(v_item -> 'supersedes') = 'string'
                        AND (v_item ->> 'supersedes') = ANY(v_db_memory_ids)
                    ) OR (
                        pg_catalog.jsonb_typeof(v_item -> 'superseded_by') = 'string'
                        AND (v_item ->> 'superseded_by') = ANY(v_db_memory_ids)
                    ) THEN
                        v_remaining_hits := v_remaining_hits + 1;
                    END IF;
                END LOOP;
            END LOOP;

            IF v_remaining_hits <> 0 THEN
                RAISE EXCEPTION USING ERRCODE = '40001',
                    MESSAGE = 'trace evidence scrub post-check failed';
            END IF;

            RETURN QUERY SELECT
                v_attempted, v_updated_events, v_evidence_removed,
                v_lineage_removed, v_remaining_hits;
        END;
        $synapse_scrub_agent_run_evidence$;
    """
    cur.execute(function_sql)
    cur.execute(
        "ALTER FUNCTION public.synapse_scrub_agent_run_evidence(text,text[],text[]) OWNER TO "
        + role_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_scrub_agent_run_evidence(text,text[],text[]) FROM PUBLIC"
    )
    cur.execute(
        "GRANT EXECUTE ON FUNCTION public.synapse_scrub_agent_run_evidence(text,text[],text[]) TO "
        + runtime_ident
    )
    cur.execute(
        "REVOKE UPDATE ON TABLE public.agent_run_events FROM PUBLIC, " + runtime_ident
    )

    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "pg_catalog.has_table_privilege(%s, 'public.agent_run_events', 'UPDATE') "
        "FROM pg_catalog.pg_proc p "
        "WHERE p.oid = pg_catalog.to_regprocedure("
        "'public.synapse_scrub_agent_run_evidence(text,text[],text[])')",
        (expected_runtime, expected_runtime),
    )
    verified = cur.fetchone()
    if (
        not verified
        or not bool(verified[0])
        or verified[1] != expected_admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or not bool(verified[3])
        or bool(verified[4])
        or bool(verified[5])
    ):
        raise RuntimeError(
            "v23 trace scrub function must be migration-owned, SECURITY DEFINER, "
            "fixed-search-path, runtime-executable, not PUBLIC-executable, and "
            "runtime direct UPDATE on agent_run_events must be revoked"
        )
 THEN
                            RAISE EXCEPTION USING ERRCODE = '22023',
                                MESSAGE = 'stored trace lineage reference is invalid; erasure aborted';
                        END IF;
                        v_lineage_id := v_item ->> 'superseded_by';
                        IF NOT (v_lineage_id = ANY(v_db_memory_ids)) THEN
                            SELECT m.subject_ref::text INTO v_lineage_subject_ref
                            FROM public.memories AS m
                            WHERE m.tenant_id::text COLLATE "C" = p_tenant_id COLLATE "C"
                              AND m.id::text COLLATE "C" = v_lineage_id COLLATE "C"
                            FOR KEY SHARE;
                            IF NOT FOUND
                               OR v_lineage_subject_ref IS DISTINCT FROM v_subject_ref THEN
                                RAISE EXCEPTION USING ERRCODE = '22023',
                                    MESSAGE = 'trace lineage attribution cannot be verified; erasure aborted';
                            END IF;
                        END IF;
                    END IF;

                    IF v_memory_id = ANY(v_db_memory_ids)
                       OR v_subject_ref = ANY(v_sorted_refs) THEN
                        v_evidence_removed := v_evidence_removed + 1;
                        CONTINUE;
                    END IF;

                    v_clean_item := v_item;
                    FOREACH v_lineage_key IN ARRAY ARRAY['supersedes', 'superseded_by'] LOOP
                        IF v_clean_item ? v_lineage_key
                           AND pg_catalog.jsonb_typeof(v_clean_item -> v_lineage_key) <> 'null'
                           AND (v_clean_item ->> v_lineage_key) = ANY(v_db_memory_ids) THEN
                            v_clean_item := v_clean_item - v_lineage_key;
                            v_lineage_removed := v_lineage_removed + 1;
                        END IF;
                    END LOOP;
                    v_clean_evidence := v_clean_evidence || pg_catalog.jsonb_build_array(v_clean_item);
                END LOOP;

                IF v_clean_evidence IS DISTINCT FROM v_evidence THEN
                    v_metadata := pg_catalog.jsonb_set(
                        v_metadata, '{memory_evidence}', v_clean_evidence, true
                    );
                    UPDATE public.agent_run_events
                    SET metadata_json = v_metadata::text
                    WHERE tenant_id = p_tenant_id
                      AND run_id = v_event.run_id
                      AND sequence_number = v_event.sequence_number;
                    GET DIAGNOSTICS v_updated = ROW_COUNT;
                    IF v_updated <> 1 THEN
                        RAISE EXCEPTION USING ERRCODE = '40001',
                            MESSAGE = 'trace evidence changed during erasure';
                    END IF;
                    v_updated_events := v_updated_events + 1;
                END IF;
            END LOOP;

            -- Re-read persisted rows inside this transaction. Malformed JSON or
            -- any surviving target reference aborts the entire erasure transaction.
            FOR v_event IN
                SELECT e.run_id, e.sequence_number, e.metadata_json
                FROM public.agent_run_events AS e
                WHERE e.tenant_id::text COLLATE "C" = p_tenant_id COLLATE "C"
                ORDER BY e.run_id, e.sequence_number
            LOOP
                BEGIN
                    v_metadata := v_event.metadata_json::jsonb;
                EXCEPTION WHEN invalid_text_representation THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'trace post-check metadata is invalid';
                END;
                IF pg_catalog.jsonb_typeof(v_metadata) IS DISTINCT FROM 'object' THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'trace post-check metadata is invalid';
                END IF;
                v_evidence := COALESCE(v_metadata -> 'memory_evidence', '[]'::jsonb);
                IF pg_catalog.jsonb_typeof(v_evidence) IS DISTINCT FROM 'array' THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'trace post-check evidence is invalid';
                END IF;
                FOR v_item IN
                    SELECT element FROM pg_catalog.jsonb_array_elements(v_evidence) AS items(element)
                LOOP
                    IF pg_catalog.jsonb_typeof(v_item) IS DISTINCT FROM 'object' THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'trace post-check evidence item is invalid';
                    END IF;
                    IF (
                        pg_catalog.jsonb_typeof(v_item -> 'memory_id') = 'string'
                        AND (v_item ->> 'memory_id') = ANY(v_db_memory_ids)
                    ) OR (
                        pg_catalog.jsonb_typeof(v_item -> 'subject_ref') = 'string'
                        AND (v_item ->> 'subject_ref') = ANY(v_sorted_refs)
                    ) OR (
                        pg_catalog.jsonb_typeof(v_item -> 'supersedes') = 'string'
                        AND (v_item ->> 'supersedes') = ANY(v_db_memory_ids)
                    ) OR (
                        pg_catalog.jsonb_typeof(v_item -> 'superseded_by') = 'string'
                        AND (v_item ->> 'superseded_by') = ANY(v_db_memory_ids)
                    ) THEN
                        v_remaining_hits := v_remaining_hits + 1;
                    END IF;
                END LOOP;
            END LOOP;

            IF v_remaining_hits <> 0 THEN
                RAISE EXCEPTION USING ERRCODE = '40001',
                    MESSAGE = 'trace evidence scrub post-check failed';
            END IF;

            RETURN QUERY SELECT
                v_attempted, v_updated_events, v_evidence_removed,
                v_lineage_removed, v_remaining_hits;
        END;
        $synapse_scrub_agent_run_evidence$;
    """
    cur.execute(function_sql)
    cur.execute(
        "ALTER FUNCTION public.synapse_scrub_agent_run_evidence(text,text[],text[]) OWNER TO "
        + role_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_scrub_agent_run_evidence(text,text[],text[]) FROM PUBLIC"
    )
    cur.execute(
        "GRANT EXECUTE ON FUNCTION public.synapse_scrub_agent_run_evidence(text,text[],text[]) TO "
        + runtime_ident
    )
    cur.execute(
        "REVOKE UPDATE ON TABLE public.agent_run_events FROM PUBLIC, " + runtime_ident
    )

    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "pg_catalog.has_table_privilege(%s, 'public.agent_run_events', 'UPDATE') "
        "FROM pg_catalog.pg_proc p "
        "WHERE p.oid = pg_catalog.to_regprocedure("
        "'public.synapse_scrub_agent_run_evidence(text,text[],text[])')",
        (expected_runtime, expected_runtime),
    )
    verified = cur.fetchone()
    if (
        not verified
        or not bool(verified[0])
        or verified[1] != expected_admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or not bool(verified[3])
        or bool(verified[4])
        or bool(verified[5])
    ):
        raise RuntimeError(
            "v23 trace scrub function must be migration-owned, SECURITY DEFINER, "
            "fixed-search-path, runtime-executable, not PUBLIC-executable, and "
            "runtime direct UPDATE on agent_run_events must be revoked"
        )
