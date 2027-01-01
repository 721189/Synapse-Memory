import unittest

from synapse_memory.core.runtime_config import resolve_apply_db_schema


class TestRuntimeDatabaseTopology(unittest.TestCase):
    def test_production_postgres_defaults_to_migrate_then_run(self):
        for backend in ("pgvector", "auto"):
            with self.subTest(backend=backend):
                self.assertFalse(
                    resolve_apply_db_schema(
                        None,
                        is_production=True,
                        has_database_url=True,
                        storage_backend=backend,
                    )
                )

    def test_production_postgres_rejects_explicit_schema_bootstrap(self):
        for backend in ("pgvector", "auto"):
            with self.subTest(backend=backend):
                with self.assertRaisesRegex(
                    RuntimeError, "SYNAPSE_APPLY_DB_SCHEMA=false"
                ):
                    resolve_apply_db_schema(
                        "true",
                        is_production=True,
                        has_database_url=True,
                        storage_backend=backend,
                    )

    def test_local_development_keeps_single_role_default(self):
        self.assertTrue(
            resolve_apply_db_schema(
                None,
                is_production=False,
                has_database_url=True,
                storage_backend="pgvector",
            )
        )

    def test_explicit_migrate_then_run_is_accepted_in_production(self):
        self.assertFalse(
            resolve_apply_db_schema(
                "false",
                is_production=True,
                has_database_url=True,
                storage_backend="pgvector",
            )
        )

    def test_production_sqlite_keeps_schema_initialization_default(self):
        self.assertTrue(
            resolve_apply_db_schema(
                None,
                is_production=True,
                has_database_url=True,
                storage_backend="sqlite",
            )
        )

    def test_production_without_postgres_url_keeps_default_initialization(self):
        self.assertTrue(
            resolve_apply_db_schema(
                None,
                is_production=True,
                has_database_url=False,
                storage_backend="auto",
            )
        )

    def test_non_postgres_backend_is_not_subject_to_postgres_migration_guard(self):
        self.assertTrue(
            resolve_apply_db_schema(
                "true",
                is_production=True,
                has_database_url=True,
                storage_backend="sqlite",
            )
        )


if __name__ == "__main__":
    unittest.main()
