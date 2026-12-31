"""Failure-injection and restart-safety tests for content-key rotation."""

import json
import os
import sqlite3
import uuid
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet, InvalidToken

from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.encryption_rotation import (
    EncryptionRotationError,
    _assert_postgres_runtime_role,
    rotate_postgres_tenant,
    rotate_sqlite_store,
)
from synapse_memory.core.pgvector_db import PGVectorMemoryStore
from synapse_memory.core.sqlite_db import SQLiteMemoryStore


def _insert_memory(store, memory_id, tenant_id, content):
    store.insert_memory(
        {
            "id": memory_id,
            "tenant_id": tenant_id,
            "content": content,
            "category": "private",
            "confidence": 1.0,
            "created_at": 100.0,
            "token_cost": 10,
            "embedding": [0.1, 0.2, 0.3],
        }
    )


def _raw_rows(database_path):
    connection = sqlite3.connect(str(database_path))
    try:
        return connection.execute(
            "SELECT id, tenant_id, content, embedding FROM memories ORDER BY id"
        ).fetchall()
    finally:
        connection.close()



class _SequenceCursor:
    def __init__(self, rows):
        self.rows = list(rows)
        self.executed = []

    def execute(self, query, params=None):
        self.executed.append((query, params))

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None


def test_postgres_rotation_requires_direct_nobypassrls_runtime_identity():
    store = SimpleNamespace(runtime_role="synapse_app", admin_role="synapse_admin")
    cursor = _SequenceCursor(
        [
            ("synapse_app", "synapse_app"),
            (False, False, False, False, False, False, False),
            ("synapse_admin",),
        ]
    )

    _assert_postgres_runtime_role(cursor, store)

    assert len(cursor.executed) == 3


@pytest.mark.parametrize(
    "identity",
    [
        ("synapse_admin", "synapse_admin"),
        ("synapse_app", "synapse_admin"),
        ("synapse_app", "synapse_app"),
    ],
)
def test_postgres_rotation_rejects_privileged_login_or_role_attributes(identity):
    store = SimpleNamespace(runtime_role="synapse_app", admin_role="synapse_admin")
    role_attributes = (False, True, False, False, False, False, False)
    rows = [identity]
    if identity == ("synapse_app", "synapse_app"):
        rows.append(role_attributes)
    cursor = _SequenceCursor(rows)

    with pytest.raises(EncryptionRotationError):
        _assert_postgres_runtime_role(cursor, store)


def test_postgres_rotation_rejects_runtime_table_ownership():
    store = SimpleNamespace(runtime_role="synapse_app", admin_role="synapse_admin")
    cursor = _SequenceCursor(
        [
            ("synapse_app", "synapse_app"),
            (False, False, False, False, False, False, False),
            ("synapse_app",),
        ]
    )

    with pytest.raises(EncryptionRotationError, match="must not own public.memories"):
        _assert_postgres_runtime_role(cursor, store)


def test_postgres_rotation_rejects_invalid_or_aliased_runtime_role():
    cursor = _SequenceCursor([])
    invalid = SimpleNamespace(runtime_role="bad-role", admin_role="synapse_admin")
    aliased = SimpleNamespace(runtime_role="synapse_admin", admin_role="synapse_admin")

    with pytest.raises(EncryptionRotationError, match="distinct configured"):
        _assert_postgres_runtime_role(cursor, invalid)
    with pytest.raises(EncryptionRotationError, match="distinct configured"):
        _assert_postgres_runtime_role(cursor, aliased)



