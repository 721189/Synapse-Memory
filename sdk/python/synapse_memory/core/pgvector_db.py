"""
Production PostgreSQL + pgvector + HNSW Memory Store with Database-Level Multi-Tenancy
and PostgreSQL Row-Level Security (RLS).
"""

import hashlib
import hmac
import json
import logging
import math
import os
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

from synapse_memory.core.temporal import is_retrieval_eligible, validate_as_of
from synapse_memory.core.postgres_security import validate_postgres_dsn
from synapse_memory.core.exceptions import SubjectErasureRequiredError
from synapse_memory.core.migrations_v18 import STRICT_SUBJECT_ATTRIBUTION_TRIGGER_SOURCE
from synapse_memory.core.migrations_v17 import expected_m17_subject_attribution_guard_source
from synapse_memory.core.migrations_v23 import expected_m23_trace_scrubber_source
from synapse_memory.core.migrations_v23 import expected_m23_duplicate_key_validator_source
from synapse_memory.core.migrations_v24 import expected_m24_trace_metadata_guard_source
from synapse_memory.core.encryption import (
    FernetEncryptionProvider,
)

logger = logging.getLogger("PGVectorMemoryStore")

# Tenant-scoped tables protected by signed tenant-context RLS (migrations v13/v16).
# Keep this list in sync with the corresponding schema migrations.
TENANT_RLS_POLICY_CONTRACTS = (
    ("memories", "tenant_isolation_policy"),
    ("agent_runs", "agent_runs_tenant_policy"),
    ("agent_run_events", "agent_run_events_tenant_policy"),
    ("erasure_receipt_heads", "erasure_receipt_heads_tenant_policy"),
    ("erasure_receipts", "erasure_receipts_tenant_policy"),
    ("subject_erasure_tombstones", "subject_erasure_tombstones_tenant_policy"),
    ("subject_ref_key_bindings", "subject_ref_key_bindings_tenant_policy"),
)


def _safe_database_error_label(error: BaseException) -> str:
    """Describe a database failure without exposing driver messages or DSNs."""
    current: Optional[BaseException] = error
    seen = set()
    while current is not None and current.__cause__ is not None and id(current) not in seen:
        seen.add(id(current))
        current = current.__cause__
    diagnostic = current or error
    error_type = type(diagnostic).__name__
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", error_type):
        error_type = "DatabaseError"
    sqlstate = getattr(diagnostic, "pgcode", None) or getattr(diagnostic, "sqlstate", None)
    if isinstance(sqlstate, str) and re.fullmatch(r"[0-9A-Z]{5}", sqlstate):
        return error_type + " (SQLSTATE " + sqlstate + ")"
    return error_type


try:
    import psycopg2
    from psycopg2 import pool
    from psycopg2.extras import RealDictCursor
    HAS_PSYCOPG2 = True
except ImportError:
    try:
        import psycopg as psycopg2  # type: ignore
        from psycopg.rows import dict_row as RealDictCursor  # type: ignore
        pool = None  # type: ignore
        HAS_PSYCOPG2 = True
    except ImportError:
        HAS_PSYCOPG2 = False
        psycopg2 = None  # type: ignore
        pool = None  # type: ignore
        RealDictCursor = None  # type: ignore


def searchable_projection(content: str) -> str:
    """Value to store in ``content_plain`` — the lexical/FTS search projection.

    ``content`` is Fernet-encrypted before storage, but lexical and full-text
    search need an unencrypted, indexable copy, so ``content_plain`` (and the
    tsvector built from it) is deliberately PLAINTEXT (F-05). That is a
    searchability trade-off, not encryption: a database dump or backup can
    recover memory text from this column.

    Set ``SYNAPSE_STORE_SEARCHABLE_PLAINTEXT=false`` for data that must never be
    persisted in the clear: the projection is then stored empty, ``content``
    remains encrypted, and lexical/FTS search returns no matches (vector search
    is unaffected).
    """
    if os.environ.get("SYNAPSE_STORE_SEARCHABLE_PLAINTEXT", "true").strip().lower() == "true":
        return content
    return ""


# F-15: the in-process fallback cache is an offline/dev convenience, not a second
# copy of production data. Bound it so it cannot grow without limit when the
# database is unavailable.
_FALLBACK_CACHE_MAX = 1000


