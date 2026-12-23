"""Tests for the executable backup/restore drill.

Covers ordinary database recovery plus persistence of DPDP erasure tombstones
and signed, tenant-bound receipts across a clean SQLite restore.
"""

import os
import sys
import tempfile
import unittest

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
        self.assertEqual(evidence["erasure_tombstones"], 1)
        self.assertEqual(evidence["verified_receipts"], 1)
        self.assertTrue(evidence["tombstone_receipt_hash_matches"])
        self.assertTrue(evidence["tombstone_reingestion_blocked"])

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

    def test_main_returns_zero_for_sqlite_only(self):
        self.assertEqual(drill.main([]), 0)

    def test_uri_password_overrides_inherited_pgpassword_in_child_environment(self):
        from unittest.mock import patch

        with tempfile.TemporaryDirectory(prefix="pg-dsn-test-") as workdir:
            with patch.dict(os.environ, {"PGPASSWORD": "unrelated-inherited-secret"}):
                _source, _target, env = drill._postgres_drill_dsns(
                    "postgresql://ops:uri%3Asecret@db.example/customer?sslmode=require",
                    "synapse_drill_restore_abcdef123456",
                    workdir,
                )
            self.assertNotIn("PGPASSWORD", env)
            self.assertIn("PGPASSFILE", env)

    def test_postgres_dsns_preserve_uri_options_and_keep_password_out_of_argv(self):
        with tempfile.TemporaryDirectory(prefix="pg-dsn-test-") as workdir:
            source, target, env = drill._postgres_drill_dsns(
                "postgresql://ops:pa%3Ass%5Cword@db.example:5432/customer%5Fdata"
                "?sslmode=require&application_name=erasure-drill",
                "synapse_drill_restore_abcdef123456",
                workdir,
            )
            from urllib.parse import urlsplit

            source_parts = urlsplit(source)
            target_parts = urlsplit(target)
            self.assertIsNone(source_parts.password)
            self.assertIsNone(target_parts.password)
            self.assertEqual(source_parts.path, "/customer%5Fdata")
            self.assertEqual(target_parts.path, "/synapse_drill_restore_abcdef123456")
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
                "?password=secret%3Avalue&sslmode=require",
                "synapse_drill_restore_abcdef123456",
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
                self.assertEqual(handle.read(), "*:*:*:*:secret\\:value\\n")

    def test_postgres_dsns_reject_sslpassword_query_secrets(self):
        with tempfile.TemporaryDirectory(prefix="pg-dsn-test-") as workdir:
            with self.assertRaisesRegex(ValueError, "sslpassword"):
                drill._postgres_drill_dsns(
                    "postgresql://ops@db.example/customer?sslpassword=secret",
                    "synapse_drill_restore_abcdef123456",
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

    def test_postgres_requires_explicit_source_clone_opt_in(self):
        with self.assertRaises(SystemExit) as raised:
            drill.main(["--postgres", "--database-url", "postgresql://localhost/sanitized_test"])
        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
