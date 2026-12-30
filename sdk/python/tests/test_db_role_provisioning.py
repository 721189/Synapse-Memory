"""Offline regression tests for least-privilege DB role provisioning (P0-5).

These run with NO database server. They lock down the security contract of
``scripts/provision_db_roles.py`` so a future edit cannot silently:

  * drop ``NOBYPASSRLS`` / ``NOSUPERUSER`` from the runtime role attributes,
  * hand the runtime role ownership of the ``memories`` table,
  * widen grants beyond tenant-scoped DML,
  * leak a password into SQL text or ``--dry-run`` output,
  * accept an identifier that could break out of its SQL context.

The live proof — cross-tenant denial performed by the real non-owner runtime role
— lives in ``tests/test_pgvector_integration.py::TestRuntimeRoleIsolation`` and
runs in CI against a pgvector container.
"""

import importlib.util
import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
SCRIPT = os.path.join(ROOT, "scripts", "provision_db_roles.py")

RUNTIME = "synapse_app"
ADMIN = "synapse_admin"


def load_module():
    spec = importlib.util.spec_from_file_location("provision_db_roles", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestProvisioningContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()
        # Worst case for the invariant: both roles already exist and the runtime
        # role currently OWNS the table (i.e. it was created by an older release).
        cls.plan = cls.mod.build_plan(
            RUNTIME, ADMIN, "runtime-pw", "admin-pw",
            runtime_exists=True, admin_exists=True,
            has_memories_table=True, current_owner=RUNTIME)

    def test_runtime_verifier_checks_v24_trace_metadata_guard(self):
        sql = self.mod.VERIFY_TRACE_METADATA_GUARD_SQL
        for required in (
            "trg_agent_run_event_metadata_guard",
            "agent_run_events",
            "t.tgenabled",
            "t.tgtype",
            "p.prosecdef",
            "p.proconfig",
            "has_function_privilege",
            "aclexplode",
        ):
            self.assertIn(required, sql)

    def test_script_and_module_load(self):
        self.assertTrue(os.path.isfile(SCRIPT))
        self.assertTrue(hasattr(self.mod, "main"))
        self.assertEqual(self.mod.RUNTIME_TABLE_PRIVILEGES,
                         ("SELECT", "INSERT", "UPDATE", "DELETE"))

    def test_bootstrap_and_migration_roles_must_be_distinct(self):
        self.assertIsNone(self.mod.bootstrap_role_conflict("postgres", ADMIN))
        self.assertIsNotNone(self.mod.bootstrap_role_conflict(ADMIN, ADMIN))

    def test_migrations_require_the_configured_non_superuser_role(self):
        validate = self.mod.validate_migration_role
        validate(ADMIN, ADMIN, False, False, session_user=ADMIN)
        with self.assertRaisesRegex(ValueError, "authenticate directly"):
            validate(ADMIN, ADMIN, False, False, session_user="postgres")
        with self.assertRaisesRegex(ValueError, "received"):
            validate(
                "postgres", ADMIN, True, True, session_user=ADMIN
            )
        with self.assertRaisesRegex(ValueError, "must not be a PostgreSQL superuser"):
            validate(ADMIN, ADMIN, True, False, session_user=ADMIN)
        with self.assertRaisesRegex(ValueError, "must not have BYPASSRLS"):
            validate(ADMIN, ADMIN, False, True, session_user=ADMIN)
        with self.assertRaisesRegex(ValueError, "NOCREATEROLE"):
            validate(ADMIN, ADMIN, False, False, can_create_role=True, session_user=ADMIN)
        with self.assertRaisesRegex(ValueError, "NOCREATEDB"):
            validate(ADMIN, ADMIN, False, False, can_create_db=True, session_user=ADMIN)
        with self.assertRaisesRegex(ValueError, "NOINHERIT"):
            validate(ADMIN, ADMIN, False, False, inherit=True, session_user=ADMIN)
        with self.assertRaisesRegex(ValueError, "NOREPLICATION"):
            validate(ADMIN, ADMIN, False, False, replication=True, session_user=ADMIN)
        with self.assertRaisesRegex(ValueError, "member of any additional"):
            validate(ADMIN, ADMIN, False, False, memberships=("pg_monitor",), session_user=ADMIN)

    def test_migration_preflight_rejects_superuser_login_acting_as_admin_role(self):
        class FakeCursor:
            def __init__(self):
                self.query = ""

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, query):
                self.query = query

            def fetchone(self):
                # Model a privileged authenticated login whose startup role
                # option changed current_user to the safe migration role.
                return (
                    "postgres", ADMIN,
                    False, False, False, False, False, False, [],
                )

        class FakeConnection:
            def __init__(self):
                self.fake_cursor = FakeCursor()

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def cursor(self):
                return self.fake_cursor

        connection = FakeConnection()
        fake_driver = SimpleNamespace(
            connect=lambda *_args, **_kwargs: connection
        )
        with patch.dict(sys.modules, {"psycopg2": fake_driver}):
            with patch.dict(os.environ, {"SYNAPSE_REQUIRE_DB_TLS": "false"}):
                with self.assertRaises(RuntimeError):
                    self.mod._verify_migration_role(
                        "postgresql://migration:secret@localhost:5432/synapse_test",
                        ADMIN,
                    )
        self.assertIn("SELECT session_user, current_user", connection.fake_cursor.query)

    def test_runtime_role_attributes_exclude_superuser_and_bypassrls(self):
        attrs = self.mod.LEAST_PRIVILEGE_ATTRS
        tokens = attrs.split()
        for required in ("NOSUPERUSER", "NOBYPASSRLS", "NOCREATEROLE",
                         "NOCREATEDB", "NOINHERIT", "NOREPLICATION", "LOGIN"):
            self.assertIn(required, tokens)
        # The dangerous attributes must never appear as grants.
        for forbidden in ("SUPERUSER", "BYPASSRLS", "CREATEROLE", "CREATEDB",
                          "REPLICATION", "INHERIT"):
            self.assertNotIn(forbidden, tokens)

    def test_plan_never_grants_ownership_to_the_runtime_role(self):
        for label, sql, _params in self.plan:
            self.assertNotIn('OWNER TO "' + RUNTIME + '"', sql)
        ownership = [sql for label, sql, _p in self.plan if "OWNER TO" in sql]
        self.assertEqual(len(ownership), 1)
        self.assertIn('OWNER TO "' + ADMIN + '"', ownership[0])
        self.assertEqual(self.mod.ownership_statements(ADMIN, ADMIN, ADMIN), [])
        self.assertEqual(self.mod.ownership_statements(RUNTIME, ADMIN, "some_other"), [])

    def test_all_existing_public_tables_are_revoked_before_explicit_grants(self):
        plan = self.mod.build_plan(
            RUNTIME, ADMIN, "runtime-pw", "admin-pw",
            runtime_exists=True, admin_exists=True,
            has_memories_table=True, current_owner=ADMIN,
            auth_tables=("api_keys", "auth_audit_logs"),
            trace_tables=self.mod.TRACE_TABLES,
            append_only_tables=("erasure_receipt_heads", "erasure_receipts",
                                 "subject_erasure_tombstones", "subject_ref_key_bindings"),
            read_only_tables=("schema_migrations",),
        )
        statements = [sql for _label, sql, _params in plan]
        revoke_tables = "REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM \"synapse_app\""
        revoke_sequences = "REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM \"synapse_app\""
        self.assertIn(revoke_tables, statements)
        self.assertIn(revoke_sequences, statements)
        self.assertLess(statements.index(revoke_tables), statements.index(
            'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.memories TO "synapse_app"'
        ))

    def test_schema_migrations_is_read_only_for_runtime(self):
        plan = self.mod.build_plan(
            RUNTIME, ADMIN, "runtime-pw", "admin-pw",
            runtime_exists=True, admin_exists=True,
            has_memories_table=True, current_owner=ADMIN,
            read_only_tables=("schema_migrations",),
        )
        statements = [sql for _label, sql, _params in plan]
        self.assertIn(
            'GRANT SELECT ON TABLE public.schema_migrations TO "synapse_app"',
            statements,
        )
        self.assertIn(
            'REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER '
            'ON TABLE public.schema_migrations FROM "synapse_app"',
            statements,
        )
        self.assertNotIn(
            'GRANT SELECT, INSERT ON TABLE public.schema_migrations TO "synapse_app"',
            statements,
        )

    def test_runtime_grants_are_tenant_scoped_dml_only(self):
        dml = [sql for _l, sql, _p in self.plan
               if sql.startswith("GRANT ") and "TABLE public.memories" in sql]
        self.assertEqual(len(dml), 1)
        self.assertEqual(
            dml[0],
            'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.memories '
            'TO "synapse_app"')
        joined = " ".join(sql for _l, sql, _p in self.plan)
        self.assertNotIn("GRANT ALL", joined)
        self.assertNotIn("TRUNCATE ON TABLE public.memories TO", joined)
        self.assertIn("REVOKE ALL PRIVILEGES ON TABLE public.memories", joined)
        self.assertIn("REVOKE TRUNCATE ON TABLE public.memories", joined)
        self.assertIn("REVOKE CREATE ON SCHEMA public", joined)
        self.assertIn("GRANT USAGE ON SCHEMA public", joined)

    def test_auth_tables_use_function_only_key_access_and_append_only_audit(self):
        plan = self.mod.build_plan(
            RUNTIME, ADMIN, "runtime-pw", "admin-pw",
            runtime_exists=True, admin_exists=True,
            has_memories_table=True, current_owner=ADMIN,
            auth_tables=("api_keys", "auth_audit_logs"),
        )
        statements = [sql for _label, sql, _params in plan]
        self.assertIn(
            'REVOKE ALL PRIVILEGES ON TABLE public.api_keys FROM "synapse_app"',
            statements,
        )
        self.assertNotIn(
            'GRANT SELECT, INSERT, UPDATE ON TABLE public.api_keys TO "synapse_app"',
            statements,
        )
        self.assertIn(
            'GRANT SELECT, INSERT ON TABLE public.auth_audit_logs TO "synapse_app"',
            statements,
        )
        self.assertIn(
            'REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE public.auth_audit_logs FROM "synapse_app"',
            statements,
        )
        self.assertIn(
            'REVOKE SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE public.api_keys FROM "synapse_app"',
            statements,
        )

    def test_auth_table_privilege_evaluator_requires_no_direct_key_access(self):
        auth_privs = {
            "api_keys": {
                "SELECT": False, "INSERT": False, "UPDATE": False, "DELETE": False,
                "TRUNCATE": False, "REFERENCES": False, "TRIGGER": False,
            },
            "auth_audit_logs": {
                "SELECT": True, "INSERT": True, "UPDATE": False, "DELETE": False,
                "TRUNCATE": False, "REFERENCES": False, "TRIGGER": False,
            },
        }
        failures, _ = self.mod.evaluate_privileges(
            RUNTIME, (True, True, True, True, False, False, False),
            can_create_schema=False, runtime_in_admin=False,
            owner=ADMIN, admin_role=ADMIN, auth_table_privs=auth_privs,
        )
        self.assertEqual(failures, [])

        auth_privs["api_keys"]["SELECT"] = True
        failures, _ = self.mod.evaluate_privileges(
            RUNTIME, (True, True, True, True, False, False, False),
            can_create_schema=False, runtime_in_admin=False,
            owner=ADMIN, admin_role=ADMIN, auth_table_privs=auth_privs,
        )
        self.assertIn(
            "must NOT hold SELECT on public.api_keys", " | ".join(failures)
        )

    def test_trace_tables_get_explicit_privileges_when_present(self):
        plan = self.mod.build_plan(
            RUNTIME, ADMIN, "runtime-pw", "admin-pw",
            runtime_exists=True, admin_exists=True,
            has_memories_table=True, current_owner=ADMIN,
            auth_tables=("api_keys", "auth_audit_logs"),
            trace_tables=self.mod.TRACE_TABLES,
        )
        statements = [sql for _label, sql, _params in plan]
        for table in self.mod.TRACE_TABLES:
            policy = self.mod.TRACE_TABLE_PRIVILEGES[table]
            self.assertIn(
                f'REVOKE ALL PRIVILEGES ON TABLE public.{table} FROM "{RUNTIME}"',
                statements,
            )
            if policy["required"]:
                self.assertIn(
                    "GRANT " + ", ".join(policy["required"])
                    + f' ON TABLE public.{table} TO "{RUNTIME}"',
                    statements,
                )
            if policy["forbidden"]:
                self.assertIn(
                    "REVOKE " + ", ".join(policy["forbidden"])
                    + f' ON TABLE public.{table} FROM "{RUNTIME}"',
                    statements,
                )

    def test_trace_events_are_append_only_for_runtime(self):
        plan = self.mod.build_plan(
            RUNTIME, ADMIN, "runtime-pw", "admin-pw",
            runtime_exists=True, admin_exists=True,
            has_memories_table=True, current_owner=ADMIN,
            trace_tables=self.mod.TRACE_TABLES,
        )
        statements = [sql for _label, sql, _params in plan]
        self.assertIn(
            f'GRANT SELECT, INSERT ON TABLE public.agent_run_events TO "{RUNTIME}"',
            statements,
        )
        self.assertIn(
            f'REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER '
            f'ON TABLE public.agent_run_events FROM "{RUNTIME}"',
            statements,
        )
        self.assertIn(
            f'GRANT SELECT, INSERT, UPDATE ON TABLE public.agent_runs TO "{RUNTIME}"',
            statements,
        )
        self.assertNotIn(
            f'GRANT SELECT, INSERT, UPDATE ON TABLE public.agent_run_events TO "{RUNTIME}"',
            statements,
        )

    def test_future_objects_default_deny_runtime_and_public(self):
        plan = self.mod.build_plan(
            RUNTIME, ADMIN, "runtime-pw", "admin-pw",
            runtime_exists=True, admin_exists=True,
            has_memories_table=False, current_owner=None,
            auth_tables=(), trace_tables=(), append_only_tables=(),
        )
        default_privileges = [
            sql for _label, sql, _params in plan
            if "ALTER DEFAULT PRIVILEGES" in sql
        ]
        self.assertEqual(len(default_privileges), 12)
        table_acl = [sql for sql in default_privileges if "ON TABLES" in sql]
        sequence_acl = [sql for sql in default_privileges if "ON SEQUENCES" in sql]
        function_acl = [sql for sql in default_privileges if "ON FUNCTIONS" in sql]
        self.assertEqual(len(table_acl), 4)
        self.assertEqual(len(sequence_acl), 4)
        self.assertEqual(len(function_acl), 4)
        self.assertTrue(all("REVOKE ALL ON TABLES" in sql for sql in table_acl))
        self.assertTrue(all("REVOKE ALL ON SEQUENCES" in sql for sql in sequence_acl))
        self.assertTrue(
            all("REVOKE EXECUTE ON FUNCTIONS" in sql for sql in function_acl)
        )
        self.assertTrue(all("GRANT" not in sql for sql in default_privileges))
        self.assertTrue(any(f'FROM "{RUNTIME}"' in sql for sql in default_privileges))
        self.assertTrue(any("FROM PUBLIC" in sql for sql in default_privileges))
        self.assertTrue(any("IN SCHEMA public" not in sql for sql in default_privileges))
        self.assertTrue(any("IN SCHEMA public" in sql for sql in default_privileges))

    def test_receipt_tables_get_append_only_and_chain_head_grants(self):
        plan = self.mod.build_plan(
            RUNTIME, ADMIN, "runtime-pw", "admin-pw",
            runtime_exists=True, admin_exists=True,
            has_memories_table=True, current_owner=ADMIN,
            auth_tables=(),
            append_only_tables=("erasure_receipt_heads", "erasure_receipts", "subject_erasure_tombstones", "subject_ref_key_bindings"),
        )
        statements = [sql for _label, sql, _params in plan]
        self.assertIn(
            'GRANT SELECT, INSERT ON TABLE public.erasure_receipt_heads TO "synapse_app"',
            statements,
        )
        self.assertIn(
            'REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE public.erasure_receipt_heads FROM "synapse_app"',
            statements,
        )
        self.assertIn(
            'GRANT SELECT, INSERT ON TABLE public.erasure_receipts TO "synapse_app"',
            statements,
        )
        self.assertIn(
            'REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE public.erasure_receipts FROM "synapse_app"',
            statements,
        )
        self.assertIn(
            'GRANT SELECT, INSERT ON TABLE public.subject_erasure_tombstones TO "synapse_app"',
            statements,
        )
        self.assertIn(
            'GRANT SELECT, INSERT ON TABLE public.subject_ref_key_bindings TO "synapse_app"',
            statements,
        )
        self.assertIn(
            'REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER ON TABLE public.subject_ref_key_bindings FROM "synapse_app"',
            statements,
        )

    def test_database_create_for_private_schema_is_migration_role_only(self):
        plan = self.mod.build_plan(
            RUNTIME, ADMIN, "runtime-pw", "admin-pw",
            runtime_exists=True, admin_exists=True,
            has_memories_table=True, current_owner=ADMIN,
            database_name="synapse_test",
        )
        statements = [sql for _label, sql, _params in plan]
        self.assertIn(
            'GRANT CREATE ON DATABASE "synapse_test" TO "synapse_admin"',
            statements,
        )
        self.assertIn(
            'REVOKE CREATE ON DATABASE "synapse_test" FROM "synapse_app"',
            statements,
        )
        self.assertNotIn(
            'GRANT CREATE ON DATABASE "synapse_test" TO "synapse_app"',
            statements,
        )

    def test_migration_role_may_create_objects_but_runtime_may_not(self):
        for label, sql, _p in self.plan:
            if "GRANT CREATE" in sql:
                self.assertIn('"synapse_admin"', sql, label)
                self.assertNotIn('"synapse_app"', sql, label)
        joined = " ".join(sql for _l, sql, _p in self.plan)
        self.assertIn('GRANT CREATE ON SCHEMA public TO "synapse_admin"', joined)
        self.assertIn('REVOKE CREATE ON SCHEMA public FROM "synapse_app"', joined)

    def test_plan_only_touches_the_two_declared_roles(self):
        joined = " ".join(sql for _l, sql, _p in self.plan)
        self.assertIn('"synapse_app"', joined)
        self.assertIn('"synapse_admin"', joined)
        for other in ('"public_reader"', '"postgres"', 'PUBLIC;'):
            self.assertNotIn(other, joined)
        # Runtime must not be able to inherit the admin role.
        self.assertIn('REVOKE "synapse_admin" FROM "synapse_app"', joined)

    def test_security_table_ownership_moves_auth_and_erasure_ledgers_to_admin(self):
        statements = self.mod.ownership_statements(
            RUNTIME,
            ADMIN,
            current_owner=None,
            table_owners={
                "api_keys": RUNTIME,
                "auth_audit_logs": RUNTIME,
                "erasure_receipt_heads": RUNTIME,
                "erasure_receipts": "legacy_migration",
                "subject_erasure_tombstones": ADMIN,
                "agent_run_events": RUNTIME,
            },
            function_owners={"advance_erasure_receipt_head": "legacy_migration"},
        )
        sql = [statement[1] for statement in statements]
        self.assertIn(
            'ALTER TABLE public."api_keys" OWNER TO "synapse_admin"',
            sql,
        )
        self.assertIn(
            'ALTER TABLE public."auth_audit_logs" OWNER TO "synapse_admin"',
            sql,
        )
        self.assertIn(
            'ALTER TABLE public."erasure_receipt_heads" OWNER TO "synapse_admin"',
            sql,
        )
        self.assertIn(
            'ALTER TABLE public."erasure_receipts" OWNER TO "synapse_admin"',
            sql,
        )
        self.assertNotIn(
            'ALTER TABLE public."subject_erasure_tombstones" OWNER TO "synapse_admin"',
            sql,
        )
        self.assertIn(
            'ALTER FUNCTION public."advance_erasure_receipt_head"() OWNER TO "synapse_admin"',
            sql,
        )

    def test_build_plan_accepts_security_table_owner_inventory(self):
        plan = self.mod.build_plan(
            RUNTIME, ADMIN, "runtime-pw", "admin-pw",
            runtime_exists=True, admin_exists=True,
            has_memories_table=True, current_owner=ADMIN,
            auth_tables=("api_keys", "auth_audit_logs"),
            trace_tables=("agent_runs", "agent_run_events"),
            append_only_tables=(
                "erasure_receipt_heads", "erasure_receipts", "subject_erasure_tombstones"
            ),
            table_owners={
                "auth_audit_logs": RUNTIME,
                "erasure_receipt_heads": RUNTIME,
                "agent_run_events": RUNTIME,
                "erasure_receipts": RUNTIME,
            },
            function_owners={"advance_erasure_receipt_head": "legacy_migration"},
        )
        ownership = [sql for _label, sql, _params in plan if " OWNER TO " in sql]
        self.assertEqual(len(ownership), 5)
        self.assertTrue(all('"synapse_admin"' in sql for sql in ownership))

    def test_runtime_membership_revocation_covers_non_admin_roles(self):
        statements = self.mod.membership_revocation_statements(
            RUNTIME, ("synapse_admin", "reporting_reader", "ops_operator")
        )
        sql = [item[1] for item in statements]
        self.assertIn('REVOKE "reporting_reader" FROM "synapse_app"', sql)
        self.assertIn('REVOKE "ops_operator" FROM "synapse_app"', sql)
        self.assertIn('REVOKE "synapse_admin" FROM "synapse_app"', sql)

    def test_migration_role_membership_revocation_blocks_set_role_escalation(self):
        statements = self.mod.membership_revocation_statements(
            ADMIN, ("pg_read_all_data", "pg_monitor")
        )
        sql = [item[1] for item in statements]
        self.assertIn('REVOKE "pg_read_all_data" FROM "synapse_admin"', sql)
        self.assertIn('REVOKE "pg_monitor" FROM "synapse_admin"', sql)

    def test_membership_verification_checks_all_direct_grants(self):
        self.assertIn("pg_auth_members", self.mod.VERIFY_RUNTIME_MEMBERSHIPS_SQL)
        self.assertIn("WHERE member.rolname = %s", self.mod.VERIFY_RUNTIME_MEMBERSHIPS_SQL)

    def test_default_acl_verification_checks_runtime_and_public(self):
        table_sql = self.mod.VERIFY_DEFAULT_TABLE_PRIVS_SQL
        self.assertIn("pg_default_acl", table_sql)
        self.assertIn("aclexplode", table_sql)
        self.assertIn("acl.grantee = 0", table_sql)
        self.assertIn("defaclnamespace = 0", table_sql)
        self.assertIn("n.nspname = 'public'", table_sql)

        sequence_sql = self.mod.VERIFY_DEFAULT_SEQUENCE_PRIVS_SQL
        self.assertIn("pg_default_acl", sequence_sql)
        self.assertIn("acldefault('S', d.defaclrole)", sequence_sql)
        self.assertIn("acl.grantee = 0", sequence_sql)

        function_sql = self.mod.VERIFY_DEFAULT_FUNCTION_PRIVS_SQL
        self.assertIn("pg_default_acl", function_sql)
        self.assertIn("acldefault('f', owner.oid)", function_sql)
        self.assertIn("d.defaclobjtype = 'f'", function_sql)
        self.assertIn("acl.grantee = 0", function_sql)

    def test_passwords_never_appear_in_sql_text(self):
        for label, sql, params in self.plan:
            self.assertNotIn("runtime-pw", sql, label)
            self.assertNotIn("admin-pw", sql, label)
            self.assertNotIn("PASSWORD '", sql, label)
            if "PASSWORD" in sql:
                self.assertIn("%s", sql, label)
                self.assertTrue(params, label)

    def test_database_error_output_never_exposes_driver_message(self):
        class FakeDatabaseError(Exception):
            pgcode = "42501"

        error = FakeDatabaseError("password=do-not-print; SQL: DROP TABLE secrets")
        rendered = self.mod.safe_database_error(error)
        self.assertEqual(rendered, "FakeDatabaseError (SQLSTATE 42501)")
        self.assertNotIn("do-not-print", rendered)
        self.assertNotIn("DROP TABLE", rendered)

    def test_database_error_without_sqlstate_reports_only_exception_type(self):
        class FakeDatabaseError(Exception):
            pass

        rendered = self.mod.safe_database_error(
            FakeDatabaseError("connection credentials must not appear in logs")
        )
        self.assertEqual(rendered, "FakeDatabaseError")
        self.assertNotIn("password", rendered)
        self.assertNotIn("postgresql://", rendered)

    def test_verification_sql_covers_the_invariants(self):
        self.assertIn("rolsuper", self.mod.VERIFY_ROLE_ATTRS_SQL)
        self.assertIn("rolbypassrls", self.mod.VERIFY_ROLE_ATTRS_SQL)
        self.assertIn("rolcreaterole", self.mod.VERIFY_ROLE_ATTRS_SQL)
        self.assertIn("rolcreatedb", self.mod.VERIFY_ROLE_ATTRS_SQL)
        self.assertIn("rolinherit", self.mod.VERIFY_ROLE_ATTRS_SQL)
        self.assertIn("rolreplication", self.mod.VERIFY_ROLE_ATTRS_SQL)
        self.assertIn("tableowner", self.mod.VERIFY_TABLE_OWNER_SQL)
        self.assertIn("has_table_privilege", self.mod.VERIFY_TABLE_PRIVS_SQL)
        self.assertIn("has_schema_privilege", self.mod.VERIFY_SCHEMA_PRIVS_SQL)
        self.assertIn("pg_has_role", self.mod.VERIFY_MEMBERSHIP_SQL)
        self.assertIn("pg_default_acl", self.mod.VERIFY_DEFAULT_TABLE_PRIVS_SQL)
        self.assertIn("pg_default_acl", self.mod.VERIFY_DEFAULT_SEQUENCE_PRIVS_SQL)
        self.assertIn("pg_default_acl", self.mod.VERIFY_DEFAULT_FUNCTION_PRIVS_SQL)
        self.assertIn("pg_proc", self.mod.VERIFY_RECEIPT_TRIGGER_FUNCTION_OWNER_SQL)
        self.assertIn(
            "advance_erasure_receipt_head",
            self.mod.VERIFY_RECEIPT_TRIGGER_FUNCTION_OWNER_SQL,
        )
        self.assertIn("p.prosecdef", self.mod.VERIFY_RECEIPT_TRIGGER_FUNCTION_OWNER_SQL)
        self.assertIn("p.proconfig", self.mod.VERIFY_RECEIPT_TRIGGER_FUNCTION_OWNER_SQL)
        self.assertIn("aclexplode", self.mod.VERIFY_RECEIPT_TRIGGER_FUNCTION_OWNER_SQL)
        # 7 privilege slots: 4 required + 3 forbidden.
        self.assertEqual(self.mod.VERIFY_TABLE_PRIVS_SQL.count("%s"), 7)


