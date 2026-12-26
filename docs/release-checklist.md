# Release checklist

`main` is protected: changes land through a pull request with review and green
CI. A commit on `main` is **not** a release. The Python SDK is published
independently from the Node gateway and container images; each version group
must be internally consistent, and the tests for the exact release commit must pass.

## Version map (must match)

| Artifact | File |
|---|---|
| Python SDK | `sdk/python/pyproject.toml` → `version` |
| Runtime string | `sdk/python/synapse_memory/__init__.py` → `__version__` |
| SDK client/API strings | `client.py` → `SDK_VERSION`; FastAPI `version` in `api/fastapi_server.py`; `sdk/python/setup.py` |
| Workspace manifest | `pyproject.toml` (root) → `version` |
| Gateway package | `package.json` → `version` |
| Engine/gateway images | `deploy/docker-compose.yml` → `GATEWAY_VERSION` default |
| Helm chart | `deploy/helm-chart/Chart.yaml` → `version` (chart) and `appVersion` (code) |
| Documentation | `README.md` version badge and compatibility table |
| Changelog | `CHANGELOG.md` — a dated `## x.y.z` section |

## Steps

1. **CI green on the exact commit.** Every job in *Synapse CI/CD Matrix
   Pipeline* must pass, including `Python PGVector Integration Tests` (live
   Postgres + non-owner runtime role), the synthetic 3,072-dimensional halfvec HNSW
   integration test, `Split Docker Images + Compose Smoke`, and a fresh-database
   deployment smoke from empty volumes.
   A red run means no release, regardless of what the README says.
2. **Version bump** all Python SDK surfaces together (including the workspace
   manifest, README source-version summary, and changelog). Do not bump gateway,
   Helm, or image versions for an SDK-only PyPI release. Add a dated changelog
   section with user-visible changes and migration notes.
3. **Tag** `vX.Y.Z` and push the tag (`git tag -s vX.Y.Z && git push origin vX.Y.Z`).
4. **Publish** the SDK via the `publish-pypi.yml` workflow (trusted publishing).
   Build/push engine and gateway images only when their independently versioned
   code or deployment artifacts are intentionally being released.
5. **Verify the published artifact**, not the working tree:
   `pip install synapse-memory-engine==X.Y.Z` in a clean venv and run
   `python -c "import synapse_memory; print(synapse_memory.__version__)"`.
   Confirm the release workflow's built-wheel MCP stdio smoke passed before
   publication. Then set `SYNAPSE_MCP_EXPECTED_VERSION` in
   `.github/workflows/mcp-package-smoke.yml` to `X.Y.Z` and run the published
   package smoke workflow; it must verify both console-script aliases and all
   six tool names/input schemas from the PyPI artifact.
6. **Verify official MCP Registry publication.** Confirm the tag-triggered
   `publish-mcp-registry.yml` run succeeds and the registry entry reports
   `X.Y.Z` with the matching `synapse-memory-engine[mcp]==X.Y.Z` runtime pin.
7. **Create the GitHub release** referencing the changelog section, then confirm
   the release page lists the tag and the assets.
8. **Only then** update README, website and docs to call the version released.

## Documentation honesty rules

- Do not claim "CI green", "P0–P2 complete" or "production hardened" for a
  commit whose pipeline is red.
- Do not describe a fix as released before the tag and artifacts exist.
- Capacity and performance claims must cite `docs/capacity.md` or a benchmark
  artifact committed to the repository, never an assumption.
