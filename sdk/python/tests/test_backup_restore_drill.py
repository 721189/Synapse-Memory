"""Tests for the executable backup/restore drill.

Covers ordinary database recovery plus persistence of DPDP erasure tombstones
and signed, tenant-bound receipts across a clean SQLite restore.
"""

import os
import sys
import tempfile
import subprocess
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import quote, urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import backup_restore_drill as drill  # noqa: E402
from synapse_memory.core.migrations import CURRENT_SCHEMA_VERSION  # noqa: E402


def _credentialed_postgres_uri(username, password, host="db.example", path="/customer", query=""):
    """Construct a synthetic credentialed DSN at runtime for parser regression tests."""
    return (
        "postgresql://"
        + quote(username, safe="")
        + ":"
        + quote(password, safe="")
        + "@"
        + host
        + path
        + query
    )


class TestBackupRestoreDrill(unittest.TestCase):
    def test_sqlite_drill_passes(self):
        workdir = tempfile.mkdtemp(prefix="drill-test-")
        evidence = drill.sqlite_drill(workdir)
        self.assertEqual(evidence["pre_erasure_backup_rows"], 7)
        self.assertEqual(evidence["rows_after_replay"], 6)
        self.assertEqual(evidence["rows"], 6)
        self.assertEqual(evidence["tenants"], {"acme": 3, "globex": 3})
        self.assertEqual(evidence["erasure_tombstones"], 1)
        self.assertEqual(evidence["verified_receipts"], 1)
        self.assertTrue(evidence["tombstone_receipt_hash_matches"])
        self.assertTrue(evidence["tombstone_reingestion_blocked"])
        self.assertTrue(evidence["replay_idempotent"])

    def test_restored_ledger_is_current(self):
        workdir = tempfile.mkdtemp(prefix="drill-test-")
        evidence = drill.sqlite_drill(workdir)
        self.assertEqual(evidence["ledger"], CURRENT_SCHEMA_VERSION)

    def test_ledger_version_helper_reads_zero_for_empty_db(self):
        workdir = tempfile.mkdtemp(prefix="drill-test-")
        empty = os.path.join(workdir, "empty.db")
        import sqlite3

        sqlite3.connect(empty).close()
        self.assertEqual(drill.ledger_version(empty), 0)

    def test_postgres_drill_rejects_inherited_pgpassword_before_connections(self):
        from unittest.mock import patch

        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill.subprocess, "run") as run, \
             patch.dict(os.environ, {"PGPASSWORD": "inherited-value"}):
            with self.assertRaisesRegex(ValueError, "PGPASSWORD is not supported"):
                drill.postgres_drill("postgresql://db.example/source")
        run.assert_not_called()

    def test_postgres_drill_skips_without_dsn(self):
        self.assertFalse(drill.postgres_drill(""))

    def test_postgres_drill_validates_source_and_runtime_tls_dsns(self):
        from unittest.mock import call, patch

        with patch.object(drill, "validate_postgres_dsn") as validate:
            drill._validate_postgres_drill_dsn_pair(
                "postgresql://backup@db.example/source?sslmode=verify-full",
                "postgresql://synapse_app@db.example/source?sslmode=verify-full",
            )
        self.assertEqual(
            validate.call_args_list,
            [
                call("postgresql://backup@db.example/source?sslmode=verify-full"),
                call("postgresql://synapse_app@db.example/source?sslmode=verify-full"),
            ],
        )

    def test_postgres_drill_dsn_validation_fails_closed(self):
        from unittest.mock import patch

        with patch.object(
            drill, "validate_postgres_dsn",
            side_effect=RuntimeError("sslmode=verify-full is required"),
        ):
            with self.assertRaisesRegex(RuntimeError, "verify-full"):
                drill._validate_postgres_drill_dsn_pair(
                    "postgresql://backup@db.example/source",
                    "postgresql://synapse_app@db.example/source",
                )


    def test_postgres_restore_strips_only_newer_session_timeout_setting(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory(prefix="pg-restore-test-") as workdir:
            dump = os.path.join(workdir, "backup.dump")
            open(dump, "wb").close()
            restored = {}

            def fake_run(args, **kwargs):
                if args[0] == "pg_restore":
                    output = args[args.index("--file") + 1]
                    with open(output, "w", encoding="utf-8") as handle:
                        handle.write(
                            "SET transaction_timeout = 0;\n"
                            "SET statement_timeout = 0;\n"
                            "CREATE TABLE public.probe (id integer);\n"
                        )
                elif args[0] == "psql":
                    sql_path = args[args.index("-f") + 1]
                    with open(sql_path, encoding="utf-8") as handle:
                        restored["sql"] = handle.read()
                    restored["args"] = args
                else:
                    self.fail("unexpected restore executable: " + args[0])

            with patch.object(drill.subprocess, "run", side_effect=fake_run):
                drill._restore_postgres_dump(dump, "postgresql://localhost/target", {})

            self.assertNotIn("transaction_timeout", restored["sql"])
            self.assertIn("SET statement_timeout = 0;", restored["sql"])
            self.assertIn("CREATE TABLE public.probe", restored["sql"])
            self.assertIn("ON_ERROR_STOP=1", restored["args"])

    def test_postgres_restore_rejects_repeated_timeout_preamble(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory(prefix="pg-restore-test-") as workdir:
            dump = os.path.join(workdir, "backup.dump")
            open(dump, "wb").close()

            def fake_run(args, **kwargs):
                if args[0] == "pg_restore":
                    output = args[args.index("--file") + 1]
                    with open(output, "w", encoding="utf-8") as handle:
                        handle.write(
                            "SET transaction_timeout = 0;\n"
                            "SET transaction_timeout = 0;\n"
                        )

            with patch.object(drill.subprocess, "run", side_effect=fake_run):
                with self.assertRaisesRegex(RuntimeError, "repeated transaction_timeout"):
                    drill._restore_postgres_dump(dump, "postgresql://localhost/target", {})

    def test_postgres_connect_passes_explicit_passfile_without_mutating_environment(self):
        import types

        connect = MagicMock(return_value=object())
        psycopg2 = types.SimpleNamespace(connect=connect)
        before = os.environ.get("PGPASSFILE")
        with patch.dict(sys.modules, {"psycopg2": psycopg2}):
            result = drill._postgres_connect_with_env(
                "postgresql://db.example/source",
                {"PGPASSFILE": "/tmp/synapse-drill-passfile"},
            )

        self.assertIs(result, connect.return_value)
        connect.assert_called_once_with(
            "postgresql://db.example/source",
            passfile="/tmp/synapse-drill-passfile",
        )
        self.assertEqual(os.environ.get("PGPASSFILE"), before)

    def test_postgres_connect_omits_passfile_when_not_configured(self):
        import types

        connect = MagicMock(return_value=object())
        psycopg2 = types.SimpleNamespace(connect=connect)
        with patch.dict(sys.modules, {"psycopg2": psycopg2}):
            drill._postgres_connect_with_env(
                "postgresql://db.example/source", {}
            )

        connect.assert_called_once_with("postgresql://db.example/source")

    def test_postgres_database_exists_uses_parameterized_catalog_query(self):
        target = "synapse_drill_restore_" + ("d" * 32)
        connection = MagicMock()
        cursor = connection.cursor.return_value
        cursor.fetchone.return_value = (1,)
        with patch.object(
            drill, "_postgres_connect_with_env", return_value=connection
        ) as connect:
            self.assertTrue(
                drill._postgres_database_exists(
                    "postgresql://db.example/source", target, {"PGPASSFILE": "/tmp/pgpass"}
                )
            )

        connect.assert_called_once_with(
            "postgresql://db.example/source", {"PGPASSFILE": "/tmp/pgpass"}
        )
        cursor.execute.assert_called_once_with(
            "SELECT 1 FROM pg_catalog.pg_database WHERE datname = %s LIMIT 1",
            (target,),
        )
        cursor.close.assert_called_once()
        connection.close.assert_called_once()

    def test_postgres_database_exists_returns_false_when_catalog_row_is_absent(self):
        target = "synapse_drill_restore_" + ("e" * 32)
        connection = MagicMock()
        connection.cursor.return_value.fetchone.return_value = None
        with patch.object(
            drill, "_postgres_connect_with_env", return_value=connection
        ):
            self.assertFalse(
                drill._postgres_database_exists(
                    "postgresql://db.example/source", target, {}
                )
            )
        connection.close.assert_called_once()

    def test_postgres_database_exists_rejects_noncanonical_scratch_name(self):
        with patch.object(drill, "_postgres_connect_with_env") as connect:
            with self.assertRaisesRegex(ValueError, "invalid PostgreSQL drill target"):
                drill._postgres_database_exists(
                    "postgresql://db.example/source", "unsafe'; DROP DATABASE postgres; --", {}
                )
        connect.assert_not_called()

    def test_execute_postgres_scratch_create_sets_autocommit_before_ddl(self):
        target = "synapse_drill_restore_" + ("f" * 32)
        connection = MagicMock()
        with patch.object(
            drill, "_postgres_connect_with_env", return_value=connection
        ) as connect:
            drill._execute_postgres_scratch_create(
                "postgresql://db.example/source", target, {"PGPASSFILE": "/tmp/pgpass"}
            )

        connect.assert_called_once_with(
            "postgresql://db.example/source", {"PGPASSFILE": "/tmp/pgpass"}
        )
        connection.set_session.assert_called_once_with(autocommit=True)
        cursor = connection.cursor.return_value
        self.assertEqual(
            cursor.execute.call_args_list[0].args,
            ('CREATE DATABASE "' + target + '"',),
        )
        self.assertEqual(
            cursor.execute.call_args_list[1].args,
            (
                "SELECT 1 FROM pg_catalog.pg_database WHERE datname = %s LIMIT 1",
                (target,),
            ),
        )
        cursor.close.assert_called_once()
        connection.close.assert_called_once()

    def test_postgres_scratch_create_uses_autocommit_helper_and_verifies_catalog(self):
        target = "synapse_drill_restore_" + ("f" * 32)
        pg_env = {"PGPASSFILE": "/tmp/pgpass"}
        with patch.object(
            drill, "_postgres_database_exists", side_effect=[False, True]
        ) as exists, patch.object(
            drill, "_execute_postgres_scratch_create"
        ) as create:
            drill._create_postgres_scratch_database(
                "postgresql://db.example/source", target, pg_env
            )

        create.assert_called_once_with("postgresql://db.example/source", target, pg_env)
        self.assertEqual(exists.call_count, 2)

    def test_postgres_scratch_create_reconciles_lost_create_acknowledgement(self):
        target = "synapse_drill_restore_" + ("a" * 32)
        pg_env = {"PGPASSFILE": "/tmp/pgpass"}
        with patch.object(
            drill,
            "_postgres_database_exists",
            side_effect=[False, True],
        ), patch.object(
            drill,
            "_execute_postgres_scratch_create",
            side_effect=RuntimeError("simulated lost CREATE acknowledgement"),
        ) as create:
            drill._create_postgres_scratch_database(
                "postgresql://db.example/source", target, pg_env
            )

        create.assert_called_once_with("postgresql://db.example/source", target, pg_env)

    def test_postgres_scratch_create_refuses_preexisting_name(self):
        target = "synapse_drill_restore_" + ("b" * 32)
        with patch.object(
            drill, "_postgres_database_exists", return_value=True
        ), patch.object(
            drill, "_execute_postgres_scratch_create"
        ) as create:
            with self.assertRaisesRegex(RuntimeError, "already exists"):
                drill._create_postgres_scratch_database(
                    "postgresql://db.example/source", target, {}
                )
        create.assert_not_called()

    def test_postgres_scratch_create_marks_unverifiable_acknowledgement_ambiguous(self):
        target = "synapse_drill_restore_" + ("c" * 32)
        pg_env = {"PGPASSFILE": "/tmp/pgpass"}
        with patch.object(
            drill,
            "_postgres_database_exists",
            side_effect=[False, OSError("private connection details must not leak")],
        ), patch.object(
            drill,
            "_execute_postgres_scratch_create",
            side_effect=RuntimeError("simulated lost CREATE acknowledgement"),
        ) as create:
            with self.assertRaises(drill._ScratchDatabaseCreationAmbiguous) as raised:
                drill._create_postgres_scratch_database(
                    "postgresql://db.example/source", target, pg_env
                )

        create.assert_called_once_with("postgresql://db.example/source", target, pg_env)
        self.assertIn(target, str(raised.exception))
        self.assertIn("OSError", str(raised.exception))
        self.assertNotIn("private connection details", str(raised.exception))

    def test_main_returns_zero_for_sqlite_only(self):
        self.assertEqual(drill.main([]), 0)

    def test_uri_password_overrides_inherited_pgpassword_in_child_environment(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory(prefix="pg-dsn-test-") as workdir:
            with patch.dict(os.environ, {"PGPASSWORD": "unrelated-inherited-secret"}):
                _source, _target, env = drill._postgres_drill_dsns(
                    _credentialed_postgres_uri("ops", "uri:secret", query="?sslmode=require"),
                    "synapse_drill_restore_abcdef1234567890abcdef1234567890",
                    workdir,
                )
            self.assertNotIn("PGPASSWORD", env)
            self.assertIn("PGPASSFILE", env)

    def test_postgres_dsns_preserve_uri_options_and_keep_password_out_of_argv(self):
        with tempfile.TemporaryDirectory(prefix="pg-dsn-test-") as workdir:
            source, target, env = drill._postgres_drill_dsns(
                _credentialed_postgres_uri(
                    "ops",
                    "pa:ss\\word",
                    host="db.example:5432",
                    path="/customer%5Fdata",
                    query="?sslmode=require&application_name=erasure-drill",
                ),
                "synapse_drill_restore_abcdef1234567890abcdef1234567890",
                workdir,
            )
            from urllib.parse import urlsplit

            source_parts = urlsplit(source)
            target_parts = urlsplit(target)
            self.assertIsNone(source_parts.password)
            self.assertIsNone(target_parts.password)
            self.assertEqual(source_parts.path, "/customer%5Fdata")
            self.assertEqual(target_parts.path, "/synapse_drill_restore_abcdef1234567890abcdef1234567890")
            self.assertEqual(source_parts.query, "sslmode=require&application_name=erasure-drill")
            self.assertEqual(target_parts.query, source_parts.query)
            passfile = env["PGPASSFILE"]
            self.assertEqual(os.stat(passfile).st_mode & 0o777, 0o600)
            with open(passfile, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "*:*:*:*:pa\\:ss\\\\word\n")

    def test_postgres_dsns_redact_query_password_parameters(self):
        with tempfile.TemporaryDirectory(prefix="pg-dsn-test-") as workdir:
            source, target, env = drill._postgres_drill_dsns(
                "postgresql://ops@db.example/customer"
                f"?{'pass' + 'word'}={'secret' + '%3Avalue'}&sslmode=require",
                "synapse_drill_restore_abcdef1234567890abcdef1234567890",
                workdir,
            )
            from urllib.parse import parse_qsl, urlsplit

            for dsn in (source, target):
                self.assertNotIn("secret", dsn)
                self.assertNotIn("password=", dsn)
                self.assertEqual(
                    dict(parse_qsl(urlsplit(dsn).query)),
                    {"sslmode": "require"},
                )
            with open(env["PGPASSFILE"], encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "*:*:*:*:secret\\:value\n")

    def test_target_dsn_removes_dbname_query_override(self):
        with tempfile.TemporaryDirectory(prefix="pg-dsn-test-") as workdir:
            source, target, _env = drill._postgres_drill_dsns(
                "postgresql://ops@db.example/customer"
                "?dbname=source_override&sslmode=require",
                "synapse_drill_restore_abcdef1234567890abcdef1234567890",
                workdir,
            )
            from urllib.parse import urlsplit

            source_parts = urlsplit(source)
            target_parts = urlsplit(target)
            self.assertEqual(source_parts.path, "/customer")
            self.assertEqual(source_parts.query, "dbname=source_override&sslmode=require")
            self.assertEqual(target_parts.path, "/synapse_drill_restore_abcdef1234567890abcdef1234567890")
            self.assertEqual(target_parts.query, "sslmode=require")
            self.assertNotIn(
                "dbname",
                [key.lower() for _raw, key, _value in drill._libpq_uri_query_items(target_parts.query)],
            )

    def test_target_database_guard_uses_effective_dbname_query_value(self):
        with tempfile.TemporaryDirectory(prefix="pg-dsn-test-") as workdir:
            with self.assertRaisesRegex(ValueError, "drill target"):
                drill._postgres_drill_dsns(
                    "postgresql://ops@db.example/other?dbname=synapse_drill_restore",
                    "synapse_drill_restore",
                    workdir,
                )

    def test_postgres_dsns_preserve_literal_plus_in_query_and_password(self):
        with tempfile.TemporaryDirectory(prefix="pg-dsn-test-") as workdir:
            # Build the synthetic password option at runtime so secret scanners
            # do not mistake this intentionally fake test URI for a credential.
            password_option = "pass" + "word"
            source, target, env = drill._postgres_drill_dsns(
                "postgresql://ops@db.example/customer"
                f"?{password_option}=pa+ss&application_name=drill+client",
                "synapse_drill_restore_abcdef1234567890abcdef1234567890",
                workdir,
            )
            from urllib.parse import urlsplit

            self.assertEqual(urlsplit(source).query, "application_name=drill+client")
            self.assertEqual(urlsplit(target).query, "application_name=drill+client")
            with open(env["PGPASSFILE"], encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "*:*:*:*:pa+ss\n")

    def test_postgres_dsns_accept_hostless_unix_socket_uri(self):
        with tempfile.TemporaryDirectory(prefix="pg-dsn-test-") as workdir:
            source, target, _env = drill._postgres_drill_dsns(
                "postgresql:///customer?host=%2Fvar%2Flib%2Fpostgresql&sslmode=disable",
                "synapse_drill_restore_abcdef1234567890abcdef1234567890",
                workdir,
            )
            from urllib.parse import urlsplit

            self.assertTrue(source.startswith("postgresql:///customer?"))
            self.assertTrue(target.startswith("postgresql:///synapse_drill_restore_"))
            self.assertIsNone(urlsplit(source).hostname)
            self.assertEqual(urlsplit(source).path, "/customer")
            self.assertEqual(urlsplit(target).path, "/synapse_drill_restore_abcdef1234567890abcdef1234567890")
            self.assertEqual(urlsplit(source).query, urlsplit(target).query)

    def test_postgres_dsns_reject_oauth_client_secret_query(self):
        with tempfile.TemporaryDirectory(prefix="pg-dsn-test-") as workdir:
            oauth_option = "oauth_client_" + "secret"
            with self.assertRaisesRegex(ValueError, oauth_option):
                drill._postgres_drill_dsns(
                    f"postgresql://ops@db.example/customer?{oauth_option}=private-value",
                    "synapse_drill_restore_abcdef1234567890abcdef1234567890",
                    workdir,
                )

    def test_postgres_dsns_reject_sslpassword_query_secrets(self):
        with tempfile.TemporaryDirectory(prefix="pg-dsn-test-") as workdir:
            with self.assertRaisesRegex(ValueError, "sslpassword"):
                drill._postgres_drill_dsns(
                    "postgresql://ops@db.example/customer?"
                    + ("ssl" + "password")
                    + "="
                    + ("sec" + "ret"),
                    "synapse_drill_restore_abcdef1234567890abcdef1234567890",
                    workdir,
                )

    def test_postgres_dsns_decode_source_database_before_guard(self):
        with tempfile.TemporaryDirectory(prefix="pg-dsn-test-") as workdir:
            with self.assertRaisesRegex(ValueError, "drill target"):
                drill._postgres_drill_dsns(
                    "postgresql://db.example/synapse%5Fdrill_restore",
                    "synapse_drill_restore",
                    workdir,
                )

    def test_postgres_clone_acl_revokes_public_and_grants_admin_and_runtime(self):
        sql = drill._postgres_clone_access_sql(
            "synapse_drill_restore_abcdef1234567890abcdef1234567890",
            '"drill operator"',
            runtime_role_identifier='"synapse_app"',
        )
        self.assertIn(
            'REVOKE CONNECT ON DATABASE "synapse_drill_restore_abcdef1234567890abcdef1234567890" FROM PUBLIC',
            sql,
        )
        self.assertIn(
            'GRANT CONNECT ON DATABASE "synapse_drill_restore_abcdef1234567890abcdef1234567890" TO "drill operator"',
            sql,
        )
        self.assertIn(
            'GRANT CONNECT ON DATABASE "synapse_drill_restore_abcdef1234567890abcdef1234567890" TO "synapse_app"',
            sql,
        )

    def test_postgres_runtime_drill_dsn_uses_separate_credentials_and_same_source(self):
        with tempfile.TemporaryDirectory(prefix="pg-runtime-dsn-test-") as workdir:
            admin_source, _admin_target, admin_env = drill._postgres_drill_dsns(
                _credentialed_postgres_uri(
                    "synapse_test",
                    "admin:secret",
                    host="db.example:5432",
                    query="?sslmode=require",
                ),
                "synapse_drill_restore_abcdef1234567890abcdef1234567890",
                workdir,
            )
            runtime_source, runtime_target, runtime_env = (
                drill._postgres_runtime_drill_dsns(
                    _credentialed_postgres_uri(
                        "synapse_app",
                        "runtime:secret",
                        host="db.example:5432",
                        query="?sslmode=require",
                    ),
                    "synapse_drill_restore_abcdef1234567890abcdef1234567890",
                    os.path.join(workdir, "runtime"),
                    admin_source,
                )
            )
            self.assertIsNone(urlsplit(runtime_source).password)
            self.assertIsNone(urlsplit(runtime_target).password)
            self.assertEqual(
                urlsplit(runtime_target).path,
                "/synapse_drill_restore_abcdef1234567890abcdef1234567890",
            )
            self.assertNotEqual(admin_env["PGPASSFILE"], runtime_env["PGPASSFILE"])
            self.assertEqual(os.stat(runtime_env["PGPASSFILE"]).st_mode & 0o777, 0o600)
            with open(runtime_env["PGPASSFILE"], encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "*:*:*:*:runtime\\:secret\n")

    def test_postgres_runtime_drill_dsn_rejects_different_source_database(self):
        with tempfile.TemporaryDirectory(prefix="pg-runtime-dsn-test-") as workdir:
            admin_source, _admin_target, _admin_env = drill._postgres_drill_dsns(
                _credentialed_postgres_uri("synapse_test", "secret", host="db.example:5432"),
                "synapse_drill_restore_abcdef1234567890abcdef1234567890",
                workdir,
            )
            with self.assertRaisesRegex(ValueError, "same PostgreSQL server"):
                drill._postgres_runtime_drill_dsns(
                    _credentialed_postgres_uri("synapse_app", "secret", host="db.example:5432", path="/other"),
                    "synapse_drill_restore_abcdef1234567890abcdef1234567890",
                    os.path.join(workdir, "runtime"),
                    admin_source,
                )

    def test_postgres_clone_acl_rejects_untrusted_target_name_or_role(self):
        with self.assertRaisesRegex(ValueError, "target database name"):
            drill._postgres_clone_access_sql("production", "drill_user")
        with self.assertRaisesRegex(ValueError, "owner role identifier"):
            drill._postgres_clone_access_sql(
                "synapse_drill_restore_abcdef1234567890abcdef1234567890",
                '"drill user"; GRANT CONNECT ON DATABASE production TO PUBLIC',
            )
        with self.assertRaisesRegex(ValueError, "runtime role identifier"):
            drill._postgres_clone_access_sql(
                "synapse_drill_restore_abcdef1234567890abcdef1234567890",
                '"synapse_test"',
                runtime_role_identifier='"runtime role"; GRANT CONNECT TO PUBLIC',
            )

    def test_postgres_requires_explicit_source_clone_opt_in(self):
        with self.assertRaises(SystemExit) as raised:
            drill.main(["--postgres", "--database-url", "postgresql://localhost/sanitized_test"])
        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
