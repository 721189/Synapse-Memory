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
    """Reject production PostgreSQL DSNs without full CA + hostname verification."""
    required = database_tls_required() if require_tls is None else require_tls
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
            "configure a trusted CA using sslrootcert when the system trust store is insufficient."
        )
