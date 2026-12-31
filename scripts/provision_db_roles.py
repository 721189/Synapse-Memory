#!/usr/bin/env python3
"""Least-privilege PostgreSQL role provisioning for SynapseMemory (P0-5).

The engine issues ``ALTER TABLE memories ENABLE/FORCE ROW LEVEL SECURITY``, but
that guarantee only holds for real traffic when the connecting role is:

  * NOT a superuser            (superusers bypass row-level security)
  * NOT granted BYPASSRLS      (such roles bypass row-level security)
  * NOT the table owner        (owners bypass RLS unless FORCE RLS is set)
  * DML-only                   (no DDL, no TRUNCATE, no ownership)

This script creates and repairs the two roles the production threat model
requires, then VERIFIES the result and exits non-zero if the invariant is broken.

  <admin role>    default ``synapse_admin``  owns the schema; runs DDL/migrations.
  <runtime role>  default ``synapse_app``    what the engine connects as. DML only.

Deployment topology: run this once, then run the schema migration step as the
admin role, then start the engine with ``SYNAPSE_APPLY_DB_SCHEMA=false`` and a
``DATABASE_URL`` built from the runtime role. The engine refuses to start if
``memories`` is missing instead of silently degrading to in-memory storage.

Idempotent: safe to re-run; existing roles are ALTERed back to the required
attributes. ``--dry-run`` prints the exact plan and executes nothing.

Usage:
  DATABASE_URL=postgresql://bootstrap@host/db \\
  python scripts/provision_db_roles.py \\
      --runtime-password "$SYNAPSE_APP_DB_PASSWORD" \\
      --admin-password   "$SYNAPSE_ADMIN_DB_PASSWORD"

  python scripts/provision_db_roles.py --dry-run

Exit codes: 0 = provisioned and verified, 1 = a check failed, 2 = nothing
runnable in this environment (missing DSN or driver), reported rather than
silently passing.
"""

import argparse
import os
import re
import sys

# Support direct execution from a source checkout without requiring an editable
# install; operational runbooks invoke this script from the repository root.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SDK = os.path.join(_ROOT, "sdk", "python")
if _SDK not in sys.path:
    sys.path.insert(0, _SDK)

from synapse_memory.core.postgres_security import validate_postgres_dsn  # noqa: E402

# SECURITY: neither role may be SUPERUSER or BYPASSRLS, and NOCREATEROLE /
# NOCREATEDB stop a leaked credential from minting new roles or databases.
# NOINHERIT prevents accidental privilege pickup via role membership.
LEAST_PRIVILEGE_ATTRS = (
    "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS LOGIN"
)

# Role/identifier names accepted from the operator or environment. Anything that
# could break out of an identifier is rejected before it reaches SQL.
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")

# Privileges the runtime role must hold on ``memories`` (tenant-scoped DML).
RUNTIME_TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE")
# Privileges the runtime role must NOT hold (they escape tenant row policies).
FORBIDDEN_TABLE_PRIVILEGES = ("TRUNCATE", "REFERENCES", "TRIGGER")

# Auth tables are migration-owned. The runtime role never receives
# direct API-key table access; narrowly scoped SECURITY DEFINER functions expose
# exact-hash lookup and signed organization-bound lifecycle operations. Audit
# reads/appends are tenant-RLS protected; retention runs through a function.
AUTH_TABLE_PRIVILEGES = {
    "api_keys": {
        "required": (),
        "forbidden": ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    },
    "auth_audit_logs": {
        "required": ("SELECT", "INSERT"),
        "forbidden": ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    },
    "auth_key_operations": {
        "required": (),
        "forbidden": ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    },
}
RUNTIME_APPEND_ONLY_PRIVILEGES = ("SELECT", "INSERT")
FORBIDDEN_APPEND_ONLY_PRIVILEGES = ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")

AUTH_TABLES = ("api_keys", "auth_audit_logs", "auth_key_operations")
TRACE_TABLES = ("agent_runs", "agent_run_events")
TRACE_REQUIRED_PRIVILEGES = ("SELECT", "INSERT", "UPDATE")
TRACE_FORBIDDEN_PRIVILEGES = ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
TRACE_EVENT_REQUIRED_PRIVILEGES = ("SELECT", "INSERT")
TRACE_EVENT_FORBIDDEN_PRIVILEGES = (
    "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER",
)
TRACE_TABLE_PRIVILEGES = {
    "agent_runs": {
        "required": TRACE_REQUIRED_PRIVILEGES,
        "forbidden": TRACE_FORBIDDEN_PRIVILEGES,
    },
    "agent_run_events": {
        "required": TRACE_EVENT_REQUIRED_PRIVILEGES,
        "forbidden": TRACE_EVENT_FORBIDDEN_PRIVILEGES,
    },
}
# Receipt-chain heads are advanced by a SECURITY DEFINER trigger after receipt
# insertion, so the runtime role needs only SELECT/INSERT, not direct UPDATE.
MUTABLE_STATE_TABLES = ()
APPEND_ONLY_TABLES = (
    "erasure_receipt_heads", "erasure_receipts", "subject_erasure_tombstones",
    "subject_ref_key_bindings",
)
# The migration ledger is readable by runtime startup checks, but only the
# migration role may append versions or otherwise change schema history.
READ_ONLY_TABLES = ("schema_migrations",)
READ_ONLY_TABLE_PRIVILEGES = ("SELECT",)
FORBIDDEN_READ_ONLY_PRIVILEGES = (
    "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER",
)

VERIFY_ROLE_ATTRS_SQL = (
    "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolcanlogin, "
    "rolinherit, rolreplication "
    "FROM pg_roles WHERE rolname = %s"
)
VERIFY_TABLE_OWNER_SQL = (
    "SELECT tableowner FROM pg_tables "
    "WHERE schemaname = 'public' AND tablename = 'memories'"
)
VERIFY_TABLE_PRIVS_SQL = (
    "SELECT "
    "has_table_privilege(%s, 'public.memories', 'SELECT'), "
    "has_table_privilege(%s, 'public.memories', 'INSERT'), "
    "has_table_privilege(%s, 'public.memories', 'UPDATE'), "
    "has_table_privilege(%s, 'public.memories', 'DELETE'), "
    "has_table_privilege(%s, 'public.memories', 'TRUNCATE'), "
    "has_table_privilege(%s, 'public.memories', 'REFERENCES'), "
    "has_table_privilege(%s, 'public.memories', 'TRIGGER')"
)
VERIFY_SCHEMA_PRIVS_SQL = "SELECT has_schema_privilege(%s, 'public', 'CREATE')"
VERIFY_MEMBERSHIP_SQL = "SELECT pg_has_role(%s, %s, 'member')"
VERIFY_RUNTIME_MEMBERSHIPS_SQL = (
    "SELECT granted.rolname FROM pg_auth_members membership "
    "JOIN pg_roles member ON member.oid = membership.member "
    "JOIN pg_roles granted ON granted.oid = membership.roleid "
    "WHERE member.rolname = %s ORDER BY granted.rolname"
)
# Default ACLs are security-sensitive too: table-level REVOKE does not affect
# privileges inherited by future objects. Check both global and public-schema
# defaults for direct runtime grants and PUBLIC grants.
VERIFY_DEFAULT_TABLE_PRIVS_SQL = (
    "SELECT COALESCE(grantee.rolname, 'PUBLIC'), acl.privilege_type, "
    "COALESCE(n.nspname, '<all schemas>') "
    "FROM pg_default_acl d "
    "JOIN pg_roles owner ON owner.oid = d.defaclrole "
    "LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace "
    "CROSS JOIN LATERAL aclexplode(COALESCE(d.defaclacl, acldefault('r', d.defaclrole))) acl "
    "LEFT JOIN pg_roles grantee ON grantee.oid = acl.grantee "
    "WHERE owner.rolname = %s AND d.defaclobjtype = 'r' "
    "AND (d.defaclnamespace = 0 OR n.nspname = 'public') "
    "AND (acl.grantee = 0 OR acl.grantee = "
    "(SELECT oid FROM pg_roles WHERE rolname = %s)) "
    "ORDER BY 3, 1, 2"
)
VERIFY_DEFAULT_FUNCTION_PRIVS_SQL = (
    "WITH defaults AS ("
    "SELECT COALESCE((SELECT d.defaclacl FROM pg_default_acl d "
    "WHERE d.defaclrole = owner.oid AND d.defaclobjtype = 'f' "
    "AND d.defaclnamespace = 0), acldefault('f', owner.oid)) AS acl, "
    "NULL::text AS schema_name FROM pg_roles owner WHERE owner.rolname = %s "
    "UNION ALL "
    "SELECT d.defaclacl, n.nspname::text FROM pg_default_acl d "
    "JOIN pg_roles owner ON owner.oid = d.defaclrole "
    "JOIN pg_namespace n ON n.oid = d.defaclnamespace "
    "WHERE owner.rolname = %s AND d.defaclobjtype = 'f' AND n.nspname = 'public'"
    ") "
    "SELECT COALESCE(grantee.rolname, 'PUBLIC'), acl.privilege_type, "
    "COALESCE(defaults.schema_name, '<all schemas>') "
    "FROM defaults CROSS JOIN LATERAL aclexplode(defaults.acl) acl "
    "LEFT JOIN pg_roles grantee ON grantee.oid = acl.grantee "
    "WHERE acl.grantee = 0 OR acl.grantee = "
    "(SELECT oid FROM pg_roles WHERE rolname = %s) "
    "ORDER BY 3, 1, 2"
)
VERIFY_DEFAULT_SEQUENCE_PRIVS_SQL = (
    "SELECT COALESCE(grantee.rolname, 'PUBLIC'), acl.privilege_type, "
    "COALESCE(n.nspname, '<all schemas>') "
    "FROM pg_default_acl d "
    "JOIN pg_roles owner ON owner.oid = d.defaclrole "
    "LEFT JOIN pg_namespace n ON n.oid = d.defaclnamespace "
    "CROSS JOIN LATERAL aclexplode(COALESCE(d.defaclacl, acldefault('S', d.defaclrole))) acl "
    "LEFT JOIN pg_roles grantee ON grantee.oid = acl.grantee "
    "WHERE owner.rolname = %s AND d.defaclobjtype = 'S' "
    "AND (d.defaclnamespace = 0 OR n.nspname = 'public') "
    "AND (acl.grantee = 0 OR acl.grantee = "
    "(SELECT oid FROM pg_roles WHERE rolname = %s)) "
    "ORDER BY 3, 1, 2"
)
VERIFY_TRACE_METADATA_GUARD_SQL = (
    "SELECT t.tgenabled, t.tgtype, "
    "ARRAY(SELECT a.attname FROM pg_catalog.unnest(t.tgattr::smallint[]) AS attrs(attnum) "
    "JOIN pg_catalog.pg_attribute a ON a.attrelid = t.tgrelid AND a.attnum = attrs.attnum "
    "ORDER BY a.attname), pg_catalog.pg_get_userbyid(c.relowner), "
    "p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
    "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
    "pg_catalog.acldefault('f', p.proowner))) acl "
    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
    "p.proname, p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype, "
    "pg_catalog.pg_get_function_identity_arguments(p.oid), p.prosrc, t.tgqual IS NULL "
    "FROM pg_catalog.pg_trigger t "
    "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
    "WHERE n.nspname = 'public' AND c.relname = 'agent_run_events' "
    "AND t.tgname = 'trg_agent_run_event_metadata_guard' AND NOT t.tgisinternal"
)
VERIFY_RECEIPT_TRIGGER_FUNCTION_OWNER_SQL = (
    "SELECT owner.rolname, p.prosecdef, p.proconfig, "
    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
    "pg_catalog.acldefault('f', p.proowner))) acl "
    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
    "FROM pg_catalog.pg_proc p "
    "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
    "JOIN pg_catalog.pg_roles owner ON owner.oid = p.proowner "
    "WHERE n.nspname = 'public' "
    "AND p.proname = 'advance_erasure_receipt_head' "
    "AND pg_catalog.pg_get_function_identity_arguments(p.oid) = ''"
)

