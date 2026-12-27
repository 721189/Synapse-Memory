# Release checklist

A merge to `main` is a source-code change, not a product release. A release
must identify the exact source commit and independently verify the SDK,
container images, Helm chart, and registry metadata that are actually
distributed.

## Version tracks (do not force them to share one number)

| Surface | Current published/default value | Source of truth | Release rule |
|---|---|---|---|
| Python SDK / PyPI distribution `synapse-memory-engine` | **1.5.2**, published 2026-12-07 | `sdk/python/pyproject.toml` plus runtime/client/OpenAPI version fields | The `vX.Y.Z` SDK release tag must match the SDK version exactly. |
| HTTP API compatibility | **v1** | FastAPI/OpenAPI contract | Bump only for a breaking API contract change. |
| Gateway Node package | **1.3.1** | `package.json` | Independent Node package/image track. |
| Engine and gateway container defaults | **v1.3.1** | `deploy/docker-compose.yml`, Helm image defaults | Publish and verify image digests/tags separately; PyPI publishing does not build or publish images. |
| Helm chart | **0.3.0** (appVersion **1.3.1**) | `deploy/helm-chart/Chart.yaml` | Chart version tracks chart changes; appVersion tracks the deployed application tag. |
| Database schema | **v7** | `sdk/python/synapse_memory/core/migrations.py` | Forward-only migrations; test upgrade from the oldest supported schema and fresh install. |
| Changelog | Latest released SDK entry **1.5.2** | `CHANGELOG.md` | Add an Unreleased section for merged, not-yet-published changes. |

The 1.5.2 PyPI artifact predates changes subsequently merged to `main`.
Do not claim those later source changes are in the published wheel. The image
defaults also lag the SDK version; don't imply that a PyPI release retags
container images.

## Steps

1. **Audit the exact source commit.** Check the diff, migration compatibility,
   API contract, security boundaries, documentation, and release notes. Confirm
   no secret, local database, or generated customer data is included.
2. **Verify branch protection, then pass checks on the exact commit.** The
   checked-in [`docs/branch-protection.md`](branch-protection.md) lists the
   intended release checks; the live GitHub rule/ruleset was not verified from
   the available repository connection. Do not assume CI blocks merges until
   a maintainer confirms that policy in GitHub. A root `CODEOWNERS` file exists
   and currently maps `*` to `@721189`; there is no `.github/CODEOWNERS` file,
   and this self-owned mapping is not an independent approval. Before treating
   CI as a merge gate, configure a PR requirement, an eligible independent
   reviewer/CODEOWNERS policy, stale-approval dismissal, required status checks,
   up-to-date branches, conversation resolution, and no admin bypass. Then require
   the Python 3.10/3.11/3.12 test
   and lint jobs, PostgreSQL/pgvector integration, Node 20/22 builds, Docker
   validation, split-image build and smoke, Helm validation, and secret scan.
   Also review production-startup, Compose deployment, deterministic fault-
   injection, and retrieval/semantic benchmark outcomes. Pending, cancelled,
   skipped-required, or red checks are not green.
3. **Review migration, recovery, and audit-evidence paths.** Test a fresh
   schema-v7 install and upgrade from each supported prior schema. Verify
   RLS/runtime-role invariants, backup/restore, and the exact encryption-key
   recovery procedure. No in-place data-encryption-key rotation command ships.

   **Audit evidence is a release gate:** ordinary HTTP audit events are buffered
   in process memory; a successful response is not a durable-commit receipt,
   and abrupt termination can lose a pending batch. On current `main`,
   `_flush_audit_buffer_locked()` requeues a failed batch but uses plain INSERTs.
   If the database committed and the acknowledgement was lost, retrying those
   IDs can hit the primary-key constraint and leave the batch requeued; do not
   describe that retry path as idempotent. The pre-flush process-crash window
   also remains. Resolve [P1 issue #150](https://github.com/721189/Synapse-Memory/issues/150)
   with transactionally coherent API-key create/revoke/rotate evidence and a
   recoverable idempotent response protocol. Separately validate the release
   candidate's audit-flush retry behavior before claiming that reliability fix.
   Do not describe audit logs as complete compliance evidence or release 1.5.3
   until these issues are resolved and independently reviewed.
4. **Bump only the version tracks being released.** Update the SDK version
   fields together when publishing a Python package; independently update
   Node package/image and Helm chart versions when publishing those artifacts.
   Add dated changelog notes and explicit migration/deployment warnings.
5. **Tag the SDK release only after main CI succeeds on that exact SHA.**

   ```bash
   VERSION=X.Y.Z
   git tag -s "v${VERSION}" -m "Release Synapse Memory ${VERSION}"
   git push origin "v${VERSION}"
   ```

   `publish-pypi.yml` verifies that the tag equals the SDK package version,
   points to the exact current `main` commit, and has a successful CI run for
   that SHA. It builds/tests the SDK and publishes through PyPI trusted
   publishing (GitHub OIDC).
6. **Verify the published wheel, not the checkout.** Install
   `synapse-memory-engine==X.Y.Z` in a clean venv, check
   `synapse_memory.__version__`, and run the published-package MCP stdio
   smoke. Verify the matching PyPI files and metadata.
7. **Publish and verify MCP Registry metadata.** The tag-triggered
   `publish-mcp-registry.yml` workflow waits for the exact PyPI version,
   validates `server.json`, then publishes the metadata with OIDC. The MCP
   Registry stores server metadata; it does not host the wheel.
8. **Container release is separate.** The repository CI builds and scans
   engine/gateway images but does not contain a container-image publishing
   workflow. Use the approved image release process, record immutable digests,
   verify both images, and update Compose/Helm defaults deliberately.
9. **Create the GitHub release** referencing the changelog entry and exact
   commit. Verify the release page and published artifacts.
10. **Update documentation only with evidence.** Distinguish source-main
    behavior from published package/image behavior. Document known limitations,
    upgrade steps, rollback constraints, supported schema levels, and
    independently verified performance/security results.

## Documentation honesty rules

- Do not claim "CI green", "production hardened", "compliant", or "P0–P2
  complete" based only on source inspection or a partial/cancelled pipeline.
- Do not describe a source fix as released before the corresponding artifact
  contains it.
- Do not imply the PyPI workflow also publishes Docker images.
- Do not advertise encryption-key rotation, complete PII/DLP coverage,
  automatic retention, framework-wide tracing, or verified agent outcomes
  unless the implementation and tests actually provide them.
- Capacity/performance claims must cite a committed benchmark artifact and
  state its hardware, data shape, settings, and limitations.
