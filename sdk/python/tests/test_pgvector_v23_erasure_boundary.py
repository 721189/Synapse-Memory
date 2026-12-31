"""PostgreSQL v23/v24 adversarial tests for the trace-erasure boundary."""

import os
import time
import unittest
import uuid

try:
    import psycopg2
except ImportError:  # pragma: no cover - exercised by minimal SQLite-only installs
    psycopg2 = None

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from synapse_memory.compliance.erasure_receipt import (
    ErasureReceiptSigner,
    verify_signed_receipt,
)
from synapse_memory.compliance.erasure_service import SubjectErasureService
from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring
from synapse_memory.core.auth import SecurityManager
from synapse_memory.core.encryption import FernetEncryptionProvider
from synapse_memory.core.encryption_reconciliation import (
    build_legacy_plaintext_audit_writer,
    reconcile_postgres_legacy_plaintext,
)
from synapse_memory.core.encryption_inventory import inventory_postgres_tenant
from synapse_memory.core.encryption_rotation import (
    EncryptionRotationError,
    rotate_postgres_tenant,
)
from synapse_memory.core.pgvector_db import PGVectorMemoryStore
from synapse_memory.core.run_trace_store import RunTraceStore
from synapse_memory.runtime import RunEventType, RunStatus


LIVE = bool(
    psycopg2
    and os.environ.get("SYNAPSE_APP_DATABASE_URL", "").startswith("postgres")
)


