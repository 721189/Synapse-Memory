"""Read-only encryption inventory regression tests."""
import sqlite3

from cryptography.fernet import Fernet

from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.encryption_inventory import inventory_sqlite_store
from synapse_memory.core.sqlite_db import SQLiteMemoryStore


def _insert(store, memory_id, tenant_id, content):
    store.insert_memory({
        "id": memory_id, "tenant_id": tenant_id, "content": content,
        "category": "private", "confidence": 1.0, "created_at": 100.0,
        "token_cost": 1, "embedding": [0.1, 0.2, 0.3],
    })


def test_sqlite_inventory_classifies_without_exposing_or_mutating_rows(tmp_path):
    path = tmp_path / "inventory.db"
    old_key, active_key = Fernet.generate_key(), Fernet.generate_key()
    old_store = SQLiteMemoryStore(
        db_path=str(path), encryption_provider=FernetEncryptionProvider(key=old_key)
    )
    _insert(old_store, "a", "tenant_a", "synthetic legacy-key record")
    _insert(old_store, "b", "tenant_b", "other tenant record")
    old_store.close()

    conn = sqlite3.connect(path)
    try:
        # A damaged token must remain ambiguous, never be called plaintext.
        conn.execute(
            "UPDATE memories SET content=?, content_plain=? WHERE id='a'",
            ("broken-token", "synthetic legacy-key record"),
        )
        conn.commit()
    finally:
        conn.close()

    provider = FernetEncryptionProvider(keys=[active_key, old_key])
    store = SQLiteMemoryStore(db_path=str(path), encryption_provider=provider)
    try:
        before = sqlite3.connect(path).execute(
            "SELECT id, tenant_id, content, embedding FROM memories ORDER BY id"
        ).fetchall()
        report = inventory_sqlite_store(store, tenant_id="tenant_a", batch_size=1)
        after_conn = sqlite3.connect(path)
        try:
            after = after_conn.execute(
                "SELECT id, tenant_id, content, embedding FROM memories ORDER BY id"
            ).fetchall()
        finally:
            after_conn.close()

        assert report.scanned_records == 1
        assert report.plaintext_projection_records == 1
        assert report.projection_matches_content == 0
        assert report.projection_differs_from_content == 1
        assert report.encrypted_fields == {
            "active_key": 0,
            "fallback_key": 1,
            "unreadable_or_ambiguous": 1,
            "missing": 0,
            "non_text": 0,
        }
        assert before == after
        assert "broken-token" not in repr(report.to_dict())
    finally:
        store.close()

def test_inventory_cli_refuses_to_generate_a_development_key(monkeypatch, tmp_path, capsys):
    from synapse_memory.cli.encryption_inventory_cli import main

    for name in (
        "SYNAPSE_ENCRYPTION_KEYS", "SYNAPSE_ENCRYPTION_KEY",
        "SYNAPSE_ENCRYPTION_KEY_B64_FILE", "SYNAPSE_KMS_PROVIDER",
        "SYNAPSE_KMS_KEY_REF",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SYNAPSE_KEY_FILE", str(tmp_path / "missing-key"))
    result = main([
        "--backend", "sqlite", "--database-path", str(tmp_path / "missing.db"),
        "--tenant-id", "tenant_a",
    ])
    assert result == 2
    assert "never creates a development key" in capsys.readouterr().err
    assert not (tmp_path / "missing-key").exists()
    assert not (tmp_path / "missing.db").exists()

def test_sqlite_inventory_preserves_shared_in_memory_connection():
    key = Fernet.generate_key()
    store = SQLiteMemoryStore(
        db_path=":memory:",
        encryption_provider=FernetEncryptionProvider(key=key),
    )
    try:
        _insert(store, "memory_a", "tenant_a", "synthetic in-memory fixture")
        report = inventory_sqlite_store(store, tenant_id="tenant_a", batch_size=1)
        assert report.scanned_records == 1
        conn = store._get_connection()
        assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
    finally:
        store.close()

def test_inventory_cli_refuses_to_create_missing_sqlite_database(monkeypatch, tmp_path, capsys):
    from synapse_memory.cli.encryption_inventory_cli import main

    monkeypatch.setenv("SYNAPSE_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    database = tmp_path / "does-not-exist.db"
    result = main([
        "--backend", "sqlite", "--database-path", str(database),
        "--tenant-id", "tenant_a",
    ])
    assert result == 2
    assert "existing database file" in capsys.readouterr().err
    assert not database.exists()
