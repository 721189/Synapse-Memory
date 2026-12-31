"""Safety tests for manifest-gated legacy plaintext reconciliation."""

import hashlib
import sqlite3

import pytest
from cryptography.fernet import Fernet

from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.encryption_reconciliation import (
    LegacyPlaintextReconciliationError,
    reconcile_sqlite_legacy_plaintext,
)
from synapse_memory.core.sqlite_db import SQLiteMemoryStore


def _store_with_plaintext(path, key, memory_id, tenant_id, plaintext):
    provider = FernetEncryptionProvider(key=key)
    store = SQLiteMemoryStore(db_path=str(path), encryption_provider=provider)
    store.insert_memory({
        "id": memory_id,
        "tenant_id": tenant_id,
        "content": plaintext,
        "category": "private",
        "confidence": 1.0,
        "created_at": 100.0,
        "token_cost": 1,
        "embedding": [0.1, 0.2, 0.3],
    })
    conn = store._get_connection()
    try:
        # Model a historically confirmed plaintext row and its search projection.
        conn.execute(
            "UPDATE memories SET content = ?, content_plain = ? WHERE id = ? AND tenant_id = ?",
            (plaintext, plaintext, memory_id, tenant_id),
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS reconciliation_audit "
            "(operation TEXT, tenant_id TEXT, memory_id TEXT, evidence_ref TEXT)"
        )
        conn.commit()
    finally:
        if str(path) != ":memory:":
            conn.close()
    return store, provider


def _raw_content(path, memory_id):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            "SELECT content, content_plain FROM memories WHERE id = ?",
            (memory_id,),
        ).fetchone()
    finally:
        conn.close()


def _audit_writer(connection, event):
    connection.execute(
        "INSERT INTO reconciliation_audit VALUES (?, ?, ?, ?)",
        (event["operation"], event["tenant_id"], event["memory_id"], event["evidence_ref"]),
    )


def _manifest(memory_id, plaintext, evidence_ref="review-2026-001"):
    return [{
        "id": memory_id,
        "expected_content_sha256": hashlib.sha256(
            plaintext.encode("utf-8")
        ).hexdigest(),
        "evidence_ref": evidence_ref,
    }]


def test_sqlite_reconciliation_is_dry_run_first_and_preserves_search_projection(tmp_path):
    path = tmp_path / "legacy-plaintext.db"
    key = Fernet.generate_key()
    plaintext = "synthetic confirmed legacy plaintext"
    store, provider = _store_with_plaintext(
        path, key, "legacy-a", "tenant-a", plaintext
    )
    try:
        before = _raw_content(str(path), "legacy-a")
        manifest = _manifest("legacy-a", plaintext)

        preview = reconcile_sqlite_legacy_plaintext(
            store, tenant_id="tenant-a", manifest=manifest, batch_size=1,
            dry_run=True,
        )
        assert preview.dry_run is True
        assert preview.candidates == 1
        assert preview.encrypted == 1
        assert _raw_content(str(path), "legacy-a") == before

        applied = reconcile_sqlite_legacy_plaintext(
            store, tenant_id="tenant-a", manifest=manifest, batch_size=1,
            dry_run=False, audit_writer=_audit_writer,
        )
        assert applied.dry_run is False
        encrypted_content, projection = _raw_content(str(path), "legacy-a")
        assert encrypted_content != plaintext
        assert provider.decrypt(encrypted_content) == plaintext
        assert projection == plaintext
        audit = sqlite3.connect(path)
        try:
            assert audit.execute(
                "SELECT operation, tenant_id, memory_id, evidence_ref FROM reconciliation_audit"
            ).fetchall() == [(
                "legacy_plaintext_encrypted", "tenant-a", "legacy-a", "review-2026-001"
            )]
        finally:
            audit.close()
    finally:
        store.close()


def test_sqlite_reconciliation_rejects_stale_hash_and_rolls_back_batch(tmp_path):
    path = tmp_path / "legacy-stale.db"
    key = Fernet.generate_key()
    store, _ = _store_with_plaintext(
        path, key, "legacy-a", "tenant-a", "synthetic A"
    )
    conn = store._get_connection()
    try:
        conn.execute(
            "INSERT INTO memories (id, tenant_id, content, content_plain, category, "
            "confidence, created_at, last_accessed_at, access_count, token_cost, "
            "embedding, feedback_multiplier) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("legacy-b", "tenant-a", "synthetic B", "synthetic B", "private",
             1.0, 100.0, 100.0, 0, 1, "not-a-vector", 1.0),
        )
        conn.commit()
        conn.execute(
            "UPDATE memories SET content = ? WHERE id = ?",
            ("changed after review", "legacy-b"),
        )
        conn.commit()
    finally:
        if str(path) != ":memory:":
            conn.close()

    try:
        manifest = _manifest("legacy-a", "synthetic A") + _manifest(
            "legacy-b", "synthetic B", "review-2026-002"
        )
        before_a = _raw_content(str(path), "legacy-a")
        with pytest.raises(LegacyPlaintextReconciliationError, match="changed since evidence"):
            reconcile_sqlite_legacy_plaintext(
                store, tenant_id="tenant-a", manifest=manifest,
                batch_size=2, dry_run=False,
            )
        assert _raw_content(str(path), "legacy-a") == before_a
    finally:
        store.close()


def test_sqlite_reconciliation_refuses_decryptable_ciphertext_and_bad_manifest(tmp_path):
    path = tmp_path / "legacy-ciphertext.db"
    key = Fernet.generate_key()
    plaintext = "already encrypted"
    store = SQLiteMemoryStore(
        db_path=str(path), encryption_provider=FernetEncryptionProvider(key=key)
    )
    store.insert_memory({
        "id": "encrypted-a", "tenant_id": "tenant-a", "content": plaintext,
        "category": "private", "confidence": 1.0, "created_at": 100.0,
        "token_cost": 1, "embedding": [0.1, 0.2, 0.3],
    })
    encrypted_before = _raw_content(str(path), "encrypted-a")
    try:
        with pytest.raises(LegacyPlaintextReconciliationError, match="use key rotation"):
            reconcile_sqlite_legacy_plaintext(
                store, tenant_id="tenant-a",
                manifest=_manifest("encrypted-a", encrypted_before[0]),
                dry_run=False,
            )
        assert _raw_content(str(path), "encrypted-a") == encrypted_before

        with pytest.raises(ValueError, match="evidence reference"):
            reconcile_sqlite_legacy_plaintext(
                store, tenant_id="tenant-a",
                manifest=[{
                    "id": "encrypted-a",
                    "expected_content_sha256": hashlib.sha256(
                        encrypted_before[0].encode("utf-8")
                    ).hexdigest(),
                    "evidence_ref": "",
                }],
            )
    finally:
        store.close()
