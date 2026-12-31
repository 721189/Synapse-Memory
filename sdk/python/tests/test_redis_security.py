"""Regression tests for production Redis transport security."""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from synapse_memory.core.redis_security import redis_tls_required, validate_redis_url
from synapse_memory.core.rate_limiter import InProcessRateLimiter, build_rate_limiter


class TestRedisTlsPolicy(unittest.TestCase):
    def test_production_defaults_to_tls(self):
        with patch.dict(os.environ, {"NODE_ENV": "production"}, clear=False):
            os.environ.pop("SYNAPSE_REQUIRE_REDIS_TLS", None)
            self.assertTrue(redis_tls_required())

    def test_explicit_override_is_parsed_strictly(self):
        with patch.dict(os.environ, {"SYNAPSE_REQUIRE_REDIS_TLS": "false"}):
            self.assertFalse(redis_tls_required())
        with patch.dict(os.environ, {"SYNAPSE_REQUIRE_REDIS_TLS": "true"}):
            self.assertTrue(redis_tls_required())
        with patch.dict(os.environ, {"SYNAPSE_REQUIRE_REDIS_TLS": "sometimes"}):
            with self.assertRaisesRegex(RuntimeError, "must be a boolean"):
                redis_tls_required()

    def test_plaintext_redis_is_rejected_when_tls_is_required(self):
        with self.assertRaisesRegex(RuntimeError, "require rediss://"):
            validate_redis_url("redis://cache.example.invalid:6379/0", require_tls=True)

    def test_rediss_is_accepted_with_default_certificate_verification(self):
        validate_redis_url("rediss://cache.example.invalid:6380/0", require_tls=True)

    def test_tls_downgrade_query_parameters_are_rejected(self):
        cases = (
            "rediss://cache.example.invalid/0?ssl_cert_reqs=none",
            "rediss://cache.example.invalid/0?ssl_cert_reqs=optional",
            "rediss://cache.example.invalid/0?ssl_check_hostname=false",
        )
        for url in cases:
            with self.subTest(url=url):
                with self.assertRaises(RuntimeError):
                    validate_redis_url(url, require_tls=True)

    def test_invalid_scheme_and_missing_host_are_rejected(self):
        for url in ("http://cache.example.invalid", "redis:///0", "not-a-url"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    validate_redis_url(url, require_tls=False)

    def test_local_private_network_can_use_plaintext_only_with_explicit_override(self):
        validate_redis_url("redis://redis-state:6379/0", require_tls=False)

    def test_production_tls_opt_out_rejects_remote_redis(self):
        with patch.dict(
            os.environ,
            {"NODE_ENV": "production", "SYNAPSE_REQUIRE_REDIS_TLS": "false"},
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "restricted to the bundled"):
                validate_redis_url("redis://cache.example.invalid:6379/0")

    def test_production_tls_opt_out_allows_bundled_and_loopback_redis(self):
        allowed_hosts = ("redis-state", "localhost", "127.0.0.1", "::1")
        with patch.dict(
            os.environ,
            {"NODE_ENV": "production", "SYNAPSE_REQUIRE_REDIS_TLS": "false"},
            clear=True,
        ):
            for host in allowed_hosts:
                with self.subTest(host=host):
                    authority = "[" + host + "]" if ":" in host else host
                    validate_redis_url("redis://" + authority + ":6379/0")

    def test_production_tls_opt_out_rejects_empty_or_invalid_hosts(self):
        with patch.dict(
            os.environ,
            {"NODE_ENV": "production", "SYNAPSE_REQUIRE_REDIS_TLS": "false"},
            clear=True,
        ):
            for url in ("redis:///0", "redis://cache.example.invalid/0"):
                with self.subTest(url=url):
                    if url == "redis:///0":
                        with self.assertRaises(ValueError):
                            validate_redis_url(url)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "restricted to the bundled"):
                            validate_redis_url(url)

    def test_production_policy_fails_before_availability_fallback(self):
        with patch.dict(
            os.environ,
            {"NODE_ENV": "production", "SYNAPSE_REQUIRE_REDIS_TLS": "true"},
        ):
            with self.assertRaisesRegex(RuntimeError, "require rediss://"):
                build_rate_limiter("redis://cache.example.invalid:6379/0")

    def test_rediss_client_enables_certificate_and_hostname_verification(self):
        client = Mock()
        client.register_script.return_value = Mock()
        driver = SimpleNamespace(Redis=SimpleNamespace(from_url=Mock(return_value=client)))
        with patch.dict(sys.modules, {"redis": driver}):
            result = build_rate_limiter("rediss://cache.example.invalid:6380/0")

        driver.Redis.from_url.assert_called_once_with(
            "rediss://cache.example.invalid:6380/0",
            socket_connect_timeout=2.0,
            socket_timeout=2.0,
            decode_responses=False,
            ssl_cert_reqs="required",
            ssl_check_hostname=True,
        )
        self.assertEqual(result.backend, "redis")

    def test_missing_url_retains_single_process_fallback(self):
        self.assertIsInstance(build_rate_limiter(""), InProcessRateLimiter)


if __name__ == "__main__":
    unittest.main()
