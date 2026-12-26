"""High-dimensional pgvector coverage without paid embedding API calls.

Static tests always run. The live test is enabled by SYNAPSE_LIVE_PGVECTOR_3072=1
and DATABASE_URL, and should point at an isolated, disposable PostgreSQL database.
It uses synthetic vectors because this test is about pgvector type/index/query
compatibility, not semantic embedding quality.
"""
import os
import unittest

import pytest

from synapse_memory.core.pgvector_db import PGVectorMemoryStore, TENANT_RLS_POLICY_CONTRACTS

DATABASE_URL = os.environ.get("DATABASE_URL", "")
LIVE = os.environ.get("SYNAPSE_LIVE_PGVECTOR_3072") == "1" and bool(DATABASE_URL)


def _store_without_connection(dimension: int) -> PGVectorMemoryStore:
    store = object.__new__(PGVectorMemoryStore)
    store.dimension = dimension
    store.m = 16
    store.ef_construction = 64
    return store


class _FakeIndexCursor:
    def __init__(self, row):
        self.row = row
        self.query = None

    def execute(self, query):
        self.query = query

    def fetchone(self):
        return self.row


class TestHNSWDimensionContract(unittest.TestCase):
    def test_standard_vector_index_is_used_up_to_2000_dimensions(self) -> None:
        store = _store_without_connection(2000)
        self.assertIn("embedding vector_cosine_ops", store._hnsw_index_sql())
        self.assertNotIn("halfvec_cosine_ops", store._hnsw_index_sql())
        self.assertEqual(store._vector_distance_sql(), "embedding <=> %s::vector")

    def test_halfvec_column_index_is_used_above_2000_dimensions(self) -> None:
        store = _store_without_connection(3072)
        ddl = store._hnsw_index_sql()
        self.assertIn("embedding halfvec_cosine_ops", ddl)
        self.assertEqual(
            store._vector_distance_sql(),
            "embedding <=> %s::halfvec(3072)",
        )

    def test_full_halfvec_column_index_is_accepted(self) -> None:
        store = _store_without_connection(3072)
        cursor = _FakeIndexCursor((
            "hnsw", True, True, 1, 1, True,
            "halfvec_cosine_ops", "embedding",
        ))
        self.assertTrue(store._hnsw_index_is_compatible(cursor))

    def test_subvector_index_is_rejected_even_with_expected_column_and_opclass(self) -> None:
        store = _store_without_connection(3072)
        cursor = _FakeIndexCursor((
            "hnsw", True, True, 1, 1, True,
            "halfvec_cosine_ops", "subvector(embedding, 1, 1536)::halfvec(3072)",
        ))
        self.assertFalse(store._hnsw_index_is_compatible(cursor))

    def test_partial_or_non_hnsw_index_is_rejected(self) -> None:
        store = _store_without_connection(3072)
        partial = _FakeIndexCursor((
            "hnsw", True, True, 1, 1, False,
            "halfvec_cosine_ops", "embedding",
        ))
        self.assertFalse(store._hnsw_index_is_compatible(partial))
        wrong_method = _FakeIndexCursor((
            "ivfflat", True, True, 1, 1, True,
            "halfvec_cosine_ops", "embedding",
        ))
        self.assertFalse(store._hnsw_index_is_compatible(wrong_method))

    def test_full_vector_expression_index_is_accepted(self) -> None:
        store = _store_without_connection(1536)
        cursor = _FakeIndexCursor((
            "hnsw", True, True, 1, 1, True,
            "vector_cosine_ops", "embedding",
        ))
        self.assertTrue(store._hnsw_index_is_compatible(cursor))

    def test_dimensions_above_halfvec_limit_are_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "1–4000 dimensions"):
            PGVectorMemoryStore(
                dimension=4001, auto_init=False, encryption_provider=object()
            )


    def test_signed_policy_accepts_postgres_deparsed_argument_casts(self) -> None:
        expression = "public.synapse_tenant_context_valid((tenant_id)::text)"
        row = (
            "agent_runs_tenant_policy", "ALL", "PERMISSIVE", ["public"],
            expression, expression,
        )
        self.assertTrue(
            PGVectorMemoryStore._signed_tenant_policy_is_valid(
                _FakePolicyCursor([row]),
                "agent_runs",
                "agent_runs_tenant_policy",
            )
        )


class _FakePolicyCursor:
    def __init__(self, rows):
        self.rows = rows
        self.query = None
        self.params = None

    def execute(self, query, params=None):
        self.query = query
        self.params = params

    def fetchall(self):
        return self.rows


class TestSignedTenantRLSPolicyContract(unittest.TestCase):
    def test_startup_contract_covers_every_tenant_scoped_table(self) -> None:
        self.assertEqual(
            TENANT_RLS_POLICY_CONTRACTS,
            (
                ("memories", "tenant_isolation_policy"),
                ("agent_runs", "agent_runs_tenant_policy"),
                ("agent_run_events", "agent_run_events_tenant_policy"),
                ("erasure_receipt_heads", "erasure_receipt_heads_tenant_policy"),
                ("erasure_receipts", "erasure_receipts_tenant_policy"),
                ("subject_erasure_tombstones", "subject_erasure_tombstones_tenant_policy"),
                ("subject_ref_key_bindings", "subject_ref_key_bindings_tenant_policy"),
            ),
        )

