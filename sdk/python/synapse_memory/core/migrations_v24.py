"""Schema v24: enforce the agent trace metadata contract inside PostgreSQL.

The trigger is deliberately independent of the Python SDK: writes made with the
least-privilege runtime role must satisfy the same bounded metadata contract.
"""

from __future__ import annotations

import os
import re
from typing import Any

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def m24_trace_metadata_guard_sqlite(cur: Any) -> None:
    """SQLite continues to validate trace metadata in the transaction-owning store."""
    return


def m24_trace_metadata_guard_postgres(
    cur: Any,
    expected_admin_role: str | None = None,
    runtime_role: str | None = None,
) -> None:
    """Install and verify a migration-owned PostgreSQL metadata trigger."""
    admin = (expected_admin_role or os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")).strip()
    runtime = (runtime_role or os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app")).strip()
    if not _IDENTIFIER_RE.fullmatch(admin) or not _IDENTIFIER_RE.fullmatch(runtime) or admin == runtime:
        raise RuntimeError("v24 database roles are invalid or identical")

    cur.execute("SELECT session_user, current_user")
    identity = cur.fetchone()
    if not identity or identity[0] != admin or identity[1] != admin:
        raise RuntimeError("v24 requires the direct configured migration role")

    cur.execute(
        "SELECT tableowner FROM pg_catalog.pg_tables "
        "WHERE schemaname = 'public' AND tablename = 'agent_run_events'"
    )
    owner = cur.fetchone()
    if not owner or owner[0] != admin:
        raise RuntimeError("v24 requires public.agent_run_events to be owned by the migration role")

    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_proc "
        "WHERE oid = pg_catalog.to_regprocedure('public.synapse_tenant_context_valid(text)')), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_proc "
        "WHERE oid = pg_catalog.to_regprocedure('public.synapse_json_has_duplicate_object_keys(json)'))"
    )
    helpers = cur.fetchone()
    if not helpers or not all(helpers):
        raise RuntimeError("v24 requires the signed tenant verifier and duplicate-key validator")

    admin_ident = '"' + admin.replace('"', '""') + '"'
    runtime_ident = '"' + runtime.replace('"', '""') + '"'

    function_sql = r"""
        CREATE OR REPLACE FUNCTION public.synapse_validate_agent_run_event_metadata()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_trace_metadata_guard$
        DECLARE
            v_document json;
            v_metadata jsonb;
            v_item jsonb;
            v_scores jsonb;
            v_memory_id text;
            v_subject_ref text;
            v_supersedes text;
            v_superseded_by text;
            v_seen_ids text[] := ARRAY[]::text[];
            v_memory record;
            v_count integer := 0;
            v_value jsonb;
            v_key text;
        BEGIN
            -- SECURITY DEFINER bypasses forced RLS for its owner. Re-establish
            -- the signed tenant boundary before reading any tenant data.
            IF NEW.tenant_id IS NULL
               OR NEW.tenant_id !~ '^[A-Za-z0-9_.-]{1,128}$'
               OR pg_catalog.current_setting('app.current_tenant', true)
                    IS DISTINCT FROM NEW.tenant_id::text
               OR session_user::text <> @RUNTIME_LITERAL@
               OR NOT public.synapse_tenant_context_valid(NEW.tenant_id::text) THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'trace metadata requires a valid signed tenant context';
            END IF;

            IF pg_catalog.octet_length(pg_catalog.convert_to(NEW.metadata_json, 'UTF8')) > 65536 THEN
                RAISE EXCEPTION USING ERRCODE = '22023',
                    MESSAGE = 'trace metadata exceeds the 64 KiB limit';
            END IF;

            BEGIN
                v_document := NEW.metadata_json::json;
            EXCEPTION WHEN invalid_text_representation THEN
                RAISE EXCEPTION USING ERRCODE = '22023',
                    MESSAGE = 'trace metadata must be valid JSON';
            END;
            IF public.synapse_json_has_duplicate_object_keys(v_document) THEN
                RAISE EXCEPTION USING ERRCODE = '22023',
                    MESSAGE = 'trace metadata must not contain duplicate object keys';
            END IF;
            v_metadata := v_document::jsonb;
            IF pg_catalog.jsonb_typeof(v_metadata) IS DISTINCT FROM 'object' THEN
                RAISE EXCEPTION USING ERRCODE = '22023',
                    MESSAGE = 'trace metadata must be a JSON object';
            END IF;

            IF NEW.event_type <> 'memory.retrieval' THEN
                IF v_metadata <> '{}'::jsonb THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'only memory.retrieval events may contain metadata';
                END IF;
                RETURN NEW;
            END IF;

            IF (v_metadata - ARRAY[
                'retrieval_id', 'retrieval_as_of', 'protected_constraints_count',
                'protected_constraints_token_cost', 'memory_evidence'
            ]) <> '{}'::jsonb THEN
                RAISE EXCEPTION USING ERRCODE = '22023',
                    MESSAGE = 'trace metadata contains unsupported fields';
            END IF;

            IF pg_catalog.jsonb_typeof(v_metadata -> 'retrieval_id') IS DISTINCT FROM 'string'
               OR (v_metadata ->> 'retrieval_id') !~ '^[A-Za-z0-9._:-]{1,128}$'
               OR pg_catalog.jsonb_typeof(v_metadata -> 'memory_evidence') IS DISTINCT FROM 'array' THEN
                RAISE EXCEPTION USING ERRCODE = '22023',
                    MESSAGE = 'retrieval metadata is missing valid required fields';
            END IF;

            IF (v_metadata ? 'retrieval_as_of') AND (
                pg_catalog.jsonb_typeof(v_metadata -> 'retrieval_as_of') IS DISTINCT FROM 'number'
                OR (v_metadata ->> 'retrieval_as_of')::numeric < 0
            ) THEN
                RAISE EXCEPTION USING ERRCODE = '22023',
                    MESSAGE = 'retrieval_as_of must be a finite non-negative number';
            END IF;

            IF (v_metadata ? 'protected_constraints_count')
                    <> (v_metadata ? 'protected_constraints_token_cost') THEN
                RAISE EXCEPTION USING ERRCODE = '22023',
                    MESSAGE = 'protected constraint fields must be supplied together';
            END IF;
            IF v_metadata ? 'protected_constraints_count' AND (
                pg_catalog.jsonb_typeof(v_metadata -> 'protected_constraints_count') IS DISTINCT FROM 'number'
                OR (v_metadata ->> 'protected_constraints_count') !~ '^(0|[1-8])$'
                OR pg_catalog.jsonb_typeof(v_metadata -> 'protected_constraints_token_cost') IS DISTINCT FROM 'number'
                OR (v_metadata ->> 'protected_constraints_token_cost') !~ '^(0|[1-9][0-9]*)$'
                OR (v_metadata ->> 'protected_constraints_token_cost')::numeric > 8000
            ) THEN
                RAISE EXCEPTION USING ERRCODE = '22023',
                    MESSAGE = 'protected constraint metadata is outside its allowed range';
            END IF;

            IF pg_catalog.jsonb_array_length(v_metadata -> 'memory_evidence') > 100 THEN
                RAISE EXCEPTION USING ERRCODE = '22023',
                    MESSAGE = 'memory_evidence exceeds 100 records';
            END IF;

            FOR v_item IN
                SELECT element
                FROM pg_catalog.jsonb_array_elements(v_metadata -> 'memory_evidence') AS evidence(element)
            LOOP
                v_count := v_count + 1;
                IF pg_catalog.jsonb_typeof(v_item) IS DISTINCT FROM 'object'
                   OR (v_item - ARRAY[
                        'memory_id', 'rank', 'score_components', 'token_cost', 'packed',
                        'created_at', 'supersedes', 'superseded_by', 'source_type',
                        'source_id', 'observed_at', 'valid_from', 'valid_until',
                        'trust_level', 'supersession_reason', 'retracted_at',
                        'retraction_reason', 'subject_ref'
                   ]) <> '{}'::jsonb THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence contains an unsupported shape or field';
                END IF;

                IF pg_catalog.jsonb_typeof(v_item -> 'memory_id') IS DISTINCT FROM 'string'
                   OR (v_item ->> 'memory_id') !~ '^[A-Za-z0-9._:-]{1,128}$'
                   OR pg_catalog.jsonb_typeof(v_item -> 'rank') IS DISTINCT FROM 'number'
                   OR (v_item ->> 'rank') !~ '^[1-9][0-9]*$' THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence requires a valid ID and positive integer rank';
                END IF;
                v_memory_id := v_item ->> 'memory_id';
                IF v_memory_id = ANY(v_seen_ids) THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence IDs must be unique';
                END IF;
                v_seen_ids := pg_catalog.array_append(v_seen_ids, v_memory_id);

                IF v_item ? 'token_cost' AND (
                    pg_catalog.jsonb_typeof(v_item -> 'token_cost') IS DISTINCT FROM 'number'
                    OR (v_item ->> 'token_cost') !~ '^(0|[1-9][0-9]*)$'
                ) THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence token_cost must be a non-negative integer';
                END IF;
                IF v_item ? 'packed' AND pg_catalog.jsonb_typeof(v_item -> 'packed') IS DISTINCT FROM 'boolean' THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence packed must be boolean';
                END IF;

                v_scores := COALESCE(v_item -> 'score_components', '{}'::jsonb);
                IF pg_catalog.jsonb_typeof(v_scores) IS DISTINCT FROM 'object'
                   OR (v_scores - ARRAY[
                        'relevance_score', 'retrieval_score', 'lexical_rank', 'dense_score',
                        'rrf_score', 'decay_multiplier', 'bm25_score', 'semantic_score',
                        'sparse_rank', 'dense_rank', 'fused_score'
                   ]) <> '{}'::jsonb THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence contains unsupported score components';
                END IF;
                FOR v_key, v_value IN SELECT key, value FROM pg_catalog.jsonb_each(v_scores)
                LOOP
                    IF pg_catalog.jsonb_typeof(v_value) IS DISTINCT FROM 'number' THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory score components must be finite numbers';
                    END IF;
                END LOOP;

                IF v_item ? 'subject_ref' AND pg_catalog.jsonb_typeof(v_item -> 'subject_ref') NOT IN ('string', 'null') THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref has an invalid type';
                END IF;
                IF v_item ? 'subject_ref' AND (v_item ->> 'subject_ref') IS NOT NULL
                   AND (v_item ->> 'subject_ref') !~ '^[A-Za-z0-9_-]{1,32}:[a-f0-9]{64}$' THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref is invalid';
                END IF;

                FOREACH v_key IN ARRAY ARRAY['supersedes', 'superseded_by'] LOOP
                    IF v_item ? v_key AND pg_catalog.jsonb_typeof(v_item -> v_key) NOT IN ('string', 'null') THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence lineage has an invalid type';
                    END IF;
                    IF v_item ? v_key AND (v_item ->> v_key) IS NOT NULL
                       AND (v_item ->> v_key) !~ '^[A-Za-z0-9._:-]{1,128}$' THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence lineage ID is invalid';
                    END IF;
                END LOOP;

                IF v_item ? 'source_type' AND v_item ->> 'source_type' NOT IN ('unspecified', 'user', 'tool', 'document', 'system', 'import') THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence source_type is invalid';
                END IF;
                IF v_item ? 'trust_level' AND v_item ->> 'trust_level' NOT IN ('unverified', 'low', 'medium', 'high', 'authoritative') THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence trust_level is invalid';
                END IF;
                IF v_item ? 'source_id' AND v_item -> 'source_id' <> 'null'::jsonb AND (
                    pg_catalog.jsonb_typeof(v_item -> 'source_id') IS DISTINCT FROM 'string'
                    OR (v_item ->> 'source_id') !~ '^[A-Za-z0-9._:-]{1,256}
                        MESSAGE = 'memory evidence source_id is invalid';
                END IF;

                FOREACH v_key IN ARRAY ARRAY['created_at', 'observed_at', 'valid_from', 'valid_until', 'retracted_at'] LOOP
                    IF v_item ? v_key AND v_item -> v_key <> 'null'::jsonb AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'number'
                        OR (v_key <> 'created_at' AND (v_item ->> v_key)::numeric < 0)
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence timestamp is invalid';
                    END IF;
                END LOOP;
                FOREACH v_key IN ARRAY ARRAY['supersession_reason', 'retraction_reason'] LOOP
                    IF v_item ? v_key AND v_item -> v_key <> 'null'::jsonb AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'string'
                        OR (v_item ->> v_key) !~ '^[a-z][a-z0-9_]{0,127}
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                ) THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence source_id is invalid';
                END IF;

                FOREACH v_key IN ARRAY ARRAY['created_at', 'observed_at', 'valid_from', 'valid_until', 'retracted_at'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'number'
                        OR (v_item ->> v_key)::numeric < 0
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence timestamp is invalid';
                    END IF;
                END LOOP;
                FOREACH v_key IN ARRAY ARRAY['supersession_reason', 'retraction_reason'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'string'
                        OR (v_item ->> v_key) !~ '^[a-z][a-z0-9_]{0,127}$'
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                ) THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence source_id is invalid';
                END IF;

                FOREACH v_key IN ARRAY ARRAY['created_at', 'observed_at', 'valid_from', 'valid_until', 'retracted_at'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'number'
                        OR (v_item ->> v_key)::numeric < 0
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence timestamp is invalid';
                    END IF;
                END LOOP;
                FOREACH v_key IN ARRAY ARRAY['supersession_reason', 'retraction_reason'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'string'
                        OR (v_item ->> v_key) !~ '^[a-z][a-z0-9_]{0,127}$'
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                ) THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence source_id is invalid';
                END IF;

                FOREACH v_key IN ARRAY ARRAY['created_at', 'observed_at', 'valid_from', 'valid_until', 'retracted_at'] LOOP
                    IF v_item ? v_key AND v_item -> v_key <> 'null'::jsonb AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'number'
                        OR (v_key <> 'created_at' AND (v_item ->> v_key)::numeric < 0)
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence timestamp is invalid';
                    END IF;
                END LOOP;
                FOREACH v_key IN ARRAY ARRAY['supersession_reason', 'retraction_reason'] LOOP
                    IF v_item ? v_key AND v_item -> v_key <> 'null'::jsonb AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'string'
                        OR (v_item ->> v_key) !~ '^[a-z][a-z0-9_]{0,127}
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                ) THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence source_id is invalid';
                END IF;

                FOREACH v_key IN ARRAY ARRAY['created_at', 'observed_at', 'valid_from', 'valid_until', 'retracted_at'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'number'
                        OR (v_item ->> v_key)::numeric < 0
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence timestamp is invalid';
                    END IF;
                END LOOP;
                FOREACH v_key IN ARRAY ARRAY['supersession_reason', 'retraction_reason'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'string'
                        OR (v_item ->> v_key) !~ '^[a-z][a-z0-9_]{0,127}$'
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                ) THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence source_id is invalid';
                END IF;

                FOREACH v_key IN ARRAY ARRAY['created_at', 'observed_at', 'valid_from', 'valid_until', 'retracted_at'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'number'
                        OR (v_item ->> v_key)::numeric < 0
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence timestamp is invalid';
                    END IF;
                END LOOP;
                FOREACH v_key IN ARRAY ARRAY['supersession_reason', 'retraction_reason'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'string'
                        OR (v_item ->> v_key) !~ '^[a-z][a-z0-9_]{0,127}$'
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                ) THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence source_id is invalid';
                END IF;

                FOREACH v_key IN ARRAY ARRAY['created_at', 'observed_at', 'valid_from', 'valid_until', 'retracted_at'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'number'
                        OR (v_item ->> v_key)::numeric < 0
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence timestamp is invalid';
                    END IF;
                END LOOP;
                FOREACH v_key IN ARRAY ARRAY['supersession_reason', 'retraction_reason'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'string'
                        OR (v_item ->> v_key) !~ '^[a-z][a-z0-9_]{0,127}$'
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                ) THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence source_id is invalid';
                END IF;

                FOREACH v_key IN ARRAY ARRAY['created_at', 'observed_at', 'valid_from', 'valid_until', 'retracted_at'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'number'
                        OR (v_item ->> v_key)::numeric < 0
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence timestamp is invalid';
                    END IF;
                END LOOP;
                FOREACH v_key IN ARRAY ARRAY['supersession_reason', 'retraction_reason'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'string'
                        OR (v_item ->> v_key) !~ '^[a-z][a-z0-9_]{0,127}$'
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                ) THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence source_id is invalid';
                END IF;

                FOREACH v_key IN ARRAY ARRAY['created_at', 'observed_at', 'valid_from', 'valid_until', 'retracted_at'] LOOP
                    IF v_item ? v_key AND v_item -> v_key <> 'null'::jsonb AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'number'
                        OR (v_key <> 'created_at' AND (v_item ->> v_key)::numeric < 0)
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence timestamp is invalid';
                    END IF;
                END LOOP;
                FOREACH v_key IN ARRAY ARRAY['supersession_reason', 'retraction_reason'] LOOP
                    IF v_item ? v_key AND v_item -> v_key <> 'null'::jsonb AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'string'
                        OR (v_item ->> v_key) !~ '^[a-z][a-z0-9_]{0,127}
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                ) THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence source_id is invalid';
                END IF;

                FOREACH v_key IN ARRAY ARRAY['created_at', 'observed_at', 'valid_from', 'valid_until', 'retracted_at'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'number'
                        OR (v_item ->> v_key)::numeric < 0
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence timestamp is invalid';
                    END IF;
                END LOOP;
                FOREACH v_key IN ARRAY ARRAY['supersession_reason', 'retraction_reason'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'string'
                        OR (v_item ->> v_key) !~ '^[a-z][a-z0-9_]{0,127}$'
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )

                ) THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence source_id is invalid';
                END IF;

                FOREACH v_key IN ARRAY ARRAY['created_at', 'observed_at', 'valid_from', 'valid_until', 'retracted_at'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'number'
                        OR (v_item ->> v_key)::numeric < 0
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence timestamp is invalid';
                    END IF;
                END LOOP;
                FOREACH v_key IN ARRAY ARRAY['supersession_reason', 'retraction_reason'] LOOP
                    IF v_item ? v_key AND (
                        pg_catalog.jsonb_typeof(v_item -> v_key) IS DISTINCT FROM 'string'
                        OR (v_item ->> v_key) !~ '^[a-z][a-z0-9_]{0,127}$'
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '22023',
                            MESSAGE = 'memory evidence reason is invalid';
                    END IF;
                END LOOP;

                -- SECURITY DEFINER bypasses RLS; every lookup is explicitly
                -- constrained to NEW.tenant_id and the signed context above.
                SELECT m.subject_ref, m.supersedes, m.superseded_by
                INTO v_memory
                FROM public.memories AS m
                WHERE m.tenant_id::text = NEW.tenant_id::text
                  AND m.id::text = v_memory_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence must reference a live memory in the same tenant';
                END IF;
                IF v_item ? 'subject_ref'
                   AND (v_item ->> 'subject_ref') IS DISTINCT FROM v_memory.subject_ref::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence subject_ref does not match the stored memory';
                END IF;
                IF v_item ? 'supersedes'
                   AND (v_item ->> 'supersedes') IS DISTINCT FROM v_memory.supersedes::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence supersedes does not match the stored memory';
                END IF;
                IF v_item ? 'superseded_by'
                   AND (v_item ->> 'superseded_by') IS DISTINCT FROM v_memory.superseded_by::text THEN
                    RAISE EXCEPTION USING ERRCODE = '22023',
                        MESSAGE = 'memory evidence superseded_by does not match the stored memory';
                END IF;
            END LOOP;
            RETURN NEW;
        END;
        $synapse_trace_metadata_guard$;
    """
    runtime_literal = "'" + runtime.replace("'", "''") + "'"
    cur.execute(function_sql.replace("@RUNTIME_LITERAL@", runtime_literal))
    cur.execute(
        "ALTER FUNCTION public.synapse_validate_agent_run_event_metadata() OWNER TO " + admin_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM PUBLIC"
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_validate_agent_run_event_metadata() FROM " + runtime_ident
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_agent_run_event_metadata_guard ON public.agent_run_events"
    )
    cur.execute(
        "CREATE TRIGGER trg_agent_run_event_metadata_guard "
        "BEFORE INSERT OR UPDATE OF metadata_json ON public.agent_run_events "
        "FOR EACH ROW EXECUTE FUNCTION public.synapse_validate_agent_run_event_metadata()"
    )

    cur.execute(
        "COMMENT ON FUNCTION public.synapse_validate_agent_run_event_metadata() IS "
        + "'" + ("v24 runtime role: " + runtime).replace("'", "''") + "'"
    )
    cur.execute(
        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_trigger t "
        "WHERE t.tgrelid = 'public.agent_run_events'::pg_catalog.regclass "
        "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal)"
        " FROM pg_catalog.pg_proc p WHERE p.oid = "
        "pg_catalog.to_regprocedure('public.synapse_validate_agent_run_event_metadata()')",
        (runtime,),
    )
    verified = cur.fetchone()
    if (
        not verified or not bool(verified[0]) or verified[1] != admin
        or list(verified[2] or []) != ["search_path=pg_catalog"]
        or bool(verified[3]) or bool(verified[4]) or not bool(verified[5])
    ):
        raise RuntimeError(
            "v24 trace metadata guard failed ownership, fixed search_path, execute privilege, or trigger verification"
        )
