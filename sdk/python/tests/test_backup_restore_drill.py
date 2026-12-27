"""Tests for the executable backup/restore drill (scripts/backup_restore_drill.py).

Runs the SQLite drill end-to-end (backup -> clean restore -> decrypt with the
same key -> ledger check -> wrong-key fail-safe) and asserts the Postgres path
degrades to a reported SKIP rather than raising.
"""

import os
import sys
import tempfile
import unittest
import re
import types
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import backup_restore_drill as drill  # noqa: E402
from synapse_memory.core.migrations import CURRENT_SCHEMA_VERSION  # noqa: E402


class TestBackupRestoreDrill(unittest.TestCase):
    def test_sqlite_drill_passes(self):
        workdir = tempfile.mkdtemp(prefix="drill-test-")
        evidence = drill.sqlite_drill(workdir)
        self.assertEqual(evidence["rows"], 6)
        self.assertEqual(evidence["tenants"], {"acme": 3, "globex": 3})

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

    def test_postgres_drill_skips_without_dsn(self):
        self.assertFalse(drill.postgres_drill(""))

    def test_postgres_restore_target_names_are_unique_and_sql_safe(self):
        first = drill._postgres_restore_target_name()
        second = drill._postgres_restore_target_name()
        self.assertRegex(first, r"^synapse_drill_restore_[0-9a-f]{12}$")
        self.assertNotEqual(first, second)
        self.assertNotEqual(first, "synapse_drill_restore")

    def test_postgres_restore_dsn_preserves_query_options(self):
        dsn = drill._postgres_restore_dsn(
            "postgresql://user:secret@db.example/source?sslmode=require&connect_timeout=5",
            "synapse_drill_restore_0123456789ab",
        )
        self.assertEqual(
            dsn,
            "postgresql://user:secret@db.example/synapse_drill_restore_0123456789ab"
            "?sslmode=require&connect_timeout=5",
        )

    def test_postgres_drill_creates_and_drops_only_its_own_scratch_database(self):
        class FakeCursor:
            def __init__(self):
                self.last_query = ""

            def execute(self, query):
                self.last_query = query

            def fetchone(self):
                if "count(*)" in self.last_query:
                    return (6,)
                if "max(version)" in self.last_query:
                    return (CURRENT_SCHEMA_VERSION,)
                raise AssertionError("unexpected PostgreSQL verification query: " + self.last_query)

        class FakeConnection:
            def __init__(self):
                self.closed = False

            def cursor(self):
                return FakeCursor()

            def close(self):
                self.closed = True

        source_connection = FakeConnection()
        target_connection = FakeConnection()
        fake_psycopg2 = types.SimpleNamespace(
            connect=lambda dsn: source_connection if dsn.endswith("/source?sslmode=require")
            else target_connection
        )

        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return types.SimpleNamespace(returncode=0)

        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill.os.path, "getsize", return_value=128), \
             patch.object(drill.subprocess, "run", side_effect=fake_run), \
             patch.dict(sys.modules, {"psycopg2": fake_psycopg2}):
            self.assertTrue(
                drill.postgres_drill(
                    "postgresql://user:secret@db.example/source?sslmode=require"
                )
            )

        create_commands = [
            args[-1] for args in calls
            if args[0] == "psql" and args[-2] == "-c"
            and args[-1].startswith("CREATE DATABASE")
        ]
        drop_commands = [
            args[-1] for args in calls
            if args[0] == "psql" and args[-2] == "-c"
            and args[-1].startswith("DROP DATABASE")
        ]
        self.assertEqual(len(create_commands), 1)
        self.assertEqual(len(drop_commands), 1)
        created_name = re.search(r'"(synapse_drill_restore_[0-9a-f]{12})"', create_commands[0]).group(1)
        self.assertEqual(drop_commands[0], f'DROP DATABASE "{created_name}";')
        self.assertNotIn("DROP DATABASE IF EXISTS", " ".join(drop_commands))
        restore_call = next(args for args in calls if args[0] == "pg_restore")
        self.assertIn(f"/{created_name}?sslmode=require", restore_call[2])
        self.assertTrue(source_connection.closed)
        self.assertTrue(target_connection.closed)

    def test_postgres_drill_cleans_its_scratch_database_when_restore_fails(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if args[0] == "pg_restore":
                raise drill.subprocess.CalledProcessError(1, args)
            return types.SimpleNamespace(returncode=0)

        fake_psycopg2 = types.SimpleNamespace()
        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill.os.path, "getsize", return_value=128), \
             patch.object(drill.subprocess, "run", side_effect=fake_run), \
             patch.dict(sys.modules, {"psycopg2": fake_psycopg2}):
            with self.assertRaises(drill.subprocess.CalledProcessError):
                drill.postgres_drill("postgresql://user:secret@db.example/source")

        create_sql = next(args[-1] for args in calls if args[0] == "psql" and args[-1].startswith("CREATE DATABASE"))
        drop_sql = next(args[-1] for args in calls if args[0] == "psql" and args[-1].startswith("DROP DATABASE"))
        created_name = re.search(r'"(synapse_drill_restore_[0-9a-f]{12})"', create_sql).group(1)
        self.assertEqual(drop_sql, f'DROP DATABASE "{created_name}";')

    def test_postgres_drill_skips_without_psycopg2_verification(self):
        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill.subprocess, "run") as run, \
             patch.dict(sys.modules, {"psycopg2": None}):
            self.assertFalse(
                drill.postgres_drill("postgresql://user:secret@db.example/source")
            )
        run.assert_not_called()

    def test_postgres_drill_closes_source_when_target_connection_fails(self):
        class FakeConnection:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        source_connection = FakeConnection()
        connection_attempts = []

        def connect(dsn):
            connection_attempts.append(dsn)
            if len(connection_attempts) == 1:
                return source_connection
            raise ConnectionError("target connection unavailable")

        fake_psycopg2 = types.SimpleNamespace(connect=connect)
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return types.SimpleNamespace(returncode=0)

        with patch.object(drill, "_pg_tools_available", return_value=True), \
             patch.object(drill.os.path, "getsize", return_value=128), \
             patch.object(drill.subprocess, "run", side_effect=fake_run), \
             patch.dict(sys.modules, {"psycopg2": fake_psycopg2}):
            with self.assertRaises(ConnectionError):
                drill.postgres_drill("postgresql://user:secret@db.example/source")

        self.assertTrue(source_connection.closed)
        drop_sql = next(
            args[-1] for args in calls
            if args[0] == "psql" and args[-1].startswith("DROP DATABASE")
        )
        self.assertRegex(drop_sql, r'^DROP DATABASE "synapse_drill_restore_[0-9a-f]{12}";    def test_main_returns_zero_for_sqlite_only(self):
        self.assertEqual(drill.main([]), 0)


if __name__ == "__main__":
    unittest.main()
)

    def test_postgres_drill_removes_dump_tempdir_if_scratch_cleanup_fails(self):
        tempdir = tempfile.mkdtemp(prefix="pgdrill-cleanup-test-")

        class FakeCursor:
            def __init__(self):
                self.query = ""

            def execute(self, query):
                self.query = query

            def fetchone(self):
                if "count(*)" in self.query:
                    return (1,)
                if "max(version)" in self.query:
                    return (CURRENT_SCHEMA_VERSION,)
                raise AssertionError("unexpected query " + self.query)

        class FakeConnection:
            def __init__(self):
                self.closed = False

            def cursor(self):
                return FakeCursor()

            def close(self):
                self.closed = True

        source = FakeConnection()
        target = FakeConnection()
        fake_psycopg2 = types.SimpleNamespace(
            connect=lambda dsn: source if dsn.endswith("/source") else target
        )
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if args[0] == "psql" and args[-1].startswith("DROP DATABASE"):
                raise drill.subprocess.CalledProcessError(1, args)
            return types.SimpleNamespace(returncode=0)

        try:
            with patch.object(drill, "_pg_tools_available", return_value=True), \
                 patch.object(drill.tempfile, "mkdtemp", return_value=tempdir), \
                 patch.object(drill.os.path, "getsize", return_value=128), \
                 patch.object(drill.subprocess, "run", side_effect=fake_run), \
                 patch.dict(sys.modules, {"psycopg2": fake_psycopg2}):
                with self.assertRaisesRegex(RuntimeError, "could not remove its own scratch database"):
                    drill.postgres_drill("postgresql://user:secret@db.example/source")

            self.assertFalse(os.path.exists(tempdir), "temporary dump directory leaked on cleanup failure")
            self.assertTrue(source.closed)
            self.assertTrue(target.closed)
        finally:
            if os.path.exists(tempdir):
                import shutil
                shutil.rmtree(tempdir, ignore_errors=True)

    def test_main_returns_zero_for_sqlite_only(self):
        self.assertEqual(drill.main([]), 0)


if __name__ == "__main__":
    unittest.main()