VERIFY_SUBJECT_DELETE_GUARD_SQL = (
    "SELECT t.tgenabled, t.tgtype, p.prosecdef, owner.rolname, p.proconfig, "
    "ARRAY(SELECT a.attname FROM pg_catalog.unnest(t.tgattr::smallint[]) AS attrs(attnum) "
    "JOIN pg_catalog.pg_attribute a ON a.attrelid = t.tgrelid AND a.attnum = attrs.attnum "
    "ORDER BY a.attname), "
    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
    "pg_catalog.acldefault('f', p.proowner))) acl "
    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
    "p.proname, p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype, "
    "pg_catalog.pg_get_function_identity_arguments(p.oid), p.prosrc, t.tgqual IS NULL "
    "FROM pg_catalog.pg_trigger t "
    "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
    "JOIN pg_catalog.pg_roles owner ON owner.oid = p.proowner "
    "WHERE n.nspname = 'public' AND c.relname = 'memories' "
    "AND t.tgname = 'trg_synapse_subject_memory_attribution_guard' "
    "AND NOT t.tgisinternal"
)


class IdentifierError(ValueError):
    """Raised when a role or identifier name is not safe to interpolate."""


def validate_identifier(name, kind="identifier"):
    """Reject anything that is not a bare PostgreSQL identifier.

    Names reach SQL by string interpolation (CREATE ROLE / GRANT take identifiers,
    not bind parameters), so this is the injection boundary.
    """
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise IdentifierError(
            "Unsafe " + kind + " name " + repr(name) + ": expected a bare "
            "identifier matching [A-Za-z_][A-Za-z0-9_]{0,62}"
        )
    return name


def quote_ident(name):
    """Return a double-quoted, validated SQL identifier."""
    return '"' + validate_identifier(name).replace('"', '""') + '"'


def role_statements(role, password, exists):
    """CREATE or ALTER the role so it always carries the required attributes.

    Passwords travel as bind parameters (``%s``) so they never appear in the SQL
    text, in logs, or in ``--dry-run`` output.
    """
    ident = quote_ident(role)
    if exists:
        sql = "ALTER ROLE " + ident + " WITH " + LEAST_PRIVILEGE_ATTRS
        if password:
            return [(role + ": enforce least-privilege attributes",
                     sql + " PASSWORD %s", (password,))]
        return [(role + ": enforce least-privilege attributes", sql, ())]
    return [(role + ": create least-privilege login role",
             "CREATE ROLE " + ident + " WITH " + LEAST_PRIVILEGE_ATTRS + " PASSWORD %s",
             (password,))]


def membership_revocation_statements(runtime_role, memberships):
    """Build safe REVOKE statements for every direct role membership."""
    rt = quote_ident(runtime_role)
    statements = []
    for granted_role in sorted(set(memberships)):
        if granted_role == runtime_role:
            continue
        statements.append((
            "role: revoke unexpected membership in " + granted_role,
            "REVOKE " + quote_ident(granted_role) + " FROM " + rt,
            (),
        ))
    return statements


def privilege_statements(runtime_role, admin_role, has_memories_table,
                         auth_tables=None, trace_tables=(), append_only_tables=(),
                         read_only_tables=(), database_name=None):
    """Least-privilege grants for the runtime role.

    Runtime gets schema USAGE, DML on ``memories``, and nothing else: no schema
    CREATE, no table ownership, no membership in the admin role, and no
    destructive statement privileges.

    ``auth_tables`` limits the per-table auth grants to relations that already
    exist: GRANT/REVOKE on a missing relation is an error, and the
    migrate-then-run topology provisions roles BEFORE the migration creates
    ``api_keys``/``auth_audit_logs``. Default: all ``AUTH_TABLES``.
    """
    if auth_tables is None:
        auth_tables = AUTH_TABLES
    rt = quote_ident(runtime_role)
    adm = quote_ident(admin_role)
    stmts = [
        # PostgreSQL 15+ revoked CREATE on schema public from PUBLIC, so the
        # migration role must be granted it explicitly or migrations cannot run
        # as a non-superuser role.
        ("admin: schema CREATE for migrations",
         "GRANT CREATE ON SCHEMA public TO " + adm, ()),
        ("admin: keep schema ownership with the migration role",
         "GRANT USAGE ON SCHEMA public TO " + adm, ()),
        ("runtime: schema USAGE only",
         "GRANT USAGE ON SCHEMA public TO " + rt, ()),
        ("runtime: revoke schema CREATE",
         "REVOKE CREATE ON SCHEMA public FROM " + rt, ()),
        ("runtime: ensure it is NOT a member of the admin role",
         "REVOKE " + adm + " FROM " + rt, ()),
    ]
    if database_name:
        database_ident = quote_ident(database_name)
        stmts.extend((
            (
                "admin: database CREATE for private tenant-context schema",
                "GRANT CREATE ON DATABASE " + database_ident + " TO " + adm,
                (),
            ),
            (
                "runtime: revoke database CREATE",
                "REVOKE CREATE ON DATABASE " + database_ident + " FROM " + rt,
                (),
            ),
        ))
    # Clear inherited/legacy grants on every existing public table before
    # re-applying the explicit allowlist below. This also removes stale access
    # to schema_migrations and any table not yet known to this provisioner.
    stmts.append((
        "runtime: revoke all privileges on existing public tables",
        "REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM " + rt,
        (),
    ))
    stmts.append((
        "runtime: revoke all privileges on existing public sequences",
        "REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM " + rt,
        (),
    ))
    if has_memories_table:
        stmts += [
            ("runtime: strip every existing table privilege",
             "REVOKE ALL PRIVILEGES ON TABLE public.memories FROM " + rt, ()),
            ("runtime: grant tenant-scoped DML only",
             "GRANT " + ", ".join(RUNTIME_TABLE_PRIVILEGES)
             + " ON TABLE public.memories TO " + rt, ()),
            ("runtime: revoke TRUNCATE",
             "REVOKE TRUNCATE ON TABLE public.memories FROM " + rt, ()),
        ]
    # Auth tables: direct API-key access is removed; audit reads/appends are
    # tenant-RLS protected. Retention and key lifecycle mutations use the
    # migration-owned SECURITY DEFINER functions. Only existing tables are
    # touched (see ``auth_tables`` in the docstring).
    for table in auth_tables:
        table_policy = AUTH_TABLE_PRIVILEGES.get(table)
        if table_policy is None:
            raise ValueError("no explicit runtime privilege policy for auth/state table " + table)
        required = table_policy["required"]
        forbidden = table_policy["forbidden"]
        stmts.append((
            f"runtime: strip every existing privilege on {table}",
            f"REVOKE ALL PRIVILEGES ON TABLE public.{table} FROM " + rt, (),
        ))
        if required:
            stmts.append((
                f"runtime: grant scoped privileges on {table}",
                "GRANT " + ", ".join(required)
                + f" ON TABLE public.{table} TO " + rt, (),
            ))
        if forbidden:
            stmts.append((
                f"runtime: revoke forbidden privileges on {table}",
                "REVOKE " + ", ".join(forbidden)
                + f" ON TABLE public.{table} FROM " + rt, (),
            ))
    # Trace tables are created by schema migration v6, after first provisioning.
    # Grant existing tables explicitly when this script is re-run post-migration;
    # default privileges alone do not change permissions on tables already created.
    for table in trace_tables:
        table_policy = TRACE_TABLE_PRIVILEGES.get(table)
        if table_policy is None:
            raise ValueError("no explicit runtime privilege policy for trace table " + table)
        required = table_policy["required"]
        forbidden = table_policy["forbidden"]
        stmts.append((
            f"runtime: strip every existing privilege on {table}",
            f"REVOKE ALL PRIVILEGES ON TABLE public.{table} FROM " + rt, (),
        ))
        if required:
            stmts.append((
                f"runtime: grant tenant-scoped trace access on {table}",
                "GRANT " + ", ".join(required)
                + f" ON TABLE public.{table} TO " + rt, (),
            ))
        if forbidden:
            stmts.append((
                f"runtime: revoke forbidden trace privileges on {table}",
                "REVOKE " + ", ".join(forbidden)
                + f" ON TABLE public.{table} FROM " + rt, (),
            ))
    for table in append_only_tables:
        stmts += [
            (f"runtime: strip every existing privilege on append-only {table}",
             f"REVOKE ALL PRIVILEGES ON TABLE public.{table} FROM " + rt, ()),
            (f"runtime: grant read/append only on {table}",
             "GRANT " + ", ".join(RUNTIME_APPEND_ONLY_PRIVILEGES)
             + f" ON TABLE public.{table} TO " + rt, ()),
            (f"runtime: revoke mutation privileges on {table}",
             "REVOKE " + ", ".join(FORBIDDEN_APPEND_ONLY_PRIVILEGES)
             + f" ON TABLE public.{table} FROM " + rt, ()),
        ]
    for table in read_only_tables:
        stmts += [
            (f"runtime: strip every existing privilege on read-only {table}",
             f"REVOKE ALL PRIVILEGES ON TABLE public.{table} FROM " + rt, ()),
            (f"runtime: grant read-only access on {table}",
             "GRANT " + ", ".join(READ_ONLY_TABLE_PRIVILEGES)
             + f" ON TABLE public.{table} TO " + rt, ()),
            (f"runtime: revoke mutation privileges on {table}",
             "REVOKE " + ", ".join(FORBIDDEN_READ_ONLY_PRIVILEGES)
             + f" ON TABLE public.{table} FROM " + rt, ()),
        ]
    # Default-deny future objects. Explicit grants above are the complete runtime
    # allowlist; defaults must not widen access through runtime or PUBLIC ACLs.
    # Apply both globally and in public because schema-specific defaults are
    # additive to global defaults in PostgreSQL.
    stmts.extend((
        ("future tables: revoke global default privileges from runtime",
         "ALTER DEFAULT PRIVILEGES FOR ROLE " + adm
         + " REVOKE ALL ON TABLES FROM " + rt, ()),
        ("future tables: revoke public-schema default privileges from runtime",
         "ALTER DEFAULT PRIVILEGES FOR ROLE " + adm + " IN SCHEMA public "
         "REVOKE ALL ON TABLES FROM " + rt, ()),
        ("future tables: revoke global default privileges from PUBLIC",
         "ALTER DEFAULT PRIVILEGES FOR ROLE " + adm
         + " REVOKE ALL ON TABLES FROM PUBLIC", ()),
        ("future tables: revoke public-schema default privileges from PUBLIC",
         "ALTER DEFAULT PRIVILEGES FOR ROLE " + adm + " IN SCHEMA public "
         "REVOKE ALL ON TABLES FROM PUBLIC", ()),
        ("future sequences: revoke global default privileges from runtime",
         "ALTER DEFAULT PRIVILEGES FOR ROLE " + adm
         + " REVOKE ALL ON SEQUENCES FROM " + rt, ()),
        ("future sequences: revoke public-schema default privileges from runtime",
         "ALTER DEFAULT PRIVILEGES FOR ROLE " + adm + " IN SCHEMA public "
         "REVOKE ALL ON SEQUENCES FROM " + rt, ()),
        ("future sequences: revoke global default privileges from PUBLIC",
         "ALTER DEFAULT PRIVILEGES FOR ROLE " + adm
         + " REVOKE ALL ON SEQUENCES FROM PUBLIC", ()),
        ("future sequences: revoke public-schema default privileges from PUBLIC",
         "ALTER DEFAULT PRIVILEGES FOR ROLE " + adm + " IN SCHEMA public "
         "REVOKE ALL ON SEQUENCES FROM PUBLIC", ()),
        ("future functions: revoke global default EXECUTE from runtime",
         "ALTER DEFAULT PRIVILEGES FOR ROLE " + adm
         + " REVOKE EXECUTE ON FUNCTIONS FROM " + rt, ()),
        ("future functions: revoke public-schema default EXECUTE from runtime",
         "ALTER DEFAULT PRIVILEGES FOR ROLE " + adm + " IN SCHEMA public "
         "REVOKE EXECUTE ON FUNCTIONS FROM " + rt, ()),
        ("future functions: revoke global default EXECUTE from PUBLIC",
         "ALTER DEFAULT PRIVILEGES FOR ROLE " + adm
         + " REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC", ()),
        ("future functions: revoke public-schema default EXECUTE from PUBLIC",
         "ALTER DEFAULT PRIVILEGES FOR ROLE " + adm + " IN SCHEMA public "
         "REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC", ()),
    ))
    return stmts


