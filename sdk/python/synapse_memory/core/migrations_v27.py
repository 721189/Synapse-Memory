"""Schema v27: preserve subject-reference scope for restore-time replay."""
from __future__ import annotations
import os
import re
from typing import Any

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def m27_erasure_recovery_subject_refs_sqlite(cur: Any) -> None:
    """Add the immutable subject-reference set needed by restore-time replay."""
    cur.execute("PRAGMA table_info(subject_erasure_tombstones)")
    rows = cur.fetchall()
    columns = {str(row[1]) for row in rows}
    if not columns:
        raise RuntimeError("v27 requires subject_erasure_tombstones to exist")
    if "subject_refs_json" not in columns:
        cur.execute(
            "ALTER TABLE subject_erasure_tombstones "
            "ADD COLUMN subject_refs_json TEXT NOT NULL DEFAULT '[]'"
        )


def m27_erasure_recovery_subject_refs_postgres(
    cur: Any, expected_admin_role: str | None = None
) -> None:
    """Add and verify the recovery scope under the direct migration role."""
    admin = (
        expected_admin_role
        or os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")
    ).strip()
    if not _IDENTIFIER_RE.fullmatch(admin):
        raise RuntimeError("v27 configured migration role is invalid")
    cur.execute("SELECT session_user, current_user")
    identity = cur.fetchone()
    if not identity or identity[0] != admin or identity[1] != admin:
        raise RuntimeError("v27 requires the direct configured migration role")
    cur.execute(
        "ALTER TABLE public.subject_erasure_tombstones "
        "ADD COLUMN IF NOT EXISTS subject_refs_json TEXT NOT NULL DEFAULT '[]'"
    )
    cur.execute(
        "SELECT data_type, is_nullable, column_default "
        "FROM information_schema.columns "
        "WHERE table_schema = 'public' "
        "AND table_name = 'subject_erasure_tombstones' "
        "AND column_name = 'subject_refs_json'"
    )
    column = cur.fetchone()
    if (
        not column or column[0] != "text" or column[1] != "NO"
        or "[]" not in str(column[2])
    ):
        raise RuntimeError("v27 subject_refs_json column invariant failed")
