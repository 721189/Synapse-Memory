"""Dry-run-first operator CLI for reviewed legacy plaintext reconciliation."""

import argparse
import hmac
import json
import os
import sys
from dataclasses import asdict
from typing import Any, Optional, Sequence

from synapse_memory.cli.encryption_rotation_cli import _require_configured_key_source
from synapse_memory.core.auth import SecurityManager
from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.encryption_reconciliation import (
    build_legacy_plaintext_audit_writer,
    reconcile_postgres_legacy_plaintext,
    reconcile_sqlite_legacy_plaintext,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Encrypt only independently reviewed legacy plaintext records from a "
            "tenant-scoped manifest. Defaults to a non-mutating dry run."
        )
    )
    parser.add_argument("--backend", choices=("sqlite", "postgres"), required=True)
    parser.add_argument("--database-path", default="synapse_memory.db")
    parser.add_argument(
        "--tenant-id",
        required=True,
        help="Exactly one concrete tenant; cross-tenant reconciliation is not supported.",
    )
    parser.add_argument(
        "--manifest",
        required=True,
        help="Path to the operator-reviewed JSON manifest (record IDs, hashes, evidence references only).",
    )
    parser.add_argument("--batch-size", type=int, default=100)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Commit changes. Without this flag the command performs a dry run.",
    )
    parser.add_argument(
        "--expected-active-key-fingerprint",
        help="Required with --apply; copy the exact fingerprint from the reviewed dry-run output.",
    )
    return parser


def _close_postgres_pool(owner: Any) -> None:
    active_pool = getattr(owner, "_pool", None)
    if active_pool is not None:
        try:
            active_pool.closeall()
        except Exception:
            pass
        try:
            owner._pool = None
        except Exception:
            pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.apply and not args.expected_active_key_fingerprint:
        parser.error("--apply requires --expected-active-key-fingerprint from a reviewed dry run.")

    store: Any = None
    audit_manager: Any = None
    postgres = args.backend == "postgres"
    try:
        _require_configured_key_source(args.backend)
        provider = FernetEncryptionProvider()
        if args.expected_active_key_fingerprint and not hmac.compare_digest(
            args.expected_active_key_fingerprint, provider.active_key_fingerprint
        ):
            parser.error("Configured active key does not match the reviewed fingerprint.")

        try:
            with open(args.manifest, "r", encoding="utf-8") as manifest_file:
                manifest = json.load(manifest_file)
        except (OSError, json.JSONDecodeError):
            raise RuntimeError("Could not read a valid JSON reconciliation manifest.") from None
        if not isinstance(manifest, list) or not manifest:
            raise RuntimeError("The reconciliation manifest must be a non-empty JSON array.")

        if args.backend == "sqlite":
            if args.database_path == ":memory:" or not os.path.isfile(args.database_path):
                raise RuntimeError(
                    "SQLite reconciliation requires an existing database file; no database was created."
                )
            from synapse_memory.core.sqlite_db import SQLiteMemoryStore

            store = SQLiteMemoryStore(
                db_path=args.database_path,
                encryption_provider=provider,
                fail_closed=True,
            )
            audit_manager = SecurityManager(
                db_path=args.database_path,
                fail_closed=True,
                validate_schema_only=True,
            )
            reconcile = reconcile_sqlite_legacy_plaintext
        else:
            dsn = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
            if not dsn:
                parser.error(
                    "PostgreSQL reconciliation requires DATABASE_URL or POSTGRES_URL "
                    "configured for the least-privilege runtime role."
                )
            from synapse_memory.core.pgvector_db import PGVectorMemoryStore

            store = PGVectorMemoryStore(
                connection_string=dsn,
                encryption_provider=provider,
                auto_init=True,
                fail_closed=True,
                apply_schema=False,
            )
            audit_manager = SecurityManager(
                connection_string=dsn,
                fail_closed=True,
                validate_schema_only=True,
            )
            reconcile = reconcile_postgres_legacy_plaintext

        audit_writer = (
            build_legacy_plaintext_audit_writer(audit_manager) if args.apply else None
        )
        report = reconcile(
            store,
            tenant_id=args.tenant_id,
            manifest=manifest,
            batch_size=args.batch_size,
            dry_run=not args.apply,
            audit_writer=audit_writer,
            expected_active_key_fingerprint=(
                args.expected_active_key_fingerprint if args.apply else None
            ),
        )
        print(json.dumps(asdict(report), sort_keys=True))
        return 0
    except SystemExit:
        raise
    except Exception as exc:
        message = str(exc)
        if not message or len(message) > 240:
            message = type(exc).__name__
        print(
            json.dumps(
                {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "message": message,
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 2
    finally:
        if postgres:
            if store is not None:
                _close_postgres_pool(store)
            if audit_manager is not None:
                _close_postgres_pool(audit_manager)
        elif store is not None:
            try:
                store.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
