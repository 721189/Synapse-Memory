# Release checklist

A merge to `main` is a source-code change, not a product release. The live
GitHub branch-protection/ruleset configuration must be verified by a maintainer
with repository administration access; do not assume that CI or CODEOWNERS
settings are enforced from a green workflow badge. A commit on `main` is **not**
a release. The Python SDK is published independently from the Node gateway and
container images; each version group must be internally consistent, and the
tests for the exact release commit must pass.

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

Current published/candidate distinction: the published Python SDK remains **1.5.2**. PR #155 is an unpublished **1.5.3** integration candidate at **schema v27**; it remains draft pending exact-head CI, an independent qualified security review, controller/privacy approval of erasure-evidence retention, and witnessed production restore/notification checks. Do not use the candidate schema number as evidence that a published 1.5.2 deployment is already on v27.

## Independent version tracks

| Surface | Published/default state | Release source |
|---|---|---|
| Python SDK / PyPI `synapse-memory-engine` | 1.5.2 published; 1.5.3 candidate unpublished | `sdk/python/pyproject.toml` and matching runtime/client/OpenAPI metadata |
| HTTP API compatibility | v1 | FastAPI contract |
| Gateway Node package | 1.3.1 | `package.json` |
| Engine and gateway image defaults | v1.3.1 | Compose and Helm image defaults |
| Helm chart | 0.3.0; appVersion 1.3.1 | `deploy/helm-chart/Chart.yaml` |
| Database schema | v27 in the candidate branch | `CURRENT_SCHEMA_VERSION` and ordered forward-only migrations |

An SDK-only PyPI release does not automatically publish or retag the Node
gateway, engine/gateway images, or Helm chart. Verify each surface against its
own source of truth; do not force unrelated version tracks to share one number.
The SDK release tag must match the Python SDK version exactly. Image and chart
versions change only when their respective artifacts are intentionally released.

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

## Subject-erasure key-management gate

Before enabling strict subject attribution or the receipt API in production:

- Configure the same `SYNAPSE_REQUIRE_SUBJECT_ATTRIBUTION` value in the
  migration/provisioning and runtime environments. For Compose, confirm the
  `db-provision` and engine containers both receive this setting. Do not
  activate strict mode until every in-scope writer supplies subject IDs and
  the v18 legacy-row preflight passes.
- Supply all retained `SYNAPSE_SUBJECT_REF_KEYS` versions, the current version,
  and an independently managed stable tombstone key. Keep old subject-reference
  key versions while rows still depend on them. Never use a generated or
  ephemeral key for durable subject erasure.
- Keep the active Ed25519 private seed in the secret manager. The optional
  `SYNAPSE_ERASURE_VERIFY_KEYS` map must contain only retired public keys.
  Stage the next public key to all updated replicas before switching the active
  signing key ID/private seed. Keep old public keys while stored receipts,
  tombstone retries, restores, or external verification may need them.
- Perform an integration test using synthetic data: erase a subject, rotate the
  signer, restart the service, retry the same erasure, and verify that the
  original receipt hash and key ID are returned. Also test that a missing
  retired key produces `PARTIAL/verification_failed` and never a new COMPLETED
  receipt.

The receipt ledger currently has no automated retention/retirement workflow.
Do not remove historical public keys until an approved data-retention process
establishes that their receipts are no longer required.

## Independent security, privacy and operational sign-off

Passing automated CI and an automated code review is necessary but is not
independent security assurance. Use the [independent security review packet](INDEPENDENT_SECURITY_REVIEW_PACKET.md)
to scope the external assessment and record reproducible findings. The
[ten-workstream status ledger](SECURITY_HARDENING_STATUS.md) tracks implementation
evidence separately from assurance and release approval. Before
merging this release candidate or using it with regulated or production
personal data, record approval from reviewers independent of the implementation
author:

- **Security review:** assess signed tenant RLS and cross-tenant isolation,
  runtime/migration role boundaries, SECURITY DEFINER function ownership and
  ACLs, audit replay and pool-retirement behavior, API-key lifecycle
  transactionality, subject-scoped erasure authorization, receipt signing and
  key rotation. Record reviewer identity, scope, date, findings and disposition.
- **Privacy/legal review:** assess controller/processor responsibilities,
  lawful basis and retention for pseudonymous subject references, tombstones
  and append-only receipts; confirm product claims match actual erasure coverage
  and exclusions. A signed receipt is evidence of the configured operation; it
  does not prove deletion from WAL/PITR archives, backups, replicas, external
  processors, application logs or model weights.
- **Operations review:** verify production migrate-then-run deployment with
  DML-only runtime credentials, secret custody and recovery, PostgreSQL backup/
  restore and erasure drills, incident procedures, receipt/key retention, and
  approved restore/rollback procedures. Confirm every engine replica is
  scraped and alerting is configured for partial/failed erasure outcomes,
  audit-persistence failures, stale recovery-purge success timestamps, and
  saturated purge cycles. The 1.5.3 candidate now contains ordered multi-key
  decryption and a bounded re-encryption CLI, but deployments requiring
  periodic content-key rotation remain blocked until exact-head tests, a
  disposable restore/rotation drill and independent operational review pass.
  Receipt and tombstone retention also requires an approved policy before
  client onboarding.
- **License review:** obtain qualified approval for the exact SDK/image artifacts
  and required notices. The all-extras inventory includes optional CUDA/NVIDIA
  components with metadata labels requiring manual review; the standard SDK
  wheel/default engine-image scope is distinct from opt-in GPU/local-model
  distributions.

Automated tests, Trivy scans, Codex code review and repository-authored
checklists do not replace these independent approvals. Keep PR #155 in draft
and do not tag, publish, merge, or call the candidate production-ready until
all required reviewers have recorded their decisions.

## Third-party dependency license gate

Before publishing an SDK or container artifact, inspect the resolved dependency
inventory produced by the exact release commit's **License and SDK Distribution
Check** workflow. The workflow generating an inventory is not itself a legal
compatibility decision.

- Review unknown, custom, dual, copyleft, proprietary, and attribution-bearing
  license entries against the exact artifact being released. Verify required
  license texts and notices are present in any redistributed source or image.
- The current all-extras inventory includes the optional `local-models` stack.
  It resolves PyTorch and NVIDIA CUDA components, including a
  `cuda-toolkit` package whose metadata scanner result is `UNKNOWN`. These
  components are not base SDK dependencies and are not present in the default
  engine image (`sdk/python[pgvector]`); they enter when the optional
  `local-models` extra is installed.
- Do not publish a GPU-enabled engine image (`INSTALL_LOCAL_MODELS=true`) or
  redistribute CUDA components until the NVIDIA CUDA EULA and its component
  redistribution list have been reviewed for the exact files and delivery
  model, and required legal approval/notices are recorded. The NVIDIA EULA
  limits redistribution to identified portions and conditions; do not infer
  unrestricted rights from PyPI package metadata.
- For an SDK-only PyPI release, verify that the wheel does not bundle the
  optional CUDA dependencies and accurately describes optional extras. Keep
  the optional GPU distribution gate separate from the default image and
  standard wheel release decision.

The detailed inventory snapshot and current findings are maintained in
[docs/licensing.md](licensing.md).

## Documentation honesty rules

- Do not claim "CI green", "P0–P2 complete" or "production hardened" for a
  commit whose pipeline is red.
- Do not describe a fix as released before the tag and artifacts exist.
- Capacity and performance claims must cite `docs/capacity.md` or a benchmark
  artifact committed to the repository, never an assumption.
