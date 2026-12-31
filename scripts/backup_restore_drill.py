#!/usr/bin/env python3
"""Backup & restore drill for SynapseMemory (Phase 4 / remaining item 3).

Runnable locally for SQLite and in CI/ops for PostgreSQL. It turns the manual
procedure in ``docs/backup-recovery.md`` into an executable check that fails
loudly.

What it proves:
  1. A backup taken from a live store restores into a CLEAN target.
  2. Row counts match before/after (overall and per tenant).
  3. Content decrypts with the SAME key — key custody is part of the backup.
  4. A WRONG key fails safe (raises) instead of returning garbage.
  5. The ``schema_migrations`` ledger is present and at the current version.

Exit codes: 0 = all runnable checks passed, 1 = a check failed,
2 = nothing runnable in this environment (reported, not a silent pass).

Usage:
  python scripts/backup_restore_drill.py                 # SQLite drill
  # PostgreSQL: sanitized disposable source DB only; explicit clone opt-in required.
  python scripts/backup_restore_drill.py --postgres --allow-source-clone
"""

import argparse
import json
import os
import re
import shutil
import sqlite3
# Operator-run drill: the subprocess calls below are intentional and reviewed.
# Justification for the targeted suppression markers below:
#   * argv lists with shell=False (never a shell string) — no shell injection;
#   * target_db uses a fixed safe prefix plus hexadecimal UUID characters and is
#     quoted as a SQL identifier; subprocess DSNs have URI passwords removed;
#   * client tools are resolved on PATH (verified via shutil.which first);
#   * password auth uses a temporary owner-only PGPASSFILE, removed in finally.
import subprocess  # nosec B404
import sys
import tempfile
import time
import uuid
from urllib.parse import quote, unquote, urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SDK = os.path.join(ROOT, "sdk", "python")
if SDK not in sys.path:
    sys.path.insert(0, SDK)

from cryptography.fernet import Fernet  # noqa: E402
from synapse_memory.core.encryption import FernetEncryptionProvider  # noqa: E402
from synapse_memory.core.migrations import CURRENT_SCHEMA_VERSION  # noqa: E402
from synapse_memory.core.postgres_security import validate_postgres_dsn  # noqa: E402
from synapse_memory.core.sqlite_db import SQLiteMemoryStore  # noqa: E402
from synapse_memory.core.pgvector_db import PGVectorMemoryStore  # noqa: E402
from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring  # noqa: E402
from synapse_memory.compliance.erasure_receipt import ErasureReceiptSigner, verify_signed_receipt  # noqa: E402
from synapse_memory.compliance.erasure_service import SubjectErasureService  # noqa: E402
from synapse_memory.compliance.erasure_recovery import (  # noqa: E402
    ErasureRecoveryBundleSigner,
    ErasureRecoveryService,
)
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey  # noqa: E402


def _memory(i, tenant):
    return {
        "id": "drill-" + str(i),
        "content": "drill record " + str(i) + " for " + tenant,
        "category": "general",
        "confidence": 0.9,
        "created_at": time.time(),
        "token_cost": 3,
        "embedding": [0.1, 0.2, 0.3],
        "tenant_id": tenant,
    }


def ledger_version(db_path):
    """Return the highest applied migration version in a SQLite file (0 if none)."""
    conn = sqlite3.connect(db_path)
    try:
        try:
            rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
        except sqlite3.OperationalError:
            return 0  # ledger table not created yet
        return max(int(r[0]) for r in rows) if rows else 0
    finally:
        conn.close()


