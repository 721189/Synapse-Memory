"""
Enterprise Security, Cryptographic API Key Management, RBAC, Scopes & Audit Logging.
"""

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from synapse_memory.core.postgres_security import validate_postgres_dsn

logger = logging.getLogger("SynapseSecurity")


class APIKeyOperationConflict(ValueError):
    """An idempotency key was reused for a different operation or scope."""


class APIKeyOperationRecoveryExpired(RuntimeError):
    """The committed operation exists, but its encrypted one-time secret expired."""


class APIKeyOperationOutcomeUnknown(RuntimeError):
    """The commit outcome could not be resolved; retry with the same idempotency key."""


class AuditPersistenceError(RuntimeError):
    """A fail-closed audit event could not be committed to durable storage."""


def _safe_error_type(error: BaseException) -> str:
    """Return only an exception class label; messages may contain secrets or data."""
    name = type(error).__name__
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name) else "Exception"


try:
    import psycopg2
    from psycopg2 import pool
    from psycopg2.extras import RealDictCursor
    HAS_PSYCOPG2 = True
except ImportError:
    HAS_PSYCOPG2 = False
    psycopg2 = None
    pool = None
    RealDictCursor = None


@dataclass
class APIKeyRecord:
    key_id: str
    key_hash: str
    name: str
    organization_id: str
    project_id: str
    tenant_id: str
    scopes: List[str]
    role: str  # admin, developer, service, viewer
    is_active: bool
    expires_at: Optional[float]
    created_at: float
    last_used_at: Optional[float]
    # Creator/owner identity recorded for key lineage and lifecycle continuity.
    # Authorization is enforced separately by role, scopes, and tenant hierarchy;
    # owner_id is not currently an independent authorization boundary.
    owner_id: Optional[str] = None


@dataclass
class AuthAuditLog:
    id: str
    timestamp: float
    key_id: Optional[str]
    tenant_id: Optional[str]
    route: str
    action: str
    outcome: str  # ALLOWED, DENIED_INVALID_KEY, DENIED_EXPIRED, DENIED_REVOKED, DENIED_INSUFFICIENT_SCOPE, DENIED_TENANT_MISMATCH
    client_ip: Optional[str] = None
    metadata_json: Optional[str] = None


# Canonical role hierarchy: higher index = more privilege. A principal may only
# delegate down (or within) this hierarchy, never up, and never to a role whose
# index is higher than their own. Legacy role "admin" (pre-multi-user data)
# normalizes to workspace_admin unless bound to a system/org-root principal.
_ROLE_RANK = {"platform_admin": 5, "organization_admin": 4, "workspace_admin": 3, "developer": 2, "service": 2, "viewer": 1, "member": 1}

# Roles allowed to mint new API keys (v1 secure default). Members, viewers,
# developers and service keys cannot mint; only workspace admins and above.
_KEY_MINT_ROLES = frozenset({"platform_admin", "organization_admin", "workspace_admin"})

# Scopes a non-platform caller may delegate. "admin" is never delegable
# except by a platform_admin holding it.
_ADMIN_ONLY_SCOPES = frozenset({
    "admin",
    "security:audit",
    "auth:keys:list",
    "auth:keys:create",
    "auth:keys:revoke",
    "auth:keys:rotate",
    "security:audit:read",
    "security:audit:export",
    "security:audit:prune",
    "memories:trust",
})

# Canonical, closed allow-lists (F-01). Authorization is deny-by-default: a
# role or scope that is not listed here is never granted, never delegated and
# never minted. The legacy stored role "admin" is tolerated on READ (it
# normalizes to workspace_admin) but can no longer be assigned.
_ASSIGNABLE_ROLES = frozenset({
    "platform_admin",
    "organization_admin",
    "workspace_admin",
    "developer",
    "service",
    "viewer",
})

_KNOWN_SCOPES = frozenset({
    "admin",
    "security:audit",
    "auth:keys:list",
    "auth:keys:create",
    "auth:keys:rotate",
    "auth:keys:revoke",
    "security:audit:read",
    "security:audit:export",
    "security:audit:prune",
    "memories:read",
    "memories:write",
    "memories:delete",
    "memories:list",
    "memories:trust",
    "agent-runs:read",
    "agent-runs:write",
    "agent-runs:delete",
})

# --- Auth hot-path hardening (P2) ---
# Brief TTL for in-memory API-key lookups (seconds). A revoked/expired key can
# still validate until its cache entry expires or is evicted (revoke evicts).
_AUTH_KEY_CACHE_TTL = 30.0
# F-10: a cached key is re-validated against the database at least this often,
# even if its TTL has not expired. revoke_api_key() only evicts the cache of the
# replica that served the revoke, so WITHOUT this a key revoked on replica A
# stays usable on replica B for up to the full TTL. With it, the maximum
# cross-replica revocation delay is this value (default 5s), independent of TTL.
# Set SYNAPSE_AUTH_REVALIDATE_SECONDS to trade DB reads for a tighter bound.
try:
    _AUTH_REVALIDATE_SECONDS = max(
        0.5, float(os.environ.get("SYNAPSE_AUTH_REVALIDATE_SECONDS", "5"))
    )
except (TypeError, ValueError):
    _AUTH_REVALIDATE_SECONDS = 5.0
# F-13: hard cap on per-IP auth state so spoofed/rotating source addresses
# cannot grow the failure maps without bound.
_MAX_TRACKED_IPS = 8192
# Flush buffered audit rows when the buffer reaches this size or this many
# seconds have elapsed since the last flush, whichever comes first.
_AUDIT_FLUSH_MAX = 50
_AUDIT_FLUSH_INTERVAL = 2.0
# Hard per-process cap for failed strict-mode audit events. Requests continue
# to fail closed when the database is unavailable; the queue must not grow
# without bound under distributed or missing-client-IP authentication floods.
_AUDIT_BUFFER_CAPACITY = 4096
# IP-based rate limiting for unauthenticated attempts (per IP, sliding window).
_IP_RATE_WINDOW = 60.0
_IP_RATE_MAX_FAILURES = 15
# Max failed-lookup audit rows written per IP per window (caps log flooding).
_IP_MAX_FAILED_AUDITS = 5


def _role_rank(role: str) -> int:
    return _ROLE_RANK.get(role, 0)


def _can_delegate(role_a: str, role_b: str) -> Tuple[bool, str]:
    """Return (allowed, reason): caller with role_a may only delegate to role_b
    if role_b is at-or-below role_a in the hierarchy (equal allowed, higher
    denied). This enforces 'a workspace admin cannot mint a platform admin key'. """
    rank_a = _role_rank(role_a)
    rank_b = _role_rank(role_b)
    if rank_b > rank_a:
        return False, f"Caller role '{role_a}' cannot mint role '{role_b}'."
    if rank_b == 5 and role_a not in ("platform_admin",):
        return False, "Only platform_admin may mint platform-wide keys."
    return True, "Delegate check passed"


def normalize_role(principal: APIKeyRecord) -> str:
    """Resolve a key's stored role to its effective canonical role.

    System/org-root bindings resolve to platform_admin; a legacy stored role
    of "admin" outside a system binding normalizes to workspace_admin;
    every other known role passes through unchanged. Unknown roles map to
    "member" (least privilege) so a crafted role string can never escalate.
    """
    if principal.organization_id in ("org_root", "org_system") and principal.project_id in ("proj_root",):
        return "platform_admin"
    if principal.organization_id == "org_root":
        return "organization_admin"
    stored = (principal.role or "").strip()
    if stored == "admin":
        return "workspace_admin"
    if stored in _ROLE_RANK:
        return stored
    return "member"


def _role_from_scoped_key(principal: APIKeyRecord) -> str:
    # Backward-compatible alias: effective role always derives from the
    # stored role + binding, never defaults to workspace_admin.
    return normalize_role(principal)

# --- Canonical authorization primitives (F-01) -------------------------------
# Every authorization decision must go through these helpers. They read the
# NORMALIZED role, never the raw stored string, so a record whose role column
# says "admin" is evaluated as workspace_admin unless its binding is a system
# binding. This is the single place where "what may this key do" is decided.


def effective_role(principal: APIKeyRecord) -> str:
    """The one canonical role for a principal (see normalize_role)."""
    return normalize_role(principal)


def is_platform_admin(principal: APIKeyRecord) -> bool:
    """Only the canonical platform_admin may act across tenants."""
    return effective_role(principal) == "platform_admin"


def tenant_selection_allowed(principal: APIKeyRecord, requested_tenant: Optional[str]) -> bool:
    """Whether ``principal`` may act on ``requested_tenant``.

    Cross-tenant selection requires the canonical platform_admin role. Holders
    of the legacy ``admin`` *scope* do not gain tenant breadth, and the raw
    stored role is never consulted — otherwise a delegated workspace key minted
    with role ``admin`` (or scopes ``["admin"]``) becomes a global key.
    """
    if is_platform_admin(principal):
        return True
    bound = (principal.tenant_id or "").strip()
    # A wildcard binding is a legacy broad grant, not an authorization role.
    # Reject it even when the caller omits X-Tenant-ID; otherwise audit events
    # can be attributed to the global "*" partition before route resolution.
    if bound == "*":
        return False
    if not requested_tenant:
        return True
    return bool(bound) and requested_tenant == bound


def scope_satisfied(principal: APIKeyRecord, required_scope: Optional[str]) -> bool:
    """Whether the key's scopes satisfy ``required_scope``.

    The legacy ``admin`` scope is a *memory-domain* superuser only: it implies
    the ``memories:*`` scopes, never key-management (``auth:keys:*``) or audit
    (``security:audit``) scopes. Those require an explicit grant from a
    platform_admin, so an admin-scoped workspace key cannot mint or revoke keys.
    """
    if not required_scope:
        return True
    scopes = set(principal.scopes or ())
    if required_scope in scopes:
        return True
    # Preserve platform-admin key-management compatibility explicitly. This
    # does not grant audit access; audit operations always require a dedicated
    # security:audit:* scope and the route separately enforces system identity.
    if (
        is_platform_admin(principal)
        and required_scope in {
            "auth:keys:list",
            "auth:keys:create",
            "auth:keys:revoke",
            "auth:keys:rotate",
        }
    ):
        return True
    # The pre-granular security:audit scope was an explicit broad audit grant.
    # Preserve it only for the canonical platform-root principal; ordinary
    # principals must receive each operation-specific audit scope explicitly.
    if (
        principal.organization_id == "org_root"
        and principal.project_id == "proj_root"
        and is_platform_admin(principal)
        and "security:audit" in scopes
        and required_scope in {
            "security:audit:read",
            "security:audit:export",
            "security:audit:prune",
        }
    ):
        return True
    # Legacy admin is a memory-domain superuser, but trust elevation remains
    # an explicit capability: callers cannot self-promote evidence to medium,
    # high, or authoritative merely by holding the broad memory admin scope.
    return (
        "admin" in scopes
        and required_scope.startswith("memories:")
        and required_scope != "memories:trust"
    )


def can_assign_memory_trust(principal: APIKeyRecord, trust_level: str) -> bool:
    """Allow ordinary writers to submit unverified/low trust only.

    Elevating a memory to medium/high/authoritative requires an explicit
    memories:trust grant. The content itself is never inspected for instructions
    that might change its provenance classification.
    """
    if trust_level in {"unverified", "low"}:
        return True
    if trust_level in {"medium", "high", "authoritative"}:
        return "memories:trust" in set(principal.scopes or ())
    return False


def canonicalize_role(role: Optional[str]) -> str:
    """Validate a role for *minting*; raises ValueError outside the allow-list."""
    candidate = (role or "").strip()
    if candidate not in _ASSIGNABLE_ROLES:
        raise ValueError(
            f"Role {role!r} is not assignable; allowed roles: {sorted(_ASSIGNABLE_ROLES)}"
        )
    return candidate


def canonicalize_scopes(scopes: Optional[List[str]]) -> List[str]:
    """Validate scopes for *minting*; raises ValueError outside the allow-list."""
    if scopes is None:
        return ["memories:read", "memories:write"]
    unknown = sorted({s for s in scopes if s not in _KNOWN_SCOPES})
    if unknown:
        raise ValueError(f"Unknown scope(s) {unknown}; allowed: {sorted(_KNOWN_SCOPES)}")
    return list(scopes)


def can_create_api_key(
    principal: APIKeyRecord,
    target_org: str,
    target_workspace: Optional[str],
    requested_role: str,
    requested_scopes: Optional[List[str]] = None,
) -> Tuple[bool, str]:
    """Authorize a caller to mint a new API key.

    Rules:
      - A member/viewer/developer/service key cannot mint any key.
      - An organization admin can only mint keys inside its own organization,
        at or below organization_admin.
      - A workspace admin can only mint keys inside their own workspace and
        only at or below workspace_admin (never platform/org-wide).
      - A platform admin can mint anywhere, and is the ONLY role that may
        grant platform_admin or the admin/security:audit scopes.
      - The requested role must be grantable by the caller (delegation check).
    """
    # Resolve the caller's effective role from their key binding + stored role.
    caller_role = _role_from_scoped_key(principal)
    if caller_role not in _KEY_MINT_ROLES:
        return False, f"Role '{caller_role}' is not permitted to create API keys."

    # Deny-by-default on the requested role (F-01). The legacy "admin" string is
    # NOT assignable: a workspace admin that submits role="admin" is rejected
    # instead of minting a key that a later authorization step might read as
    # platform-wide. _role_rank() returns 0 for unknown strings, so this check
    # must come before the delegation ranking.
    target_role = (requested_role or "").strip()
    if target_role not in _ASSIGNABLE_ROLES:
        return False, f"Role '{target_role}' is not assignable; privilege elevation denied."

    allowed, reason = _can_delegate(caller_role, target_role)
    if not allowed:
        return False, reason

    # Scopes must be known. Privileged scopes (admin, security:audit,
    # memories:trust) may only be delegated by a platform_admin. The route previously omitted
    # requested_scopes entirely, so this guard never ran.
    if requested_scopes:
        unknown = sorted({s for s in requested_scopes if s not in _KNOWN_SCOPES})
        if unknown:
            return False, f"Unknown scope(s) {unknown}; privilege elevation denied."
        leaked = sorted({s for s in requested_scopes if s in _ADMIN_ONLY_SCOPES})
        if leaked and caller_role != "platform_admin":
            return False, f"Scope(s) {leaked} require platform_admin; caller is '{caller_role}'."

    # The system organization is a separate trust domain. A root platform
    # administrator can manage customer organizations but must not mint a
    # system principal as a route around the global-audit separation. Only an
    # existing system principal (or the explicitly enabled env master key)
    # may delegate inside this reserved organization.
    caller_is_system = (
        principal.key_id == "key_env_master"
        or (
            principal.organization_id == "org_system"
            and principal.project_id == "proj_root"
        )
    )
    if target_org == "org_system" and not caller_is_system:
        return False, "Only an existing system principal may create keys in the system organization."

    # org_root is a reserved privilege boundary. A non-platform organization
    # administrator bound to a non-root project must not create a key bound to
    # proj_root: normalize_role() intentionally interprets that exact binding as
    # platform_admin regardless of the stored role string.
    if target_org == "org_root" and caller_role != "platform_admin":
        return False, "Only platform_admin may create keys in the reserved root organization."

    # A wildcard tenant binding is deployment-wide, not merely
    # organization-wide: tenant IDs are not joined back to organizations by
    # the memory store. Only platform administrators may issue that binding.
    # Legacy wildcard-bound non-platform keys are denied at request time too;
    # operators must rotate or revoke them rather than preserving global reach.
    if target_workspace == "*" and caller_role != "platform_admin":
        return False, "Wildcard tenant bindings require platform_admin."

    # platform_admin is the only role that may mint across organizations.
    if caller_role == "platform_admin":
        return True, "Platform admin allowed."

    # A principal bound to org_root/proj_root acts as org admin for target_org.
    if principal.organization_id in ("org_root", "org_system") and principal.project_id in ("proj_root",):
        return True, f"Org admin for {target_org} allowed."

    # Otherwise the caller is bound to a concrete workspace; restrict to that org.
    if target_org != principal.organization_id:
        return False, f"Organization boundary violation. Key organization {target_org} not controlled by caller {principal.organization_id}."

    # Organization administrators may administer any project/workspace inside
    # their own organization, but _can_delegate above still prevents them from
    # granting a role or privileged scope above their authority.
    if caller_role == "organization_admin":
        return True, f"Organization admin for {target_org} allowed."

    # Workspace admins and below may only mint into workspaces they control:
    # the same workspace they are bound to (plus org-scoped workspaces where the
    # caller is a workspace admin). For the v1 check, require exact workspace match.
    if target_workspace is not None and target_workspace != principal.tenant_id:
        return False, f"Workspace boundary violation. Caller bound to workspace {principal.tenant_id}, target {target_workspace}."

    return True, "Key mint permission granted."


