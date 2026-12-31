"""Operator CLI for staged, restart-safe content encryption rotation."""

import argparse
import hmac
import json
import os
import sys
from dataclasses import asdict
from typing import Any, Optional, Sequence

from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.encryption_rotation import (
    rotate_postgres_tenant,
    rotate_sqlite_store,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Re-encrypt stored Synapse Memory fields under the first key in "
            "SYNAPSE_ENCRYPTION_KEYS. Defaults to a non-mutating dry run."
        )
    )
    parser.add_argument(
        "--backend",
        choices=("sqlite", "postgres"),
        required=True,
        help="Storage backend to rotate.",
    )
    parser.add_argument(
        "--database-path",
        default="synapse_memory.db",
        help="SQLite database path (default: synapse_memory.db).",
    )
    parser.add_argument(
        "--tenant-id",
        help="Rotate exactly one tenant. Required for PostgreSQL.",
    )
    parser.add_argument(
        "--all-tenants",
        action="store_true",
        help="Explicitly allow all-tenant rotation for SQLite only.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=100,
        help="Rows per transaction (1-1000; default: 100).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Commit re-encryption batches. Without this flag the command is a dry run.",
    )
    parser.add_argument(
        "--expected-active-key-fingerprint",
        help=(
            "Required with --apply. Full SHA-256 fingerprint of the intended "
            "active key, as displayed by a preceding dry run."
        ),
    )
    return parser


def _validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.backend == "postgres":
        if not args.tenant_id:
            parser.error("--tenant-id is required for PostgreSQL rotation.")
        if args.all_tenants:
            parser.error("--all-tenants is supported only for SQLite.")
    elif not args.tenant_id and not args.all_tenants:
        parser.error(
            "SQLite rotation requires --tenant-id or an explicit --all-tenants acknowledgement."
        )

    if args.tenant_id and args.all_tenants:
        parser.error("Use either --tenant-id or --all-tenants, not both.")

    if args.apply and not args.expected_active_key_fingerprint:
        parser.error(
            "--expected-active-key-fingerprint is required with --apply; "
            "run a dry run first and confirm the active key."
        )


def _require_configured_key_source(backend: str) -> None:
    """Never let a maintenance command auto-generate a replacement key."""
    direct_sources = (
        "SYNAPSE_ENCRYPTION_KEYS",
        "SYNAPSE_ENCRYPTION_KEY",
        "SYNAPSE_ENCRYPTION_KEY_B64_FILE",
    )
    if any(os.environ.get(name, "").strip() for name in direct_sources):
        return

    kms_provider = os.environ.get("SYNAPSE_KMS_PROVIDER", "").strip()
    kms_ref = os.environ.get("SYNAPSE_KMS_KEY_REF", "").strip()
    if kms_provider and kms_ref:
        return

    if backend == "sqlite":
        local_key_file = (
            os.environ.get("SYNAPSE_KEY_FILE", "").strip() or ".synapse_key"
        )
        if os.path.isfile(local_key_file):
            return

    raise RuntimeError(
        "Encryption rotation requires an explicitly configured existing key. "
        "The maintenance CLI never creates a development key."
    )


def _close_postgres_store(store: object) -> None:
    pool = getattr(store, "_pool", None)
    if pool is not None:
        try:
            pool.closeall()
        except Exception:
            pass
        try:
            setattr(store, "_pool", None)
        except Exception:
            pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _validate_args(parser, args)

    store: Any = None
    postgres_store = False
    try:
        _require_configured_key_source(args.backend)
        provider = FernetEncryptionProvider()
        active_fingerprint = provider.active_key_fingerprint
        expected = args.expected_active_key_fingerprint
        if expected and not hmac.compare_digest(expected, active_fingerprint):
            parser.error(
                "The configured active encryption key does not match the expected fingerprint."
            )

        dry_run = not args.apply
        if args.backend == "sqlite":
            from synapse_memory.core.sqlite_db import SQLiteMemoryStore

            store = SQLiteMemoryStore(
                db_path=args.database_path,
                encryption_provider=provider,
                fail_closed=True,
            )
            report = rotate_sqlite_store(
                store,
                tenant_id=args.tenant_id,
                batch_size=args.batch_size,
                dry_run=dry_run,
            )
        else:
            dsn = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
            if not dsn:
                parser.error(
                    "PostgreSQL rotation requires DATABASE_URL or POSTGRES_URL "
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
            postgres_store = True
            report = rotate_postgres_tenant(
                store,
                tenant_id=args.tenant_id,
                batch_size=args.batch_size,
                dry_run=dry_run,
            )

        if args.apply and report.scanned_records == 0:
            raise RuntimeError(
                "No memory records matched the requested rotation scope; "
                "verify the database and tenant before applying."
            )

        print(json.dumps(asdict(report), sort_keys=True))
        return 0
    except SystemExit:
        raise
    except Exception as exc:
        # Do not print driver diagnostics, DSNs, ciphertext, or secret material.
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
        if store is not None:
            if postgres_store:
                _close_postgres_store(store)
            else:
                try:
                    store.close()
                except Exception:
                    pass


if __name__ == "__main__":
    raise SystemExit(main())
