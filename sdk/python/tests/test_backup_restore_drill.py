"""Regression tests for the executable backup/restore drill.

SQLite tests exercise the full encrypted backup path. PostgreSQL tests mock
client tools and psycopg2 so destructive database lifecycle edge cases can be
checked without requiring a live cluster.
"""

import os
import re
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.join(ROOT, "sdk", "python"))

import backup_restore_drill as drill  # noqa: E402
from synapse_memory.core.migrations import CURRENT_SCHEMA_VERSION  # noqa: E402


class FakeCursor:
    def __init__(self, row_count=6, schema_version=CURRENT_SCHEMA_VERSION):
        self.query = ""
        self.row_count = row_count
        self.schema_version = schema_version

    def execute(self, query):
        self.query = query

    def fetchone(self):
        if "count(*)" in self.query:
            return (self.row_count,)
        if "max(version)" in self.query:
            return (self.schema_version,)
        raise AssertionError("unexpected PostgreSQL query: " + self.query)


class FakeConnection:
    def __init__(self, row_count=6, schema_version=CURRENT_SCHEMA_VERSION):
        self.closed = False
        self.row_count = row_count
        self.schema_version = schema_version

    def cursor(self):
        return FakeCursor(self.row_count, self.schema_version)

    def close(self):
        self.closed = True