def ownership_statements(runtime_role, admin_role, current_owner, table_owners=None,
                         function_owners=None):
    """Move security-sensitive tables and SECURITY DEFINER functions to admin.

    Table/function owners can alter schemas, triggers and protected data even
    when ordinary GRANTs deny mutation. The executing bootstrap role must own
    each object or be a superuser to transfer its ownership.
    """
    validate_identifier(runtime_role, "runtime role")
    validate_identifier(admin_role, "admin role")
    statements = []
    if current_owner == runtime_role and current_owner != admin_role:
        statements.append((
            "transfer memories ownership to the migration role",
            "ALTER TABLE public.memories OWNER TO " + quote_ident(admin_role),
            (),
        ))
    if table_owners:
        for table, owner in sorted(table_owners.items()):
            validate_identifier(table, "table")
            if owner and owner != admin_role:
                statements.append((
                    f"transfer public.{table} ownership to the migration role",
                    "ALTER TABLE public." + quote_ident(table)
                    + " OWNER TO " + quote_ident(admin_role),
                    (),
                ))
    if function_owners:
        for function, owner in sorted(function_owners.items()):
            validate_identifier(function, "function")
            if owner and owner != admin_role:
                statements.append((
                    f"transfer public.{function}() ownership to the migration role",
                    "ALTER FUNCTION public." + quote_ident(function)
                    + "() OWNER TO " + quote_ident(admin_role),
                    (),
                ))
    return statements


def evaluate_role_row(role, row):
    """Return human-readable failures for a pg_roles row (empty list if clean).

    Pure function so the security invariant is unit-testable without a server.
    """
    if row is None:
        return [role + ": role does not exist"]
    rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolcanlogin, rolinherit, rolreplication = row
    failures = []
    if rolsuper:
        failures.append(role + ": is a SUPERUSER (bypasses row-level security)")
    if rolbypassrls:
        failures.append(role + ": has BYPASSRLS (bypasses row-level security)")
    if rolcreaterole:
        failures.append(role + ": has CREATEROLE")
    if rolcreatedb:
        failures.append(role + ": has CREATEDB")
    if not rolcanlogin:
        failures.append(role + ": cannot LOGIN")
    if rolinherit:
        failures.append(role + ": must be NOINHERIT (implicit privilege pickup is forbidden)")
    if rolreplication:
        failures.append(role + ": must be NOREPLICATION (replication access can expose tenant data)")
    return failures


def evaluate_privileges(runtime_role, table_privs, can_create_schema,
                        runtime_in_admin, owner, admin_role,
                        auth_table_privs=None, trace_table_privs=None,
                        append_only_table_privs=None, read_only_table_privs=None):
    """Return ``(failures, advisories)`` for the runtime role's privileges.

    ``table_privs`` is the 7-tuple from VERIFY_TABLE_PRIVS_SQL, or None when the
    table does not exist yet. ``auth_table_privs`` is a per-table dict of
    (priv -> bool) for auth tables, or None. Advisories are reported but do
    not fail the run.
    """
    failures = []
    advisories = []
    if can_create_schema:
        failures.append(runtime_role + ": has CREATE on schema public (DDL must be "
                                       "owned by the migration role)")
    if runtime_in_admin:
        failures.append(runtime_role + ": is a member of " + admin_role
                        + " (privilege escalation path)")
    if owner is not None:
        if owner == runtime_role:
            failures.append(runtime_role + ": OWNS public.memories (owners bypass RLS)")
        elif owner != admin_role:
            advisories.append("public.memories owner is " + str(owner)
                              + ", expected " + admin_role
                              + " (FORCE ROW LEVEL SECURITY still applies)")
    if table_privs is not None:
        keys = RUNTIME_TABLE_PRIVILEGES + FORBIDDEN_TABLE_PRIVILEGES
        granted = dict(zip(keys, table_privs))
        for priv in RUNTIME_TABLE_PRIVILEGES:
            if not granted.get(priv):
                failures.append(runtime_role + ": missing required " + priv
                                + " on public.memories")
        for priv in FORBIDDEN_TABLE_PRIVILEGES:
            if granted.get(priv):
                failures.append(runtime_role + ": must NOT hold " + priv
                                + " on public.memories")
    # Verify auth table privileges (runtime needs SELECT/INSERT/UPDATE only).
    # Iterate the tables the caller actually verified: a pre-migration run has
    # no auth tables, and absent ones must not be reported as missing.
    if auth_table_privs is not None:
        for table, perms in auth_table_privs.items():
            policy = AUTH_TABLE_PRIVILEGES.get(table)
            if policy is None:
                failures.append(runtime_role + ": no explicit privilege policy for public." + table)
                continue
            for priv in policy["required"]:
                if not perms.get(priv):
                    failures.append(runtime_role + ": missing required " + priv
                                    + " on public." + table)
            for priv in policy["forbidden"]:
                if perms.get(priv):
                    failures.append(runtime_role + ": must NOT hold " + priv
                                    + " on public." + table)
    if trace_table_privs is not None:
        for table, perms in trace_table_privs.items():
            policy = TRACE_TABLE_PRIVILEGES.get(table)
            if policy is None:
                failures.append(runtime_role + ": no explicit privilege policy for public." + table)
                continue
            for priv in policy["required"]:
                if not perms.get(priv):
                    failures.append(runtime_role + ": missing required " + priv
                                    + " on public." + table)
            for priv in policy["forbidden"]:
                if perms.get(priv):
                    failures.append(runtime_role + ": must NOT hold " + priv
                                    + " on public." + table)
    if append_only_table_privs is not None:
        for table, perms in append_only_table_privs.items():
            for priv in RUNTIME_APPEND_ONLY_PRIVILEGES:
                if not perms.get(priv):
                    failures.append(runtime_role + ": missing required " + priv
                                    + " on public." + table)
            for priv in FORBIDDEN_APPEND_ONLY_PRIVILEGES:
                if perms.get(priv):
                    failures.append(runtime_role + ": must NOT hold " + priv
                                    + " on public." + table)
    if read_only_table_privs is not None:
        for table, perms in read_only_table_privs.items():
            for priv in READ_ONLY_TABLE_PRIVILEGES:
                if not perms.get(priv):
                    failures.append(runtime_role + ": missing required " + priv
                                    + " on public." + table)
            for priv in FORBIDDEN_READ_ONLY_PRIVILEGES:
                if perms.get(priv):
                    failures.append(runtime_role + ": must NOT hold " + priv
                                    + " on public." + table)
    return failures, advisories