class SecurityManager:
    """
    Enterprise identity and cryptographic authorization engine.
    Provides hashed API key validation, multi-tenant RBAC, fine-grained scopes,
    and immutable structured authorization audit trails.
    Supports centralized PostgreSQL cluster storage and SQLite local storage.
    """

    def __init__(
        self,
        db_path: str = "synapse_memory.db",
        connection_string: Optional[str] = None,
        fail_closed: bool = False,
        validate_schema_only: bool = False,
    ):
        self.db_path = db_path
        self.connection_string = connection_string
        if self.connection_string:
            validate_postgres_dsn(self.connection_string)
        self.fail_closed = fail_closed
        self._pool: Optional[Any] = None
        self._pool_lock = threading.RLock()
        self._pool_connection_owners: Dict[int, Any] = {}
        self._is_postgres = False
        # When validate_schema_only=True, the engine does not create auth tables
        # at startup; it only verifies they exist and are accessible. DDL must be
        # run ahead of time by the admin migration step (scripts/provision_db_roles.py
        # plus a dedicated auth-schema migration). Required for least-privilege
        # runtime roles that cannot execute DDL.
        self.validate_schema_only = validate_schema_only

        # Auth hot-path / abuse-protection state (P2). The gateway runs a single
        # shared SecurityManager instance, so this is shared across requests and
        # guarded by self._auth_lock.
        # token_hash -> (expires_at, record, cached_at); cached_at drives the
        # periodic revalidation that bounds cross-replica revocation delay (F-10).
        self._key_cache: Dict[str, Tuple[float, APIKeyRecord, float]] = {}
        # Monotonic generation prevents an in-flight authentication lookup
        # from repopulating the cache after a local key revocation commits.
        self._auth_cache_epoch = 0
        self._audit_buffer: List[
            Tuple[
                str, float, Optional[str], Optional[str], str, str, str,
                Optional[str], Optional[str],
            ]
        ] = []
        # Count rows temporarily removed from the visible buffer during a DB
        # flush so the capacity limit also covers in-flight writes.
        self._audit_buffer_inflight_count = 0
        # Reserve capacity for each direct strict-mode DB write before it starts;
        # otherwise many concurrent first-attempt failures could bypass the cap.
        self._audit_write_reservations = 0
        self._audit_buffer_overflow_total = 0
        self._auth_lock = threading.Lock()
        # Serialize database flushes without holding the auth/cache lock during I/O.
        self._audit_flush_lock = threading.Lock()
        self._last_audit_flush = 0.0
        self._ip_failures: Dict[str, List[float]] = defaultdict(list)
        self._ip_audited_failures: Dict[str, int] = defaultdict(int)

        if self.connection_string:
            if HAS_PSYCOPG2 and pool is not None:
                try:
                    pool_cls = getattr(pool, "ThreadedConnectionPool", None) or pool.SimpleConnectionPool
                    self._pool = pool_cls(1, 10, self.connection_string, connect_timeout=5)
                    self._is_postgres = True
                    logger.info("SecurityManager connected to centralized PostgreSQL authentication datastore.")
                except Exception as e:
                    self._is_postgres = False
                    self._pool = None
                    if self.fail_closed:
                        raise RuntimeError(
                            "Central PostgreSQL authentication datastore unavailable."
                        ) from None
                    logger.warning(
                        "Could not connect SecurityManager to PostgreSQL; falling back to SQLite (error_type=%s).",
                        _safe_error_type(e),
                    )
            else:
                self._is_postgres = False
                self._pool = None
                if self.fail_closed:
                    raise RuntimeError(
                        "Central PostgreSQL authentication datastore requested but psycopg2 database driver is unavailable."
                    )
                logger.warning(
                    f"psycopg2 unavailable; falling back to SQLite {db_path}."
                )

        # Initialize or validate auth tables. In validate_schema_only mode we only
        # confirm the tables exist and are readable; DDL is never issued here and
        # the root-key bootstrap happens through an explicit admin setup procedure.
        if self.validate_schema_only:
            self._validate_auth_tables()
            # The role-attribute and direct-session checks below are
            # PostgreSQL-specific. SQLite has no PostgreSQL roles or RLS
            # identity to verify; its schema is still validated above.
            if self._is_postgres:
                self._verify_db_usable()
        else:
            if self._is_postgres:
                try:
                    self._verify_admin_bootstrap_role()
                except Exception:
                    if self._pool is not None:
                        try:
                            self._pool.closeall()
                        except Exception:
                            pass
                    raise
            self._initialize_auth_tables()
            self._bootstrap_root_key()

    def _verify_admin_bootstrap_role(self) -> None:
        """Permit PostgreSQL DDL/bootstrap only through the direct migration role."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            expected_admin = os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")
            cur.execute(
                "SELECT session_user, current_user, r.rolsuper, r.rolbypassrls, "
                "r.rolinherit, r.rolreplication, r.rolcreatedb, r.rolcreaterole "
                "FROM pg_roles r WHERE r.rolname = current_user"
            )
            row = cur.fetchone()
            if (
                not row
                or row[0] != expected_admin
                or row[1] != expected_admin
                or any(bool(value) for value in row[2:])
            ):
                raise RuntimeError(
                    "PostgreSQL auth schema creation/root-key bootstrap is admin-only. "
                    "Connect directly as SYNAPSE_DB_ADMIN_ROLE or use "
                    "validate_schema_only=True with the runtime role."
                )
        finally:
            self._return_connection(conn)

    def _get_connection(self) -> Any:
        if self._is_postgres:
            with self._pool_lock:
                active_pool = self._pool
                if active_pool is not None:
                    conn = active_pool.getconn()
                    self._pool_connection_owners[id(conn)] = active_pool
                    return conn
            # Keep PostgreSQL semantics if a pool was retired. Never downgrade
            # auth storage to local SQLite after a PostgreSQL pool failure.
            if psycopg2 is None:
                raise RuntimeError(
                    "PostgreSQL auth connection pool is unavailable and the driver is not installed."
                )
            return psycopg2.connect(self.connection_string, connect_timeout=5)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _retire_connection_pool(self, pool_ref: Any, conn: Any) -> None:
        # Called under _pool_lock. Detach first so no new checkout can use a
        # pool whose internal checked-out registry may be inconsistent.
        if self._pool is pool_ref:
            self._pool = None
        for connection_id, owner in list(self._pool_connection_owners.items()):
            if owner is pool_ref:
                self._pool_connection_owners.pop(connection_id, None)
        try:
            # psycopg2 closeall() clears both idle and checked-out registries.
            # This instance is never reused; future requests connect directly.
            pool_ref.closeall()
        except Exception as exc:
            logger.warning(
                "Failed to close retired PostgreSQL auth pool (error_type=%s).",
                type(exc).__name__,
            )
        try:
            conn.close()
        except Exception:
            pass

    def _return_connection(self, conn: Any) -> None:
        if self._is_postgres:
            with self._pool_lock:
                active_pool = self._pool
                if active_pool is None:
                    # Direct connections and leases from a retired pool are
                    # closed directly; no old lease can enter a replacement pool.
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
                    # A successful rollback is mandatory before pool reuse.
                    conn.rollback()
                except Exception as exc:
                    logger.warning(
                        "Discarding PostgreSQL auth connection after rollback failure (error_type=%s).",
                        type(exc).__name__,
                    )
                    try:
                        active_pool.putconn(conn, close=True)
                    except Exception as discard_exc:
                        logger.warning(
                            "Failed to discard PostgreSQL auth connection (error_type=%s).",
                            type(discard_exc).__name__,
                        )
                        self._retire_connection_pool(active_pool, conn)
                    return
                try:
                    active_pool.putconn(conn)
                except Exception as exc:
                    logger.warning(
                        "Failed to return PostgreSQL auth connection (error_type=%s).",
                        type(exc).__name__,
                    )
                    self._retire_connection_pool(active_pool, conn)
            return
        try:
            conn.close()
        except Exception:
            pass

    def has_api_keys(self) -> bool:
        """Return only the configured/not-configured bit, never key metadata."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            if self._is_postgres:
                cur.execute("SELECT public.synapse_auth_has_any_keys()")
                row = cur.fetchone()
                return bool(row[0]) if row else False
            cur.execute("SELECT 1 FROM api_keys LIMIT 1")
            return cur.fetchone() is not None
        finally:
            self._return_connection(conn)

    def pool_stats(self) -> Dict[str, int]:
        """Live pool utilization for /metrics (no secrets)."""
        if not self._is_postgres or self._pool is None:
            return {"pool_size": 0, "in_use": 0}
        try:
            maxconn = getattr(self._pool, "maxconn", 10)
            used = maxconn - len(getattr(self._pool, "_pool", []))
            return {"pool_size": int(maxconn), "in_use": max(0, int(used))}
        except Exception:
            return {"pool_size": 0, "in_use": 0}

    def _initialize_auth_tables(self) -> None:
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            if self._is_postgres:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS api_keys (
                        key_id VARCHAR(128) PRIMARY KEY,
                        key_hash VARCHAR(128) NOT NULL UNIQUE,
                        name VARCHAR(256) NOT NULL,
                        organization_id VARCHAR(128) NOT NULL,
                        project_id VARCHAR(128) NOT NULL,
                        tenant_id VARCHAR(128) NOT NULL,
                        scopes TEXT NOT NULL,
                        role VARCHAR(64) NOT NULL,
                        is_active INTEGER NOT NULL DEFAULT 1,
                        expires_at DOUBLE PRECISION,
                        created_at DOUBLE PRECISION NOT NULL,
                        last_used_at DOUBLE PRECISION,
                        owner_id TEXT
                    );
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS auth_audit_logs (
                        id VARCHAR(128) PRIMARY KEY,
                        timestamp DOUBLE PRECISION NOT NULL,
                        key_id VARCHAR(128),
                        tenant_id VARCHAR(128),
                        route VARCHAR(256) NOT NULL,
                        action VARCHAR(64) NOT NULL,
                        outcome VARCHAR(64) NOT NULL,
                        client_ip VARCHAR(64),
                        metadata_json TEXT
                    );
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_keys_hash ON api_keys(key_hash);")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_keys_tenant ON api_keys(tenant_id);")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_audit_time ON auth_audit_logs(timestamp DESC);")
                conn.commit()
            else:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS api_keys (
                        key_id TEXT PRIMARY KEY,
                        key_hash TEXT NOT NULL UNIQUE,
                        name TEXT NOT NULL,
                        organization_id TEXT NOT NULL,
                        project_id TEXT NOT NULL,
                        tenant_id TEXT NOT NULL,
                        scopes TEXT NOT NULL,
                        role TEXT NOT NULL,
                        is_active INTEGER NOT NULL DEFAULT 1,
                        expires_at REAL,
                        created_at REAL NOT NULL,
                        last_used_at REAL,
                        owner_id TEXT
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS auth_audit_logs (
                        id TEXT PRIMARY KEY,
                        timestamp REAL NOT NULL,
                        key_id TEXT,
                        tenant_id TEXT,
                        route TEXT NOT NULL,
                        action TEXT NOT NULL,
                        outcome TEXT NOT NULL,
                        client_ip TEXT,
                        metadata_json TEXT
                    )
                """)
                audit_columns = {
                    row[1] for row in cur.execute("PRAGMA table_info(auth_audit_logs)").fetchall()
                }
                if "operation_id" not in audit_columns:
                    cur.execute("ALTER TABLE auth_audit_logs ADD COLUMN operation_id TEXT")
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS auth_key_operations (
                        operation_id TEXT PRIMARY KEY,
                        actor_key_id TEXT NOT NULL,
                        organization_id TEXT NOT NULL,
                        tenant_id TEXT NOT NULL,
                        idempotency_hash TEXT NOT NULL,
                        request_hash TEXT NOT NULL,
                        action TEXT NOT NULL CHECK (
                            action IN ('API_KEY_CREATE', 'API_KEY_REVOKE', 'API_KEY_ROTATE')
                        ),
                        outcome TEXT NOT NULL,
                        target_key_id TEXT,
                        replacement_key_id TEXT,
                        result_json TEXT NOT NULL,
                        secret_key_id TEXT,
                        secret_nonce TEXT,
                        secret_ciphertext TEXT,
                        secret_expires_at REAL,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        UNIQUE(actor_key_id, idempotency_hash)
                    )
                """)
                cur.execute("DROP INDEX IF EXISTS idx_auth_audit_operation_id_unique")
                cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_auth_audit_operation_id_unique "
                            "ON auth_audit_logs(operation_id, action, outcome) "
                            "WHERE operation_id IS NOT NULL")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_auth_key_operations_tenant_created "
                            "ON auth_key_operations(tenant_id, created_at DESC)")
                cur.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_auth_key_operations_one_pending_rotation "
                    "ON auth_key_operations(target_key_id) "
                    "WHERE action = 'API_KEY_ROTATE' AND outcome = 'PENDING_CONFIRMATION'"
                )
                cur.execute("CREATE INDEX IF NOT EXISTS idx_keys_hash ON api_keys(key_hash)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_keys_tenant ON api_keys(tenant_id)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_audit_time ON auth_audit_logs(timestamp DESC)")
                conn.commit()
        except Exception as e:
            try:
                conn.rollback()
            except Exception:
                pass
            if self.fail_closed:
                raise RuntimeError(
                    "Failed to initialize centralized authentication tables."
                ) from None
            logger.warning(
                "Error initializing auth tables (error_type=%s).",
                _safe_error_type(e),
            )
        finally:
            self._return_connection(conn)

    def _validate_auth_tables(self) -> None:
        """Read-only verification of the least-privilege auth schema.

        PostgreSQL runtime connections deliberately cannot read api_keys
        directly. Authentication is available only through the exact-hash
        SECURITY DEFINER function; management functions and audit RLS are
        checked before serving traffic. SQLite retains direct table reads.
        """
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            required_tables = ("api_keys", "auth_audit_logs", "auth_key_operations")
            for table in required_tables:
                if self._is_postgres:
                    cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                    row = cur.fetchone()
                    if not row or row[0] is None:
                        raise RuntimeError(
                            f"Auth table 'public.{table}' is missing. Apply schema migrations v14 and v20 "
                            "before starting the engine with SYNAPSE_APPLY_DB_SCHEMA=false."
                        )
                else:
                    cur.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                        (table,),
                    )
                    if cur.fetchone() is None:
                        raise RuntimeError(
                            f"Auth table '{table}' is missing. Run the admin auth-schema migration."
                        )

            if self._is_postgres:
                expected_owner = os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")
                cur.execute(
                    "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, "
                    "pg_get_userbyid(c.relowner) "
                    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND c.relname IN ('api_keys', 'auth_audit_logs', 'auth_key_operations') "
                    "AND c.relkind = 'r'"
                )
                relations = {row[0]: row for row in cur.fetchall()}
                for table in required_tables:
                    row = relations.get(table)
                    # The v20 operation ledger is FORCE RLS because its migration
                    # owner also executes SECURITY DEFINER lifecycle functions.
                    # Legacy auth tables retain ordinary RLS semantics.
                    expected_force_rls = table == "auth_key_operations"
                    if (
                        not row or not bool(row[1])
                        or bool(row[2]) != expected_force_rls
                        or row[3] != expected_owner
                    ):
                        force_requirement = (
                            "FORCE RLS" if expected_force_rls else "NO FORCE RLS"
                        )
                        raise RuntimeError(
                            f"Security violation: public.{table} must have RLS enabled, "
                            f"{force_requirement}, and be owned by {expected_owner}."
                        )

                cur.execute(
                    "SELECT p.polname, p.polcmd, p.polpermissive, p.polroles, "
                    "pg_get_expr(p.polqual, p.polrelid), pg_get_expr(p.polwithcheck, p.polrelid), "
                    "c.relname FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' "
                    "AND c.relname IN ('api_keys', 'auth_audit_logs', 'auth_key_operations')"
                )
                policies = cur.fetchall()
                by_table: Dict[str, List[Any]] = {
                    "api_keys": [],
                    "auth_audit_logs": [],
                    "auth_key_operations": [],
                }
                for policy in policies:
                    by_table[policy[6]].append(policy)
                for table, policy_name in (
                    ("api_keys", "auth_api_keys_org_policy"),
                    ("auth_audit_logs", "auth_audit_logs_tenant_policy"),
                    ("auth_key_operations", "auth_key_operations_tenant_policy"),
                ):
                    rows = by_table[table]
                    if len(rows) != 1:
                        raise RuntimeError(
                            f"Security violation: public.{table} must have exactly one RLS policy."
                        )
                    policy = rows[0]
                    roles = list(policy[3] or [])
                    using_expr = str(policy[4] or "").lower()
                    check_expr = str(policy[5] or "").lower()
                    if (
                        policy[0] != policy_name
                        or policy[1] != "*"
                        or not bool(policy[2])
                        or 0 not in roles
                        or "synapse_auth_context_valid" not in using_expr
                        or "synapse_auth_context_valid" not in check_expr
                    ):
                        raise RuntimeError(
                            f"Security violation: public.{table} RLS policy does not match "
                            "the required permissive ALL/PUBLIC signed-context policy."
                        )
                    if table == "auth_audit_logs" and (
                        "tenant_id is null" not in using_expr
                        or "'*'" not in using_expr
                        or "tenant_id is not null" not in check_expr
                    ):
                        raise RuntimeError(
                            "Security violation: auth_audit_logs must isolate NULL-tenant "
                            "events to signed system scope and forbid NULL-tenant caller inserts."
                        )

                    if table == "auth_key_operations" and (
                        "organization_id" not in using_expr
                        or "organization_id" not in check_expr
                        or "synapse_auth_context_valid" not in using_expr
                        or "synapse_auth_context_valid" not in check_expr
                    ):
                        raise RuntimeError(
                            "Security violation: auth_key_operations must use the exact "
                            "signed organization-context policy."
                        )

                cur.execute(
                    "SELECT has_table_privilege(current_user, 'public.api_keys', 'SELECT'), "
                    "has_table_privilege(current_user, 'public.api_keys', 'INSERT'), "
                    "has_table_privilege(current_user, 'public.api_keys', 'UPDATE'), "
                    "has_table_privilege(current_user, 'public.api_keys', 'DELETE'), "
                    "has_table_privilege(current_user, 'public.auth_audit_logs', 'SELECT'), "
                    "has_table_privilege(current_user, 'public.auth_audit_logs', 'INSERT'), "
                    "has_table_privilege(current_user, 'public.auth_audit_logs', 'UPDATE'), "
                    "has_table_privilege(current_user, 'public.auth_audit_logs', 'DELETE'), "
                    "has_table_privilege(current_user, 'public.api_keys', 'TRUNCATE'), "
                    "has_table_privilege(current_user, 'public.api_keys', 'REFERENCES'), "
                    "has_table_privilege(current_user, 'public.api_keys', 'TRIGGER'), "
                    "has_table_privilege(current_user, 'public.auth_audit_logs', 'TRUNCATE'), "
                    "has_table_privilege(current_user, 'public.auth_audit_logs', 'REFERENCES'), "
                    "has_table_privilege(current_user, 'public.auth_audit_logs', 'TRIGGER')"
                )
                privileges = cur.fetchone()
                if (
                    not privileges
                    or any(bool(value) for value in privileges[:4])
                    or not bool(privileges[4])
                    or not bool(privileges[5])
                    or bool(privileges[6])
                    or bool(privileges[7])
                    or any(bool(value) for value in privileges[8:])
                ):
                    raise RuntimeError(
                        "Security violation: runtime auth-table privileges do not match "
                        "the v14 no-direct-key-access / append-only-audit contract."
                    )

                cur.execute(
                    "SELECT a.attname, "
                    "has_column_privilege(current_user, 'public.api_keys', a.attname, 'SELECT'), "
                    "has_column_privilege(current_user, 'public.api_keys', a.attname, 'INSERT'), "
                    "has_column_privilege(current_user, 'public.api_keys', a.attname, 'UPDATE'), "
                    "has_column_privilege(current_user, 'public.api_keys', a.attname, 'REFERENCES') "
                    "FROM pg_attribute a "
                    "WHERE a.attrelid = 'public.api_keys'::regclass "
                    "AND a.attnum > 0 AND NOT a.attisdropped"
                )
                if any(any(bool(value) for value in row[1:]) for row in cur.fetchall()):
                    raise RuntimeError(
                        "Security violation: runtime role has column-level privileges "
                        "on public.api_keys."
                    )
                cur.execute(
                    "SELECT a.attname, "
                    "has_column_privilege(current_user, 'public.auth_audit_logs', a.attname, 'UPDATE'), "
                    "has_column_privilege(current_user, 'public.auth_audit_logs', a.attname, 'REFERENCES') "
                    "FROM pg_attribute a "
                    "WHERE a.attrelid = 'public.auth_audit_logs'::regclass "
                    "AND a.attnum > 0 AND NOT a.attisdropped"
                )
                if any(bool(value) for row in cur.fetchall() for value in row[1:]):
                    raise RuntimeError(
                        "Security violation: runtime role has column-level UPDATE/REFERENCES "
                        "on public.auth_audit_logs."
                    )

                cur.execute(
                    "SELECT has_table_privilege(current_user, 'public.auth_key_operations', 'SELECT'), "
                    "has_table_privilege(current_user, 'public.auth_key_operations', 'INSERT'), "
                    "has_table_privilege(current_user, 'public.auth_key_operations', 'UPDATE'), "
                    "has_table_privilege(current_user, 'public.auth_key_operations', 'DELETE'), "
                    "has_table_privilege(current_user, 'public.auth_key_operations', 'TRUNCATE'), "
                    "has_table_privilege(current_user, 'public.auth_key_operations', 'REFERENCES'), "
                    "has_table_privilege(current_user, 'public.auth_key_operations', 'TRIGGER')"
                )
                operation_privileges = cur.fetchone()
                if not operation_privileges or any(bool(value) for value in operation_privileges):
                    raise RuntimeError(
                        "Security violation: runtime role must not have direct privileges "
                        "on public.auth_key_operations; use the validated SECURITY DEFINER functions."
                    )

                cur.execute(
                    "SELECT a.attname, "
                    "has_column_privilege(current_user, 'public.auth_key_operations', a.attname, 'SELECT'), "
                    "has_column_privilege(current_user, 'public.auth_key_operations', a.attname, 'INSERT'), "
                    "has_column_privilege(current_user, 'public.auth_key_operations', a.attname, 'UPDATE'), "
                    "has_column_privilege(current_user, 'public.auth_key_operations', a.attname, 'REFERENCES') "
                    "FROM pg_catalog.pg_attribute a "
                    "WHERE a.attrelid = 'public.auth_key_operations'::regclass "
                    "AND a.attnum > 0 AND NOT a.attisdropped"
                )
                if any(bool(value) for row in cur.fetchall() for value in row[1:]):
                    raise RuntimeError(
                        "Security violation: runtime role has column-level privileges "
                        "on public.auth_key_operations."
                    )

                expected_functions = (
                    "public.synapse_auth_context_valid(text)",
                    "public.synapse_auth_has_any_keys()",
                    "public.synapse_auth_lookup_key(text)",
                    "public.synapse_auth_list_keys(text)",
                    "public.synapse_auth_create_key(text,text,text,text,text,text,text,text,double precision,double precision,text)",
                    "public.synapse_auth_touch_key(text,double precision)",
                    "public.synapse_auth_revoke_key(text)",
                    "public.synapse_auth_append_unattributed(text,double precision,text,text,text,text)",
                    "public.synapse_auth_prune_audit_logs(text,double precision)",
                    "public.synapse_auth_lookup_key_operation(text,text,text,text)",
                    "public.synapse_auth_record_key_operation(text,text,text,text,text,text,text,text,text,text,text,text,text,text,double precision,text,text,double precision)",
                    "public.synapse_auth_confirm_key_rotation(text,text,text,text,text,double precision,text,text)",
                    "public.synapse_auth_expire_pending_key_rotation(text,text,text,double precision,text,text)",
                    "public.synapse_auth_purge_expired_key_recovery_secrets(double precision,integer)",
                )
                for signature in expected_functions:
                    cur.execute(
                        "SELECT p.prosecdef, pg_get_userbyid(p.proowner), p.proconfig, "
                        "has_function_privilege(current_user, p.oid, 'EXECUTE'), "
                        "EXISTS (SELECT 1 FROM aclexplode(COALESCE(p.proacl, "
                        "acldefault('f', p.proowner))) acl "
                        "WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE') "
                        "FROM pg_proc p WHERE p.oid = to_regprocedure(%s)",
                        (signature,),
                    )
                    function_row = cur.fetchone()
                    config = function_row[2] if function_row else None
                    if (
                        not function_row
                        or not bool(function_row[0])
                        or function_row[1] != expected_owner
                        or list(config or []) != ["search_path=pg_catalog"]
                        or not bool(function_row[3])
                        or bool(function_row[4])
                    ):
                        raise RuntimeError(
                            f"Security violation: {signature} must be SECURITY DEFINER, "
                            "owned by the migration role, fixed-search-path, and executable "
                            "by the runtime role."
                        )

                # Schema v20 is accepted only when the runtime can invoke the two
                # narrowly scoped operation functions; function metadata is checked
                # above and the table remains inaccessible directly.
                cur.execute(
                    "SELECT a.attname FROM pg_catalog.pg_attribute a "
                    "WHERE a.attrelid = 'public.auth_audit_logs'::regclass "
                    "AND a.attname = 'operation_id' AND a.attnum > 0 AND NOT a.attisdropped"
                )
                if cur.fetchone() is None:
                    raise RuntimeError(
                        "Security violation: auth_audit_logs.operation_id is missing; apply schema migration v20."
                    )

                # The v15 migration extends the database-side scope
                # allowlist and makes revocation a one-time state transition.
                # Verify function bodies too: v14 has the same signatures and
                # grants, so metadata-only checks would let an unmigrated DB
                # start and then reject granular key creation at runtime.
                create_signature = (
                    "public.synapse_auth_create_key(text,text,text,text,text,text,text,text,"
                    "double precision,double precision,text)"
                )
                cur.execute(
                    "SELECT pg_get_functiondef(to_regprocedure(%s))",
                    (create_signature,),
                )
                create_definition_row = cur.fetchone()
                create_definition = (
                    str(create_definition_row[0]).lower()
                    if create_definition_row and create_definition_row[0]
                    else ""
                )
                required_granular_scopes = (
                    "auth:keys:list",
                    "auth:keys:create",
                    "auth:keys:revoke",
                    "auth:keys:rotate",
                    "security:audit:read",
                    "security:audit:export",
                    "security:audit:prune",
                )
                if any(create_definition.count(scope) < 2 for scope in required_granular_scopes):
                    raise RuntimeError(
                        "Security violation: PostgreSQL auth key-creation function "
                        "does not contain the v15 granular-scope allowlist and system-context guard."
                    )

                revoke_signature = "public.synapse_auth_revoke_key(text)"
                cur.execute(
                    "SELECT pg_get_functiondef(to_regprocedure(%s))",
                    (revoke_signature,),
                )
                revoke_definition_row = cur.fetchone()
                revoke_definition = (
                    str(revoke_definition_row[0]).lower()
                    if revoke_definition_row and revoke_definition_row[0]
                    else ""
                )
                if (
                    "k.is_active = 1" not in revoke_definition
                    or "synapse_auth_context_valid" not in revoke_definition
                ):
                    raise RuntimeError(
                        "Security violation: PostgreSQL auth-key revocation function "
                        "does not enforce the v15 active-state compare-and-set."
                    )

                # Function existence and EXECUTE are checked independently of
                # the row result: this call must succeed even on an empty table.
                cur.execute(
                    "SELECT * FROM public.synapse_auth_lookup_key(%s)",
                    ("0" * 64,),
                )
                cur.execute("SELECT public.synapse_auth_has_any_keys()")
            else:
                cur.execute("SELECT 1 FROM api_keys LIMIT 1")
                audit_columns = {
                    row[1] for row in cur.execute("PRAGMA table_info(auth_audit_logs)").fetchall()
                }
                if "operation_id" not in audit_columns:
                    raise RuntimeError(
                        "Security violation: auth_audit_logs.operation_id is missing; apply schema migration v20."
                    )
                operation_columns = {
                    row[1] for row in cur.execute("PRAGMA table_info(auth_key_operations)").fetchall()
                }
                required_operation_columns = {
                    "operation_id", "actor_key_id", "organization_id", "tenant_id",
                    "idempotency_hash", "request_hash", "action", "outcome",
                    "target_key_id", "replacement_key_id", "result_json",
                    "secret_key_id", "secret_nonce", "secret_ciphertext",
                    "secret_expires_at", "created_at", "updated_at",
                }
                if not required_operation_columns.issubset(operation_columns):
                    raise RuntimeError(
                        "Security violation: auth_key_operations schema is incomplete; apply migration v20."
                    )

            cur.execute("SELECT 1 FROM auth_audit_logs LIMIT 1")
            logger.info("Auth schema validation passed: v15 auth/RLS/function boundaries are intact.")
        except Exception as e:
            if self.fail_closed:
                logger.warning(
                    "Auth schema validation failed (error_type=%s).",
                    _safe_error_type(e),
                )
                raise RuntimeError("Auth schema validation failed.") from None
            logger.warning(
                "Auth schema validation warning (non-fail-closed, error_type=%s).",
                _safe_error_type(e),
            )
        finally:
            self._return_connection(conn)

    def _verify_db_usable(self) -> None:
        """Fail-closed verification that the PostgreSQL/authorization store is
        usable by this runtime role and is **not** a superuser/DDL role.

        Bootstrapping the engine against a schema it cannot read, or against a
        superuser that silently bypasses RLS, must fail clearly rather than
        silently degrading to an in-memory fallback.
        """
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            expected_runtime = os.environ.get("SYNAPSE_DB_RUNTIME_ROLE", "synapse_app")
            expected_admin = os.environ.get("SYNAPSE_DB_ADMIN_ROLE", "synapse_admin")
            cur.execute(
                "SELECT r.rolsuper, r.rolcanlogin, r.rolbypassrls, r.rolinherit, "
                "r.rolreplication, r.rolcreatedb, r.rolcreaterole, "
                "session_user = current_user, current_user, "
                "pg_has_role(current_user, %s, 'MEMBER') "
                "FROM pg_roles r WHERE r.rolname = current_user",
                (expected_admin,),
            )
            row = cur.fetchone()
            if row is None:
                raise RuntimeError(
                    "Cannot resolve the current PostgreSQL role; authentication "
                    "store is unusable. Run the migration step as a DBA role first."
                )
            (
                is_super, can_login, bypass_rls, inherit, replication,
                create_db, create_role, direct_session, current_role, admin_member
            ) = row
            if (
                is_super or bypass_rls or inherit or replication
                or create_db or create_role
            ):
                raise RuntimeError(
                    "Authentication store role must be NOSUPERUSER, NOBYPASSRLS, "
                    "NOINHERIT, NOREPLICATION, NOCREATEDB and NOCREATEROLE."
                )
            if not can_login or not direct_session or current_role != expected_runtime:
                raise RuntimeError(
                    f"Authentication store must connect directly as runtime role {expected_runtime}; "
                    "session_user/current_user role switching is not accepted."
                )
            if admin_member:
                raise RuntimeError(
                    f"Authentication runtime role must not be a member of migration role {expected_admin}."
                )
            logger.info(
                "Auth store verification passed: direct least-privilege runtime role %s.",
                current_role,
            )
        except Exception as e:
            if self.fail_closed:
                raise RuntimeError("Auth store verification failed.") from None
            logger.warning(
                "Auth store verification warning (non-fail-closed, error_type=%s).",
                _safe_error_type(e),
            )
        finally:
            self._return_connection(conn)

    @staticmethod
    def hash_secret(secret: str) -> str:
        """Computes SHA-256 digest of secret token."""
        return hashlib.sha256(secret.encode("utf-8")).hexdigest()

    def _format_sql(self, sql: str) -> str:
        if self._is_postgres:
            return sql.replace("?", "%s")
        return sql

    def _set_auth_context(
        self, cur: Any, scope_id: Optional[str], *, system_scope: bool = False
    ) -> None:
        """Set a transaction-bound signed organization/tenant scope for auth RLS.

        A wildcard is never inferred from a missing filter or accepted as a
        caller-supplied identifier. It requires the explicit system_scope path.
        """
        if not self._is_postgres:
            return
        if scope_id is None:
            if not system_scope:
                raise PermissionError(
                    "unscoped PostgreSQL auth-table access requires explicit system_scope=True"
                )
            scope = "*"
        else:
            if system_scope:
                raise ValueError("system_scope cannot be combined with a tenant/org filter")
            scope = scope_id
            if scope == "*" or not isinstance(scope, str) or not re.fullmatch(
                r"[A-Za-z0-9_.-]{1,128}", scope
            ):
                raise ValueError("auth scope must be a concrete organization/tenant identifier")
        raw_key = os.environ.get("SYNAPSE_TENANT_CONTEXT_HMAC_KEY", "").strip()
        if not re.fullmatch(r"[0-9a-fA-F]{64}", raw_key):
            raise RuntimeError(
                "SYNAPSE_TENANT_CONTEXT_HMAC_KEY must contain 64 hexadecimal characters "
                "to access PostgreSQL auth tables."
            )
        cur.execute(
            "SELECT pg_backend_pid() AS backend_pid, session_user AS session_user, "
            "current_database() AS database_name, pg_current_xact_id()::text AS transaction_id"
        )
        row = cur.fetchone()
        if not row:
            raise RuntimeError("could not resolve PostgreSQL identity for auth context")
        if hasattr(row, "keys"):
            backend_pid = row["backend_pid"]
            session_user = row["session_user"]
            database_name = row["database_name"]
            transaction_id = row["transaction_id"]
        else:
            backend_pid, session_user, database_name, transaction_id = row
        message = "\n".join((
            "synapse-memory-auth-v1",
            str(database_name),
            str(session_user),
            str(backend_pid),
            str(transaction_id),
            scope,
        )).encode("utf-8")
        signature = hmac.new(bytes.fromhex(raw_key), message, hashlib.sha256).hexdigest()
        cur.execute(
            "SELECT set_config('app.auth_scope', %s, true), "
            "set_config('app.auth_scope_signature', %s, true)",
            (scope, signature),
        )

    @staticmethod
    def _operation_request_hash(payload: Dict[str, Any]) -> str:
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _idempotency_digest(idempotency_key: str) -> str:
        if (
            not isinstance(idempotency_key, str)
            or len(idempotency_key) < 16
            or len(idempotency_key) > 200
            or not idempotency_key.isprintable()
            or idempotency_key.strip() != idempotency_key
        ):
            raise ValueError("Idempotency-Key must contain 16–200 printable characters.")
        return hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()

    @staticmethod
    def _operation_recovery_keys() -> List[Tuple[str, bytes]]:
        """Return the ordered API-key recovery ring (active key first).

        SYNAPSE_API_KEY_RECOVERY_KEYS uses comma-separated ``key-id:64-hex``
        entries. Entry zero encrypts new recovery envelopes; every configured
        version can decrypt envelopes carrying its exact stored key ID.
        The legacy single-key variables remain supported when the ring is empty.
        """
        configured = os.environ.get("SYNAPSE_API_KEY_RECOVERY_KEYS", "").strip()
        if configured:
            entries = configured.split(",")
            if len(entries) > 8:
                raise RuntimeError("SYNAPSE_API_KEY_RECOVERY_KEYS may contain at most 8 versions.")
            keys: List[Tuple[str, bytes]] = []
            seen_ids = set()
            seen_material = set()
            for entry in entries:
                key_id, separator, key_hex = entry.strip().partition(":")
                key_hex = key_hex.strip()
                if (not separator or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", key_id)
                        or not re.fullmatch(r"[0-9a-fA-F]{64}", key_hex)):
                    raise RuntimeError("Each SYNAPSE_API_KEY_RECOVERY_KEYS entry must be key-id:64-hex.")
                key = bytes.fromhex(key_hex)
                if key_id in seen_ids:
                    raise RuntimeError("SYNAPSE_API_KEY_RECOVERY_KEYS contains a duplicate key ID.")
                if key in seen_material:
                    raise RuntimeError("SYNAPSE_API_KEY_RECOVERY_KEYS contains duplicate key material.")
                seen_ids.add(key_id)
                seen_material.add(key)
                keys.append((key_id, key))
            return keys

        # Backward-compatible single-key mode.
        key_hex = os.environ.get("SYNAPSE_API_KEY_RECOVERY_KEY", "").strip()
        key_id = os.environ.get("SYNAPSE_API_KEY_RECOVERY_KEY_ID", "v1").strip()
        if not re.fullmatch(r"[0-9a-fA-F]{64}", key_hex):
            raise RuntimeError("SYNAPSE_API_KEY_RECOVERY_KEY must be a 32-byte hexadecimal secret.")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", key_id):
            raise RuntimeError("SYNAPSE_API_KEY_RECOVERY_KEY_ID is invalid.")
        return [(key_id, bytes.fromhex(key_hex))]

    @staticmethod
    def _operation_recovery_key() -> Tuple[str, bytes]:
        """Return the active (first) recovery key for new envelopes."""
        return SecurityManager._operation_recovery_keys()[0]

    @staticmethod
    def _operation_aad(
        operation_id: str, actor_key_id: str, tenant_id: str,
        action: str, request_hash: str,
    ) -> bytes:
        return "\\0".join(
            (operation_id, actor_key_id, tenant_id, action, request_hash)
        ).encode("utf-8")

    def _encrypt_operation_secret(
        self, token: str, operation_id: str, actor_key_id: str,
        tenant_id: str, action: str, request_hash: str,
    ) -> Tuple[str, str, str]:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key_id, key = self._operation_recovery_key()
        nonce = secrets.token_bytes(12)
        ciphertext = AESGCM(key).encrypt(
            nonce, token.encode("utf-8"),
            self._operation_aad(operation_id, actor_key_id, tenant_id, action, request_hash),
        )
        return (
            key_id,
            base64.urlsafe_b64encode(nonce).decode("ascii"),
            base64.urlsafe_b64encode(ciphertext).decode("ascii"),
        )

    def _decrypt_operation_secret(self, operation: Dict[str, Any]) -> str:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        expires_at = operation.get("secret_expires_at")
        # The PostgreSQL lookup path checks this envelope against
        # clock_timestamp() using a read-only query under the caller's signed
        # tenant context. Rechecking with a replica's local clock could reject
        # a valid recovery on a fast host. SQLite uses its local host clock.
        if not expires_at or (
            not self._is_postgres and time.time() >= float(expires_at)
        ):
            raise APIKeyOperationRecoveryExpired(
                "The operation committed, but its one-time credential recovery window has expired."
            )
        stored_key_id = str(operation.get("secret_key_id") or "")
        keyring = dict(self._operation_recovery_keys())
        key = keyring.get(stored_key_id)
        if key is None:
            raise RuntimeError(
                "The required API-key recovery key version is unavailable; no replacement credential was generated."
            )
        try:
            nonce = base64.urlsafe_b64decode(str(operation["secret_nonce"]).encode("ascii"))
            ciphertext = base64.urlsafe_b64decode(
                str(operation["secret_ciphertext"]).encode("ascii")
            )
            token = AESGCM(key).decrypt(
                nonce, ciphertext,
                self._operation_aad(
                    str(operation["operation_id"]),
                    str(operation["actor_key_id"]),
                    str(operation["tenant_id"]),
                    str(operation["action"]),
                    str(operation["request_hash"]),
                ),
            )
        except (KeyError, ValueError, TypeError, InvalidTag):
            raise RuntimeError(
                "The stored API-key recovery envelope failed authentication."
            ) from None
        return token.decode("utf-8")

    @staticmethod
    def _decode_operation_json(value: Any) -> Dict[str, Any]:
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        raise RuntimeError("Database returned an invalid API-key operation record.")

    def _expire_pending_rotation_if_needed(
        self, cur: Any, operation: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Expire unrecovered credentials using the authoritative backend clock."""
        if (
            operation.get("action") == "API_KEY_CREATE"
            and operation.get("outcome") == "CREATED"
            and operation.get("secret_ciphertext") is not None
        ):
            expiry = operation.get("secret_expires_at")
            if self._is_postgres:
                # The PostgreSQL runtime role cannot UPDATE auth_key_operations.
                # Check the authoritative database clock and suppress recovery
                # in this response; schema v26 performs the durable purge and
                # linked audit write under its signed system-scope function.
                cur.execute("SELECT EXTRACT(EPOCH FROM pg_catalog.clock_timestamp())")
                clock_row = cur.fetchone()
                if not clock_row or clock_row[0] is None:
                    raise RuntimeError("Database clock is unavailable for credential recovery.")
                backend_now = float(clock_row[0])
            else:
                backend_now = time.time()
            try:
                expiry_value = float(expiry) if expiry is not None else None
            except (TypeError, ValueError, OverflowError):
                expiry_value = None
            if (
                expiry_value is None
                or not math.isfinite(expiry_value)
                or backend_now >= expiry_value
            ):
                operation = dict(operation)
                operation["secret_key_id"] = None
                operation["secret_nonce"] = None
                operation["secret_ciphertext"] = None
                operation["secret_expires_at"] = None
                if self._is_postgres:
                    # Do not write directly to the protected ledger. The
                    # scheduled v26 system-scope purge clears the stored
                    # envelope and records its terminal audit evidence.
                    return operation
                timestamp = time.time()
                operation_id = str(operation["operation_id"])
                metadata = json.dumps(
                    {
                        "operation_id": operation_id,
                        "target_key_id": operation.get("target_key_id"),
                        "reason": "recovery_window_expired",
                    },
                    sort_keys=True, separators=(",", ":"),
                )
                cur.execute(
                    "UPDATE auth_key_operations SET secret_key_id = NULL, "
                    "secret_nonce = NULL, secret_ciphertext = NULL, "
                    "secret_expires_at = NULL, updated_at = ? "
                    "WHERE operation_id = ? AND secret_ciphertext IS NOT NULL",
                    (timestamp, operation_id),
                )
                if cur.rowcount == 1:
                    cur.execute(
                        "INSERT INTO auth_audit_logs "
                        "(id, timestamp, key_id, tenant_id, route, action, outcome, "
                        "client_ip, metadata_json, operation_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            "audit_" + operation_id + "_recovery_expired",
                            timestamp, operation.get("actor_key_id"),
                            operation.get("tenant_id"),
                            "/api/auth/keys/create/recovery-expire",
                            "API_KEY_CREATE", "API_KEY_CREATE:RECOVERY_EXPIRED",
                            None, metadata, operation_id,
                        ),
                    )
                operation = dict(operation)
                operation["secret_key_id"] = None
                operation["secret_nonce"] = None
                operation["secret_ciphertext"] = None
                operation["secret_expires_at"] = None
            return operation

        if (
            operation.get("action") != "API_KEY_ROTATE"
            or operation.get("outcome") != "PENDING_CONFIRMATION"
        ):
            return operation

        operation_id = str(operation["operation_id"])
        organization_id = str(operation["organization_id"])
        tenant_id = str(operation["tenant_id"])

        if self._is_postgres:
            # Do not gate this call using the API process clock. The database
            # function compares the recovery deadline with clock_timestamp()
            # while holding the original-key and operation-row locks.
            cur.execute(
                "SELECT public.synapse_auth_expire_pending_key_rotation("
                "%s, %s, %s, EXTRACT(EPOCH FROM pg_catalog.clock_timestamp()), %s, %s)",
                (
                    operation_id, organization_id, tenant_id,
                    "/api/auth/keys/rotate/expire", None,
                ),
            )
            row = cur.fetchone()
            result = self._decode_operation_json(row[0]) if row and row[0] else {}
            if (
                result.get("denied")
                or result.get("conflict")
                or result.get("not_found")
            ):
                raise APIKeyOperationConflict(
                    "Pending rotation changed while expiry cleanup was running."
                )
            status_value = result.get("status")
            if status_value not in (
                "PENDING_CONFIRMATION", "EXPIRED", "ROTATED", "ABORTED"
            ):
                raise RuntimeError(
                    "Database returned an unknown pending-rotation state."
                )
            operation = dict(operation)
            operation["outcome"] = status_value
            if status_value != "PENDING_CONFIRMATION":
                operation["secret_key_id"] = None
                operation["secret_nonce"] = None
                operation["secret_ciphertext"] = None
                operation["secret_expires_at"] = None
            return operation

        expiry = operation.get("secret_expires_at")
        if expiry is not None and time.time() < float(expiry):
            return operation

        timestamp = time.time()
        replacement_key_id = str(operation.get("replacement_key_id") or "")
        cur.execute(
            "UPDATE api_keys SET is_active = 0 WHERE key_id = ? "
            "AND organization_id = ? AND tenant_id = ? AND is_active = 1",
            (replacement_key_id, organization_id, tenant_id),
        )
        cur.execute(
            "UPDATE auth_key_operations SET outcome = 'EXPIRED', "
            "secret_key_id = NULL, secret_nonce = NULL, secret_ciphertext = NULL, "
            "secret_expires_at = NULL, updated_at = ? "
            "WHERE operation_id = ? AND outcome = 'PENDING_CONFIRMATION'",
            (timestamp, operation_id),
        )
        if cur.rowcount != 1:
            raise APIKeyOperationConflict(
                "Pending rotation changed while expiry cleanup was running."
            )
        metadata = json.dumps(
            {
                "operation_id": operation_id,
                "target_key_id": operation.get("target_key_id"),
                "replacement_key_id": replacement_key_id,
            },
            sort_keys=True, separators=(",", ":"),
        )
        cur.execute(
            "INSERT INTO auth_audit_logs "
            "(id, timestamp, key_id, tenant_id, route, action, outcome, "
            "client_ip, metadata_json, operation_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "audit_" + operation_id + "_expired", timestamp,
                operation.get("actor_key_id"), tenant_id,
                "/api/auth/keys/rotate/expire", "API_KEY_ROTATE",
                "API_KEY_ROTATE:EXPIRED", None, metadata, operation_id,
            ),
        )
        operation = dict(operation)
        operation["outcome"] = "EXPIRED"
        operation["secret_key_id"] = None
        operation["secret_nonce"] = None
        operation["secret_ciphertext"] = None
        operation["secret_expires_at"] = None
        return operation

    def _lookup_key_operation(
        self, cur: Any, actor_key_id: str, idempotency_hash: str,
        organization_id: str, tenant_id: str,
    ) -> Optional[Dict[str, Any]]:
        if self._is_postgres:
            cur.execute(
                "SELECT public.synapse_auth_lookup_key_operation(%s, %s, %s, %s)",
                (actor_key_id, idempotency_hash, organization_id, tenant_id),
            )
            row = cur.fetchone()
            value = row[0] if row else None
            if value is None:
                return None
            operation = self._decode_operation_json(value)
            if operation.get("scope_conflict"):
                raise APIKeyOperationConflict(
                    "This Idempotency-Key is already bound to another organization or tenant."
                )
            return self._expire_pending_rotation_if_needed(cur, operation)

        sql = self._format_sql(
            "SELECT * FROM auth_key_operations "
            "WHERE actor_key_id = ? AND idempotency_hash = ?"
        )
        cur.execute(sql, (actor_key_id, idempotency_hash))
        row = cur.fetchone()
        if row is None:
            return None
        operation = dict(row)
        if (
            operation.get("organization_id") != organization_id
            or operation.get("tenant_id") != tenant_id
        ):
            raise APIKeyOperationConflict(
                "This Idempotency-Key is already bound to another organization or tenant."
            )
        return self._expire_pending_rotation_if_needed(cur, operation)

    def purge_expired_api_key_recovery_secrets(self, batch_size: int = 100) -> int:
        """Atomically clear expired create/rotation envelopes and audit the purge.

        PostgreSQL uses one narrowly scoped SECURITY DEFINER function under an
        explicitly signed system context. SQLite performs the same mutations
        inside BEGIN IMMEDIATE. The operation ledger metadata is retained.
        """
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or not 1 <= batch_size <= 1000:
            raise ValueError("batch_size must be an integer between 1 and 1000")

        timestamp = time.time()
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            if self._is_postgres:
                self._set_auth_context(cur, None, system_scope=True)
                cur.execute(
                    "SELECT public.synapse_auth_purge_expired_key_recovery_secrets(%s, %s)",
                    (timestamp, batch_size),
                )
                row = cur.fetchone()
                if not row:
                    raise RuntimeError("PostgreSQL recovery-envelope purge returned no result")
                purged = int(row[0] or 0)
            else:
                cur.execute("BEGIN IMMEDIATE")
                purged = 0
                create_batch_size = (batch_size + 1) // 2
                cur.execute(
                    "SELECT operation_id, actor_key_id, tenant_id, target_key_id "
                    "FROM auth_key_operations WHERE action = 'API_KEY_CREATE' "
                    "AND outcome = 'CREATED' AND secret_ciphertext IS NOT NULL "
                    "AND secret_expires_at <= ? ORDER BY secret_expires_at, created_at, operation_id LIMIT ?",
                    (timestamp, create_batch_size),
                )
                create_operations = cur.fetchall()
                for row in create_operations:
                    operation = dict(row) if hasattr(row, "keys") else {
                        "operation_id": row[0], "actor_key_id": row[1],
                        "tenant_id": row[2], "target_key_id": row[3],
                    }
                    operation_id = str(operation["operation_id"])
                    cur.execute(
                        "UPDATE auth_key_operations SET secret_key_id = NULL, "
                        "secret_nonce = NULL, secret_ciphertext = NULL, "
                        "secret_expires_at = NULL, updated_at = ? "
                        "WHERE operation_id = ? AND action = 'API_KEY_CREATE' "
                        "AND outcome = 'CREATED' AND secret_ciphertext IS NOT NULL "
                        "AND secret_expires_at <= ?",
                        (timestamp, operation_id, timestamp),
                    )
                    if cur.rowcount != 1:
                        continue
                    metadata = json.dumps(
                        {
                            "operation_id": operation_id,
                            "target_key_id": operation.get("target_key_id"),
                            "reason": "recovery_window_expired",
                        },
                        sort_keys=True, separators=(",", ":"),
                    )
                    cur.execute(
                        "INSERT INTO auth_audit_logs "
                        "(id, timestamp, key_id, tenant_id, route, action, outcome, "
                        "client_ip, metadata_json, operation_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            "audit_" + operation_id + "_recovery_expired", timestamp,
                            operation.get("actor_key_id"), operation.get("tenant_id"),
                            "/api/auth/keys/recovery-expire", "API_KEY_CREATE",
                            "API_KEY_CREATE:RECOVERY_EXPIRED", None, metadata, operation_id,
                        ),
                    )
                    purged += 1

                remaining_batch_size = max(0, batch_size - purged)
                cur.execute(
                    "SELECT operation_id, actor_key_id, organization_id, tenant_id, "
                    "target_key_id, replacement_key_id FROM auth_key_operations "
                    "WHERE action = 'API_KEY_ROTATE' AND outcome = 'PENDING_CONFIRMATION' "
                    "AND secret_ciphertext IS NOT NULL AND secret_expires_at <= ? "
                    "ORDER BY secret_expires_at, created_at, operation_id LIMIT ?",
                    (timestamp, remaining_batch_size),
                )
                rotation_operations = cur.fetchall()
                for row in rotation_operations:
                    operation = dict(row) if hasattr(row, "keys") else {
                        "operation_id": row[0], "actor_key_id": row[1],
                        "organization_id": row[2], "tenant_id": row[3],
                        "target_key_id": row[4], "replacement_key_id": row[5],
                    }
                    operation_id = str(operation["operation_id"])
                    organization_id = str(operation["organization_id"])
                    tenant_id = str(operation["tenant_id"])
                    cur.execute(
                        "UPDATE api_keys SET is_active = 0 WHERE key_id = ? "
                        "AND organization_id = ? AND tenant_id = ? AND is_active = 1",
                        (str(operation.get("replacement_key_id") or ""), organization_id, tenant_id),
                    )
                    cur.execute(
                        "UPDATE auth_key_operations SET outcome = 'EXPIRED', "
                        "secret_key_id = NULL, secret_nonce = NULL, secret_ciphertext = NULL, "
                        "secret_expires_at = NULL, updated_at = ? "
                        "WHERE operation_id = ? AND action = 'API_KEY_ROTATE' "
                        "AND outcome = 'PENDING_CONFIRMATION' AND secret_expires_at <= ?",
                        (timestamp, operation_id, timestamp),
                    )
                    if cur.rowcount != 1:
                        continue
                    metadata = json.dumps(
                        {
                            "operation_id": operation_id,
                            "target_key_id": operation.get("target_key_id"),
                            "replacement_key_id": operation.get("replacement_key_id"),
                            "reason": "recovery_window_expired",
                        },
                        sort_keys=True, separators=(",", ":"),
                    )
                    cur.execute(
                        "INSERT INTO auth_audit_logs "
                        "(id, timestamp, key_id, tenant_id, route, action, outcome, "
                        "client_ip, metadata_json, operation_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            "audit_" + operation_id + "_expired", timestamp,
                            operation.get("actor_key_id"), tenant_id,
                            "/api/auth/keys/rotate/expire", "API_KEY_ROTATE",
                            "API_KEY_ROTATE:EXPIRED", None, metadata, operation_id,
                        ),
                    )
                    purged += 1

            conn.commit()
            return purged
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._return_connection(conn)

    def _record_key_operation(self, cur: Any, operation: Dict[str, Any]) -> Dict[str, Any]:
        allowed_outcomes = {
            "API_KEY_CREATE": {"CREATED"},
            "API_KEY_REVOKE": {"REVOKED", "ALREADY_REVOKED"},
            "API_KEY_ROTATE": {"PENDING_CONFIRMATION"},
        }
        action = operation.get("action")
        outcome = operation.get("outcome")
        if (
            not isinstance(action, str)
            or not isinstance(outcome, str)
            or outcome not in allowed_outcomes.get(action, set())
        ):
            raise ValueError("Invalid action/outcome pair for durable API-key operation.")
        if self._is_postgres:
            cur.execute(
                "SELECT public.synapse_auth_record_key_operation("
                "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                "EXTRACT(EPOCH FROM pg_catalog.clock_timestamp()))",
                (
                    operation["operation_id"], operation["actor_key_id"],
                    operation["organization_id"], operation["tenant_id"],
                    operation["idempotency_hash"], operation["request_hash"],
                    operation["action"], operation["outcome"],
                    operation.get("target_key_id"), operation.get("replacement_key_id"),
                    operation["result_json"], operation.get("secret_key_id"),
                    operation.get("secret_nonce"), operation.get("secret_ciphertext"),
                    operation.get("secret_expires_at"), operation["route"],
                    operation.get("client_ip"),
                ),
            )
            row = cur.fetchone()
            if not row or row[0] is None:
                raise RuntimeError("Database rejected the durable API-key operation.")
            result = self._decode_operation_json(row[0])
            if result.get("denied") or result.get("invalid") or result.get("invalid_target"):
                raise PermissionError("Database rejected the API-key operation boundary.")
            if result.get("scope_conflict"):
                raise APIKeyOperationConflict(
                    "This Idempotency-Key is already bound to another organization or tenant."
                )
            if result.get("pending_conflict"):
                raise APIKeyOperationConflict(
                    "A non-expired rotation is already pending for this API key."
                )
            return result

        if operation.get("action") == "API_KEY_ROTATE":
            cur.execute(
                self._format_sql(
                    "SELECT * FROM auth_key_operations "
                    "WHERE action = ? AND outcome = ? AND target_key_id = ? "
                    "AND organization_id = ? AND tenant_id = ?"
                ),
                (
                    "API_KEY_ROTATE", "PENDING_CONFIRMATION",
                    operation.get("target_key_id"), operation["organization_id"],
                    operation["tenant_id"],
                ),
            )
            pending_row = cur.fetchone()
            if pending_row is not None:
                pending = self._expire_pending_rotation_if_needed(cur, dict(pending_row))
                if pending.get("outcome") == "PENDING_CONFIRMATION":
                    raise APIKeyOperationConflict(
                        "A non-expired rotation is already pending for this API key."
                    )

        cur.execute(
            self._format_sql(
                "INSERT INTO auth_key_operations ("
                "operation_id, actor_key_id, organization_id, tenant_id, "
                "idempotency_hash, request_hash, action, outcome, target_key_id, "
                "replacement_key_id, result_json, secret_key_id, secret_nonce, "
                "secret_ciphertext, secret_expires_at, created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            ),
            (
                operation["operation_id"], operation["actor_key_id"],
                operation["organization_id"], operation["tenant_id"],
                operation["idempotency_hash"], operation["request_hash"],
                operation["action"], operation["outcome"],
                operation.get("target_key_id"), operation.get("replacement_key_id"),
                operation["result_json"], operation.get("secret_key_id"),
                operation.get("secret_nonce"), operation.get("secret_ciphertext"),
                operation.get("secret_expires_at"), operation["timestamp"],
                operation["timestamp"],
            ),
        )
        metadata = json.dumps(
            {
                "operation_id": operation["operation_id"],
                "target_key_id": operation.get("target_key_id"),
                "replacement_key_id": operation.get("replacement_key_id"),
            },
            sort_keys=True, separators=(",", ":"),
        )
        cur.execute(
            self._format_sql(
                "INSERT INTO auth_audit_logs "
                "(id, timestamp, key_id, tenant_id, route, action, outcome, "
                "client_ip, metadata_json, operation_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            ),
            (
                "audit_" + operation["operation_id"], operation["timestamp"],
                operation["actor_key_id"], operation["tenant_id"], operation["route"],
                operation["action"], operation["action"] + ":" + operation["outcome"],
                operation.get("client_ip"), metadata, operation["operation_id"],
            ),
        )
        result = dict(operation)
        result["created"] = True
        return result

    def _new_api_key_material(
        self, name: str, organization_id: str, project_id: str, tenant_id: str,
        scopes: Optional[List[str]], role: str, ttl_days: Optional[float],
        owner_id: Optional[str],
    ) -> Tuple[str, APIKeyRecord]:
        key_id = f"key_{secrets.token_hex(6)}"
        full_token = f"syn_live_{key_id}_{secrets.token_urlsafe(32)}"
        if ttl_days is not None:
            if isinstance(ttl_days, bool) or not isinstance(ttl_days, (int, float)):
                raise ValueError("ttl_days must be a finite non-negative number or None")
            ttl_value = float(ttl_days)
            if not math.isfinite(ttl_value) or ttl_value < 0:
                raise ValueError("ttl_days must be a finite non-negative number or None")
        else:
            ttl_value = 0.0
        now = time.time()
        expires_at = now + (ttl_value * 86400) if ttl_value > 0 else None
        record = APIKeyRecord(
            key_id=key_id, key_hash=self.hash_secret(full_token), name=name,
            organization_id=organization_id, project_id=project_id,
            tenant_id=tenant_id, scopes=canonicalize_scopes(scopes),
            role=canonicalize_role(role), is_active=True, expires_at=expires_at,
            created_at=now, last_used_at=None, owner_id=owner_id,
        )
        return full_token, record

    def _insert_key_in_transaction(self, cur: Any, record: APIKeyRecord) -> None:
        values = (
            record.key_id, record.key_hash, record.name, record.organization_id,
            record.project_id, record.tenant_id, json.dumps(record.scopes),
            record.role, record.expires_at, record.created_at, record.owner_id,
        )
        if self._is_postgres:
            cur.execute(
                "SELECT public.synapse_auth_create_key("
                "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                values,
            )
            created = cur.fetchone()
            if not created or not bool(created[0]):
                raise PermissionError("Database rejected API-key creation outside signed organization scope.")
        else:
            cur.execute(
                self._format_sql(
                    "INSERT INTO api_keys (key_id, key_hash, name, organization_id, "
                    "project_id, tenant_id, scopes, role, is_active, expires_at, "
                    "created_at, last_used_at, owner_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
                ),
                (
                    record.key_id, record.key_hash, record.name, record.organization_id,
                    record.project_id, record.tenant_id, json.dumps(record.scopes),
                    record.role, 1, record.expires_at, record.created_at, None,
                    record.owner_id,
                ),
            )

    def _operation_response(
        self, operation: Dict[str, Any], *, replayed: bool,
        include_secret: bool,
    ) -> Dict[str, Any]:
        result = operation.get("result_json", "{}")
        result = self._decode_operation_json(result)
        response = {
            "operation_id": operation["operation_id"],
            "status": operation.get("outcome"),
            "action": operation.get("action"),
            "result": result,
            "replayed": replayed,
        }
        if include_secret and operation.get("secret_ciphertext"):
            response["api_key"] = self._decrypt_operation_secret(operation)
        elif include_secret and operation.get("action") in ("API_KEY_CREATE", "API_KEY_ROTATE"):
            raise APIKeyOperationRecoveryExpired(
                "The operation committed, but the one-time credential is no longer recoverable."
            )
        return response

    def _find_existing_key_operation(
        self, actor_key_id: str, idempotency_hash: str,
        organization_id: str, tenant_id: str, *,
        system_scope: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Preflight idempotency lookup before generating any new secret material."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            if not self._is_postgres:
                cur.execute("BEGIN IMMEDIATE")
            else:
                self._set_auth_context(
                    cur, None if system_scope else organization_id,
                    system_scope=system_scope,
                )
            operation = self._lookup_key_operation(
                cur, actor_key_id, idempotency_hash, organization_id, tenant_id
            )
            conn.commit()
            return operation
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._return_connection(conn)

    def _commit_idempotent_operation(
        self, conn: Any, *, actor_key_id: str, idempotency_hash: str,
        organization_id: str, tenant_id: str, request_hash: str,
        system_scope: bool, include_secret: bool,
    ) -> Optional[Dict[str, Any]]:
        """Commit, resolving a lost commit acknowledgement through a fresh lookup.

        If the commit acknowledgement is lost, a retry with the same idempotency
        key is safe. Never generate a replacement operation until that lookup
        confirms no committed result exists.
        """
        try:
            conn.commit()
            return None
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            try:
                existing = self._find_existing_key_operation(
                    actor_key_id, idempotency_hash, organization_id, tenant_id,
                    system_scope=system_scope,
                )
            except Exception:
                existing = None
            if existing is None:
                raise APIKeyOperationOutcomeUnknown(
                    "The database commit outcome is unknown; retry using the same Idempotency-Key."
                ) from None
            if existing.get("request_hash") != request_hash:
                raise APIKeyOperationConflict(
                    "The committed idempotency key is bound to a different request."
                ) from None
            return self._operation_response(
                existing, replayed=True, include_secret=include_secret
            )

    def create_api_key_operation(
        self, *, name: str, organization_id: str, project_id: str,
        tenant_id: str, scopes: Optional[List[str]], role: str,
        ttl_days: Optional[float], owner_id: Optional[str],
        actor_key_id: str, idempotency_key: str, route: str,
        client_ip: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a key and its operation/audit rows in one idempotent transaction."""
        idem_hash = self._idempotency_digest(idempotency_key)
        request = {
            "action": "API_KEY_CREATE", "name": name,
            "organization_id": organization_id, "project_id": project_id,
            "tenant_id": tenant_id, "scopes": canonicalize_scopes(scopes),
            "role": canonicalize_role(role), "ttl_days": ttl_days,
            "owner_id": owner_id,
        }
        request_hash = self._operation_request_hash(request)
        system_scope = (
            tenant_id == "*" or canonicalize_role(role) == "platform_admin"
            or bool(_ADMIN_ONLY_SCOPES.intersection(canonicalize_scopes(scopes)))
        )
        existing = self._find_existing_key_operation(
            actor_key_id, idem_hash, organization_id, tenant_id,
            system_scope=system_scope,
        )
        if existing:
            if existing.get("request_hash") != request_hash:
                raise APIKeyOperationConflict(
                    "This Idempotency-Key was already used with a different request."
                )
            return self._operation_response(existing, replayed=True, include_secret=True)
        operation_id = "op_" + secrets.token_hex(16)
        token, record = self._new_api_key_material(
            name, organization_id, project_id, tenant_id, scopes, role, ttl_days, owner_id
        )
        secret_key_id, secret_nonce, secret_ciphertext = self._encrypt_operation_secret(
            token, operation_id, actor_key_id, tenant_id, "API_KEY_CREATE", request_hash
        )
        now = time.time()
        result_json = json.dumps(
            {
                "key_id": record.key_id, "name": record.name,
                "organization_id": record.organization_id,
                "project_id": record.project_id, "tenant_id": record.tenant_id,
                "scopes": record.scopes, "role": record.role,
                "expires_at": record.expires_at, "created_at": record.created_at,
                "owner_id": record.owner_id,
            },
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
        operation = {
            "operation_id": operation_id, "actor_key_id": actor_key_id,
            "organization_id": organization_id, "tenant_id": tenant_id,
            "idempotency_hash": idem_hash, "request_hash": request_hash,
            "action": "API_KEY_CREATE", "outcome": "CREATED",
            "target_key_id": record.key_id, "replacement_key_id": None,
            "result_json": result_json, "secret_key_id": secret_key_id,
            "secret_nonce": secret_nonce, "secret_ciphertext": secret_ciphertext,
            "secret_expires_at": min(record.expires_at, now + 86400.0)
            if record.expires_at is not None else now + 86400.0,
            "route": route,
            "client_ip": client_ip, "timestamp": now,
        }
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            if not self._is_postgres:
                cur.execute("BEGIN IMMEDIATE")
            else:
                system_scope = (
                    tenant_id == "*" or record.role == "platform_admin"
                    or bool(_ADMIN_ONLY_SCOPES.intersection(record.scopes))
                )
                self._set_auth_context(
                    cur, None if system_scope else organization_id,
                    system_scope=system_scope,
                )
            existing = self._lookup_key_operation(
                cur, actor_key_id, idem_hash, organization_id, tenant_id
            )
            if existing:
                if existing.get("outcome") == "EXPIRED":
                    conn.commit()
                else:
                    conn.rollback()
                if existing.get("request_hash") != request_hash:
                    raise APIKeyOperationConflict(
                        "This Idempotency-Key was already used with a different request."
                    )
                return self._operation_response(existing, replayed=True, include_secret=True)
            self._insert_key_in_transaction(cur, record)
            saved = self._record_key_operation(cur, operation)
            if saved.get("created") is False:
                conn.rollback()
                if saved.get("request_hash") != request_hash:
                    raise APIKeyOperationConflict(
                        "This Idempotency-Key was already used with a different request."
                    )
                return self._operation_response(saved, replayed=True, include_secret=True)
            resolved = self._commit_idempotent_operation(
                conn, actor_key_id=actor_key_id, idempotency_hash=idem_hash,
                organization_id=organization_id, tenant_id=tenant_id,
                request_hash=request_hash, system_scope=system_scope,
                include_secret=True,
            )
            return resolved or self._operation_response(
                saved, replayed=False, include_secret=True
            )
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._return_connection(conn)

    def revoke_api_key_operation(
        self, *, key_id: str, organization_id: str, tenant_id: str,
        actor_key_id: str, idempotency_key: str, route: str,
        client_ip: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Revoke a key and durably record its operation/audit event atomically."""
        idem_hash = self._idempotency_digest(idempotency_key)
        request_hash = self._operation_request_hash(
            {"action": "API_KEY_REVOKE", "key_id": key_id,
             "organization_id": organization_id, "tenant_id": tenant_id}
        )
        operation_id = "op_" + secrets.token_hex(16)
        now = time.time()
        operation: Dict[str, Any] = {
            "operation_id": operation_id, "actor_key_id": actor_key_id,
            "organization_id": organization_id, "tenant_id": tenant_id,
            "idempotency_hash": idem_hash, "request_hash": request_hash,
            "action": "API_KEY_REVOKE", "outcome": "REVOKED",
            "target_key_id": key_id, "replacement_key_id": None,
            "result_json": json.dumps(
                {"key_id": key_id}, sort_keys=True, separators=(",", ":")
            ),
            "secret_key_id": None, "secret_nonce": None, "secret_ciphertext": None,
            "secret_expires_at": None, "route": route, "client_ip": client_ip,
            "timestamp": now,
        }
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            if not self._is_postgres:
                cur.execute("BEGIN IMMEDIATE")
            else:
                self._set_auth_context(cur, organization_id)
            existing = self._lookup_key_operation(
                cur, actor_key_id, idem_hash, organization_id, tenant_id
            )
            if existing:
                conn.rollback()
                if existing.get("request_hash") != request_hash:
                    raise APIKeyOperationConflict(
                        "This Idempotency-Key was already used with a different request."
                    )
                return self._operation_response(existing, replayed=True, include_secret=False)
            if self._is_postgres:
                cur.execute(
                    "SELECT public.synapse_auth_revoke_key(%s)", (key_id,)
                )
                row = cur.fetchone()
                changed = bool(row[0]) if row else False
            else:
                cur.execute(
                    "UPDATE api_keys SET is_active = 0 "
                    "WHERE key_id = ? AND organization_id = ? AND tenant_id = ? AND is_active = 1",
                    (key_id, organization_id, tenant_id),
                )
                changed = cur.rowcount > 0
            operation["outcome"] = "REVOKED" if changed else "ALREADY_REVOKED"
            operation["result_json"] = json.dumps(
                {"key_id": key_id, "status": operation["outcome"]},
                sort_keys=True, separators=(",", ":"),
            )
            saved = self._record_key_operation(cur, operation)
            if saved.get("created") is False:
                conn.rollback()
                if saved.get("request_hash") != request_hash:
                    raise APIKeyOperationConflict(
                        "This Idempotency-Key was already used with a different request."
                    )
                return self._operation_response(saved, replayed=True, include_secret=False)
            resolved = self._commit_idempotent_operation(
                conn, actor_key_id=actor_key_id, idempotency_hash=idem_hash,
                organization_id=organization_id, tenant_id=tenant_id,
                request_hash=request_hash, system_scope=False,
                include_secret=False,
            )
            if changed:
                with self._auth_lock:
                    self._auth_cache_epoch += 1
                self._evict_cached_key(key_id)
            return resolved or self._operation_response(
                saved, replayed=False, include_secret=False
            )
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._return_connection(conn)

    def rotate_api_key_operation(
        self, *, old: Dict[str, Any], actor_key_id: str,
        idempotency_key: str, route: str, client_ip: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Atomically create a replacement, revoke the old key, and record evidence."""
        organization_id = str(old.get("organization_id") or "")
        tenant_id = str(old.get("tenant_id") or "")
        if not organization_id or not tenant_id:
            raise ValueError("The target API key has no valid organization/tenant binding.")
        idem_hash = self._idempotency_digest(idempotency_key)
        request_hash = self._operation_request_hash(
            {"action": "API_KEY_ROTATE", "key_id": old.get("key_id"),
             "organization_id": organization_id, "project_id": old.get("project_id"),
             "tenant_id": tenant_id, "scopes": old.get("scopes"),
             "role": old.get("role"), "expires_at": old.get("expires_at")}
        )
        system_scope = (
            tenant_id == "*" or str(old.get("role")) == "platform_admin"
            or bool(_ADMIN_ONLY_SCOPES.intersection(list(old.get("scopes") or [])))
        )
        existing = self._find_existing_key_operation(
            actor_key_id, idem_hash, organization_id, tenant_id,
            system_scope=system_scope,
        )
        if existing:
            if existing.get("request_hash") != request_hash:
                raise APIKeyOperationConflict(
                    "This Idempotency-Key was already used with a different request."
                )
            return self._operation_response(existing, replayed=True, include_secret=True)
        operation_id = "op_" + secrets.token_hex(16)
        now = time.time()
        original_expiry = old.get("expires_at")
        target_expiry: Optional[float] = None
        if original_expiry is not None:
            target_expiry = float(original_expiry)
            if not math.isfinite(target_expiry) or target_expiry <= now:
                raise ValueError("An expired or invalid API key cannot be rotated.")
        recovery_expiry = now + 86400.0
        pending_expiry = min(target_expiry, recovery_expiry) if target_expiry is not None else recovery_expiry
        ttl_days = (pending_expiry - now) / 86400.0
        if ttl_days <= 0:
            raise ValueError("The target key expires too soon to complete rotation safely.")
        token, replacement = self._new_api_key_material(
            str(old.get("name") or "rotated"), organization_id,
            str(old.get("project_id") or "proj_default"), tenant_id,
            list(old.get("scopes") or []), str(old.get("role") or "developer"),
            ttl_days, old.get("owner_id") or actor_key_id,
        )
        secret_key_id, secret_nonce, secret_ciphertext = self._encrypt_operation_secret(
            token, operation_id, actor_key_id, tenant_id, "API_KEY_ROTATE", request_hash
        )
        result_json = json.dumps(
            {
                "old_key_id": str(old["key_id"]), "key_id": replacement.key_id,
                "name": replacement.name, "organization_id": replacement.organization_id,
                "project_id": replacement.project_id, "tenant_id": replacement.tenant_id,
                "scopes": replacement.scopes, "role": replacement.role,
                "expires_at": target_expiry, "recovery_expires_at": pending_expiry,
                "created_at": replacement.created_at,
                "owner_id": replacement.owner_id,
            },
            sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
        operation = {
            "operation_id": operation_id, "actor_key_id": actor_key_id,
            "organization_id": organization_id, "tenant_id": tenant_id,
            "idempotency_hash": idem_hash, "request_hash": request_hash,
            "action": "API_KEY_ROTATE", "outcome": "PENDING_CONFIRMATION",
            "target_key_id": str(old["key_id"]),
            "replacement_key_id": replacement.key_id,
            "result_json": result_json, "secret_key_id": secret_key_id,
            "secret_nonce": secret_nonce, "secret_ciphertext": secret_ciphertext,
            "secret_expires_at": pending_expiry, "route": route,
            "client_ip": client_ip, "timestamp": now,
        }
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            if not self._is_postgres:
                cur.execute("BEGIN IMMEDIATE")
            else:
                system_scope = (
                    tenant_id == "*" or replacement.role == "platform_admin"
                    or bool(_ADMIN_ONLY_SCOPES.intersection(replacement.scopes))
                )
                self._set_auth_context(
                    cur, None if system_scope else organization_id,
                    system_scope=system_scope,
                )
            existing = self._lookup_key_operation(
                cur, actor_key_id, idem_hash, organization_id, tenant_id
            )
            if existing:
                conn.rollback()
                if existing.get("request_hash") != request_hash:
                    raise APIKeyOperationConflict(
                        "This Idempotency-Key was already used with a different request."
                    )
                return self._operation_response(existing, replayed=True, include_secret=True)
            if not self._is_postgres:
                cur.execute(
                    "SELECT is_active FROM api_keys "
                    "WHERE key_id = ? AND organization_id = ? AND tenant_id = ?",
                    (str(old["key_id"]), organization_id, tenant_id),
                )
                old_state = cur.fetchone()
                if old_state is None or not bool(old_state[0]):
                    raise APIKeyOperationConflict(
                        "The target API key changed concurrently; rotation was not prepared."
                    )
            self._insert_key_in_transaction(cur, replacement)
            # The old key intentionally remains active until the replacement
            # proves possession through confirm_key_rotation_operation().
            saved = self._record_key_operation(cur, operation)
            if saved.get("created") is False:
                conn.rollback()
                if saved.get("request_hash") != request_hash:
                    raise APIKeyOperationConflict(
                        "This Idempotency-Key was already used with a different request."
                    )
                return self._operation_response(saved, replayed=True, include_secret=True)
            resolved = self._commit_idempotent_operation(
                conn, actor_key_id=actor_key_id, idempotency_hash=idem_hash,
                organization_id=organization_id, tenant_id=tenant_id,
                request_hash=request_hash, system_scope=system_scope,
                include_secret=True,
            )
            return resolved or self._operation_response(
                saved, replayed=False, include_secret=True
            )
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._return_connection(conn)

    def confirm_api_key_rotation_operation(
        self, *, operation_id: str, replacement_key_id: str,
        replacement_key_hash: str, organization_id: str, tenant_id: str,
        route: str, client_ip: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Confirm rotation only when the replacement credential proves possession."""
        if not re.fullmatch(r"op_[0-9a-f]{32}", operation_id or ""):
            raise ValueError("Invalid API-key rotation operation identifier.")
        if not re.fullmatch(r"[0-9a-f]{64}", replacement_key_hash or ""):
            raise ValueError("Invalid replacement credential proof.")
        if not organization_id or not tenant_id:
            raise ValueError("Organization and tenant context are required.")
        timestamp = time.time()
        conn = self._get_connection()
        old_key_id: Optional[str] = None
        try:
            cur = conn.cursor()
            if self._is_postgres:
                self._set_auth_context(cur, organization_id)
                cur.execute(
                    "SELECT public.synapse_auth_confirm_key_rotation("
                    "%s, %s, %s, %s, %s, "
                    "EXTRACT(EPOCH FROM pg_catalog.clock_timestamp()), %s, %s)",
                    (
                        operation_id, replacement_key_id, replacement_key_hash,
                        organization_id, tenant_id, route, client_ip,
                    ),
                )
                row = cur.fetchone()
                if not row or row[0] is None:
                    raise RuntimeError("Database rejected the rotation confirmation.")
                result = self._decode_operation_json(row[0])
                if result.get("denied"):
                    raise PermissionError("Replacement credential does not prove possession.")
                if result.get("not_found"):
                    raise KeyError("Rotation operation was not found in this organization.")
                if result.get("conflict"):
                    raise APIKeyOperationConflict(
                        "The original API key changed before rotation confirmation."
                    )
                status_value = result.get("status")
                old_key_id = result.get("old_key_id")
                if status_value not in ("ROTATED", "EXPIRED", "PENDING_CONFIRMATION", "ABORTED"):
                    raise RuntimeError("Database returned an unknown rotation state.")
                conn.commit()
                if result.get("status") == "ABORTED":
                    self._evict_cached_key(replacement_key_id)
                    raise APIKeyOperationConflict(
                        "The original API key was revoked before rotation confirmation."
                    )
                if result.get("status") == "ROTATED" and result.get("old_key_id"):
                    with self._auth_lock:
                        self._auth_cache_epoch += 1
                    self._evict_cached_key(str(result["old_key_id"]))
                elif result.get("status") == "EXPIRED":
                    self._evict_cached_key(replacement_key_id)
                return result

            cur.execute("BEGIN IMMEDIATE")
            row = cur.execute(
                "SELECT * FROM auth_key_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise KeyError("Rotation operation was not found.")
            operation = dict(row)
            if (
                operation.get("action") != "API_KEY_ROTATE"
                or operation.get("organization_id") != organization_id
                or operation.get("tenant_id") != tenant_id
                or operation.get("replacement_key_id") != replacement_key_id
            ):
                raise PermissionError("Rotation operation is outside the replacement credential scope.")
            replacement = cur.execute(
                "SELECT key_hash, is_active FROM api_keys "
                "WHERE key_id = ? AND organization_id = ? AND tenant_id = ?",
                (replacement_key_id, organization_id, tenant_id),
            ).fetchone()
            if (
                replacement is None
                or not bool(replacement["is_active"])
                or not hmac.compare_digest(str(replacement["key_hash"]), replacement_key_hash)
            ):
                raise PermissionError("Replacement credential does not prove possession.")
            old_key_id = str(operation["target_key_id"])
            current_status = operation.get("outcome")
            if current_status == "ROTATED":
                conn.commit()
                return {
                    "status": "ROTATED", "operation_id": operation_id,
                    "old_key_id": old_key_id, "replacement_key_id": replacement_key_id,
                }
            if current_status != "PENDING_CONFIRMATION":
                conn.commit()
                return {
                    "status": current_status, "operation_id": operation_id,
                    "old_key_id": old_key_id, "replacement_key_id": replacement_key_id,
                }

            old_state = cur.execute(
                "SELECT is_active FROM api_keys "
                "WHERE key_id = ? AND organization_id = ? AND tenant_id = ?",
                (old_key_id, organization_id, tenant_id),
            ).fetchone()
            if old_state is None or not bool(old_state["is_active"]):
                cur.execute(
                    "UPDATE api_keys SET is_active = 0 "
                    "WHERE key_id = ? AND organization_id = ? AND tenant_id = ?",
                    (replacement_key_id, organization_id, tenant_id),
                )
                cur.execute(
                    "UPDATE auth_key_operations SET outcome = 'ABORTED', "
                    "secret_key_id = NULL, secret_nonce = NULL, secret_ciphertext = NULL, "
                    "secret_expires_at = NULL, updated_at = ? "
                    "WHERE operation_id = ? AND outcome = 'PENDING_CONFIRMATION'",
                    (timestamp, operation_id),
                )
                if cur.rowcount != 1:
                    raise APIKeyOperationConflict("Rotation operation changed concurrently.")
                metadata = json.dumps(
                    {
                        "operation_id": operation_id,
                        "target_key_id": old_key_id,
                        "replacement_key_id": replacement_key_id,
                        "reason": "original_key_revoked_before_confirmation",
                    },
                    sort_keys=True, separators=(",", ":"),
                )
                cur.execute(
                    "INSERT INTO auth_audit_logs "
                    "(id, timestamp, key_id, tenant_id, route, action, outcome, "
                    "client_ip, metadata_json, operation_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "audit_" + operation_id + "_aborted",
                        timestamp, replacement_key_id, tenant_id, route,
                        "API_KEY_ROTATE", "API_KEY_ROTATE:ABORTED",
                        client_ip, metadata, operation_id,
                    ),
                )
                conn.commit()
                self._evict_cached_key(replacement_key_id)
                raise APIKeyOperationConflict(
                    "The original API key was revoked before rotation confirmation."
                )

            expired_at = operation.get("secret_expires_at")
            final_status = "ROTATED"
            if expired_at is None or timestamp >= float(expired_at):
                final_status = "EXPIRED"
                cur.execute(
                    "UPDATE api_keys SET is_active = 0 WHERE key_id = ? "
                    "AND organization_id = ? AND tenant_id = ? AND is_active = 1",
                    (replacement_key_id, organization_id, tenant_id),
                )
            else:
                target_result = self._decode_operation_json(operation.get("result_json", "{}"))
                cur.execute(
                    "UPDATE api_keys SET expires_at = ? "
                    "WHERE key_id = ? AND organization_id = ? AND tenant_id = ? AND is_active = 1",
                    (
                        target_result.get("expires_at"), replacement_key_id,
                        organization_id, tenant_id,
                    ),
                )
                if cur.rowcount != 1:
                    raise APIKeyOperationConflict(
                        "The replacement API key is no longer active."
                    )
                cur.execute(
                    "UPDATE api_keys SET is_active = 0 WHERE key_id = ? "
                    "AND organization_id = ? AND tenant_id = ? AND is_active = 1",
                    (old_key_id, organization_id, tenant_id),
                )
                if cur.rowcount != 1:
                    raise APIKeyOperationConflict(
                        "The original API key changed before rotation confirmation."
                    )
                with self._auth_lock:
                    self._auth_cache_epoch += 1
            cur.execute(
                "UPDATE auth_key_operations SET outcome = ?, secret_key_id = NULL, "
                "secret_nonce = NULL, secret_ciphertext = NULL, secret_expires_at = NULL, "
                "updated_at = ? WHERE operation_id = ? AND outcome = 'PENDING_CONFIRMATION'",
                (final_status, timestamp, operation_id),
            )
            if cur.rowcount != 1:
                raise APIKeyOperationConflict("Rotation operation changed concurrently.")
            metadata = json.dumps(
                {
                    "operation_id": operation_id,
                    "target_key_id": old_key_id,
                    "replacement_key_id": replacement_key_id,
                },
                sort_keys=True, separators=(",", ":"),
            )
            audit_id = "audit_" + operation_id + ("_expired" if final_status == "EXPIRED" else "_confirmed")
            cur.execute(
                "INSERT INTO auth_audit_logs "
                "(id, timestamp, key_id, tenant_id, route, action, outcome, "
                "client_ip, metadata_json, operation_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    audit_id, timestamp, replacement_key_id, tenant_id, route,
                    "API_KEY_ROTATE", "API_KEY_ROTATE:" + final_status,
                    client_ip, metadata, operation_id,
                ),
            )
            conn.commit()
            if final_status == "ROTATED" and old_key_id:
                with self._auth_lock:
                    self._auth_cache_epoch += 1
                self._evict_cached_key(old_key_id)
            elif final_status == "EXPIRED":
                self._evict_cached_key(replacement_key_id)
            if final_status == "EXPIRED":
                return {
                    "status": "EXPIRED", "operation_id": operation_id,
                    "old_key_id": old_key_id, "replacement_key_id": replacement_key_id,
                }
            return {
                "status": "ROTATED", "operation_id": operation_id,
                "old_key_id": old_key_id, "replacement_key_id": replacement_key_id,
            }
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._return_connection(conn)

    def generate_api_key(
        self,
        name: str,
        organization_id: str = "org_default",
        project_id: str = "proj_default",
        tenant_id: str = "default",
        scopes: Optional[List[str]] = None,
        role: str = "developer",
        ttl_days: Optional[float] = 365,
        owner_id: Optional[str] = None,
    ) -> Tuple[str, APIKeyRecord]:
        """
        Generates a secure API key with prefix: syn_live_<key_id>_<secret>
        Only the SHA-256 hash is persisted. The full token is returned once.

        The role and scopes are taken verbatim from the authorized caller: they are
        NOT upgraded automatically, and a caller can never mint an 'admin' key by
        submitting role='admin' or including 'admin' in scopes by accident. The
        caller's own role (see _can_delegate) is validated by the route that
        invokes this method.
        """
        if self.fail_closed:
            raise RuntimeError(
                "Non-idempotent key creation is disabled in fail-closed mode; "
                "use create_api_key_operation()."
            )

        key_id = f"key_{secrets.token_hex(6)}"
        secret_part = secrets.token_urlsafe(32)
        full_token = f"syn_live_{key_id}_{secret_part}"
        key_hash = self.hash_secret(full_token)

        if ttl_days is not None:
            if isinstance(ttl_days, bool) or not isinstance(ttl_days, (int, float)):
                raise ValueError("ttl_days must be a finite non-negative number or None")
            ttl_value = float(ttl_days)
            if not math.isfinite(ttl_value) or ttl_value < 0:
                raise ValueError("ttl_days must be a finite non-negative number or None")
        else:
            ttl_value = 0.0
        now = time.time()
        expires_at = (now + (ttl_value * 86400)) if ttl_value > 0 else None
        # NEVER auto-promote 'admin': the role/scopes above are authoritative and
        # come from the authenticated caller, so submitting role='admin' yields an
        # admin-scoped key only if that caller is actually allowed to delegate it.
        # Deny-by-default at the storage boundary as well (F-01): only canonical
        # roles and known scopes are ever persisted, so no downstream reader can
        # meet an ambiguous "admin" role or an unknown scope. Raise before any
        # DB write happens.
        scopes_list = canonicalize_scopes(scopes)
        canonical_role = canonicalize_role(role)

        record = APIKeyRecord(
            key_id=key_id,
            key_hash=key_hash,
            name=name,
            organization_id=organization_id,
            project_id=project_id,
            tenant_id=tenant_id,
            scopes=scopes_list,
            role=canonical_role,
            is_active=True,
            expires_at=expires_at,
            created_at=now,
            last_used_at=None,
            owner_id=owner_id,
        )

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            values = (
                record.key_id,
                record.key_hash,
                record.name,
                record.organization_id,
                record.project_id,
                record.tenant_id,
                json.dumps(record.scopes),
                record.role,
                record.expires_at,
                record.created_at,
                record.owner_id,
            )
            if self._is_postgres:
                requires_system_scope = (
                    record.tenant_id == "*"
                    or record.role == "platform_admin"
                    or bool(_ADMIN_ONLY_SCOPES.intersection(record.scopes))
                )
                if requires_system_scope:
                    self._set_auth_context(cur, None, system_scope=True)
                else:
                    self._set_auth_context(cur, record.organization_id)
                cur.execute(
                    "SELECT public.synapse_auth_create_key("
                    "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    values,
                )
                result = cur.fetchone()
                created = result[0] if result else False
                if not created:
                    raise PermissionError(
                        "database rejected API-key creation outside the signed organization scope"
                    )
            else:
                sql = """
                    INSERT INTO api_keys (
                        key_id, key_hash, name, organization_id, project_id,
                        tenant_id, scopes, role, is_active, expires_at,
                        created_at, last_used_at, owner_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """
                cur.execute(self._format_sql(sql), (
                    record.key_id, record.key_hash, record.name,
                    record.organization_id, record.project_id, record.tenant_id,
                    json.dumps(record.scopes), record.role, 1,
                    record.expires_at, record.created_at, None, record.owner_id,
                ))
            conn.commit()
        finally:
            self._return_connection(conn)

        return full_token, record

    def _bootstrap_root_key(self) -> None:
        """Bootstraps default root/admin key from environment if table is empty."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT count(*) FROM api_keys")
            row = cur.fetchone()
            count = int(row[0] if isinstance(row, (tuple, list)) else row["count"] if isinstance(row, dict) else row[0])
            if count == 0:
                env_key = os.environ.get("SYNAPSE_API_KEY")
                if env_key:
                    key_hash = self.hash_secret(env_key)
                    sql = self._format_sql("""
                        INSERT INTO api_keys (
                            key_id, key_hash, name, organization_id, project_id,
                            tenant_id, scopes, role, is_active, expires_at,
                            created_at, last_used_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, NULL)
                    """)
                    created_at = time.time()
                    cur.execute(sql, (
                        "key_root_bootstrap",
                        key_hash,
                        "Bootstrap Root API Key",
                        "org_root",
                        "proj_root",
                        "default",
                        json.dumps([
                            "admin", "memories:read", "memories:write", "memories:delete",
                            "security:audit",
                            "auth:keys:list", "auth:keys:create",
                            "auth:keys:revoke", "auth:keys:rotate",
                            "security:audit:read", "security:audit:export",
                            "security:audit:prune",
                        ]),
                        "admin",
                        created_at
                    ))
                    # Bootstrap is an administrative credential mutation. Keep
                    # its audit evidence in the same transaction and never store
                    # the environment token or its hash in the audit row.
                    cur.execute(
                        self._format_sql(
                            "INSERT INTO auth_audit_logs "
                            "(id, timestamp, key_id, tenant_id, route, action, outcome, "
                            "client_ip, metadata_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                        ),
                        (
                            "audit_bootstrap_" + secrets.token_hex(12),
                            created_at,
                            "key_root_bootstrap",
                            "default",
                            "/internal/auth/bootstrap",
                            "API_KEY_BOOTSTRAP",
                            "SUCCESS",
                            None,
                            json.dumps(
                                {"key_id": "key_root_bootstrap", "source": "environment"},
                                sort_keys=True, separators=(",", ":"),
                            ),
                        ),
                    )
                    conn.commit()
                    logger.info("Bootstrapped root API key from SYNAPSE_API_KEY.")
        except Exception as e:
            try:
                conn.rollback()
            except Exception:
                pass
            if self.fail_closed:
                raise RuntimeError(
                    "Failed to durably bootstrap root API key and audit evidence."
                ) from None
            logger.warning(
                "Failed to bootstrap root key (error_type=%s).",
                _safe_error_type(e),
            )
        finally:
            self._return_connection(conn)

    def _env_master_revoked_or_expired(self, env_token: str) -> Optional[str]:
        """Honor DB revocation/expiry for the env master key hash, if present.

        Returns the DENIED_* outcome string when a matching api_keys row is
        revoked or expired, else None (env master still valid).
        """
        try:
            conn = self._get_connection()
            try:
                cur = conn.cursor()
                if self._is_postgres:
                    cur.execute(
                        "SELECT is_active, expires_at "
                        "FROM public.synapse_auth_lookup_key(%s)",
                        (self.hash_secret(env_token),),
                    )
                else:
                    sql = self._format_sql("SELECT is_active, expires_at FROM api_keys WHERE key_hash = ?")
                    cur.execute(sql, (self.hash_secret(env_token),))
                row = cur.fetchone()
                if not row:
                    return None
                data = dict(row) if not isinstance(row, (tuple, list)) else {"is_active": row[0], "expires_at": row[1]}
                if not data.get("is_active"):
                    return "DENIED_REVOKED"
                if data.get("expires_at") and time.time() > float(data["expires_at"]):
                    return "DENIED_EXPIRED"
                return None
            finally:
                self._return_connection(conn)
        except Exception as e:
            if self._is_postgres and self.fail_closed:
                logger.error(
                    "Env-master revocation check failed closed (error_type=%s).",
                    _safe_error_type(e),
                )
                return "DENIED_AUTH_LOOKUP_UNAVAILABLE"
            logger.warning(
                "Env-master revocation check failed (legacy fail-open, error_type=%s).",
                _safe_error_type(e),
            )
            return None

    def validate_api_key(
        self,
        token: str,
        required_scope: Optional[str] = None,
        requested_tenant_id: Optional[str] = None,
        route: str = "/",
        action: str = "ACCESS",
        client_ip: Optional[str] = None
    ) -> Tuple[bool, Optional[APIKeyRecord], str]:
        """
        Validates API token against cryptographic hash, checks expiration, revocation,
        scopes, and multi-tenant authorization boundaries.

        Successful lookups are cached briefly (_AUTH_KEY_CACHE_TTL) so a hot key
        does not hit the database, the last_used_at write, or the audit sink on
        every request. Revoked keys are evicted from the cache by revoke_api_key.
        """
        if not token:
            self._log_audit(None, requested_tenant_id, route, action, "DENIED_MISSING_TOKEN", client_ip)
            return False, None, "Missing API token"

        # Rate limit unauthenticated attempts by IP before any database/auth work.
        # A flood of invalid keys is rejected here instead of reaching the keys
        # table or writing an audit row per attempt.
        if client_ip and self._is_ip_rate_limited(client_ip):
            return False, None, "Too many failed attempts. Try again later."

        # Environment master-key fallback. This is an explicit bootstrap
        # credential, not a permanent bypass: it is only honored when the
        # caller explicitly opts in via SYNAPSE_ALLOW_ENV_MASTER_KEY=true, it
        # is rejected when a DB row with the same hash is revoked/expired,
        # and every use is audit-logged. Prefer DB-backed keys with an owner,
        # expiry and revocation state; disable the env master in production.
        expected_env_key = os.environ.get("SYNAPSE_API_KEY")
        allow_env_master = os.environ.get("SYNAPSE_ALLOW_ENV_MASTER_KEY", "false").lower() == "true"
        if expected_env_key and allow_env_master and hmac.compare_digest(token.encode("utf-8"), expected_env_key.encode("utf-8")):
            revoked_or_expired = self._env_master_revoked_or_expired(expected_env_key)
            if revoked_or_expired is not None:
                self._log_audit("key_env_master", requested_tenant_id or "default", route, action, revoked_or_expired, client_ip)
                return False, None, "Environment master key is revoked or expired"
            # The environment master key is a platform-internal principal.
            # Give it the granular operational scopes explicitly; do not treat
            # legacy "admin" or "security:audit" as wildcard grants.
            admin_record = APIKeyRecord(
                key_id="key_env_master",
                key_hash=self.hash_secret(token),
                name="Environment Master Key",
                organization_id="org_system",
                project_id="proj_system",
                tenant_id=requested_tenant_id or "default",
                scopes=[
                    "admin", "memories:read", "memories:write", "memories:delete",
                    "security:audit",
                    "auth:keys:list", "auth:keys:create",
                    "auth:keys:revoke", "auth:keys:rotate",
                    "security:audit:read", "security:audit:export",
                    "security:audit:prune",
                ],
                role="platform_admin",
                is_active=True,
                expires_at=None,
                created_at=time.time(),
                last_used_at=time.time()
            )
            if required_scope and not scope_satisfied(admin_record, required_scope):
                self._log_audit("key_env_master", requested_tenant_id or "default", route, action, f"DENIED_INSUFFICIENT_SCOPE:{required_scope}", client_ip)
                return False, None, f"Insufficient scopes. Required: {required_scope}"
            self._log_audit(admin_record.key_id, requested_tenant_id or admin_record.tenant_id, route, action, "ALLOWED", client_ip)
            return True, admin_record, "Authenticated"

        token_hash = self.hash_secret(token)
        now = time.time()

        # Brief key-lookup cache: skip the DB, the last_used_at write and the
        # audit write on a cache hit for an active, non-expired key. Scope and
        # tenant checks are still enforced in memory so a cached key can never
        # bypass authorization.
        cached = self._get_cached_key(token_hash, now)
        if cached is not None:
            record = cached
            if record.expires_at and now > record.expires_at:
                self._evict_cached_key(record.key_id)
                self._log_audit(record.key_id, requested_tenant_id or record.tenant_id, route, action, "DENIED_EXPIRED", client_ip)
                return False, record, "API token has expired"
            if required_scope:
                if not scope_satisfied(record, required_scope):
                    self._log_audit(
                        record.key_id, requested_tenant_id or record.tenant_id, route, action,
                        f"DENIED_INSUFFICIENT_SCOPE:{required_scope}", client_ip
                    )
                    return False, record, f"Insufficient scopes. Required: {required_scope}"
            if not tenant_selection_allowed(record, requested_tenant_id):
                if record.tenant_id == "*":
                    # Auth-audit RLS accepts organization scope identifiers;
                    # attribute wildcard denials to the caller's organization,
                    # never to the deployment-wide "*" partition or target.
                    audit_tenant = record.organization_id or None
                elif requested_tenant_id and requested_tenant_id != "*":
                    audit_tenant = requested_tenant_id
                else:
                    audit_tenant = record.tenant_id
                self._log_audit(
                    record.key_id, audit_tenant, route, action,
                    "DENIED_TENANT_MISMATCH", client_ip
                )
                return False, record, f"Tenant authorization boundary violation. Key bound to: {record.tenant_id}"
            self._log_audit(record.key_id, requested_tenant_id or record.tenant_id, route, action, "ALLOWED", client_ip)
            return True, record, "Authenticated"

        # Capture the cache generation before the database lookup. If a local
        # revocation commits while this lookup is in flight, its generation
        # increment prevents this stale result from being cached afterwards.
        with self._auth_lock:
            cache_epoch = self._auth_cache_epoch

        conn = self._get_connection()
        try:
            if self._is_postgres and RealDictCursor is not None:
                cur = conn.cursor(cursor_factory=RealDictCursor)
            else:
                cur = conn.cursor()

            if self._is_postgres:
                cur.execute(
                    "SELECT * FROM public.synapse_auth_lookup_key(%s)",
                    (token_hash,),
                )
            else:
                sql = self._format_sql("SELECT * FROM api_keys WHERE key_hash = ?")
                cur.execute(sql, (token_hash,))
            row = cur.fetchone()
            if not row:
                # Invalid key: count the failure for IP rate limiting and cap
                # audit writes so a flood of bad keys does not flood the log.
                if client_ip:
                    self._record_ip_failure(client_ip)
                    if self._is_ip_rate_limited(client_ip):
                        return False, None, "Too many failed attempts. Try again later."
                if self._should_audit_failure(client_ip):
                    self._log_audit(None, requested_tenant_id, route, action, "DENIED_INVALID_KEY", client_ip, connection=conn)
                return False, None, "Invalid API token"

            data = dict(row)
            scopes = json.loads(data["scopes"]) if isinstance(data["scopes"], str) else data["scopes"]
            record = APIKeyRecord(
                key_id=data["key_id"],
                # The narrow PostgreSQL lookup intentionally never returns the
                # stored digest. Reuse the digest computed from the presented token.
                key_hash=token_hash,
                name=data["name"],
                organization_id=data["organization_id"],
                project_id=data["project_id"],
                tenant_id=data["tenant_id"],
                scopes=scopes,
                role=data["role"],
                is_active=bool(data["is_active"]),
                expires_at=data["expires_at"],
                created_at=data["created_at"],
                last_used_at=data["last_used_at"],
                owner_id=data.get("owner_id"),
            )

            # Check revocation
            if not record.is_active:
                self._log_audit(record.key_id, requested_tenant_id or record.tenant_id, route, action, "DENIED_REVOKED", client_ip, connection=conn)
                return False, record, "API token has been revoked"

            # Check expiration
            if record.expires_at and now > record.expires_at:
                self._log_audit(record.key_id, requested_tenant_id or record.tenant_id, route, action, "DENIED_EXPIRED", client_ip, connection=conn)
                return False, record, "API token has expired"

            # Check RBAC scopes
            if required_scope:
                if not scope_satisfied(record, required_scope):
                    self._log_audit(
                        record.key_id, requested_tenant_id or record.tenant_id,
                        route, action,
                        f"DENIED_INSUFFICIENT_SCOPE:{required_scope}", client_ip,
                        connection=conn,
                    )
                    return False, record, f"Insufficient scopes. Required: {required_scope}"

            # Tenant isolation (F-01): only the canonical platform_admin role may
            # act across tenants; an "admin" role/scope on a workspace-bound key
            # no longer widens the boundary.
            if not tenant_selection_allowed(record, requested_tenant_id):
                if record.tenant_id == "*":
                    # Use the organization scope so its administrators can
                    # inspect the denial without exposing the global partition.
                    audit_tenant = record.organization_id or None
                elif requested_tenant_id and requested_tenant_id != "*":
                    audit_tenant = requested_tenant_id
                else:
                    audit_tenant = record.tenant_id
                self._log_audit(
                    record.key_id, audit_tenant, route, action,
                    "DENIED_TENANT_MISMATCH", client_ip,
                    connection=conn,
                )
                return False, record, f"Tenant authorization boundary violation. Key bound to: {record.tenant_id}"

            # Touch through the scoped database function on PostgreSQL. A key
            # revoked/expired between lookup and touch must not pass this auth attempt.
            if self._is_postgres:
                self._set_auth_context(cur, record.organization_id)
                cur.execute(
                    "SELECT public.synapse_auth_touch_key(%s, %s) AS touched",
                    (token_hash, now),
                )
                touch_row = cur.fetchone()
                if touch_row and hasattr(touch_row, "keys"):
                    touched = bool(touch_row.get("touched"))
                else:
                    touched = bool(touch_row[0]) if touch_row else False
            else:
                upd_sql = self._format_sql(
                    "UPDATE api_keys SET last_used_at = ? WHERE key_id = ? AND is_active = 1"
                )
                cur.execute(upd_sql, (now, record.key_id))
                touched = cur.rowcount > 0
            if not touched:
                self._evict_cached_key(record.key_id)
                self._log_audit(
                    record.key_id, record.tenant_id, route, action,
                    "DENIED_REVOKED", client_ip,
                    connection=conn,
                )
                return False, record, "API token is no longer active"
            conn.commit()
            self._cache_key(token_hash, now, record, expected_epoch=cache_epoch)

            self._log_audit(record.key_id, requested_tenant_id or record.tenant_id, route, action, "ALLOWED", client_ip, connection=conn)
            return True, record, "Authenticated"
        finally:
            self._return_connection(conn)

    def _get_cached_key(self, token_hash: str, now: float) -> Optional[APIKeyRecord]:
        """Return a cached, still-valid key record, or None on cache miss.

        An entry is treated as a miss when either its TTL expired OR it is older
        than ``_AUTH_REVALIDATE_SECONDS``. The second condition is what bounds
        cross-replica revocation delay (F-10): it forces a database re-read, so a
        key revoked on another replica is denied here within that window instead
        of living out the full 30s TTL.
        """
        with self._auth_lock:
            entry = self._key_cache.get(token_hash)
            if entry is None:
                return None
            expires_at, record, cached_at = entry
            if now > expires_at or (now - cached_at) > _AUTH_REVALIDATE_SECONDS:
                del self._key_cache[token_hash]
                return None
            return record

    def _cache_key(
        self,
        token_hash: str,
        now: float,
        record: APIKeyRecord,
        *,
        expected_epoch: Optional[int] = None,
    ) -> bool:
        """Cache a validated key unless a local revocation raced the lookup.

        Callers performing a database authentication lookup pass the generation
        captured before that lookup. A mismatch means a revocation committed
        while the lookup was in flight, so the stale record must not be cached.
        Direct/internal cache seeding may omit the generation and uses the
        current value under the same lock.
        """
        with self._auth_lock:
            if expected_epoch is not None and expected_epoch != self._auth_cache_epoch:
                return False
            self._key_cache[token_hash] = (now + _AUTH_KEY_CACHE_TTL, record, now)
            return True

    def close(self) -> None:
        """Flush buffered audit rows and drop in-process caches.

        Called from the FastAPI shutdown hook (F-13). Without it an abrupt
        process stop loses the pending audit batch, which matters because those
        rows are the security event record.
        """
        try:
            self._flush_audit_buffer()
        except Exception:  # pragma: no cover - shutdown must never raise
            pass
        with self._auth_lock:
            self._key_cache.clear()
            self._ip_failures.clear()
            self._ip_audited_failures.clear()

    def _evict_cached_key(self, key_id: str) -> None:
        with self._auth_lock:
            for token_hash, entry in list(self._key_cache.items()):
                record = entry[1]
                if record.key_id == key_id:
                    del self._key_cache[token_hash]

    def _record_ip_failure(self, client_ip: str) -> None:
        with self._auth_lock:
            self._ip_failures[client_ip].append(time.time())
            self._prune_ip_state_locked()

    def _prune_ip_state_locked(self) -> None:
        """Bound per-IP auth state (F-13).

        Drops expired failure windows and, if the map is still larger than
        _MAX_TRACKED_IPS, evicts the least-recently-seen source addresses. Called
        with ``_auth_lock`` held.
        """
        if len(self._ip_failures) <= _MAX_TRACKED_IPS and len(self._ip_audited_failures) <= _MAX_TRACKED_IPS:
            return
        now = time.time()
        window_start = now - _IP_RATE_WINDOW
        for ip in list(self._ip_failures.keys()):
            hits = [t for t in self._ip_failures[ip] if t >= window_start]
            if hits:
                self._ip_failures[ip] = hits
            else:
                del self._ip_failures[ip]
        # Still over the ceiling: evict the oldest half (dicts keep insertion
        # order, so the earliest entries are the least recently created).
        for mapping in (self._ip_failures, self._ip_audited_failures):
            excess = len(mapping) - _MAX_TRACKED_IPS
            if excess > 0:
                for ip in list(mapping.keys())[:excess]:
                    del mapping[ip]

    def _is_ip_rate_limited(self, client_ip: str) -> bool:
        """Sliding-window per-IP failure count. True = deny before auth/DB."""
        with self._auth_lock:
            now = time.time()
            window_start = now - _IP_RATE_WINDOW
            hits = [t for t in self._ip_failures.get(client_ip, []) if t >= window_start]
            self._ip_failures[client_ip] = hits
            return len(hits) >= _IP_RATE_MAX_FAILURES

    def _should_audit_failure(self, client_ip: Optional[str]) -> bool:
        """Cap audit writes for failed lookups so a flood of bad keys cannot
        flood the audit log. Returns True if this failure should be audited."""
        if client_ip is None:
            return True
        with self._auth_lock:
            if self._ip_audited_failures[client_ip] >= _IP_MAX_FAILED_AUDITS:
                return False
            self._ip_audited_failures[client_ip] += 1
            return True

    def revoke_api_key(
        self, key_id: str, organization_id: Optional[str] = None
    ) -> bool:
        """Revoke a key only inside the signed organization scope (PostgreSQL)."""
        if self.fail_closed:
            raise RuntimeError(
                "Non-idempotent key revocation is disabled in fail-closed mode; "
                "use revoke_api_key_operation()."
            )
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            if self._is_postgres:
                self._set_auth_context(cur, organization_id)
                cur.execute(
                    "SELECT public.synapse_auth_revoke_key(%s)", (key_id,)
                )
                row = cur.fetchone()
                revoked = bool(row[0]) if row else False
            else:
                if organization_id is not None:
                    sql = self._format_sql(
                        "UPDATE api_keys SET is_active = 0 "
                        "WHERE key_id = ? AND organization_id = ? AND is_active = 1"
                    )
                    cur.execute(sql, (key_id, organization_id))
                else:
                    # None is retained for trusted internal/global maintenance
                    # callers; API routes always pass the authorized target org.
                    sql = self._format_sql(
                        "UPDATE api_keys SET is_active = 0 WHERE key_id = ? AND is_active = 1"
                    )
                    cur.execute(sql, (key_id,))
                revoked = cur.rowcount > 0
            conn.commit()
            if revoked:
                # Invalidate any authentication lookup that started before this
                # commit but has not yet reached its cache insertion point.
                with self._auth_lock:
                    self._auth_cache_epoch += 1
                self._evict_cached_key(key_id)
            return revoked
        finally:
            self._return_connection(conn)

    def check_hierarchy(
        self,
        record: APIKeyRecord,
        requested_org: Optional[str] = None,
        requested_project: Optional[str] = None,
        requested_tenant: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Enforce the caller's concrete org → project → tenant binding.

        An empty/None requested value inherits the key's own binding; a concrete
        requested value must equal it. Non-platform callers with empty or wildcard
        stored bindings fail closed. Organization-wide delegation is enforced by
        can_create_api_key in the API lifecycle path, not by weakening this
        exact hierarchy primitive. Returns (allowed, reason).
        """
        role = effective_role(record)
        if role == "platform_admin":
            return True, "Platform administrator hierarchy bypass"

        organization_id = (record.organization_id or "").strip()
        if not organization_id or organization_id == "*":
            return False, "Organization binding is not concrete."
        if requested_org and requested_org != organization_id:
            return False, f"Organization boundary violation. Key bound to: {organization_id}"

        project_id = (record.project_id or "").strip()
        if not project_id or project_id == "*":
            return False, "Project binding is not concrete."
        if requested_project and requested_project != project_id:
            return False, f"Project boundary violation. Key bound to: {project_id}"

        tenant_id = (record.tenant_id or "").strip()
        if not tenant_id or tenant_id == "*":
            return False, "Tenant binding is not concrete."
        if requested_tenant and requested_tenant != tenant_id:
            return False, f"Tenant boundary violation. Key bound to: {tenant_id}"

        return True, "Hierarchy check passed"

    def is_system_principal(self, record: APIKeyRecord) -> bool:
        """Identify the dedicated environment master or reserved system binding.

        Customer-facing root platform administrators are deliberately not system
        principals: global audit access requires the separate system trust domain.
        """
        return (
            record.key_id == "key_env_master"
            or (
                record.organization_id == "org_system"
                and record.project_id == "proj_root"
            )
        )

    def can_manage_global_api_keys(self, record: APIKeyRecord) -> bool:
        """Whether the principal may perform cross-organization API-key administration.

        This includes canonical platform administrators (including the
        org_root/proj_root bootstrap principal), but does not grant global
        audit access. Audit-wide operations remain system-principal-only.
        """
        return is_platform_admin(record)

    def list_api_keys(
        self, organization_id: Optional[str] = None, *, system_scope: bool = False
    ) -> List[Dict[str, Any]]:
        if self.fail_closed:
            if system_scope and organization_id is not None:
                raise ValueError(
                    "Global API-key listing cannot be combined with an organization filter."
                )
            if not system_scope and organization_id == "*":
                raise ValueError(
                    "Wildcard organization filters require explicit system_scope=True."
                )
            if (
                not system_scope
                and (
                    not isinstance(organization_id, str)
                    or not organization_id.strip()
                )
            ):
                raise PermissionError(
                    "Fail-closed API-key listing requires a concrete organization "
                    "or explicit system_scope=True."
                )
        conn = self._get_connection()
        try:
            if self._is_postgres and RealDictCursor is not None:
                cur = conn.cursor(cursor_factory=RealDictCursor)
            else:
                cur = conn.cursor()

            if self._is_postgres:
                self._set_auth_context(cur, organization_id, system_scope=system_scope)
                cur.execute(
                    "SELECT * FROM public.synapse_auth_list_keys(%s)",
                    (organization_id,),
                )
            elif organization_id:
                sql = self._format_sql(
                    "SELECT * FROM api_keys WHERE organization_id = ? ORDER BY created_at DESC"
                )
                cur.execute(sql, (organization_id,))
            else:
                cur.execute("SELECT * FROM api_keys ORDER BY created_at DESC")
            rows = cur.fetchall()
            results = []
            for r in rows:
                d = dict(r) if not isinstance(r, (tuple, list)) else {
                    "key_id": r[0], "name": r[1], "organization_id": r[2],
                    "project_id": r[3], "tenant_id": r[4], "scopes": r[5],
                    "role": r[6], "is_active": r[7], "expires_at": r[8],
                    "created_at": r[9], "last_used_at": r[10], "owner_id": r[11],
                }
                d.pop("key_hash", None)
                d["scopes"] = json.loads(d["scopes"]) if isinstance(d["scopes"], str) else d["scopes"]
                results.append(d)
            return results
        finally:
            self._return_connection(conn)

    def _pending_audit_count_locked(self) -> int:
        """Count queued, batch-flushing and first-attempt audit writes."""
        return (
            len(self._audit_buffer)
            + getattr(self, "_audit_buffer_inflight_count", 0)
            + getattr(self, "_audit_write_reservations", 0)
        )

    def _reserve_audit_write_locked(self) -> bool:
        """Reserve bounded capacity before a strict-mode DB write starts."""
        if self._pending_audit_count_locked() >= _AUDIT_BUFFER_CAPACITY:
            self._audit_buffer_overflow_total = (
                getattr(self, "_audit_buffer_overflow_total", 0) + 1
            )
            return False
        self._audit_write_reservations = (
            getattr(self, "_audit_write_reservations", 0) + 1
        )
        return True

    def _queue_reserved_audit_write_locked(self, record: tuple) -> None:
        """Convert one in-flight reservation into a queued retry event atomically."""
        reservations = getattr(self, "_audit_write_reservations", 0)
        if reservations < 1:
            raise RuntimeError("audit write reservation accounting underflow")
        self._audit_write_reservations = reservations - 1
        self._audit_buffer.append(record)

    def _release_audit_write_reservation_locked(self) -> None:
        """Release capacity after the corresponding audit DB write commits."""
        reservations = getattr(self, "_audit_write_reservations", 0)
        if reservations < 1:
            raise RuntimeError("audit write reservation accounting underflow")
        self._audit_write_reservations = reservations - 1

    def audit_buffer_status(self) -> Tuple[int, int]:
        """Return pending event count and overflow count without exposing event data."""
        with self._auth_lock:
            return (
                self._pending_audit_count_locked(),
                getattr(self, "_audit_buffer_overflow_total", 0),
            )

    def _log_audit(
        self,
        key_id: Optional[str],
        tenant_id: Optional[str],
        route: str,
        action: str,
        outcome: str,
        client_ip: Optional[str],
        metadata_json: Optional[str] = None,
        connection: Optional[Any] = None,
        transaction_managed: bool = False,
    ) -> str:
        """Persist strict-mode events before acknowledgement; batch other modes."""
        record_id = f"audit_{secrets.token_hex(8)}"
        record = (
            record_id,
            time.time(),
            key_id,
            tenant_id,
            route,
            action,
            outcome,
            client_ip,
            metadata_json,
        )
        require_durable_audit = bool(getattr(self, "fail_closed", False))

        if transaction_managed:
            if connection is None:
                raise AuditPersistenceError(
                    "Transactional action audit requires the domain transaction connection."
                )
            if not self._persist_audit_batch(
                [record], connection=connection, commit=False
            ):
                # Do not queue this event: the operation's storage transaction
                # must roll back instead of replaying a false success record.
                raise AuditPersistenceError(
                    "Transactional action audit could not be written; operation aborted."
                )
            return record_id

        with self._auth_lock:
            if require_durable_audit:
                # Count in-flight first-attempt writes as well as failed retry
                # events and retry batches. This closes the concurrent outage
                # path where many simultaneous writes could otherwise bypass
                # the memory bound before they fail.
                if not self._reserve_audit_write_locked():
                    raise AuditPersistenceError(
                        "Required security audit persistence failed; pending queue is at capacity; operation aborted."
                    )
                has_pending = (
                    bool(self._audit_buffer) or self._audit_flush_lock.locked()
                )
                should_flush = False
            else:
                self._audit_buffer.append(record)
                has_pending = False
                should_flush = (
                    len(self._audit_buffer) >= _AUDIT_FLUSH_MAX
                    or (time.time() - self._last_audit_flush) >= _AUDIT_FLUSH_INTERVAL
                )

        if require_durable_audit:
            reservation_active = True
            try:
                # Drain any previously failed events first. The flush lock is
                # used only for this recovery queue; direct writes retain their
                # own reservations while waiting for a retry flush.
                if has_pending and not self._flush_audit_buffer(connection=connection):
                    with self._auth_lock:
                        self._queue_reserved_audit_write_locked(record)
                    reservation_active = False
                    raise AuditPersistenceError(
                        "Required security audit persistence failed; operation aborted."
                    )
                if not self._persist_audit_batch([record], connection):
                    with self._auth_lock:
                        self._queue_reserved_audit_write_locked(record)
                    reservation_active = False
                    raise AuditPersistenceError(
                        "Required security audit persistence failed; operation aborted."
                    )
                with self._auth_lock:
                    self._release_audit_write_reservation_locked()
                reservation_active = False
            except AuditPersistenceError:
                raise
            except Exception:
                if reservation_active:
                    with self._auth_lock:
                        self._queue_reserved_audit_write_locked(record)
                    reservation_active = False
                raise AuditPersistenceError(
                    "Required security audit persistence failed; operation aborted."
                ) from None
        elif should_flush:
            # Best-effort/development mode retains its existing bounded batch.
            self._flush_audit_buffer(connection=connection)
        return record_id

    def _flush_audit_buffer(self, connection: Optional[Any] = None) -> bool:
        """Flush a stable batch without holding the auth/cache lock during I/O."""
        with self._audit_flush_lock:
            with self._auth_lock:
                if not self._audit_buffer:
                    return True
                batch = self._audit_buffer
                self._audit_buffer = []
                self._audit_buffer_inflight_count += len(batch)
                self._last_audit_flush = time.time()

            try:
                committed = self._persist_audit_batch(batch, connection)
            except Exception as exc:
                logger.warning(
                    "Unexpected auth audit flush failure (error_type=%s).",
                    _safe_error_type(exc),
                )
                committed = False

            with self._auth_lock:
                if not committed:
                    # Preserve FIFO order ahead of events appended during I/O.
                    self._audit_buffer = batch + self._audit_buffer
                self._audit_buffer_inflight_count -= len(batch)
            return committed

    def _persist_audit_batch(
        self,
        batch: Sequence[
            Tuple[
                str, float, Optional[str], Optional[str], str, str, str,
                Optional[str], Optional[str],
            ]
        ],
        connection: Optional[Any] = None,
        commit: bool = True,
    ) -> bool:
        """Persist one stable audit batch using an owned or caller-owned connection.

        When commit is false, the caller owns the transaction and must commit
        or roll it back together with its domain mutation.
        """
        if not batch:
            return True
        conn = connection
        owns_connection = connection is None
        committed = False
        try:
            if conn is None:
                conn = self._get_connection()
            cur = conn.cursor()
            if self._is_postgres:
                insert_sql = (
                    "INSERT INTO auth_audit_logs "
                    "(id, timestamp, key_id, tenant_id, route, action, outcome, client_ip, metadata_json) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (id) DO NOTHING RETURNING id"
                )
                for record in batch:
                    record_id, timestamp, key_id, tenant_id, route, action, outcome, client_ip, metadata_json = record
                    if outcome in ("DENIED_INVALID_KEY", "DENIED_MISSING_TOKEN"):
                        self._set_auth_context(cur, None, system_scope=True)
                        cur.execute(
                            "SELECT public.synapse_auth_append_unattributed(%s, %s, %s, %s, %s, %s)",
                            (record_id, timestamp, route, action, outcome, client_ip),
                        )
                        inserted = cur.fetchone()
                        if not inserted or not bool(inserted[0]):
                            raise RuntimeError("database rejected an unattributed authentication audit event")
                    else:
                        if tenant_id == "*":
                            self._set_auth_context(cur, None, system_scope=True)
                        elif isinstance(tenant_id, str) and tenant_id:
                            self._set_auth_context(cur, tenant_id)
                        else:
                            raise RuntimeError(
                                "tenant-attributed PostgreSQL audit events require a concrete tenant_id"
                            )
                        cur.execute(insert_sql, (
                            record_id, timestamp, key_id, tenant_id, route, action,
                            outcome, client_ip, metadata_json,
                        ))
                        inserted = cur.fetchone()
                        if inserted is None:
                            cur.execute(
                                "SELECT timestamp, key_id, tenant_id, route, action, "
                                "outcome, client_ip, metadata_json, operation_id "
                                "FROM public.auth_audit_logs WHERE id = %s",
                                (record_id,),
                            )
                            existing = cur.fetchone()
                            expected = (
                                timestamp, key_id, tenant_id, route, action,
                                outcome, client_ip, metadata_json, None,
                            )
                            if existing is None or tuple(existing) != expected:
                                raise RuntimeError(
                                    "database audit ID conflict does not match buffered event"
                                )
            else:
                insert_sql = self._format_sql(
                    "INSERT INTO auth_audit_logs "
                    "(id, timestamp, key_id, tenant_id, route, action, outcome, client_ip, metadata_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING"
                )
                cur.executemany(insert_sql, batch)
                verify_sql = self._format_sql(
                    "SELECT id, timestamp, key_id, tenant_id, route, action, "
                    "outcome, client_ip, metadata_json, operation_id "
                    "FROM auth_audit_logs WHERE id = ?"
                )
                for record in batch:
                    cur.execute(verify_sql, (record[0],))
                    existing = cur.fetchone()
                    expected_sqlite = tuple(record) + (None,)
                    if existing is None or tuple(existing) != expected_sqlite:
                        raise RuntimeError(
                            "SQLite audit ID conflict does not match buffered event"
                        )
            if commit:
                conn.commit()
            committed = True
        except Exception as e:
            logger.warning(
                "Failed to flush auth audit batch (%d rows, error_type=%s).",
                len(batch), _safe_error_type(e),
            )
        finally:
            if owns_connection and conn is not None:
                try:
                    self._return_connection(conn)
                except Exception as e:
                    logger.warning(
                        "Failed to return auth audit connection (error_type=%s).",
                        _safe_error_type(e),
                    )
        return committed

    def log_audit_action(
        self,
        actor_key_id: Optional[str],
        tenant_id: Optional[str],
        action: str,
        resource: str = "memories",
        status: str = "SUCCESS",
        metadata: Optional[Dict[str, Any]] = None,
        route: str = "/",
        client_ip: Optional[str] = None,
        force_flush: bool = False,
        connection: Optional[Any] = None,
        transaction_managed: bool = False,
    ) -> bool:
        """Record an action; optionally require its row to be committed before returning.

        Subject-erasure callers use force_flush=True so the receipt digest is
        queryable in auth_audit_logs before the HTTP response is sent. Failure
        returns False and leaves the row buffered for retry; the signed erasure
        receipt remains the authoritative durable evidence.
        """
        # Subject identifiers are sensitive: retain only the event class, never
        # the caller-provided resource value, in the durable audit outcome.
        if action == "SUBJECT_ERASURE":
            outcome = f"{action}:{status}:subject"
        elif resource == "memories":
            outcome = f"{action}:{status}"
        else:
            outcome = f"{action}:{status}:{resource}"
        # Persist only a validated receipt digest for subject-erasure events.
        # Other metadata may contain free-form/user-derived values.
        persisted_metadata_json = None
        safe_metadata: Dict[str, str] = {}
        if action == "SUBJECT_ERASURE":
            if isinstance(metadata, dict):
                receipt_hash = metadata.get("receipt_hash")
                if (
                    isinstance(receipt_hash, str)
                    and len(receipt_hash) == 64
                    and all(character in "0123456789abcdef" for character in receipt_hash)
                ):
                    safe_metadata = {"receipt_hash": receipt_hash}
                    persisted_metadata_json = json.dumps(
                        safe_metadata,
                        sort_keys=True,
                        separators=(",", ":"),
                        allow_nan=False,
                    )
        try:
            record_id = self._log_audit(
                actor_key_id, tenant_id, route, action, outcome, client_ip,
                metadata_json=persisted_metadata_json,
                connection=connection,
                transaction_managed=transaction_managed,
            )

            if transaction_managed:
                # The storage transaction commits the audit row and mutation together.
                return True

            if not force_flush:
                return True
            self._flush_audit_buffer(connection=connection)
            with self._auth_lock:
                return not any(
                    row[0] == record_id for row in self._audit_buffer
                )
        except Exception as e:
            logger.warning(
                "Failed to record audit action %s (error_type=%s).",
                action, _safe_error_type(e),
            )
            if transaction_managed or getattr(self, "fail_closed", False):
                # Transaction-managed events are never queued: the domain
                # transaction must abort rather than create a false later record.
                # must not return success when it cannot commit the audit row.
                raise AuditPersistenceError(
                    "Required security audit persistence failed; operation aborted."
                ) from None
            return False

    def _validate_audit_scope(
        self, tenant_id: Optional[str], *, system_scope: bool, operation: str
    ) -> None:
        """Require explicit tenant scope for fail-closed audit operations.

        PostgreSQL enforces the same invariant through signed RLS context.
        Keep this check at the SecurityManager boundary as well so SQLite and
        direct library callers cannot bypass the API route's scope checks.
        """
        if not self.fail_closed:
            return
        if system_scope:
            if tenant_id is not None:
                raise ValueError(
                    f"Global {operation} cannot be combined with a tenant filter."
                )
            return
        if (
            not isinstance(tenant_id, str)
            or not tenant_id.strip()
            or tenant_id == "*"
        ):
            raise PermissionError(
                f"Fail-closed {operation} requires a concrete tenant scope "
                "or explicit system_scope=True."
            )

    def get_audit_logs(
        self, limit: int = 100, tenant_id: Optional[str] = None, *,
        system_scope: bool = False,
    ) -> List[Dict[str, Any]]:
        self._validate_audit_scope(
            tenant_id, system_scope=system_scope, operation="audit read"
        )
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("audit log limit must be a positive integer")
        limit = min(limit, 50000)
        conn = self._get_connection()
        try:
            if self._is_postgres and RealDictCursor is not None:
                cur = conn.cursor(cursor_factory=RealDictCursor)
            else:
                cur = conn.cursor()

            if self._is_postgres:
                self._set_auth_context(cur, tenant_id, system_scope=system_scope)
                if tenant_id:
                    cur.execute(
                        "SELECT * FROM auth_audit_logs WHERE tenant_id = %s "
                        "ORDER BY timestamp DESC LIMIT %s",
                        (tenant_id, limit),
                    )
                else:
                    cur.execute(
                        "SELECT * FROM auth_audit_logs ORDER BY timestamp DESC LIMIT %s",
                        (limit,),
                    )
            elif tenant_id:
                sql = self._format_sql(
                    "SELECT * FROM auth_audit_logs WHERE tenant_id = ? ORDER BY timestamp DESC LIMIT ?"
                )
                cur.execute(sql, (tenant_id, limit))
            else:
                sql = self._format_sql("SELECT * FROM auth_audit_logs ORDER BY timestamp DESC LIMIT ?")
                cur.execute(sql, (limit,))
            return [
                dict(row) if not isinstance(row, (tuple, list)) else {
                    "id": row[0],
                    "timestamp": row[1],
                    "key_id": row[2],
                    "tenant_id": row[3],
                    "route": row[4],
                    "action": row[5],
                    "outcome": row[6],
                    "client_ip": row[7],
                    "metadata_json": row[8],
                }
                for row in cur.fetchall()
            ]
        finally:
            self._return_connection(conn)

    def export_audit_logs(
        self,
        tenant_id: Optional[str] = None,
        since: Optional[float] = None,
        limit: int = 10000,
        *,
        system_scope: bool = False,
    ) -> List[Dict[str, Any]]:
        """Compliance export of auth audit records for retention/archival.

        Bounded to `limit` rows so an export can never OOM the engine on a
        years-old tenant. Callers stream/export in pages keyed on the rows'
        `timestamp` values.
        """
        self._validate_audit_scope(
            tenant_id, system_scope=system_scope, operation="audit export"
        )
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("audit export limit must be a positive integer")
        limit = min(limit, 50000)
        conn = self._get_connection()
        try:
            if self._is_postgres and RealDictCursor is not None:
                cur = conn.cursor(cursor_factory=RealDictCursor)
            else:
                cur = conn.cursor()

            clauses: List[str] = []
            params: List[Any] = []
            if tenant_id:
                clauses.append("tenant_id = ?")
                params.append(tenant_id)
            if since is not None:
                clauses.append("timestamp >= ?")
                params.append(since)
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            if self._is_postgres:
                self._set_auth_context(cur, tenant_id, system_scope=system_scope)
            sql = self._format_sql(
                f"SELECT * FROM auth_audit_logs {where} ORDER BY timestamp ASC LIMIT ?"
            )
            params.append(limit)
            cur.execute(sql, tuple(params))
            return [
                dict(row) if not isinstance(row, (tuple, list)) else {
                    "id": row[0],
                    "timestamp": row[1],
                    "key_id": row[2],
                    "tenant_id": row[3],
                    "route": row[4],
                    "action": row[5],
                    "outcome": row[6],
                    "client_ip": row[7],
                    "metadata_json": row[8],
                }
                for row in cur.fetchall()
            ]
        finally:
            self._return_connection(conn)

    def prune_audit_logs(
        self, older_than_seconds: float = 90 * 86400, tenant_id: Optional[str] = None,
        *, system_scope: bool = False, actor_key_id: Optional[str] = None,
        route: str = "/internal/auth/audit/prune",
        client_ip: Optional[str] = None,
    ) -> int:
        """Delete audit records older than the retention window.

        Default 90 days. When actor_key_id is supplied, the deletion and
        its AUDIT_RETENTION_PRUNE event are committed in the same transaction.
        P1.1: pass tenant_id to scope the retention pass to one tenant —
        tenant-bound admins must not destroy other tenants' audit evidence.
        A global pass requires an explicit signed system_scope.
        """
        self._validate_audit_scope(
            tenant_id, system_scope=system_scope, operation="audit pruning"
        )
        if self.fail_closed and not actor_key_id:
            raise PermissionError(
                "Fail-closed audit pruning requires an authenticated actor and durable audit event."
            )
        if isinstance(older_than_seconds, bool):
            raise ValueError("older_than_seconds must be a number, not a boolean")
        retention_seconds = float(older_than_seconds)
        if not math.isfinite(retention_seconds):
            raise ValueError("older_than_seconds must be finite")
        # Preserve the established contract: a negative interval is treated
        # as zero days (prune rows older than now), not as an invalid request.
        cutoff = time.time() - max(0.0, retention_seconds)
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            if self._is_postgres:
                self._set_auth_context(cur, tenant_id, system_scope=system_scope)
                cur.execute(
                    "SELECT public.synapse_auth_prune_audit_logs(%s, %s)",
                    (tenant_id, cutoff),
                )
                row = cur.fetchone()
                deleted = row[0] if row else 0
            elif tenant_id is not None:
                sql = self._format_sql(
                    "DELETE FROM auth_audit_logs WHERE timestamp < ? AND tenant_id = ?"
                )
                cur.execute(sql, (cutoff, tenant_id))
                deleted = cur.rowcount if cur.rowcount is not None else 0
            else:
                sql = self._format_sql("DELETE FROM auth_audit_logs WHERE timestamp < ?")
                cur.execute(sql, (cutoff,))
                deleted = cur.rowcount if cur.rowcount is not None else 0

            if actor_key_id is not None:
                audit_tenant = "*" if system_scope else tenant_id
                if not isinstance(audit_tenant, str) or not audit_tenant:
                    raise ValueError("Tenant-attributed audit pruning requires a concrete tenant.")
                if not isinstance(route, str) or not route or len(route) > 256:
                    raise ValueError("Audit-prune route must be non-empty and at most 256 characters.")
                metadata_json = json.dumps(
                    {
                        "deleted_count": int(deleted),
                        "older_than_seconds": retention_seconds,
                        "cutoff": cutoff,
                    },
                    sort_keys=True, separators=(",", ":"), allow_nan=False,
                )
                audit_id = "audit_" + secrets.token_hex(16)
                cur.execute(
                    self._format_sql(
                        "INSERT INTO auth_audit_logs "
                        "(id, timestamp, key_id, tenant_id, route, action, outcome, "
                        "client_ip, metadata_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
                    ),
                    (
                        audit_id, time.time(), actor_key_id, audit_tenant, route,
                        "AUDIT_RETENTION_PRUNE", "SUCCESS",
                        client_ip[:64] if isinstance(client_ip, str) else None,
                        metadata_json,
                    ),
                )
            conn.commit()
            return int(deleted)
        finally:
            self._return_connection(conn)