@unittest.skipUnless(LIVE, "requires the least-privilege PostgreSQL runtime DSN")
class TestPostgresTraceEvidenceScrubBoundary(unittest.TestCase):
    def setUp(self):
        self.store = PGVectorMemoryStore(
            connection_string=os.environ["SYNAPSE_APP_DATABASE_URL"],
            dimension=384,
            encryption_provider=FernetEncryptionProvider(Fernet.generate_key()),
            auto_init=True,
            fail_closed=True,
            apply_schema=False,
        )
        self.tenant_id = "v23_trace_" + uuid.uuid4().hex
        self.other_tenant = self.tenant_id + "_other"
        self.subject_id = "synthetic_subject_" + uuid.uuid4().hex
        self.other_subject_id = "synthetic_other_subject_" + uuid.uuid4().hex
        self.keyring = SubjectReferenceKeyring(
            {"v1": b"postgres-subject-reference-key-32"},
            "v1",
            tombstone_key=b"postgres-stable-tombstone-key-32b",
        )
        self.signer = ErasureReceiptSigner(
            "v23-test-key", Ed25519PrivateKey.generate()
        )
        self.service = SubjectErasureService(self.store, self.keyring, self.signer)
        self.traces = RunTraceStore(self.store, validate_retrieval_evidence=True)

        self.subject_ref = self.keyring.derive(self.tenant_id, self.subject_id)
        self.tombstone_ref = self.keyring.derive_tombstone_ref(
            self.tenant_id, self.subject_id
        )
        self.other_ref = self.keyring.derive(self.tenant_id, self.other_subject_id)
        self.other_tombstone = self.keyring.derive_tombstone_ref(
            self.tenant_id, self.other_subject_id
        )
        self.memory_id = "v23_target_" + uuid.uuid4().hex
        self.other_memory_id = "v23_unrelated_" + uuid.uuid4().hex
        self.run_id = "v23_run_" + uuid.uuid4().hex
        self.store.insert_memory(
            self._memory(
                self.memory_id, self.tenant_id, self.subject_ref, self.tombstone_ref
            )
        )
        self.store.insert_memory(
            self._memory(
                self.other_memory_id, self.tenant_id, self.other_ref, self.other_tombstone
            )
        )
        self.traces.create_run(self.tenant_id, self.run_id)
        self.traces.append_event(
            self.tenant_id,
            self.run_id,
            {
                "schema_version": 1,
                "event_id": "v23_started_" + uuid.uuid4().hex,
                "run_id": self.run_id,
                "event_type": RunEventType.RUN_STARTED.value,
                "timestamp": time.time(),
                "run_status": RunStatus.RUNNING.value,
            },
        )
        self.traces.append_event(
            self.tenant_id,
            self.run_id,
            {
                "schema_version": 1,
                "event_id": "v23_event_" + uuid.uuid4().hex,
                "run_id": self.run_id,
                "event_type": RunEventType.MEMORY_RETRIEVAL.value,
                "timestamp": time.time(),
                "run_status": RunStatus.RUNNING.value,
                "retrieval_id": "v23_retrieval_" + uuid.uuid4().hex,
                "memory_evidence": [
                    {"memory_id": self.memory_id, "rank": 1, "score_components": {}, "token_cost": 4, "packed": False}
                ],
            },
        )

    def _raw_insert_event(self, metadata, event_type=None):
        """Exercise the database trigger without going through RunTraceStore."""
        conn = self.store._get_connection()
        event_id = "v24_raw_" + uuid.uuid4().hex
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "INSERT INTO public.agent_run_events ("
                    "tenant_id, run_id, sequence_number, event_id, schema_version, "
                    "event_type, timestamp, run_status, metadata_json, recorded_at"
                    ") VALUES (%s, %s, 3, %s, 1, %s, %s, %s, %s, %s)",
                    (
                        self.tenant_id, self.run_id, event_id,
                        event_type or RunEventType.MEMORY_RETRIEVAL.value,
                        time.time(), RunStatus.RUNNING.value, metadata, time.time(),
                    ),
                )
            conn.commit()
            return event_id
        except Exception:
            conn.rollback()
            raise
        finally:
            self.store._return_connection(conn)

    def test_v24_runtime_raw_insert_accepts_valid_metadata(self):
        import json

        metadata = json.dumps({
            "retrieval_id": "v24-valid-" + uuid.uuid4().hex,
            "memory_evidence": [
                {"memory_id": self.memory_id, "rank": 1, "score_components": {}, "token_cost": 4, "packed": False}
            ],
        }, separators=(",", ":"))
        event_id = self._raw_insert_event(metadata)
        events = self.traces.list_events(self.tenant_id, self.run_id)
        self.assertTrue(any(event.get("event_id") == event_id for event in events))

    def test_v24_runtime_raw_insert_rejects_forged_or_unbounded_metadata(self):
        cross_tenant_memory_id = "v24_cross_tenant_" + uuid.uuid4().hex
        cross_tenant_ref = self.keyring.derive(self.other_tenant, self.subject_id)
        cross_tenant_tombstone = self.keyring.derive_tombstone_ref(
            self.other_tenant, self.subject_id
        )
        self.store.insert_memory(self._memory(
            cross_tenant_memory_id, self.other_tenant,
            cross_tenant_ref, cross_tenant_tombstone,
        ))
        invalid_cases = [
            (
                '{"retrieval_id":"bad-extra","memory_evidence":[],"arbitrary":"forged"}',
                RunEventType.MEMORY_RETRIEVAL.value,
            ),
            (
                '{"retrieval_id":"bad-subject","memory_evidence":['
                '{"memory_id":"' + self.memory_id + '","rank":1,"score_components":{},"token_cost":0,"packed":false,"subject_ref":"'
                + self.other_ref + '"}]}',
                RunEventType.MEMORY_RETRIEVAL.value,
            ),
            (
                '{"retrieval_id":"bad-memory","memory_evidence":['
                '{"memory_id":"' + self.tenant_id + '_missing","rank":1,"score_components":{},"token_cost":0,"packed":false}]}',
                RunEventType.MEMORY_RETRIEVAL.value,
            ),
            (
                '{"retrieval_id":"cross-tenant","memory_evidence":['
                '{"memory_id":"' + cross_tenant_memory_id + '","rank":1,"score_components":{},"token_cost":0,"packed":false}]}',
                RunEventType.MEMORY_RETRIEVAL.value,
            ),
            (
                '{"retrieval_id":"bad-rank","memory_evidence":['
                '{"memory_id":"' + self.memory_id + '","rank":0,"score_components":{},"token_cost":0,"packed":false}]}',
                RunEventType.MEMORY_RETRIEVAL.value,
            ),
            (
                '{"retrieval_id":"bad-evidence-key","memory_evidence":['
                '{"memory_id":"' + self.memory_id + '","rank":1,"score_components":{},"token_cost":0,"packed":false,"untrusted":"x"}]}',
                RunEventType.MEMORY_RETRIEVAL.value,
            ),
            (
                '{"retrieval_id":"bad-score-key","memory_evidence":['
                '{"memory_id":"' + self.memory_id
                + '","rank":1,"score_components":{"untrusted":0.9},"token_cost":0,"packed":false}]}',
                RunEventType.MEMORY_RETRIEVAL.value,
            ),
            (
                '{"retrieval_id":"non-finite-score","memory_evidence":['
                '{"memory_id":"' + self.memory_id
                + '","rank":1,"score_components":{"dense_score":1e400},"token_cost":0,"packed":false}]}',
                RunEventType.MEMORY_RETRIEVAL.value,
            ),
            (
                '{"retrieval_id":"bad-non-retrieval","memory_evidence":[]}',
                RunEventType.RUN_STARTED.value,
            ),
            (
                '{}',
                "run.unknown",
            ),
            (
                '{"retrieval_id":"duplicate","memory_evidence":[],'
                '"memory_evidence":[]}',
                RunEventType.MEMORY_RETRIEVAL.value,
            ),
            (
                '{"retrieval_id":"oversized","padding":"' + ("x" * 65537) + '"}',
                RunEventType.MEMORY_RETRIEVAL.value,
            ),
        ]
        for metadata, event_type in invalid_cases:
            with self.subTest(event_type=event_type, prefix=metadata[:48]):
                with self.assertRaises(psycopg2.Error) as rejected:
                    self._raw_insert_event(metadata, event_type)
                self.assertIn(rejected.exception.pgcode, {"22023", "42501"})

        events = self.traces.list_events(self.tenant_id, self.run_id)
        self.assertEqual(len(events), 2)

    def tearDown(self):
        pool = getattr(self.store, "_pool", None)
        if pool is not None:
            pool.closeall()

    def _memory(self, memory_id, tenant_id, subject_ref, tombstone_ref):
        now = time.time()
        return {
            "id": memory_id,
            "tenant_id": tenant_id,
            "subject_ref": subject_ref,
            "tombstone_ref": tombstone_ref,
            "content": "synthetic PostgreSQL v23 erasure fixture",
            "category": "fact",
            "confidence": 0.9,
            "created_at": now,
            "last_accessed_at": now,
            "access_count": 0,
            "token_cost": 4,
            "embedding": [0.1] * 384,
            "feedback_multiplier": 1.0,
        }

    def _invoke_scrubber(self, cur, tenant_id, subject_refs, memory_ids):
        cur.execute(
            "SELECT attempted_events, updated_events, evidence_removed, "
            "lineage_references_removed, remaining_hits "
            "FROM public.synapse_scrub_agent_run_evidence(%s, %s, %s)",
            (tenant_id, list(subject_refs), list(memory_ids)),
        )
        return cur.fetchone()

    def test_erasure_recovers_postgres_completed_receipt_after_lost_commit_ack_and_restart(self):
        original_open = self.service._open
        original_return = self.store._return_connection
        open_calls = {"count": 0}

        class CommitAcknowledgementLost:
            def __init__(self, connection):
                self._connection = connection

            def commit(self):
                self._connection.commit()
                raise RuntimeError("synthetic lost PostgreSQL COMMIT acknowledgement")

            def __getattr__(self, name):
                return getattr(self._connection, name)

        def open_with_ambiguous_commit(tenant_id):
            open_calls["count"] += 1
            connection, cursor = original_open(tenant_id)
            # Call 1 verifies stable tombstone-key continuity. Call 2 is the
            # destructive transaction whose server-side COMMIT will succeed,
            # while the client deliberately loses its acknowledgement.
            if open_calls["count"] == 2:
                return CommitAcknowledgementLost(connection), cursor
            return connection, cursor

        def return_unwrapped_connection(connection):
            if isinstance(connection, CommitAcknowledgementLost):
                return original_return(connection._connection)
            return original_return(connection)

        self.service._open = open_with_ambiguous_commit
        self.store._return_connection = return_unwrapped_connection
        try:
            first = self.service.erase_subject(self.tenant_id, self.subject_id)
            self.assertEqual(first["status"], "COMPLETED")
            self.assertEqual(
                verify_signed_receipt(
                    first["receipt"],
                    self.signer._private_key.public_key(),
                    expected_tenant_ref=self.keyring.derive_tenant_ref(self.tenant_id),
                ),
                first["receipt_hash"],
            )
            self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 1)

            # Simulate a worker restart and duplicate client request. The durable
            # tombstone must resolve to exactly the original signed receipt.
            restarted = SubjectErasureService(self.store, self.keyring, self.signer)
            replay = restarted.erase_subject(self.tenant_id, self.subject_id)
            self.assertEqual(replay["status"], "COMPLETED")
            self.assertEqual(replay["receipt_hash"], first["receipt_hash"])
            self.assertEqual(
                replay["receipt"]["payload"]["receipt_id"],
                first["receipt"]["payload"]["receipt_id"],
            )

            conn = self.store._get_connection()
            try:
                with conn.cursor() as cur:
                    self.store._set_tenant_context(cur, self.tenant_id)
                    cur.execute(
                        "SELECT receipt_id, payload_sha256 FROM public.erasure_receipts "
                        "WHERE tenant_id = %s AND receipt_id = %s",
                        (self.tenant_id, first["receipt"]["payload"]["receipt_id"]),
                    )
                    receipt_rows = cur.fetchall()
                    cur.execute(
                        "SELECT receipt_hash FROM public.subject_erasure_tombstones "
                        "WHERE tenant_id = %s AND tombstone_ref = %s",
                        (self.tenant_id, self.tombstone_ref),
                    )
                    tombstone = cur.fetchone()
                conn.rollback()
            finally:
                self.store._return_connection(conn)

            self.assertEqual(len(receipt_rows), 1)
            self.assertEqual(receipt_rows[0][1], first["receipt_hash"])
            self.assertIsNotNone(tombstone)
            self.assertEqual(tombstone[0], first["receipt_hash"])
        finally:
            self.store._return_connection = original_return
            self.service._open = original_open

    def test_postgres_completed_erasure_retry_survives_subject_key_retirement(self):
        first = self.service.erase_subject(self.tenant_id, self.subject_id)
        self.assertEqual(first["status"], "COMPLETED")

        # Remove the other v1-attributed fixture record too. Retiring v1 is
        # allowed only after no in-scope memory or trace evidence needs it.
        other = self.service.erase_subject(self.tenant_id, self.other_subject_id)
        self.assertEqual(other["status"], "COMPLETED")
        self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 0)

        rotated_keyring = SubjectReferenceKeyring(
            {"v2": b"rotated-postgres-subject-reference-key-32"},
            "v2",
            tombstone_key=b"postgres-stable-tombstone-key-32b",
        )
        rotated_service = SubjectErasureService(
            self.store, rotated_keyring, self.signer
        )
        replay = rotated_service.erase_subject(self.tenant_id, self.subject_id)

        self.assertEqual(replay["status"], "COMPLETED")
        self.assertEqual(replay["receipt_hash"], first["receipt_hash"])
        self.assertEqual(
            replay["receipt"]["payload"]["receipt_id"],
            first["receipt"]["payload"]["receipt_id"],
        )
        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "SELECT COUNT(*) FROM public.erasure_receipts "
                    "WHERE tenant_id = %s AND payload_sha256 = %s",
                    (self.tenant_id, first["receipt_hash"]),
                )
                self.assertEqual(cur.fetchone()[0], 1)
            conn.rollback()
        finally:
            self.store._return_connection(conn)

    def test_postgres_runtime_rotation_is_tenant_scoped_and_idempotent(self):
        from synapse_memory.core.encryption_rotation import rotate_postgres_tenant

        legacy_provider = self.store.encryption_provider
        new_key = Fernet.generate_key()
        external_tenant = "v23_rotation_other_" + uuid.uuid4().hex
        external_subject = "synthetic_rotation_subject_" + uuid.uuid4().hex
        external_subject_ref = self.keyring.derive(
            external_tenant, external_subject
        )
        external_tombstone_ref = self.keyring.derive_tombstone_ref(
            external_tenant, external_subject
        )
        external_memory_id = "v23_rotation_other_" + uuid.uuid4().hex
        self.store.insert_memory(
            self._memory(
                external_memory_id,
                external_tenant,
                external_subject_ref,
                external_tombstone_ref,
            )
        )

        def raw_content(tenant_id, memory_id):
            conn = self.store._get_connection()
            try:
                with conn.cursor() as cur:
                    self.store._set_tenant_context(cur, tenant_id)
                    cur.execute(
                        "SELECT content FROM public.memories "
                        "WHERE tenant_id = %s AND id = %s",
                        (tenant_id, memory_id),
                    )
                    row = cur.fetchone()
                conn.rollback()
                self.assertIsNotNone(row)
                return row[0]
            finally:
                self.store._return_connection(conn)

        target_before = raw_content(self.tenant_id, self.memory_id)
        external_before = raw_content(external_tenant, external_memory_id)
        self.store.encryption_provider = FernetEncryptionProvider(
            keys=[new_key, legacy_provider.key]
        )

        preview = rotate_postgres_tenant(
            self.store,
            tenant_id=self.tenant_id,
            batch_size=1,
            dry_run=True,
        )
        self.assertTrue(preview.dry_run)
        self.assertEqual(preview.scanned_records, 2)
        self.assertEqual(preview.reencrypted_fields, 2)
        self.assertEqual(raw_content(self.tenant_id, self.memory_id), target_before)

        applied = rotate_postgres_tenant(
            self.store,
            tenant_id=self.tenant_id,
            batch_size=1,
            dry_run=False,
        )
        self.assertFalse(applied.dry_run)
        self.assertEqual(applied.scanned_records, 2)
        self.assertEqual(applied.reencrypted_fields, 2)

        target_after = raw_content(self.tenant_id, self.memory_id)
        external_after = raw_content(external_tenant, external_memory_id)
        self.assertNotEqual(target_after, target_before)
        self.assertEqual(external_after, external_before)
        self.assertEqual(
            Fernet(new_key).decrypt(target_after.encode("ascii")).decode("utf-8"),
            "synthetic PostgreSQL v23 erasure fixture",
        )
        with self.assertRaises(InvalidToken):
            Fernet(legacy_provider.key).decrypt(target_after.encode("ascii"))

        replay = rotate_postgres_tenant(
            self.store,
            tenant_id=self.tenant_id,
            batch_size=10,
            dry_run=False,
        )
        self.assertEqual(replay.reencrypted_fields, 0)
        self.assertEqual(replay.already_active_fields, 2)
        self.assertEqual(
            self.store.get_memory_by_id(
                self.memory_id, tenant_id=self.tenant_id
            )["content"],
            "synthetic PostgreSQL v23 erasure fixture",
        )

    def test_postgres_completed_erasure_retry_survives_signing_key_rotation(self):
        first = self.service.erase_subject(self.tenant_id, self.subject_id)
        self.assertEqual(first["status"], "COMPLETED")
        old_public_key = self.signer.public_key_bytes()

        rotated_signer = ErasureReceiptSigner(
            "v24-rotated-key",
            Ed25519PrivateKey.generate(),
            verification_keys={
                "v23-test-key": Ed25519PublicKey.from_public_bytes(old_public_key)
            },
        )
        restarted = SubjectErasureService(self.store, self.keyring, rotated_signer)
        replay = restarted.erase_subject(self.tenant_id, self.subject_id)

        self.assertEqual(replay["status"], "COMPLETED")
        self.assertEqual(replay["receipt_hash"], first["receipt_hash"])
        self.assertEqual(replay["receipt"]["signing_key_id"], "v23-test-key")
        self.assertEqual(
            verify_signed_receipt(
                replay["receipt"],
                Ed25519PublicKey.from_public_bytes(old_public_key),
                expected_tenant_ref=self.keyring.derive_tenant_ref(self.tenant_id),
            ),
            first["receipt_hash"],
        )

        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "SELECT COUNT(*) FROM public.erasure_receipts "
                    "WHERE tenant_id = %s",
                    (self.tenant_id,),
                )
                self.assertEqual(cur.fetchone()[0], 1)
            conn.rollback()
        finally:
            self.store._return_connection(conn)

    def test_runtime_update_is_denied_but_signed_subject_erasure_succeeds(self):
        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "SELECT pg_catalog.has_table_privilege(current_user, "
                    "'public.agent_run_events', 'UPDATE')"
                )
                self.assertFalse(cur.fetchone()[0])
                with self.assertRaises(psycopg2.Error) as denied:
                    cur.execute(
                        "UPDATE public.agent_run_events SET metadata_json = '{}' "
                        "WHERE tenant_id = %s AND run_id = %s",
                        (self.tenant_id, self.run_id),
                    )
                self.assertEqual(denied.exception.pgcode, "42501")
            conn.rollback()
        finally:
            self.store._return_connection(conn)

        result = self.service.erase_subject(self.tenant_id, self.subject_id)
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(
            result["receipt"]["payload"]["targets"][1]["evidence_removed"], 1
        )
        self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 1)
        self.assertIsNotNone(
            self.store.get_memory_by_id(self.other_memory_id, tenant_id=self.tenant_id)
        )
        events = self.traces.list_events(self.tenant_id, self.run_id)
        retrieval_event = next(
            event for event in events
            if event["event_type"] == RunEventType.MEMORY_RETRIEVAL.value
        )
        self.assertEqual(retrieval_event.get("memory_evidence"), [])

    def test_scrubber_rejects_forgery_wrong_tenant_and_unbound_memory_ids(self):
        conn = self.store._get_connection()
        try:
            # An unsigned/fabricated capability must not authorize an edit.
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "SELECT set_config('app.subject_erasure_tenant', %s, true), "
                    "set_config('app.subject_erasure_subject_refs', %s, true), "
                    "set_config('app.subject_erasure_signature', %s, true)",
                    (self.tenant_id, self.subject_ref, "0" * 64),
                )
                with self.assertRaises(psycopg2.Error) as forged:
                    self._invoke_scrubber(
                        cur, self.tenant_id, [self.subject_ref], [self.memory_id]
                    )
                self.assertEqual(forged.exception.pgcode, "42501")
            conn.rollback()

            # A correctly signed capability cannot be replayed against another tenant.
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                self.store._set_subject_erasure_delete_context(
                    cur, self.tenant_id, (self.subject_ref,)
                )
                with self.assertRaises(psycopg2.Error) as wrong_tenant:
                    self._invoke_scrubber(
                        cur, self.other_tenant, [self.subject_ref], [self.memory_id]
                    )
                self.assertEqual(wrong_tenant.exception.pgcode, "42501")
            conn.rollback()

            # A valid subject capability cannot expand the memory inventory to
            # include another subject's live memory in the same tenant.
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                self.store._set_subject_erasure_delete_context(
                    cur, self.tenant_id, (self.subject_ref,)
                )
                with self.assertRaises(psycopg2.Error) as unbound_id:
                    self._invoke_scrubber(
                        cur,
                        self.tenant_id,
                        [self.subject_ref],
                        sorted([self.memory_id, self.other_memory_id]),
                    )
                self.assertEqual(unbound_id.exception.pgcode, "42501")
            conn.rollback()
        finally:
            conn.rollback()
            self.store._return_connection(conn)

        # Failed calls must be side-effect free.
        self.assertIsNotNone(
            self.store.get_memory_by_id(self.memory_id, tenant_id=self.tenant_id)
        )
        events = self.traces.list_events(self.tenant_id, self.run_id)
        retrieval_event = next(
            event for event in events
            if event["event_type"] == RunEventType.MEMORY_RETRIEVAL.value
        )
        self.assertEqual(
            retrieval_event["memory_evidence"][0]["memory_id"],
            self.memory_id,
        )

    def test_v24_trigger_rejects_duplicate_raw_json_keys_before_jsonb_normalization(self):
        raw_metadata = (
            '{"retrieval_id":"duplicate-key-probe","memory_evidence":['
            '{"memory_id":"' + self.memory_id
            + '","subject_ref":"' + self.subject_ref
            + '"}],"memory_evidence":[]}'
        )
        with self.assertRaises(psycopg2.Error) as rejected:
            self._raw_insert_event(raw_metadata)
        self.assertEqual(rejected.exception.pgcode, "22023")
        self.assertEqual(len(self.traces.list_events(self.tenant_id, self.run_id)), 2)
        self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 2)

    def test_v24_trigger_rejects_oversized_raw_trace_metadata(self):
        raw_metadata = (
            '{"retrieval_id":"oversized-probe","padding":"'
            + ("x" * 65537)
            + '"}'
        )
        with self.assertRaises(psycopg2.Error) as rejected:
            self._raw_insert_event(raw_metadata)
        self.assertEqual(rejected.exception.pgcode, "22023")
        self.assertEqual(len(self.traces.list_events(self.tenant_id, self.run_id)), 2)
        self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 2)

    def test_scrubber_is_idempotent_within_one_erasure_transaction(self):
        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                self.store._set_subject_erasure_delete_context(
                    cur, self.tenant_id, (self.subject_ref,)
                )
                first = self._invoke_scrubber(
                    cur, self.tenant_id, [self.subject_ref], [self.memory_id]
                )
                second = self._invoke_scrubber(
                    cur, self.tenant_id, [self.subject_ref], [self.memory_id]
                )
                self.assertEqual(first[2], 1)
                self.assertEqual(first[4], 0)
                self.assertEqual(second[1], 0)
                self.assertEqual(second[2], 0)
                self.assertEqual(second[4], 0)
            # The surrounding erasure transaction owns commit/rollback.
            conn.rollback()
        finally:
            self.store._return_connection(conn)

        # Rollback of the direct probe restored the original evidence.
        events = self.traces.list_events(self.tenant_id, self.run_id)
        retrieval_event = next(
            event for event in events
            if event["event_type"] == RunEventType.MEMORY_RETRIEVAL.value
        )
        self.assertEqual(retrieval_event["memory_evidence"][0]["memory_id"], self.memory_id)

