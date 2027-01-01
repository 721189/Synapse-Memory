"""PostgreSQL connection security policy shared by runtime and operations tools."""

from __future__ import annotations

import os
from typing import Any, Dict


def database_tls_required() -> bool:
    """Require certificate- and hostname-verified TLS by default in production.

    An explicit false override is intended only for isolated, trusted networks
    such as the repository's single-host Compose test stack.
    """
    configured = os.environ.get("SYNAPSE_REQUIRE_DB_TLS")
    if configured is None:
        return os.environ.get("NODE_ENV", "").strip().lower() == "production"
    value = configured.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError("SYNAPSE_REQUIRE_DB_TLS must be a boolean value.")


def _parse_dsn(dsn: str) -> Dict[str, Any]:
    """Use libpq's parser so URI and keyword DSNs receive identical validation."""
    try:
        from psycopg2.extensions import parse_dsn
    except ImportError:
        try:
            from psycopg.conninfo import conninfo_to_dict
        except ImportError:
            raise RuntimeError(
                "PostgreSQL driver is unavailable for DSN security validation."
            ) from None
        return conninfo_to_dict(dsn)
    return parse_dsn(dsn)


def validate_postgres_dsn(dsn: str, *, require_tls: bool | None = None) -> None:
    """Reject unsafe production DSNs, including remote use of the Compose TLS opt-out."""
    required = database_tls_required() if require_tls is None else require_tls
    production = os.environ.get("NODE_ENV", "").strip().lower() == "production"

    if not required and production:
        # The bundled Compose topology deliberately opts out because its
        # postgres-pgvector service is on a private single-host bridge without
        # TLS. Do not let that exception silently follow an operator who
        # repoints DATABASE_URL at a remote/shared endpoint. Requiring the
        # exact service host and rejecting libpq routing indirection keeps the
        # exception narrow; external production databases must use verify-full.
        try:
            parameters = _parse_dsn(dsn)
        except Exception:
            raise RuntimeError(
                "Production PostgreSQL DSN could not be parsed for TLS opt-out validation."
            ) from None
        host = str(parameters.get("host", "")).strip().lower().rstrip(".")
        # The bundled Compose DNS name and explicit loopback endpoints are
        # local-only targets. Loopback is also used by isolated CI PostgreSQL
        # services that intentionally run without TLS.
        local_hosts = {"postgres-pgvector", "localhost", "127.0.0.1", "::1"}
        if (
            host not in local_hosts
            or parameters.get("hostaddr")
            or parameters.get("service")
            or os.environ.get("PGHOSTADDR")
            or os.environ.get("PGSERVICE")
        ):
            raise RuntimeError(
                "Production PostgreSQL TLS opt-out is restricted to the bundled "
                "postgres-pgvector Compose service; enable SYNAPSE_REQUIRE_DB_TLS=true "
                "and sslmode=verify-full for external database endpoints."
            )
        return

    if not required:
        return
    try:
        parameters = _parse_dsn(dsn)
    except Exception:
        raise RuntimeError(
            "Production PostgreSQL DSN could not be parsed for TLS validation."
        ) from None
    sslmode = str(parameters.get("sslmode", "prefer")).strip().lower()
    if sslmode != "verify-full":
        raise RuntimeError(
            "Production PostgreSQL connections require sslmode=verify-full; "
            "configure sslrootcert when the system trust store is insufficient."
        )