class TestBackupRestoreDrill(unittest.TestCase):
    def test_sqlite_drill_passes_and_restores_encrypted_content(self):
        with tempfile.TemporaryDirectory(prefix="drill-test-") as workdir:
            evidence = drill.sqlite_drill(workdir, keep=True)
            self.assertEqual(evidence["rows"], 6)
            self.assertEqual(evidence["tenants"], {"acme": 3, "globex": 3})
            self.assertEqual(evidence["ledger"], CURRENT_SCHEMA_VERSION)

    def test_ledger_version_helper_reads_zero_for_empty_db(self):
        with tempfile.TemporaryDirectory(prefix="drill-test-") as workdir:
            empty = os.path.join(workdir, "empty.db")
            sqlite3.connect(empty).close()
            self.assertEqual(drill.ledger_version(empty), 0)

    def test_postgres_drill_skips_without_dsn(self):
        self.assertFalse(drill.postgres_drill(""))

    def test_postgres_restore_target_names_are_unique_and_sql_safe(self):
        first = drill._postgres_restore_target_name()
        second = drill._postgres_restore_target_name()
        self.assertRegex(first, r"^synapse_drill_restore_[0-9a-f]{32}$")
        self.assertNotEqual(first, second)
        self.assertNotEqual(first, "synapse_drill_restore")

    def test_postgres_restore_dsn_preserves_query_options(self):
        dsn = drill._postgres_restore_dsn(
            "postgresql://db.example/source?sslmode=require&connect_timeout=5",
            "synapse_drill_restore_0123456789ab",
        )
        self.assertEqual(
            dsn,
            "postgresql://db.example/synapse_drill_restore_0123456789ab"
            "?sslmode=require&connect_timeout=5",
        )

    def test_postgres_restore_dsn_rejects_non_postgres_uri_and_fragments(self):
        for dsn in ("sqlite:///tmp/db.sqlite", "postgresql://db/source#fragment"):
            with self.subTest(dsn=dsn):
                with self.assertRaises(ValueError):
                    drill._postgres_restore_dsn(dsn, "synapse_drill_restore_0123456789ab")

    def test_postgres_restore_dsn_removes_query_dbname_overrides(self):
        dsn = drill._postgres_restore_dsn(
            "postgresql://db.example/source?sslmode=require&dbname=source"
            "&connect_timeout=5&DBNAME=another&db%6Eame=third",
            "synapse_drill_restore_0123456789ab",
        )
        parsed = drill.urlsplit(dsn)
        self.assertEqual(parsed.path, "/synapse_drill_restore_0123456789ab")
        self.assertEqual(
            drill.parse_qsl(parsed.query, keep_blank_values=True),
            [("sslmode", "require"), ("connect_timeout", "5")],
        )
        self.assertNotIn("dbname", parsed.query.lower())

    def test_postgres_drill_rejects_password_before_opening_control_connection(self):
        probe = Mock()
        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill, "_postgres_database_exists", probe), \
             patch.dict(sys.modules, {"psycopg2": types.SimpleNamespace()}):
            with self.assertRaisesRegex(ValueError, "must not contain a password"):
                drill.postgres_drill(
                    "postgresql://user@db.example/source?PASSWORD="
                )
        probe.assert_not_called()

    def test_postgres_drill_rejects_inherited_pgpassword_before_connections(self):
        probe = Mock()
        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill, "_postgres_database_exists", probe), \
             patch.dict(
                 drill.os.environ,
                 {"PGPASSWORD": "inherited-secret"},
                 clear=True,
             ), \
             patch.dict(sys.modules, {"psycopg2": types.SimpleNamespace()}):
            with self.assertRaisesRegex(ValueError, "PGPASSWORD is not supported"):
                drill.postgres_drill("postgresql://user@db.example/source")
        probe.assert_not_called()

    def test_postgres_restore_dsn_rejects_passwords_in_uri_or_query(self):
        dsns = (
            "postgresql://user:@db.example/source",
            "postgresql://user@db.example/source?PASSWORD=",
            "postgresql://user@db.example/source?pass%77ord=",
            "postgresql://user@db.example/source?sslpassword=",
            "postgresql://user@db.example/source?SSLPassword=",
        )
        for dsn in dsns:
            with self.subTest(dsn=dsn):
                with self.assertRaisesRegex(ValueError, "PGPASSFILE"):
                    drill._postgres_restore_dsn(
                        dsn,
                        "synapse_drill_restore_0123456789ab",
                    )

    def test_default_postgres_dsn_prefers_drill_specific_setting(self):
        with patch.dict(
            drill.os.environ,
            {
                "DATABASE_URL": "postgresql://app@db.example/application",
                "SYNAPSE_DRILL_DATABASE_URL": "postgresql://operator@db.example/recovery",
            },
        ):
            self.assertEqual(
                drill._default_postgres_dsn(),
                "postgresql://operator@db.example/recovery",
            )

    def test_default_postgres_dsn_falls_back_to_database_url(self):
        with patch.dict(
            drill.os.environ,
            {"DATABASE_URL": "postgresql://app@db.example/application"},
            clear=True,
        ):
            self.assertEqual(
                drill._default_postgres_dsn(),
                "postgresql://app@db.example/application",
            )

    def test_postgres_drill_creates_and_drops_only_its_own_scratch_database(self):
        source_connection = FakeConnection()
        target_connection = FakeConnection()
        source_dsn = "postgresql://db.example/source?sslmode=require"
        fake_psycopg2 = types.SimpleNamespace(
            connect=lambda dsn: source_connection if dsn == source_dsn else target_connection
        )
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return types.SimpleNamespace(returncode=0)

        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill, "_postgres_database_exists", return_value=False), \
             patch.object(drill.os.path, "getsize", return_value=128), \
             patch.object(drill.subprocess, "run", side_effect=fake_run), \
             patch.dict(sys.modules, {"psycopg2": fake_psycopg2}):
            self.assertTrue(drill.postgres_drill(source_dsn))

        create_sql = next(
            args[-1] for args in calls
            if args[0] == "psql" and args[-1].startswith("CREATE DATABASE")
        )
        drop_sql = next(
            args[-1] for args in calls
            if args[0] == "psql" and args[-1].startswith("DROP DATABASE")
        )
        match = re.search(r'"(synapse_drill_restore_[0-9a-f]{32})"', create_sql)
        self.assertIsNotNone(match)
        created_name = match.group(1)
        self.assertEqual(drop_sql, f'DROP DATABASE "{created_name}";')
        self.assertNotIn("DROP DATABASE IF EXISTS", " ".join(calls[0]))
        restore_call = next(args for args in calls if args[0] == "pg_restore")
        self.assertEqual(
            restore_call[2],
            f"postgresql://db.example/{created_name}?sslmode=require",
        )
        self.assertTrue(source_connection.closed)
        self.assertTrue(target_connection.closed)

    def test_postgres_drill_reconciles_lost_create_ack_and_drops_owned_database(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if args[0] == "psql" and args[-1].startswith("CREATE DATABASE"):
                # The database was created, but psql lost its response.
                raise drill.subprocess.CalledProcessError(2, args)
            return types.SimpleNamespace(returncode=0)

        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill, "_postgres_database_exists", side_effect=[False, True]) as exists, \
             patch.object(drill.os.path, "getsize", return_value=128), \
             patch.object(drill.subprocess, "run", side_effect=fake_run), \
             patch.dict(sys.modules, {"psycopg2": types.SimpleNamespace()}):
            with self.assertRaisesRegex(RuntimeError, "scratch database creation failed"):
                drill.postgres_drill("postgresql://db.example/source")

        create_sql = next(
            args[-1] for args in calls
            if args[0] == "psql" and args[-1].startswith("CREATE DATABASE")
        )
        drop_sql = next(
            args[-1] for args in calls
            if args[0] == "psql" and args[-1].startswith("DROP DATABASE")
        )
        create_match = re.search(r'"(synapse_drill_restore_[0-9a-f]{32})"', create_sql)
        self.assertIsNotNone(create_match)
        self.assertEqual(drop_sql, f'DROP DATABASE "{create_match.group(1)}";')
        self.assertEqual(exists.call_count, 2)

    def test_postgres_drill_reports_ambiguous_create_when_reconciliation_fails(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if args[0] == "psql" and args[-1].startswith("CREATE DATABASE"):
                raise drill.subprocess.CalledProcessError(2, args)
            return types.SimpleNamespace(returncode=0)

        def existence_check(*_args):
            if existence_check.calls == 0:
                existence_check.calls += 1
                return False
            raise ConnectionError("control connection lost")

        existence_check.calls = 0
        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill, "_postgres_database_exists", side_effect=existence_check), \
             patch.object(drill.os.path, "getsize", return_value=128), \
             patch.object(drill.subprocess, "run", side_effect=fake_run), \
             patch.dict(sys.modules, {"psycopg2": types.SimpleNamespace()}):
            with self.assertRaisesRegex(RuntimeError, "scratch database creation outcome is ambiguous") as raised:
                drill.postgres_drill("postgresql://db.example/source")

        create_sql = next(
            args[-1] for args in calls
            if args[0] == "psql" and args[-1].startswith("CREATE DATABASE")
        )
        create_match = re.search(r'"(synapse_drill_restore_[0-9a-f]{32})"', create_sql)
        self.assertIsNotNone(create_match)
        self.assertIn(create_match.group(1), str(raised.exception))
        self.assertIn("remove it manually if present", str(raised.exception))
        self.assertFalse(any(
            args[0] == "psql" and args[-1].startswith("DROP DATABASE")
            for args in calls
        ))
        self.assertNotIn("db.example", str(raised.exception))

    def test_postgres_drill_cleans_scratch_database_when_restore_fails(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if args[0] == "pg_restore":
                raise drill.subprocess.CalledProcessError(1, args)
            return types.SimpleNamespace(returncode=0)

        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill, "_postgres_database_exists", return_value=False), \
             patch.object(drill.os.path, "getsize", return_value=128), \
             patch.object(drill.subprocess, "run", side_effect=fake_run), \
             patch.dict(sys.modules, {"psycopg2": types.SimpleNamespace()}):
            with self.assertRaisesRegex(RuntimeError, "PostgreSQL restore failed"):
                drill.postgres_drill("postgresql://db.example/source")

        create_sql = next(
            args[-1] for args in calls
            if args[0] == "psql" and args[-1].startswith("CREATE DATABASE")
        )
        drop_sql = next(
            args[-1] for args in calls
            if args[0] == "psql" and args[-1].startswith("DROP DATABASE")
        )
        match = re.search(r'"(synapse_drill_restore_[0-9a-f]{32})"', create_sql)
        self.assertIsNotNone(match)
        self.assertEqual(drop_sql, f'DROP DATABASE "{match.group(1)}";')

    def test_postgres_cleanup_error_does_not_leak_database_credentials(self):
        def fake_run(args, **kwargs):
            if args[0] == "pg_restore" or (
                args[0] == "psql" and args[-1].startswith("DROP DATABASE")
            ):
                raise drill.subprocess.CalledProcessError(1, args)
            return types.SimpleNamespace(returncode=0)

        dsn = "postgresql://db.example/source"
        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill, "_postgres_database_exists", return_value=False), \
             patch.object(drill.os.path, "getsize", return_value=128), \
             patch.object(drill.subprocess, "run", side_effect=fake_run), \
             patch.dict(sys.modules, {"psycopg2": types.SimpleNamespace()}):
            with self.assertRaises(RuntimeError) as raised:
                drill.postgres_drill(dsn)

        self.assertIn("original operation failure type: RuntimeError", str(raised.exception))
        self.assertNotIn("topsecret", str(raised.exception))
        self.assertNotIn("operator:topsecret", str(raised.exception))

    def test_postgres_drill_skips_without_psycopg2_verification(self):
        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill, "_postgres_database_exists", return_value=False), \
             patch.object(drill.subprocess, "run") as run, \
             patch.dict(sys.modules, {"psycopg2": None}):
            self.assertFalse(
                drill.postgres_drill("postgresql://db.example/source")
            )
        run.assert_not_called()

    def test_postgres_drill_closes_source_when_target_connection_fails(self):
        source_connection = FakeConnection()
        attempts = []

        def connect(dsn):
            attempts.append(dsn)
            if len(attempts) == 1:
                return source_connection
            raise ConnectionError("target connection unavailable")

        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return types.SimpleNamespace(returncode=0)

        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill, "_postgres_database_exists", return_value=False), \
             patch.object(drill.os.path, "getsize", return_value=128), \
             patch.object(drill.subprocess, "run", side_effect=fake_run), \
             patch.dict(sys.modules, {"psycopg2": types.SimpleNamespace(connect=connect)}):
            with self.assertRaisesRegex(RuntimeError, "scratch connection failed"):
                drill.postgres_drill("postgresql://db.example/source")

        self.assertTrue(source_connection.closed)
        self.assertTrue(any(
            args[0] == "psql" and args[-1].startswith("DROP DATABASE")
            for args in calls
        ))

    def test_postgres_drill_closes_source_when_target_close_raises(self):
        source = FakeConnection()

        class FailingCloseConnection(FakeConnection):
            def close(self):
                super().close()
                raise OSError("target close failed")

        target = FailingCloseConnection()
        fake_psycopg2 = types.SimpleNamespace(
            connect=lambda dsn: source if dsn.endswith("/source") else target
        )

        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill, "_postgres_database_exists", return_value=False), \
             patch.object(drill.os.path, "getsize", return_value=128), \
             patch.object(
                 drill.subprocess, "run", return_value=types.SimpleNamespace(returncode=0)
             ), \
             patch.dict(sys.modules, {"psycopg2": fake_psycopg2}):
            with self.assertRaisesRegex(OSError, "target close failed"):
                drill.postgres_drill("postgresql://db.example/source")

        self.assertTrue(target.closed)
        self.assertTrue(source.closed)

    def test_postgres_drill_reports_dump_tempdir_cleanup_failure(self):
        source = FakeConnection(row_count=1)
        target = FakeConnection(row_count=1)
        fake_psycopg2 = types.SimpleNamespace(
            connect=lambda dsn: source if dsn.endswith("/source") else target
        )

        with tempfile.TemporaryDirectory(prefix="pgdrill-parent-") as parent:
            tempdir = os.path.join(parent, "scratch")
            os.mkdir(tempdir)
            with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill, "_postgres_database_exists", return_value=False), \
                 patch.object(drill.tempfile, "mkdtemp", return_value=tempdir), \
                 patch.object(drill.os.path, "getsize", return_value=128), \
                 patch.object(
                     drill.subprocess, "run", return_value=types.SimpleNamespace(returncode=0)
                 ), \
                 patch.object(drill.shutil, "rmtree", side_effect=OSError("cleanup denied")), \
                 patch.dict(sys.modules, {"psycopg2": fake_psycopg2}):
                with self.assertRaisesRegex(
                    RuntimeError, "could not remove temporary dump directory"
                ):
                    drill.postgres_drill("postgresql://db.example/source")

            self.assertTrue(source.closed)
            self.assertTrue(target.closed)
            self.assertTrue(os.path.isdir(tempdir))

    def test_postgres_drill_removes_dump_tempdir_if_scratch_cleanup_fails(self):
        with tempfile.TemporaryDirectory(prefix="pgdrill-test-") as parent:
            tempdir = os.path.join(parent, "scratch")
            os.mkdir(tempdir)
            source = FakeConnection(row_count=1)
            target = FakeConnection(row_count=1)
            fake_psycopg2 = types.SimpleNamespace(
                connect=lambda dsn: source if dsn.endswith("/source") else target
            )

            def fake_run(args, **kwargs):
                if args[0] == "psql" and args[-1].startswith("DROP DATABASE"):
                    raise drill.subprocess.CalledProcessError(1, args)
                return types.SimpleNamespace(returncode=0)

            with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill, "_postgres_database_exists", return_value=False), \
                 patch.object(drill.tempfile, "mkdtemp", return_value=tempdir), \
                 patch.object(drill.os.path, "getsize", return_value=128), \
                 patch.object(drill.subprocess, "run", side_effect=fake_run), \
                 patch.dict(sys.modules, {"psycopg2": fake_psycopg2}):
                with self.assertRaisesRegex(
                    RuntimeError, "could not remove its own scratch database"
                ):
                    drill.postgres_drill("postgresql://db.example/source")

            self.assertFalse(os.path.exists(tempdir), "temporary dump directory leaked")
            self.assertTrue(source.closed)
            self.assertTrue(target.closed)

    def test_main_returns_zero_for_sqlite_only(self):
        self.assertEqual(drill.main([]), 0)


if __name__ == "__main__":
    unittest.main()
