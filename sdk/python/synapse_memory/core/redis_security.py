"""Production Redis transport policy."""

from __future__ import annotations

import os
from urllib.parse import parse_qs, urlsplit


def redis_tls_required() -> bool:
    """Require TLS for configured Redis endpoints in production by default."""
    configured = os.environ.get("SYNAPSE_REQUIRE_REDIS_TLS")
    if configured is None:
        return os.environ.get("NODE_ENV", "").strip().lower() == "production"
    value = configured.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError("SYNAPSE_REQUIRE_REDIS_TLS must be a boolean value.")


def validate_redis_url(url: str, *, require_tls: bool | None = None) -> None:
    """Reject insecure Redis transport and TLS-verification downgrades."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("REDIS_URL must be a non-empty Redis URL.")
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        # Accessing port also validates malformed bracket/port syntax.
        _ = parsed.port
    except ValueError:
        raise ValueError("REDIS_URL is not a valid Redis URL.") from None
    if parsed.scheme not in {"redis", "rediss"} or not hostname:
        raise ValueError("REDIS_URL must use redis:// or rediss:// with a hostname.")

    required = redis_tls_required() if require_tls is None else require_tls
    production = os.environ.get("NODE_ENV", "").strip().lower() == "production"

    if not required and production:
        # The bundled single-host Compose topology uses redis-state on its
        # private bridge without TLS. Do not let that opt-out follow an
        # operator who repoints REDIS_URL at a remote/shared service.
        normalized_host = hostname.strip().lower().rstrip(".")
        local_hosts = {"redis-state", "localhost", "127.0.0.1", "::1"}
        if normalized_host not in local_hosts:
            raise RuntimeError(
                "Production Redis TLS opt-out is restricted to the bundled "
                "redis-state service or loopback; enable "
                "SYNAPSE_REQUIRE_REDIS_TLS=true and use rediss:// for external endpoints."
            )

    if required and parsed.scheme != "rediss":
        raise RuntimeError(
            "Production Redis connections require rediss:// with certificate verification."
        )

    if parsed.scheme == "rediss":
        options = parse_qs(parsed.query, keep_blank_values=True)
        cert_reqs = options.get("ssl_cert_reqs", [])
        if any(
            value.strip().lower() not in {"required", "cert_required"}
            for value in cert_reqs
        ):
            raise RuntimeError("Redis TLS certificate verification cannot be disabled.")
        hostname_checks = options.get("ssl_check_hostname", [])
        if any(
            value.strip().lower() not in {"1", "true", "yes", "on"}
            for value in hostname_checks
        ):
            raise RuntimeError("Redis TLS hostname verification cannot be disabled.")