class TestVerificationLogic(unittest.TestCase):
    """The verification step must fail closed on every dangerous role shape."""

    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def test_v20_operation_ledger_verification_is_fail_closed(self):
        with open(SCRIPT, encoding="utf-8") as source_file:
            source = source_file.read()
        migration_path = os.path.join(
            ROOT, "sdk", "python", "synapse_memory", "core", "migrations_v20.py"
        )
        with open(migration_path, encoding="utf-8") as migration_file:
            migration_source = migration_file.read()
        for attribute in (
            "rolsuper", "rolbypassrls", "rolcreaterole", "rolcreatedb",
            "rolinherit", "rolreplication", "pg_auth_members",
        ):
            self.assertIn(attribute, migration_source)
        self.assertIn("c.relforcerowsecurity", source)
        self.assertIn("public.auth_key_operations", source)
        self.assertIn("synapse_auth_lookup_key_operation", source)
        self.assertIn("synapse_auth_record_key_operation", source)
        self.assertIn("synapse_auth_confirm_key_rotation", source)
        self.assertIn("synapse_auth_expire_pending_key_rotation", source)
        self.assertIn('["search_path=pg_catalog"]', source)
        self.assertIn("executable by PUBLIC", source)
        self.assertIn("has_function_privilege", source)

    def test_evaluate_role_row_flags_superuser_and_bypassrls(self):
        clean = (False, False, False, False, True, False, False)
        self.assertEqual(self.mod.evaluate_role_row(RUNTIME, clean), [])
        for bad_row, marker in (
            ((True, False, False, False, True, False, False), "SUPERUSER"),
            ((False, True, False, False, True, False, False), "BYPASSRLS"),
            ((False, False, True, False, True, False, False), "CREATEROLE"),
            ((False, False, False, True, True, False, False), "CREATEDB"),
            ((False, False, False, False, False, False, False), "cannot LOGIN"),
            ((False, False, False, False, True, True, False), "NOINHERIT"),
            ((False, False, False, False, True, False, True), "NOREPLICATION"),
        ):
            failures = self.mod.evaluate_role_row(RUNTIME, bad_row)
            self.assertTrue(failures, bad_row)
            self.assertTrue(any(marker in f for f in failures), failures)
        self.assertEqual(self.mod.evaluate_role_row(RUNTIME, None),
                         [RUNTIME + ": role does not exist"])

    def test_evaluate_privileges_flags_every_escalation_path(self):
        # (SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER)
        hostile = (True, True, True, True, True, True, True)
        failures, advisories = self.mod.evaluate_privileges(
            RUNTIME, hostile, can_create_schema=True, runtime_in_admin=True,
            owner=RUNTIME, admin_role=ADMIN)
        self.assertEqual(advisories, [])
        joined = " | ".join(failures)
        self.assertIn("CREATE on schema public", joined)
        self.assertIn("is a member of " + ADMIN, joined)
        self.assertIn("OWNS public.memories", joined)
        for priv in ("TRUNCATE", "REFERENCES", "TRIGGER"):
            self.assertIn("must NOT hold " + priv, joined)
        self.assertGreaterEqual(len(failures), 6)

    def test_evaluate_privileges_flags_missing_dml(self):
        failures, _ = self.mod.evaluate_privileges(
            RUNTIME, (True, False, False, False, False, False, False),
            can_create_schema=False, runtime_in_admin=False,
            owner=ADMIN, admin_role=ADMIN)
        joined = " | ".join(failures)
        for priv in ("INSERT", "UPDATE", "DELETE"):
            self.assertIn("missing required " + priv, joined)

    def test_evaluate_privileges_checks_trace_table_grants(self):
        trace_privs = {
            "agent_runs": {
                "SELECT": True, "INSERT": False, "UPDATE": True, "DELETE": True,
                "TRUNCATE": False, "REFERENCES": False, "TRIGGER": False,
            },
            "agent_run_events": {
                "SELECT": True, "INSERT": True, "UPDATE": True, "DELETE": True,
                "TRUNCATE": True, "REFERENCES": False, "TRIGGER": False,
            },
        }
        failures, _ = self.mod.evaluate_privileges(
            RUNTIME, (True, True, True, True, False, False, False),
            can_create_schema=False, runtime_in_admin=False,
            owner=ADMIN, admin_role=ADMIN, trace_table_privs=trace_privs,
        )
        joined = " | ".join(failures)
        self.assertIn("missing required INSERT on public.agent_runs", joined)
        self.assertIn("must NOT hold UPDATE on public.agent_run_events", joined)
        self.assertIn("must NOT hold TRUNCATE on public.agent_run_events", joined)

    def test_trace_event_policy_revokes_direct_mutation(self):
        policy = self.mod.TRACE_TABLE_PRIVILEGES["agent_run_events"]
        self.assertEqual(policy["required"], ("SELECT", "INSERT"))
        self.assertIn("UPDATE", policy["forbidden"])
        plan = self.mod.build_plan(
            RUNTIME, ADMIN, "runtime-pw", "admin-pw",
            runtime_exists=True, admin_exists=True,
            has_memories_table=True, current_owner=ADMIN,
            trace_tables=("agent_runs", "agent_run_events"),
        )
        statements = [sql for _label, sql, _params in plan]
        self.assertIn(
            'GRANT SELECT, INSERT ON TABLE public.agent_run_events TO "synapse_app"',
            statements,
        )
        self.assertIn(
            'REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER '
            'ON TABLE public.agent_run_events FROM "synapse_app"',
            statements,
        )

    def test_evaluate_privileges_rejects_mutation_of_append_only_receipts(self):
        receipt_privs = {
            "erasure_receipts": {
                "SELECT": True, "INSERT": True, "UPDATE": True, "DELETE": False,
            },
            "subject_erasure_tombstones": {
                "SELECT": True, "INSERT": True, "UPDATE": True, "DELETE": False,
                "TRUNCATE": False, "REFERENCES": False, "TRIGGER": False,
            }
        }
        failures, _ = self.mod.evaluate_privileges(
            RUNTIME, (True, True, True, True, False, False, False),
            can_create_schema=False, runtime_in_admin=False,
            owner=ADMIN, admin_role=ADMIN,
            append_only_table_privs=receipt_privs,
        )
        self.assertIn("must NOT hold UPDATE on public.erasure_receipts", " | ".join(failures))

    def test_evaluate_privileges_requires_read_only_schema_ledger(self):
        read_only = {
            "schema_migrations": {
                "SELECT": True, "INSERT": False, "UPDATE": False, "DELETE": False,
                "TRUNCATE": False, "REFERENCES": False, "TRIGGER": False,
            }
        }
        failures, _ = self.mod.evaluate_privileges(
            RUNTIME, (True, True, True, True, False, False, False),
            can_create_schema=False, runtime_in_admin=False,
            owner=ADMIN, admin_role=ADMIN, read_only_table_privs=read_only,
        )
        self.assertEqual(failures, [])
        read_only["schema_migrations"]["INSERT"] = True
        failures, _ = self.mod.evaluate_privileges(
            RUNTIME, (True, True, True, True, False, False, False),
            can_create_schema=False, runtime_in_admin=False,
            owner=ADMIN, admin_role=ADMIN, read_only_table_privs=read_only,
        )
        self.assertIn(
            "must NOT hold INSERT on public.schema_migrations",
            " | ".join(failures),
        )

    def test_evaluate_privileges_is_clean_for_a_compliant_role(self):
        failures, advisories = self.mod.evaluate_privileges(
            RUNTIME, (True, True, True, True, False, False, False),
            can_create_schema=False, runtime_in_admin=False,
            owner=ADMIN, admin_role=ADMIN)
        self.assertEqual(failures, [])
        self.assertEqual(advisories, [])

    def test_unexpected_owner_is_advisory_not_fatal(self):
        failures, advisories = self.mod.evaluate_privileges(
            RUNTIME, (True, True, True, True, False, False, False),
            can_create_schema=False, runtime_in_admin=False,
            owner="someone_else", admin_role=ADMIN)
        self.assertEqual(failures, [])
        self.assertEqual(len(advisories), 1)
        self.assertIn("FORCE ROW LEVEL SECURITY", advisories[0])

    def test_missing_table_skips_privilege_checks(self):
        failures, advisories = self.mod.evaluate_privileges(
            RUNTIME, None, can_create_schema=False, runtime_in_admin=False,
            owner=None, admin_role=ADMIN)
        self.assertEqual(failures, [])
        self.assertEqual(advisories, [])


class TestCliSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def test_bootstrap_connection_uses_bounded_timeout(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        connection = Mock()
        driver = SimpleNamespace(connect=Mock(return_value=connection))
        with patch.dict("sys.modules", {"psycopg2": driver}), patch.dict(
            "os.environ", {"SYNAPSE_REQUIRE_DB_TLS": "false"}
        ):
            result = self.mod._connect("postgresql://bootstrap.invalid/db")

        driver.connect.assert_called_once_with(
            "postgresql://bootstrap.invalid/db", connect_timeout=5
        )
        self.assertIs(result, connection)
        self.assertTrue(connection.autocommit)

    def test_identifier_validation_rejects_injection(self):
        for hostile in ("synapse_app; DROP TABLE memories", "synapse app",
                        '"synapse_app"', "1abc", "", "a-b", "app'--",
                        "a" * 64, None, 42):
            with self.assertRaises(self.mod.IdentifierError):
                self.mod.validate_identifier(hostile)

    def test_quote_ident_returns_validated_identifier(self):
        self.assertEqual(self.mod.quote_ident("synapse_app"), '"synapse_app"')

    def test_build_plan_rejects_identical_roles(self):
        with self.assertRaises(self.mod.IdentifierError):
            self.mod.build_plan("same", "same", "p", "p", True, True, True, None)

    def test_dry_run_redacts_passwords_and_executes_nothing(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = self.mod.main(["--dry-run", "--runtime-password", "sup3rsecret",
                                  "--admin-password", "adm1nsecret"])
        out = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertNotIn("sup3rsecret", out)
        self.assertNotIn("adm1nsecret", out)
        self.assertIn("<redacted:11 chars>", out)
        self.assertIn("NOBYPASSRLS", out)
        self.assertIn("REVOKE TRUNCATE", out)

    def test_main_rejects_injected_role_name(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = self.mod.main(["--dry-run", "--runtime-role",
                                  "app; DROP TABLE memories"])
        self.assertEqual(code, 1)
        self.assertIn("FAIL", buf.getvalue())

    def test_no_dsn_reports_instead_of_silently_passing(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = self.mod.main(["--database-url", ""])
        self.assertEqual(code, 2)
        self.assertIn("No bootstrap database URL configured", buf.getvalue())


class TestConfiguredEmbeddingDimension(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module()

    def test_default_dimensions_match_supported_providers(self):
        from unittest.mock import patch

        cases = (
            ("gemini", 3072),
            ("openai", 1536),
            ("sentence-transformers", 384),
            ("deterministic", 128),
        )
        for provider, expected in cases:
            with self.subTest(provider=provider), patch.dict(
                os.environ, {"SYNAPSE_EMBEDDING_PROVIDER": provider}, clear=True
            ):
                self.assertEqual(self.mod._configured_embedding_dimension(), expected)

    def test_explicit_dimension_overrides_provider_default(self):
        from unittest.mock import patch

        with patch.dict(
            os.environ,
            {"SYNAPSE_EMBEDDING_PROVIDER": "gemini", "SYNAPSE_EMBEDDING_DIMENSION": "1536"},
            clear=True,
        ):
            self.assertEqual(self.mod._configured_embedding_dimension(), 1536)

    def test_skip_verify_never_returns_success_or_claims_verified(self):
        from unittest.mock import patch

        output = io.StringIO()
        with patch.object(self.mod, "provision", return_value=([], [])):
            with redirect_stdout(output):
                result = self.mod.main([
                    "--database-url", "postgresql://bootstrap.invalid/db",
                    "--runtime-password", "runtime-secret",
                    "--admin-password", "admin-secret",
                    "--skip-verify",
                ])
        self.assertEqual(result, 1)
        self.assertIn("VERIFICATION SKIPPED", output.getvalue())
        self.assertNotIn("Provisioned and verified", output.getvalue())

    def test_invalid_or_unsupported_dimension_fails_closed(self):
        from unittest.mock import patch

        with patch.dict(
            os.environ,
            {"SYNAPSE_EMBEDDING_PROVIDER": "gemini", "SYNAPSE_EMBEDDING_DIMENSION": "4001"},
            clear=True,
        ):
            with self.assertRaisesRegex(ValueError, "between 1 and 4000"):
                self.mod._configured_embedding_dimension()


if __name__ == "__main__":
    unittest.main()
