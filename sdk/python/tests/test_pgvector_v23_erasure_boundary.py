"""PostgreSQL v23 adversarial tests for the trace-evidence erasure boundary."""

import os
import time
import unittest
import uuid

try:
    import psycopg2
except ImportError:  # pragma: no cover - exercised by minimal SQLite-only installs
    psycopg2 = None

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from synapse_memory.compliance.erasure_receipt import ErasureReceiptSigner
from synapse_memory.compliance.erasure_service import SubjectErasureService
from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring
from synapse_memory.core.encryption import FernetEncryptionProvider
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
                    {"memory_id": self.memory_id, "rank": 1, "token_cost": 4}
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
                {"memory_id": self.memory_id, "rank": 1, "token_cost": 4}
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
                '{"memory_id":"' + self.memory_id + '","rank":1,"subject_ref":"'
                + self.other_ref + '"}]}',
                RunEventType.MEMORY_RETRIEVAL.value,
            ),
            (
                '{"retrieval_id":"bad-memory","memory_evidence":['
                '{"memory_id":"' + self.tenant_id + '_missing","rank":1}]}',
                RunEventType.MEMORY_RETRIEVAL.value,
            ),
            (
                '{"retrieval_id":"cross-tenant","memory_evidence":['
                '{"memory_id":"' + cross_tenant_memory_id + '","rank":1}]}',
                RunEventType.MEMORY_RETRIEVAL.value,
            ),
            (
                '{"retrieval_id":"bad-rank","memory_evidence":['
                '{"memory_id":"' + self.memory_id + '","rank":0}]}',
                RunEventType.MEMORY_RETRIEVAL.value,
            ),
            (
                '{"retrieval_id":"bad-non-retrieval","memory_evidence":[]}',
                RunEventType.RUN_STARTED.value,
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

    def test_scrubber_rejects_duplicate_raw_json_keys_before_jsonb_normalization(self):
        duplicate_event_id = "v23_duplicate_keys_" + uuid.uuid4().hex
        raw_metadata = (
            '{"retrieval_id":"duplicate-key-probe","memory_evidence":['
            '{"memory_id":"' + self.memory_id
            + '","subject_ref":"' + self.subject_ref
            + '"}],"memory_evidence":[]}'
        )

        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "INSERT INTO public.agent_run_events ("
                    "tenant_id, run_id, sequence_number, event_id, schema_version, "
                    "event_type, timestamp, run_status, metadata_json, recorded_at"
                    ") VALUES (%s, %s, %s, %s, 1, %s, %s, %s, %s, %s)",
                    (
                        self.tenant_id,
                        self.run_id,
                        3,
                        duplicate_event_id,
                        RunEventType.MEMORY_RETRIEVAL.value,
                        time.time(),
                        RunStatus.RUNNING.value,
                        raw_metadata,
                        time.time(),
                    ),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            self.store._return_connection(conn)

        # The JSONB cast used to discard the first memory_evidence key and
        # allow a false COMPLETED receipt. The DB scrubber must now reject the
        # malformed raw JSON before any memory or evidence mutation.
        result = self.service.erase_subject(self.tenant_id, self.subject_id)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 2)
        self.assertIsNotNone(
            self.store.get_memory_by_id(self.memory_id, tenant_id=self.tenant_id)
        )

        verify_conn = self.store._get_connection()
        try:
            with verify_conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "SELECT metadata_json FROM public.agent_run_events "
                    "WHERE tenant_id = %s AND event_id = %s",
                    (self.tenant_id, duplicate_event_id),
                )
                persisted = cur.fetchone()
                self.assertIsNotNone(persisted)
                self.assertEqual(persisted[0], raw_metadata)
                self.assertIn('"memory_id":"' + self.memory_id + '"', persisted[0])
        finally:
            self.store._return_connection(verify_conn)

    def test_scrubber_bounds_raw_trace_metadata_size(self):
        oversized_event_id = "v23_oversized_" + uuid.uuid4().hex
        raw_metadata = (
            '{"retrieval_id":"oversized-probe","padding":"'
            + ("x" * 262145)
            + '"}'
        )
        conn = self.store._get_connection()
        try:
            with conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "INSERT INTO public.agent_run_events ("
                    "tenant_id, run_id, sequence_number, event_id, schema_version, "
                    "event_type, timestamp, run_status, metadata_json, recorded_at"
                    ") VALUES (%s, %s, %s, %s, 1, %s, %s, %s, %s, %s)",
                    (
                        self.tenant_id, self.run_id, 3, oversized_event_id,
                        RunEventType.MEMORY_RETRIEVAL.value, time.time(),
                        RunStatus.RUNNING.value, raw_metadata, time.time(),
                    ),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            self.store._return_connection(conn)

        result = self.service.erase_subject(self.tenant_id, self.subject_id)
        self.assertEqual(result["status"], "PARTIAL")
        self.assertEqual(self.store.count_memories(tenant_id=self.tenant_id), 2)

        verify_conn = self.store._get_connection()
        try:
            with verify_conn.cursor() as cur:
                self.store._set_tenant_context(cur, self.tenant_id)
                cur.execute(
                    "SELECT metadata_json FROM public.agent_run_events "
                    "WHERE tenant_id = %s AND event_id = %s",
                    (self.tenant_id, oversized_event_id),
                )
                persisted = cur.fetchone()
                self.assertIsNotNone(persisted)
                self.assertEqual(persisted[0], raw_metadata)
        finally:
            self.store._return_connection(verify_conn)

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
