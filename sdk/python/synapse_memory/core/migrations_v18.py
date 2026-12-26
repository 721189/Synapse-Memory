"""Schema v18: enforce strict subject attribution inside PostgreSQL."""

import os
import re
from typing import Any


_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_BOOL_VALUES = {"", "0", "1", "false", "true", "no", "yes", "off", "on"}

STRICT_SUBJECT_ATTRIBUTION_TRIGGER_SOURCE = """DECLARE
    v_strict boolean;
BEGIN
    SELECT strict_required INTO v_strict
    FROM synapse_private.subject_attribution_policy
    WHERE singleton = TRUE;
    IF v_strict IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '42501',
            MESSAGE = 'subject-attribution policy is unavailable';
    END IF;
    IF v_strict AND (
        NEW.subject_ref IS NULL OR NEW.tombstone_ref IS NULL
        OR NEW.subject_ref !~ '^[A-Za-z0-9_-]{1,32}:[a-f0-9]{64}$'
        OR NEW.tombstone_ref !~ '^t1:[a-f0-9]{64}$'
    ) THEN
        RAISE EXCEPTION USING ERRCODE = '42501',
            MESSAGE = 'subject attribution is required by database policy';
    END IF;
    RETURN NEW;
END;"""


def m18_subject_attribution_policy_sqlite(cur: Any) -> None:
    """SQLite has no separate SQL credential boundary; SDK validation remains authoritative."""
    return