def build_plan(runtime_role, admin_role, runtime_password, admin_password,
               runtime_exists, admin_exists, has_memories_table, current_owner=None,
               auth_tables=None, trace_tables=(), append_only_tables=(),
               read_only_tables=(), table_owners=None, function_owners=None,
               database_name=None):
    """Ordered (label, sql, params) plan. No plaintext password ever enters SQL."""
    validate_identifier(runtime_role, "runtime role")
    validate_identifier(admin_role, "admin role")
    if runtime_role == admin_role:
        raise IdentifierError("runtime role and admin role must differ")
    plan = role_statements(admin_role, admin_password, admin_exists)
    plan += role_statements(runtime_role, runtime_password, runtime_exists)
    plan += privilege_statements(runtime_role, admin_role, has_memories_table,
                                 auth_tables=auth_tables, trace_tables=trace_tables,
                                 append_only_tables=append_only_tables,
                                 read_only_tables=read_only_tables,
                                 database_name=database_name)
    plan += ownership_statements(
        runtime_role, admin_role, current_owner, table_owners=table_owners,
        function_owners=function_owners,
    )
    return plan


def print_plan(plan):
    """Print the plan with bind parameters redacted (never log secrets)."""
    print("Planned statements (bind parameters redacted):")
    for label, sql, params in plan:
        redacted = ", ".join(
            "<redacted:" + str(len(str(p))) + " chars>" for p in params)
        print("  - " + label)
        print("      " + sql + (("   [params: " + redacted + "]") if params else ""))


def safe_database_error(error):
    """Return a bounded database error label without exposing server messages.

    Driver exception strings and diagnostic detail can contain SQL fragments,
    object names, connection metadata, or operator-supplied values. Provisioning
    output therefore reports only the exception class and validated SQLSTATE.
    """
    error_type = type(error).__name__
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", error_type):
        error_type = "DatabaseError"
    sqlstate = getattr(error, "pgcode", None) or getattr(error, "sqlstate", None)
    if isinstance(sqlstate, str) and re.fullmatch(r"[0-9A-Z]{5}", sqlstate):
        return error_type + " (SQLSTATE " + sqlstate + ")"
    return error_type


def _connect(dsn):
    import psycopg2  # type: ignore
    validate_postgres_dsn(dsn)
    # Bound bootstrap connection establishment just like migration and runtime
    # connections; unreachable database endpoints must not hang provisioning.
    conn = psycopg2.connect(dsn, connect_timeout=5)
    conn.autocommit = True
    return conn


def _fetchone(cur, sql, params):
    cur.execute(sql, params)
    return cur.fetchone()


def bootstrap_role_conflict(bootstrap_role, migration_role):
    """Explain why the bootstrap credential must not be the migration role."""
    if bootstrap_role and bootstrap_role == migration_role:
        return (
            "Refusing to provision with the bootstrap connection and migration role "
            + repr(migration_role) + " as the same PostgreSQL role. Use a separate "
            "bootstrap/superuser DSN for --database-url and set "
            "SYNAPSE_MIGRATION_DATABASE_URL to the non-superuser migration role DSN."
        )
    return None