class TestSignedTenantRLSPolicyContract(unittest.TestCase):
    def test_tenant_table_policy_requires_signed_verifier(self) -> None:
        valid_expression = "public.synapse_tenant_context_valid((tenant_id)::text)"
        valid = (
            "agent_runs_tenant_policy", "ALL", "PERMISSIVE", ["public"],
            valid_expression, valid_expression,
        )
        self.assertTrue(
            PGVectorMemoryStore._signed_tenant_policy_is_valid(
                _FakePolicyCursor([valid]),
                "agent_runs",
                "agent_runs_tenant_policy",
            )
        )

        widened = (
            "agent_runs_tenant_policy", "ALL", "PERMISSIVE", ["public"],
            valid_expression + " OR true", valid_expression,
        )
        self.assertFalse(
            PGVectorMemoryStore._signed_tenant_policy_is_valid(
                _FakePolicyCursor([widened]),
                "agent_runs",
                "agent_runs_tenant_policy",
            )
        )

    def test_signed_policy_rejects_name_cast_that_can_truncate_tenant_ids(self) -> None:
        expression = "public.synapse_tenant_context_valid((tenant_id)::name)"
        row = (
            "agent_runs_tenant_policy", "ALL", "PERMISSIVE", ["public"],
            expression, expression,
        )
        self.assertFalse(
            PGVectorMemoryStore._signed_tenant_policy_is_valid(
                _FakePolicyCursor([row]),
                "agent_runs",
                "agent_runs_tenant_policy",
            )
        )

    def test_memories_policy_requires_signed_verifier_not_raw_guc(self) -> None:
        valid_expression = "public.synapse_tenant_context_valid((tenant_id)::text)"
        valid = (
            "tenant_isolation_policy", "ALL", "PERMISSIVE", ["public"],
            valid_expression, valid_expression,
        )
        self.assertTrue(
            PGVectorMemoryStore._signed_tenant_policy_is_valid(
                _FakePolicyCursor([valid]),
                "memories",
                "tenant_isolation_policy",
            )
        )

        legacy_guc = (
            "tenant_isolation_policy", "ALL", "PERMISSIVE", ["public"],
            "tenant_id = NULLIF(current_setting('app.current_tenant', true), '')",
            "tenant_id = NULLIF(current_setting('app.current_tenant', true), '')",
        )
        self.assertFalse(
            PGVectorMemoryStore._signed_tenant_policy_is_valid(
                _FakePolicyCursor([legacy_guc]),
                "memories",
                "tenant_isolation_policy",
            )
        )

    def test_additional_permissive_policy_is_rejected(self) -> None:
        expression = "synapse_tenant_context_valid(tenant_id)"
        row = (
            "agent_runs_tenant_policy", "ALL", "PERMISSIVE", ["public"],
            expression, expression,
        )
        additional = (
            "extra_allow_all", "SELECT", "PERMISSIVE", ["public"],
            "true", None,
        )
        self.assertFalse(
            PGVectorMemoryStore._signed_tenant_policy_is_valid(
                _FakePolicyCursor([row, additional]),
                "agent_runs",
                "agent_runs_tenant_policy",
            )
        )


@pytest.mark.skipif(
    not LIVE,
    reason="set DATABASE_URL and SYNAPSE_LIVE_PGVECTOR_3072=1 for isolated live pgvector validation",
)
class TestProductionDimension(unittest.TestCase):
    def test_3072_dimensional_hnsw_index_insert_and_query(self) -> None:
        import psycopg2

        # CI provisions the schema with the migration/admin role, then runs
        # this probe with the least-privilege runtime role. Do not let this
        # integration test silently attempt DDL as the runtime principal.
        store = PGVectorMemoryStore(
            connection_string=DATABASE_URL,
            dimension=3072,
            fail_closed=True,
            apply_schema=False,
            admin_role=os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin"),
            runtime_role=os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app"),
        )
        self.assertTrue(store.is_connected, "pgvector store failed to connect")
        tenant = "tenant_3072_ci"
        memory_id = "mem_3072_synthetic_probe"
        vector = [0.0] * 3072
        vector[17] = 1.0

        try:
            store.delete_memory(memory_id, tenant_id=tenant)
            store.insert_memory(
                {
                    "id": memory_id,
                    "tenant_id": tenant,
                    "content": "Synthetic 3072-dimensional index compatibility probe.",
                    "category": "test",
                    "confidence": 0.99,
                    "created_at": 1.0,
                    "access_count": 0,
                    "token_cost": 8,
                    "embedding": vector,
                }
            )

            result = store.vector_search(vector, top_k=1, tenant_id=tenant)
            self.assertTrue(result, "3072-dimensional vector_search returned no records")
            self.assertEqual(result[0]["id"], memory_id)

            with psycopg2.connect(DATABASE_URL) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT indexdef FROM pg_indexes "
                        "WHERE schemaname = 'public' AND indexname = 'idx_memories_hnsw';"
                    )
                    row = cur.fetchone()
                    cur.execute(
                        "SELECT format_type(a.atttypid, a.atttypmod) "
                        "FROM pg_attribute a "
                        "WHERE a.attrelid = 'public.memories'::regclass "
                        "AND a.attname = 'embedding' AND NOT a.attisdropped;"
                    )
                    embedding_type = cur.fetchone()
            self.assertIsNotNone(row, "HNSW index was not created")
            self.assertIn("embedding halfvec_cosine_ops", row[0])
            self.assertIsNotNone(embedding_type)
            self.assertEqual(embedding_type[0], "halfvec(3072)")

            # The hybrid SQL path uses the same expression/operator, not just
            # the direct vector_search implementation.
            hybrid = store.hybrid_search_sql(
                query="synthetic 3072 dimensional index compatibility probe",
                query_vec=vector,
                top_k=1,
                tenant_id=tenant,
            )
            self.assertTrue(hybrid, "3072-dimensional hybrid_search_sql returned no records")
            self.assertEqual(hybrid[0]["id"], memory_id)
        finally:
            store.delete_memory(memory_id, tenant_id=tenant)


if __name__ == "__main__":
    unittest.main()