def m18_subject_attribution_policy_postgres(
    cur: Any,
    expected_admin_role: str | None = None,
    runtime_role: str | None = None,
) -> None:
    """Persist strict-attribution policy and enforce it for raw SQL INSERTs."""
    expected_admin = expected_admin_role or os.environ.get(
        "SYNAPSE_DB_ADMIN_ROLE", "synapse_admin"
    )
    if not isinstance(expected_admin, str) or not _IDENT_RE.fullmatch(expected_admin.strip()):
        raise RuntimeError("configured PostgreSQL migration role is invalid")
    expected_admin = expected_admin.strip()

    configured_runtime = runtime_role or os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "").strip()
    if configured_runtime and not _IDENT_RE.fullmatch(configured_runtime):
        raise RuntimeError("configured PostgreSQL runtime role is invalid")

    cur.execute("SELECT session_user, current_user")
    identity = cur.fetchone()
    if not identity or identity[0] != expected_admin or identity[1] != expected_admin:
        raise RuntimeError("v18 requires the direct configured migration role")

    strict_value = os.environ.get("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION", "false")
    if not isinstance(strict_value, str):
        raise RuntimeError("subject-attribution policy configuration is invalid")
    strict_normalized = strict_value.strip().lower()
    if strict_normalized not in _BOOL_VALUES:
        raise RuntimeError("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION must be a boolean value")
    strict_mode = strict_normalized in {"1", "true", "yes", "on"}

    cur.execute(
        "SELECT pg_catalog.pg_get_userbyid(nspowner) "
        "FROM pg_catalog.pg_namespace WHERE nspname = 'synapse_private'"
    )
    private_schema = cur.fetchone()
    if not private_schema or private_schema[0] != expected_admin:
        raise RuntimeError("synapse_private must be owned by the configured migration role")

    # Hold this lock until the migration ledger entry commits. No raw INSERT can
    # race between the legacy-data audit and activation of the database trigger.
    cur.execute("LOCK TABLE public.memories IN ACCESS EXCLUSIVE MODE")
    if strict_mode:
        cur.execute(
            "SELECT count(*) FROM public.memories "
            "WHERE subject_ref IS NULL OR tombstone_ref IS NULL "
            "OR subject_ref !~ '^[A-Za-z0-9_-]{1,32}:[a-f0-9]{64}$' "
            "OR tombstone_ref !~ '^t1:[a-f0-9]{64}$'"
        )
        count_row = cur.fetchone()
        invalid_count = int(count_row[0]) if count_row else -1
        if invalid_count != 0:
            raise RuntimeError(
                "strict subject attribution cannot be enabled while unattributed or malformed "
                "memory rows exist; reconcile or explicitly erase legacy rows first"
            )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS synapse_private.subject_attribution_policy (
            singleton boolean PRIMARY KEY DEFAULT TRUE CHECK (singleton),
            strict_required boolean NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT pg_catalog.now()
        )
        """
    )
    cur.execute(
        "SELECT strict_required FROM synapse_private.subject_attribution_policy "
        "WHERE singleton = TRUE FOR UPDATE"
    )
    existing_policy = cur.fetchone()
    if existing_policy and existing_policy[0] is True and not strict_mode:
        raise RuntimeError(
            "migration v18 cannot downgrade an enabled strict subject-attribution policy; "
            "use a separately reviewed forward migration"
        )

    cur.execute(
        """
        INSERT INTO synapse_private.subject_attribution_policy
            (singleton, strict_required, updated_at)
        VALUES (TRUE, %s, pg_catalog.now())
        ON CONFLICT (singleton) DO UPDATE
        SET strict_required = EXCLUDED.strict_required,
            updated_at = EXCLUDED.updated_at
        """,
        (strict_mode,),
    )

    role_ident = '"' + expected_admin.replace('"', '""') + '"'
    cur.execute(
        "ALTER TABLE synapse_private.subject_attribution_policy OWNER TO " + role_ident
    )
    cur.execute(
        "REVOKE ALL ON TABLE synapse_private.subject_attribution_policy FROM PUBLIC"
    )
    cur.execute("REVOKE ALL ON SCHEMA synapse_private FROM PUBLIC")

    runtime_exists = False
    runtime_ident = ('"' + configured_runtime.replace('"', '""') + '"') if configured_runtime else ""
    if configured_runtime:
        cur.execute(
            "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s",
            (configured_runtime,),
        )
        runtime_exists = cur.fetchone() is not None
    if runtime_exists:
        cur.execute(
            "REVOKE ALL ON SCHEMA synapse_private FROM " + runtime_ident
        )
        cur.execute(
            "REVOKE ALL ON TABLE synapse_private.subject_attribution_policy FROM "
            + runtime_ident
        )
        cur.execute(
            "SELECT pg_catalog.has_schema_privilege(%s, 'synapse_private', 'USAGE') "
            "OR pg_catalog.has_schema_privilege(%s, 'synapse_private', 'CREATE') "
            "OR EXISTS (SELECT 1 FROM pg_catalog.unnest(ARRAY['SELECT','INSERT',"
            "'UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) AS requested(privilege) "
            "WHERE pg_catalog.has_table_privilege(%s, "
            "'synapse_private.subject_attribution_policy', requested.privilege))",
            (configured_runtime, configured_runtime, configured_runtime),
        )
        runtime_policy_access = cur.fetchone()
        if runtime_policy_access and bool(runtime_policy_access[0]):
            raise RuntimeError(
                "runtime role retains access to the private subject-attribution policy"
            )

    cur.execute(
        """
        CREATE OR REPLACE FUNCTION public.synapse_require_subject_attribution()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_require_subject_attribution$
        """ + STRICT_SUBJECT_ATTRIBUTION_TRIGGER_SOURCE + """
        $synapse_require_subject_attribution$;
        """
    )
    cur.execute(
        "ALTER FUNCTION public.synapse_require_subject_attribution() OWNER TO " + role_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_require_subject_attribution() FROM PUBLIC"
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_synapse_require_subject_attribution ON public.memories"
    )
    cur.execute(
        """
        CREATE TRIGGER trg_synapse_require_subject_attribution
        BEFORE INSERT ON public.memories
        FOR EACH ROW
        EXECUTE FUNCTION public.synapse_require_subject_attribution()
        """
    )
    cur.execute(
        "ALTER TABLE public.memories ENABLE ALWAYS TRIGGER "
        "trg_synapse_require_subject_attribution"
    )

    cur.execute(
        """
        SELECT t.tgenabled, t.tgtype, p.prosecdef,
               pg_catalog.pg_get_userbyid(p.proowner), p.proconfig,
               EXISTS (
                   SELECT 1 FROM pg_catalog.aclexplode(
                       COALESCE(p.proacl, pg_catalog.acldefault('f', p.proowner))
                   ) acl
                   WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'
               ),
               p.proname,
               p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype,
               pg_catalog.pg_get_function_identity_arguments(p.oid),
               p.prosrc,
               t.tgqual IS NULL
        FROM pg_catalog.pg_trigger t
        JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid
        WHERE n.nspname = 'public' AND c.relname = 'memories'
          AND t.tgname = 'trg_synapse_require_subject_attribution'
          AND NOT t.tgisinternal
        """
    )
    guard = cur.fetchone()
    if (
        not guard or guard[0] != "A" or int(guard[1]) != 7
        or not bool(guard[2]) or guard[3] != expected_admin
        or list(guard[4] or []) != ["search_path=pg_catalog"]
        or bool(guard[5]) or guard[6] != "synapse_require_subject_attribution"
        or not bool(guard[7]) or guard[8] != ""
        or " ".join(str(guard[9]).split())
        != " ".join(STRICT_SUBJECT_ATTRIBUTION_TRIGGER_SOURCE.split())
        or not bool(guard[10])
    ):
        raise RuntimeError("v18 database subject-attribution guard invariant failed")

    cur.execute(
        """
        CREATE OR REPLACE FUNCTION public.synapse_subject_attribution_required()
        RETURNS boolean
        LANGUAGE sql
        STABLE
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_subject_attribution_required$
            SELECT strict_required
            FROM synapse_private.subject_attribution_policy
            WHERE singleton = TRUE
        $synapse_subject_attribution_required$
        """
    )
    cur.execute(
        "ALTER FUNCTION public.synapse_subject_attribution_required() OWNER TO " + role_ident
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_subject_attribution_required() FROM PUBLIC"
    )
    if runtime_exists:
        cur.execute(
            "GRANT EXECUTE ON FUNCTION public.synapse_subject_attribution_required() TO "
            + runtime_ident
        )

    cur.execute(
        """
        SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig,
               pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'),
               EXISTS (
                   SELECT 1 FROM pg_catalog.aclexplode(
                       COALESCE(p.proacl, pg_catalog.acldefault('f', p.proowner))
                   ) acl
                   WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'
               )
        FROM pg_catalog.pg_proc p
        JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
          AND p.proname = 'synapse_subject_attribution_required'
          AND pg_catalog.pg_get_function_identity_arguments(p.oid) = ''
        """,
        (configured_runtime if runtime_exists else expected_admin,),
    )
    helper = cur.fetchone()
    if (
        not helper or not bool(helper[0]) or helper[1] != expected_admin
        or list(helper[2] or []) != ["search_path=pg_catalog"]
        or not bool(helper[3]) or bool(helper[4])
    ):
        raise RuntimeError("v18 subject-attribution policy verifier invariant failed")

    cur.execute(
        "SELECT pg_catalog.pg_get_userbyid(c.relowner) "
        "FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'synapse_private' "
        "AND c.relname = 'subject_attribution_policy' AND c.relkind = 'r'"
    )
    policy_owner = cur.fetchone()
    if not policy_owner or policy_owner[0] != expected_admin:
        raise RuntimeError("v18 subject-attribution policy table ownership invariant failed")

    cur.execute(
        "SELECT strict_required FROM synapse_private.subject_attribution_policy "
        "WHERE singleton = TRUE"
    )
    policy = cur.fetchone()
    if not policy or not isinstance(policy[0], bool) or policy[0] != strict_mode:
        raise RuntimeError("v18 subject-attribution policy persistence failed")