def provision(dsn, runtime_role, admin_role, runtime_password, admin_password,
              verify_only=False, skip_verify=False):
    """Apply the plan, then verify the invariant.

    Returns ``(failures, advisories)`` — both empty on success.
    """
    conn = _connect(dsn)
    failures = []
    advisories = []
    try:
        cur = conn.cursor()
        caller_row = _fetchone(cur, "SELECT current_user;", ())
        caller_role = caller_row[0] if caller_row else None
        conflict = None if verify_only else bootstrap_role_conflict(caller_role, admin_role)
        if conflict:
            failures.append(conflict)
            return failures, advisories

        admin_exists = bool(_fetchone(
            cur, "SELECT 1 FROM pg_roles WHERE rolname = %s;", (admin_role,)))
        runtime_exists = bool(_fetchone(
            cur, "SELECT 1 FROM pg_roles WHERE rolname = %s;", (runtime_role,)))
        owner_row = _fetchone(cur, VERIFY_TABLE_OWNER_SQL, ())
        current_owner = owner_row[0] if owner_row else None
        has_table = current_owner is not None

        # Install required extensions BEFORE applying the least-privilege role
        # attributes below. On a clean Compose deployment, DATABASE_URL is the
        # bootstrap superuser; the Synapse admin/migration role is deliberately
        # demoted and cannot install pgvector afterward. On managed databases,
        # operators must install these extensions as a DBA before provisioning.
        if not verify_only:
            role_row = _fetchone(
                cur,
                "SELECT rolsuper FROM pg_roles WHERE rolname = current_user;",
                (),
            )
            caller_is_superuser = bool(role_row[0]) if role_row else False
            for extension in ("vector", "pg_trgm", "pgcrypto"):
                installed = _fetchone(
                    cur, "SELECT 1 FROM pg_extension WHERE extname = %s;", (extension,)
                )
                if installed:
                    continue
                if not caller_is_superuser:
                    failures.append(
                        "required PostgreSQL extension '" + extension
                        + "' is missing; install it as a database superuser/DBA "
                        "before provisioning the non-superuser migration role"
                    )
                    continue
                try:
                    cur.execute("CREATE EXTENSION IF NOT EXISTS " + extension + ";")
                    print("  [ok] installed PostgreSQL extension " + extension)
                except Exception as exc:
                    failures.append(
                        "install PostgreSQL extension '" + extension + "': "
                        + safe_database_error(exc)
                    )
            if failures:
                return failures, advisories

        # Auth-table grants/verification only apply to relations that exist:
        # GRANT/REVOKE/has_table_privilege on a missing table is an error, and
        # the first provisioning run happens BEFORE the migration creates them.
        existing_auth_tables = tuple(
            table for table in AUTH_TABLES + MUTABLE_STATE_TABLES
            if _fetchone(
                cur,
                "SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tablename = %s;",
                (table,)))
        existing_trace_tables = tuple(
            table for table in TRACE_TABLES
            if _fetchone(
                cur,
                "SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tablename = %s;",
                (table,)))

        existing_append_only_tables = tuple(
            table for table in APPEND_ONLY_TABLES
            if _fetchone(
                cur,
                "SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tablename = %s;",
                (table,)))

        existing_read_only_tables = tuple(
            table for table in READ_ONLY_TABLES
            if _fetchone(
                cur,
                "SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tablename = %s;",
                (table,)))
        security_tables = (
            set(existing_auth_tables)
            | set(existing_trace_tables)
            | set(existing_append_only_tables)
            | set(existing_read_only_tables)
        )
        security_table_owners = {}
        for table in sorted(security_tables):
            owner_row = _fetchone(
                cur,
                "SELECT tableowner FROM pg_tables "
                "WHERE schemaname = 'public' AND tablename = %s;",
                (table,),
            )
            if owner_row:
                security_table_owners[table] = owner_row[0]

        receipt_function_owner_row = _fetchone(
            cur, VERIFY_RECEIPT_TRIGGER_FUNCTION_OWNER_SQL, ()
        )
        receipt_function_owners = (
            {"advance_erasure_receipt_head": receipt_function_owner_row[0]}
            if receipt_function_owner_row else {}
        )

        database_row = _fetchone(cur, "SELECT current_database()", ())
        database_name = database_row[0] if database_row else None
        if not isinstance(database_name, str) or not database_name:
            failures.append("could not resolve current PostgreSQL database name")
            return failures, advisories

        plan = build_plan(runtime_role, admin_role, runtime_password, admin_password,
                          runtime_exists, admin_exists, has_table, current_owner,
                          auth_tables=existing_auth_tables,
                          trace_tables=existing_trace_tables,
                          append_only_tables=existing_append_only_tables,
                          read_only_tables=existing_read_only_tables,
                          table_owners=security_table_owners,
                          function_owners=receipt_function_owners,
                          database_name=database_name)
        # NOINHERIT does not block SET ROLE. Remove every direct membership,
        # not merely the configured migration-role membership.
        cur.execute(VERIFY_RUNTIME_MEMBERSHIPS_SQL, (runtime_role,))
        memberships = [row[0] for row in cur.fetchall()]
        plan += membership_revocation_statements(runtime_role, memberships)

        # NOINHERIT does not prevent SET ROLE. The migration role must not be
        # able to assume any additional role, especially a provider/DBA role.
        cur.execute(VERIFY_RUNTIME_MEMBERSHIPS_SQL, (admin_role,))
        admin_memberships = [row[0] for row in cur.fetchall()]
        plan += membership_revocation_statements(admin_role, admin_memberships)

        if not verify_only:
            for label, sql, params in plan:
                try:
                    cur.execute(sql, params)
                    print("  [ok] " + label)
                except Exception as exc:
                    # Ownership transfer is best-effort: FORCE ROW LEVEL SECURITY
                    # already neutralises owner-bypass, and a non-superuser
                    # operator legitimately cannot move ownership.
                    if label.startswith("transfer"):
                        advisories.append(label + ": " + safe_database_error(exc))
                        continue
                    failures.append(label + ": " + safe_database_error(exc))

        if receipt_function_owners:
            receipt_function_owner_row = _fetchone(
                cur, VERIFY_RECEIPT_TRIGGER_FUNCTION_OWNER_SQL, ()
            )
            actual_function_owner = (
                receipt_function_owner_row[0] if receipt_function_owner_row else None
            )
            if actual_function_owner != admin_role:
                failures.append(
                    "public.advance_erasure_receipt_head() owner is "
                    + str(actual_function_owner)
                    + ", expected migration role " + admin_role
                )
            if (
                not receipt_function_owner_row
                or not bool(receipt_function_owner_row[1])
                or list(receipt_function_owner_row[2] or []) != ["search_path=pg_catalog"]
                or bool(receipt_function_owner_row[3])
            ):
                failures.append(
                    "public.advance_erasure_receipt_head() must be SECURITY DEFINER, "
                    "use exactly search_path=pg_catalog, and deny PUBLIC EXECUTE"
                )

        # Once migration v13 has created the private HMAC key store, verify
        # that the application secret matches and the runtime role cannot read it.
        # The first provisioning pass intentionally runs before migrations, so
        # absence is allowed there but never in verify-only mode.
        key_store = _fetchone(
            cur,
            "SELECT pg_catalog.pg_get_userbyid(c.relowner) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'synapse_private' AND c.relname = 'tenant_context_keys' "
            "AND c.relkind = 'r'",
            (),
        )
        if key_store:
            raw_context_key = os.environ.get("SYNAPSE_TENANT_CONTEXT_HMAC_KEY", "").strip()
            if not re.fullmatch(r"[0-9a-fA-F]{64}", raw_context_key):
                failures.append(
                    "SYNAPSE_TENANT_CONTEXT_HMAC_KEY must be configured as 64 hex characters"
                )
            else:
                context_key = bytes.fromhex(raw_context_key)
                actual_owner = key_store[0]
                if actual_owner != admin_role:
                    failures.append(
                        "synapse_private.tenant_context_keys owner is "
                        + str(actual_owner) + ", expected migration role " + admin_role
                    )
                stored = _fetchone(
                    cur,
                    "SELECT hmac_key FROM synapse_private.tenant_context_keys WHERE singleton = TRUE",
                    (),
                )
                if not stored or bytes(stored[0]) != context_key:
                    failures.append("database tenant-context HMAC key does not match configured secret")
                for privilege, object_name in (
                    ("USAGE", "synapse_private"),
                    ("CREATE", "synapse_private"),
                ):
                    granted = _fetchone(
                        cur,
                        "SELECT has_schema_privilege(%s, %s, %s)",
                        (runtime_role, object_name, privilege),
                    )
                    if granted and bool(granted[0]):
                        failures.append("runtime role must not hold " + privilege + " on " + object_name)
                key_read = _fetchone(
                    cur,
                    "SELECT has_table_privilege(%s, %s, 'SELECT')",
                    (runtime_role, "synapse_private.tenant_context_keys"),
                )
                if key_read and bool(key_read[0]):
                    failures.append("runtime role must not read synapse_private.tenant_context_keys")
                verifier = _fetchone(
                    cur,
                    "SELECT p.prosecdef, pg_get_userbyid(p.proowner), "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
                    "has_function_privilege(%s, 'public.synapse_tenant_context_valid(text)', 'EXECUTE') "
                    "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                    "WHERE n.nspname = 'public' AND p.proname = 'synapse_tenant_context_valid' "
                    "AND pg_get_function_identity_arguments(p.oid) = 'p_tenant_id text'",
                    (runtime_role,),
                )
                if (
                    not verifier or not bool(verifier[0])
                    or verifier[1] != admin_role or bool(verifier[2])
                    or not bool(verifier[3])
                ):
                    failures.append(
                        "public.synapse_tenant_context_valid(text) must be SECURITY DEFINER "
                        "and owned by migration role " + admin_role
                    )
        elif verify_only:
            failures.append(
                "signed tenant-context key store is missing; apply schema migration v13 before verification"
            )

        subject_guard = _fetchone(cur, VERIFY_SUBJECT_DELETE_GUARD_SQL, ())
        if subject_guard is None:
            if verify_only:
                failures.append(
                    "subject-attribution DELETE guard is missing; apply schema migration v17 before verification"
                )
            elif has_table:
                advisories.append(
                    "subject-attribution DELETE guard is not installed yet; apply schema migration v17 "
                    "before starting runtime traffic"
                )
        else:
            update_columns = set(subject_guard[5] or ())
            if (
                subject_guard[0] != "A"
                or int(subject_guard[1]) != 31
                or not bool(subject_guard[2])
                or subject_guard[3] != admin_role
                or list(subject_guard[4] or []) != ["search_path=pg_catalog"]
                or update_columns != {"subject_ref", "tombstone_ref"}
                or bool(subject_guard[6])
                or subject_guard[7] != "synapse_guard_subject_memory_attribution"
                or not bool(subject_guard[8])
                or subject_guard[9] != ""
                or not bool(subject_guard[11])
                or not all(
                    fragment in str(subject_guard[10])
                    for fragment in (
                        "IF TG_OP = 'UPDATE' THEN",
                        "NEW.subject_ref IS DISTINCT FROM OLD.subject_ref",
                        "IF TG_OP = 'INSERT' THEN",
                        "app.subject_attribution_signature",
                        "synapse-memory-subject-attribution-insert-v1",
                        "synapse-memory-subject-erasure-delete-v1",
                        "pg_advisory_xact_lock_shared",
                        "pg_advisory_xact_lock",
                        "synapse-memory:subject-inventory:",
                        "subject_erasure_tombstones",
                        "OLD.tenant_id::text",
                        "RETURN OLD",
                    )
                )
            ):
                failures.append(
                    "subject-attribution DELETE guard must be migration-role-owned, "
                    "SECURITY DEFINER, fixed-search-path, ALWAYS enabled, immutable "
                    "for both attribution columns, and not executable by PUBLIC"
                )

        admin_create_database = _fetchone(
            cur,
            "SELECT has_database_privilege(%s, %s, 'CREATE')",
            (admin_role, database_name),
        )
        if not admin_create_database or not bool(admin_create_database[0]):
            failures.append(
                "migration role " + admin_role + " must have CREATE on database "
                + database_name + " to provision the private tenant-context schema"
            )
        runtime_create_database = _fetchone(
            cur,
            "SELECT has_database_privilege(%s, %s, 'CREATE')",
            (runtime_role, database_name),
        )
        if runtime_create_database and bool(runtime_create_database[0]):
            failures.append(
                "runtime role " + runtime_role + " must NOT have CREATE on database "
                + database_name
            )

        if skip_verify:
            return failures, advisories

        # Verify global and public-schema default ACLs. A table-level REVOKE
        # does not prevent future objects from inheriting access from defaults.
        cur.execute(VERIFY_DEFAULT_TABLE_PRIVS_SQL, (admin_role, runtime_role))
        for grantee, privilege, schema_name in cur.fetchall():
            failures.append(
                "future table default ACL grants " + str(privilege) + " to "
                + str(grantee) + " in " + str(schema_name)
            )
        cur.execute(VERIFY_DEFAULT_SEQUENCE_PRIVS_SQL, (admin_role, runtime_role))
        for grantee, privilege, schema_name in cur.fetchall():
            failures.append(
                "future sequence default ACL grants " + str(privilege) + " to "
                + str(grantee) + " in " + str(schema_name)
            )
        cur.execute(
            VERIFY_DEFAULT_FUNCTION_PRIVS_SQL,
            (admin_role, admin_role, runtime_role),
        )
        for grantee, privilege, schema_name in cur.fetchall():
            failures.append(
                "future function default ACL grants " + str(privilege) + " to "
                + str(grantee) + " in " + str(schema_name)
            )

        for role in (runtime_role, admin_role):
            failures += evaluate_role_row(
                role, _fetchone(cur, VERIFY_ROLE_ATTRS_SQL, (role,)))

        cur.execute(VERIFY_RUNTIME_MEMBERSHIPS_SQL, (runtime_role,))
        remaining_memberships = [row[0] for row in cur.fetchall()]
        for granted_role in remaining_memberships:
            failures.append(runtime_role + ": retains unexpected membership in " + granted_role)

        cur.execute(VERIFY_RUNTIME_MEMBERSHIPS_SQL, (admin_role,))
        admin_remaining_memberships = [row[0] for row in cur.fetchall()]
        for granted_role in admin_remaining_memberships:
            failures.append(
                admin_role + ": retains unexpected membership in " + granted_role
                + " (SET ROLE escalation path)"
            )

        if has_table:
            privs = _fetchone(cur, VERIFY_TABLE_PRIVS_SQL, tuple([runtime_role] * 7))
            can_create = bool(_fetchone(
                cur, VERIFY_SCHEMA_PRIVS_SQL, (runtime_role,))[0])
            in_admin = bool(_fetchone(
                cur, VERIFY_MEMBERSHIP_SQL, (runtime_role, admin_role))[0])
            # Verify auth table privileges for the runtime role, for the auth
            # tables that exist (a pre-migration run has none to check).
            auth_table_privs = {}
            for table in existing_auth_tables:
                # Verify per-table privileges and keep ownership with the
                # migration role. Ownership can bypass ordinary GRANT
                # restrictions and permit rewriting API-key/audit controls.
                policy = AUTH_TABLE_PRIVILEGES.get(table)
                if policy is None:
                    failures.append(runtime_role + ": no explicit privilege policy for public." + table)
                    continue
                auth_privs = {}
                for priv in policy["required"] + policy["forbidden"]:
                    row = _fetchone(
                        cur,
                        "SELECT has_table_privilege(%s, %s, %s)",
                        (runtime_role, f"public.{table}", priv),
                    )
                    auth_privs[priv] = bool(row[0]) if row else False
                auth_table_privs[table] = auth_privs
                owner_row = _fetchone(
                    cur,
                    "SELECT tableowner FROM pg_tables "
                    "WHERE schemaname = 'public' AND tablename = %s;",
                    (table,),
                )
                auth_owner = owner_row[0] if owner_row else None
                if auth_owner != admin_role:
                    failures.append(
                        "public." + table + " owner is " + str(auth_owner)
                        + ", expected migration role " + admin_role
                    )

                # A table-level REVOKE does not prove that historical
                # column-level grants were removed. Inspect effective rights,
                # including privileges inherited from PUBLIC.
                if table == "api_keys":
                    column_privileges = (
                        "SELECT", "INSERT", "UPDATE", "REFERENCES"
                    )
                else:
                    column_privileges = ("UPDATE", "REFERENCES")
                privilege_select = ", ".join(
                    "has_column_privilege(%s, %s, a.attname, '" + privilege + "')"
                    for privilege in column_privileges
                )
                cur.execute(
                    "SELECT a.attname, " + privilege_select +
                    " FROM pg_attribute a "
                    "WHERE a.attrelid = %s::regclass "
                    "AND a.attnum > 0 AND NOT a.attisdropped",
                    tuple(
                        value
                        for _ in column_privileges
                        for value in (runtime_role, f"public.{table}")
                    ) + (f"public.{table}",),
                )
                for column_row in cur.fetchall():
                    if any(bool(value) for value in column_row[1:]):
                        failures.append(
                            "runtime role has forbidden column-level privilege(s) on "
                            + "public." + table + "." + str(column_row[0])
                        )

            # v14 function boundary: all auth SECURITY DEFINER entry points
            # must be migration-owned, fixed-search-path, and runtime-executable.
            if set(AUTH_TABLES).issubset(set(existing_auth_tables)):
                auth_functions = (
                    "public.synapse_auth_context_valid(text)",
                    "public.synapse_auth_has_any_keys()",
                    "public.synapse_auth_lookup_key(text)",
                    "public.synapse_auth_list_keys(text)",
                    "public.synapse_auth_create_key(text,text,text,text,text,text,text,text,double precision,double precision,text)",
                    "public.synapse_auth_touch_key(text,double precision)",
                    "public.synapse_auth_revoke_key(text)",
                    "public.synapse_auth_append_unattributed(text,double precision,text,text,text,text)",
                    "public.synapse_auth_prune_audit_logs(text,double precision)",
                )
                for signature in auth_functions:
                    function_row = _fetchone(
                        cur,
                        "SELECT p.prosecdef, pg_get_userbyid(p.proowner), p.proconfig, "
                        "has_function_privilege(%s, p.oid, 'EXECUTE'), "
                        "EXISTS (SELECT 1 FROM aclexplode(COALESCE(p.proacl, "
                        "acldefault('f', p.proowner))) acl "
                        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
                        "FROM pg_proc p WHERE p.oid = to_regprocedure(%s)",
                        (runtime_role, signature),
                    )
                    function_config = function_row[2] if function_row else None
                    if (
                        not function_row or not bool(function_row[0])
                        or function_row[1] != admin_role
                        or list(function_config or []) != ["search_path=pg_catalog"]
                        or not bool(function_row[3])
                        or bool(function_row[4])
                    ):
                        failures.append(
                            signature + " must be SECURITY DEFINER, owned by migration role "
                            + admin_role
                            + ", fixed-search-path, executable by runtime role, and not executable by PUBLIC"
                        )
            elif verify_only:
                failures.append(
                    "auth tables are missing; apply schema migration v14 before runtime-role verification"
                )
            # v18: the strict-attribution switch must be persisted in a
            # migration-owned table and enforced by a runtime-invoked trigger.
            policy_table = _fetchone(
                cur,
                "SELECT pg_get_userbyid(c.relowner) "
                "FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'synapse_private' "
                "AND c.relname = 'subject_attribution_policy' AND c.relkind = 'r'",
                (),
            )
            schema_ledger = _fetchone(
                cur, "SELECT pg_catalog.to_regclass('public.schema_migrations')", ()
            )
            schema_version_row = _fetchone(
                cur,
                "SELECT COALESCE(MAX(version), 0) FROM public.schema_migrations",
                (),
            ) if schema_ledger and schema_ledger[0] else None
            schema_version = int(schema_version_row[0]) if schema_version_row else 0
            if schema_version >= 22:
                run_delete_function = _fetchone(
                    cur,
                    "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
                    "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
                    "FROM pg_catalog.pg_proc p "
                    "WHERE p.oid = pg_catalog.to_regprocedure('public.synapse_delete_agent_run(text,text)')",
                    (runtime_role,),
                )
                if (
                    not run_delete_function or not bool(run_delete_function[0])
                    or run_delete_function[1] != admin_role
                    or list(run_delete_function[2] or []) != ["search_path=pg_catalog"]
                    or not bool(run_delete_function[3]) or bool(run_delete_function[4])
                ):
                    failures.append(
                        "public.synapse_delete_agent_run(text,text) must be migration-owned, "
                        "SECURITY DEFINER, fixed-search-path, runtime-executable, and not executable by PUBLIC"
                    )
            if schema_version >= 20:
                operation_table = _fetchone(
                    cur,
                    "SELECT c.relrowsecurity, c.relforcerowsecurity, "
                    "pg_catalog.pg_get_userbyid(c.relowner), r.rolsuper, r.rolbypassrls "
                    "FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "JOIN pg_catalog.pg_roles r ON r.rolname = %s "
                    "WHERE n.nspname = 'public' AND c.relname = 'auth_key_operations' "
                    "AND c.relkind = 'r'",
                    (admin_role,),
                )
                if (
                    not operation_table or not bool(operation_table[0])
                    or not bool(operation_table[1])
                    or operation_table[2] != admin_role
                    or bool(operation_table[3]) or bool(operation_table[4])
                ):
                    failures.append(
                        "public.auth_key_operations must be migration-owned, "
                        "FORCE RLS protected, and owned by a non-superuser "
                        "without BYPASSRLS"
                    )

                lifecycle_functions = (
                    "public.synapse_auth_lookup_key_operation(text,text,text,text)",
                    "public.synapse_auth_record_key_operation(text,text,text,text,text,text,text,text,text,text,text,text,text,text,double precision,text,text,double precision)",
                    "public.synapse_auth_confirm_key_rotation(text,text,text,text,text,double precision,text,text)",
                    "public.synapse_auth_expire_pending_key_rotation(text,text,text,double precision,text,text)",
                    "public.synapse_auth_purge_expired_key_recovery_secrets(double precision,integer)",
                )
                for signature in lifecycle_functions:
                    function_row = _fetchone(
                        cur,
                        "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), "
                        "p.proconfig, pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
                        "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                        "pg_catalog.acldefault('f', p.proowner))) acl "
                        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
                        "FROM pg_catalog.pg_proc p WHERE p.oid = "
                        "pg_catalog.to_regprocedure(%s)",
                        (runtime_role, signature),
                    )
                    if (
                        not function_row or not bool(function_row[0])
                        or function_row[1] != admin_role
                        or list(function_row[2] or []) != ["search_path=pg_catalog"]
                        or not bool(function_row[3]) or bool(function_row[4])
                    ):
                        failures.append(
                            signature + " must be SECURITY DEFINER, migration-owned, "
                            "fixed-search-path, executable by runtime role, and not "
                            "executable by PUBLIC"
                        )
            if policy_table or schema_version >= 18:
                if not policy_table or policy_table[0] != admin_role:
                    failures.append(
                        "synapse_private.subject_attribution_policy must exist and be "
                        "owned by migration role " + admin_role
                    )
                strict_raw = os.environ.get(
                    "SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION", "false"
                ).strip().lower()
                strict_expected = strict_raw in {"1", "true", "yes", "on"}
                if strict_raw not in {"0", "1", "false", "true", "no", "yes", "off", "on", ""}:
                    failures.append(
                        "SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION must be a boolean value"
                    )
                policy_probe = _fetchone(
                    cur,
                    "SELECT pg_catalog.to_regprocedure("
                    "'public.synapse_subject_attribution_required()')",
                    (),
                )
                if policy_probe and policy_probe[0] and not verify_only:
                    runtime_ident = '"' + runtime_role.replace('"', '""') + '"'
                    cur.execute(
                        "GRANT EXECUTE ON FUNCTION "
                        "public.synapse_subject_attribution_required() TO "
                        + runtime_ident
                    )
                policy_row = _fetchone(
                    cur,
                    "SELECT public.synapse_subject_attribution_required()",
                    (),
                ) if policy_probe and policy_probe[0] else None
                if (
                    not policy_row or not isinstance(policy_row[0], bool)
                    or policy_row[0] != strict_expected
                ):
                    failures.append(
                        "database subject-attribution policy does not match "
                        "SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION"
                    )
                policy_function = _fetchone(
                    cur,
                    "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), "
                    "p.proconfig, has_function_privilege(%s, p.oid, 'EXECUTE'), "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
                    "FROM pg_catalog.pg_proc p "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                    "WHERE n.nspname = 'public' "
                    "AND p.proname = 'synapse_subject_attribution_required' "
                    "AND pg_catalog.pg_get_function_identity_arguments(p.oid) = ''",
                    (runtime_role,),
                )
                if (
                    not policy_function or not bool(policy_function[0])
                    or policy_function[1] != admin_role
                    or list(policy_function[2] or []) != ["search_path=pg_catalog"]
                    or not bool(policy_function[3])
                    or bool(policy_function[4])
                ):
                    failures.append(
                        "subject-attribution policy verifier must be migration-owned, "
                        "fixed-search-path, runtime-executable, and not executable by PUBLIC"
                    )
                policy_read = _fetchone(
                    cur,
                    "SELECT pg_catalog.has_schema_privilege(%s, 'synapse_private', 'USAGE') "
                    "OR pg_catalog.has_schema_privilege(%s, 'synapse_private', 'CREATE') "
                    "OR EXISTS (SELECT 1 FROM pg_catalog.unnest(ARRAY['SELECT','INSERT',"
                    "'UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) AS requested(privilege) "
                    "WHERE pg_catalog.has_table_privilege(%s, "
                    "'synapse_private.subject_attribution_policy', requested.privilege))",
                    (runtime_role, runtime_role, runtime_role),
                ) if policy_table else None
                if policy_read and bool(policy_read[0]):
                    failures.append(
                        "runtime role must have no access to synapse_private.subject_attribution_policy"
                    )
                strict_trigger = _fetchone(
                    cur,
                    "SELECT t.tgenabled, t.tgtype, p.prosecdef, "
                    "pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
                    "p.proname, p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype, "
                    "pg_catalog.pg_get_function_identity_arguments(p.oid), p.prosrc, "
                    "t.tgqual IS NULL "
                    "FROM pg_catalog.pg_trigger t "
                    "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
                    "WHERE n.nspname = 'public' AND c.relname = 'memories' "
                    "AND t.tgname = 'trg_synapse_require_subject_attribution' "
                    "AND NOT t.tgisinternal",
                    (),
                )
                if (
                    not strict_trigger or strict_trigger[0] != "A"
                    or int(strict_trigger[1]) != 7
                    or not bool(strict_trigger[2])
                    or strict_trigger[3] != admin_role
                    or list(strict_trigger[4] or []) != ["search_path=pg_catalog"]
                    or bool(strict_trigger[5])
                    or strict_trigger[6] != "synapse_require_subject_attribution"
                    or not bool(strict_trigger[7])
                    or strict_trigger[8] != ""
                    or not bool(strict_trigger[10])
                    or not all(
                        fragment in str(strict_trigger[9])
                        for fragment in (
                            "FROM synapse_private.subject_attribution_policy",
                            "IF v_strict AND",
                            "NEW.subject_ref IS NULL",
                            "NEW.tombstone_ref IS NULL",
                            "NEW.subject_ref !~",
                            "NEW.tombstone_ref !~",
                            "RAISE EXCEPTION USING ERRCODE = '42501'",
                        )
                    )
                ):
                    failures.append(
                        "database strict-attribution INSERT trigger is missing or weakened"
                    )
            trace_table_privs = {}
            for table in existing_trace_tables:
                trace_privs = {}
                table_policy = TRACE_TABLE_PRIVILEGES.get(table)
                if table_policy is None:
                    failures.append(
                        "no explicit runtime privilege policy for public." + table
                    )
                    continue
                for priv in table_policy["required"] + table_policy["forbidden"]:
                    row = _fetchone(
                        cur,
                        "SELECT has_table_privilege(%s, %s, %s)",
                        (runtime_role, f"public.{table}", priv),
                    )
                    trace_privs[priv] = bool(row[0]) if row else False
                trace_table_privs[table] = trace_privs
                owner_row = _fetchone(
                    cur,
                    "SELECT tableowner FROM pg_tables WHERE schemaname = 'public' AND tablename = %s;",
                    (table,),
                )
                trace_owner = owner_row[0] if owner_row else None
                if trace_owner != admin_role:
                    failures.append(
                        "public." + table + " owner is " + str(trace_owner)
                        + ", expected migration role " + admin_role
                    )

            # Once schema v23 is recorded, the migration-owned scrub function
            # and the UPDATE denial must remain intact during every role check.
            schema_version = 0
            if "schema_migrations" in existing_read_only_tables:
                version_row = _fetchone(
                    cur, "SELECT COALESCE(MAX(version), 0) FROM public.schema_migrations", ()
                )
                schema_version = int(version_row[0]) if version_row else 0
            if schema_version >= 23:
                scrub_function = _fetchone(
                    cur,
                    "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), "
                    "p.proconfig, pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
                    "pg_catalog.has_table_privilege(%s, 'public.agent_run_events', 'UPDATE'), "
                    "pg_catalog.has_schema_privilege(%s, 'synapse_private', 'USAGE'), "
                    "COALESCE((SELECT pg_catalog.has_table_privilege(%s, key_table.oid, 'SELECT') "
                    "FROM pg_catalog.pg_class key_table "
                    "JOIN pg_catalog.pg_namespace private_ns ON private_ns.oid = key_table.relnamespace "
                    "WHERE private_ns.nspname = 'synapse_private' "
                    "AND key_table.relname = 'tenant_context_keys' AND key_table.relkind = 'r'), TRUE), "
                    "p.prosrc "
                    "FROM pg_catalog.pg_proc p "
                    "WHERE p.oid = pg_catalog.to_regprocedure("
                    "'public.synapse_scrub_agent_run_evidence(text,text[],text[])')",
                    (runtime_role, runtime_role, runtime_role, runtime_role),
                )
                scrub_source = scrub_function[8] if scrub_function else ""
                if (
                    not scrub_function
                    or not bool(scrub_function[0])
                    or scrub_function[1] != admin_role
                    or list(scrub_function[2] or []) != ["search_path=pg_catalog"]
                    or not bool(scrub_function[3])
                    or bool(scrub_function[4])
                    or bool(scrub_function[5])
                    or bool(scrub_function[6])
                    or bool(scrub_function[7])
                    or not all(
                        fragment in str(scrub_source)
                        for fragment in (
                            "synapse-memory-subject-erasure-delete-v1",
                            "public.synapse_tenant_context_valid(p_tenant_id)",
                            "synapse-memory:subject-inventory:",
                            "pg_advisory_xact_lock",
                            "FOR UPDATE",
                            "synapse_json_has_duplicate_object_keys",
                            "octet_length(v_event.metadata_json) > 262144",
                            "jsonb_array_elements",
                            "v_remaining_hits",
                            "UPDATE public.agent_run_events",
                        )
                    )
                ):
                    failures.append(
                        "trace evidence scrub function must be migration-owned, "
                        "SECURITY DEFINER, fixed-search-path, runtime-executable, "
                        "non-PUBLIC, and unable to expose its private HMAC key; "
                        "direct runtime UPDATE must be revoked"
                    )

                duplicate_guard = _fetchone(
                    cur,
                    "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), "
                    "p.proconfig, pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), p.prosrc "
                    "FROM pg_catalog.pg_proc p "
                    "WHERE p.oid = pg_catalog.to_regprocedure("
                    "'public.synapse_json_has_duplicate_object_keys(json)')",
                    (runtime_role,),
                )
                duplicate_guard_source = duplicate_guard[5] if duplicate_guard else ""
                if (
                    not duplicate_guard
                    or bool(duplicate_guard[0])
                    or duplicate_guard[1] != admin_role
                    or list(duplicate_guard[2] or []) != ["search_path=pg_catalog"]
                    or bool(duplicate_guard[3])
                    or bool(duplicate_guard[4])
                    or not all(
                        fragment in str(duplicate_guard_source)
                        for fragment in (
                            "pg_catalog.json_each",
                            "pg_catalog.json_array_elements",
                            "v_pair.key = ANY(v_seen_keys)",
                            "v_node_count > 10000",
                        )
                    )
                ):
                    failures.append(
                        "public.synapse_json_has_duplicate_object_keys(json) must be "
                        "migration-owned, SECURITY INVOKER, fixed-search-path, and "
                        "unavailable to PUBLIC and runtime role"
                    )

            if schema_version >= 24:
                metadata_guard = _fetchone(
                    cur, VERIFY_TRACE_METADATA_GUARD_SQL, (runtime_role,)
                )
                metadata_guard_source = metadata_guard[12] if metadata_guard else ""
                if (
                    not metadata_guard
                    or metadata_guard[0] not in {"O", "A"}
                    or int(metadata_guard[1]) != 23
                    or list(metadata_guard[2] or []) != ["metadata_json"]
                    or metadata_guard[3] != admin_role
                    or not bool(metadata_guard[4])
                    or metadata_guard[5] != admin_role
                    or list(metadata_guard[6] or []) != ["search_path=pg_catalog"]
                    or bool(metadata_guard[7])
                    or bool(metadata_guard[8])
                    or metadata_guard[9] != "synapse_validate_agent_run_event_metadata"
                    or not bool(metadata_guard[10])
                    or metadata_guard[11] != ""
                    or not bool(metadata_guard[13])
                    or not all(
                        fragment in str(metadata_guard_source)
                        for fragment in (
                            "session_user::text <>",
                            "session_user::text <> '" + runtime_role + "'",
                            "public.synapse_tenant_context_valid(NEW.tenant_id::text)",
                            "public.synapse_json_has_duplicate_object_keys(v_document)",
                            "pg_catalog.octet_length",
                            "memory_evidence",
                            "FROM public.memories AS m",
                            "m.tenant_id::text = NEW.tenant_id::text",
                            "RETURN NEW",
                        )
                    )
                ):
                    failures.append(
                        "schema v24 agent-run metadata trigger must be enabled, "
                        "migration-owned, fixed-search-path, runtime/PUBLIC-inaccessible, "
                        "and enforce signed tenant/evidence checks"
                    )

            append_only_table_privs = {}
            for table in existing_append_only_tables:
                append_privs = {}
                for priv in RUNTIME_APPEND_ONLY_PRIVILEGES + FORBIDDEN_APPEND_ONLY_PRIVILEGES:
                    row = _fetchone(
                        cur,
                        "SELECT has_table_privilege(%s, %s, %s)",
                        (runtime_role, f"public.{table}", priv),
                    )
                    append_privs[priv] = bool(row[0]) if row else False
                append_only_table_privs[table] = append_privs
                owner_row = _fetchone(
                    cur,
                    "SELECT tableowner FROM pg_tables WHERE schemaname = 'public' AND tablename = %s;",
                    (table,),
                )
                append_owner = owner_row[0] if owner_row else None
                if append_owner != admin_role:
                    failures.append(
                        "public." + table + " owner is " + str(append_owner)
                        + ", expected migration role " + admin_role
                    )
            read_only_table_privs = {}
            for table in existing_read_only_tables:
                read_privs = {}
                for priv in READ_ONLY_TABLE_PRIVILEGES + FORBIDDEN_READ_ONLY_PRIVILEGES:
                    row = _fetchone(
                        cur,
                        "SELECT has_table_privilege(%s, %s, %s)",
                        (runtime_role, f"public.{table}", priv),
                    )
                    read_privs[priv] = bool(row[0]) if row else False
                read_only_table_privs[table] = read_privs
                owner_row = _fetchone(
                    cur,
                    "SELECT tableowner FROM pg_tables WHERE schemaname = 'public' AND tablename = %s;",
                    (table,),
                )
                read_owner = owner_row[0] if owner_row else None
                if read_owner != admin_role:
                    failures.append(
                        "public." + table + " owner is " + str(read_owner)
                        + ", expected migration role " + admin_role
                    )
            priv_failures, priv_advisories = evaluate_privileges(
                runtime_role, privs, can_create, in_admin, current_owner, admin_role,
                auth_table_privs=auth_table_privs,
                trace_table_privs=trace_table_privs,
                append_only_table_privs=append_only_table_privs,
                read_only_table_privs=read_only_table_privs)
            failures += priv_failures
            advisories += priv_advisories
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return failures, advisories


