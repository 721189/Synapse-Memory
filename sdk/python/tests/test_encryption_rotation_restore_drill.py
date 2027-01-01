"""Disposable backup/restore drill for content-encryption key rotation.

This test uses synthetic SQLite data and the real rotation implementation. It
proves old-key backup recovery, partial-batch interruption/resumption, and
post-rotation recovery with the new key alone.
"""

import sqlite3

import pytest
from cryptography.fernet import Fernet, InvalidToken

from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.encryption_rotation import (
    EncryptionRotationError,
    rotate_sqlite_store,
)
from synapse_memory.core.sqlite_db import SQLiteMemoryStore


def _insert(store, memory_id, content):
    store.insert_memory(
        {
            "id": memory_id,
            "tenant_id": "rotation-drill-tenant",
            "content": content,
            "category": "rotation-drill",
            "confidence": 1.0,
            "created_at": 100.0,
            "token_cost": 1,
            "embedding": [0.1, 0.2, 0.3],
        }
    )


def _backup(source, destination):
    source_conn = sqlite3.connect(str(source))
    target_conn = sqlite3.connect(str(destination))
    try:
        source_conn.backup(target_conn)
    finally:
        target_conn.close()
        source_conn.close()


def _raw_rows(path):
    connection = sqlite3.connect(str(path))
    try:
        return connection.execute(
            "SELECT id, content, embedding FROM memories "
            "WHERE tenant_id = ? ORDER BY id",
            ("rotation-drill-tenant",),
        ).fetchall()
    finally:
        connection.close()


def _assert_readable(path, key, expected):
    store = SQLiteMemoryStore(
        db_path=str(path),
        encryption_provider=FernetEncryptionProvider(key=key),
    )
    try:
        for memory_id, content in expected.items():
            record = store.get_memory_by_id(
                memory_id, tenant_id="rotation-drill-tenant"
            )
            assert record is not None
            assert record["content"] == content
            assert record["embedding"] == [0.1, 0.2, 0.3]
    finally:
        store.close()


def test_backup_restore_rotation_and_interrupted_batch_resume(tmp_path):
    old_key = Fernet.generate_key()
    new_key = Fernet.generate_key()
    database = tmp_path / "working.db"
    pre_rotation_backup = tmp_path / "pre-rotation.db"
    pre_rotation_restore = tmp_path / "pre-rotation-restore.db"
    post_rotation_backup = tmp_path / "post-rotation.db"
    post_rotation_restore = tmp_path / "post-rotation-restore.db"

    expected = {
        "rotation-a": "synthetic rotation record A",
        "rotation-b": "synthetic rotation record B",
        "rotation-c": "synthetic rotation record C",
    }

    original = SQLiteMemoryStore(
        db_path=str(database),
        encryption_provider=FernetEncryptionProvider(key=old_key),
    )
    try:
        for memory_id, content in expected.items():
            _insert(original, memory_id, content)
    finally:
        original.close()

    # The pre-rotation backup must restore with the historical key.
    _backup(database, pre_rotation_backup)
    _backup(pre_rotation_backup, pre_rotation_restore)
    _assert_readable(pre_rotation_restore, old_key, expected)

    provider = FernetEncryptionProvider(keys=[new_key, old_key])
    rotate_store = SQLiteMemoryStore(
        db_path=str(database),
        encryption_provider=provider,
    )

    # Fail during the second one-row batch. The first batch must remain
    # committed, while the failing batch must remain entirely on the old key.
    original_reencrypt = provider.reencrypt
    calls = {"count": 0}

    def interrupt_after_first_batch(ciphertext):
        calls["count"] += 1
        if calls["count"] == 3:
            raise RuntimeError("synthetic process interruption")
        return original_reencrypt(ciphertext)

    provider.reencrypt = interrupt_after_first_batch
    try:
        with pytest.raises(EncryptionRotationError):
            rotate_sqlite_store(
                rotate_store,
                tenant_id="rotation-drill-tenant",
                batch_size=1,
                dry_run=False,
            )
    finally:
        provider.reencrypt = original_reencrypt

    partially_rotated = _raw_rows(database)
    assert len(partially_rotated) == 3
    assert Fernet(new_key).decrypt(partially_rotated[0][1].encode()) == (
        expected[partially_rotated[0][0]].encode()
    )
    assert Fernet(old_key).decrypt(partially_rotated[1][1].encode()) == (
        expected[partially_rotated[1][0]].encode()
    )
    with pytest.raises(InvalidToken):
        Fernet(new_key).decrypt(partially_rotated[1][1].encode())

    # Resume with the same ordered keyring. Already-rotated fields are
    # idempotent; remaining fields are migrated.
    report = rotate_sqlite_store(
        rotate_store,
        tenant_id="rotation-drill-tenant",
        batch_size=1,
        dry_run=False,
    )
    assert report.scanned_records == 3
    assert report.reencrypted_fields == 4
    assert report.already_active_fields == 2
    rotate_store.close()

    # A complete primary-key-only scan and read must succeed.
    new_only_provider = FernetEncryptionProvider(key=new_key)
    verify_store = SQLiteMemoryStore(
        db_path=str(database),
        encryption_provider=new_only_provider,
    )
    try:
        verify = rotate_sqlite_store(
            verify_store,
            tenant_id="rotation-drill-tenant",
            batch_size=1,
            dry_run=True,
        )
        assert verify.reencrypted_fields == 0
        assert verify.already_active_fields == 6
        for memory_id, content in expected.items():
            record = verify_store.get_memory_by_id(
                memory_id, tenant_id="rotation-drill-tenant"
            )
            assert record is not None
            assert record["content"] == content
    finally:
        verify_store.close()

    # The post-rotation backup must restore with the new key alone.
    _backup(database, post_rotation_backup)
    _backup(post_rotation_backup, post_rotation_restore)
    _assert_readable(post_rotation_restore, new_key, expected)

    old_only_store = SQLiteMemoryStore(
        db_path=str(post_rotation_restore),
        encryption_provider=FernetEncryptionProvider(key=old_key),
    )
    try:
        with pytest.raises(ValueError, match="Decryption failed: invalid key or payload"):
            old_only_store.get_memory_by_id(
                "rotation-a", tenant_id="rotation-drill-tenant"
            )
    finally:
        old_only_store.close()
