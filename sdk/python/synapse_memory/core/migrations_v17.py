"""Schema v17: database-enforced subject-attribution deletion guard."""

import os
import re
from typing import Any


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def m17_subject_attribution_delete_guard_sqlite(cur: Any) -> None:
    """SQLite retains its transaction-level storage guards; no RLS trigger needed."""
    return


def m17_subject_attribution_delete_guard_postgres(
    cur: Any, expected_admin_role: str | None = None
) -> None:
    """Require a transaction-bound HMAC capability before attributed-row deletion."""
    cur.execute("SELECT session_user, current_user")
    identity = cur.fetchone()
    session_role, migration_role = identity if identity else (None, None)
    expected_admin = (
        expected_admin_role
        or os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")
    ).strip()
    if (
        not isinstance(expected_admin, str)
        or not _IDENT_RE.fullmatch(expected_admin)
        or migration_role != expected_admin
        or session_role != expected_admin
    ):
        raise RuntimeError("v17 subject-attribution guard requires the direct configured migration role")
    cur.execute(
        "SELECT n.nspname FROM pg_extension e "
        "JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = 'pgcrypto'"
    )
    extension_row = cur.fetchone()
    extension_schema = extension_row[0] if extension_row else None
    if not isinstance(extension_schema, str) or not _IDENT_RE.fullmatch(extension_schema):
        raise RuntimeError("PostgreSQL pgcrypto extension is required for subject-attribution deletion guard")
    crypto_schema = '"' + extension_schema.replace('"', '""') + '"'
    cur.execute(
        "SELECT has_schema_privilege(current_user, %s, 'USAGE'), "
        "has_function_privilege(current_user, %s, 'EXECUTE')",
        (extension_schema, extension_schema + ".hmac(bytea,bytea,text)"),
    )
    crypto_privileges = cur.fetchone()
    if (
        not crypto_privileges
        or not bool(crypto_privileges[0])
        or not bool(crypto_privileges[1])
    ):
        raise RuntimeError("migration role must be able to execute pgcrypto.hmac")

    cur.execute(
        "SELECT n.nspowner = r.oid FROM pg_namespace n "
        "JOIN pg_roles r ON r.rolname = %s WHERE n.nspname = 'synapse_private'",
        (expected_admin,),
    )
    private_owner = cur.fetchone()
    if not private_owner or not bool(private_owner[0]):
        raise RuntimeError("synapse_private must be owned by the configured migration role")
    cur.execute(
        "SELECT hmac_key FROM synapse_private.tenant_context_keys WHERE singleton = TRUE"
    )
    key_row = cur.fetchone()
    if not key_row or len(bytes(key_row[0])) != 32:
        raise RuntimeError("private tenant-context HMAC key is missing or invalid")

    # This function is intentionally the trigger's only authorization source.
    # A caller may set the GUCs, but cannot forge the HMAC without the private key.
    function_sql = f"""
        CREATE OR REPLACE FUNCTION public.synapse_guard_subject_memory_attribution()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_subject_delete_guard$
        DECLARE
            v_tenant text;
            v_refs_text text;
            v_signature text;
            v_refs text[];
            v_sorted_refs text[];
            v_key bytea;
            v_xid text;
            v_message text;
            v_expected bytea;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF NEW.subject_ref IS DISTINCT FROM OLD.subject_ref
                   OR NEW.tombstone_ref IS DISTINCT FROM OLD.tombstone_ref THEN
                    RAISE EXCEPTION USING
                        ERRCODE = '42501',
                        MESSAGE = 'subject attribution is immutable';
                END IF;
                RETURN NEW;
            END IF;

            IF TG_OP = 'INSERT' THEN
                IF (NEW.subject_ref IS NULL) <> (NEW.tombstone_ref IS NULL)
                   OR (NEW.subject_ref IS NOT NULL
                       AND NEW.subject_ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}            v_refs_text := pg_catalog.current_setting('app.subject_erasure_subject_refs', true);
            v_signature := pg_catalog.current_setting('app.subject_erasure_signature', true);
            v_xid := pg_catalog.pg_current_xact_id_if_assigned()::text;

            IF v_tenant IS NULL OR v_tenant !~ '^[A-Za-z0-9_.-]{{1,128}}$'
               OR v_refs_text IS NULL OR v_refs_text = ''
               OR v_signature IS NULL OR v_signature !~ '^[a-f0-9]{{64}}$'
               OR v_xid IS NULL THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            v_refs := pg_catalog.string_to_array(v_refs_text, pg_catalog.chr(10));
            IF v_refs IS NULL OR pg_catalog.cardinality(v_refs) = 0
               OR EXISTS (
                    SELECT 1 FROM pg_catalog.unnest(v_refs) AS refs(ref)
                    WHERE ref IS NULL OR ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               ) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            SELECT pg_catalog.array_agg(ref ORDER BY ref COLLATE "C")
            INTO v_sorted_refs
            FROM (
                SELECT DISTINCT ref COLLATE "C" AS ref
                FROM pg_catalog.unnest(v_refs) AS refs(ref)
            ) AS refs;
            IF pg_catalog.cardinality(v_sorted_refs) <> pg_catalog.cardinality(v_refs)
               OR pg_catalog.array_to_string(v_sorted_refs, pg_catalog.chr(10)) <> v_refs_text THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a canonical erasure capability';
            END IF;

            SELECT hmac_key INTO v_key
            FROM synapse_private.tenant_context_keys
            WHERE singleton = TRUE;
            IF v_key IS NULL OR pg_catalog.octet_length(v_key) <> 32 THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion authorization is unavailable';
            END IF;

            v_message :=
                pg_catalog.octet_length(pg_catalog.convert_to(
                    'synapse-memory-subject-erasure-delete-v1', 'UTF8'
                ))::text || ':' || 'synapse-memory-subject-erasure-delete-v1'
                || pg_catalog.octet_length(pg_catalog.convert_to(
                    pg_catalog.current_database(), 'UTF8'
                ))::text || ':' || pg_catalog.current_database()::text
                || pg_catalog.octet_length(pg_catalog.convert_to(
                    session_user, 'UTF8'
                ))::text || ':' || session_user::text
                || pg_catalog.octet_length(pg_catalog.convert_to(
                    pg_catalog.pg_backend_pid()::text, 'UTF8'
                ))::text || ':' || pg_catalog.pg_backend_pid()::text
                || pg_catalog.octet_length(pg_catalog.convert_to(v_xid, 'UTF8'))::text
                || ':' || v_xid
                || pg_catalog.octet_length(pg_catalog.convert_to(v_tenant, 'UTF8'))::text
                || ':' || v_tenant
                || pg_catalog.octet_length(pg_catalog.convert_to(v_refs_text, 'UTF8'))::text
                || ':' || v_refs_text;
            EXECUTE 'SELECT {crypto_schema}.hmac(pg_catalog.convert_to($1, ''UTF8''), $2, ''sha256'')'
                INTO v_expected USING v_message, v_key;

            IF pg_catalog.encode(v_expected, 'hex') <> v_signature
               OR OLD.tenant_id::text COLLATE "C" <> v_tenant COLLATE "C"
               OR NOT (OLD.subject_ref::text COLLATE "C" = ANY(v_sorted_refs)) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            RETURN OLD;
        END;
        $synapse_subject_delete_guard$;
    """
    cur.execute(function_sql)
    role_ident = '"' + expected_admin.replace('"', '""') + '"'
    cur.execute(
        "ALTER FUNCTION public.synapse_guard_subject_memory_attribution() OWNER TO " + role_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_guard_subject_memory_attribution() FROM PUBLIC"
    )

    cur.execute(
        "DROP TRIGGER IF EXISTS trg_synapse_subject_memory_attribution_guard ON public.memories"
    )
    cur.execute(
        """
        CREATE TRIGGER trg_synapse_subject_memory_attribution_guard
        BEFORE INSERT OR UPDATE OF subject_ref, tombstone_ref OR DELETE
        ON public.memories
        FOR EACH ROW
        EXECUTE FUNCTION public.synapse_guard_subject_memory_attribution()
        """
    )
    cur.execute(
        "ALTER TABLE public.memories ENABLE ALWAYS TRIGGER trg_synapse_subject_memory_attribution_guard"
    )

    cur.execute(
        "SELECT t.tgenabled, t.tgtype, p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
        "FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_proc p ON p.oid = t.tgfoid "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' "
        "AND t.tgname = 'trg_synapse_subject_memory_attribution_guard' "
        "AND NOT t.tgisinternal"
    )
    result = cur.fetchone()
    if (
        not result
        or result[0] != "A"
        or int(result[1]) != 31
        or not bool(result[2])
        or result[3] != expected_admin
        or "search_path=pg_catalog" not in str(result[4])
        or bool(result[5])
    ):
        raise RuntimeError("v17 subject-attribution trigger security invariant failed")
)
                   OR (NEW.tombstone_ref IS NOT NULL
                       AND NEW.tombstone_ref !~ '^t1:[a-f0-9]{{64}}            v_refs_text := pg_catalog.current_setting('app.subject_erasure_subject_refs', true);
            v_signature := pg_catalog.current_setting('app.subject_erasure_signature', true);
            v_xid := pg_catalog.pg_current_xact_id_if_assigned()::text;

            IF v_tenant IS NULL OR v_tenant !~ '^[A-Za-z0-9_.-]{{1,128}}$'
               OR v_refs_text IS NULL OR v_refs_text = ''
               OR v_signature IS NULL OR v_signature !~ '^[a-f0-9]{{64}}$'
               OR v_xid IS NULL THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            v_refs := pg_catalog.string_to_array(v_refs_text, pg_catalog.chr(10));
            IF v_refs IS NULL OR pg_catalog.cardinality(v_refs) = 0
               OR EXISTS (
                    SELECT 1 FROM pg_catalog.unnest(v_refs) AS refs(ref)
                    WHERE ref IS NULL OR ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               ) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            SELECT pg_catalog.array_agg(ref ORDER BY ref COLLATE "C")
            INTO v_sorted_refs
            FROM (
                SELECT DISTINCT ref COLLATE "C" AS ref
                FROM pg_catalog.unnest(v_refs) AS refs(ref)
            ) AS refs;
            IF pg_catalog.cardinality(v_sorted_refs) <> pg_catalog.cardinality(v_refs)
               OR pg_catalog.array_to_string(v_sorted_refs, pg_catalog.chr(10)) <> v_refs_text THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a canonical erasure capability';
            END IF;

            SELECT hmac_key INTO v_key
            FROM synapse_private.tenant_context_keys
            WHERE singleton = TRUE;
            IF v_key IS NULL OR pg_catalog.octet_length(v_key) <> 32 THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion authorization is unavailable';
            END IF;

            v_message :=
                'synapse-memory-subject-erasure-delete-v1' || pg_catalog.chr(10)
                || pg_catalog.current_database() || pg_catalog.chr(10)
                || session_user || pg_catalog.chr(10)
                || pg_catalog.pg_backend_pid()::text || pg_catalog.chr(10)
                || v_xid || pg_catalog.chr(10)
                || v_tenant || pg_catalog.chr(10)
                || v_refs_text;
            EXECUTE 'SELECT {crypto_schema}.hmac(pg_catalog.convert_to($1, ''UTF8''), $2, ''sha256'')'
                INTO v_expected USING v_message, v_key;

            IF pg_catalog.encode(v_expected, 'hex') <> v_signature
               OR OLD.tenant_id::text COLLATE "C" <> v_tenant COLLATE "C"
               OR NOT (OLD.subject_ref::text COLLATE "C" = ANY(v_sorted_refs)) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            RETURN OLD;
        END;
        $synapse_subject_delete_guard$;
    """
    cur.execute(function_sql)
    role_ident = '"' + expected_admin.replace('"', '""') + '"'
    cur.execute(
        "ALTER FUNCTION public.synapse_guard_subject_memory_attribution() OWNER TO " + role_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_guard_subject_memory_attribution() FROM PUBLIC"
    )

    cur.execute(
        "DROP TRIGGER IF EXISTS trg_synapse_subject_memory_attribution_guard ON public.memories"
    )
    cur.execute(
        """
        CREATE TRIGGER trg_synapse_subject_memory_attribution_guard
        BEFORE UPDATE OF subject_ref, tombstone_ref OR DELETE
        ON public.memories
        FOR EACH ROW
        EXECUTE FUNCTION public.synapse_guard_subject_memory_attribution()
        """
    )
    cur.execute(
        "ALTER TABLE public.memories ENABLE ALWAYS TRIGGER trg_synapse_subject_memory_attribution_guard"
    )

    cur.execute(
        "SELECT t.tgenabled, t.tgtype, p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
        "FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_proc p ON p.oid = t.tgfoid "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' "
        "AND t.tgname = 'trg_synapse_subject_memory_attribution_guard' "
        "AND NOT t.tgisinternal"
    )
    result = cur.fetchone()
    if (
        not result
        or result[0] != "A"
        or int(result[1]) != 27
        or not bool(result[2])
        or result[3] != expected_admin
        or "search_path=pg_catalog" not in str(result[4])
        or bool(result[5])
    ):
        raise RuntimeError("v17 subject-attribution trigger security invariant failed")
) THEN
                    RAISE EXCEPTION USING
                        ERRCODE = '42501',
                        MESSAGE = 'memory subject attribution is invalid';
                END IF;
                RETURN NEW;
            END IF;

            IF OLD.subject_ref IS NULL AND OLD.tombstone_ref IS NULL THEN
                RETURN OLD;
            END IF;
            IF OLD.subject_ref IS NULL OR OLD.tombstone_ref IS NULL
               OR OLD.subject_ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}            v_refs_text := pg_catalog.current_setting('app.subject_erasure_subject_refs', true);
            v_signature := pg_catalog.current_setting('app.subject_erasure_signature', true);
            v_xid := pg_catalog.pg_current_xact_id_if_assigned()::text;

            IF v_tenant IS NULL OR v_tenant !~ '^[A-Za-z0-9_.-]{{1,128}}$'
               OR v_refs_text IS NULL OR v_refs_text = ''
               OR v_signature IS NULL OR v_signature !~ '^[a-f0-9]{{64}}$'
               OR v_xid IS NULL THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            v_refs := pg_catalog.string_to_array(v_refs_text, pg_catalog.chr(10));
            IF v_refs IS NULL OR pg_catalog.cardinality(v_refs) = 0
               OR EXISTS (
                    SELECT 1 FROM pg_catalog.unnest(v_refs) AS refs(ref)
                    WHERE ref IS NULL OR ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               ) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            SELECT pg_catalog.array_agg(ref ORDER BY ref COLLATE "C")
            INTO v_sorted_refs
            FROM (
                SELECT DISTINCT ref COLLATE "C" AS ref
                FROM pg_catalog.unnest(v_refs) AS refs(ref)
            ) AS refs;
            IF pg_catalog.cardinality(v_sorted_refs) <> pg_catalog.cardinality(v_refs)
               OR pg_catalog.array_to_string(v_sorted_refs, pg_catalog.chr(10)) <> v_refs_text THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a canonical erasure capability';
            END IF;

            SELECT hmac_key INTO v_key
            FROM synapse_private.tenant_context_keys
            WHERE singleton = TRUE;
            IF v_key IS NULL OR pg_catalog.octet_length(v_key) <> 32 THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion authorization is unavailable';
            END IF;

            v_message :=
                'synapse-memory-subject-erasure-delete-v1' || pg_catalog.chr(10)
                || pg_catalog.current_database() || pg_catalog.chr(10)
                || session_user || pg_catalog.chr(10)
                || pg_catalog.pg_backend_pid()::text || pg_catalog.chr(10)
                || v_xid || pg_catalog.chr(10)
                || v_tenant || pg_catalog.chr(10)
                || v_refs_text;
            EXECUTE 'SELECT {crypto_schema}.hmac(pg_catalog.convert_to($1, ''UTF8''), $2, ''sha256'')'
                INTO v_expected USING v_message, v_key;

            IF pg_catalog.encode(v_expected, 'hex') <> v_signature
               OR OLD.tenant_id::text COLLATE "C" <> v_tenant COLLATE "C"
               OR NOT (OLD.subject_ref::text COLLATE "C" = ANY(v_sorted_refs)) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            RETURN OLD;
        END;
        $synapse_subject_delete_guard$;
    """
    cur.execute(function_sql)
    role_ident = '"' + expected_admin.replace('"', '""') + '"'
    cur.execute(
        "ALTER FUNCTION public.synapse_guard_subject_memory_attribution() OWNER TO " + role_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_guard_subject_memory_attribution() FROM PUBLIC"
    )

    cur.execute(
        "DROP TRIGGER IF EXISTS trg_synapse_subject_memory_attribution_guard ON public.memories"
    )
    cur.execute(
        """
        CREATE TRIGGER trg_synapse_subject_memory_attribution_guard
        BEFORE UPDATE OF subject_ref, tombstone_ref OR DELETE
        ON public.memories
        FOR EACH ROW
        EXECUTE FUNCTION public.synapse_guard_subject_memory_attribution()
        """
    )
    cur.execute(
        "ALTER TABLE public.memories ENABLE ALWAYS TRIGGER trg_synapse_subject_memory_attribution_guard"
    )

    cur.execute(
        "SELECT t.tgenabled, t.tgtype, p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
        "FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_proc p ON p.oid = t.tgfoid "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' "
        "AND t.tgname = 'trg_synapse_subject_memory_attribution_guard' "
        "AND NOT t.tgisinternal"
    )
    result = cur.fetchone()
    if (
        not result
        or result[0] != "A"
        or int(result[1]) != 27
        or not bool(result[2])
        or result[3] != expected_admin
        or "search_path=pg_catalog" not in str(result[4])
        or bool(result[5])
    ):
        raise RuntimeError("v17 subject-attribution trigger security invariant failed")

               OR OLD.tombstone_ref !~ '^t1:[a-f0-9]{{64}}            v_refs_text := pg_catalog.current_setting('app.subject_erasure_subject_refs', true);
            v_signature := pg_catalog.current_setting('app.subject_erasure_signature', true);
            v_xid := pg_catalog.pg_current_xact_id_if_assigned()::text;

            IF v_tenant IS NULL OR v_tenant !~ '^[A-Za-z0-9_.-]{{1,128}}$'
               OR v_refs_text IS NULL OR v_refs_text = ''
               OR v_signature IS NULL OR v_signature !~ '^[a-f0-9]{{64}}$'
               OR v_xid IS NULL THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            v_refs := pg_catalog.string_to_array(v_refs_text, pg_catalog.chr(10));
            IF v_refs IS NULL OR pg_catalog.cardinality(v_refs) = 0
               OR EXISTS (
                    SELECT 1 FROM pg_catalog.unnest(v_refs) AS refs(ref)
                    WHERE ref IS NULL OR ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               ) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            SELECT pg_catalog.array_agg(ref ORDER BY ref COLLATE "C")
            INTO v_sorted_refs
            FROM (
                SELECT DISTINCT ref COLLATE "C" AS ref
                FROM pg_catalog.unnest(v_refs) AS refs(ref)
            ) AS refs;
            IF pg_catalog.cardinality(v_sorted_refs) <> pg_catalog.cardinality(v_refs)
               OR pg_catalog.array_to_string(v_sorted_refs, pg_catalog.chr(10)) <> v_refs_text THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a canonical erasure capability';
            END IF;

            SELECT hmac_key INTO v_key
            FROM synapse_private.tenant_context_keys
            WHERE singleton = TRUE;
            IF v_key IS NULL OR pg_catalog.octet_length(v_key) <> 32 THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion authorization is unavailable';
            END IF;

            v_message :=
                'synapse-memory-subject-erasure-delete-v1' || pg_catalog.chr(10)
                || pg_catalog.current_database() || pg_catalog.chr(10)
                || session_user || pg_catalog.chr(10)
                || pg_catalog.pg_backend_pid()::text || pg_catalog.chr(10)
                || v_xid || pg_catalog.chr(10)
                || v_tenant || pg_catalog.chr(10)
                || v_refs_text;
            EXECUTE 'SELECT {crypto_schema}.hmac(pg_catalog.convert_to($1, ''UTF8''), $2, ''sha256'')'
                INTO v_expected USING v_message, v_key;

            IF pg_catalog.encode(v_expected, 'hex') <> v_signature
               OR OLD.tenant_id::text COLLATE "C" <> v_tenant COLLATE "C"
               OR NOT (OLD.subject_ref::text COLLATE "C" = ANY(v_sorted_refs)) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            RETURN OLD;
        END;
        $synapse_subject_delete_guard$;
    """
    cur.execute(function_sql)
    role_ident = '"' + expected_admin.replace('"', '""') + '"'
    cur.execute(
        "ALTER FUNCTION public.synapse_guard_subject_memory_attribution() OWNER TO " + role_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_guard_subject_memory_attribution() FROM PUBLIC"
    )

    cur.execute(
        "DROP TRIGGER IF EXISTS trg_synapse_subject_memory_attribution_guard ON public.memories"
    )
    cur.execute(
        """
        CREATE TRIGGER trg_synapse_subject_memory_attribution_guard
        BEFORE UPDATE OF subject_ref, tombstone_ref OR DELETE
        ON public.memories
        FOR EACH ROW
        EXECUTE FUNCTION public.synapse_guard_subject_memory_attribution()
        """
    )
    cur.execute(
        "ALTER TABLE public.memories ENABLE ALWAYS TRIGGER trg_synapse_subject_memory_attribution_guard"
    )

    cur.execute(
        "SELECT t.tgenabled, t.tgtype, p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
        "FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_proc p ON p.oid = t.tgfoid "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' "
        "AND t.tgname = 'trg_synapse_subject_memory_attribution_guard' "
        "AND NOT t.tgisinternal"
    )
    result = cur.fetchone()
    if (
        not result
        or result[0] != "A"
        or int(result[1]) != 27
        or not bool(result[2])
        or result[3] != expected_admin
        or "search_path=pg_catalog" not in str(result[4])
        or bool(result[5])
    ):
        raise RuntimeError("v17 subject-attribution trigger security invariant failed")
 THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'invalid subject attribution cannot be deleted';
            END IF;

            v_tenant := pg_catalog.current_setting('app.subject_erasure_tenant', true);
            v_refs_text := pg_catalog.current_setting('app.subject_erasure_subject_refs', true);
            v_signature := pg_catalog.current_setting('app.subject_erasure_signature', true);
            v_xid := pg_catalog.pg_current_xact_id_if_assigned()::text;

            IF v_tenant IS NULL OR v_tenant !~ '^[A-Za-z0-9_.-]{{1,128}}$'
               OR v_refs_text IS NULL OR v_refs_text = ''
               OR v_signature IS NULL OR v_signature !~ '^[a-f0-9]{{64}}$'
               OR v_xid IS NULL THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            v_refs := pg_catalog.string_to_array(v_refs_text, pg_catalog.chr(10));
            IF v_refs IS NULL OR pg_catalog.cardinality(v_refs) = 0
               OR EXISTS (
                    SELECT 1 FROM pg_catalog.unnest(v_refs) AS refs(ref)
                    WHERE ref IS NULL OR ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               ) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            SELECT pg_catalog.array_agg(ref ORDER BY ref COLLATE "C")
            INTO v_sorted_refs
            FROM (
                SELECT DISTINCT ref COLLATE "C" AS ref
                FROM pg_catalog.unnest(v_refs) AS refs(ref)
            ) AS refs;
            IF pg_catalog.cardinality(v_sorted_refs) <> pg_catalog.cardinality(v_refs)
               OR pg_catalog.array_to_string(v_sorted_refs, pg_catalog.chr(10)) <> v_refs_text THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a canonical erasure capability';
            END IF;

            SELECT hmac_key INTO v_key
            FROM synapse_private.tenant_context_keys
            WHERE singleton = TRUE;
            IF v_key IS NULL OR pg_catalog.octet_length(v_key) <> 32 THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion authorization is unavailable';
            END IF;

            v_message :=
                'synapse-memory-subject-erasure-delete-v1' || pg_catalog.chr(10)
                || pg_catalog.current_database() || pg_catalog.chr(10)
                || session_user || pg_catalog.chr(10)
                || pg_catalog.pg_backend_pid()::text || pg_catalog.chr(10)
                || v_xid || pg_catalog.chr(10)
                || v_tenant || pg_catalog.chr(10)
                || v_refs_text;
            EXECUTE 'SELECT {crypto_schema}.hmac(pg_catalog.convert_to($1, ''UTF8''), $2, ''sha256'')'
                INTO v_expected USING v_message, v_key;

            IF pg_catalog.encode(v_expected, 'hex') <> v_signature
               OR OLD.tenant_id::text COLLATE "C" <> v_tenant COLLATE "C"
               OR NOT (OLD.subject_ref::text COLLATE "C" = ANY(v_sorted_refs)) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            RETURN OLD;
        END;
        $synapse_subject_delete_guard$;
    """
    cur.execute(function_sql)
    role_ident = '"' + expected_admin.replace('"', '""') + '"'
    cur.execute(
        "ALTER FUNCTION public.synapse_guard_subject_memory_attribution() OWNER TO " + role_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_guard_subject_memory_attribution() FROM PUBLIC"
    )

    cur.execute(
        "DROP TRIGGER IF EXISTS trg_synapse_subject_memory_attribution_guard ON public.memories"
    )
    cur.execute(
        """
        CREATE TRIGGER trg_synapse_subject_memory_attribution_guard
        BEFORE UPDATE OF subject_ref, tombstone_ref OR DELETE
        ON public.memories
        FOR EACH ROW
        EXECUTE FUNCTION public.synapse_guard_subject_memory_attribution()
        """
    )
    cur.execute(
        "ALTER TABLE public.memories ENABLE ALWAYS TRIGGER trg_synapse_subject_memory_attribution_guard"
    )

    cur.execute(
        "SELECT t.tgenabled, t.tgtype, p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
        "FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_proc p ON p.oid = t.tgfoid "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' "
        "AND t.tgname = 'trg_synapse_subject_memory_attribution_guard' "
        "AND NOT t.tgisinternal"
    )
    result = cur.fetchone()
    if (
        not result
        or result[0] != "A"
        or int(result[1]) != 27
        or not bool(result[2])
        or result[3] != expected_admin
        or "search_path=pg_catalog" not in str(result[4])
        or bool(result[5])
    ):
        raise RuntimeError("v17 subject-attribution trigger security invariant failed")