def _configured_embedding_dimension():
    """Resolve the same vector width the engine will use, without calling a model API.

    Explicit SYNAPSE_EMBEDDING_DIMENSION wins. Otherwise use the supported
    provider defaults. A custom sentence-transformer model must set the explicit
    dimension if it is not 384-dimensional.
    """
    explicit = os.environ.get("SYNAPSE_EMBEDDING_DIMENSION", "").strip()
    if explicit:
        try:
            dimension = int(explicit)
        except ValueError as exc:
            raise ValueError("SYNAPSE_EMBEDDING_DIMENSION must be an integer") from exc
    else:
        provider = os.environ.get("SYNAPSE_EMBEDDING_PROVIDER", "gemini").strip().lower()
        model_name = os.environ.get("SYNAPSE_EMBEDDING_MODEL", "all-MiniLM-L6-v2")
        defaults = {
            "gemini": 3072,
            "openai": 1536,
            "sentence-transformers": 384,
            "deterministic": 128,
            "hash": 128,
            "local": 128,
        }
        if provider == "sentence-transformers" and model_name != "all-MiniLM-L6-v2":
            raise ValueError(
                "A custom sentence-transformers model requires explicit "
                "SYNAPSE_EMBEDDING_DIMENSION so schema provisioning matches the model output."
            )
        if provider not in defaults:
            raise ValueError(
                "Cannot infer vector width for embedding provider "
                + repr(provider)
                + "; set SYNAPSE_EMBEDDING_DIMENSION explicitly"
            )
        dimension = defaults[provider]
    if not 1 <= dimension <= 4000:
        raise ValueError(
            "SYNAPSE_EMBEDDING_DIMENSION must be between 1 and 4000 "
            "(pgvector vector/halfvec HNSW limits)"
        )
    return dimension


