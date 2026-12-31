"""Read-only operator CLI for encrypted memory field inventory."""
import argparse
import json
import os
import sys
from typing import Optional, Sequence

from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.cli.encryption_rotation_cli import _require_configured_key_source
from synapse_memory.core.encryption_inventory import (
    inventory_postgres_tenant,
    inventory_sqlite_store,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only inventory of encrypted memory fields; ambiguous values are never assumed plaintext."
    )
    parser.add_argument("--backend", choices=("sqlite", "postgres"), required=True)
    parser.add_argument("--database-path", default="synapse_memory.db")
    parser.add_argument("--tenant-id")
    parser.add_argument("--all-tenants", action="store_true")
    parser.add_argument("--batch-size", type=int, default=100)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.backend == "postgres" and (not args.tenant_id or args.all_tenants):
        parser.error("PostgreSQL inventory requires exactly one --tenant-id.")
    if args.backend == "sqlite" and (bool(args.tenant_id) == bool(args.all_tenants)):
        parser.error("SQLite inventory requires exactly one of --tenant-id or --all-tenants.")
    try:
        _require_configured_key_source(args.backend)
        provider = FernetEncryptionProvider()
        if args.backend == "sqlite":
            if args.database_path == ":memory:" or not os.path.isfile(args.database_path):
                raise RuntimeError(
                    "SQLite inventory requires an existing database file; no database was created."
                )
            from synapse_memory.core.sqlite_db import SQLiteMemoryStore
            sqlite_store = SQLiteMemoryStore(
                db_path=args.database_path, encryption_provider=provider, fail_closed=True
            )
            try:
                report = inventory_sqlite_store(
                    sqlite_store, tenant_id=args.tenant_id, batch_size=args.batch_size
                )
            finally:
                sqlite_store.close()
        else:
            dsn = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
            if not dsn:
                parser.error("PostgreSQL inventory requires DATABASE_URL or POSTGRES_URL for the runtime role.")
            from synapse_memory.core.pgvector_db import PGVectorMemoryStore
            pg_store = PGVectorMemoryStore(
                connection_string=dsn, encryption_provider=provider,
                auto_init=True, fail_closed=True, apply_schema=False,
            )
            try:
                report = inventory_postgres_tenant(
                    pg_store, tenant_id=args.tenant_id, batch_size=args.batch_size
                )
            finally:
                pool = getattr(pg_store, "_pool", None)
                if pool is not None:
                    pool.closeall()
                    pg_store._pool = None
        print(json.dumps(report.to_dict(), sort_keys=True))
        return 0
    except SystemExit:
        raise
    except Exception as exc:
        message = str(exc)
        if not message or len(message) > 240:
            message = type(exc).__name__
        print(json.dumps({"status": "error", "error_type": type(exc).__name__, "message": message}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
