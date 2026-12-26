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
        with patch.dict(os.environ, {"SYNAPSE_REQUIRE_DB_TLS": "false"}):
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

    def test_trusted_private_network_override_skips_tls_parser(self):
        with patch.object(postgres_security, "_parse_dsn") as parser:
            postgres_security.validate_postgres_dsn(
                "postgresql://db.internal/app", require_tls=False
            )
        parser.assert_not_called()


if __name__ == "__main__":
    unittest.main()
