"""Runtime configuration guards for database deployment topology."""

from __future__ import annotations

from typing import Optional


def resolve_apply_db_schema(
    configured_value: Optional[str],
    *,
    is_production: bool,
    has_database_url: bool,
    storage_backend: str,
) -> bool:
    """Resolve schema bootstrap mode without allowing privileged production API DSNs.

    Local development keeps the historical single-role default. Production
    PostgreSQL traffic must use a pre-migrated schema and the least-privilege
    runtime DSN; schema changes belong in a separate migration process.
    """
    postgres_backend = (
        has_database_url
        and str(storage_backend or "").strip().lower() in {"auto", "pgvector"}
    )
    default_value = "false" if is_production and postgres_backend else "true"
    apply_schema = (
        (configured_value if configured_value is not None else default_value).lower()
        == "true"
    )
    if is_production and postgres_backend and apply_schema:
        raise RuntimeError(
            "Production PostgreSQL API runtime must set SYNAPSE_APPLY_DB_SCHEMA=false "
            "and use the pre-migrated least-privilege runtime DATABASE_URL; run DDL "
            "separately with the migration role."
        )
    return apply_schema