@unittest.skipUnless(LIVE, "requires the least-privilege PostgreSQL runtime DSN")
class TestPostgresContentEncryptionRotation(unittest.TestCase):
    """Exercise real PostgreSQL rotation with disposable synthetic records."""

    def setUp(self):
        self.old_key = Fernet.generate_key()
        self.new_key = Fernet.generate_key()
        self.tenant_id = "rotation_pg_" + uuid.uuid4().hex
        self.memory_ids = ["rotation_pg_" + uuid.uuid4().hex for _ in range(3)]
        self.store = PGVectorMemoryStore(
            connection_string=os.environ["SYNAPSE_APP_DATABASE_URL"],
            dimension=384,
            encryption_provider=FernetEncryptionProvider(key=self.old_key),
            auto_init=True,
            fail_closed=True,
            apply_schema=False,
        )
        self.expected = {}
        for index, memory_id in enumerate(self.memory_ids):
            content = f"synthetic PostgreSQL rotation record {index}"
            self.expected[memory_id] = content
            self.store.insert_memory({
                "id": memory_id,
                "tenant_id": self.tenant_id,
                "content": content,
                "category": "rotation-drill",
                "confidence": 1.0,
                "created_at": 100.0 + index,
                "last_accessed_at": 100.0 + index,
                "access_count": 0,
                "token_cost": 4,
                "embedding": [0.1] * 384,
                "feedback_multiplier": 1.0,
            })

    def tearDown(self):
        try:
            for memory_id in self.memory_ids:
                self.store.delete_memory(memory_id, tenant_id=self.tenant_id)
        finally:
            pool = getattr(self.store, "_pool", None)
            if pool is not None:
                pool.closeall()

    def _raw_content_by_id(self):
        connection = self.store._get_connection()
        try:
            with connection.cursor() as cursor:
                self.store._set_tenant_context(cursor, self.tenant_id)
                cursor.execute(
                    "SELECT id, content FROM public.memories "
                    "WHERE tenant_id = %s AND id = ANY(%s) "
                    'ORDER BY id COLLATE "C"',
                    (self.tenant_id, self.memory_ids),
                )
                return dict(cursor.fetchall())
        finally:
            self.store._return_connection(connection)

    def test_interrupted_rotation_resumes_and_new_key_alone_reads_all_rows(self):
        provider = FernetEncryptionProvider(keys=[self.new_key, self.old_key])
        self.store.encryption_provider = provider
        original_reencrypt = provider.reencrypt
        calls = {"count": 0}

        def interrupt_second_batch(ciphertext):
            calls["count"] += 1
            if calls["count"] == 2:
                raise RuntimeError("synthetic PostgreSQL rotation interruption")
            return original_reencrypt(ciphertext)

        provider.reencrypt = interrupt_second_batch
        try:
            with self.assertRaises(EncryptionRotationError):
                rotate_postgres_tenant(
                    self.store,
                    tenant_id=self.tenant_id,
                    batch_size=1,
                    dry_run=False,
                )
        finally:
            provider.reencrypt = original_reencrypt

        partially_rotated = self._raw_content_by_id()
        ordered_ids = sorted(self.memory_ids)
        self.assertEqual(len(partially_rotated), 3)
        first_ciphertext = partially_rotated[ordered_ids[0]]
        second_ciphertext = partially_rotated[ordered_ids[1]]
        self.assertEqual(
            Fernet(self.new_key).decrypt(first_ciphertext.encode()).decode(),
            self.expected[ordered_ids[0]],
        )
        self.assertEqual(
            Fernet(self.old_key).decrypt(second_ciphertext.encode()).decode(),
            self.expected[ordered_ids[1]],
        )
        with self.assertRaises(InvalidToken):
            Fernet(self.new_key).decrypt(second_ciphertext.encode())

        resumed = rotate_postgres_tenant(
            self.store,
            tenant_id=self.tenant_id,
            batch_size=1,
            dry_run=False,
        )
        self.assertEqual(resumed.scanned_records, 3)
        self.assertEqual(resumed.reencrypted_fields, 2)
        self.assertEqual(resumed.already_active_fields, 1)

        self.store.encryption_provider = FernetEncryptionProvider(key=self.new_key)
        verification = rotate_postgres_tenant(
            self.store,
            tenant_id=self.tenant_id,
            batch_size=1,
            dry_run=True,
        )
        self.assertEqual(verification.reencrypted_fields, 0)
        self.assertEqual(verification.already_active_fields, 3)
        for memory_id, expected_content in self.expected.items():
            record = self.store.get_memory_by_id(
                memory_id, tenant_id=self.tenant_id
            )
            self.assertIsNotNone(record)
            self.assertEqual(record["content"], expected_content)