def validate_migration_role(
    current_user, expected_role, is_superuser, bypass_rls,
    can_create_role=False, can_create_db=False, inherit=False,
    replication=False, memberships=(), *, session_user,
):
    """Require a direct, non-privileged login as the migration role."""
    if session_user != expected_role:
        raise ValueError(
            "Schema migrations must authenticate directly as the configured migration role "
            + repr(expected_role) + "; received session_user " + repr(session_user) + "."
        )
    if current_user != expected_role:
        raise ValueError(
            "Schema migrations must connect as the configured migration role "
            + repr(expected_role) + "; received " + repr(current_user) + "."
        )
    if is_superuser:
        raise ValueError(
            "The schema-migration role must not be a PostgreSQL superuser. "
            "Use the bootstrap DSN only for extensions and role provisioning."
        )
    if bypass_rls:
        raise ValueError(
            "The schema-migration role must not have BYPASSRLS. Use the bootstrap "
            "DSN for privileged extension/role setup, not for schema migrations."
        )
    if can_create_role or can_create_db or inherit or replication:
        raise ValueError(
            "The schema-migration role must be NOCREATEROLE, NOCREATEDB, "
            "NOINHERIT and NOREPLICATION."
        )
    if memberships:
        raise ValueError(
            "The schema-migration role must not be a member of any additional PostgreSQL roles."
        )