def sqlite_drill(workdir, keep=False):
    """Restore a pre-erasure SQLite snapshot, then replay the external ledger."""
    key = Fernet.generate_key().decode()
    wrong = Fernet.generate_key().decode()
    src = os.path.join(workdir, "source.db")
    bak = os.path.join(workdir, "pre-erasure.db")
    dst = os.path.join(workdir, "restored.db")

    store = SQLiteMemoryStore(
        db_path=src, encryption_provider=FernetEncryptionProvider(key), fail_closed=True
    )
    tenants = ["acme", "globex"]
    for i in range(6):
        store.insert_memory(_memory(i, tenants[i % 2]))

    # Seed a synthetic subject-attributed row, then take the recovery snapshot
    # BEFORE erasure. The separately signed recovery bundle is exported later.
    keyring = SubjectReferenceKeyring(
        {"v1": b"r" * 32}, "v1", tombstone_key=b"t" * 32
    )
    signer = ErasureReceiptSigner(
        "drill-signing-v1", Ed25519PrivateKey.generate()
    )
    bundle_signer = ErasureRecoveryBundleSigner(
        "drill-recovery-v1", b"b" * 32
    )
    subject_id = "synthetic-erasure-subject"
    subject_ref = keyring.derive("acme", subject_id)
    tombstone_ref = keyring.derive_tombstone_ref("acme", subject_id)
    erased_memory = _memory("erased", "acme")
    erased_memory.update({
        "subject_ref": subject_ref,
        "tombstone_ref": tombstone_ref,
    })
    store.insert_memory(erased_memory)
    pre_erasure_rows = store.count_memories()
    store.close()
    assert pre_erasure_rows == 7, (
        "expected 7 rows in the pre-erasure snapshot, wrote "
        + str(pre_erasure_rows)
    )
    shutil.copy2(src, bak)
    assert os.path.getsize(bak) > 0, "pre-erasure backup file is empty"

    # Complete erasure on the source, then export an independently signed
    # ledger bundle that must be stored outside the database backup.
    store = SQLiteMemoryStore(
        db_path=src, encryption_provider=FernetEncryptionProvider(key), fail_closed=True
    )
    erasure = SubjectErasureService(store, keyring, signer).erase_subject(
        "acme", subject_id
    )
    assert erasure["status"] == "COMPLETED", (
        "synthetic subject erasure did not complete"
    )
    assert store.count_memories() == 6, "source erasure did not remove its subject row"
    recovery = ErasureRecoveryService(
        store, keyring, signer, bundle_signer
    )
    recovery_bundle = recovery.export_tenant_bundle("acme")
    store.close()

    # Restore the older backup; it deliberately contains the erased memory and
    # contains neither the signed receipt nor its tombstone.
    shutil.copy2(bak, dst)
    restored = SQLiteMemoryStore(
        db_path=dst, encryption_provider=FernetEncryptionProvider(key), fail_closed=True
    )
    before_replay = restored.count_memories()
    assert before_replay == pre_erasure_rows, (
        "restore did not reproduce the pre-erasure snapshot"
    )
    assert restored.count_memories(tenant_id="acme") == 4
    assert restored.count_memories(tenant_id="globex") == 3
    rec = restored.get_memory_by_id("drill-0", tenant_id="acme")
    assert rec is not None, "restored ordinary record missing"
    assert rec["content"] == "drill record 0 for acme", (
        "restored content did not decrypt correctly"
    )

    recovery = ErasureRecoveryService(
        restored, keyring, signer, bundle_signer
    )
    replay = recovery.replay_bundle(recovery_bundle, "acme")
    after_replay = restored.count_memories()
    assert after_replay == 6, (
        "restore-time erasure replay did not delete the resurrected subject"
    )
    assert restored.count_memories(tenant_id="acme") == 3
    assert restored.count_memories(tenant_id="globex") == 3
    assert replay["receipts_added"] == 1
    assert replay["tombstones_added"] == 1
    assert replay["memories_deleted"] == 1

    # The restored tombstone must reject re-ingestion, and replay must be
    # idempotent without changing unrelated tenant data.
    blocked = False
    try:
        restored.insert_memory({
            **_memory("reintroduced", "acme"),
            "subject_ref": subject_ref,
            "tombstone_ref": tombstone_ref,
        })
    except RuntimeError as exc:
        blocked = str(exc) == "subject_erased"
    assert blocked, "replayed tombstone did not block subject re-ingestion"
    replay_again = recovery.replay_bundle(recovery_bundle, "acme")
    assert replay_again["receipts_added"] == 0
    assert replay_again["tombstones_added"] == 0
    assert restored.count_memories(tenant_id="globex") == 3

    conn = restored._get_connection()
    try:
        tombstone_row = conn.execute(
            "SELECT receipt_hash, subject_refs_json FROM subject_erasure_tombstones "
            "WHERE tenant_id = ? AND tombstone_ref = ?",
            ("acme", tombstone_ref),
        ).fetchone()
        assert tombstone_row is not None, "replayed erasure tombstone missing"
        assert json.loads(tombstone_row["subject_refs_json"]) == [subject_ref]
        receipt_row = conn.execute(
            "SELECT payload_json, payload_sha256, signing_key_id, signature "
            "FROM erasure_receipts WHERE tenant_id = ?",
            ("acme",),
        ).fetchone()
        assert receipt_row is not None, "replayed signed receipt missing"
        receipt = {
            "payload": json.loads(receipt_row["payload_json"]),
            "payload_sha256": receipt_row["payload_sha256"],
            "signature_algorithm": "Ed25519",
            "signing_key_id": receipt_row["signing_key_id"],
            "signature": receipt_row["signature"],
        }
        assert tombstone_row["receipt_hash"] == receipt_row["payload_sha256"], (
            "replayed tombstone hash does not match signed receipt"
        )
        verify_signed_receipt(
            receipt,
            Ed25519PublicKey.from_public_bytes(signer.public_key_bytes()),
            expected_tenant_ref=keyring.derive_tenant_ref("acme"),
        )
    finally:
        conn.close()
        restored.close()

    version = ledger_version(dst)
    assert version == CURRENT_SCHEMA_VERSION, (
        "ledger v" + str(version) + " != current v" + str(CURRENT_SCHEMA_VERSION)
    )

    bad = SQLiteMemoryStore(
        db_path=dst, encryption_provider=FernetEncryptionProvider(wrong)
    )
    failed_safe = False
    try:
        bad.get_memory_by_id("drill-0", tenant_id="acme")
    except Exception:
        failed_safe = True
    finally:
        bad.close()
    assert failed_safe, "wrong key did NOT fail safe (decryption should raise)"

    if not keep:
        shutil.rmtree(workdir, ignore_errors=True)

    return {
        "rows": after_replay,
        "pre_erasure_backup_rows": pre_erasure_rows,
        "rows_after_replay": after_replay,
        "ledger": version,
        "tenants": {"acme": 3, "globex": 3},
        "erasure_tombstones": 1,
        "verified_receipts": 1,
        "tombstone_receipt_hash_matches": True,
        "tombstone_reingestion_blocked": blocked,
        "replay_idempotent": (
            replay_again["receipts_added"] == 0
            and replay_again["tombstones_added"] == 0
        ),
    }


def _pg_tools_available():
    return all(shutil.which(t) for t in ("pg_dump", "pg_restore", "psql"))


def _libpq_uri_query_items(query):
    """Return raw query components with libpq-style percent decoding.

    urllib.parse.parse_qsl uses HTML form semantics and converts '+' to a
    space. libpq URI query values use percent decoding, where '+' is literal.
    Raw components are retained so unrelated options are never re-encoded.
    """
    items = []
    for component in query.split("&") if query else ():
        raw_key, separator, raw_value = component.partition("=")
        items.append((
            component,
            unquote(raw_key),
            unquote(raw_value) if separator else "",
        ))
    return items


