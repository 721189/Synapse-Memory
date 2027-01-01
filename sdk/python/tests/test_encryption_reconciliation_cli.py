"""CLI-level tests for the reviewed legacy plaintext reconciliation workflow."""

import hashlib
import json
import sqlite3

import pytest
from cryptography.fernet import Fernet

from synapse_memory.core.auth import SecurityManager
from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.sqlite_db import SQLiteMemoryStore


def _seed_legacy_plaintext(database_path, key, tenant_id, memory_id, plaintext):
    store = SQLiteMemoryStore(
        db_path=str(database_path),
        encryption_provider=FernetEncryptionProvider(key=key),
        fail_closed=True,
    )
    store.insert_memory({
        "id": memory_id,
        "tenant_id": tenant_id,
        "content": plaintext,
        "category": "legacy-cli-test",
        "confidence": 1.0,
        "created_at": 100.0,
        "token_cost": 1,
        "embedding": [0.1, 0.2, 0.3],
    })
    connection = store._get_connection()
    try:
        connection.execute(
            "UPDATE memories SET content = ?, content_plain = ? WHERE id = ? AND tenant_id = ?",
            (plaintext, plaintext, memory_id, tenant_id),
        )
        connection.commit()
    finally:
        connection.close()
        store.close()


def test_reconciliation_cli_dry_run_then_apply_with_durable_audit(
    monkeypatch, tmp_path, capsys
):
    from synapse_memory.cli.encryption_reconciliation_cli import main

    database_path = tmp_path / "legacy-cli.db"
    manifest_path = tmp_path / "reviewed-manifest.json"
    key = Fernet.generate_key()
    tenant_id = "tenant-cli"
    memory_id = "legacy-cli-memory"
    plaintext = "synthetic reviewed legacy plaintext from CLI test"

    _seed_legacy_plaintext(
        database_path, key, tenant_id, memory_id, plaintext
    )
    # Provision the existing durable auth-audit schema before invoking the
    # validation-only operator CLI.
    SecurityManager(db_path=str(database_path), fail_closed=True)
    monkeypatch.setenv("SYNAPSE_ENCRYPTION_KEY", key.decode("ascii"))
    monkeypatch.setenv("SYNAPSE_KEY_FILE", str(tmp_path / "unused-key-file"))

    manifest_path.write_text(
        json.dumps([{
            "id": memory_id,
            "expected_content_sha256": hashlib.sha256(
                plaintext.encode("utf-8")
            ).hexdigest(),
            "evidence_ref": "review-cli-2026-001",
        }]),
        encoding="utf-8",
    )

    common = [
        "--backend", "sqlite",
        "--database-path", str(database_path),
        "--tenant-id", tenant_id,
        "--manifest", str(manifest_path),
        "--batch-size", "1",
    ]
    assert main(common) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["dry_run"] is True
    assert preview["eligible"] == 1
    assert preview["encrypted"] == 0
    assert len(preview["active_key_fingerprint"]) == 64

    assert main(common + [
        "--apply",
        "--expected-active-key-fingerprint",
        preview["active_key_fingerprint"],
    ]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["dry_run"] is False
    assert applied["encrypted"] == 1

    database = sqlite3.connect(database_path)
    try:
        content, projection = database.execute(
            "SELECT content, content_plain FROM memories WHERE id = ?",
            (memory_id,),
        ).fetchone()
        audit = database.execute(
            "SELECT action, outcome, metadata_json FROM auth_audit_logs "
            "WHERE tenant_id = ? AND route = ?",
            (
                tenant_id,
                "/internal/encryption/legacy-plaintext-reconciliation",
            ),
        ).fetchall()
    finally:
        database.close()
    assert Fernet(key).decrypt(content.encode("ascii")).decode("utf-8") == plaintext
    assert projection == plaintext
    assert len(audit) == 1
    assert audit[0][0] == "LEGACY_PLAINTEXT_RECONCILIATION"
    assert audit[0][1] == "SUCCESS"
    assert json.loads(audit[0][2])["memory_id"] == memory_id
    assert plaintext not in audit[0][2]


def test_reconciliation_cli_refuses_apply_without_reviewed_fingerprint():
    from synapse_memory.cli.encryption_reconciliation_cli import main

    with pytest.raises(SystemExit) as error:
        main([
            "--backend", "sqlite",
            "--tenant-id", "tenant-a",
            "--manifest", "manifest.json",
            "--apply",
        ])
    assert error.value.code == 2