class PGVectorMemoryStore:
    """
    Enterprise-grade Postgres + pgvector + HNSW storage engine.
    Executes vector similarity search directly in SQL using HNSW graph indexes
    with database-level multi-tenancy, Row-Level Security (RLS), and payload encryption.
    """

    def __init__(
        self,
        connection_string: Optional[str] = None,
        dimension: int = 128,
        m: int = 16,
        ef_construction: int = 64,
        encryption_provider: Optional[Any] = None,
        auto_init: bool = True,
        fail_closed: bool = False,
        apply_schema: bool = True,
        admin_role: Optional[str] = None,
        runtime_role: Optional[str] = None,
    ):
        # SECURITY: never ship a default password. Require explicit DATABASE_URL in prod.
        # Local dev convenience default uses an obviously-insecure placeholder and logs a warning.
        self.connection_string = connection_string or os.environ.get(
            "DATABASE_URL", "postgresql://synapse_admin:CHANGEME_dev_only@127.0.0.1:5432/synapse_cognitive"
        )
        validate_postgres_dsn(self.connection_string)
        if "CHANGEME" in self.connection_string:
            if fail_closed:
                raise RuntimeError(
                    "Fail-closed PostgreSQL mode refuses the development placeholder DSN; "
                    "configure an explicit DATABASE_URL."
                )
            logger.warning(
                "Using insecure dev-only Postgres credentials. Set DATABASE_URL with a strong password for any shared deployment."
            )
        if isinstance(dimension, bool) or not isinstance(dimension, int) or not 1 <= dimension <= 4000:
            raise ValueError(
                "HNSW embeddings must have 1–4000 dimensions: standard vector indexes "
                "support up to 2000 dimensions and halfvec indexes support up to 4000."
            )
        self.dimension = dimension
        self.m = m
        self.ef_construction = ef_construction
        self.fail_closed = fail_closed
        # apply_schema=False = "migrate-then-run" production topology: DDL and the
        # migration ledger are owned by a separate migration role/step, and the
        # engine connects with a least-privilege runtime role that has DML only.
        # See scripts/provision_db_roles.py. Default True preserves the
        # single-role local/dev behaviour.
        self.apply_schema = apply_schema

        resolved_admin = admin_role or os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$", resolved_admin):
            raise ValueError(f"admin_role must be a safe identifier, got: {resolved_admin!r}")
        self.admin_role = resolved_admin

        resolved_runtime = runtime_role or os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app")
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$", resolved_runtime):
            raise ValueError(f"runtime_role must be a safe identifier, got: {resolved_runtime!r}")
        self.runtime_role = resolved_runtime

        self._pool: Optional[Any] = None
        self._pool_lock = threading.RLock()
        self._pool_connection_owners: Dict[int, Any] = {}
        self._connected = False

        if encryption_provider is not None:
            self.encryption_provider = encryption_provider
        else:
            # Load the complete ordered keyring: first key encrypts, all keys
            # remain available for reads during a staged re-encryption rollout.
            self.encryption_provider = FernetEncryptionProvider()

        # In-memory shadow cache for local development/testing fallback
        self._fallback_cache: Dict[str, Dict[str, Any]] = {}

        # A fail-closed PostgreSQL store must never silently become an
        # in-memory cache because the driver is absent. This is a startup
        # configuration failure even when auto_init is disabled.
        if self.fail_closed and not HAS_PSYCOPG2:
            raise RuntimeError(
                "PostgreSQL driver is unavailable; fail_closed mode cannot use the in-memory fallback."
            )
        if auto_init and HAS_PSYCOPG2:
            self._connect()

    @property
    def is_connected(self) -> bool:
        return self._connected

    def pool_stats(self) -> Dict[str, int]:
        """Live pool utilization for /metrics (no secrets)."""
        if self._pool is None:
            return {"pool_size": 0, "in_use": 0}
        try:
            # psycopg2 pools track min/max; used = checked-out count via internal queue.
            maxconn = getattr(self._pool, "maxconn", 10)
            used = maxconn - len(getattr(self._pool, "_pool", []))
            return {"pool_size": int(maxconn), "in_use": max(0, int(used))}
        except Exception:
            return {"pool_size": 0, "in_use": 0}

    def _connect(self) -> None:
        try:
            if pool is not None:
                # Thread-safe pool: FastAPI handles requests on worker threads.
                pool_cls = getattr(pool, "ThreadedConnectionPool", None) or pool.SimpleConnectionPool
                self._pool = pool_cls(
                    1, 10, self.connection_string, connect_timeout=5
                )
            self._connected = True
            if self.apply_schema:
                self._initialize_database()
            else:
                # Runtime-role topology: the operator already ran DDL + migrations.
                # Verify that, so a missing table fails loudly instead of silently
                # serving from the in-memory fallback cache.
                self._verify_schema_present()
            logger.info("PGVectorMemoryStore successfully connected to PostgreSQL.")
        except Exception as exc:
            self._connected = False
            error_type = type(exc).__name__
            # Driver exceptions can embed DSNs, usernames, hostnames, SQL text,
            # and server diagnostics. Never forward their message to logs or
            # callers; the exception class is sufficient for operational triage.
            logger.error(
                "PostgreSQL/pgvector initialization failed error_type=%s fail_closed=%s",
                error_type,
                self.fail_closed,
            )
            if self._pool is not None:
                try:
                    self._pool.closeall()
                except Exception:
                    logger.warning("PostgreSQL connection pool cleanup failed.")
                finally:
                    self._pool = None
            if self.fail_closed:
                raise RuntimeError(
                    "PostgreSQL initialization failed; inspect sanitized server logs."
                ) from None
            logger.warning(
                "PostgreSQL/pgvector unavailable error_type=%s; operating in fallback mode.",
                error_type,
            )

    @staticmethod
    def _signed_tenant_policy_is_valid(cur: Any, table: str, policy_name: str) -> bool:
        """Require one exact policy that delegates to the signed tenant verifier."""
        cur.execute(
            "SELECT policyname, cmd, permissive, roles, qual, with_check "
            "FROM pg_policies WHERE schemaname = 'public' AND tablename = %s "
            "ORDER BY policyname",
            (table,),
        )
        rows = cur.fetchall()
        if len(rows) != 1:
            return False
        row = rows[0]
        if hasattr(row, "keys"):
            values = {key: row[key] for key in row.keys()}
        else:
            values = dict(zip(
                ("policyname", "cmd", "permissive", "roles", "qual", "with_check"),
                row,
            ))
        roles_value = values.get("roles") or []
        if isinstance(roles_value, str):
            roles = [value.strip().strip('"').lower() for value in roles_value.strip("{}").split(",") if value]
        else:
            roles = [str(value).strip('"').lower() for value in roles_value]

        def normalize(expression: Any) -> str:
            value = str(expression or "").lower()
            value = re.sub(r"::(?:text|character varying|varchar)\b", "", value)
            value = re.sub(r"\(([a-z_][a-z0-9_]*)\)", r"\1", value)
            value = value.replace("public.", "")
            return re.sub(r"\s+", "", value)

        expected = "synapse_tenant_context_valid(tenant_id)"
        return bool(
            values.get("policyname") == policy_name
            and str(values.get("cmd", "")).upper() == "ALL"
            and str(values.get("permissive", "")).upper() == "PERMISSIVE"
            and roles == ["public"]
            and normalize(values.get("qual")) == expected
            and normalize(values.get("with_check")) == expected
        )

    def _verify_schema_present(self) -> None:
        """Read-only guard for the ``apply_schema=False`` (runtime-role) topology.

        When the engine runs as a least-privilege DML-only role it must not attempt
        DDL, so we cannot create the schema on start-up. Instead we prove the
        schema was provisioned by the migration step; if ``memories`` is absent we
        raise rather than silently degrading to the in-memory fallback cache
        (which would fake successful writes and lose data on restart).
        Also verifies the connecting runtime database role is not a superuser,
        does not have BYPASSRLS, does not own table 'memories', and is not the
        privileged admin role.
        """
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                # RLS's administrative bypass intentionally trusts session_user,
                # not current_user. Requiring both identities to be the configured
                # runtime role prevents a privileged login followed by SET ROLE
                # (or startup role options) from masquerading as the app role.
                cur.execute("SELECT session_user, current_user;")
                identity_row = cur.fetchone()
                if hasattr(identity_row, "keys"):
                    session_login = identity_row.get("session_user")
                    effective_role = identity_row.get("current_user")
                else:
                    session_login, effective_role = identity_row if identity_row else (None, None)
                if session_login != self.runtime_role or effective_role != self.runtime_role:
                    raise RuntimeError(
                        "Security violation: runtime connections must authenticate directly "
                        f"as {self.runtime_role!r}; session_user={session_login!r}, "
                        f"current_user={effective_role!r}."
                    )

                # Re-check the full provisioned role contract at startup. In
                # particular, NOINHERIT does not remove SET ROLE capability when
                # any direct or indirect membership remains.
                cur.execute(
                    "SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, "
                    "rolcanlogin, rolinherit, rolreplication "
                    "FROM pg_roles WHERE rolname = %s",
                    (self.runtime_role,),
                )
                role_row = cur.fetchone()
                role_fields = (
                    "rolsuper", "rolbypassrls", "rolcreaterole", "rolcreatedb",
                    "rolcanlogin", "rolinherit", "rolreplication",
                )
                if hasattr(role_row, "keys"):
                    role_attrs = {field: role_row.get(field) for field in role_fields}
                else:
                    role_attrs = dict(zip(role_fields, role_row)) if role_row else {}
                if not role_attrs:
                    raise RuntimeError(
                        f"Security violation: configured runtime role {self.runtime_role!r} does not exist."
                    )
                unsafe_attributes = [
                    field for field, expected in (
                        ("rolsuper", False),
                        ("rolbypassrls", False),
                        ("rolcreaterole", False),
                        ("rolcreatedb", False),
                        ("rolcanlogin", True),
                        ("rolinherit", False),
                        ("rolreplication", False),
                    )
                    if role_attrs.get(field) is not expected
                ]
                if unsafe_attributes:
                    raise RuntimeError(
                        "Security violation: runtime role attributes violate the least-privilege "
                        "contract: " + ", ".join(unsafe_attributes) + "."
                    )

                cur.execute(
                    "SELECT granted.rolname FROM pg_roles AS granted "
                    "WHERE granted.rolname <> %s "
                    "AND pg_catalog.pg_has_role(%s, granted.oid, 'MEMBER') "
                    "ORDER BY granted.rolname",
                    (self.runtime_role, self.runtime_role),
                )
                memberships = cur.fetchall()
                if memberships:
                    membership_names = [
                        str(row[0] if not hasattr(row, "keys") else row.get("rolname"))
                        for row in memberships
                    ]
                    raise RuntimeError(
                        "Security violation: runtime role must have no direct or indirect "
                        "role memberships (SET ROLE path): " + ", ".join(membership_names) + "."
                    )

                cur.execute("SELECT to_regclass('public.memories') IS NOT NULL;")
                row = cur.fetchone()
                present = bool(row[0]) if row else False
                if not present:
                    raise RuntimeError(
                        "Schema not provisioned: table 'memories' is missing. Run the "
                        "migration step (PostgreSQL DDL + migrations) before starting "
                        "the engine with apply_schema=False."
                    )

                # The runtime role must refuse an older or partially applied
                # schema. Tenant isolation additionally depends on v13's
                # backend-bound signed tenant-context verifier.
                from synapse_memory.core.migrations import CURRENT_SCHEMA_VERSION

                cur.execute("SELECT to_regclass('public.schema_migrations')")
                migration_table = cur.fetchone()
                if not migration_table or migration_table[0] is None:
                    raise RuntimeError(
                        "Schema migration ledger is missing; apply migrations before enabling runtime traffic."
                    )
                cur.execute("SELECT COALESCE(MAX(version), 0) FROM public.schema_migrations")
                version_row = cur.fetchone()
                applied_version = int(version_row[0]) if version_row else 0
                if applied_version != CURRENT_SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema version {applied_version} does not match required "
                        f"version {CURRENT_SCHEMA_VERSION}. Apply migrations and rerun "
                        "database role provisioning before enabling traffic."
                    )
                cur.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'erasure_receipt_heads';"
                )
                head_columns = {
                    row[0] if isinstance(row, (tuple, list)) else row.get("column_name")
                    for row in cur.fetchall()
                }
                if "tenant_ref" not in head_columns:
                    raise RuntimeError(
                        "Schema incomplete: public.erasure_receipt_heads.tenant_ref is missing; "
                        "apply migration v12 before enabling traffic."
                    )

                # A table existing is not enough: an incomplete bootstrap schema
                # can accept startup and then fail every write/retrieval. Prove the
                # columns, vector width, RLS policy and width-compatible HNSW index.
                cur.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'memories';"
                )
                columns = {
                    row[0] if isinstance(row, (tuple, list)) else row.get("column_name")
                    for row in cur.fetchall()
                }
                required_columns = {
                    "id", "tenant_id", "content", "content_plain", "category",
                    "confidence", "created_at", "last_accessed_at", "access_count",
                    "token_cost", "embedding", "search_vector", "supersedes", "superseded_by", "subject_ref", "tombstone_ref",
                }
                missing_columns = sorted(required_columns - columns)
                if missing_columns:
                    raise RuntimeError(
                        "Schema incomplete: public.memories is missing required columns: "
                        + ", ".join(missing_columns)
                        + ". Re-run the schema migration before enabling traffic."
                    )

                cur.execute(
                    "SELECT format_type(a.atttypid, a.atttypmod) "
                    "FROM pg_attribute a "
                    "WHERE a.attrelid = 'public.memories'::regclass "
                    "AND a.attname = 'embedding' AND NOT a.attisdropped;"
                )
                type_row = cur.fetchone()
                actual_vector_type = (
                    type_row[0] if isinstance(type_row, (tuple, list))
                    else (type_row.get("format_type") if type_row else None)
                ) if type_row else None
                expected_embedding_type = (
                    f"halfvec({self.dimension})" if self.dimension > 2000
                    else f"vector({self.dimension})"
                )
                if actual_vector_type != expected_embedding_type:
                    raise RuntimeError(
                        f"Schema embedding type mismatch: expected {expected_embedding_type}, "
                        f"found {actual_vector_type!r}. Re-embed and migrate intentionally "
                        "before changing the configured model width."
                    )

                if not self._hnsw_index_is_compatible(cur):
                    expected_opclass = (
                        "halfvec_cosine_ops" if self.dimension > 2000 else "vector_cosine_ops"
                    )
                    raise RuntimeError(
                        "Schema HNSW index is missing or incompatible with "
                        f"{self.dimension}-dimensional embeddings (expected an exact full-embedding "
                        f"expression using {expected_opclass}). Rebuild the index before enabling traffic."
                    )

                # Every tenant-scoped table created by migrations v13/v16 must retain
                # forced RLS and exactly one signed-context policy. Checking only
                # memories is insufficient: trace and erasure-ledger tables are
                # independently queryable by the runtime role.
                for table_name, policy_name in TENANT_RLS_POLICY_CONTRACTS:
                    cur.execute(
                        "SELECT c.relrowsecurity, c.relforcerowsecurity "
                        "FROM pg_catalog.pg_class c "
                        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = 'public' AND c.relname = %s "
                        "AND c.relkind IN ('r', 'p')",
                        (table_name,),
                    )
                    rls_row = cur.fetchone()
                    if not rls_row or not bool(rls_row[0]) or not bool(rls_row[1]):
                        raise RuntimeError(
                            "Security violation: public."
                            + table_name
                            + " must have ENABLE and FORCE ROW LEVEL SECURITY."
                        )
                    if not self._signed_tenant_policy_is_valid(
                        cur, table_name, policy_name
                    ):
                        raise RuntimeError(
                            "Security violation: public."
                            + table_name
                            + " must have exactly one signed tenant-context RLS policy."
                        )

                # The verifier is a SECURITY DEFINER boundary: it must remain
                # migration-owned, fixed-search-path, callable by the runtime,
                # unavailable to PUBLIC, and unable to expose its private key.
                cur.execute(
                    "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner) AS owner, "
                    "p.proconfig, "
                    "pg_catalog.has_schema_privilege(%s, 'synapse_private', 'USAGE') AS schema_usage, "
                    "pg_catalog.has_schema_privilege(%s, 'synapse_private', 'CREATE') AS schema_create, "
                    "COALESCE((SELECT pg_catalog.has_table_privilege(%s, c.oid, 'SELECT') "
                    "FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace private_ns ON private_ns.oid = c.relnamespace "
                    "WHERE private_ns.nspname = 'synapse_private' "
                    "AND c.relname = 'tenant_context_keys' AND c.relkind = 'r'), TRUE) AS key_select, "
                    "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE') AS runtime_execute, "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') AS public_execute "
                    "FROM pg_catalog.pg_proc p "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
                    "WHERE n.nspname = 'public' "
                    "AND p.proname = 'synapse_tenant_context_valid' "
                    "AND pg_catalog.pg_get_function_identity_arguments(p.oid) = 'p_tenant_id text'",
                    (self.runtime_role, self.runtime_role, self.runtime_role, self.runtime_role),
                )
                verifier = cur.fetchone()
                verifier_fields = (
                    "prosecdef", "owner", "proconfig", "schema_usage",
                    "schema_create", "key_select", "runtime_execute", "public_execute",
                )
                if hasattr(verifier, "keys"):
                    verifier_state = {field: verifier.get(field) for field in verifier_fields}
                else:
                    verifier_state = dict(zip(verifier_fields, verifier)) if verifier else {}
                if (
                    not verifier_state
                    or not bool(verifier_state["prosecdef"])
                    or verifier_state["owner"] != self.admin_role
                    or list(verifier_state["proconfig"] or []) != ["search_path=pg_catalog"]
                    or bool(verifier_state["schema_usage"])
                    or bool(verifier_state["schema_create"])
                    or bool(verifier_state["key_select"])
                    or not bool(verifier_state["runtime_execute"])
                    or bool(verifier_state["public_execute"])
                ):
                    raise RuntimeError(
                        "Security violation: signed tenant-context verifier ownership, "
                        "search_path, execute, PUBLIC ACL, or private-key privilege invariant failed."
                    )

                # The runtime role must not start against a schema where raw SQL
                # can remove subject-attributed memories or strip their attribution.
                cur.execute(
                    "SELECT t.tgenabled, t.tgtype, p.prosecdef, "
                    "pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
                    "ARRAY(SELECT a.attname FROM pg_catalog.unnest(t.tgattr::smallint[]) AS attrs(attnum) "
                    "JOIN pg_catalog.pg_attribute a ON a.attrelid = t.tgrelid AND a.attnum = attrs.attnum "
                    "ORDER BY a.attname), "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
                    "p.proname, p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype, "
                    "pg_catalog.pg_get_function_identity_arguments(p.oid), p.prosrc, "
                    "t.tgqual IS NULL "
                    "FROM pg_catalog.pg_trigger t "
                    "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
                    "WHERE n.nspname = 'public' AND c.relname = 'memories' "
                    "AND t.tgname = 'trg_synapse_subject_memory_attribution_guard' "
                    "AND NOT t.tgisinternal"
                )
                subject_guard = cur.fetchone()
                guard_config = subject_guard[4] if subject_guard else None
                cur.execute(
                    "SELECT n.nspname FROM pg_catalog.pg_extension e "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace "
                    "WHERE e.extname = 'pgcrypto'"
                )
                subject_crypto_schema = cur.fetchone()
                expected_subject_guard_source = (
                    expected_m17_subject_attribution_guard_source(
                        subject_crypto_schema[0]
                    )
                    if subject_crypto_schema and subject_crypto_schema[0]
                    else None
                )
                if (
                    not subject_guard
                    or subject_guard[0] != "A"
                    or int(subject_guard[1]) != 31
                    or not bool(subject_guard[2])
                    or subject_guard[3] != self.admin_role
                    or list(guard_config or []) != ["search_path=pg_catalog"]
                    or set(subject_guard[5] or ()) != {"subject_ref", "tombstone_ref"}
                    or bool(subject_guard[6])
                    or subject_guard[7] != "synapse_guard_subject_memory_attribution"
                    or not bool(subject_guard[8])
                    or subject_guard[9] != ""
                    or not bool(subject_guard[11])
                    or expected_subject_guard_source is None
                    or str(subject_guard[10]).strip() != expected_subject_guard_source
                ):
                    raise RuntimeError(
                        "Security violation: public.memories requires the migration-owned, "
                        "fixed-search-path, ALWAYS-enabled subject-attribution guard."
                    )

                # Strict attribution is a database policy, not merely an SDK
                # environment check. Compare persisted policy with this process'
                # configuration and verify the read-only SECURITY DEFINER probe.
                strict_attribution_value = (
                    os.environ.get("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION", "false")
                    .strip().lower()
                )
                if strict_attribution_value not in {
                    "", "0", "1", "false", "true", "no", "yes", "off", "on"
                }:
                    raise RuntimeError(
                        "SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION must be a boolean value."
                    )
                strict_attribution = strict_attribution_value in {
                    "1", "true", "yes", "on"
                }
                cur.execute("SELECT public.synapse_subject_attribution_required()")
                strict_policy_row = cur.fetchone()
                if (
                    not strict_policy_row
                    or not isinstance(strict_policy_row[0], bool)
                    or strict_policy_row[0] != strict_attribution
                ):
                    raise RuntimeError(
                        "Security violation: database subject-attribution policy does not "
                        "match SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION."
                    )
                cur.execute(
                    "SELECT pg_catalog.pg_get_userbyid(c.relowner), "
                    "(pg_catalog.has_schema_privilege(%s, n.oid, 'USAGE') OR "
                    "pg_catalog.has_schema_privilege(%s, n.oid, 'CREATE')), "
                    "pg_catalog.has_table_privilege(%s, c.oid, 'SELECT'), "
                    "EXISTS (SELECT 1 FROM pg_catalog.unnest(ARRAY['INSERT','UPDATE',"
                    "'DELETE','TRUNCATE','REFERENCES','TRIGGER']) AS requested(privilege) "
                    "WHERE pg_catalog.has_table_privilege(%s, c.oid, requested.privilege)), "
                    "p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
                    "pg_catalog.has_function_privilege(%s, p.oid, 'EXECUTE'), "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
                    "FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "CROSS JOIN pg_catalog.pg_proc p "
                    "JOIN pg_catalog.pg_namespace pn ON pn.oid = p.pronamespace "
                    "WHERE n.nspname = 'synapse_private' "
                    "AND c.relname = 'subject_attribution_policy' "
                    "AND pn.nspname = 'public' "
                    "AND p.proname = 'synapse_subject_attribution_required' "
                    "AND pg_catalog.pg_get_function_identity_arguments(p.oid) = ''",
                    (
                        self.runtime_role,
                        self.runtime_role,
                        self.runtime_role,
                        self.runtime_role,
                        self.runtime_role,
                    ),
                )
                policy_security = cur.fetchone()
                policy_config = policy_security[6] if policy_security else None
                if (
                    not policy_security
                    or policy_security[0] != self.admin_role
                    or bool(policy_security[1])
                    or bool(policy_security[2])
                    or bool(policy_security[3])
                    or not bool(policy_security[4])
                    or policy_security[5] != self.admin_role
                    or list(policy_config or []) != ["search_path=pg_catalog"]
                    or not bool(policy_security[7])
                    or bool(policy_security[8])
                ):
                    raise RuntimeError(
                        "Security violation: subject-attribution policy must be private, "
                        "migration-owned, fixed-search-path, and exposed only through its "
                        "read-only verifier."
                    )

                cur.execute(
                    "SELECT t.tgenabled, t.tgtype, p.prosecdef, "
                    "pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
                    "p.proname, p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype, "
                    "pg_catalog.pg_get_function_identity_arguments(p.oid), p.prosrc, "
                    "t.tgqual IS NULL "
                    "FROM pg_catalog.pg_trigger t "
                    "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
                    "WHERE n.nspname = 'public' AND c.relname = 'memories' "
                    "AND t.tgname = 'trg_synapse_require_subject_attribution' "
                    "AND NOT t.tgisinternal"
                )
                strict_guard = cur.fetchone()
                strict_guard_config = strict_guard[4] if strict_guard else None
                if (
                    not strict_guard or strict_guard[0] != "A"
                    or int(strict_guard[1]) != 7
                    or not bool(strict_guard[2])
                    or strict_guard[3] != self.admin_role
                    or list(strict_guard_config or []) != ["search_path=pg_catalog"]
                    or bool(strict_guard[5])
                    or strict_guard[6] != "synapse_require_subject_attribution"
                    or not bool(strict_guard[7])
                    or strict_guard[8] != ""
                    or " ".join(str(strict_guard[9]).split())
                    != " ".join(STRICT_SUBJECT_ATTRIBUTION_TRIGGER_SOURCE.split())
                    or not bool(strict_guard[10])
                ):
                    raise RuntimeError(
                        "Security violation: migration-owned strict subject-attribution "
                        "INSERT trigger is missing or weakened."
                    )

                # Agent traces and erasure receipt tables are required schema surfaces.
                # A runtime-role deployment must prove each exists and enforces tenant RLS.
                for trace_table, trace_policy in (
                    ("agent_runs", "agent_runs_tenant_policy"),
                    ("agent_run_events", "agent_run_events_tenant_policy"),
                    ("erasure_receipt_heads", "erasure_receipt_heads_tenant_policy"),
                    ("erasure_receipts", "erasure_receipts_tenant_policy"),
                    ("subject_erasure_tombstones", "subject_erasure_tombstones_tenant_policy"),
                    ("subject_ref_key_bindings", "subject_ref_key_bindings_tenant_policy"),
                ):
                    cur.execute("SELECT to_regclass(%s)", (f"public.{trace_table}",))
                    trace_table_row = cur.fetchone()
                    trace_regclass = (
                        trace_table_row[0]
                        if isinstance(trace_table_row, (tuple, list))
                        else trace_table_row.get("to_regclass") if trace_table_row else None
                    ) if trace_table_row else None
                    if trace_regclass is None:
                        raise RuntimeError(
                            f"Schema not provisioned: public.{trace_table} is missing. "
                            "Run schema migrations before enabling traffic."
                        )
                    cur.execute(
                        "SELECT c.relrowsecurity, c.relforcerowsecurity, t.tableowner, current_user "
                        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "JOIN pg_tables t ON t.schemaname = n.nspname AND t.tablename = c.relname "
                        "WHERE n.nspname = 'public' AND c.relname = %s;",
                        (trace_table,),
                    )
                    trace_rls = cur.fetchone()
                    if not trace_rls:
                        raise RuntimeError(
                            f"Schema not provisioned: public.{trace_table} is missing."
                        )
                    rls_enabled = trace_rls[0] if isinstance(trace_rls, (tuple, list)) else trace_rls.get("relrowsecurity")
                    rls_forced = trace_rls[1] if isinstance(trace_rls, (tuple, list)) else trace_rls.get("relforcerowsecurity")
                    trace_owner = trace_rls[2] if isinstance(trace_rls, (tuple, list)) else trace_rls.get("tableowner")
                    trace_current_user = trace_rls[3] if isinstance(trace_rls, (tuple, list)) else trace_rls.get("current_user")
                    if not bool(rls_enabled) or not bool(rls_forced):
                        raise RuntimeError(
                            f"Security violation: public.{trace_table} must have ENABLE and FORCE ROW LEVEL SECURITY."
                        )
                    if trace_owner == trace_current_user:
                        raise RuntimeError(
                            f"Security violation: runtime connection user '{trace_current_user}' "
                            f"owns public.{trace_table}."
                        )
                    if not self._signed_tenant_policy_is_valid(
                        cur, trace_table, trace_policy
                    ):
                        raise RuntimeError(
                            f"Security violation: public.{trace_table} must have exactly one "
                            "signed tenant-context RLS policy."
                        )
                    cur.execute(f"SELECT 1 FROM {trace_table} LIMIT 1;")
                    # Readability is required even when RLS returns zero rows.

                # Trace-event UPDATE is an erasure-only mutation. It must be
                # available exclusively through the migration-owned function.
                cur.execute(
                    "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), "
                    "p.proconfig, "
                    "pg_catalog.has_function_privilege(current_user, p.oid, 'EXECUTE'), "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
                    "pg_catalog.has_table_privilege(current_user, "
                    "'public.agent_run_events', 'UPDATE'), "
                    "pg_catalog.has_schema_privilege(current_user, 'synapse_private', 'USAGE'), "
                    "COALESCE((SELECT pg_catalog.has_table_privilege(current_user, key_table.oid, 'SELECT') "
                    "FROM pg_catalog.pg_class key_table "
                    "JOIN pg_catalog.pg_namespace private_ns ON private_ns.oid = key_table.relnamespace "
                    "WHERE private_ns.nspname = 'synapse_private' "
                    "AND key_table.relname = 'tenant_context_keys' AND key_table.relkind = 'r'), TRUE), "
                    "p.prosrc "
                    "FROM pg_catalog.pg_proc p "
                    "WHERE p.oid = pg_catalog.to_regprocedure("
                    "'public.synapse_scrub_agent_run_evidence(text,text[],text[])')"
                )
                trace_scrubber = cur.fetchone()
                trace_scrubber_source = trace_scrubber[8] if trace_scrubber else ""
                cur.execute(
                    "SELECT n.nspname FROM pg_catalog.pg_extension e "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace "
                    "WHERE e.extname = 'pgcrypto'"
                )
                crypto_schema_row = cur.fetchone()
                expected_trace_scrubber_source = (
                    expected_m23_trace_scrubber_source(
                        self.runtime_role, crypto_schema_row[0]
                    )
                    if crypto_schema_row and crypto_schema_row[0]
                    else None
                )
                if (
                    not trace_scrubber
                    or not bool(trace_scrubber[0])
                    or trace_scrubber[1] != self.admin_role
                    or list(trace_scrubber[2] or []) != ["search_path=pg_catalog"]
                    or not bool(trace_scrubber[3])
                    or bool(trace_scrubber[4])
                    or bool(trace_scrubber[5])
                    or bool(trace_scrubber[6])
                    or bool(trace_scrubber[7])
                    or expected_trace_scrubber_source is None
                    or str(trace_scrubber_source).strip() != expected_trace_scrubber_source
                ):
                    raise RuntimeError(
                        "Security violation: trace evidence scrub boundary must be "
                        "migration-owned, SECURITY DEFINER, fixed-search-path, "
                        "runtime-executable, non-PUBLIC, unable to read the private "
                        "HMAC key, and the runtime role must not have direct UPDATE."
                    )

                cur.execute(
                    "SELECT p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), "
                    "p.proconfig, pg_catalog.has_function_privilege(current_user, p.oid, 'EXECUTE'), "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), p.prosrc "
                    "FROM pg_catalog.pg_proc p "
                    "WHERE p.oid = pg_catalog.to_regprocedure("
                    "'public.synapse_json_has_duplicate_object_keys(json)')"
                )
                duplicate_guard = cur.fetchone()
                duplicate_guard_source = duplicate_guard[5] if duplicate_guard else ""
                expected_duplicate_guard_source = (
                    expected_m23_duplicate_key_validator_source()
                )
                if (
                    not duplicate_guard
                    or bool(duplicate_guard[0])
                    or duplicate_guard[1] != self.admin_role
                    or list(duplicate_guard[2] or []) != ["search_path=pg_catalog"]
                    or bool(duplicate_guard[3])
                    or bool(duplicate_guard[4])
                    or str(duplicate_guard_source).strip() != expected_duplicate_guard_source
                ):
                    raise RuntimeError(
                        "Security violation: duplicate-key JSON validator must be "
                        "migration-owned, SECURITY INVOKER, fixed-search-path, and "
                        "unavailable to PUBLIC and the runtime role."
                    )

                # Schema v24 is a database trust boundary, not only a
                # Python validator. Refuse startup if the raw-SQL metadata
                # trigger has been disabled, replaced, weakened, or made
                # executable by the runtime/PUBLIC roles after migration.
                cur.execute(
                    "SELECT t.tgenabled, t.tgtype, "
                    "ARRAY(SELECT a.attname "
                    "FROM pg_catalog.unnest(t.tgattr::smallint[]) AS attrs(attnum) "
                    "JOIN pg_catalog.pg_attribute a "
                    "ON a.attrelid = t.tgrelid AND a.attnum = attrs.attnum "
                    "ORDER BY a.attname), "
                    "pg_catalog.pg_get_userbyid(c.relowner), "
                    "p.prosecdef, pg_catalog.pg_get_userbyid(p.proowner), p.proconfig, "
                    "pg_catalog.has_function_privilege(current_user, p.oid, 'EXECUTE'), "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
                    "p.proname, p.prorettype = 'pg_catalog.trigger'::pg_catalog.regtype, "
                    "pg_catalog.pg_get_function_identity_arguments(p.oid), p.prosrc, "
                    "t.tgqual IS NULL "
                    "FROM pg_catalog.pg_trigger t "
                    "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
                    "WHERE n.nspname = 'public' AND c.relname = 'agent_run_events' "
                    "AND t.tgname = 'trg_agent_run_event_metadata_guard' "
                    "AND NOT t.tgisinternal"
                )
                trace_metadata_guard = cur.fetchone()
                metadata_guard_source = (
                    trace_metadata_guard[12] if trace_metadata_guard else ""
                )
                expected_metadata_guard_source = (
                    expected_m24_trace_metadata_guard_source(self.runtime_role)
                )
                if (
                    not trace_metadata_guard
                    or trace_metadata_guard[0] not in {"O", "A"}
                    or int(trace_metadata_guard[1]) != 23
                    or list(trace_metadata_guard[2] or []) != ["metadata_json"]
                    or trace_metadata_guard[3] != self.admin_role
                    or not bool(trace_metadata_guard[4])
                    or trace_metadata_guard[5] != self.admin_role
                    or list(trace_metadata_guard[6] or []) != ["search_path=pg_catalog"]
                    or bool(trace_metadata_guard[7])
                    or bool(trace_metadata_guard[8])
                    or trace_metadata_guard[9] != "synapse_validate_agent_run_event_metadata"
                    or not bool(trace_metadata_guard[10])
                    or trace_metadata_guard[11] != ""
                    or not bool(trace_metadata_guard[13])
                    or str(metadata_guard_source).strip() != expected_metadata_guard_source
                ):
                    raise RuntimeError(
                        "Security violation: schema v24 trace metadata guard must be "
                        "enabled on agent_run_events, migration-owned, fixed-search-path, "
                        "runtime/PUBLIC-inaccessible, and enforce signed tenant/evidence checks."
                    )

                for receipt_table, required_privileges, forbidden_privileges in (
                    ("erasure_receipt_heads", ("SELECT", "INSERT"),
                     ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")),
                    ("erasure_receipts", ("SELECT", "INSERT"),
                     ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")),
                    ("subject_erasure_tombstones", ("SELECT", "INSERT"),
                     ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")),
                    ("subject_ref_key_bindings", ("SELECT", "INSERT"),
                     ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")),
                ):
                    for privilege in required_privileges:
                        cur.execute(
                            "SELECT pg_catalog.has_table_privilege(current_user, %s, %s)",
                            (f"public.{receipt_table}", privilege),
                        )
                        privilege_row = cur.fetchone()
                        if not privilege_row or not bool(privilege_row[0]):
                            raise RuntimeError(
                                f"Security configuration incomplete: runtime role lacks {privilege} "
                                f"on public.{receipt_table}; rerun database role provisioning."
                            )
                    for privilege in forbidden_privileges:
                        cur.execute(
                            "SELECT pg_catalog.has_table_privilege(current_user, %s, %s)",
                            (f"public.{receipt_table}", privilege),
                        )
                        privilege_row = cur.fetchone()
                        if privilege_row and bool(privilege_row[0]):
                            raise RuntimeError(
                                f"Security violation: runtime role must not hold {privilege} "
                                f"on public.{receipt_table}."
                            )

                # Verify the verifier itself: SECURITY DEFINER, owned by
                # the configured migration role, fixed search_path, and no
                # direct access to the private HMAC key from this runtime login.
                self._tenant_context_hmac_key()
                cur.execute(
                    "SELECT p.prosecdef, pg_get_userbyid(p.proowner), p.proconfig, "
                    "EXISTS (SELECT 1 FROM pg_catalog.aclexplode(COALESCE(p.proacl, "
                    "pg_catalog.acldefault('f', p.proowner))) acl "
                    "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'), "
                    "pg_catalog.has_schema_privilege(current_user, private_ns.oid, 'USAGE'), "
                    "pg_catalog.has_table_privilege(current_user, key_table.oid, 'SELECT'), "
                    "pg_catalog.has_function_privilege(current_user, 'public.synapse_tenant_context_valid(text)', 'EXECUTE') "
                    "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                    "CROSS JOIN pg_namespace private_ns "
                    "JOIN pg_class key_table ON key_table.relnamespace = private_ns.oid "
                    "AND key_table.relname = 'tenant_context_keys' AND key_table.relkind = 'r' "
                    "WHERE n.nspname = 'public' AND p.proname = 'synapse_tenant_context_valid' "
                    "AND private_ns.nspname = 'synapse_private' "
                    "AND pg_catalog.pg_get_function_identity_arguments(p.oid) = 'p_tenant_id text'"
                )
                verifier = cur.fetchone()
                verifier_config = verifier[2] if verifier else None
                if (
                    not verifier or not bool(verifier[0])
                    or verifier[1] != self.admin_role
                    or list(verifier_config or []) != ["search_path=pg_catalog"]
                    or bool(verifier[3]) or bool(verifier[4]) or bool(verifier[5])
                    or not bool(verifier[6])
                ):
                    raise RuntimeError(
                        "Security violation: signed tenant verifier must be SECURITY DEFINER, "
                        "owned by the migration role with a fixed search_path; runtime cannot read its key."
                    )

                cur.execute(
                    """
                    SELECT r.rolsuper, r.rolbypassrls, t.tableowner, current_user,
                           has_database_privilege(current_user, current_database(), 'CREATE')
                    FROM pg_roles r
                    CROSS JOIN (
                        SELECT tableowner FROM pg_tables WHERE schemaname = 'public' AND tablename = 'memories'
                    ) t
                    WHERE r.rolname = current_user;
                    """
                )
                res = cur.fetchone()
                if res:
                    is_super = res[0] if isinstance(res, (tuple, list)) else res.get("rolsuper")
                    has_bypassrls = res[1] if isinstance(res, (tuple, list)) else res.get("rolbypassrls")
                    owner = res[2] if isinstance(res, (tuple, list)) else res.get("tableowner")
                    curr_user = res[3] if isinstance(res, (tuple, list)) else res.get("current_user")
                    has_database_create = (
                        res[4] if isinstance(res, (tuple, list))
                        else res.get("has_database_privilege")
                    )
                    if is_super:
                        raise RuntimeError(f"Security violation: runtime connection user '{curr_user}' is a SUPERUSER.")
                    if has_bypassrls:
                        raise RuntimeError(f"Security violation: runtime connection user '{curr_user}' has BYPASSRLS privilege.")
                    if owner == curr_user:
                        raise RuntimeError(f"Security violation: runtime connection user '{curr_user}' owns table 'memories'.")
                    if curr_user == self.admin_role:
                        raise RuntimeError(f"Security violation: runtime connections must not use admin role '{curr_user}'.")
                    if has_database_create:
                        raise RuntimeError(
                            f"Security violation: runtime connection user '{curr_user}' "
                            "must not have CREATE on the current database."
                        )
        finally:
            self._return_connection(conn)

    def _apply_rls_policy(self, cur: Any) -> None:
        """Applies or updates the row-level security policy idempotently.

        Every tenant policy calls the database-owned signed-context verifier.
        A caller-controlled app.current_tenant GUC is not an identity; the
        HMAC assertion binds tenant, database, authenticated login, backend PID
        and transaction ID. Intentional unscoped access is restricted to the
        configured migration/admin login plus the explicit bypass flag.
        """
        cur.execute("ALTER TABLE public.memories ENABLE ROW LEVEL SECURITY;")
        cur.execute("ALTER TABLE public.memories FORCE ROW LEVEL SECURITY;")
        cur.execute("DROP POLICY IF EXISTS tenant_isolation_policy ON public.memories;")
        cur.execute(
            "CREATE POLICY tenant_isolation_policy ON public.memories FOR ALL "
            "USING (public.synapse_tenant_context_valid(tenant_id)) "
            "WITH CHECK (public.synapse_tenant_context_valid(tenant_id))"
        )

    def _vector_distance_sql(self, placeholder: str = "%s") -> str:
        """Return cosine-distance SQL that matches the configured HNSW index.

        pgvector's standard ``vector`` HNSW operator class supports at most
        2,000 dimensions. For wider embeddings, both the index and query use an
        explicit half-precision expression; returned stored vectors remain full
        precision and can still be used for reranking when desired.
        """
        if self.dimension > 2000:
            return f"embedding <=> {placeholder}::halfvec({self.dimension})"
        return f"embedding <=> {placeholder}::vector"

    def _hnsw_index_is_compatible(self, cur: Any) -> bool:
        """Return whether the named HNSW index covers the exact embedding column."""
        cur.execute(
            """
            SELECT
                am.amname AS access_method,
                i.indisvalid AS is_valid,
                i.indisready AS is_ready,
                i.indnkeyatts AS key_count,
                i.indnatts AS total_count,
                i.indpred IS NULL AS is_unconditional,
                opc.opcname AS operator_class,
                pg_get_indexdef(i.indexrelid, 1, true) AS indexed_expression
            FROM pg_index i
            JOIN pg_class idx ON idx.oid = i.indexrelid
            JOIN pg_namespace idx_ns ON idx_ns.oid = idx.relnamespace
            JOIN pg_class tbl ON tbl.oid = i.indrelid
            JOIN pg_namespace tbl_ns ON tbl_ns.oid = tbl.relnamespace
            JOIN pg_am am ON am.oid = idx.relam
            JOIN pg_opclass opc ON opc.oid = i.indclass[0]
            WHERE idx_ns.nspname = 'public'
              AND idx.relname = 'idx_memories_hnsw'
              AND tbl_ns.nspname = 'public'
              AND tbl.relname = 'memories'
            """
        )
        row = cur.fetchone()
        if row is None:
            return False

        if hasattr(row, "keys"):
            values = {key: row[key] for key in row.keys()}
        else:
            values = {
                "access_method": row[0],
                "is_valid": row[1],
                "is_ready": row[2],
                "key_count": row[3],
                "total_count": row[4],
                "is_unconditional": row[5],
                "operator_class": row[6],
                "indexed_expression": row[7],
            }
        expected_opclass = (
            "halfvec_cosine_ops" if self.dimension > 2000 else "vector_cosine_ops"
        )
        # Above 2,000 dimensions the column itself is halfvec, so index it directly.
        expected_expression = "embedding"

        def normalize(value):
            return re.sub(r"[\s()\"]+", "", str(value or "")).lower()

        return bool(
            values.get("access_method") == "hnsw"
            and values.get("is_valid")
            and values.get("is_ready")
            and int(values.get("key_count") or 0) == 1
            and int(values.get("total_count") or 0) == 1
            and values.get("is_unconditional")
            and values.get("operator_class") == expected_opclass
            and normalize(values.get("indexed_expression")) == normalize(expected_expression)
        )

    def _hnsw_index_sql(self) -> str:
        """DDL for an HNSW index supported by the configured vector width."""
        if self.dimension > 2000:
            expression = "embedding halfvec_cosine_ops"
        else:
            expression = "embedding vector_cosine_ops"
        return (
            "CREATE INDEX IF NOT EXISTS idx_memories_hnsw "
            f"ON memories USING hnsw ({expression}) "
            f"WITH (m = {self.m}, ef_construction = {self.ef_construction});"
        )

    def _initialize_database(self) -> None:
        if not self._connected or not HAS_PSYCOPG2:
            return
        must_fail_closed = (
            self.fail_closed
            or os.environ.get("NODE_ENV", "").strip().lower() == "production"
        )
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                if must_fail_closed:
                    # Do not trust current_user alone: a privileged login can use
                    # startup role options (or SET ROLE) to appear as the migration
                    # role while retaining the authenticated session_user privileges.
                    cur.execute(
                        "SELECT session_user, current_user, r.rolsuper, r.rolbypassrls, "
                        "r.rolcreaterole, r.rolcreatedb, r.rolcanlogin, r.rolinherit, "
                        "r.rolreplication, "
                        "COALESCE(ARRAY(SELECT granted.rolname "
                        "FROM pg_catalog.pg_auth_members membership "
                        "JOIN pg_catalog.pg_roles granted ON granted.oid = membership.roleid "
                        "WHERE membership.member = r.oid ORDER BY granted.rolname), "
                        "ARRAY[]::name[]) AS memberships "
                        "FROM pg_catalog.pg_roles r WHERE r.rolname = current_user;"
                    )
                    identity = cur.fetchone()
                    if hasattr(identity, "keys"):
                        identity_values = {
                            "session_user": identity.get("session_user"),
                            "current_user": identity.get("current_user"),
                            "rolsuper": identity.get("rolsuper"),
                            "rolbypassrls": identity.get("rolbypassrls"),
                            "rolcreaterole": identity.get("rolcreaterole"),
                            "rolcreatedb": identity.get("rolcreatedb"),
                            "rolcanlogin": identity.get("rolcanlogin"),
                            "rolinherit": identity.get("rolinherit"),
                            "rolreplication": identity.get("rolreplication"),
                            "memberships": identity.get("memberships"),
                        }
                    else:
                        values = identity if identity else (None,) * 10
                        identity_values = dict(zip(
                            (
                                "session_user", "current_user", "rolsuper",
                                "rolbypassrls", "rolcreaterole", "rolcreatedb",
                                "rolcanlogin", "rolinherit", "rolreplication",
                                "memberships",
                            ),
                            values,
                        ))
                    if (
                        identity is None
                        or identity_values["session_user"] != self.admin_role
                        or identity_values["current_user"] != self.admin_role
                    ):
                        raise RuntimeError(
                            "Security violation: schema initialization must authenticate "
                            "directly as the configured migration role; session_user and "
                            "current_user must both equal " + repr(self.admin_role) + "."
                        )
                    role_checks = (
                        ("SUPERUSER", identity_values["rolsuper"], False),
                        ("BYPASSRLS", identity_values["rolbypassrls"], False),
                        ("CREATEROLE", identity_values["rolcreaterole"], False),
                        ("CREATEDB", identity_values["rolcreatedb"], False),
                        ("LOGIN", identity_values["rolcanlogin"], True),
                        ("NOINHERIT", identity_values["rolinherit"], False),
                        ("NOREPLICATION", identity_values["rolreplication"], False),
                    )
                    unsafe = [name for name, actual, expected in role_checks if actual is not expected]
                    if unsafe or identity_values["memberships"]:
                        raise RuntimeError(
                            "Security violation: configured migration role violates the "
                            "least-privilege contract: " + ", ".join(unsafe or ["role membership"]) + "."
                        )

                # 1. Enable extensions. On a least-privilege migration role these
                # may already be installed by a DBA; CREATE EXTENSION needs
                # superuser for non-trusted extensions, so treat it as deferrable
                # rather than fatal (mirrors the FTS block below).
                try:
                    cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")
                    cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm;")
                    cur.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto;")
                except Exception as ext_err:
                    logger.warning(
                        "Extension initialization deferred (install `vector`, `pg_trgm` "
                        "and `pgcrypto` as a DBA if this role lacks CREATE EXTENSION): %s",
                        ext_err,
                    )
                    conn.rollback()

                # 2. Main cognitive memories table with tenant_id
                cur.execute(f"""
                    CREATE TABLE IF NOT EXISTS memories (
                        id VARCHAR(128) PRIMARY KEY,
                        tenant_id VARCHAR(128) NOT NULL DEFAULT 'default',
                        content TEXT NOT NULL,
                        category VARCHAR(64) NOT NULL,
                        confidence REAL NOT NULL,
                        created_at DOUBLE PRECISION NOT NULL,
                        last_accessed_at DOUBLE PRECISION NOT NULL,
                        access_count INTEGER NOT NULL DEFAULT 0,
                        token_cost INTEGER NOT NULL DEFAULT 0,
                        feedback_multiplier REAL NOT NULL DEFAULT 1.0,
                        supersedes VARCHAR(128),
                        superseded_by VARCHAR(128),
                        source_type VARCHAR(64) NOT NULL DEFAULT 'unspecified',
                        source_id VARCHAR(256),
                        observed_at DOUBLE PRECISION,
                        valid_from DOUBLE PRECISION,
                        valid_until DOUBLE PRECISION,
                        trust_level VARCHAR(32) NOT NULL DEFAULT 'unverified',
                        supersession_reason VARCHAR(128),
                        retracted_at DOUBLE PRECISION,
                        retraction_reason VARCHAR(128),
                        embedding {"halfvec" if self.dimension > 2000 else "vector"}({self.dimension})
                    );
                """)

                # 3. Column migration if table already exists
                cur.execute("""
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1 FROM information_schema.columns
                            WHERE table_name='memories' AND column_name='tenant_id'
                        ) THEN
                            ALTER TABLE memories ADD COLUMN tenant_id VARCHAR(128) NOT NULL DEFAULT 'default';
                        END IF;
                    END $$;
                """)

                # 3a. Supersession chain columns (deduplication lineage)
                cur.execute("""
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1 FROM information_schema.columns
                            WHERE table_name='memories' AND column_name='supersedes'
                        ) THEN
                            ALTER TABLE memories ADD COLUMN supersedes VARCHAR(128);
                        END IF;
                        IF NOT EXISTS (
                            SELECT 1 FROM information_schema.columns
                            WHERE table_name='memories' AND column_name='superseded_by'
                        ) THEN
                            ALTER TABLE memories ADD COLUMN superseded_by VARCHAR(128);
                        END IF;
                    END $$;
                """)

                # 3b. Refuse an implicit model-width migration. PostgreSQL's
                # atttypmod for pgvector includes an internal offset; compare the
                # actual formatted type (vector(3072)), never the raw catalog value.
                cur.execute(
                    "SELECT format_type(a.atttypid, a.atttypmod) "
                    "FROM pg_attribute a "
                    "WHERE a.attrelid = 'memories'::regclass "
                    "AND a.attname = 'embedding' AND NOT a.attisdropped;"
                )
                type_row = cur.fetchone()
                type_name = (
                    type_row[0] if isinstance(type_row, (tuple, list))
                    else (type_row.get("format_type") if type_row else None)
                ) if type_row else None
                type_match = re.fullmatch(
                    r"(vector|halfvec)(?:\((\d+)\))?", str(type_name or "")
                )
                if not type_match:
                    raise RuntimeError(
                        "Unsupported PostgreSQL memories.embedding type "
                        + repr(type_name)
                        + "; expected vector, vector(N), halfvec, or halfvec(N)."
                    )
                current_kind = type_match.group(1)
                current_dim = int(type_match.group(2)) if type_match.group(2) else None
                expected_kind = "halfvec" if self.dimension > 2000 else "vector"
                if current_dim != self.dimension or current_kind != expected_kind:
                    # pgvector exposes vector_dims() for both vector and halfvec.
                    cur.execute(
                        "SELECT COUNT(*) FROM memories WHERE embedding IS NOT NULL "
                        "AND vector_dims(embedding) <> %s;",
                        (self.dimension,),
                    )
                    incompatible = int(cur.fetchone()[0])
                    if incompatible:
                        raise RuntimeError(
                            f"Embedding dimension migration blocked: the column is {type_name}, "
                            f"the configured provider is {self.dimension}-d, and {incompatible} rows "
                            "still contain vectors of a different width. Do not cast old embeddings; "
                            "run a deliberate re-embedding migration before switching providers."
                        )
                    cur.execute("DROP INDEX IF EXISTS idx_memories_hnsw;")
                    target_type = "halfvec" if self.dimension > 2000 else "vector"
                    cur.execute(
                        f"ALTER TABLE memories ALTER COLUMN embedding TYPE "
                        f"{target_type}({self.dimension});"
                    )

                # 4. HNSW vector index. Validate the exact indexed expression,
                # operator class, access method and validity; a substring match can
                # accept an unusable subvector/partial index.
                if not self._hnsw_index_is_compatible(cur):
                    cur.execute("DROP INDEX IF EXISTS idx_memories_hnsw;")
                    cur.execute(self._hnsw_index_sql())

                # 5. Relational and tenant indexes
                cur.execute("CREATE INDEX IF NOT EXISTS idx_memories_tenant ON memories(tenant_id);")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_memories_tenant_cat ON memories(tenant_id, category);")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_memories_cat ON memories(category);")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_memories_created ON memories(created_at DESC);")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_memories_access ON memories(last_accessed_at DESC);")

                # 5b. Combined protection: `content` holds Fernet ciphertext;
                # `content_plain` is the searchable projection feeding the
                # tsvector index. Threat model: volume/database encryption
                # protects everything at rest; field encryption protects the
                # authoritative content column. Embeddings + tsvector remain
                # readable derivatives by design (required for HNSW + BM25).
                try:
                    cur.execute("""
                        DO $$
                        BEGIN
                            IF NOT EXISTS (
                                SELECT 1 FROM information_schema.columns
                                WHERE table_name='memories' AND column_name='content_plain'
                            ) THEN
                                ALTER TABLE memories ADD COLUMN content_plain TEXT NOT NULL DEFAULT '';
                            END IF;
                        END $$;
                    """)
                    cur.execute("""
                        DO $$
                        BEGIN
                            IF NOT EXISTS (
                                SELECT 1 FROM information_schema.columns
                                WHERE table_name='memories' AND column_name='search_vector'
                            ) THEN
                                ALTER TABLE memories
                                ADD COLUMN search_vector tsvector
                                GENERATED ALWAYS AS (to_tsvector('english', content_plain)) STORED;
                            END IF;
                        END $$;
                    """)
                    cur.execute("""
                        CREATE INDEX IF NOT EXISTS idx_memories_search_vector
                        ON memories USING GIN(search_vector);
                    """)
                except Exception as fts_err:
                    logger.warning("Full-Text Search column initialization deferred error=%s", _safe_database_error_label(fts_err))

                # 6. Private tenant-context HMAC key store. The forward
                # migration v13 installs the SECURITY DEFINER verifier and
                # replaces every legacy GUC-only RLS policy before startup.
                self._ensure_tenant_context_key_store(cur)
                conn.commit()
        except Exception as e:
            conn.rollback()
            if must_fail_closed:
                raise RuntimeError(
                    "PostgreSQL/pgvector initialization failed; inspect sanitized server logs."
                ) from None
            logger.warning(
                "PostgreSQL initialization failed; using fallback mode error=%s",
                _safe_database_error_label(e),
            )
        finally:
            self._return_connection(conn)

        # Apply forward-only schema migrations (embedding_dimension / model_version
        # + migration ledger). Versioned + idempotent across restarts.
        try:
            from synapse_memory.core.migrations import run_migrations
            run_migrations(
                self._get_connection,
                is_postgres=True,
                fail_closed=must_fail_closed,
                owns_connection=False,
                admin_role=self.admin_role,
                runtime_role=self.runtime_role,
            )
        except Exception as mig_err:
            error_label = _safe_database_error_label(mig_err)
            logger.error("Schema migration failed error=%s", error_label)
            if must_fail_closed:
                # Never surface migration-driver details: they may contain DSNs,
                # SQL, schema data, or credentials.
                raise RuntimeError(
                    "Schema migrations failed; inspect sanitized server logs."
                ) from None
            logger.warning(
                "Schema migrations deferred error=%s", error_label
            )

    def _handle_db_error(self, operation: str, error: Exception) -> None:
        error_type = type(error).__name__
        if self.fail_closed:
            raise RuntimeError(
                f"PostgreSQL operation failed: {operation} (error_type={error_type})."
            ) from None
        logger.error(
            "PostgreSQL operation failed: %s error_type=%s",
            operation,
            error_type,
        )

    def _encrypt_field(self, plaintext: str) -> str:
        try:
            return self.encryption_provider.encrypt(plaintext)
        except Exception as exc:
            logger.error(
                "Field encryption failed error_type=%s", type(exc).__name__
            )
            raise RuntimeError("Field encryption failed.") from None

    def _decrypt_field(self, ciphertext: str) -> str:
        try:
            return self.encryption_provider.decrypt(ciphertext)
        except Exception:
            logger.error("Field decryption failed (wrong key or corrupt payload).")
            raise RuntimeError(
                "Field decryption failed: wrong key or corrupt payload."
            ) from None

    def _decrypt_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        mem = dict(row)
        content = mem.get("content")
        if isinstance(content, str) and content:
            try:
                mem["content"] = self._decrypt_field(content)
            except Exception:
                # Fail safe: do not return ciphertext as if it were plaintext.
                raise
        if isinstance(mem.get("embedding"), str):
            try:
                mem["embedding"] = json.loads(mem["embedding"])
            except Exception:
                pass
        mem.pop("search_vector", None)
        return mem

    def _get_connection(self) -> Any:
        with self._pool_lock:
            active_pool = self._pool
            if active_pool is not None:
                conn = active_pool.getconn()
                self._pool_connection_owners[id(conn)] = active_pool
                return conn
        if psycopg2 is not None:
            # Retired pool instances are not reused; preserve PostgreSQL/RLS
            # semantics by opening a one-shot direct connection.
            return psycopg2.connect(self.connection_string, connect_timeout=5)
        raise RuntimeError("psycopg2 driver not installed.")

    def _retire_connection_pool(self, pool_ref: Any, conn: Any) -> None:
        # Called under _pool_lock. Detach before cleanup so new requests cannot
        # borrow from a pool with potentially stale checkout bookkeeping.
        if self._pool is pool_ref:
            self._pool = None
        for connection_id, owner in list(self._pool_connection_owners.items()):
            if owner is pool_ref:
                self._pool_connection_owners.pop(connection_id, None)
        try:
            # closeall() clears psycopg2's idle and checked-out maps.
            # The failed pool object is permanently retired after this call.
            pool_ref.closeall()
        except Exception as exc:
            logger.warning(
                "Failed to close retired PostgreSQL memory pool (error_type=%s)",
                type(exc).__name__,
            )
        try:
            conn.close()
        except Exception:
            pass

    def _return_connection(self, conn: Any) -> None:
        with self._pool_lock:
            active_pool = self._pool
            if active_pool is None:
                # Direct connections and leases from retired pools cannot be
                # returned to the active pool.
                try:
                    conn.close()
                except Exception:
                    pass
                return
            pool_owner = self._pool_connection_owners.pop(id(conn), None)
            if pool_owner is not active_pool:
                try:
                    conn.close()
                except Exception:
                    pass
                return
            try:
                # Reset SET LOCAL tenant context and aborted transactions before reuse.
                conn.rollback()
            except Exception as exc:
                logger.warning(
                    "Discarding PostgreSQL connection after rollback failure (%s)",
                    type(exc).__name__,
                )
                try:
                    active_pool.putconn(conn, close=True)
                except Exception as discard_exc:
                    logger.warning(
                        "Failed to discard PostgreSQL connection (error_type=%s)",
                        type(discard_exc).__name__,
                    )
                    self._retire_connection_pool(active_pool, conn)
                return
            try:
                active_pool.putconn(conn)
            except Exception as exc:
                logger.warning(
                    "Failed to return PostgreSQL connection (error_type=%s)",
                    type(exc).__name__,
                )
                self._retire_connection_pool(active_pool, conn)

    @staticmethod
    def _tenant_context_hmac_key() -> bytes:
        """Load the 256-bit application/database tenant-context key."""
        raw = os.environ.get("SYNAPSE_TENANT_CONTEXT_HMAC_KEY", "").strip()
        if not re.fullmatch(r"[0-9a-fA-F]{64}", raw):
            raise RuntimeError(
                "SYNAPSE_TENANT_CONTEXT_HMAC_KEY must be exactly 64 hexadecimal characters "
                "(32 random bytes); tenant-scoped PostgreSQL access is disabled without it."
            )
        return bytes.fromhex(raw)

    def _ensure_tenant_context_key_store(self, cur: Any) -> None:
        """Create the private key store on first bootstrap, never silently rotate it."""
        key = self._tenant_context_hmac_key()
        cur.execute("CREATE SCHEMA IF NOT EXISTS synapse_private")
        cur.execute("REVOKE ALL ON SCHEMA synapse_private FROM PUBLIC")
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS synapse_private.tenant_context_keys (
                singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton IS TRUE),
                hmac_key BYTEA NOT NULL CHECK (octet_length(hmac_key) = 32),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        cur.execute("REVOKE ALL ON TABLE synapse_private.tenant_context_keys FROM PUBLIC")
        cur.execute(
            "INSERT INTO synapse_private.tenant_context_keys (singleton, hmac_key) "
            "VALUES (TRUE, %s) ON CONFLICT (singleton) DO NOTHING",
            (key,),
        )
        cur.execute(
            "SELECT hmac_key FROM synapse_private.tenant_context_keys WHERE singleton = TRUE"
        )
        row = cur.fetchone()
        if not row or bytes(row[0]) != key:
            raise RuntimeError(
                "configured tenant-context HMAC key does not match the database key store; "
                "coordinate key rotation across all application instances and the database."
            )
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (self.runtime_role,))
        if cur.fetchone() and self.runtime_role != self._connection_login(cur):
            runtime_ident = '"' + self.runtime_role.replace('"', '""') + '"'
            cur.execute("REVOKE ALL ON SCHEMA synapse_private FROM " + runtime_ident)
            cur.execute(
                "REVOKE ALL ON TABLE synapse_private.tenant_context_keys FROM " + runtime_ident
            )

    @staticmethod
    def _connection_login(cur: Any) -> str:
        cur.execute("SELECT session_user")
        row = cur.fetchone()
        return str(row[0]) if row else ""

    def _set_tenant_context(self, cur: Any, tenant_id: Optional[str]) -> None:
        """Set tenant GUCs with a backend-bound HMAC assertion.

        Custom PostgreSQL GUCs are caller-controlled. RLS therefore validates
        this HMAC using a database-owned secret, binding it to the tenant,
        database, authenticated login and current backend PID.
        """
        if tenant_id is None or tenant_id == "*":
            cur.execute(
                "SELECT set_config('app.current_tenant', '', true), "
                "set_config('app.tenant_context_signature', '', true), "
                "set_config('app.admin_bypass_rls', 'on', true)"
            )
            return
        if not isinstance(tenant_id, str):
            raise ValueError("tenant_id must be a string")
        # An empty tenant is an intentionally unscoped-to-nothing request. Set
        # an unsigned empty context with bypass disabled before applying the
        # normal tenant identifier validator; this makes the safe path reachable.
        if tenant_id == "":
            cur.execute(
                "SELECT set_config('app.current_tenant', '', true), "
                "set_config('app.tenant_context_signature', '', true), "
                "set_config('app.admin_bypass_rls', 'off', true)"
            )
            return
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", tenant_id):
            raise ValueError(
                "tenant_id must match [A-Za-z0-9_.-] and be 1–128 characters"
            )

        key = self._tenant_context_hmac_key()
        cur.execute(
            "SELECT pg_backend_pid() AS backend_pid, "
            "session_user AS session_user, "
            "current_database() AS database_name, "
            "pg_current_xact_id()::text AS transaction_id"
        )
        row = cur.fetchone()
        if not row:
            raise RuntimeError("could not resolve PostgreSQL backend identity for tenant context")
        if hasattr(row, "keys"):
            backend_pid = row["backend_pid"]
            session_user = row["session_user"]
            database_name = row["database_name"]
            transaction_id = row["transaction_id"]
        else:
            backend_pid, session_user, database_name, transaction_id = row
        message = "\n".join((
            "synapse-memory-tenant-v2",
            str(database_name),
            str(session_user),
            str(backend_pid),
            str(transaction_id),
            tenant_id,
        )).encode("utf-8")
        signature = hmac.new(key, message, hashlib.sha256).hexdigest()
        cur.execute(
            "SELECT set_config('app.current_tenant', %s, true), "
            "set_config('app.tenant_context_signature', %s, true), "
            "set_config('app.admin_bypass_rls', 'off', true)",
            (tenant_id, signature),
        )

    def _set_subject_erasure_delete_context(
        self, cur: Any, tenant_id: str, subject_refs: Sequence[str]
    ) -> None:
        """Set a transaction-bound HMAC capability for attributed-row DELETE triggers.

        The GUCs are caller-controlled and are not trusted by themselves. The
        database trigger verifies this domain-separated signature against the
        private key store, binding it to this login, backend and transaction.
        """
        if not isinstance(tenant_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", tenant_id):
            raise ValueError("tenant_id is invalid for subject-erasure authorization")
        if not subject_refs or any(
            not isinstance(ref, str)
            or re.fullmatch(r"[A-Za-z0-9_-]{1,32}:[a-f0-9]{64}", ref) is None
            for ref in subject_refs
        ):
            raise ValueError("subject references are invalid for erasure authorization")
        canonical_refs = sorted(set(subject_refs))
        if len(canonical_refs) != len(subject_refs):
            raise ValueError("subject references must be unique for erasure authorization")

        cur.execute(
            "SELECT pg_backend_pid() AS backend_pid, "
            "session_user AS session_user, "
            "current_database() AS database_name, "
            "pg_current_xact_id()::text AS transaction_id"
        )
        row = cur.fetchone()
        if not row:
            raise RuntimeError("could not resolve PostgreSQL identity for subject-erasure authorization")
        if hasattr(row, "keys"):
            backend_pid = row["backend_pid"]
            session_user = row["session_user"]
            database_name = row["database_name"]
            transaction_id = row["transaction_id"]
        else:
            backend_pid, session_user, database_name, transaction_id = row
        refs_text = "\n".join(canonical_refs)
        fields = (
            "synapse-memory-subject-erasure-delete-v1",
            str(database_name),
            str(session_user),
            str(backend_pid),
            str(transaction_id),
            tenant_id,
            refs_text,
        )
        message = "".join(
            f"{len(field.encode('utf-8'))}:{field}" for field in fields
        ).encode("utf-8")
        signature = hmac.new(
            self._tenant_context_hmac_key(), message, hashlib.sha256
        ).hexdigest()
        cur.execute(
            "SELECT set_config('app.subject_erasure_tenant', %s, true), "
            "set_config('app.subject_erasure_subject_refs', %s, true), "
            "set_config('app.subject_erasure_signature', %s, true)",
            (tenant_id, refs_text, signature),
        )

    def _set_subject_attribution_insert_context(
        self, cur: Any, tenant_id: str, subject_ref: str, tombstone_ref: str
    ) -> None:
        """Authorize one attributed INSERT for this backend and transaction."""
        if not isinstance(tenant_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", tenant_id):
            raise ValueError("tenant_id is invalid for subject-attribution authorization")
        if not isinstance(subject_ref, str) or re.fullmatch(
            r"[A-Za-z0-9_-]{1,32}:[a-f0-9]{64}", subject_ref
        ) is None:
            raise ValueError("subject_ref is invalid for subject-attribution authorization")
        if not isinstance(tombstone_ref, str) or re.fullmatch(
            r"t1:[a-f0-9]{64}", tombstone_ref
        ) is None:
            raise ValueError("tombstone_ref is invalid for subject-attribution authorization")

        cur.execute(
            "SELECT pg_backend_pid() AS backend_pid, session_user AS session_user, "
            "current_database() AS database_name, pg_current_xact_id()::text AS transaction_id"
        )
        row = cur.fetchone()
        if not row:
            raise RuntimeError("could not resolve PostgreSQL identity for subject-attribution authorization")
        if hasattr(row, "keys"):
            backend_pid = row["backend_pid"]
            session_user = row["session_user"]
            database_name = row["database_name"]
            transaction_id = row["transaction_id"]
        else:
            backend_pid, session_user, database_name, transaction_id = row
        fields = (
            "synapse-memory-subject-attribution-insert-v1",
            str(database_name),
            str(session_user),
            str(backend_pid),
            str(transaction_id),
            tenant_id,
            subject_ref,
            tombstone_ref,
        )
        message = "".join(
            f"{len(field.encode('utf-8'))}:{field}" for field in fields
        ).encode("utf-8")
        signature = hmac.new(
            self._tenant_context_hmac_key(), message, hashlib.sha256
        ).hexdigest()
        cur.execute(
            "SELECT set_config('app.subject_attribution_tenant', %s, true), "
            "set_config('app.subject_attribution_subject_ref', %s, true), "
            "set_config('app.subject_attribution_tombstone_ref', %s, true), "
            "set_config('app.subject_attribution_signature', %s, true)",
            (tenant_id, subject_ref, tombstone_ref, signature),
        )

    @staticmethod
    def _fallback_tenant_matches(memory: Dict[str, Any], tenant_id: Optional[str]) -> bool:
        """Apply the same explicit tenant filter to offline cache operations."""
        return tenant_id is None or tenant_id == "*" or memory.get("tenant_id") == tenant_id

    def _cache_fallback(self, memory: Dict[str, Any]) -> None:
        """Bounded insert into the offline fallback cache without cross-tenant ID replacement."""
        existing = self._fallback_cache.get(memory["id"])
        if existing is not None and existing.get("tenant_id") != memory.get("tenant_id"):
            raise RuntimeError("memory_id_conflict")
        if len(self._fallback_cache) >= _FALLBACK_CACHE_MAX and existing is None:
            overflow = len(self._fallback_cache) - _FALLBACK_CACHE_MAX + 1
            for key in list(self._fallback_cache.keys())[:overflow]:
                del self._fallback_cache[key]
        self._fallback_cache[memory["id"]] = memory

    def insert_memory(self, memory: Dict[str, Any]) -> None:
        """Inserts memory with embedding vector into pgvector table with tenant isolation.

        Combined protection: `content` stores Fernet ciphertext;
        `content_plain` stores the searchable projection for tsvector/BM25.
        """
        tenant_id = memory.get("tenant_id")
        if tenant_id is None:
            tenant_id = memory.get("tenantId")
        if tenant_id is None:
            tenant_id = "default"
        if not isinstance(tenant_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", tenant_id):
            raise ValueError("tenant_id must match [A-Za-z0-9_.-] and be 1-128 characters")
        lineage_refs = []
        for lineage_field in ("supersedes", "superseded_by"):
            lineage_id = memory.get(lineage_field)
            if lineage_id is None:
                continue
            if (
                not isinstance(lineage_id, str)
                or re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", lineage_id) is None
            ):
                raise ValueError(f"{lineage_field} must be a safe memory identifier")
            if lineage_id == memory.get("id"):
                raise ValueError(f"{lineage_field} cannot reference the memory itself")
            lineage_refs.append(lineage_id)

        subject_ref = memory.get("subject_ref")
        tombstone_ref = memory.get("tombstone_ref")
        require_attribution_value = (
            os.environ.get("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION", "false")
            .strip().lower()
        )
        if require_attribution_value not in {
            "", "0", "1", "false", "true", "no", "yes", "off", "on"
        }:
            raise ValueError("SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION must be a boolean value")
        require_attribution = require_attribution_value in {"1", "true", "yes", "on"}
        if require_attribution and (subject_ref is None or tombstone_ref is None):
            raise ValueError(
                "subject_ref and tombstone_ref are required because subject attribution is enforced"
            )
        if (subject_ref is None) != (tombstone_ref is None):
            raise ValueError("subject_ref and tombstone_ref must be supplied together")
        if subject_ref is not None and (
            not isinstance(subject_ref, str)
            or re.fullmatch(r"[A-Za-z0-9_-]{1,32}:[a-f0-9]{64}", subject_ref) is None
        ):
            raise ValueError("subject_ref must be a versioned HMAC reference")
        if tombstone_ref is not None and (
            not isinstance(tombstone_ref, str)
            or re.fullmatch(r"t1:[a-f0-9]{64}", tombstone_ref) is None
        ):
            raise ValueError("tombstone_ref must be a stable HMAC erasure reference")

        if not self._connected or not HAS_PSYCOPG2:
            for lineage_id in lineage_refs:
                target = self._fallback_cache.get(lineage_id)
                if target is None or target.get("tenant_id") != tenant_id:
                    raise RuntimeError("memory_lineage_tenant_violation")
                if target.get("tombstone_ref") != tombstone_ref:
                    raise RuntimeError("memory_lineage_subject_violation")
            if subject_ref is not None:
                # A disconnected cache cannot authoritatively check the durable
                # tombstone ledger. Never accept subject-attributed writes offline.
                raise RuntimeError("subject_erasure_check_unavailable")
            # Offline/dev mode only: with no database the in-process cache IS the
            # store. Previously every insert was mirrored here even when
            # PostgreSQL was connected, keeping a second plaintext copy of the
            # content and embedding per row (F-15).
            mem_copy = memory.copy()
            mem_copy["tenant_id"] = tenant_id
            self._cache_fallback(mem_copy)
            return

        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                self._set_tenant_context(cur, tenant_id)
                if tombstone_ref is not None:
                    # Acquire the same inventory barrier as erasure BEFORE
                    # locking lineage targets. This preserves one lock order:
                    # inventory -> tombstone -> memory rows.
                    cur.execute(
                        "SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))",
                        (f"synapse-memory:subject-inventory:{tenant_id}",),
                    )
                    lock_scope = json.dumps([tenant_id, tombstone_ref], separators=(",", ":"))
                    cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                        (f"synapse-memory:tombstone:{lock_scope}",),
                    )
                    cur.execute(
                        "SELECT 1 FROM subject_erasure_tombstones "
                        "WHERE tenant_id = %s AND tombstone_ref = %s",
                        (tenant_id, tombstone_ref),
                    )
                    if cur.fetchone() is not None:
                        raise RuntimeError("subject_erased")

                # Lineage may only connect memories owned by the same subject,
                # not merely the same tenant. This prevents cross-subject
                # provenance links and makes subject erasure complete.
                for lineage_id in lineage_refs:
                    cur.execute(
                        "SELECT tombstone_ref FROM memories "
                        "WHERE id = %s AND tenant_id = %s FOR KEY SHARE",
                        (lineage_id, tenant_id),
                    )
                    lineage_target = cur.fetchone()
                    if lineage_target is None:
                        raise RuntimeError("memory_lineage_tenant_violation")
                    if lineage_target[0] != tombstone_ref:
                        raise RuntimeError("memory_lineage_subject_violation")
                if subject_ref is not None:
                    if tombstone_ref is None:
                        raise ValueError("subject_ref and tombstone_ref must be supplied together")
                    self._set_subject_attribution_insert_context(
                        cur, tenant_id, subject_ref, tombstone_ref
                    )
                emb = memory.get("embedding", [])
                if len(emb) != self.dimension:
                    raise RuntimeError(
                        f"Embedding dimension mismatch: storage is configured for "
                        f"{self.dimension}-d vectors, received {len(emb)}-d."
                    )
                emb_str = f"[{','.join(str(float(x)) for x in emb)}]" if emb else None
                plaintext = str(memory["content"])
                ciphertext = self._encrypt_field(plaintext)
                # F-05: content_plain is a PLAINTEXT search projection, not
                # encrypted data. Operators who cannot persist plaintext at rest
                # can opt out; the column is then empty and lexical/FTS search
                # finds nothing (vector search is unaffected).
                projection = searchable_projection(plaintext)
                cur.execute("""
                    INSERT INTO memories (
                        id, tenant_id, subject_ref, tombstone_ref, content, content_plain, category, confidence, created_at,
                        last_accessed_at, access_count, token_cost,
                        feedback_multiplier, embedding, embedding_dimension, model_version,
                        supersedes, superseded_by, source_type, source_id, observed_at,
                        valid_from, valid_until, trust_level, supersession_reason,
                        retracted_at, retraction_reason
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET
                        subject_ref = EXCLUDED.subject_ref,
                        tombstone_ref = EXCLUDED.tombstone_ref,
                        content = EXCLUDED.content,
                        content_plain = EXCLUDED.content_plain,
                        category = EXCLUDED.category,
                        confidence = EXCLUDED.confidence,
                        last_accessed_at = EXCLUDED.last_accessed_at,
                        access_count = EXCLUDED.access_count,
                        token_cost = EXCLUDED.token_cost,
                        feedback_multiplier = EXCLUDED.feedback_multiplier,
                        embedding = EXCLUDED.embedding,
                        embedding_dimension = EXCLUDED.embedding_dimension,
                        model_version = EXCLUDED.model_version,
                        supersedes = EXCLUDED.supersedes,
                        superseded_by = EXCLUDED.superseded_by,
                        source_type = EXCLUDED.source_type,
                        source_id = EXCLUDED.source_id,
                        observed_at = EXCLUDED.observed_at,
                        valid_from = EXCLUDED.valid_from,
                        valid_until = EXCLUDED.valid_until,
                        trust_level = EXCLUDED.trust_level,
                        supersession_reason = EXCLUDED.supersession_reason,
                        retracted_at = EXCLUDED.retracted_at,
                        retraction_reason = EXCLUDED.retraction_reason
                    WHERE memories.tenant_id = EXCLUDED.tenant_id;
                """, (
                    memory["id"],
                    tenant_id,
                    subject_ref,
                    tombstone_ref,
                    ciphertext,
                    projection,
                    memory["category"],
                    memory["confidence"],
                    memory["created_at"],
                    memory.get("last_accessed_at", time.time()),
                    memory.get("access_count", 0),
                    memory.get("token_cost", 0),
                    memory.get("feedback_multiplier", 1.0),
                    emb_str,
                    memory.get("embedding_dimension", len(emb or [])),
                    memory.get("model_version", "unknown"),
                    memory.get("supersedes"),
                    memory.get("superseded_by"),
                    memory.get("source_type", "unspecified"),
                    memory.get("source_id"),
                    memory.get("observed_at"),
                    memory.get("valid_from"),
                    memory.get("valid_until"),
                    memory.get("trust_level", "unverified"),
                    memory.get("supersession_reason"),
                    memory.get("retracted_at"),
                    memory.get("retraction_reason")
                ))
                if getattr(cur, "rowcount", 1) == 0:
                    raise RuntimeError("memory_id_conflict")
                conn.commit()
        except Exception as e:
            conn.rollback()
            if (
                isinstance(e, RuntimeError)
                and str(e) in {"memory_id_conflict", "memory_lineage_tenant_violation"}
            ):
                raise
            if getattr(e, "pgcode", None) == "42501":
                # A row-level security denial must not be swallowed by the
                # optional fail-open storage error policy.
                raise RuntimeError("tenant_isolation_violation") from None
            if tombstone_ref is not None:
                if isinstance(e, RuntimeError) and str(e) == "subject_erased":
                    raise
                # Tombstone lookup/locking failures must never degrade into a
                # successful-looking write when fail_closed is otherwise false.
                raise RuntimeError("subject_erasure_check_unavailable") from None
            self._handle_db_error("insert_memory", e)
        finally:
            self._return_connection(conn)

    def mark_superseded(self, memory_id: str, superseded_by: str, tenant_id: Optional[str] = None) -> None:
        """Stamp `superseded_by` on an old memory that a dedup MERGE replaced.

        Failure is non-fatal for ingestion (the caller guards with try/except),
        but DB errors still flow through _handle_db_error for observability.
        """
        for value, field_name in ((memory_id, "memory_id"), (superseded_by, "superseded_by")):
            if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", value) is None:
                raise ValueError(f"{field_name} must be a safe memory identifier")
        if superseded_by == memory_id:
            raise ValueError("superseded_by cannot reference the memory itself")
        cached = self._fallback_cache.get(memory_id)
        successor = self._fallback_cache.get(superseded_by)
        if (
            cached is not None
            and self._fallback_tenant_matches(cached, tenant_id)
            # Fail closed when the successor is absent from this tenant's
            # visible cache. A foreign-tenant successor is also invisible, so
            # treating None as "not foreign" would reintroduce cross-tenant links.
            and successor is not None
            and successor.get("tenant_id") == cached.get("tenant_id")
            and successor.get("tombstone_ref") == cached.get("tombstone_ref")
            and superseded_by != memory_id
        ):
            cached["superseded_by"] = superseded_by

        if not self._connected or not HAS_PSYCOPG2:
            return

        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                self._set_tenant_context(cur, tenant_id)
                # Serialize lineage changes with subject erasure's tenant-wide
                # inventory lock before touching either memory row.
                cur.execute("SELECT tenant_id FROM memories WHERE id = %s", (memory_id,))
                original_row = cur.fetchone()
                if original_row is not None:
                    lock_tenant = original_row[0]
                    cur.execute(
                        "SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))",
                        (f"synapse-memory:subject-inventory:{lock_tenant}",),
                    )
                if tenant_id is not None and tenant_id != "*":
                    cur.execute(
                        """
                        UPDATE memories AS original
                        SET superseded_by = %s
                        WHERE original.id = %s AND original.tenant_id = %s
                          AND EXISTS (
                              SELECT 1 FROM memories AS successor
                              WHERE successor.id = %s
                                AND successor.tenant_id = original.tenant_id
                                AND successor.tombstone_ref IS NOT DISTINCT FROM original.tombstone_ref
                          );
                        """,
                        (superseded_by, memory_id, tenant_id, superseded_by),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE memories AS original
                        SET superseded_by = %s
                        WHERE original.id = %s
                          AND EXISTS (
                              SELECT 1 FROM memories AS successor
                              WHERE successor.id = %s
                                AND successor.tenant_id = original.tenant_id
                                AND successor.tombstone_ref IS NOT DISTINCT FROM original.tombstone_ref
                          );
                        """,
                        (superseded_by, memory_id, superseded_by),
                    )
                conn.commit()
        except Exception as e:
            conn.rollback()
            self._handle_db_error("mark_superseded", e)
        finally:
            self._return_connection(conn)

    def get_memory_by_id(self, memory_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if not self._connected or not HAS_PSYCOPG2:
            mem = self._fallback_cache.get(memory_id)
            if mem is not None and not self._fallback_tenant_matches(mem, tenant_id):
                return None
            return mem

        conn = self._get_connection()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                self._set_tenant_context(cur, tenant_id)
                if tenant_id is not None and tenant_id != "*":
                    cur.execute("SELECT * FROM memories WHERE id = %s AND tenant_id = %s", (memory_id, tenant_id))
                else:
                    cur.execute("SELECT * FROM memories WHERE id = %s", (memory_id,))
                row = cur.fetchone()
                if row:
                    return self._decrypt_row(dict(row))
                return None
        except Exception as e:
            self._handle_db_error("get_memory", e)
            return None
        finally:
            self._return_connection(conn)

    def get_memories_by_category(
        self, category: str, tenant_id: Optional[str] = None, include_superseded: bool = False
    ) -> List[Dict[str, Any]]:
        """Active-only by default: superseded rows are lineage/audit records."""
        if not self._connected or not HAS_PSYCOPG2:
            return [
                m for m in self._fallback_cache.values()
                if m.get("category") == category
                and self._fallback_tenant_matches(m, tenant_id)
                and (include_superseded or not m.get("superseded_by"))
            ]

        conn = self._get_connection()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                self._set_tenant_context(cur, tenant_id)
                supersession = "" if include_superseded else " AND superseded_by IS NULL"
                if tenant_id is not None and tenant_id != "*":
                    cur.execute(
                        "SELECT * FROM memories WHERE category = %s AND tenant_id = %s" + supersession,
                        (category, tenant_id),
                    )
                else:
                    cur.execute(
                        "SELECT * FROM memories WHERE category = %s" + supersession,
                        (category,),
                    )
                rows = cur.fetchall()
                results = []
                for r in rows:
                    results.append(self._decrypt_row(dict(r)))
                return results
        except Exception as e:
            self._handle_db_error("get_memories_by_category", e)
            return []
        finally:
            self._return_connection(conn)

    def update_access_count(self, memory_id: str, count_increment: int = 1, tenant_id: Optional[str] = None) -> None:
        cached = self._fallback_cache.get(memory_id)
        if cached is not None and self._fallback_tenant_matches(cached, tenant_id):
            cached["access_count"] = cached.get("access_count", 0) + count_increment
            cached["last_accessed_at"] = time.time()

        if not self._connected or not HAS_PSYCOPG2:
            return

        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                self._set_tenant_context(cur, tenant_id)
                if tenant_id is not None and tenant_id != "*":
                    cur.execute("""
                        UPDATE memories
                        SET access_count = access_count + %s, last_accessed_at = %s
                        WHERE id = %s AND tenant_id = %s
                    """, (count_increment, time.time(), memory_id, tenant_id))
                else:
                    cur.execute("""
                        UPDATE memories
                        SET access_count = access_count + %s, last_accessed_at = %s
                        WHERE id = %s
                    """, (count_increment, time.time(), memory_id))
                conn.commit()
        except Exception as e:
            conn.rollback()
            self._handle_db_error("update_access_count", e)
        finally:
            self._return_connection(conn)

    def update_confidence(self, memory_id: str, new_confidence: float, tenant_id: Optional[str] = None) -> None:
        cached = self._fallback_cache.get(memory_id)
        if cached is not None and self._fallback_tenant_matches(cached, tenant_id):
            cached["confidence"] = new_confidence

        if not self._connected or not HAS_PSYCOPG2:
            return

        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                self._set_tenant_context(cur, tenant_id)
                if tenant_id is not None and tenant_id != "*":
                    cur.execute("UPDATE memories SET confidence = %s WHERE id = %s AND tenant_id = %s", (new_confidence, memory_id, tenant_id))
                else:
                    cur.execute("UPDATE memories SET confidence = %s WHERE id = %s", (new_confidence, memory_id))
                conn.commit()
        except Exception as e:
            conn.rollback()
            self._handle_db_error("update_confidence", e)
        finally:
            self._return_connection(conn)

    def vector_search(
        self,
        query_vec: List[float],
        top_k: int = 10,
        category: Optional[str] = None,
        tenant_id: Optional[str] = None,
        temporal_as_of: Optional[float] = None,
        subject_ref: Optional[Union[str, Sequence[str]]] = None,
        subject_scoped: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Executes native pgvector cosine distance search using HNSW index:
        ORDER BY embedding <=> query_vec::vector LIMIT top_k
        """
        as_of = validate_as_of(time.time() if temporal_as_of is None else temporal_as_of)
        if not self._connected or not HAS_PSYCOPG2:
            results = []
            for mem in self._fallback_cache.values():
                if not self._fallback_tenant_matches(mem, tenant_id):
                    continue
                if category and mem.get("category") != category:
                    continue
                if subject_scoped and mem.get("subject_ref") not in (set(subject_ref) if isinstance(subject_ref, (list, tuple, set)) else {subject_ref}):
                    continue
                if not is_retrieval_eligible(mem, as_of):
                    continue
                v = mem.get("embedding", [])
                if v and len(v) == len(query_vec):
                    dot = sum(a * b for a, b in zip(query_vec, v))
                    mag_a = sum(a * a for a in query_vec) ** 0.5
                    mag_b = sum(b * b for b in v) ** 0.5
                    sim = dot / (mag_a * mag_b) if mag_a * mag_b > 0 else 0.0
                else:
                    sim = 0.0
                mem_copy = mem.copy()
                mem_copy["cosine_similarity"] = sim
                mem_copy["relevance_score"] = sim
                results.append(mem_copy)
            results.sort(key=lambda x: x["cosine_similarity"], reverse=True)
            return results[:top_k]

        conn = self._get_connection()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                self._set_tenant_context(cur, tenant_id)
                emb_str = f"[{','.join(str(float(x)) for x in query_vec)}]"

                conditions = [
                    "superseded_by IS NULL",
                    "retracted_at IS NULL",
                    "COALESCE(observed_at, created_at) <= %s",
                    "(valid_from IS NULL OR valid_from <= %s)",
                    "(valid_until IS NULL OR valid_until > %s)",
                ]
                params: List[Any] = [emb_str, as_of, as_of, as_of]
                if tenant_id is not None and tenant_id != "*":
                    conditions.append("tenant_id = %s")
                    params.append(tenant_id)
                if category:
                    conditions.append("category = %s")
                    params.append(category)
                if subject_scoped:
                    if subject_ref is None:
                        conditions.append("subject_ref IS NULL")
                    elif isinstance(subject_ref, (list, tuple, set)):
                        refs = list(subject_ref)
                        if not refs:
                            return []
                        conditions.append("subject_ref = ANY(%s)")
                        params.append(refs)
                    else:
                        conditions.append("subject_ref = %s")
                        params.append(subject_ref)

                where_clause = ("WHERE " + " AND ".join(conditions)) if conditions else ""
                params.extend([emb_str, top_k])

                distance_sql = self._vector_distance_sql("%s")
                query = f"""
                    SELECT id, tenant_id, subject_ref, content, category, confidence, created_at,
                           last_accessed_at, access_count, token_cost, feedback_multiplier,
                           supersedes, superseded_by, source_type, source_id, observed_at,
                           valid_from, valid_until, trust_level, supersession_reason,
                           retracted_at, retraction_reason,
                           1 - ({distance_sql}) AS cosine_similarity
                    FROM memories
                    {where_clause}
                    ORDER BY {distance_sql}
                    LIMIT %s
                """
                cur.execute(query, tuple(params))
                rows = cur.fetchall()
                results = []
                for r in rows:
                    mem = self._decrypt_row(dict(r))
                    mem["relevance_score"] = mem.get("cosine_similarity", 0.0)
                    results.append(mem)
                return results
        except Exception as e:
            self._handle_db_error("vector_search", e)
            return []
        finally:
            self._return_connection(conn)

    def lexical_search(
        self,
        query: str,
        top_k: int = 100,
        category: Optional[str] = None,
        tenant_id: Optional[str] = None,
        temporal_as_of: Optional[float] = None,
        subject_ref: Optional[Union[str, Sequence[str]]] = None,
        subject_scoped: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Executes native PostgreSQL Full-Text Search ranking using GIN tsvector index:
        ORDER BY ts_rank(search_vector, plainto_tsquery('english', query)) DESC
        """
        as_of = time.time() if temporal_as_of is None else temporal_as_of
        if not self._connected or not HAS_PSYCOPG2:
            query_terms = set(query.lower().split())
            results = []
            for mem in self._fallback_cache.values():
                if not is_retrieval_eligible(mem, as_of):
                    continue
                if not self._fallback_tenant_matches(mem, tenant_id):
                    continue
                if category and mem.get("category") != category:
                    continue
                if subject_scoped and mem.get("subject_ref") not in (set(subject_ref) if isinstance(subject_ref, (list, tuple, set)) else {subject_ref}):
                    continue
                words = set(mem.get("content", "").lower().split())
                overlap = len(query_terms.intersection(words))
                if overlap > 0:
                    mem_copy = mem.copy()
                    mem_copy["lexical_rank"] = float(overlap) / max(1.0, float(len(query_terms)))
                    results.append(mem_copy)
            results.sort(key=lambda x: x.get("lexical_rank", 0.0), reverse=True)
            return results[:top_k]

        conn = self._get_connection()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                self._set_tenant_context(cur, tenant_id)
                # SQL text order of %s placeholders:
                # 1. SELECT ts_rank's plainto_tsquery  -> query
                # 2. WHERE @@ plainto_tsquery          -> query
                # 3. WHERE tenant_id                   -> tenant_id (if present)
                # 4. WHERE category                    -> category (if present)
                # 5. LIMIT                             -> top_k
                conditions = [
                    "search_vector @@ plainto_tsquery('english', %s)",
                    "superseded_by IS NULL",
                    "retracted_at IS NULL",
                    "COALESCE(observed_at, created_at) <= %s",
                    "(valid_from IS NULL OR valid_from <= %s)",
                    "(valid_until IS NULL OR valid_until > %s)",
                ]
                params: List[Any] = [query, query, as_of, as_of, as_of]
                if tenant_id is not None and tenant_id != "*":
                    conditions.append("tenant_id = %s")
                    params.append(tenant_id)
                if category:
                    conditions.append("category = %s")
                    params.append(category)
                if subject_scoped:
                    if subject_ref is None:
                        conditions.append("subject_ref IS NULL")
                    elif isinstance(subject_ref, (list, tuple, set)):
                        refs = list(subject_ref)
                        if not refs:
                            return []
                        conditions.append("subject_ref = ANY(%s)")
                        params.append(refs)
                    else:
                        conditions.append("subject_ref = %s")
                        params.append(subject_ref)

                where_clause = "WHERE " + " AND ".join(conditions)

                sql = f"""
                    SELECT id, tenant_id, subject_ref, content, category, confidence, created_at,
                           last_accessed_at, access_count, token_cost, feedback_multiplier,
                           supersedes, superseded_by, source_type, source_id, observed_at,
                           valid_from, valid_until, trust_level, supersession_reason,
                           retracted_at, retraction_reason,
                           ts_rank(search_vector, plainto_tsquery('english', %s)) AS lexical_rank
                    FROM memories
                    {where_clause}
                    ORDER BY lexical_rank DESC
                    LIMIT %s
                """
                params.append(top_k)
                cur.execute(sql, tuple(params))
                rows = cur.fetchall()
                out = []
                for r in rows:
                    mem = self._decrypt_row(dict(r))
                    mem["relevance_score"] = float(mem.get("lexical_rank", 0.0))
                    out.append(mem)
                return out
        except Exception as e:
            self._handle_db_error("lexical_search", e)
            return []
        finally:
            self._return_connection(conn)

    def hybrid_search_sql(
        self,
        query: str,
        query_vec: List[float],
        top_k: int = 25,
        category: Optional[str] = None,
        tenant_id: Optional[str] = None,
        candidate_pool: int = 100,
        temporal_as_of: Optional[float] = None,
        subject_ref: Optional[Union[str, Sequence[str]]] = None,
        subject_scoped: bool = False,
    ) -> List[Dict[str, Any]]:
        """Single-query hybrid retrieval pushed down into PostgreSQL.

        Fuses dense HNSW (vector_cosine) + lexical ts_rank(tsvector) using
        Reciprocal Rank Fusion computed in SQL. This is the scale path: instead
        of loading the whole corpus into Python (O(N)), Postgres returns only the
        top `candidate_pool` per channel and we RRF-fuse the union. Drops p95
        from ~150ms@5k (Python scan) to tens of ms at 100k+.

        Returns rows with `relevance_score` (RRF) + `explanation` breakdown.
        Falls back to [] when offline so callers can use the Python engine.
        """
        if not self._connected or not HAS_PSYCOPG2:
            return []

        as_of = time.time() if temporal_as_of is None else temporal_as_of
        emb_str = f"[{','.join(str(float(x)) for x in query_vec)}]"
        conn = self._get_connection()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                self._set_tenant_context(cur, tenant_id)
                # Each CTE applies observation, validity, and retraction filters
                # before ranking so stale rows cannot consume a top-K slot.
                temporal_clause = (
                    "AND retracted_at IS NULL "
                    "AND COALESCE(observed_at, created_at) <= %s "
                    "AND (valid_from IS NULL OR valid_from <= %s) "
                    "AND (valid_until IS NULL OR valid_until > %s)"
                )
                params: List[Any] = [emb_str, as_of, as_of, as_of]
                cat_clause = ""
                if category:
                    cat_clause = "AND category = %s"
                    params.append(category)
                subject_clause = ""
                if subject_scoped:
                    if subject_ref is None:
                        subject_clause = "AND subject_ref IS NULL"
                    elif isinstance(subject_ref, (list, tuple, set)):
                        refs = list(subject_ref)
                        if not refs:
                            return []
                        subject_clause = "AND subject_ref = ANY(%s)"
                        params.append(refs)
                    else:
                        subject_clause = "AND subject_ref = %s"
                        params.append(subject_ref)
                distance_sql = self._vector_distance_sql("%s")
                params.extend([emb_str, candidate_pool, query, query, as_of, as_of, as_of])
                if category:
                    params.append(category)
                if subject_scoped and subject_ref is not None:
                    params.append(list(subject_ref) if isinstance(subject_ref, (list, tuple, set)) else subject_ref)
                params.extend([query, candidate_pool, top_k])

                sql = f"""
                WITH dense AS (
                    SELECT id,
                           ROW_NUMBER() OVER (ORDER BY {distance_sql}) AS rank
                    FROM memories
                    WHERE tenant_id = NULLIF(current_setting('app.current_tenant', true), '')
                      AND superseded_by IS NULL
                      {temporal_clause}
                      {cat_clause}
                      {subject_clause}
                    ORDER BY {distance_sql}
                    LIMIT %s
                ),
                lexical AS (
                    SELECT id,
                           ROW_NUMBER() OVER (ORDER BY ts_rank(search_vector, plainto_tsquery('english', %s)) DESC) AS rank
                    FROM memories
                    WHERE search_vector @@ plainto_tsquery('english', %s)
                      AND tenant_id = NULLIF(current_setting('app.current_tenant', true), '')
                      AND superseded_by IS NULL
                      {temporal_clause}
                      {cat_clause}
                      {subject_clause}
                    ORDER BY ts_rank(search_vector, plainto_tsquery('english', %s)) DESC
                    LIMIT %s
                ),
                fused AS (
                    SELECT COALESCE(d.id, l.id) AS id,
                           COALESCE(1.0 / (60 + d.rank), 0.0) + COALESCE(1.0 / (60 + l.rank), 0.0) AS rrf
                    FROM dense d
                    FULL OUTER JOIN lexical l ON d.id = l.id
                )
                SELECT m.*, f.rrf AS relevance_score,
                       json_build_object(
                         'sparse_rank', l.rank,
                         'dense_rank', d.rank,
                         'fused_score', f.rrf
                       ) AS explanation
                FROM fused f
                JOIN memories m ON m.id = f.id
                LEFT JOIN dense d ON d.id = f.id
                LEFT JOIN lexical l ON l.id = f.id
                ORDER BY f.rrf DESC
                LIMIT %s;
                """
                cur.execute(sql, tuple(params))
                rows = cur.fetchall()
                fused_out = []
                for r in rows:
                    fused_out.append(self._decrypt_row(dict(r)))
                return fused_out
        except Exception as e:
            self._handle_db_error("hybrid_search_sql", e)
            return []
        finally:
            self._return_connection(conn)

    def count_memories(self, tenant_id: Optional[str] = None) -> int:
        if not self._connected or not HAS_PSYCOPG2:
            return sum(
                1 for memory in self._fallback_cache.values()
                if self._fallback_tenant_matches(memory, tenant_id)
            )
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                self._set_tenant_context(cur, tenant_id)
                if tenant_id is not None and tenant_id != "*":
                    cur.execute("SELECT count(*) FROM memories WHERE tenant_id = %s;", (tenant_id,))
                else:
                    cur.execute("SELECT count(*) FROM memories;")
                return int(cur.fetchone()[0])
        except Exception as e:
            self._handle_db_error("count_memories", e)
            return 0
        finally:
            self._return_connection(conn)

    def count_active_memories(self, tenant_id: Optional[str] = None) -> int:
        """Count of retrieval-visible (non-superseded) memories."""
        if not self._connected or not HAS_PSYCOPG2:
            values = list(self._fallback_cache.values())
            values = [
                memory for memory in values
                if self._fallback_tenant_matches(memory, tenant_id)
            ]
            return sum(1 for m in values if not m.get("superseded_by"))
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                self._set_tenant_context(cur, tenant_id)
                if tenant_id is not None and tenant_id != "*":
                    cur.execute(
                        "SELECT count(*) FROM memories WHERE tenant_id = %s AND superseded_by IS NULL;",
                        (tenant_id,),
                    )
                else:
                    cur.execute("SELECT count(*) FROM memories WHERE superseded_by IS NULL;")
                return int(cur.fetchone()[0])
        except Exception as e:
            self._handle_db_error("count_active_memories", e)
            return 0
        finally:
            self._return_connection(conn)

    def get_all_memories(
        self, tenant_id: Optional[str] = None, include_superseded: bool = False
    ) -> List[Dict[str, Any]]:
        """Active-only by default: superseded rows are lineage/audit records."""
        if not self._connected or not HAS_PSYCOPG2:
            values = list(self._fallback_cache.values())
            values = [
                memory for memory in values
                if self._fallback_tenant_matches(memory, tenant_id)
            ]
            if not include_superseded:
                values = [m for m in values if not m.get("superseded_by")]
            return list(values)
        conn = self._get_connection()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                supersession = "" if include_superseded else " AND superseded_by IS NULL"
                self._set_tenant_context(cur, tenant_id)
                if tenant_id is not None and tenant_id != "*":
                    cur.execute(
                        "SELECT * FROM memories WHERE tenant_id = %s" + supersession + " ORDER BY created_at DESC;",
                        (tenant_id,),
                    )
                else:
                    cur.execute("SELECT * FROM memories WHERE TRUE" + supersession + " ORDER BY created_at DESC;")
                rows = cur.fetchall()
                return [self._decrypt_row(dict(r)) for r in rows]
        except Exception as e:
            self._handle_db_error("get_all_memories", e)
            return []
        finally:
            self._return_connection(conn)

    def query_candidates(
        self,
        category: Optional[str] = None,
        tenant_id: Optional[str] = None,
        min_confidence: float = 0.0,
        limit: int = 100,
        order_by: str = "last_accessed_at DESC",
    ) -> List[Dict[str, Any]]:
        """
        Retrieves a bounded candidate set directly using SQL indexes
        instead of loading the entire corpus into application memory.
        """
        if not self._connected or not HAS_PSYCOPG2:
            values = list(self._fallback_cache.values())
            values = [
                memory for memory in values
                if self._fallback_tenant_matches(memory, tenant_id)
            ]
            return [m for m in values if not m.get("superseded_by")][:limit]

        conn = self._get_connection()
        try:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                self._set_tenant_context(cur, tenant_id)

                conditions = ["confidence >= %s", "superseded_by IS NULL"]
                params: List[Any] = [min_confidence]
                if tenant_id is not None and tenant_id != "*":
                    conditions.append("tenant_id = %s")
                    params.append(tenant_id)
                if category:
                    conditions.append("category = %s")
                    params.append(category)

                safe_orders = {
                    "last_accessed_at DESC": "last_accessed_at DESC",
                    "created_at DESC": "created_at DESC",
                    "access_count DESC": "access_count DESC",
                    "confidence DESC": "confidence DESC",
                }
                order_clause = safe_orders.get(order_by, "last_accessed_at DESC")

                where_clause = "WHERE " + " AND ".join(conditions)
                sql = f"""
                    SELECT * FROM memories
                    {where_clause}
                    ORDER BY {order_clause}
                    LIMIT %s
                """
                params.append(limit)
                cur.execute(sql, tuple(params))
                rows = cur.fetchall()
                return [self._decrypt_row(dict(r)) for r in rows]
        except Exception as e:
            self._handle_db_error("query_candidates", e)
            return []
        finally:
            self._return_connection(conn)

    def retract_memory(
        self,
        memory_id: str,
        tenant_id: str,
        reason: str,
        retracted_at: Optional[float] = None,
        audit_callback: Optional[Callable[[Any, Any], None]] = None,
    ) -> bool:
        """Mark a memory retracted without erasing its audit lineage."""
        if not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,127}", reason):
            raise ValueError("reason must be a controlled lowercase snake_case code")
        timestamp = time.time() if retracted_at is None else retracted_at
        if (
            isinstance(timestamp, bool)
            or not isinstance(timestamp, (int, float))
            or not math.isfinite(timestamp)
            or timestamp < 0
        ):
            raise ValueError("retracted_at must be a finite non-negative timestamp")
        cached = self._fallback_cache.get(memory_id)
        if cached is not None and cached.get("tenant_id") == tenant_id:
            if cached.get("retracted_at") is not None:
                return False
        if not self._connected or not HAS_PSYCOPG2:
            if audit_callback is not None:
                raise RuntimeError(
                    "Transactional action audit requires persistent PostgreSQL storage."
                )
            if cached is None or cached.get("tenant_id") != tenant_id:
                return False
            cached["retracted_at"] = timestamp
            cached["retraction_reason"] = reason
            return True
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                self._set_tenant_context(cur, tenant_id)
                cur.execute(
                    "UPDATE memories SET retracted_at = %s, retraction_reason = %s "
                    "WHERE id = %s AND tenant_id = %s AND retracted_at IS NULL",
                    (timestamp, reason, memory_id, tenant_id),
                )
                changed = cur.rowcount > 0
                if changed and audit_callback is not None:
                    audit_callback(conn, changed)
                conn.commit()
                if changed and cached is not None and cached.get("tenant_id") == tenant_id:
                    cached["retracted_at"] = timestamp
                    cached["retraction_reason"] = reason
                return changed
        except Exception as e:
            conn.rollback()
            if audit_callback is not None:
                # Preserve the audit failure so the API can classify it correctly.
                raise
            self._handle_db_error("retract_memory", e)
            raise
        finally:
            self._return_connection(conn)

    def delete_subject_memories(self, tenant_id: str, subject_refs: List[str]) -> Dict[str, Any]:
        """Delete and verify subject-linked rows in one PostgreSQL transaction.

        This compliance operation deliberately refuses the offline fallback
        cache: an in-memory deletion is not evidence of durable database erasure.
        Returns internal memory IDs for dependent trace-evidence cleanup only.
        """
        from synapse_memory.compliance.subject_reference import SubjectReferenceKeyring

        if not isinstance(tenant_id, str) or not tenant_id:
            raise ValueError("tenant_id must be a non-empty string")
        refs = tuple(dict.fromkeys(subject_refs or []))
        if not refs or any(not SubjectReferenceKeyring.is_reference(ref) for ref in refs):
            raise ValueError("subject_refs must contain valid versioned HMAC references")
        if not self._connected or not HAS_PSYCOPG2:
            raise RuntimeError("Persistent PostgreSQL storage is unavailable for subject deletion.")
        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                self._set_tenant_context(cur, tenant_id)
                cur.execute(
                    "SELECT id FROM memories WHERE tenant_id = %s AND subject_ref = ANY(%s) "
                    "ORDER BY id FOR UPDATE",
                    (tenant_id, list(refs)),
                )
                memory_ids = [str(row[0]) for row in cur.fetchall()]
                cur.execute(
                    "DELETE FROM memories WHERE tenant_id = %s AND subject_ref = ANY(%s)",
                    (tenant_id, list(refs)),
                )
                deleted_count = max(0, int(cur.rowcount))
                cur.execute(
                    "SELECT COUNT(*) FROM memories WHERE tenant_id = %s AND subject_ref = ANY(%s)",
                    (tenant_id, list(refs)),
                )
                post_check_hits = int(cur.fetchone()[0])
                if post_check_hits != 0 or deleted_count != len(memory_ids):
                    raise RuntimeError("Subject deletion post-check failed.")
            conn.commit()
            return {
                "deleted_count": deleted_count,
                "post_check_hits": post_check_hits,
                "memory_ids": memory_ids,
            }
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise RuntimeError("Subject deletion transaction failed.") from None
        finally:
            self._return_connection(conn)

    def delete_memory(
        self,
        memory_id: str,
        tenant_id: Optional[str] = None,
        audit_callback: Optional[Callable[[Any, Any], None]] = None,
    ) -> bool:
        """Hard-delete an ordinary memory after clearing inbound lineage links."""
        cached = self._fallback_cache.get(memory_id)
        if (
            cached is not None
            and self._fallback_tenant_matches(cached, tenant_id)
            and cached.get("subject_ref") is not None
        ):
            raise SubjectErasureRequiredError(
                "Subject-attributed memories require the verified subject-erasure workflow."
            )
        if not self._connected or not HAS_PSYCOPG2:
            if audit_callback is not None:
                raise RuntimeError(
                    "Transactional action audit requires persistent PostgreSQL storage."
                )
            target_tenant = cached.get("tenant_id") if cached is not None else None
            deleted = cached is not None and self._fallback_tenant_matches(cached, tenant_id)
            if deleted:
                for value in self._fallback_cache.values():
                    if value.get("tenant_id") != target_tenant:
                        continue
                    if value.get("supersedes") == memory_id:
                        value["supersedes"] = None
                    if value.get("superseded_by") == memory_id:
                        value["superseded_by"] = None
                self._fallback_cache.pop(memory_id, None)
            return deleted

        conn = self._get_connection()
        target_tenant = (
            cached.get("tenant_id")
            if cached is not None and self._fallback_tenant_matches(cached, tenant_id)
            else None
        )
        try:
            with conn.cursor() as cur:
                self._set_tenant_context(cur, tenant_id)
                # Discover tenant before taking row locks, preserving the global
                # lock order: tenant inventory -> memory rows.
                if tenant_id is not None and tenant_id != "*":
                    cur.execute(
                        "SELECT tenant_id FROM memories WHERE id = %s AND tenant_id = %s",
                        (memory_id, tenant_id),
                    )
                else:
                    cur.execute(
                        "SELECT tenant_id FROM memories WHERE id = %s",
                        (memory_id,),
                    )
                tenant_row = cur.fetchone()
                deleted = tenant_row is not None
                if tenant_row is not None:
                    target_tenant = (
                        tenant_row.get("tenant_id")
                        if hasattr(tenant_row, "keys") else tenant_row[0]
                    )
                    cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                        (f"synapse-memory:subject-inventory:{target_tenant}",),
                    )
                    cur.execute(
                        "SELECT subject_ref FROM memories "
                        "WHERE id = %s AND tenant_id = %s FOR UPDATE",
                        (memory_id, target_tenant),
                    )
                    row = cur.fetchone()
                    deleted = row is not None
                    if row is not None:
                        subject_ref = row.get("subject_ref") if hasattr(row, "keys") else row[0]
                        if subject_ref is not None:
                            raise SubjectErasureRequiredError(
                                "Subject-attributed memories require the verified subject-erasure workflow."
                            )
                        cur.execute(
                            "UPDATE memories SET supersedes = NULL "
                            "WHERE tenant_id = %s AND supersedes = %s",
                            (target_tenant, memory_id),
                        )
                        cur.execute(
                            "UPDATE memories SET superseded_by = NULL "
                            "WHERE tenant_id = %s AND superseded_by = %s",
                            (target_tenant, memory_id),
                        )
                        cur.execute(
                            "DELETE FROM memories WHERE id = %s AND tenant_id = %s",
                            (memory_id, target_tenant),
                        )
                        deleted = cur.rowcount > 0
                if audit_callback is not None:
                    audit_callback(conn, deleted)
                conn.commit()
            if target_tenant is not None:
                for value in self._fallback_cache.values():
                    if value.get("tenant_id") != target_tenant:
                        continue
                    if value.get("supersedes") == memory_id:
                        value["supersedes"] = None
                    if value.get("superseded_by") == memory_id:
                        value["superseded_by"] = None
            if cached is not None and self._fallback_tenant_matches(cached, tenant_id):
                self._fallback_cache.pop(memory_id, None)
            return deleted
        except SubjectErasureRequiredError:
            conn.rollback()
            raise
        except Exception as exc:
            conn.rollback()
            if audit_callback is not None:
                raise
            self._handle_db_error("delete_memory", exc)
            raise
        finally:
            self._return_connection(conn)

    def clear_memories(
        self,
        tenant_id: Optional[str] = None,
        audit_callback: Optional[Callable[[Any, Any], None]] = None,
    ) -> int:
        """Clear ordinary memories, refusing to bypass subject-erasure controls."""
        def in_scope(value: Dict[str, Any]) -> bool:
            return tenant_id is None or tenant_id == "*" or value.get("tenant_id") == tenant_id

        if any(
            in_scope(value) and value.get("subject_ref") is not None
            for value in self._fallback_cache.values()
        ):
            raise SubjectErasureRequiredError(
                "Subject-attributed memories require the verified subject-erasure workflow."
            )

        if not self._connected or not HAS_PSYCOPG2:
            if audit_callback is not None:
                raise RuntimeError(
                    "Transactional action audit requires persistent PostgreSQL storage."
                )
            deleted_ids = {
                key for key, value in self._fallback_cache.items() if in_scope(value)
            }
            for value in self._fallback_cache.values():
                if value.get("supersedes") in deleted_ids:
                    value["supersedes"] = None
                if value.get("superseded_by") in deleted_ids:
                    value["superseded_by"] = None
            before_len = len(self._fallback_cache)
            self._fallback_cache = {
                key: value for key, value in self._fallback_cache.items()
                if not in_scope(value)
            }
            return before_len - len(self._fallback_cache)

        conn = self._get_connection()
        try:
            with conn.cursor() as cur:
                self._set_tenant_context(cur, tenant_id)
                if tenant_id is not None and tenant_id != "*":
                    tenants_to_lock = [tenant_id]
                else:
                    cur.execute("SELECT DISTINCT tenant_id FROM memories ORDER BY tenant_id")
                    tenants_to_lock = [
                        row[0] if isinstance(row, (tuple, list)) else row["tenant_id"]
                        for row in cur.fetchall()
                    ]
                for lock_tenant in tenants_to_lock:
                    cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                        (f"synapse-memory:subject-inventory:{lock_tenant}",),
                    )
                if tenant_id is not None and tenant_id != "*":
                    cur.execute(
                        "SELECT 1 FROM memories WHERE tenant_id = %s "
                        "AND subject_ref IS NOT NULL LIMIT 1",
                        (tenant_id,),
                    )
                else:
                    cur.execute(
                        "SELECT 1 FROM memories WHERE subject_ref IS NOT NULL LIMIT 1"
                    )
                if cur.fetchone() is not None:
                    raise SubjectErasureRequiredError(
                        "Subject-attributed memories require the verified subject-erasure workflow."
                    )
                # Clear inbound lineage before deleting. The database DELETE
                # trigger takes the exclusive tenant inventory lock and rejects
                # any concurrent writer that recreated a reference after this
                # cleanup, causing the transaction to roll back safely.
                if tenant_id is not None and tenant_id != "*":
                    cur.execute(
                        "UPDATE memories SET supersedes = NULL, superseded_by = NULL "
                        "WHERE tenant_id = %s",
                        (tenant_id,),
                    )
                    cur.execute("DELETE FROM memories WHERE tenant_id = %s", (tenant_id,))
                else:
                    cur.execute(
                        "UPDATE memories SET supersedes = NULL, superseded_by = NULL"
                    )
                    cur.execute("DELETE FROM memories")
                deleted_count = max(0, int(cur.rowcount))
                if audit_callback is not None:
                    audit_callback(conn, deleted_count)
                conn.commit()
            deleted_ids = {
                key for key, value in self._fallback_cache.items() if in_scope(value)
            }
            for value in self._fallback_cache.values():
                if value.get("supersedes") in deleted_ids:
                    value["supersedes"] = None
                if value.get("superseded_by") in deleted_ids:
                    value["superseded_by"] = None
            self._fallback_cache = {
                key: value for key, value in self._fallback_cache.items()
                if not in_scope(value)
            }
            return deleted_count
        except SubjectErasureRequiredError:
            conn.rollback()
            raise
        except Exception as exc:
            conn.rollback()
            if audit_callback is not None:
                raise
            self._handle_db_error("clear_memories", exc)
            return 0
        finally:
            self._return_connection(conn)

    def reembed_all_memories(self, embedder: Any, batch_size: int = 500) -> int:
        """Regenerates vector embeddings for all stored memory records.

        Production-safe: streams rows in batches via a named (server-side) cursor
        and commits per batch, so a 100k+ row corpus re-embed does not load the
        whole table into memory or hold one giant transaction open. Also records
        the new embedding dimension + model version on each row so future schema
        checks can detect drift instead of silently corrupting the HNSW index.
        """
        if not self._connected or not HAS_PSYCOPG2:
            return 0

        target_dim = getattr(embedder, "dimension", self.dimension)
        model_version = getattr(embedder, "model_name", None) or getattr(embedder, "provider_name", "unknown")

        conn = self._get_connection()
        updated_count = 0
        try:
            # Keyset pagination instead of a named cursor: committing per batch
            # would invalidate a transaction-bound named cursor after batch #1
            # (psycopg2 closes it on commit), silently re-embedding only the
            # first batch while reporting full progress. Each batch is its own
            # transaction, so the admin (unscoped) context and the explicit
            # RLS bypass GUC are re-applied there (SET LOCAL is transaction-
            # scoped) — without them the RLS policy hides cross-tenant rows
            # from this maintenance scan.
            write_cur = conn.cursor()
            last_created: Any = None
            last_id = ""
            batch = 0
            while True:
                read_cur = conn.cursor()
                try:
                    # Admin (unscoped) context + bypass GUC so the RLS policy
                    # does not hide cross-tenant rows from this maintenance
                    # scan (both are SET LOCAL, hence re-applied per batch).
                    self._set_tenant_context(read_cur, None)
                    read_cur.execute("SET LOCAL app.admin_bypass_rls = 'on';")
                    if last_created is None:
                        read_cur.execute(
                            "SELECT id, content, created_at FROM memories "
                            "ORDER BY created_at, id LIMIT %s;",
                            (batch_size,),
                        )
                    else:
                        read_cur.execute(
                            "SELECT id, content, created_at FROM memories "
                            "WHERE (created_at, id) > (%s, %s) "
                            "ORDER BY created_at, id LIMIT %s;",
                            (last_created, last_id, batch_size),
                        )
                    rows = read_cur.fetchall()
                finally:
                    try:
                        read_cur.close()
                    except Exception:
                        pass
                if not rows:
                    break
                for row in rows:
                    mem_id = row[0] if isinstance(row, (tuple, list)) else row["id"]
                    raw_content = row[1] if isinstance(row, (tuple, list)) else row["content"]
                    row_created = row[2] if isinstance(row, (tuple, list)) else row["created_at"]
                    try:
                        content = self._decrypt_field(raw_content)
                    except Exception:
                        content = raw_content
                    new_vector = embedder.embed_query(content)
                    vec_str = f"[{','.join(str(x) for x in new_vector)}]"
                    write_cur.execute(
                        "UPDATE memories SET embedding = %s, embedding_dimension = %s, model_version = %s, content_plain = %s WHERE id = %s;",
                        (vec_str, len(new_vector), model_version, searchable_projection(content), mem_id),
                    )
                    updated_count += 1
                    last_created = row_created
                    last_id = mem_id
                conn.commit()
                batch += 1
                logger.info("Re-embed batch %d complete (running total: %d rows).", batch, updated_count)
                if len(rows) < batch_size:
                    break

            logger.info(f"Re-embedded {updated_count} memories to dimension {target_dim} (model={model_version}).")
        except Exception as e:
            conn.rollback()
            self._handle_db_error("reembed_all_memories", e)
        finally:
            self._return_connection(conn)
        return updated_count