def _postgres_drill_uri(scheme, netloc, path, query):
    """Build a PostgreSQL URI without collapsing an empty authority."""
    uri = f"{scheme}://{netloc}{path}"
    return uri + ("?" + query if query else "")


def _psql_executable():
    """Resolve psql to an absolute executable path for cleanup subprocesses."""
    executable = shutil.which("psql")
    if executable is None:
        raise RuntimeError("psql is required for PostgreSQL backup recovery drills")
    return os.path.realpath(executable)


def _restore_postgres_dump(dump_path, target_dsn, pg_env):
    """Restore a custom-format dump while tolerating newer-client session GUCs.

    PostgreSQL 17+ pg_dump output may include SET transaction_timeout, which
    PostgreSQL 16 does not recognize. The setting is session-local and is not
    part of the restored schema/data, so remove only that exact generated line
    before applying the dump with psql and ON_ERROR_STOP.
    """
    restore_sql = dump_path + ".sql"
    subprocess.run(
        ["pg_restore", "-w", "--file", restore_sql, dump_path],
        check=True,
        env=pg_env,
    )  # nosec B603, B607
    with open(restore_sql, "r", encoding="utf-8") as handle:
        sql = handle.read()
    sql, removed = re.subn(
        r"(?m)^SET transaction_timeout = 0;\r?\n",
        "",
        sql,
    )
    if removed > 1:
        raise RuntimeError("backup contains unexpected repeated transaction_timeout settings")
    with open(restore_sql, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(sql)
    subprocess.run(
        ["psql", "-X", "-w", "-d", target_dsn, "-v", "ON_ERROR_STOP=1", "-f", restore_sql],
        check=True,
        env=pg_env,
    )  # nosec B603, B607


def _postgres_drill_dsns(database_url, target_db, workdir):
    """Parse a PostgreSQL URI, preserve libpq options, and keep credentials out of argv."""
    os.makedirs(workdir, mode=0o700, exist_ok=True)
    os.chmod(workdir, 0o700)
    parsed = urlsplit(database_url)
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise ValueError("PostgreSQL drill requires a postgresql:// or postgres:// DATABASE_URL")
    if parsed.fragment:
        raise ValueError("DATABASE_URL must not contain a URI fragment")

    query_items = _libpq_uri_query_items(parsed.query)
    dbname_values = [
        value for _raw, key, value in query_items if key.lower() == "dbname"
    ]
    if len(dbname_values) > 1:
        raise ValueError("DATABASE_URL must specify dbname at most once")
    # libpq applies URI query options after the path; dbname therefore overrides
    # the path when present. Use the effective source name for the safety guard.
    source_db = dbname_values[0] if dbname_values else unquote(parsed.path.lstrip("/"))
    if not source_db:
        raise ValueError("DATABASE_URL must include a database name")
    if source_db == target_db or unquote(parsed.path.lstrip("/")) == target_db:
        raise ValueError("DATABASE_URL points at the drill target; refusing to overwrite the source")

    if any(key.lower() == "oauth_client_secret" for _raw, key, _value in query_items):
        raise ValueError(
            "Do not place oauth_client_secret in DATABASE_URL; configure OAuth "
            "credentials through a protected libpq service or credential provider."
        )
    if any(key.lower() == "sslpassword" for _raw, key, _value in query_items):
        raise ValueError(
            "Do not place sslpassword in DATABASE_URL; configure TLS key credentials "
            "through a protected libpq service configuration."
        )

    safe_netloc = parsed.netloc
    pg_env = os.environ.copy()
    query_passwords = [
        value for _raw, key, value in query_items if key.lower() == "password"
    ]
    if len(query_passwords) > 1 or (parsed.password is not None and query_passwords):
        raise ValueError("DATABASE_URL must specify its password in only one location")
    password = unquote(parsed.password) if parsed.password is not None else (
        query_passwords[0] if query_passwords else None
    )
    safe_source_query = "&".join(
        raw for raw, key, _value in query_items if key.lower() != "password"
    )
    # The target URI path must be authoritative. A retained dbname query option
    # would override that path in libpq and could redirect pg_restore to source.
    safe_target_query = "&".join(
        raw for raw, key, _value in query_items
        if key.lower() not in {"password", "dbname"}
    )

    if password is not None:
        # A pre-existing PGPASSWORD would take precedence over the password
        # file and silently override the credentials supplied in DATABASE_URL.
        pg_env.pop("PGPASSWORD", None)
        if parsed.password is not None:
            if "@" not in parsed.netloc:
                raise ValueError("DATABASE_URL password requires a username")
            userinfo, hostport = parsed.netloc.rsplit("@", 1)
            username = userinfo.split(":", 1)[0]
            safe_netloc = username + "@" + hostport
        if "\n" in password or "\r" in password or "\x00" in password:
            raise ValueError("DATABASE_URL password contains an unsupported control character")

        def escape_pgpass(value):
            return str(value).replace("\\", "\\\\").replace(":", "\\:")

        passfile = os.path.join(workdir, "pgpass")
        with open(passfile, "w", encoding="utf-8", newline="\n") as handle:
            # Restrict the file to this drill process; wildcard fields support
            # multi-host and Unix-socket URIs without putting secrets in argv.
            handle.write("*:*:*:*:" + escape_pgpass(password) + "\n")
        os.chmod(passfile, 0o600)
        pg_env["PGPASSFILE"] = passfile

    safe_source_dsn = _postgres_drill_uri(
        parsed.scheme, safe_netloc, parsed.path, safe_source_query,
    )
    target_dsn = _postgres_drill_uri(
        parsed.scheme, safe_netloc, "/" + quote(target_db, safe=""),
        safe_target_query,
    )
    if urlsplit(safe_source_dsn).password is not None:
        raise AssertionError("password unexpectedly remains in source DSN")
    if any(
        key.lower() == "password"
        for _raw, key, _value in _libpq_uri_query_items(urlsplit(safe_source_dsn).query)
    ):
        raise AssertionError("password query parameter unexpectedly remains in source DSN")
    return safe_source_dsn, target_dsn, pg_env


def _postgres_runtime_drill_dsns(runtime_database_url, target_db, workdir, admin_source_dsn):
    """Build runtime target credentials and require the same PostgreSQL source."""
    runtime_source, runtime_target, runtime_env = _postgres_drill_dsns(
        runtime_database_url, target_db, workdir
    )

    def identity(dsn):
        parsed = urlsplit(dsn)
        query_items = _libpq_uri_query_items(parsed.query)

        def values(name):
            return tuple(
                value for _raw, key, value in query_items
                if key.lower() == name
            )

        db_names = values("dbname")
        database = db_names[0] if db_names else unquote(parsed.path.lstrip("/"))
        host = values("host") or ((parsed.hostname or "").lower(),)
        hostaddr = values("hostaddr")
        port = values("port") or (str(parsed.port or 5432),)
        return database, host, hostaddr, port

    if identity(runtime_source) != identity(admin_source_dsn):
        raise ValueError(
            "SYNAPSE_APP_DATABASE_URL must address the same PostgreSQL server "
            "and source database as DATABASE_URL"
        )
    return runtime_source, runtime_target, runtime_env


def _postgres_clone_access_sql(
    target_db, owner_role_identifier, runtime_role_identifier=None
):
    """Restrict a full-source-data clone to the database role running this drill."""
    if not re.fullmatch(r"synapse_drill_restore_[0-9a-f]{32}", target_db):
        raise ValueError("refusing an invalid PostgreSQL drill target database name")

    def valid_role_identifier(value):
        if not isinstance(value, str):
            return False
        return bool(
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", value)
            or re.fullmatch(r'"(?:[^"]|"")*"', value)
        ) and not any(ord(character) < 32 for character in value)

    if not valid_role_identifier(owner_role_identifier):
        raise ValueError("PostgreSQL drill owner role identifier is invalid")
    if (
        runtime_role_identifier is not None
        and not valid_role_identifier(runtime_role_identifier)
    ):
        raise ValueError("PostgreSQL drill runtime role identifier is invalid")

    # Identifiers are returned by PostgreSQL quote_ident(current_user), not
    # assembled from an untrusted username or request parameter.
    statements = [
        f'REVOKE CONNECT ON DATABASE "{target_db}" FROM PUBLIC',
        f'GRANT CONNECT ON DATABASE "{target_db}" TO {owner_role_identifier}',
    ]
    if (
        runtime_role_identifier is not None
        and runtime_role_identifier != owner_role_identifier
    ):
        statements.append(
            f'GRANT CONNECT ON DATABASE "{target_db}" TO {runtime_role_identifier}'
        )
    return "; ".join(statements) + ";"


def _validate_postgres_drill_dsn_pair(source_dsn, runtime_dsn):
    """Apply the production CA + hostname-verification policy to both DSNs."""
    validate_postgres_dsn(source_dsn)
    validate_postgres_dsn(runtime_dsn)


def _postgres_restore_target_name():
    """Return a high-entropy, invocation-owned PostgreSQL scratch name."""
    return "synapse_drill_restore_" + uuid.uuid4().hex


def _postgres_connect_with_env(source_dsn, pg_env):
    """Connect using the drill's temporary libpq passfile without leaking env state."""
    try:
        import psycopg2
    except ImportError as exc:  # pragma: no cover - guarded by postgres_drill
        raise RuntimeError(
            "psycopg2 is required for PostgreSQL scratch database operations"
        ) from exc

    requested_passfile = pg_env.get("PGPASSFILE")
    # libpq accepts passfile as a connection parameter. Pass it directly rather
    # than mutating process-global os.environ around connect(), which can race
    # with concurrent database clients and leak credentials across connections.
    if requested_passfile:
        return psycopg2.connect(source_dsn, passfile=requested_passfile)
    return psycopg2.connect(source_dsn)


def _postgres_database_exists(source_dsn, target_db, pg_env):
    """Check the scratch name through the sanitized admin DSN."""
    if not re.fullmatch(r"synapse_drill_restore_[0-9a-f]{32}", target_db):
        raise ValueError("refusing to inspect an invalid PostgreSQL drill target database name")
    connection = _postgres_connect_with_env(source_dsn, pg_env)
    try:
        cursor = connection.cursor()
        try:
            cursor.execute(
                "SELECT 1 FROM pg_catalog.pg_database WHERE datname = %s LIMIT 1",
                (target_db,),
            )
            return cursor.fetchone() is not None
        finally:
            cursor.close()
    finally:
        connection.close()


class _ScratchDatabaseCreationAmbiguous(RuntimeError):
    """CREATE may have committed, but the follow-up ownership check failed."""


def _execute_postgres_scratch_create(source_dsn, target_db, pg_env):
    """Create a generated scratch DB with explicit libpq autocommit semantics."""
    # The caller validates target_db against the fixed random-name grammar.
    # CREATE DATABASE is prohibited inside a transaction block, so autocommit
    # is explicit rather than dependent on psqlrc or client startup settings.
    connection = _postgres_connect_with_env(source_dsn, pg_env)
    try:
        connection.set_session(autocommit=True)
        if not connection.autocommit:
            raise RuntimeError("PostgreSQL connection did not enter autocommit mode")
        cursor = connection.cursor()
        try:
            cursor.execute('CREATE DATABASE "' + target_db + '"')
            # CREATE DATABASE commits independently of ordinary transaction
            # boundaries. Verify visibility before releasing this exact session.
            cursor.execute(
                "SELECT 1 FROM pg_catalog.pg_database WHERE datname = %s LIMIT 1",
                (target_db,),
            )
            if cursor.fetchone() is None:
                raise RuntimeError(
                    "CREATE DATABASE completed but the creating PostgreSQL session "
                    "cannot see the new catalog row"
                )
        finally:
            cursor.close()
    finally:
        connection.close()


def _create_postgres_scratch_database(source_dsn, target_db, pg_env):
    """Create only a preflight-absent random DB; reconcile a lost CREATE ack."""
    if not re.fullmatch(r"synapse_drill_restore_[0-9a-f]{32}", target_db):
        raise ValueError("refusing an invalid PostgreSQL drill target database name")
    if _postgres_database_exists(source_dsn, target_db, pg_env):
        raise RuntimeError(
            "the randomly selected scratch database already exists; refusing to use it"
        )

    try:
        _execute_postgres_scratch_create(source_dsn, target_db, pg_env)
        if not _postgres_database_exists(source_dsn, target_db, pg_env):
            raise RuntimeError(
                "PostgreSQL reported scratch database creation success, "
                "but the database is not present in pg_catalog"
            )
        return
    except Exception:
        # CREATE DATABASE can commit before the client loses its connection.
        # The preflight established that this random name did not exist.
        try:
            created = _postgres_database_exists(source_dsn, target_db, pg_env)
        except Exception as verify_error:
            raise _ScratchDatabaseCreationAmbiguous(
                "scratch database creation outcome is ambiguous for "
                + target_db + "; verification failed (error type: "
                + type(verify_error).__name__
                + "). Inspect this exact database and remove it manually if present."
            ) from None
        if created:
            print(
                "[postgres] CREATE acknowledgement was lost; reconciled "
                + target_db + " as created by this invocation"
            )
            return
        raise


def postgres_drill(database_url):
    """Run a PostgreSQL recovery drill against a uniquely named disposable clone.

    The source is never modified. A random target database is created, verified,
    and removed in a finally block. Passwords from URI userinfo or the libpq
    password query option are moved to a temporary mode-0600 pgpass file;
    sanitized DSNs preserve TLS and other URI options. sslpassword is rejected
    in a URI because it would otherwise be exposed through process arguments.
    """
    if not database_url:
        print("[postgres] SKIPPED: DATABASE_URL is not set.")
        return False
    if "PGPASSWORD" in os.environ:
        raise ValueError(
            "PGPASSWORD is not supported by this drill; unset it and use a protected PGPASSFILE."
        )
    if not _pg_tools_available():
        print("[postgres] SKIPPED: pg_dump/pg_restore/psql not on PATH. "
              "Install postgresql-client or run the CI pgvector job.")
        return False

    target_db = _postgres_restore_target_name()
    tmp = tempfile.mkdtemp(prefix="synapse-pgdrill-")
    source_dsn = target_dsn = None
    pg_store = restored_store = None
    pg_env = os.environ.copy()
    target_created = False
    creation_ambiguous = False
    original_pgpass = os.environ.get("PGPASSFILE")
    original_pgpassword = os.environ.get("PGPASSWORD")
    drop_sql = terminate_sql = None
    try:
        try:
            import psycopg2  # type: ignore
        except Exception as exc:
            raise AssertionError(
                "psycopg2 is required for PostgreSQL erasure recovery verification; "
                "install the PostgreSQL test dependencies instead of treating the drill as passed."
            ) from exc

        # The name is random and high entropy, but still prove it is unused
        # before allocating it. If it collides, generate a fresh name and target DSN.
        for _attempt in range(3):
            source_dsn, target_dsn, pg_env = _postgres_drill_dsns(
                database_url, target_db, tmp
            )
            if not _postgres_database_exists(source_dsn, target_db, pg_env):
                break
            target_db = _postgres_restore_target_name()
        else:
            raise RuntimeError(
                "could not allocate an unused PostgreSQL scratch database name after three attempts"
            )
        drop_sql = 'DROP DATABASE IF EXISTS "' + target_db + '";'
        terminate_sql = (
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = '" + target_db + "' AND pid <> pg_backend_pid();"
        )
        runtime_database_url = os.environ.get("SYNAPSE_APP_DATABASE_URL", "").strip()
        if not runtime_database_url:
            raise AssertionError(
                "SYNAPSE_APP_DATABASE_URL is required for the PostgreSQL erasure recovery drill"
            )
        # Validate both credentialed source DSNs before any psql/pg_dump call.
        # Production defaults to sslmode=verify-full (CA + hostname verification).
        _validate_postgres_drill_dsn_pair(database_url, runtime_database_url)
        runtime_tmp = os.path.join(tmp, "runtime")
        os.makedirs(runtime_tmp, mode=0o700, exist_ok=True)
        runtime_source_dsn, runtime_target_dsn, runtime_pg_env = (
            _postgres_runtime_drill_dsns(
                runtime_database_url, target_db, runtime_tmp, source_dsn
            )
        )

        runtime_role_result = subprocess.run(
            [
                "psql", "-X", "-w", "-d", runtime_source_dsn, "-At",
                "-F", "|", "-v", "ON_ERROR_STOP=1",
                "-c", "SELECT current_user, quote_ident(current_user)",
            ],
            capture_output=True,
            text=True,
            check=True,
            env=runtime_pg_env,
        )  # nosec B603, B607
        runtime_identity = runtime_role_result.stdout.strip().split("|", 1)
        expected_runtime_role = os.environ.get(
            "SYNAPSE_DB_RUNTIME_ROLE", "synapse_app"
        ).strip()
        if (
            len(runtime_identity) != 2
            or runtime_identity[0] != expected_runtime_role
            or not runtime_identity[1]
        ):
            raise AssertionError(
                "SYNAPSE_APP_DATABASE_URL must authenticate as SYNAPSE_DB_RUNTIME_ROLE"
            )
        runtime_role_identifier = runtime_identity[1]

        if pg_env.get("PGPASSFILE") != original_pgpass and "PGPASSFILE" in pg_env:
            os.environ["PGPASSFILE"] = pg_env["PGPASSFILE"]
            if "PGPASSWORD" not in pg_env:
                os.environ.pop("PGPASSWORD", None)

        source_count_result = subprocess.run(
            [
                "psql", "-X", "-w", "-d", source_dsn, "-At", "-v", "ON_ERROR_STOP=1",  # nosec B603, B607
                "-c", "SELECT count(*) FROM public.memories",
            ],
            capture_output=True,
            text=True,
            check=True,
            env=pg_env,
        )
        source_rows = int(source_count_result.stdout.strip())
        print("[postgres] source memories=" + str(source_rows))
        source_role_result = subprocess.run(
            [
                "psql", "-X", "-w", "-d", source_dsn, "-At", "-v", "ON_ERROR_STOP=1",
                "-c", "SELECT quote_ident(current_user)",
            ],
            capture_output=True,
            text=True,
            check=True,
            env=pg_env,
        )  # nosec B603, B607
        source_role_identifier = source_role_result.stdout.strip()
        if not source_role_identifier:
            raise AssertionError("could not determine the PostgreSQL drill connection role")

        dump = os.path.join(tmp, "synapse-source.dump")
        subprocess.run(
            ["pg_dump", "-w", "-Fc", "-d", source_dsn, "-f", dump],
            check=True, env=pg_env,
        )  # nosec B603, B607
        assert os.path.getsize(dump) > 0, "pg_dump produced an empty file"

        print("[postgres] creating disposable target database " + target_db)
        try:
            _create_postgres_scratch_database(source_dsn, target_db, pg_env)
            target_created = True
        except _ScratchDatabaseCreationAmbiguous:
            creation_ambiguous = True
            raise
        # A new PostgreSQL database grants CONNECT to PUBLIC by default.
        # Revoke that default before restoring the source dump, then allow only
        # the role running this drill to connect if cleanup is interrupted.
        clone_acl_sql = _postgres_clone_access_sql(
            target_db,
            source_role_identifier,
            runtime_role_identifier=runtime_role_identifier,
        )
        subprocess.run(
            ["psql", "-X", "-w", "-d", source_dsn, "-v", "ON_ERROR_STOP=1", "-c", clone_acl_sql],
            check=True,
            env=pg_env,
        )  # nosec B603, B607

        print("[postgres] restoring source snapshot into isolated target")
        _restore_postgres_dump(dump, target_dsn, pg_env)
        restored_count_result = subprocess.run(
            [
                "psql", "-X", "-w", "-d", target_dsn, "-At", "-v", "ON_ERROR_STOP=1",  # nosec B603, B607
                "-c", "SELECT count(*) FROM public.memories",
            ],
            capture_output=True,
            text=True,
            check=True,
            env=pg_env,
        )
        restored_rows_from_psql = int(restored_count_result.stdout.strip())
        assert restored_rows_from_psql == source_rows, (
            "source/restore row count mismatch: "
            + str(source_rows) + " -> " + str(restored_rows_from_psql)
        )

        # psycopg2 and PGVectorMemoryStore read PGPASSFILE from the current
        # process environment; the original environment is restored in finally.
        probe = psycopg2.connect(target_dsn)
        try:
            with probe.cursor() as cur:
                cur.execute(
                    "SELECT format_type(a.atttypid, a.atttypmod) "
                    "FROM pg_attribute a WHERE a.attrelid = 'public.memories'::regclass "
                    "AND a.attname = 'embedding' AND NOT a.attisdropped"
                )
                vector_type = cur.fetchone()[0]
                if not vector_type.endswith(")") or not vector_type.startswith(("vector(", "halfvec(")):
                    raise AssertionError("unexpected restored embedding type: " + str(vector_type))
                vector_dimension = int(vector_type[vector_type.index("(") + 1:-1])
                restored_rows = restored_rows_from_psql
                cur.execute("SELECT max(version) FROM schema_migrations")
                ver = cur.fetchone()[0]
                assert int(ver) == CURRENT_SCHEMA_VERSION, "restored ledger v" + str(ver)
        finally:
            probe.close()

        tenant_id = "synapse-drill-" + uuid.uuid4().hex
        subject_id = "synthetic-subject-" + uuid.uuid4().hex
        keyring = SubjectReferenceKeyring(
            {"v1": b"r" * 32}, "v1", tombstone_key=b"t" * 32
        )
        signer = ErasureReceiptSigner("postgres-drill-v1", Ed25519PrivateKey.generate())
        bundle_signer = ErasureRecoveryBundleSigner(
            "postgres-recovery-v1", b"b" * 32
        )
        subject_ref = keyring.derive(tenant_id, subject_id)
        tombstone_ref = keyring.derive_tombstone_ref(tenant_id, subject_id)
        drill_content_key = Fernet.generate_key().decode()
        if runtime_pg_env.get("PGPASSFILE"):
            # Pools read libpq's password-file setting when creating connections.
            os.environ["PGPASSFILE"] = runtime_pg_env["PGPASSFILE"]
        pg_store = PGVectorMemoryStore(
            connection_string=runtime_target_dsn,
            dimension=vector_dimension,
            encryption_provider=FernetEncryptionProvider(drill_content_key),
            auto_init=True,
            fail_closed=True,
            apply_schema=False,
        )
        synthetic_memory_id = "drill-" + uuid.uuid4().hex
        pg_store.insert_memory({
            "id": synthetic_memory_id,
            "tenant_id": tenant_id,
            "subject_ref": subject_ref,
            "tombstone_ref": tombstone_ref,
            "content": "synthetic PostgreSQL erasure recovery probe",
            "category": "fact",
            "confidence": 0.9,
            "created_at": time.time(),
            "embedding": [0.1] * vector_dimension,
        })
        unrelated_subject_id = "synthetic-unrelated-" + uuid.uuid4().hex
        unrelated_subject_ref = keyring.derive(tenant_id, unrelated_subject_id)
        unrelated_tombstone_ref = keyring.derive_tombstone_ref(
            tenant_id, unrelated_subject_id
        )
        unrelated_memory_id = "drill-unrelated-" + uuid.uuid4().hex
        pg_store.insert_memory({
            "id": unrelated_memory_id,
            "tenant_id": tenant_id,
            "subject_ref": unrelated_subject_ref,
            "tombstone_ref": unrelated_tombstone_ref,
            "content": "synthetic unrelated PostgreSQL memory",
            "category": "fact",
            "confidence": 0.9,
            "created_at": time.time(),
            "embedding": [0.1] * vector_dimension,
        })

        # Capture the database while the attributed memory still exists.
        # The independent recovery bundle is exported only after source erasure.
        recovery_dump = os.path.join(tmp, "synapse-pre-erasure-state.dump")
        subprocess.run(
            ["pg_dump", "-w", "-Fc", "-d", target_dsn, "-f", recovery_dump],
            check=True, env=pg_env,
        )  # nosec B603, B607
        assert os.path.getsize(recovery_dump) > 0, "pre-erasure PostgreSQL backup is empty"

        erased = SubjectErasureService(pg_store, keyring, signer).erase_subject(
            tenant_id, subject_id
        )
        assert erased["status"] == "COMPLETED", (
            "PostgreSQL synthetic subject erasure did not complete"
        )
        assert pg_store.count_memories(tenant_id=tenant_id) == 1, (
            "PostgreSQL erasure changed unrelated subject rows"
        )
        recovery = ErasureRecoveryService(
            pg_store, keyring, signer, bundle_signer
        )
        recovery_bundle = recovery.export_tenant_bundle(tenant_id)

        # Restore the earlier snapshot and replay the independently signed bundle.

        subprocess.run(
            ["psql", "-X", "-w", "-d", source_dsn, "-v", "ON_ERROR_STOP=1", "-c", terminate_sql],
            check=True, env=pg_env,
        )  # nosec B603, B607
        subprocess.run(
            ["psql", "-X", "-w", "-d", source_dsn, "-v", "ON_ERROR_STOP=1", "-c", drop_sql],
            check=True, env=pg_env,
        )  # nosec B603, B607
        target_created = False
        try:
            _create_postgres_scratch_database(source_dsn, target_db, pg_env)
            target_created = True
        except _ScratchDatabaseCreationAmbiguous:
            creation_ambiguous = True
            raise
        subprocess.run(
            ["psql", "-X", "-w", "-d", source_dsn, "-v", "ON_ERROR_STOP=1", "-c", clone_acl_sql],
            check=True,
            env=pg_env,
        )  # nosec B603, B607
        _restore_postgres_dump(recovery_dump, target_dsn, pg_env)

        restored_store = PGVectorMemoryStore(
            connection_string=runtime_target_dsn,
            dimension=vector_dimension,
            encryption_provider=FernetEncryptionProvider(drill_content_key),
            auto_init=True,
            fail_closed=True,
            apply_schema=False,
        )
        replay_service = ErasureRecoveryService(
            restored_store, keyring, signer, bundle_signer
        )
        replay_result = replay_service.replay_bundle(recovery_bundle, tenant_id)
        assert replay_result["receipts_added"] == 1, "PostgreSQL recovery receipt was not replayed"
        assert replay_result["tombstones_added"] == 1, "PostgreSQL recovery tombstone was not replayed"
        assert replay_result["memories_deleted"] == 1, "PostgreSQL replay did not delete the restored memory"
        assert restored_store.count_memories(tenant_id=tenant_id) == 1, "PostgreSQL replay changed unrelated subject rows"
        assert restored_store.get_memory_by_id(
            unrelated_memory_id, tenant_id=tenant_id
        ) is not None, "PostgreSQL replay removed an unrelated subject"
        replay_again = replay_service.replay_bundle(recovery_bundle, tenant_id)
        assert replay_again["receipts_added"] == 0
        assert replay_again["tombstones_added"] == 0
        verify_conn = psycopg2.connect(runtime_target_dsn)
        try:
            with verify_conn.cursor() as cur:
                # Raw tenant GUCs are caller-controlled. Use the production
                # signed, transaction-bound assertion for restore verification.
                restored_store._set_tenant_context(cur, tenant_id)
                cur.execute(
                    "SELECT tombstone_ref, receipt_hash FROM subject_erasure_tombstones "
                    "WHERE tenant_id = %s AND tombstone_ref = %s",
                    (tenant_id, tombstone_ref),
                )
                tombstone = cur.fetchone()
                assert tombstone is not None, "restored PostgreSQL tombstone missing"
                cur.execute(
                    "SELECT payload_json, payload_sha256, signing_key_id, signature "
                    "FROM erasure_receipts WHERE tenant_id = %s ORDER BY created_at DESC LIMIT 1",
                    (tenant_id,),
                )
                receipt_row = cur.fetchone()
                assert receipt_row is not None, "restored PostgreSQL signed receipt missing"
                receipt = {
                    "payload": json.loads(receipt_row[0]),
                    "payload_sha256": receipt_row[1],
                    "signature_algorithm": "Ed25519",
                    "signing_key_id": receipt_row[2],
                    "signature": receipt_row[3],
                }
                verify_signed_receipt(
                    receipt,
                    Ed25519PublicKey.from_public_bytes(signer.public_key_bytes()),
                    expected_tenant_ref=keyring.derive_tenant_ref(tenant_id),
                )
                assert tombstone[1] == receipt["payload_sha256"], "restored tombstone/receipt hash mismatch"
        finally:
            verify_conn.close()

        blocked = False
        try:
            restored_store.insert_memory({
                "id": "drill-reintroduced-" + uuid.uuid4().hex,
                "tenant_id": tenant_id,
                "subject_ref": subject_ref,
                "tombstone_ref": tombstone_ref,
                "content": "synthetic re-ingestion attempt",
                "category": "fact",
                "confidence": 0.9,
                "created_at": time.time(),
                "embedding": [0.1] * vector_dimension,
            })
        except RuntimeError as exc:
            blocked = str(exc) == "subject_erased"
        assert blocked, "restored PostgreSQL tombstone did not block re-ingestion"
        print(
            "[postgres] PASS source_rows=" + str(restored_rows)
            + " ledger=v" + str(ver)
            + " pre_erasure_replay=valid receipt_signature=valid reingestion=blocked"
        )
        return True
    finally:
        original_error = sys.exc_info()[1]
        cleanup_errors = []
        # Close application pools before terminating sessions and dropping the
        # disposable clone. Do not discard cleanup failures as warnings.
        for store in (restored_store, pg_store):
            pool = getattr(store, "_pool", None) if store is not None else None
            if pool is not None:
                try:
                    pool.closeall()
                except Exception as close_error:
                    cleanup_errors.append(
                        "runtime pool close failed (error type: "
                        + type(close_error).__name__ + ")"
                    )

        if creation_ambiguous:
            cleanup_errors.append(
                "scratch database creation outcome is ambiguous for "
                + target_db
                + "; inspect this exact database and remove it manually if present"
            )
        # Remove only the random database whose CREATE was acknowledged or
        # positively reconciled after a lost acknowledgement.
        if target_created and source_dsn:
            try:
                subprocess.run(
                    [
                        _psql_executable(), "-X", "-w", "-d", source_dsn,
                        "-v", "ON_ERROR_STOP=1", "-c", terminate_sql,
                    ],
                    check=True, env=pg_env, capture_output=True, text=True,
                )  # nosec B603 - fixed SQL, sanitized DSN, shell=False
            except Exception as cleanup_error:
                cleanup_errors.append(
                    "could not terminate sessions for scratch database "
                    + target_db + " (error type: " + type(cleanup_error).__name__ + ")"
                )
            try:
                subprocess.run(
                    [
                        _psql_executable(), "-X", "-w", "-d", source_dsn,
                        "-v", "ON_ERROR_STOP=1", "-c", drop_sql,
                    ],
                    check=True, env=pg_env, capture_output=True, text=True,
                )  # nosec B603 - fixed SQL, sanitized DSN, shell=False
                print("[postgres] removed scratch database " + target_db)
            except Exception as cleanup_error:
                cleanup_errors.append(
                    "could not remove its own scratch database "
                    + target_db + " (error type: " + type(cleanup_error).__name__ + ")"
                )

        if original_pgpass is None:
            os.environ.pop("PGPASSFILE", None)
        else:
            os.environ["PGPASSFILE"] = original_pgpass
        if original_pgpassword is None:
            os.environ.pop("PGPASSWORD", None)
        else:
            os.environ["PGPASSWORD"] = original_pgpassword

        try:
            shutil.rmtree(tmp)
        except FileNotFoundError:
            pass
        except Exception as cleanup_error:
            cleanup_errors.append(
                "could not remove temporary PostgreSQL dump directory "
                + tmp + " (error type: " + type(cleanup_error).__name__ + ")"
            )

        if cleanup_errors:
            message = "PostgreSQL backup/restore drill cleanup failed: " + "; ".join(cleanup_errors)
            if original_error is not None:
                message += "; original operation failure type: " + type(original_error).__name__
            raise RuntimeError(message) from None


def main(argv=None):
    parser = argparse.ArgumentParser(description="SynapseMemory backup/restore drill")
    parser.add_argument("--postgres", action="store_true",
                        help="also run the PostgreSQL drill (needs pg_dump/pg_restore/psql)")
    parser.add_argument("--allow-source-clone", action="store_true",
                        help="required: explicitly allow cloning the entire DATABASE_URL database into a random disposable target that is removed after verification")
    parser.add_argument("--keep", action="store_true",
                        help="keep the SQLite drill working directory for inspection")
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL", ""),
                        help="Postgres DSN (defaults to $DATABASE_URL)")
    args = parser.parse_args(argv)
    if args.postgres and not args.allow_source_clone:
        parser.error("--postgres clones the entire source database into a random disposable target; use a sanitized test database and pass --allow-source-clone explicitly")

    ran = 0
    print("== SynapseMemory backup/restore drill ==")
    workdir = tempfile.mkdtemp(prefix="synapse-drill-")
    try:
        evidence = sqlite_drill(workdir, keep=args.keep)
        ran += 1
        print("[sqlite] PASS rows=" + str(evidence["rows"]) + " ledger=v" + str(evidence["ledger"]))
    except AssertionError as exc:
        print("[sqlite] FAIL " + str(exc))
        return 1

    if args.postgres:
        try:
            if postgres_drill(args.database_url):
                ran += 1
        except subprocess.CalledProcessError as exc:
            print("[postgres] FAIL command exited " + str(exc.returncode))
            return 1
        except (AssertionError, ValueError, RuntimeError) as exc:
            print("[postgres] FAIL " + str(exc))
            return 1

    if ran == 0:
        print("No drill could run in this environment.")
        return 2
    print("Drill complete: " + str(ran) + " backend(s) verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