@unittest.skipUnless(LIVE, "requires the least-privilege PostgreSQL runtime DSN")
class TestPostgresEncryptionInventory(unittest.TestCase):
    def setUp(self):
        self.old_key = Fernet.generate_key()
        self.active_key = Fernet.generate_key()
        self.store = PGVectorMemoryStore(
            connection_string=os.environ["SYNAPSE_APP_DATABASE_URL"],
            dimension=384,
            encryption_provider=FernetEncryptionProvider(self.old_key),
            auto_init=True,
            fail_closed=True,
            apply_schema=False,
        )
        self.tenant_id = "enc_inventory_" + uuid.uuid4().hex
        self.memory_id = "enc_inventory_memory_" + uuid.uuid4().hex
        self.second_memory_id = "enc_inventory_memory_" + uuid.uuid4().hex
        now = time.time()
        for memory_id, content in (
            (self.memory_id, "synthetic inventory fixture one"),
            (self.second_memory_id, "synthetic inventory fixture two"),
        ):
            self.store.insert_memory({
                "id": memory_id,
                "tenant_id": self.tenant_id,
                "content": content,
                "category": "fact",
                "confidence": 0.9,
                "created_at": now,
                "last_accessed_at": now,
                "access_count": 0,
                "token_cost": 4,
                "embedding": [0.1] * 384,
                "feedback_multiplier": 1.0,
            })
        self.store.encryption_provider = FernetEncryptionProvider(
            keys=[self.active_key, self.old_key]
        )

    def tearDown(self):
        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "DELETE FROM public.memories WHERE tenant_id = %s",
                    (self.tenant_id,),
                )
            conn.commit()
        finally:
            self.store._return_connection(conn)
            pool = getattr(self.store, "_pool", None)
            if pool is not None:
                pool.closeall()

    def test_inventory_reports_fallback_ciphertext_and_plaintext_projection(self):
        report = inventory_postgres_tenant(
            self.store, tenant_id=self.tenant_id, batch_size=1
        )
        # A page size of one forces multiple keyset pages through the same
        # repeatable-read, read-only transaction.
        self.assertEqual(report.scanned_records, 2)
        self.assertEqual(report.encrypted_fields["active_key"], 0)
        self.assertEqual(report.encrypted_fields["fallback_key"], 2)
        self.assertEqual(report.encrypted_fields["unreadable_or_ambiguous"], 0)
        self.assertEqual(report.plaintext_projection_records, 2)
        self.assertEqual(report.projection_matches_content, 0)
        self.assertEqual(report.projection_differs_from_content, 2)