def test_sqlite_rotation_dry_run_apply_and_restart_are_idempotent(tmp_path):
    database_path = tmp_path / "rotation.db"
    old_key = Fernet.generate_key()
    new_key = Fernet.generate_key()
    old_provider = FernetEncryptionProvider(key=old_key)

    old_store = SQLiteMemoryStore(
        db_path=str(database_path),
        encryption_provider=old_provider,
    )
    _insert_memory(old_store, "mem_a", "tenant_a", "synthetic A")
    _insert_memory(old_store, "mem_b", "tenant_a", "synthetic B")
    _insert_memory(old_store, "mem_other", "tenant_b", "synthetic other tenant")
    old_store.close()

    keyring = FernetEncryptionProvider(keys=[new_key, old_key])
    store = SQLiteMemoryStore(
        db_path=str(database_path),
        encryption_provider=keyring,
    )
    try:
        before = _raw_rows(database_path)
        preview = rotate_sqlite_store(
            store,
            tenant_id="tenant_a",
            batch_size=1,
            dry_run=True,
        )
        assert preview.dry_run is True
        assert preview.scanned_records == 2
        assert preview.reencrypted_fields == 4
        assert preview.batches_processed == 2
        assert _raw_rows(database_path) == before

        applied = rotate_sqlite_store(
            store,
            tenant_id="tenant_a",
            batch_size=1,
            dry_run=False,
        )
        assert applied.dry_run is False
        assert applied.scanned_records == 2
        assert applied.reencrypted_fields == 4
        assert applied.batches_processed == 2

        after = _raw_rows(database_path)
        assert after[0][2] != before[0][2]
        assert after[1][2] != before[1][2]
        # The other tenant is deliberately outside the operation's RLS-equivalent
        # SQLite predicate and must retain its original ciphertext.
        assert after[2][2:] == before[2][2:]

        for memory_id, _, content_ciphertext, embedding_ciphertext in after[:2]:
            assert Fernet(new_key).decrypt(content_ciphertext.encode("ascii"))
            assert Fernet(new_key).decrypt(embedding_ciphertext.encode("ascii"))

        replay = rotate_sqlite_store(
            store,
            tenant_id="tenant_a",
            batch_size=2,
            dry_run=False,
        )
        assert replay.scanned_records == 2
        assert replay.reencrypted_fields == 0
        assert replay.already_active_fields == 4
        assert replay.batches_processed == 1

        assert store.get_memory_by_id("mem_a", tenant_id="tenant_a")["content"] == (
            "synthetic A"
        )
        assert store.get_memory_by_id("mem_b", tenant_id="tenant_a")["content"] == (
            "synthetic B"
        )
    finally:
        store.close()



def test_sqlite_store_default_constructor_loads_complete_keyring(monkeypatch, tmp_path):
    database_path = tmp_path / "default-store-keyring.db"
    legacy_key = Fernet.generate_key()
    active_key = Fernet.generate_key()

    legacy_store = SQLiteMemoryStore(
        db_path=str(database_path),
        encryption_provider=FernetEncryptionProvider(key=legacy_key),
    )
    _insert_memory(
        legacy_store,
        "legacy-memory",
        "tenant_a",
        "readable through fallback key",
    )
    legacy_store.close()

    monkeypatch.setenv(
        "SYNAPSE_ENCRYPTION_KEYS",
        f"{active_key.decode('ascii')},{legacy_key.decode('ascii')}",
    )
    monkeypatch.setenv(
        "SYNAPSE_KEY_FILE",
        str(tmp_path / "unused-development-key"),
    )
    store = SQLiteMemoryStore(db_path=str(database_path))
    try:
        assert store.get_memory_by_id(
            "legacy-memory", tenant_id="tenant_a"
        )["content"] == "readable through fallback key"

        _insert_memory(
            store,
            "new-memory",
            "tenant_a",
            "written with primary key",
        )
        raw = _raw_rows(database_path)
        new_row = next(row for row in raw if row[0] == "new-memory")
        assert Fernet(active_key).decrypt(new_row[2].encode("ascii")) == (
            b"written with primary key"
        )
    finally:
        store.close()

def test_sqlite_rotation_rolls_back_entire_failed_batch(tmp_path):
    database_path = tmp_path / "rotation-rollback.db"
    old_key = Fernet.generate_key()
    new_key = Fernet.generate_key()
    old_provider = FernetEncryptionProvider(key=old_key)
    old_store = SQLiteMemoryStore(
        db_path=str(database_path),
        encryption_provider=old_provider,
    )
    _insert_memory(old_store, "mem_a", "tenant_a", "synthetic A")
    _insert_memory(old_store, "mem_b", "tenant_a", "synthetic B")
    old_store.close()

    # Corrupt a later field in the same batch. The earlier row may have been
    # prepared for UPDATE in the transaction, but nothing may commit.
    connection = sqlite3.connect(str(database_path))
    try:
        connection.execute(
            "UPDATE memories SET embedding = ? WHERE id = ?",
            ("not-a-fernet-token", "mem_b"),
        )
        connection.commit()
    finally:
        connection.close()

    before = _raw_rows(database_path)
    store = SQLiteMemoryStore(
        db_path=str(database_path),
        encryption_provider=FernetEncryptionProvider(keys=[new_key, old_key]),
    )
    try:
        with pytest.raises(EncryptionRotationError, match="could not be decrypted"):
            rotate_sqlite_store(
                store,
                tenant_id="tenant_a",
                batch_size=10,
                dry_run=False,
            )
        after = _raw_rows(database_path)
        assert after == before
        # Existing encrypted fields are still readable by the old key; the
        # failed transaction did not partially rotate the first row.
        assert Fernet(old_key).decrypt(after[0][2].encode("ascii")) == b"synthetic A"
        with pytest.raises(InvalidToken):
            Fernet(new_key).decrypt(after[0][2].encode("ascii"))
    finally:
        store.close()



