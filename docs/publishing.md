# Publishing the Python SDK to PyPI

## The name: `synapse-memory-engine`

The distribution published to PyPI is **`synapse-memory-engine`**. The import
package is, and remains, `synapse_memory`.

Why not `synapse-memory`: that name has been owned on PyPI since 2025-06-01 by
an unrelated third-party project (`synapse-memory` 0.1.0 by *kamome* — a
SQLite/ChromaDB experiment). PyPI names are global and permanent per owner; we
cannot and must not squat or impersonate it. `synapse-memory-sdk` is likewise
taken. `synapse-memory-engine` was verified unregistered before selection and
matches this project's own terminology (the FastAPI storage/retrieval engine).

Consequences of the rename:

| Surface | Value |
|---|---|
| PyPI project / dist name | `synapse-memory-engine` |
| Import package | `synapse_memory` (unchanged) |
| Wheel / sdist filename | `synapse_memory_engine-<ver>-…` |
| Console scripts | `synapse`, `synapse-cli`, `synapse-memory`, `synapse-mcp`, `synapse-memory-engine` (MCP aliases) |
| Published source tree | `sdk/python/` (root `pyproject.toml` is the non-published `synapse-memory-workspace` tooling manifest) |

A user must never be able to `pip install synapse-memory` and believe they got
this project — that name resolves to someone else's package. Always show
install commands as `pip install synapse-memory-engine[...]`.

## License metadata and distribution checks

The repository SDK source and the published `1.5.2` PyPI artifact (released
2026-12-07) are licensed under Apache License 2.0. The current repository
source includes changes made after that wheel was published; do not imply that
those later source changes are present in the 1.5.2 artifact. The earlier PyPI `1.4.0`
artifact retains the license notice and distribution terms included in that
artifact; the later repository migration does not retroactively relicense it.
Do not describe `1.4.0` as Apache-licensed. For every future release, verify
the wheel and sdist contain the intended Apache license file and metadata
before publishing. Keep the root `LICENSE`, SDK copy, `pyproject.toml`, and
legacy `setup.py` metadata in sync.

Before publishing, build both artifacts and verify that their metadata and
license file are present:

```bash
python -m build --sdist --wheel sdk/python
python -m twine check --strict sdk/python/dist/*
python -m zipfile -l sdk/python/dist/*.whl
tar -tf sdk/python/dist/*.tar.gz | grep -E '(^|/)LICENSE$|\.dist-info/licenses/'
```

Also generate and review the resolved Python and Node dependency license
inventories described in [the licensing policy](licensing.md). Do not infer
that dependencies are Apache-licensed merely because Synapse is.

The Apache 2.0 license applies to repository revisions and package artifacts
that include the licensing change, including the published `1.5.2` artifact.
Previously published artifacts such as `1.4.0` are not retroactively relicensed.
Do not overwrite or relabel an existing PyPI release; publish the next version
through the version-tag workflow.

## One-time setup (operator / maintainer)

1. **PyPI — trusted publishing configured and verified.** The `1.5.2` release
   completed successfully through the configured GitHub Actions OIDC publisher.
   For a new project, configure it on PyPI → Account settings → Publishing →
   *Add a new pending publisher*:
   - Project name: `synapse-memory-engine`
   - Owner: `721189` · Repository: `Synapse-Memory`
   - Workflow name: `publish-pypi.yml` · Environment name: `pypi`

   A pending publisher registers a new project on its first successful OIDC
   publish — no API token is created or stored. Synapse's publisher is already
   configured; the successful 1.5.2 run verifies this path.
2. **GitHub — `pypi` environment.** The repository's `pypi` environment is
   configured and was exercised by the successful 1.5.2 release. Review its
   protection rules under Settings → Environments; require reviewer approval
   for production releases where appropriate. The tag-triggered package workflow
   is not a substitute for full main-branch CI and deployment smoke testing.

## Release procedure

1. Bump the **SDK** version in lockstep: `sdk/python/pyproject.toml`,
   `sdk/python/setup.py`, `sdk/python/synapse_memory/__init__.py`,
   `sdk/python/synapse_memory/client.py` (`SDK_VERSION`),
   `sdk/python/synapse_memory/api/fastapi_server.py` (OpenAPI version),
   root `pyproject.toml`, the source-version summary in `README.md`, and
   `CHANGELOG.md`. The SDK version is checked independently from
   `package.json` and deployment image tags: publishing to PyPI does **not**
   publish or retag the engine/gateway container images.
2. Update `CHANGELOG.md`; merge to `main`; wait for the full CI matrix, the
   3072-dimensional pgvector integration test, and deployment smoke test to pass.
   Do not tag a release from a commit whose deployment checks are failing.
3. Tag and push — the tag must equal `v<version>`:

   ```bash
   VERSION=1.5.3  # current candidate; tag only after every release gate passes
   git tag -s "v${VERSION}" -m "Release Synapse Memory ${VERSION}"
   git push origin "v${VERSION}"
   ```

4. The `publish-pypi.yml` workflow then: runs the full unit suite → builds
   sdist+wheel → `twine check --strict` → asserts tag == package version →
   installs the wheel into a **fresh venv** and imports it (proving the
   published artifact is self-contained and owns the `synapse_memory` import)
   → publishes via OIDC.
5. After the exact version is visible on PyPI, update
   `SYNAPSE_MCP_EXPECTED_VERSION` in `.github/workflows/mcp-package-smoke.yml`
   and run that workflow against the published artifact. Do not change this pin
   while preparing an unpublished candidate: it intentionally tests the latest
   published package. Post-release smoke (the workflow proves wheel installation/import; a separate
   disposable PostgreSQL/pgvector smoke is still required for deployment readiness):

   ```bash
   python -m venv /tmp/smoke && /tmp/smoke/bin/pip install "synapse-memory-engine==<version>"
   /tmp/smoke/bin/python -c "import synapse_memory; print(synapse_memory.__version__)"
   ```

6. The `publish-mcp-registry.yml` workflow waits for the exact PyPI version to become available, validates `server.json`, then publishes its metadata to the official MCP Registry using GitHub Actions OIDC. The MCP Registry stores metadata only; it does not host the wheel.

`workflow_dispatch` is validation-only: it checks the selected main-branch
metadata and does not publish. Publishing is restricted to verified version tags.

## Yanking

If a bad release ships, yank it on PyPI (don't delete): existing pins keep
working, new installs are blocked, and the version number is retired. Then fix
forward with a new patch version.
