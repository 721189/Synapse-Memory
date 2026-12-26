"""Offline verifier for signed Synapse Memory erasure receipts."""
from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from synapse_memory.compliance.erasure_receipt import (
    verify_signed_receipt,
)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="synapse-memory-verify-erasure-receipt",
        description="Verify the digest and Ed25519 signature of a Synapse Memory erasure receipt.",
    )
    parser.add_argument("receipt", help="Path to the receipt JSON file")
    parser.add_argument(
        "--public-key",
        required=True,
        help="Path to a file containing the base64-encoded 32-byte Ed25519 public key",
    )
    parser.add_argument(
        "--expected-previous-hash",
        default=None,
        help="Optional expected previous receipt SHA-256 digest for chain-link verification",
    )
    parser.add_argument(
        "--expected-tenant-ref",
        default=None,
        help="Optional expected pseudonymous tenant reference (required to verify archive association)",
    )
    args = parser.parse_args(argv)

    try:
        receipt = json.loads(Path(args.receipt).read_text(encoding="utf-8"))
        encoded_key = Path(args.public_key).read_text(encoding="ascii").strip()
        public_key_bytes = base64.b64decode(encoded_key, validate=True)
        if len(public_key_bytes) != 32:
            raise ValueError("Ed25519 public key must decode to exactly 32 bytes")
        public_key = Ed25519PublicKey.from_public_bytes(public_key_bytes)
        digest = verify_signed_receipt(
            receipt,
            public_key,
            expected_previous_hash=args.expected_previous_hash,
            expected_tenant_ref=args.expected_tenant_ref,
        )
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
        print("INVALID: receipt verification failed (" + type(exc).__name__ + ").", file=sys.stderr)
        return 1

    payload = receipt["payload"]
    print(json.dumps({
        "valid": True,
        "status": payload["status"],
        "receipt_id": payload["receipt_id"],
        "payload_sha256": digest,
        "signing_key_id": receipt["signing_key_id"],
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