def test_rotation_cli_defaults_to_dry_run_and_requires_key_fingerprint_for_apply(
    monkeypatch, tmp_path, capsys
):
    from synapse_memory.cli.encryption_rotation_cli import main

    database_path = tmp_path / "rotation-cli.db"
    old_key = Fernet.generate_key()
    new_key = Fernet.generate_key()
    old_store = SQLiteMemoryStore(
        db_path=str(database_path),
        encryption_provider=FernetEncryptionProvider(key=old_key),
    )
    _insert_memory(
        old_store,
        "cli-memory",
        "tenant_cli",
        "synthetic CLI rotation content",
    )
    old_store.close()

    monkeypatch.setenv(
        "SYNAPSE_ENCRYPTION_KEYS",
        f"{new_key.decode('ascii')},{old_key.decode('ascii')}",
    )
    monkeypatch.setenv("SYNAPSE_KEY_FILE", str(tmp_path / "unused-development-key"))

    base_args = [
        "--backend", "sqlite",
        "--database-path", str(database_path),
        "--tenant-id", "tenant_cli",
        "--batch-size", "1",
    ]
    before = _raw_rows(database_path)
    assert main(base_args) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["dry_run"] is True
    assert preview["reencrypted_fields"] == 2
    assert _raw_rows(database_path) == before

    with pytest.raises(SystemExit):
        main(base_args + ["--apply"])
    capsys.readouterr()

    active_provider = FernetEncryptionProvider()
    assert main(
        base_args
        + [
            "--apply",
            "--expected-active-key-fingerprint",
            active_provider.active_key_fingerprint,
        ]
    ) == 0
    applied = __import__("json").loads(capsys.readouterr().out)
    assert applied["dry_run"] is False
    assert applied["reencrypted_fields"] == 2

    # Once every row is verified under the new key, a one-key-only process can
    # still read the migrated SQLite store without retaining the old key.
    monkeypatch.setenv("SYNAPSE_ENCRYPTION_KEYS", new_key.decode("ascii"))
    new_only_store = SQLiteMemoryStore(db_path=str(database_path))
    try:
        assert new_only_store.get_memory_by_id(
            "cli-memory", tenant_id="tenant_cli"
        )["content"] == "synthetic CLI rotation content"
    finally:
        new_only_store.close()