def _verify_migration_role(dsn, expected_role):
    """Verify the actual DSN identity before any schema DDL is issued."""
    import psycopg2
    validate_postgres_dsn(dsn)

    with psycopg2.connect(dsn, connect_timeout=5) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT session_user, current_user, r.rolsuper, r.rolbypassrls, "
                "r.rolcreaterole, r.rolcreatedb, r.rolinherit, r.rolreplication, "
                "COALESCE(ARRAY(SELECT granted.rolname "
                "FROM pg_catalog.pg_auth_members membership "
                "JOIN pg_catalog.pg_roles granted ON granted.oid = membership.roleid "
                "WHERE membership.member = r.oid ORDER BY granted.rolname), "
                "ARRAY[]::name[]) "
                "FROM pg_catalog.pg_roles r WHERE r.rolname = current_user;"
            )
            row = cur.fetchone()
    if not row:
        raise RuntimeError("Could not verify the current PostgreSQL migration role.")
    try:
        validate_migration_role(
            row[1], expected_role, bool(row[2]), bool(row[3]),
            bool(row[4]), bool(row[5]), bool(row[6]), bool(row[7]),
            tuple(row[8] or ()), session_user=row[0],
        )
    except ValueError as exc:
        raise RuntimeError(safe_database_error(exc)) from exc


def _apply_migrations(dsn, runtime_role, admin_role):
    """Create/upgrade the complete schema as the migration/admin role.

    This uses the engine's canonical schema initializer so a fresh database
    receives the embedding column at the configured width, an HNSW index whose
    operator class supports that width, full-text search columns/indexes,
    row-level security, and all forward-only migrations. The DML-only runtime
    role is never allowed to run DDL.
    """
    try:
        _sdk = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "sdk", "python")
        if _sdk not in sys.path:
            sys.path.insert(0, _sdk)
        from synapse_memory.core.encryption import FernetEncryptionProvider
        from synapse_memory.core.pgvector_db import PGVectorMemoryStore
        from synapse_memory.core.auth import SecurityManager
    except ImportError as exc:
        print("FAIL cannot import Synapse schema initializer: " + safe_database_error(exc))
        return 2

    encryption_sources = (
        "SYNAPSE_ENCRYPTION_KEYS",
        "SYNAPSE_ENCRYPTION_KEY",
        "SYNAPSE_ENCRYPTION_KEY_B64_FILE",
        "SYNAPSE_KMS_PROVIDER",
    )
    if not any(os.environ.get(name, "").strip() for name in encryption_sources):
        print(
            "FAIL an explicitly managed content-encryption key source is required "
            "for schema provisioning."
        )
        return 2

    configured_admin_role = os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "").strip()
    if configured_admin_role and configured_admin_role != admin_role:
        print(
            "FAIL SYNAPSE_DB_ADMIN_ROLE does not match the provisioned migration role "
            + admin_role
        )
        return 2
    os.environ["SYNAPSE_DB_ADMIN_ROLE"] = admin_role

    configured_runtime_role = os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "").strip()
    if configured_runtime_role and configured_runtime_role != runtime_role:
        print(
            "FAIL SYNAPSE_DB_RUNTIME_ROLE does not match the provisioned runtime role "
            + runtime_role
        )
        return 2
    os.environ["SYNAPSE_DB_RUNTIME_ROLE"] = runtime_role

    try:
        # Validate identity/privileges before connecting any schema initializer;
        # a misconfigured migration DSN must never silently run DDL as postgres.
        _verify_migration_role(dsn, admin_role)
        dimension = _configured_embedding_dimension()
        store = PGVectorMemoryStore(
            connection_string=dsn,
            dimension=dimension,
            fail_closed=True,
            apply_schema=True,
            admin_role=admin_role,
            runtime_role=runtime_role,
            encryption_provider=FernetEncryptionProvider(),
        )
        if not store.is_connected:
            print("FAIL PostgreSQL store did not connect after schema initialization.")
            return 1
        print(
            "Engine schema initialized and migrations applied "
            "(embedding dimension=" + str(dimension) + ")."
        )
    except Exception as exc:
        print("FAIL engine schema initialization failed: " + safe_database_error(exc))
        return 1

    # Auth tables are owned by the migration/admin role and must exist before
    # the engine starts with apply_schema=false and the runtime DML-only role.
    try:
        SecurityManager(
            connection_string=dsn,
            fail_closed=True,
        )
    except Exception as exc:
        print("FAIL auth schema provisioning failed: " + safe_database_error(exc))
        return 1
    print("Auth schema (api_keys / audit log) provisioned as the admin role.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Provision least-privilege SynapseMemory PostgreSQL roles (P0-5)")
    parser.add_argument("--database-url",
                        default=os.environ.get("SYNAPSE_BOOTSTRAP_DATABASE_URL")
                        or os.environ.get("DATABASE_URL")
                        or os.environ.get("SYNAPSE_ADMIN_DATABASE_URL") or "",
                        help="Bootstrap/superuser DSN used only to install extensions and provision roles")
    parser.add_argument("--runtime-role",
                        default=os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app"))
    parser.add_argument("--admin-role",
                        default=os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin"))
    parser.add_argument("--runtime-password",
                        default=os.environ.get("SYNAPSE_APP_DB_PASSWORD", ""))
    parser.add_argument("--admin-password",
                        default=os.environ.get("SYNAPSE_ADMIN_DB_PASSWORD", ""))
    parser.add_argument("--dry-run", action="store_true",
                        help="print the plan and exit without touching the database")
    parser.add_argument("--verify-only", action="store_true",
                        help="change nothing; only check the invariant")
    parser.add_argument("--skip-verify", action="store_true",
                        help="apply the plan but skip the post-provision check")
    parser.add_argument("--apply-migrations", action="store_true",
                        help="after provisioning, apply schema with "
                             "$SYNAPSE_MIGRATION_DATABASE_URL as the non-superuser "
                             "migration role; required for a clean database (F-04)")
    args = parser.parse_args(argv)

    try:
        validate_identifier(args.runtime_role, "runtime role")
        validate_identifier(args.admin_role, "admin role")
    except IdentifierError as exc:
        print("FAIL " + safe_database_error(exc))
        return 1

    if args.dry_run:
        try:
            plan = build_plan(
                args.runtime_role, args.admin_role,
                args.runtime_password, args.admin_password,
                runtime_exists=True, admin_exists=True,
                has_memories_table=True, current_owner=args.runtime_role)
        except IdentifierError as exc:
            print("FAIL " + safe_database_error(exc))
            return 1
        print("== SynapseMemory DB role provisioning (dry run) ==")
        print_plan(plan)
        return 0

    if not args.database_url:
        print("No bootstrap database URL configured; nothing to provision. "
              "Set SYNAPSE_BOOTSTRAP_DATABASE_URL (or --database-url) and re-run.")
        return 2
    try:
        import psycopg2  # noqa: F401
    except ImportError:
        print("psycopg2 is not installed; cannot provision. "
              "Install with: pip install 'synapse-memory-engine[pgvector]'")
        return 2

    if not args.verify_only:
        if not args.runtime_password:
            print("FAIL SYNAPSE_APP_DB_PASSWORD / --runtime-password is required.")
            return 2
        if not args.admin_password:
            print("FAIL SYNAPSE_ADMIN_DB_PASSWORD / --admin-password is required.")
            return 2
    if args.apply_migrations and not os.environ.get("SYNAPSE_MIGRATION_DATABASE_URL", "").strip():
        print(
            "FAIL SYNAPSE_MIGRATION_DATABASE_URL is required for --apply-migrations. "
            "It must connect as the distinct non-superuser migration role; do not run "
            "schema migrations through the bootstrap/superuser DSN."
        )
        return 2

    print("== SynapseMemory DB role provisioning ==")
    failures, advisories = provision(
        args.database_url, args.runtime_role, args.admin_role,
        args.runtime_password, args.admin_password,
        verify_only=args.verify_only, skip_verify=args.skip_verify)

    for item in advisories:
        print("  [warn] " + item)
    if failures:
        print("VERIFICATION FAILED (" + str(len(failures)) + " problem(s)):")
        for item in failures:
            print("  - " + item)
        return 1
    if args.skip_verify:
        print("VERIFICATION SKIPPED: provisioning is unverified; refusing a success exit.")
        return 1
    if args.verify_only:
        print("Invariant holds: " + args.runtime_role + " is a NON-owner, "
              "NOBYPASSRLS, NOSUPERUSER, DML-only role.")
    else:
        print("Provisioned and verified: " + args.runtime_role + " is a NON-owner, "
              "NOBYPASSRLS, NOSUPERUSER, DML-only role.")
        if args.apply_migrations:
            migration_dsn = os.environ["SYNAPSE_MIGRATION_DATABASE_URL"].strip()
            rc = _apply_migrations(migration_dsn, args.runtime_role, args.admin_role)
            if rc != 0:
                return rc
            # Re-apply the grants: migrations just created the tables AS THE
            # ADMIN ROLE, after the first grant pass ran, so the runtime role
            # would have no privileges on them. This second pass is what makes a
            # fresh deployment able to query on its very first request.
            print("Re-applying runtime grants on the migrated schema...")
            failures, advisories = provision(
                args.database_url, args.runtime_role, args.admin_role,
                args.runtime_password, args.admin_password,
                verify_only=False, skip_verify=args.skip_verify)
            for item in advisories:
                print("  [warn] " + item)
            if failures:
                print("VERIFICATION FAILED (" + str(len(failures)) + " problem(s)):")
                for item in failures:
                    print("  - " + item)
                return 1
        print("Next: start the engine with SYNAPSE_APPLY_DB_SCHEMA=false and the "
              "runtime-role DATABASE_URL.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
