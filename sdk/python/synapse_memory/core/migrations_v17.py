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
    """Install a transaction-bound HMAC guard for subject-attributed memory rows."""
    expected_admin = expected_admin_role
    if expected_admin is None:
        expected_admin = os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")
    if not isinstance(expected_admin, str):
        raise RuntimeError("configured PostgreSQL migration role is invalid")
    expected_admin = expected_admin.strip()
    if not _IDENT_RE.fullmatch(expected_admin):
        raise RuntimeError("configured PostgreSQL migration role is invalid")

    cur.execute("SELECT session_user, current_user")
    identity = cur.fetchone()
    session_role, migration_role = identity if identity else (None, None)
    if session_role != expected_admin or migration_role != expected_admin:
        raise RuntimeError("v17 requires the direct configured migration role")

    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' AND c.relkind = 'r')"
    )
    if not cur.fetchone()[0]:
        raise RuntimeError("public.memories must exist before migration v17")
    cur.execute(
        "SELECT a.attname FROM pg_catalog.pg_attribute a "
        "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' "
        "AND a.attnum > 0 AND NOT a.attisdropped"
    )
    columns = {row[0] for row in cur.fetchall()}
    if not {"tenant_id", "subject_ref", "tombstone_ref"}.issubset(columns):
        raise RuntimeError("public.memories lacks required subject-erasure columns")

    cur.execute(
        "SELECT n.nspname FROM pg_catalog.pg_extension e "
        "JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace "
        "WHERE e.extname = 'pgcrypto'"
    )
    extension_row = cur.fetchone()
    extension_schema = extension_row[0] if extension_row else None
    if not isinstance(extension_schema, str) or not _IDENT_RE.fullmatch(extension_schema):
        raise RuntimeError("PostgreSQL pgcrypto extension is required for migration v17")
    crypto_schema = '"' + extension_schema.replace('"', '""') + '"'
    cur.execute(
        "SELECT pg_catalog.has_schema_privilege(current_user, %s, 'USAGE'), "
        "pg_catalog.has_function_privilege(current_user, %s, 'EXECUTE')",
        (extension_schema, crypto_schema + ".hmac(bytea,bytea,text)"),
    )
    crypto_privileges = cur.fetchone()
    if not crypto_privileges or not bool(crypto_privileges[0]) or not bool(crypto_privileges[1]):
        raise RuntimeError("migration role must be able to execute pgcrypto.hmac")

    cur.execute(
        "SELECT n.nspowner = r.oid FROM pg_catalog.pg_namespace n "
        "JOIN pg_catalog.pg_roles r ON r.rolname = %s "
        "WHERE n.nspname = 'synapse_private'",
        (expected_admin,),
    )
    private_owner = cur.fetchone()
    if not private_owner or not bool(private_owner[0]):
        raise RuntimeError("synapse_private must be owned by the configured migration role")
    cur.execute(
        "SELECT pg_catalog.pg_get_userbyid(c.relowner) FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'synapse_private' AND c.relname = 'tenant_context_keys' "
        "AND c.relkind = 'r'"
    )
    key_owner = cur.fetchone()
    if not key_owner or key_owner[0] != expected_admin:
        raise RuntimeError("private tenant-context key store must be migration-role owned")
    cur.execute(
        "SELECT hmac_key FROM synapse_private.tenant_context_keys WHERE singleton = TRUE"
    )
    key_row = cur.fetchone()
    if not key_row or key_row[0] is None or len(bytes(key_row[0])) != 32:
        raise RuntimeError("private tenant-context HMAC key is missing or invalid")

    function_sql = f"""
        CREATE OR REPLACE FUNCTION public.synapse_guard_subject_memory_attribution()
        RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_subject_delete_guard$
        DECLARE
            v_tenant text;
            v_refs_text text;
            v_signature text;
            v_insert_subject_ref text;
            v_insert_tombstone_ref text;
            v_lock_scope text;
            v_refs text[];
            v_sorted_refs text[];
            v_key bytea;
            v_xid text;
            v_message text;
            v_expected bytea;
            v_signature_bytes bytea;
            v_mismatch integer := 0;
            v_index integer;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF NEW.subject_ref IS DISTINCT FROM OLD.subject_ref
                   OR NEW.tombstone_ref IS DISTINCT FROM OLD.tombstone_ref THEN
                    RAISE EXCEPTION USING ERRCODE = '42501',
                        MESSAGE = 'subject attribution is immutable';
                END IF;
                RETURN NEW;
            ELSIF TG_OP = 'INSERT' THEN
                IF (NEW.subject_ref IS NULL) <> (NEW.tombstone_ref IS NULL)
                   OR (NEW.subject_ref IS NOT NULL
                       AND NEW.subject_ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}            ELSIF TG_OP <> 'DELETE' THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'unsupported subject-attribution operation';
            END IF;

            IF OLD.subject_ref IS NULL AND OLD.tombstone_ref IS NULL THEN
                RETURN OLD;
            END IF;
            IF OLD.subject_ref IS NULL OR OLD.tombstone_ref IS NULL
               OR OLD.subject_ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               OR OLD.tombstone_ref !~ '^t1:[a-f0-9]{{64}}$' THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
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
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            v_refs := pg_catalog.string_to_array(v_refs_text, pg_catalog.chr(10));
            IF v_refs IS NULL OR pg_catalog.cardinality(v_refs) = 0
               OR EXISTS (
                    SELECT 1 FROM pg_catalog.unnest(v_refs) AS refs(ref)
                    WHERE ref IS NULL OR ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               ) THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            SELECT pg_catalog.array_agg(ref ORDER BY ref COLLATE "C")
            INTO v_sorted_refs
            FROM (
                SELECT DISTINCT ref COLLATE "C" AS ref
                FROM pg_catalog.unnest(v_refs) AS refs(ref)
            ) AS canonical_refs;
            IF pg_catalog.cardinality(v_sorted_refs) <> pg_catalog.cardinality(v_refs)
               OR pg_catalog.array_to_string(v_sorted_refs, pg_catalog.chr(10)) <> v_refs_text THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a canonical erasure capability';
            END IF;

            SELECT hmac_key INTO v_key
            FROM synapse_private.tenant_context_keys WHERE singleton = TRUE;
            IF v_key IS NULL OR pg_catalog.octet_length(v_key) <> 32 THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion authorization is unavailable';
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
                || pg_catalog.octet_length(pg_catalog.convert_to(v_tenant, 'UTF8'))::text
                || ':' || v_tenant
                || pg_catalog.octet_length(pg_catalog.convert_to(v_refs_text, 'UTF8'))::text
                || ':' || v_refs_text;
            EXECUTE 'SELECT {crypto_schema}.hmac(pg_catalog.convert_to($1, ''UTF8''), $2, ''sha256'')'
                INTO v_expected USING v_message, v_key;

            v_signature_bytes := pg_catalog.decode(v_signature, 'hex');
            IF pg_catalog.octet_length(v_expected) <> 32
               OR pg_catalog.octet_length(v_signature_bytes) <> 32 THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            FOR v_index IN 0..31 LOOP
                v_mismatch := v_mismatch | (
                    pg_catalog.get_byte(v_signature_bytes, v_index)
                    # pg_catalog.get_byte(v_expected, v_index)
                );
            END LOOP;
            IF v_mismatch <> 0
               OR OLD.tenant_id::text COLLATE "C" <> v_tenant COLLATE "C"
               OR NOT (OLD.subject_ref::text COLLATE "C" = ANY(v_sorted_refs)) THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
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
        ON public.memories FOR EACH ROW
        EXECUTE FUNCTION public.synapse_guard_subject_memory_attribution()
        """
    )
    cur.execute(
        "ALTER TABLE public.memories ENABLE ALWAYS TRIGGER "
        "trg_synapse_subject_memory_attribution_guard"
    )

    cur.execute(
        "SELECT t.tgenabled, t.tgtype, p.prosecdef, "
        "pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "ARRAY(SELECT a.attname FROM pg_catalog.unnest(t.tgattr::smallint[]) AS attrs(attnum) "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid = t.tgrelid AND a.attnum = attrs.attnum "
        "ORDER BY a.attname), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "p.proname, p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype, "
        "pg_catalog.pg_get_function_identity_arguments(p.oid) "
        "FROM pg_catalog.pg_trigger t "
        "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' "
        "AND t.tgname = 'trg_synapse_subject_memory_attribution_guard' "
        "AND NOT t.tgisinternal"
    )
    result = cur.fetchone()
    if (
        not result or result[0] != "A" or int(result[1]) != 31
        or not bool(result[2]) or result[3] != expected_admin
        or "search_path=pg_catalog" not in str(result[4])
        or set(result[5] or ()) != {"subject_ref", "tombstone_ref"}
        or bool(result[6])
        or result[7] != "synapse_guard_subject_memory_attribution"
        or not bool(result[8])
        or result[9] != ""
    ):
        raise RuntimeError("v17 subject-attribution trigger security invariant failed")
)
                   OR (NEW.tombstone_ref IS NOT NULL
                       AND NEW.tombstone_ref !~ '^t1:[a-f0-9]{{64}}            ELSIF TG_OP <> 'DELETE' THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'unsupported subject-attribution operation';
            END IF;

            IF OLD.subject_ref IS NULL AND OLD.tombstone_ref IS NULL THEN
                RETURN OLD;
            END IF;
            IF OLD.subject_ref IS NULL OR OLD.tombstone_ref IS NULL
               OR OLD.subject_ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               OR OLD.tombstone_ref !~ '^t1:[a-f0-9]{{64}}$' THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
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
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            v_refs := pg_catalog.string_to_array(v_refs_text, pg_catalog.chr(10));
            IF v_refs IS NULL OR pg_catalog.cardinality(v_refs) = 0
               OR EXISTS (
                    SELECT 1 FROM pg_catalog.unnest(v_refs) AS refs(ref)
                    WHERE ref IS NULL OR ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               ) THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            SELECT pg_catalog.array_agg(ref ORDER BY ref COLLATE "C")
            INTO v_sorted_refs
            FROM (
                SELECT DISTINCT ref COLLATE "C" AS ref
                FROM pg_catalog.unnest(v_refs) AS refs(ref)
            ) AS canonical_refs;
            IF pg_catalog.cardinality(v_sorted_refs) <> pg_catalog.cardinality(v_refs)
               OR pg_catalog.array_to_string(v_sorted_refs, pg_catalog.chr(10)) <> v_refs_text THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a canonical erasure capability';
            END IF;

            SELECT hmac_key INTO v_key
            FROM synapse_private.tenant_context_keys WHERE singleton = TRUE;
            IF v_key IS NULL OR pg_catalog.octet_length(v_key) <> 32 THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion authorization is unavailable';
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
                || pg_catalog.octet_length(pg_catalog.convert_to(v_tenant, 'UTF8'))::text
                || ':' || v_tenant
                || pg_catalog.octet_length(pg_catalog.convert_to(v_refs_text, 'UTF8'))::text
                || ':' || v_refs_text;
            EXECUTE 'SELECT {crypto_schema}.hmac(pg_catalog.convert_to($1, ''UTF8''), $2, ''sha256'')'
                INTO v_expected USING v_message, v_key;

            v_signature_bytes := pg_catalog.decode(v_signature, 'hex');
            IF pg_catalog.octet_length(v_expected) <> 32
               OR pg_catalog.octet_length(v_signature_bytes) <> 32 THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            FOR v_index IN 0..31 LOOP
                v_mismatch := v_mismatch | (
                    pg_catalog.get_byte(v_signature_bytes, v_index)
                    # pg_catalog.get_byte(v_expected, v_index)
                );
            END LOOP;
            IF v_mismatch <> 0
               OR OLD.tenant_id::text COLLATE "C" <> v_tenant COLLATE "C"
               OR NOT (OLD.subject_ref::text COLLATE "C" = ANY(v_sorted_refs)) THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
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
        ON public.memories FOR EACH ROW
        EXECUTE FUNCTION public.synapse_guard_subject_memory_attribution()
        """
    )
    cur.execute(
        "ALTER TABLE public.memories ENABLE ALWAYS TRIGGER "
        "trg_synapse_subject_memory_attribution_guard"
    )

    cur.execute(
        "SELECT t.tgenabled, t.tgtype, p.prosecdef, "
        "pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "ARRAY(SELECT a.attname FROM pg_catalog.unnest(t.tgattr::smallint[]) AS attrs(attnum) "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid = t.tgrelid AND a.attnum = attrs.attnum "
        "ORDER BY a.attname), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "p.proname, p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype, "
        "pg_catalog.pg_get_function_identity_arguments(p.oid) "
        "FROM pg_catalog.pg_trigger t "
        "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' "
        "AND t.tgname = 'trg_synapse_subject_memory_attribution_guard' "
        "AND NOT t.tgisinternal"
    )
    result = cur.fetchone()
    if (
        not result or result[0] != "A" or int(result[1]) != 31
        or not bool(result[2]) or result[3] != expected_admin
        or "search_path=pg_catalog" not in str(result[4])
        or set(result[5] or ()) != {"subject_ref", "tombstone_ref"}
        or bool(result[6])
        or result[7] != "synapse_guard_subject_memory_attribution"
        or not bool(result[8])
        or result[9] != ""
    ):
        raise RuntimeError("v17 subject-attribution trigger security invariant failed")
) THEN
                    RAISE EXCEPTION USING ERRCODE = '42501',
                        MESSAGE = 'memory subject attribution is invalid';
                END IF;
                IF NEW.subject_ref IS NOT NULL THEN
                    v_tenant := pg_catalog.current_setting('app.subject_attribution_tenant', true);
                    v_insert_subject_ref := pg_catalog.current_setting('app.subject_attribution_subject_ref', true);
                    v_insert_tombstone_ref := pg_catalog.current_setting('app.subject_attribution_tombstone_ref', true);
                    v_signature := pg_catalog.current_setting('app.subject_attribution_signature', true);
                    v_xid := pg_catalog.pg_current_xact_id_if_assigned()::text;
                    IF v_tenant IS NULL OR v_tenant !~ '^[A-Za-z0-9_.-]{{1,128}}            ELSIF TG_OP <> 'DELETE' THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'unsupported subject-attribution operation';
            END IF;

            IF OLD.subject_ref IS NULL AND OLD.tombstone_ref IS NULL THEN
                RETURN OLD;
            END IF;
            IF OLD.subject_ref IS NULL OR OLD.tombstone_ref IS NULL
               OR OLD.subject_ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               OR OLD.tombstone_ref !~ '^t1:[a-f0-9]{{64}}$' THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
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
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            v_refs := pg_catalog.string_to_array(v_refs_text, pg_catalog.chr(10));
            IF v_refs IS NULL OR pg_catalog.cardinality(v_refs) = 0
               OR EXISTS (
                    SELECT 1 FROM pg_catalog.unnest(v_refs) AS refs(ref)
                    WHERE ref IS NULL OR ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               ) THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            SELECT pg_catalog.array_agg(ref ORDER BY ref COLLATE "C")
            INTO v_sorted_refs
            FROM (
                SELECT DISTINCT ref COLLATE "C" AS ref
                FROM pg_catalog.unnest(v_refs) AS refs(ref)
            ) AS canonical_refs;
            IF pg_catalog.cardinality(v_sorted_refs) <> pg_catalog.cardinality(v_refs)
               OR pg_catalog.array_to_string(v_sorted_refs, pg_catalog.chr(10)) <> v_refs_text THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a canonical erasure capability';
            END IF;

            SELECT hmac_key INTO v_key
            FROM synapse_private.tenant_context_keys WHERE singleton = TRUE;
            IF v_key IS NULL OR pg_catalog.octet_length(v_key) <> 32 THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion authorization is unavailable';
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
                || pg_catalog.octet_length(pg_catalog.convert_to(v_tenant, 'UTF8'))::text
                || ':' || v_tenant
                || pg_catalog.octet_length(pg_catalog.convert_to(v_refs_text, 'UTF8'))::text
                || ':' || v_refs_text;
            EXECUTE 'SELECT {crypto_schema}.hmac(pg_catalog.convert_to($1, ''UTF8''), $2, ''sha256'')'
                INTO v_expected USING v_message, v_key;

            v_signature_bytes := pg_catalog.decode(v_signature, 'hex');
            IF pg_catalog.octet_length(v_expected) <> 32
               OR pg_catalog.octet_length(v_signature_bytes) <> 32 THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            FOR v_index IN 0..31 LOOP
                v_mismatch := v_mismatch | (
                    pg_catalog.get_byte(v_signature_bytes, v_index)
                    # pg_catalog.get_byte(v_expected, v_index)
                );
            END LOOP;
            IF v_mismatch <> 0
               OR OLD.tenant_id::text COLLATE "C" <> v_tenant COLLATE "C"
               OR NOT (OLD.subject_ref::text COLLATE "C" = ANY(v_sorted_refs)) THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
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
        ON public.memories FOR EACH ROW
        EXECUTE FUNCTION public.synapse_guard_subject_memory_attribution()
        """
    )
    cur.execute(
        "ALTER TABLE public.memories ENABLE ALWAYS TRIGGER "
        "trg_synapse_subject_memory_attribution_guard"
    )

    cur.execute(
        "SELECT t.tgenabled, t.tgtype, p.prosecdef, "
        "pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "ARRAY(SELECT a.attname FROM pg_catalog.unnest(t.tgattr::smallint[]) AS attrs(attnum) "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid = t.tgrelid AND a.attnum = attrs.attnum "
        "ORDER BY a.attname), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "p.proname, p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype, "
        "pg_catalog.pg_get_function_identity_arguments(p.oid) "
        "FROM pg_catalog.pg_trigger t "
        "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' "
        "AND t.tgname = 'trg_synapse_subject_memory_attribution_guard' "
        "AND NOT t.tgisinternal"
    )
    result = cur.fetchone()
    if (
        not result or result[0] != "A" or int(result[1]) != 31
        or not bool(result[2]) or result[3] != expected_admin
        or "search_path=pg_catalog" not in str(result[4])
        or set(result[5] or ()) != {"subject_ref", "tombstone_ref"}
        or bool(result[6])
        or result[7] != "synapse_guard_subject_memory_attribution"
        or not bool(result[8])
        or result[9] != ""
    ):
        raise RuntimeError("v17 subject-attribution trigger security invariant failed")

                       OR NEW.tenant_id::text COLLATE "C" <> v_tenant COLLATE "C"
                       OR v_insert_subject_ref IS DISTINCT FROM NEW.subject_ref::text
                       OR v_insert_tombstone_ref IS DISTINCT FROM NEW.tombstone_ref::text
                       OR v_signature IS NULL OR v_signature !~ '^[a-f0-9]{{64}}            ELSIF TG_OP <> 'DELETE' THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'unsupported subject-attribution operation';
            END IF;

            IF OLD.subject_ref IS NULL AND OLD.tombstone_ref IS NULL THEN
                RETURN OLD;
            END IF;
            IF OLD.subject_ref IS NULL OR OLD.tombstone_ref IS NULL
               OR OLD.subject_ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               OR OLD.tombstone_ref !~ '^t1:[a-f0-9]{{64}}$' THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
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
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            v_refs := pg_catalog.string_to_array(v_refs_text, pg_catalog.chr(10));
            IF v_refs IS NULL OR pg_catalog.cardinality(v_refs) = 0
               OR EXISTS (
                    SELECT 1 FROM pg_catalog.unnest(v_refs) AS refs(ref)
                    WHERE ref IS NULL OR ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               ) THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            SELECT pg_catalog.array_agg(ref ORDER BY ref COLLATE "C")
            INTO v_sorted_refs
            FROM (
                SELECT DISTINCT ref COLLATE "C" AS ref
                FROM pg_catalog.unnest(v_refs) AS refs(ref)
            ) AS canonical_refs;
            IF pg_catalog.cardinality(v_sorted_refs) <> pg_catalog.cardinality(v_refs)
               OR pg_catalog.array_to_string(v_sorted_refs, pg_catalog.chr(10)) <> v_refs_text THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a canonical erasure capability';
            END IF;

            SELECT hmac_key INTO v_key
            FROM synapse_private.tenant_context_keys WHERE singleton = TRUE;
            IF v_key IS NULL OR pg_catalog.octet_length(v_key) <> 32 THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion authorization is unavailable';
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
                || pg_catalog.octet_length(pg_catalog.convert_to(v_tenant, 'UTF8'))::text
                || ':' || v_tenant
                || pg_catalog.octet_length(pg_catalog.convert_to(v_refs_text, 'UTF8'))::text
                || ':' || v_refs_text;
            EXECUTE 'SELECT {crypto_schema}.hmac(pg_catalog.convert_to($1, ''UTF8''), $2, ''sha256'')'
                INTO v_expected USING v_message, v_key;

            v_signature_bytes := pg_catalog.decode(v_signature, 'hex');
            IF pg_catalog.octet_length(v_expected) <> 32
               OR pg_catalog.octet_length(v_signature_bytes) <> 32 THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            FOR v_index IN 0..31 LOOP
                v_mismatch := v_mismatch | (
                    pg_catalog.get_byte(v_signature_bytes, v_index)
                    # pg_catalog.get_byte(v_expected, v_index)
                );
            END LOOP;
            IF v_mismatch <> 0
               OR OLD.tenant_id::text COLLATE "C" <> v_tenant COLLATE "C"
               OR NOT (OLD.subject_ref::text COLLATE "C" = ANY(v_sorted_refs)) THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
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
        ON public.memories FOR EACH ROW
        EXECUTE FUNCTION public.synapse_guard_subject_memory_attribution()
        """
    )
    cur.execute(
        "ALTER TABLE public.memories ENABLE ALWAYS TRIGGER "
        "trg_synapse_subject_memory_attribution_guard"
    )

    cur.execute(
        "SELECT t.tgenabled, t.tgtype, p.prosecdef, "
        "pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "ARRAY(SELECT a.attname FROM pg_catalog.unnest(t.tgattr::smallint[]) AS attrs(attnum) "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid = t.tgrelid AND a.attnum = attrs.attnum "
        "ORDER BY a.attname), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "p.proname, p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype, "
        "pg_catalog.pg_get_function_identity_arguments(p.oid) "
        "FROM pg_catalog.pg_trigger t "
        "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' "
        "AND t.tgname = 'trg_synapse_subject_memory_attribution_guard' "
        "AND NOT t.tgisinternal"
    )
    result = cur.fetchone()
    if (
        not result or result[0] != "A" or int(result[1]) != 31
        or not bool(result[2]) or result[3] != expected_admin
        or "search_path=pg_catalog" not in str(result[4])
        or set(result[5] or ()) != {"subject_ref", "tombstone_ref"}
        or bool(result[6])
        or result[7] != "synapse_guard_subject_memory_attribution"
        or not bool(result[8])
        or result[9] != ""
    ):
        raise RuntimeError("v17 subject-attribution trigger security invariant failed")

                       OR v_xid IS NULL THEN
                        RAISE EXCEPTION USING ERRCODE = '42501',
                            MESSAGE = 'subject-attributed insertion requires a valid capability';
                    END IF;

                    SELECT hmac_key INTO v_key
                    FROM synapse_private.tenant_context_keys WHERE singleton = TRUE;
                    IF v_key IS NULL OR pg_catalog.octet_length(v_key) <> 32 THEN
                        RAISE EXCEPTION USING ERRCODE = '42501',
                            MESSAGE = 'subject-attributed insertion authorization is unavailable';
                    END IF;

                    v_message :=
                        pg_catalog.octet_length(pg_catalog.convert_to(
                            'synapse-memory-subject-attribution-insert-v1', 'UTF8'
                        ))::text || ':' || 'synapse-memory-subject-attribution-insert-v1'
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
                        || pg_catalog.octet_length(pg_catalog.convert_to(v_tenant, 'UTF8'))::text
                        || ':' || v_tenant
                        || pg_catalog.octet_length(pg_catalog.convert_to(
                            v_insert_subject_ref, 'UTF8'
                        ))::text || ':' || v_insert_subject_ref
                        || pg_catalog.octet_length(pg_catalog.convert_to(
                            v_insert_tombstone_ref, 'UTF8'
                        ))::text || ':' || v_insert_tombstone_ref;
                    EXECUTE 'SELECT {crypto_schema}.hmac(pg_catalog.convert_to($1, ''UTF8''), $2, ''sha256'')'
                        INTO v_expected USING v_message, v_key;

                    v_signature_bytes := pg_catalog.decode(v_signature, 'hex');
                    IF pg_catalog.octet_length(v_expected) <> 32
                       OR pg_catalog.octet_length(v_signature_bytes) <> 32 THEN
                        RAISE EXCEPTION USING ERRCODE = '42501',
                            MESSAGE = 'subject-attributed insertion requires a valid capability';
                    END IF;
                    v_mismatch := 0;
                    FOR v_index IN 0..31 LOOP
                        v_mismatch := v_mismatch | (
                            pg_catalog.get_byte(v_signature_bytes, v_index)
                            # pg_catalog.get_byte(v_expected, v_index)
                        );
                    END LOOP;
                    IF v_mismatch <> 0 THEN
                        RAISE EXCEPTION USING ERRCODE = '42501',
                            MESSAGE = 'subject-attributed insertion requires a valid capability';
                    END IF;

                    PERFORM pg_catalog.pg_advisory_xact_lock_shared(
                        pg_catalog.hashtextextended(
                            'synapse-memory:subject-inventory:' || v_tenant, 0
                        )
                    );
                    v_lock_scope := '["' || v_tenant || '","' || v_insert_tombstone_ref || '"]';
                    PERFORM pg_catalog.pg_advisory_xact_lock(
                        pg_catalog.hashtextextended(
                            'synapse-memory:tombstone:' || v_lock_scope, 0
                        )
                    );
                    IF EXISTS (
                        SELECT 1 FROM public.subject_erasure_tombstones t
                        WHERE t.tenant_id::text COLLATE "C" = v_tenant COLLATE "C"
                          AND t.tombstone_ref::text COLLATE "C" = v_insert_tombstone_ref COLLATE "C"
                    ) THEN
                        RAISE EXCEPTION USING ERRCODE = '42501',
                            MESSAGE = 'subject erasure tombstone blocks re-ingestion';
                    END IF;
                END IF;
                RETURN NEW;
            ELSIF TG_OP <> 'DELETE' THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'unsupported subject-attribution operation';
            END IF;

            IF OLD.subject_ref IS NULL AND OLD.tombstone_ref IS NULL THEN
                RETURN OLD;
            END IF;
            IF OLD.subject_ref IS NULL OR OLD.tombstone_ref IS NULL
               OR OLD.subject_ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               OR OLD.tombstone_ref !~ '^t1:[a-f0-9]{{64}}$' THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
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
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;

            v_refs := pg_catalog.string_to_array(v_refs_text, pg_catalog.chr(10));
            IF v_refs IS NULL OR pg_catalog.cardinality(v_refs) = 0
               OR EXISTS (
                    SELECT 1 FROM pg_catalog.unnest(v_refs) AS refs(ref)
                    WHERE ref IS NULL OR ref !~ '^[A-Za-z0-9_-]{{1,32}}:[a-f0-9]{{64}}$'
               ) THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            SELECT pg_catalog.array_agg(ref ORDER BY ref COLLATE "C")
            INTO v_sorted_refs
            FROM (
                SELECT DISTINCT ref COLLATE "C" AS ref
                FROM pg_catalog.unnest(v_refs) AS refs(ref)
            ) AS canonical_refs;
            IF pg_catalog.cardinality(v_sorted_refs) <> pg_catalog.cardinality(v_refs)
               OR pg_catalog.array_to_string(v_sorted_refs, pg_catalog.chr(10)) <> v_refs_text THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a canonical erasure capability';
            END IF;

            SELECT hmac_key INTO v_key
            FROM synapse_private.tenant_context_keys WHERE singleton = TRUE;
            IF v_key IS NULL OR pg_catalog.octet_length(v_key) <> 32 THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion authorization is unavailable';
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
                || pg_catalog.octet_length(pg_catalog.convert_to(v_tenant, 'UTF8'))::text
                || ':' || v_tenant
                || pg_catalog.octet_length(pg_catalog.convert_to(v_refs_text, 'UTF8'))::text
                || ':' || v_refs_text;
            EXECUTE 'SELECT {crypto_schema}.hmac(pg_catalog.convert_to($1, ''UTF8''), $2, ''sha256'')'
                INTO v_expected USING v_message, v_key;

            v_signature_bytes := pg_catalog.decode(v_signature, 'hex');
            IF pg_catalog.octet_length(v_expected) <> 32
               OR pg_catalog.octet_length(v_signature_bytes) <> 32 THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
                    MESSAGE = 'subject-attributed deletion requires a valid erasure capability';
            END IF;
            FOR v_index IN 0..31 LOOP
                v_mismatch := v_mismatch | (
                    pg_catalog.get_byte(v_signature_bytes, v_index)
                    # pg_catalog.get_byte(v_expected, v_index)
                );
            END LOOP;
            IF v_mismatch <> 0
               OR OLD.tenant_id::text COLLATE "C" <> v_tenant COLLATE "C"
               OR NOT (OLD.subject_ref::text COLLATE "C" = ANY(v_sorted_refs)) THEN
                RAISE EXCEPTION USING ERRCODE = '42501',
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
        ON public.memories FOR EACH ROW
        EXECUTE FUNCTION public.synapse_guard_subject_memory_attribution()
        """
    )
    cur.execute(
        "ALTER TABLE public.memories ENABLE ALWAYS TRIGGER "
        "trg_synapse_subject_memory_attribution_guard"
    )

    cur.execute(
        "SELECT t.tgenabled, t.tgtype, p.prosecdef, "
        "pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
        "ARRAY(SELECT a.attname FROM pg_catalog.unnest(t.tgattr::smallint[]) AS attrs(attnum) "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid = t.tgrelid AND a.attnum = attrs.attnum "
        "ORDER BY a.attname), "
        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
        "pg_catalog.acldefault('f', p.proowner))) acl "
        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
        "p.proname, p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype, "
        "pg_catalog.pg_get_function_identity_arguments(p.oid) "
        "FROM pg_catalog.pg_trigger t "
        "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' "
        "AND t.tgname = 'trg_synapse_subject_memory_attribution_guard' "
        "AND NOT t.tgisinternal"
    )
    result = cur.fetchone()
    if (
        not result or result[0] != "A" or int(result[1]) != 31
        or not bool(result[2]) or result[3] != expected_admin
        or "search_path=pg_catalog" not in str(result[4])
        or set(result[5] or ()) != {"subject_ref", "tombstone_ref"}
        or bool(result[6])
        or result[7] != "synapse_guard_subject_memory_attribution"
        or not bool(result[8])
        or result[9] != ""
    ):
        raise RuntimeError("v17 subject-attribution trigger security invariant failed")