def test_rotation_cli_never_generates_a_key_for_maintenance(monkeypatch, tmp_path, capsys):
    from synapse_memory.cli.encryption_rotation_cli import main

    for name in (
        "SYNAPSE_ENCRYPTION_KEYS",
        "SYNAPSE_ENCRYPTION_KEY",
        "SYNAPSE_ENCRYPTION_KEY_B64_FILE",
        "SYNAPSE_KMS_PROVIDER",
        "SYNAPSE_KMS_KEY_REF",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SYNAPSE_KEY_FILE", str(tmp_path / "missing-key-file"))

    result = main(
        [
            "--backend", "sqlite",
            "--database-path", str(tmp_path / "not-opened.db"),
            "--tenant-id", "tenant_a",
        ]
    )
    assert result == 2
    error = json.loads(capsys.readouterr().err)
    assert "never creates a development key" in error["message"]
    assert not (tmp_path / "missing-key-file").exists()
    assert not (tmp_path / "not-opened.db").exists()

def test_rotation_cli_refuses_apply_when_selected_scope_is_empty(
    monkeypatch, tmp_path, capsys
):
    from synapse_memory.cli.encryption_rotation_cli import main

    database_path = tmp_path / "empty-rotation-scope.db"
    key = Fernet.generate_key()
    monkeypatch.setenv("SYNAPSE_ENCRYPTION_KEYS", key.decode("ascii"))
    monkeypatch.setenv(
        "SYNAPSE_KEY_FILE",
        str(tmp_path / "unused-development-key"),
    )

    store = SQLiteMemoryStore(
        db_path=str(database_path),
        encryption_provider=FernetEncryptionProvider(key=key),
    )
    store.close()

    provider = FernetEncryptionProvider(key=key)
    result = main(
        [
            "--backend", "sqlite",
            "--database-path", str(database_path),
            "--tenant-id", "tenant_missing_or_mistyped",
            "--apply",
            "--expected-active-key-fingerprint",
            provider.active_key_fingerprint,
        ]
    )
    assert result == 2
    error = json.loads(capsys.readouterr().err)
    assert "No memory records matched" in error["message"]

def test_sqlite_rotation_rejects_unsafe_scope_and_batch_size(tmp_path):
    store = SQLiteMemoryStore(
        db_path=str(tmp_path / "rotation-validation.db"),
        encryption_provider=FernetEncryptionProvider(key=Fernet.generate_key()),
    )
    try:
        with pytest.raises(ValueError, match="tenant_id"):
            rotate_sqlite_store(store, tenant_id="bad tenant")
        with pytest.raises(ValueError, match="batch_size"):
            rotate_sqlite_store(store, batch_size=0)
        with pytest.raises(ValueError, match="batch_size"):
            rotate_sqlite_store(store, batch_size=True)
    finally:
        store.close()

@pytest.mark.skipif(
    not os.environ.get("SYNAPSE_APP_DATABASE_URL", "").startswith(("postgres://", "postgresql://")),
    reason="requires the isolated least-privilege PostgreSQL runtime DSN",
)
def test_postgres_rotation_interrupted_batch_resume_and_new_key_only(monkeypatch):
    """Exercise real tenant-scoped PostgreSQL rotation with synthetic records."""
    from cryptography.fernet import Fernet

    database_url = os.environ["SYNAPSE_APP_DATABASE_URL"]
    old_key = Fernet.generate_key()
    new_key = Fernet.generate_key()
    old_provider = FernetEncryptionProvider(key=old_key)
    provider = FernetEncryptionProvider(keys=[new_key, old_key])
    tenant_id = "rotation_pg_" + uuid.uuid4().hex
    memory_ids = ["rotation_pg_" + uuid.uuid4().hex for _ in range(3)]
    store = PGVectorMemoryStore(
        connection_string=database_url,
        dimension=384,
        encryption_provider=old_provider,
        auto_init=True,
        fail_closed=True,
        apply_schema=False,
    )

    try:
        for index, memory_id in enumerate(memory_ids):
            store.insert_memory({
                "id": memory_id,
                "tenant_id": tenant_id,
                "content": f"synthetic PostgreSQL rotation record {index}",
                "category": "rotation-drill",
                "confidence": 1.0,
                "created_at": 100.0 + index,
                "last_accessed_at": 100.0 + index,
                "access_count": 0,
                "token_cost": 4,
                "embedding": [0.1] * 384,
                "feedback_multiplier": 1.0,
            })

        store.encryption_provider = provider
        original_reencrypt = provider.reencrypt
        calls = {"count": 0}

        def interrupt_second_batch(ciphertext):
            calls["count"] += 1
            if calls["count"] == 2:
                raise RuntimeError("synthetic PostgreSQL rotation interruption")
            return original_reencrypt(ciphertext)

        provider.reencrypt = interrupt_second_batch
        try:
            with pytest.raises(EncryptionRotationError):
                rotate_postgres_tenant(
                    store,
                    tenant_id=tenant_id,
                    batch_size=1,
                    dry_run=False,
                )
        finally:
            provider.reencrypt = original_reencrypt

        def raw_content_by_id():
            connection = store._get_connection()
            try:
                with connection.cursor() as cursor:
                    store._set_tenant_context(cursor, tenant_id)
                    cursor.execute(
                        "SELECT id, content FROM public.memories "
                        "WHERE tenant_id = %s AND id = ANY(%s) ORDER BY id",
                        (tenant_id, memory_ids),
                    )
                    return dict(cursor.fetchall())
            finally:
                store._return_connection(connection)

        partially_rotated = raw_content_by_id()
        assert len(partially_rotated) == 3
        first_ciphertext = partially_rotated[sorted(memory_ids)[0]]
        second_ciphertext = partially_rotated[sorted(memory_ids)[1]]
        assert Fernet(new_key).decrypt(first_ciphertext.encode()).decode().startswith(
            "synthetic PostgreSQL rotation record"
        )
        assert Fernet(old_key).decrypt(second_ciphertext.encode()).decode().startswith(
            "synthetic PostgreSQL rotation record"
        )
        with pytest.raises(InvalidToken):
            Fernet(new_key).decrypt(second_ciphertext.encode())

        report = rotate_postgres_tenant(
            store,
            tenant_id=tenant_id,
            batch_size=1,
            dry_run=False,
        )
        assert report.scanned_records == 3
        assert report.reencrypted_fields == 2
        assert report.already_active_fields == 1

        store.encryption_provider = FernetEncryptionProvider(key=new_key)
        verification = rotate_postgres_tenant(
            store,
            tenant_id=tenant_id,
            batch_size=1,
            dry_run=True,
        )
        assert verification.reencrypted_fields == 0
        assert verification.already_active_fields == 3
        for memory_id in memory_ids:
            record = store.get_memory_by_id(memory_id, tenant_id=tenant_id)
            assert record is not None
            assert record["content"].startswith("synthetic PostgreSQL rotation record")
    finally:
        try:
            for memory_id in memory_ids:
                store.delete_memory(memory_id, tenant_id=tenant_id)
        finally:
            pool = getattr(store, "_pool", None)
            if pool is not None:
                pool.closeall()