@unittest.skipUnless(LIVE, "requires the least-privilege PostgreSQL runtime DSN")
class TestPostgresLegacyPlaintextReconciliation(unittest.TestCase):
    """Exercise reconciliation and its audit row in one real PostgreSQL transaction."""

    def setUp(self):
        self.key = Fernet.generate_key()
        self.provider = FernetEncryptionProvider(key=self.key)
        self.tenant_id = "legacy_reconcile_pg_" + uuid.uuid4().hex
        self.memory_id = "legacy_reconcile_pg_memory_" + uuid.uuid4().hex
        self.plaintext = "synthetic reviewed legacy plaintext fixture"
        self.store = PGVectorMemoryStore(
            connection_string=os.environ["SYNAPSE_APP_DATABASE_URL"],
            dimension=384,
            encryption_provider=self.provider,
            auto_init=True,
            fail_closed=True,
            apply_schema=False,
        )
        self.audit_manager = SecurityManager(
            connection_string=os.environ["SYNAPSE_APP_DATABASE_URL"],
            fail_closed=True,
            validate_schema_only=True,
        )
        self.store.insert_memory({
            "id": self.memory_id,
            "tenant_id": self.tenant_id,
            "content": self.plaintext,
            "category": "legacy-reconciliation-test",
            "confidence": 1.0,
            "created_at": time.time(),
            "last_accessed_at": time.time(),
            "access_count": 0,
            "token_cost": 4,
            "embedding": [0.1] * 384,
            "feedback_multiplier": 1.0,
        })
        connection = self.store._get_connection()
        try:
            with connection.cursor() as cursor:
                self.store._set_tenant_context(cursor, self.tenant_id)
                cursor.execute(
                    "UPDATE public.memories SET content = %s "
                    "WHERE tenant_id = %s AND id = %s",
                    (self.plaintext, self.tenant_id, self.memory_id),
                )
                self.assertEqual(cursor.rowcount, 1)
            connection.commit()
        finally:
            self.store._return_connection(connection)

    def tearDown(self):
        try:
            self.store.delete_memory(self.memory_id, tenant_id=self.tenant_id)
        finally:
            if getattr(self.audit_manager, "_pool", None) is not None:
                self.audit_manager._pool.closeall()
            if getattr(self.store, "_pool", None) is not None:
                self.store._pool.closeall()

    def test_live_postgres_reconciliation_writes_audit_atomically(self):
        import hashlib

        writer = build_legacy_plaintext_audit_writer(self.audit_manager)
        manifest = [{
            "id": self.memory_id,
            "expected_content_sha256": hashlib.sha256(
                self.plaintext.encode("utf-8")
            ).hexdigest(),
            "evidence_ref": "synthetic-review-" + uuid.uuid4().hex,
        }]

        preview = reconcile_postgres_legacy_plaintext(
            self.store,
            tenant_id=self.tenant_id,
            manifest=manifest,
            dry_run=True,
        )
        self.assertEqual(preview.eligible, 1)
        self.assertEqual(preview.encrypted, 0)

        applied = reconcile_postgres_legacy_plaintext(
            self.store,
            tenant_id=self.tenant_id,
            manifest=manifest,
            dry_run=False,
            audit_writer=writer,
            expected_active_key_fingerprint=preview.active_key_fingerprint,
        )
        self.assertEqual(applied.encrypted, 1)

        record = self.store.get_memory_by_id(
            self.memory_id, tenant_id=self.tenant_id
        )
        self.assertIsNotNone(record)
        self.assertEqual(record["content"], self.plaintext)

        connection = self.store._get_connection()
        try:
            with connection.cursor() as cursor:
                self.audit_manager._set_auth_context(cursor, self.tenant_id)
                cursor.execute(
                    "SELECT action, outcome, metadata_json "
                    "FROM public.auth_audit_logs "
                    "WHERE tenant_id = %s AND route = %s",
                    (
                        self.tenant_id,
                        "/internal/encryption/legacy-plaintext-reconciliation",
                    ),
                )
                rows = cursor.fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], "LEGACY_PLAINTEXT_RECONCILIATION")
            self.assertEqual(rows[0][1], "LEGACY_PLAINTEXT_RECONCILIATION:SUCCESS")
            import json
            metadata = json.loads(rows[0][2])
            self.assertEqual(metadata["memory_id"], self.memory_id)
            self.assertEqual(metadata["evidence_ref"], manifest[0]["evidence_ref"])
            self.assertEqual(
                metadata["active_key_fingerprint"],
                self.provider.active_key_fingerprint,
            )
            self.assertNotIn(self.plaintext, rows[0][2])
        finally:
            self.store._return_connection(connection)
