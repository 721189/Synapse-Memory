"""Safety tests for manifest-gated legacy plaintext reconciliation."""

import hashlib
import sqlite3

import pytest
from cryptography.fernet import Fernet

from synapse_memory.core.auth import SecurityManager
from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.encryption_reconciliation import (
    LegacyPlaintextReconciliationError,
    build_legacy_plaintext_audit_writer,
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
        assert preview.eligible == 1
        assert preview.encrypted == 0
        assert _raw_content(str(path), "legacy-a") == before

        with pytest.raises(ValueError, match="active key fingerprint"):
            reconcile_sqlite_legacy_plaintext(
                store, tenant_id="tenant-a", manifest=manifest, dry_run=False,
                audit_writer=_audit_writer,
            )
        with pytest.raises(ValueError, match="active key fingerprint"):
            reconcile_sqlite_legacy_plaintext(
                store, tenant_id="tenant-a", manifest=manifest, dry_run=False,
                audit_writer=_audit_writer,
                expected_active_key_fingerprint="0" * 64,
            )
        assert _raw_content(str(path), "legacy-a") == before

        applied = reconcile_sqlite_legacy_plaintext(
            store, tenant_id="tenant-a", manifest=manifest, batch_size=1,
            dry_run=False, audit_writer=_audit_writer,
            expected_active_key_fingerprint=provider.active_key_fingerprint,
        )
        assert applied.dry_run is False
        assert applied.eligible == 1
        assert applied.encrypted == 1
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
        store.insert_memory({
            "id": "legacy-b", "tenant_id": "tenant-a", "content": "synthetic B",
            "category": "private", "confidence": 1.0, "created_at": 100.0,
            "token_cost": 1, "embedding": [0.1, 0.2, 0.3],
        })
        conn.execute(
            "UPDATE memories SET content = ?, content_plain = ? WHERE id = ?",
            ("changed after review", "synthetic B", "legacy-b"),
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
                batch_size=2, dry_run=False, audit_writer=_audit_writer,
                expected_active_key_fingerprint=store.encryption_provider.active_key_fingerprint,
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
                dry_run=False, audit_writer=_audit_writer,
                expected_active_key_fingerprint=store.encryption_provider.active_key_fingerprint,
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


def test_sqlite_reconciliation_rolls_back_when_durable_audit_write_fails(tmp_path):
    path = tmp_path / "legacy-audit-failure.db"
    key = Fernet.generate_key()
    plaintext = "synthetic audit failure fixture"
    store, _ = _store_with_plaintext(
        path, key, "legacy-a", "tenant-a", plaintext
    )
    before = _raw_content(str(path), "legacy-a")

    def fail_audit(_connection, _event):
        raise RuntimeError("synthetic audit sink failure")

    try:
        with pytest.raises(LegacyPlaintextReconciliationError, match="batch rolled back"):
            reconcile_sqlite_legacy_plaintext(
                store, tenant_id="tenant-a", manifest=_manifest("legacy-a", plaintext),
                dry_run=False, audit_writer=fail_audit,
                expected_active_key_fingerprint=store.encryption_provider.active_key_fingerprint,
            )
        assert _raw_content(str(path), "legacy-a") == before
        audit = sqlite3.connect(path)
        try:
            assert audit.execute(
                "SELECT COUNT(*) FROM reconciliation_audit"
            ).fetchone()[0] == 0
        finally:
            audit.close()
    finally:
        store.close()


class _FakePostgresCursor:
    def __init__(self, plaintext):
        self.plaintext = plaintext
        self.rowcount = -1
        self.queries = []
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, params=None):
        self.queries.append((query, params))
        if query.startswith("SELECT content"):
            self._row = (self.plaintext,)
        elif query.startswith("UPDATE public.memories"):
            self.rowcount = 1

    def fetchone(self):
        row, self._row = self._row, None
        return row


class _FakePostgresConnection:
    def __init__(self, plaintext):
        self.fake_cursor = _FakePostgresCursor(plaintext)
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return self.fake_cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


class _FakePostgresStore:
    def __init__(self, provider, plaintext):
        self.encryption_provider = provider
        self._connected = True
        self.runtime_role = "synapse_app"
        self.admin_role = "synapse_admin"
        self.connection = _FakePostgresConnection(plaintext)
        self.returned = 0

    def _get_connection(self):
        return self.connection

    def _set_tenant_context(self, _cursor, _tenant_id):
        return None

    def _return_connection(self, _connection):
        self.returned += 1


def test_postgres_reconciliation_requires_tenant_scope_and_audits_in_transaction(monkeypatch):
    from synapse_memory.core import encryption_reconciliation as reconciliation

    monkeypatch.setattr(
        reconciliation, "_assert_postgres_runtime_role", lambda _cur, _store: None
    )
    plaintext = "synthetic PostgreSQL legacy plaintext"
    provider = FernetEncryptionProvider(key=Fernet.generate_key())
    store = _FakePostgresStore(provider, plaintext)
    audit_events = []

    def audit_writer(cursor, event):
        assert cursor is store.connection.fake_cursor
        audit_events.append(dict(event))

    report = reconciliation.reconcile_postgres_legacy_plaintext(
        store,
        tenant_id="tenant-a",
        manifest=_manifest("legacy-pg-a", plaintext, "review-pg-001"),
        batch_size=1,
        dry_run=False,
        audit_writer=audit_writer,
        expected_active_key_fingerprint=provider.active_key_fingerprint,
    )

    assert report.backend == "postgres"
    assert report.eligible == 1
    assert report.encrypted == 1
    assert store.connection.commits == 1
    assert store.connection.rollbacks == 0
    assert store.returned == 1
    assert audit_events == [{
        "operation": "legacy_plaintext_encrypted",
        "tenant_id": "tenant-a",
        "memory_id": "legacy-pg-a",
        "evidence_ref": "review-pg-001",
        "active_key_fingerprint": provider.active_key_fingerprint,
    }]
    assert any("FOR UPDATE" in query for query, _params in store.connection.fake_cursor.queries)


def test_postgres_reconciliation_rolls_back_when_audit_writer_fails(monkeypatch):
    from synapse_memory.core import encryption_reconciliation as reconciliation

    monkeypatch.setattr(
        reconciliation, "_assert_postgres_runtime_role", lambda _cur, _store: None
    )
    plaintext = "synthetic PostgreSQL audit rollback"
    store = _FakePostgresStore(
        FernetEncryptionProvider(key=Fernet.generate_key()), plaintext
    )

    def fail_audit(_cursor, _event):
        raise RuntimeError("synthetic audit failure")

    with pytest.raises(LegacyPlaintextReconciliationError, match="batch rolled back"):
        reconciliation.reconcile_postgres_legacy_plaintext(
            store,
            tenant_id="tenant-a",
            manifest=_manifest("legacy-pg-b", plaintext, "review-pg-002"),
            dry_run=False,
            audit_writer=fail_audit,
            expected_active_key_fingerprint=store.encryption_provider.active_key_fingerprint,
        )
    assert store.connection.commits == 0
    assert store.connection.rollbacks == 1
    assert store.returned == 1




def test_reconciliation_audit_adapter_uses_transaction_managed_security_audit():
    class FakeSecurityManager:
        fail_closed = True

        def __init__(self):
            self.calls = []

        def _log_audit(self, *args, **kwargs):
            self.calls.append((args, kwargs))

    class FakeCursor:
        def __init__(self, connection):
            self.connection = connection

    manager = FakeSecurityManager()
    writer = build_legacy_plaintext_audit_writer(manager)
    connection = object()
    event = {
        "operation": "legacy_plaintext_encrypted",
        "tenant_id": "tenant-a",
        "memory_id": "memory-pseudonymous-1",
        "evidence_ref": "review-2026-001",
        "active_key_fingerprint": "a" * 64,
    }

    writer(FakeCursor(connection), event)

    assert len(manager.calls) == 1
    args, kwargs = manager.calls[0]
    assert args == (
        None,
        "tenant-a",
        "/internal/encryption/legacy-plaintext-reconciliation",
        "LEGACY_PLAINTEXT_RECONCILIATION",
        "SUCCESS",
        None,
    )
    assert kwargs["connection"] is connection
    assert kwargs["transaction_managed"] is True
    metadata = __import__("json").loads(kwargs["metadata_json"])
    assert metadata == {
        "memory_id": "memory-pseudonymous-1",
        "evidence_ref": "review-2026-001",
        "active_key_fingerprint": "a" * 64,
    }


def test_reconciliation_audit_adapter_requires_fail_closed_manager():
    class NonStrictManager:
        fail_closed = False

        def _log_audit(self, *_args, **_kwargs):
            raise AssertionError("must not be called")

    with pytest.raises(ValueError, match="fail-closed SecurityManager"):
        build_legacy_plaintext_audit_writer(NonStrictManager())



def test_sqlite_reconciliation_writes_through_security_manager_audit(tmp_path):
    path = tmp_path / "legacy-with-auth-audit.db"
    key = Fernet.generate_key()
    plaintext = "synthetic SQLite legacy plaintext for audit integration"
    store, provider = _store_with_plaintext(
        path, key, "legacy-audit-adapter", "tenant-a", plaintext
    )
    manager = SecurityManager(db_path=str(path), fail_closed=True)
    try:
        writer = build_legacy_plaintext_audit_writer(manager)
        manifest = _manifest("legacy-audit-adapter", plaintext)
        preview = reconcile_sqlite_legacy_plaintext(
            store, tenant_id="tenant-a", manifest=manifest, dry_run=True
        )
        applied = reconcile_sqlite_legacy_plaintext(
            store,
            tenant_id="tenant-a",
            manifest=manifest,
            dry_run=False,
            audit_writer=writer,
            expected_active_key_fingerprint=preview.active_key_fingerprint,
        )
        assert applied.encrypted == 1
        assert provider.decrypt(_raw_content(str(path), "legacy-audit-adapter")[0]) == plaintext

        database = sqlite3.connect(path)
        try:
            rows = database.execute(
                "SELECT action, outcome, metadata_json FROM auth_audit_logs "
                "WHERE tenant_id = ? AND route = ?",
                (
                    "tenant-a",
                    "/internal/encryption/legacy-plaintext-reconciliation",
                ),
            ).fetchall()
        finally:
            database.close()
        assert len(rows) == 1
        assert rows[0][0] == "LEGACY_PLAINTEXT_RECONCILIATION"
        assert rows[0][1] == "SUCCESS"
        metadata = __import__("json").loads(rows[0][2])
        assert metadata["memory_id"] == "legacy-audit-adapter"
        assert metadata["evidence_ref"] == "review-2026-001"
        assert metadata["active_key_fingerprint"] == provider.active_key_fingerprint
        assert plaintext not in rows[0][2]
    finally:
        store.close()
