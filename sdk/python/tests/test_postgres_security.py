"""Production PostgreSQL DSN TLS policy regression tests."""

import os
import unittest
from unittest.mock import patch

from synapse_memory.core import postgres_security


class TestProductionPostgresTlsPolicy(unittest.TestCase):
    def test_production_defaults_to_full_tls_verification(self):
        with patch.dict(os.environ, {"NODE_ENV": "production"}, clear=False):
            os.environ.pop("SYNAPSE_REQUIRE_DB_TLS", None)
            self.assertTrue(postgres_security.database_tls_required())

    def test_explicit_boolean_override_is_validated(self):
        with patch.dict(os.environ, {"SYNAPSE_REQUIRE_DB_TLS": "false"}, clear=True):
            self.assertFalse(postgres_security.database_tls_required())
        with patch.dict(os.environ, {"SYNAPSE_REQUIRE_DB_TLS": "true"}):
            self.assertTrue(postgres_security.database_tls_required())
        with patch.dict(os.environ, {"SYNAPSE_REQUIRE_DB_TLS": "sometimes"}):
            with self.assertRaisesRegex(RuntimeError, "must be a boolean"):
                postgres_security.database_tls_required()

    def test_verify_full_is_accepted(self):
        with patch.object(
            postgres_security, "_parse_dsn", return_value={"sslmode": "verify-full"}
        ):
            postgres_security.validate_postgres_dsn(
                "postgresql://db.example.invalid/app", require_tls=True
            )

    def test_libpq_parses_uri_and_keyword_dsns_without_network_access(self):
        try:
            from psycopg2.extensions import parse_dsn
        except ImportError:
            self.skipTest("psycopg2 libpq parser is not installed")

        uri = "postgresql://user:password@db.example.invalid/app?sslmode=verify-full"
        keyword = (
            "host=db.example.invalid dbname=app user=user "
            "password=password sslmode=verify-full"
        )
        for dsn in (uri, keyword):
            with self.subTest(dsn_type="uri" if "://" in dsn else "keyword"):
                self.assertEqual(parse_dsn(dsn)["sslmode"], "verify-full")
                postgres_security.validate_postgres_dsn(dsn, require_tls=True)

    def test_libpq_parser_rejects_uri_with_tls_downgrade(self):
        for mode in ("disable", "prefer", "require", "verify-ca"):
            dsn = (
                "postgresql://user:password@db.example.invalid/app"
                "?sslmode=" + mode
            )
            with self.subTest(sslmode=mode):
                with self.assertRaisesRegex(RuntimeError, "sslmode=verify-full"):
                    postgres_security.validate_postgres_dsn(dsn, require_tls=True)

    def test_missing_sslmode_is_rejected(self):
        with patch.object(postgres_security, "_parse_dsn", return_value={}):
            with self.assertRaisesRegex(RuntimeError, "sslmode=verify-full"):
                postgres_security.validate_postgres_dsn(
                    "postgresql://db.example.invalid/app", require_tls=True
                )

    def test_encryption_without_hostname_verification_is_rejected(self):
        for mode in ("require", "verify-ca", "prefer", "disable"):
            with self.subTest(sslmode=mode):
                with patch.object(
                    postgres_security, "_parse_dsn", return_value={"sslmode": mode}
                ):
                    with self.assertRaisesRegex(RuntimeError, "sslmode=verify-full"):
                        postgres_security.validate_postgres_dsn(
                            "postgresql://db.example.invalid/app", require_tls=True
                        )

    def test_invalid_dsn_fails_closed_without_driver_details(self):
        with patch.object(
            postgres_security, "_parse_dsn", side_effect=ValueError("password=secret")
        ):
            with self.assertRaisesRegex(
                RuntimeError, "could not be parsed for TLS validation"
            ) as raised:
                postgres_security.validate_postgres_dsn(
                    "not-a-valid-dsn", require_tls=True
                )
        self.assertNotIn("secret", str(raised.exception))

    def test_trusted_private_network_override_skips_tls_parser_outside_production(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(postgres_security, "_parse_dsn") as parser:
                postgres_security.validate_postgres_dsn(
                    "postgresql://db.internal/app", require_tls=False
                )
        parser.assert_not_called()

    def test_production_tls_opt_out_rejects_remote_database(self):
        with patch.dict(
            os.environ,
            {"NODE_ENV": "production", "SYNAPSE_REQUIRE_DB_TLS": "false"},
            clear=True,
        ):
            with patch.object(
                postgres_security,
                "_parse_dsn",
                return_value={"host": "db.example.invalid"},
            ):
                with self.assertRaisesRegex(RuntimeError, "restricted to the bundled"):
                    postgres_security.validate_postgres_dsn(
                        "postgresql://db.example.invalid/app"
                    )

    def test_production_tls_opt_out_allows_bundled_and_loopback_hosts(self):
        allowed_hosts = ("postgres-pgvector", "localhost", "127.0.0.1", "::1")
        with patch.dict(
            os.environ,
            {"NODE_ENV": "production", "SYNAPSE_REQUIRE_DB_TLS": "false"},
            clear=True,
        ):
            for host in allowed_hosts:
                with self.subTest(host=host):
                    with patch.object(
                        postgres_security, "_parse_dsn", return_value={"host": host}
                    ):
                        postgres_security.validate_postgres_dsn(
                            "postgresql://" + host + "/app"
                        )

    def test_production_tls_opt_out_rejects_libpq_environment_routing(self):
        for key, value in (
            ("PGHOSTADDR", "203.0.113.10"),
            ("PGSERVICE", "remote-db"),
        ):
            with self.subTest(variable=key):
                with patch.dict(
                    os.environ,
                    {
                        "NODE_ENV": "production",
                        "SYNAPSE_REQUIRE_DB_TLS": "false",
                        key: value,
                    },
                    clear=True,
                ):
                    with patch.object(
                        postgres_security,
                        "_parse_dsn",
                        return_value={"host": "postgres-pgvector"},
                    ):
                        with self.assertRaisesRegex(
                            RuntimeError, "restricted to the bundled"
                        ):
                            postgres_security.validate_postgres_dsn(
                                "postgresql://postgres-pgvector/app"
                            )
    def test_production_tls_opt_out_rejects_hostaddr_or_service_routing(self):
        with patch.dict(
            os.environ,
            {"NODE_ENV": "production", "SYNAPSE_REQUIRE_DB_TLS": "false"},
            clear=True,
        ):
            cases = (
                {"host": "postgres-pgvector", "hostaddr": "203.0.113.10"},
                {"host": "postgres-pgvector", "service": "remote-db"},
            )
            for parameters in cases:
                with self.subTest(parameters=parameters):
                    with patch.object(
                        postgres_security, "_parse_dsn", return_value=parameters
                    ):
                        with self.assertRaisesRegex(RuntimeError, "restricted to the bundled"):
                            postgres_security.validate_postgres_dsn(
                                "postgresql://postgres-pgvector/app"
                            )


if __name__ == "__main__":
    unittest.main()
