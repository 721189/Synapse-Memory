"""Database-enforced same-subject memory lineage integrity."""

import os
import re
from typing import Any

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def m21_memory_lineage_guard_sqlite(cur: Any) -> None:
    """Backfill invalid lineage and enforce tenant/subject-bound pointers in SQLite."""
    cur.execute("DROP TRIGGER IF EXISTS trg_synapse_memory_lineage_guard_insert")
    cur.execute("DROP TRIGGER IF EXISTS trg_synapse_memory_lineage_guard_update")
    cur.execute("DROP TRIGGER IF EXISTS trg_synapse_memory_lineage_guard_delete")

    # Remove pre-v21 dangling, cross-tenant, and cross-subject pointers. Compare
    # the stable tombstone reference so valid links survive subject-key rotation.
    cur.execute(
        """
        UPDATE memories
        SET supersedes = NULL
        WHERE supersedes IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM memories AS target
              WHERE target.id = memories.supersedes
                AND target.id <> memories.id
                AND target.tenant_id = memories.tenant_id
                AND target.tombstone_ref IS memories.tombstone_ref
          )
        """
    )
    cur.execute(
        """
        UPDATE memories
        SET superseded_by = NULL
        WHERE superseded_by IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM memories AS target
              WHERE target.id = memories.superseded_by
                AND target.id <> memories.id
                AND target.tenant_id = memories.tenant_id
                AND target.tombstone_ref IS memories.tombstone_ref
          )
        """
    )
    cur.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM memories AS source
            WHERE (source.supersedes IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM memories AS target
                WHERE target.id = source.supersedes
                  AND target.id <> source.id
                  AND target.tenant_id = source.tenant_id
                  AND target.tombstone_ref IS source.tombstone_ref
            ))
            OR (source.superseded_by IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM memories AS target
                WHERE target.id = source.superseded_by
                  AND target.id <> source.id
                  AND target.tenant_id = source.tenant_id
                  AND target.tombstone_ref IS source.tombstone_ref
            ))
        )
        """
    )
    if bool(cur.fetchone()[0]):
        raise RuntimeError("v21 SQLite lineage backfill postcondition failed")

    guard = """
        (
            NEW.supersedes IS NOT NULL
            AND (
                NEW.supersedes = NEW.id
                OR NOT EXISTS (
                    SELECT 1 FROM memories AS target
                    WHERE target.id = NEW.supersedes
                      AND target.tenant_id = NEW.tenant_id
                      AND target.tombstone_ref IS NEW.tombstone_ref
                )
            )
        )
        OR
        (
            NEW.superseded_by IS NOT NULL
            AND (
                NEW.superseded_by = NEW.id
                OR NOT EXISTS (
                    SELECT 1 FROM memories AS target
                    WHERE target.id = NEW.superseded_by
                      AND target.tenant_id = NEW.tenant_id
                      AND target.tombstone_ref IS NEW.tombstone_ref
                )
            )
        )
    """
    cur.execute(
        f"""
        CREATE TRIGGER trg_synapse_memory_lineage_guard_insert
        BEFORE INSERT ON memories
        WHEN {guard}
        BEGIN
            SELECT RAISE(ABORT, 'memory_lineage_subject_violation');
        END
        """
    )
    cur.execute(
        f"""
        CREATE TRIGGER trg_synapse_memory_lineage_guard_update
        BEFORE UPDATE OF tenant_id, tombstone_ref, supersedes, superseded_by ON memories
        WHEN {guard}
        BEGIN
            SELECT RAISE(ABORT, 'memory_lineage_subject_violation');
        END
        """
    )

    # A delete must not leave a surviving row pointing at a missing memory.
    cur.execute(
        """
        CREATE TRIGGER trg_synapse_memory_lineage_guard_delete
        BEFORE DELETE ON memories
        WHEN EXISTS (
            SELECT 1 FROM memories AS source
            WHERE source.tenant_id = OLD.tenant_id
              AND source.id <> OLD.id
              AND (
                  source.supersedes = OLD.id
                  OR source.superseded_by = OLD.id
              )
        )
        BEGIN
            SELECT RAISE(ABORT, 'memory_lineage_references_exist');
        END
        """
    )


def m21_memory_lineage_guard_postgres(
    cur: Any, expected_admin_role: str | None = None
) -> None:
    """Backfill legacy pointers and install a least-privilege lineage trigger."""
    expected_admin = expected_admin_role or os.environ.get(
        "SYNAPSE_DB_ADMIN_ROLE", "synapse_admin"
    )
    if not isinstance(expected_admin, str):
        raise RuntimeError("configured PostgreSQL migration role is invalid")
    expected_admin = expected_admin.strip()
    if not _IDENTIFIER_RE.fullmatch(expected_admin):
        raise RuntimeError("configured PostgreSQL migration role is invalid")

    cur.execute("SELECT session_user, current_user")
    identity = cur.fetchone()
    if not identity or identity[0] != expected_admin or identity[1] != expected_admin:
        raise RuntimeError("v21 requires the direct configured migration role")

    cur.execute(
        "SELECT r.rolsuper, r.rolbypassrls, r.rolcreaterole, r.rolcreatedb, "
        "r.rolinherit, r.rolreplication, EXISTS ("
        "SELECT 1 FROM pg_catalog.pg_auth_members membership "
        "WHERE membership.member = r.oid) "
        "FROM pg_catalog.pg_roles r WHERE r.rolname = %s",
        (expected_admin,),
    )
    owner_attributes = cur.fetchone()
    if owner_attributes is None or any(bool(value) for value in owner_attributes):
        raise RuntimeError(
            "v21 SECURITY DEFINER owner must be non-superuser, NOBYPASSRLS, "
            "NOCREATEROLE, NOCREATEDB, NOINHERIT, NOREPLICATION and have "
            "no additional role memberships"
        )

    # Remove an earlier instance before the one-time backfill so rerunning the
    # migration function cannot invoke the old guard while cleaning legacy rows.
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_synapse_memory_lineage_guard ON public.memories"
    )

    # Temporarily suspend FORCE RLS only inside this migration transaction
    # so the table owner can backfill all tenants. The table lock and transaction
    # prevent other sessions from observing the disabled state.
    cur.execute(
        "SELECT owner.rolname, relation.relrowsecurity, relation.relforcerowsecurity "
        "FROM pg_catalog.pg_class relation "
        "JOIN pg_catalog.pg_namespace namespace ON namespace.oid = relation.relnamespace "
        "JOIN pg_catalog.pg_roles owner ON owner.oid = relation.relowner "
        "WHERE namespace.nspname = 'public' AND relation.relname = 'memories'"
    )
    rls_state = cur.fetchone()
    if (
        rls_state is None
        or rls_state[0] != expected_admin
        or not bool(rls_state[1])
        or not bool(rls_state[2])
    ):
        raise RuntimeError("v21 requires migration-owned FORCE RLS on public.memories")
    cur.execute("ALTER TABLE public.memories DISABLE ROW LEVEL SECURITY")
    cur.execute(
        """
        UPDATE public.memories AS source
        SET supersedes = NULL
        WHERE source.supersedes IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM public.memories AS target
              WHERE target.id = source.supersedes
                AND target.id <> source.id
                AND target.tenant_id = source.tenant_id
                AND target.tombstone_ref IS NOT DISTINCT FROM source.tombstone_ref
          )
        """
    )
    cur.execute(
        """
        UPDATE public.memories AS source
        SET superseded_by = NULL
        WHERE source.superseded_by IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM public.memories AS target
              WHERE target.id = source.superseded_by
                AND target.id <> source.id
                AND target.tenant_id = source.tenant_id
                AND target.tombstone_ref IS NOT DISTINCT FROM source.tombstone_ref
          )
        """
    )
    cur.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM public.memories AS source
            WHERE (source.supersedes IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM public.memories AS target
                WHERE target.id = source.supersedes
                  AND target.id <> source.id
                  AND target.tenant_id = source.tenant_id
                  AND target.tombstone_ref IS NOT DISTINCT FROM source.tombstone_ref
            ))
            OR (source.superseded_by IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM public.memories AS target
                WHERE target.id = source.superseded_by
                  AND target.id <> source.id
                  AND target.tenant_id = source.tenant_id
                  AND target.tombstone_ref IS NOT DISTINCT FROM source.tombstone_ref
            ))
        )
        """
    )
    if bool(cur.fetchone()[0]):
        raise RuntimeError("v21 PostgreSQL lineage backfill postcondition failed")

    cur.execute("ALTER TABLE public.memories ENABLE ROW LEVEL SECURITY")
    cur.execute("ALTER TABLE public.memories FORCE ROW LEVEL SECURITY")
    cur.execute(
        "SELECT relation.relrowsecurity, relation.relforcerowsecurity "
        "FROM pg_catalog.pg_class relation "
        "JOIN pg_catalog.pg_namespace namespace ON namespace.oid = relation.relnamespace "
        "WHERE namespace.nspname = 'public' AND relation.relname = 'memories'"
    )
    restored_rls = cur.fetchone()
    if not restored_rls or not bool(restored_rls[0]) or not bool(restored_rls[1]):
        raise RuntimeError("v21 failed to restore FORCE ROW LEVEL SECURITY")

    cur.execute(
        "SELECT a.attname FROM pg_catalog.pg_attribute a "
        "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' "
        "AND a.attnum > 0 AND NOT a.attisdropped"
    )
    columns = {row[0] for row in cur.fetchall()}
    required = {"id", "tenant_id", "tombstone_ref", "supersedes", "superseded_by"}
    if not required.issubset(columns):
        raise RuntimeError("public.memories lacks required lineage columns")

    function_sql = """
        CREATE OR REPLACE FUNCTION public.synapse_guard_memory_lineage()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog
        AS $synapse_memory_lineage_guard$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                -- Serialize deletes against concurrent lineage writers. The
                -- application clears references first; raw deletes fail closed.
                PERFORM pg_catalog.pg_advisory_xact_lock(
                    pg_catalog.hashtextextended(
                        'synapse-memory:subject-inventory:' || OLD.tenant_id::text, 0
                    )
                );
                IF EXISTS (
                    SELECT 1 FROM public.memories AS source
                    WHERE source.tenant_id = OLD.tenant_id
                      AND source.id <> OLD.id
                      AND (
                          source.supersedes = OLD.id
                          OR source.superseded_by = OLD.id
                      )
                ) THEN
                    RAISE EXCEPTION USING
                        ERRCODE = '23503',
                        MESSAGE = 'memory_lineage_references_exist';
                END IF;
                RETURN OLD;
            END IF;

            PERFORM pg_catalog.pg_advisory_xact_lock_shared(
                pg_catalog.hashtextextended(
                    'synapse-memory:subject-inventory:' || NEW.tenant_id::text, 0
                )
            );

            IF NEW.supersedes IS NOT NULL AND (
                NEW.supersedes = NEW.id
                OR NOT EXISTS (
                    SELECT 1 FROM public.memories AS target
                    WHERE target.id = NEW.supersedes
                      AND target.tenant_id = NEW.tenant_id
                      AND target.tombstone_ref IS NOT DISTINCT FROM NEW.tombstone_ref
                )
            ) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'memory_lineage_subject_violation';
            END IF;

            IF NEW.superseded_by IS NOT NULL AND (
                NEW.superseded_by = NEW.id
                OR NOT EXISTS (
                    SELECT 1 FROM public.memories AS target
                    WHERE target.id = NEW.superseded_by
                      AND target.tenant_id = NEW.tenant_id
                      AND target.tombstone_ref IS NOT DISTINCT FROM NEW.tombstone_ref
                )
            ) THEN
                RAISE EXCEPTION USING
                    ERRCODE = '42501',
                    MESSAGE = 'memory_lineage_subject_violation';
            END IF;

            RETURN NEW;
        END
        $synapse_memory_lineage_guard$;
    """
    cur.execute(function_sql)
    cur.execute(
        "ALTER FUNCTION public.synapse_guard_memory_lineage() "
        f"OWNER TO \"{expected_admin}\""
    )
    cur.execute(
        "REVOKE ALL ON FUNCTION public.synapse_guard_memory_lineage() FROM PUBLIC"
    )
    cur.execute(
        "DROP TRIGGER IF EXISTS trg_synapse_memory_lineage_guard ON public.memories"
    )
    cur.execute(
        """
        CREATE TRIGGER trg_synapse_memory_lineage_guard
        BEFORE INSERT OR UPDATE OF tenant_id, tombstone_ref, supersedes, superseded_by OR DELETE
        ON public.memories
        FOR EACH ROW
        EXECUTE FUNCTION public.synapse_guard_memory_lineage()
        """
    )
    cur.execute(
        "ALTER TABLE public.memories ENABLE ALWAYS TRIGGER "
        "trg_synapse_memory_lineage_guard"
    )

    cur.execute(
        "SELECT t.tgenabled, t.tgtype, pg_catalog.pg_get_triggerdef(t.oid), "
        "p.prosecdef, p.proconfig, pg_catalog.pg_get_userbyid(p.proowner), "
        "EXISTS ("
        " SELECT 1 FROM pg_catalog.aclexplode("
        "   COALESCE(p.proacl, pg_catalog.acldefault('f', p.proowner))"
        " ) acl WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'"
        ") "
        "FROM pg_catalog.pg_trigger t "
        "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid "
        "WHERE n.nspname = 'public' AND c.relname = 'memories' "
        "AND t.tgname = 'trg_synapse_memory_lineage_guard' "
        "AND NOT t.tgisinternal"
    )
    row = cur.fetchone()
    if not row:
        raise RuntimeError("v21 memory lineage trigger postcondition failed")
    enabled, trigger_type, definition, security_definer, config, owner, public_execute = row
    if (
        enabled != "A"
        or int(trigger_type) != 31
        or "UPDATE OF tenant_id, tombstone_ref, supersedes, superseded_by" not in definition
        or "DELETE" not in definition
        or not bool(security_definer)
        or not config
        or "search_path=pg_catalog" not in config
        or owner != expected_admin
        or bool(public_execute)
    ):
        raise RuntimeError("v21 memory lineage trigger security postcondition failed")
