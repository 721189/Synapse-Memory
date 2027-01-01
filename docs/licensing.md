# Licensing and Open-Core Policy

## Current repository license

The original Synapse Memory source code and documentation in this repository
are licensed under the [Apache License, Version 2.0](../LICENSE), unless a
specific file or directory states a different license. Copyright in the
original project work remains with its copyright holder; the Apache license
grants users the rights described in its terms.

This license permits commercial use, modification, redistribution, and
hosting of the covered work, subject to its conditions. It does not require
users to publish modifications. It does not grant rights to the Synapse
trademarks; see [TRADEMARKS.md](../TRADEMARKS.md).

## Open-core boundary

The current repository is the open-source developer core. This includes the
Python SDK, memory engine, retrieval components, agent execution controls,
HTTP API, self-hosted dashboard/gateway, deployment manifests, examples,
tests, and documentation present in this repository.

Future managed-cloud control-plane services, hosted operations, enterprise
support, service-level commitments, and other separately developed commercial
services may be offered under separate commercial terms. Keep future
proprietary implementation in a separately licensed repository or clearly
separated distribution with its own license notices. Do not silently place
proprietary source files under this repository's root Apache license.

The open-source core must remain useful for developers to install, modify,
self-host, and use in commercial applications. Do not remove essential
existing core capabilities solely to force a hosted-service upgrade.

## Third-party dependencies and assets

The repository license does not relicense dependencies or externally supplied
materials. Each dependency, model, dataset, font, icon, generated asset, base
image, and copied code fragment remains subject to its own license and notices.

Before adding or updating dependencies, record the package, resolved version,
license expression, source URL, and any attribution or redistribution
obligations. Review the full resolved dependency graph, not only direct
dependencies in `pyproject.toml`, `requirements*.txt`, or `package.json`.

### Historical Node lockfile metadata snapshot (2026-10-30)

At the 2026-10-30 snapshot, `package-lock.json` contained 275 package entries
with a populated `license` field. Its raw metadata groups as follows:

| License expression | Package entries |
|---|---:|
| MIT | 199 |
| Apache-2.0 | 30 |
| MPL-2.0 | 24 |
| BSD-3-Clause | 13 |
| ISC | 6 |
| CC-BY-4.0 | 1 |
| BSD-2-Clause | 1 |
| 0BSD | 1 |

The 24 MPL-2.0 entries are the platform-specific `lightningcss` packages
(versions 1.32.0 and 1.33.0). The single CC-BY-4.0 entry is
`caniuse-lite@1.0.30001819`, which the lockfile marks as a development
dependency. These dependencies retain their own licenses; they are not
covered by Synapse's Apache grant. Check the resolved production dependency
report and deployment image contents before release, and preserve required
third-party license texts and attributions.

This is a snapshot of lockfile metadata, not a completed legal compatibility
or binary-redistribution audit. The Python dependency graph has no checked-in
lockfile and still requires a resolved-environment inventory.

### Dependency report findings (initial resolved inventory, 2026-10-30)

The first CI-generated report resolved 89 Python distributions and 185 Node
packages. The raw reports are attached to the PR workflow run as the
`third-party-license-inventory` artifact.

Items requiring explicit notice/redistribution review include:

- `psycopg2-binary 2.9.13` is LGPL v3 or later with an OpenSSL linking
  exception. It is pulled by the optional PostgreSQL integration extra and
  must be considered when redistributing an image or bundle that includes it.
- `certifi 2026.10.23` includes an MPL-2.0 certificate bundle. `orjson
  3.13.0` and `tqdm 4.70.1` report mixed MPL/MIT license expressions; review
  the exact covered files and preserve the corresponding notices.
- Node's `lightningcss` packages (1.32.0 and 1.33.0) report MPL-2.0.
  `caniuse-lite 1.0.30001819` reports CC-BY-4.0 and is marked development-only
  in the lockfile; verify whether its data is incorporated into distributed
  build output and preserve attribution where required.
- `dirtyjson 1.0.8` reports an AFL/MIT dual-license expression. Select and
  record the applicable license basis when distributing it.

The Node inventory includes one additional record for the local
`synapse-memory-gateway@1.3.1` workspace itself. `license-checker` reports
that record as `UNLICENSED` because the workspace package is intentionally
marked `private: true` to prevent accidental npm publication. This is not a
third-party dependency. The source repository and both `package.json` and
lockfile root metadata declare `Apache-2.0`. Excluding that local workspace
record leaves 184 third-party package entries, all with a reported license
expression; this is not a substitute for review of the special-license
obligations above.

This inventory is a useful triage result, not a legal sign-off. For binary
container releases, check the exact packages that make it into each image,
include the applicable license texts and attributions, and assess LGPL/MPL
source or relinking obligations for the shipped artifacts. The package-level
report alone does not determine whether a specific deployment image redistributes
a given dependency.

### Historical resolved inventory snapshot (2026-12-27; candidate commit `1f0464ac`)

This historical CI inventory was generated from a clean environment using
`python -m pip install -e "sdk/python[all]"` and `npm ci` on the
1.5.3 integration candidate commit `1f0464acac2d90a4382f78921bf9e39fd06d6f52`.
The [License and SDK Distribution Check run](https://github.com/721189/Synapse-Memory/actions/runs/52103538861)
completed successfully on that exact code/dependency graph and uploaded the
[third-party license inventory artifact](https://github.com/721189/Synapse-Memory/actions/runs/52103538861/artifacts/17973058940)
(SHA-256: `25a0ca829e1e018e1801fdefc8e1a45a893ca25cdac8c521f4be0a8dccecd77c`).
It covers the core SDK plus all declared optional SDK extras, including the
optional local-neural-model integration; it is broader than the dependencies
of the default SDK installation. The report contains 131 Python distributions
and 190 Node package records.

Python report triage:

- 14 distributions are marked `LicenseRef-NVIDIA-Proprietary`, and
  `nvidia-cusparselt-cu13 0.8.1post1` is marked
  `NVIDIA Proprietary Software`. `cuda-toolkit 13.2.2` is marked
  `UNKNOWN` by the package metadata scanner. Its PyPI project describes it
  as an NVIDIA CUDA Toolkit meta-package; the current report does not establish
  that its own metadata provides a redistributable license grant.
- These CUDA packages enter through the optional local-model path:
  `sentence-transformers` is in the SDK's `local-models` extra and in the
  aggregate `all` extra; the resolved `torch 2.16.0` Linux dependency set
  includes `cuda-toolkit==13.2.2` and NVIDIA CUDA libraries. They are not in
  the base `[project].dependencies`. The standard engine Docker build installs
  `sdk/python[pgvector]`; it only installs `sdk/python[local-models]` when
  `INSTALL_LOCAL_MODELS=true`. Thus this finding does not describe the default
  SDK runtime or default engine image, but it does affect all-extra installs
  and opt-in local-model/GPU images.
- The NVIDIA CUDA EULA says its distribution grant applies only to identified
  redistributable portions in object-code form, subject to stated conditions;
  it also restricts stand-alone redistribution and reserves some developer
  tools for internal use. Before publishing a GPU-enabled image or otherwise
  redistributing CUDA components, perform a component-level EULA/redistributable
  file review and obtain qualified legal approval. Do not infer blanket
  redistribution rights from a `LicenseRef` label. References:
  [NVIDIA CUDA Toolkit EULA](https://docs.nvidia.com/cuda/eula/index.html),
  [cuda-toolkit 13.2.2 package metadata](https://pypi.org/project/cuda-toolkit/13.2.2/),
  and [PyTorch 2.16.0 dependency report](https://pydeps.com/project/torch/).
- `nvidia-nvjitlink 13.5.79` is also reported with an unknown project URL.
  Its license label is NVIDIA proprietary, but its source/project URL still
  needs to be recorded in the vendor notice inventory.
- Other review items include `psycopg2-binary 2.9.13` (LGPL with an OpenSSL
  linking exception), `certifi 2026.11.20` (MPL-2.0), `dirtyjson 1.0.8`
  (AFL/MIT dual license), `meteorjson 3.13.0` (MPL-2.0 with Apache-2.0 or
  MIT alternative), and `tqdm 4.70.2` (MPL-2.0/MIT). The `scipy 1.18.1`
  wheel reports BSD metadata but also lists bundled OpenBLAS/LAPACK and
  GCC-runtime components, including GPL-3.0-or-later with the GCC Runtime
  Library Exception and LGPL-2.1-or-later notices. Inspect and preserve the
  actual notices for artifacts that are redistributed.

Node report triage:

- The 190 records consist of 189 third-party packages plus the local
  `synapse-memory-gateway@1.3.1` workspace record. That first-party record is
  marked `UNLICENSED` by `license-checker` because the workspace is private;
  it is not a third-party dependency. The root `package.json` itself declares
  `Apache-2.0` and points to the repository LICENSE.
- The 189 third-party records group as: MIT 152, BSD-3-Clause 13,
  Apache-2.0 11, ISC 6, MPL-2.0 4, CC-BY-4.0 1, BSD-2-Clause 1, and 0BSD 1.
  The four MPL records are the platform-specific `lightningcss` entries;
  `caniuse-lite` is the single CC-BY-4.0 data package and is marked
  development-only in the lockfile.

The inventory workflow generates metadata reports; it does not validate
license compatibility, and it does not bundle all listed dependencies into
the SDK wheel. These reports are historical evidence for the exact commit
above, not a legal sign-off or an inventory of later candidate heads. Generate
and review the artifact from the exact release-candidate commit before
publishing. The historical run's reports are attached to
[the December 27, 2026 CI workflow run](https://github.com/721189/Synapse-Memory/actions/runs/52098938980).
The GPU-specific findings remain an explicit review item for opt-in GPU
distributions, not evidence that the default PyPI SDK wheel contains CUDA
binaries. Keep this scope distinction in all release notices and do not
describe the full dependency graph as legally cleared.

### Reproducible inventory commands

Run these in clean environments from the repository root and retain the
reports with release evidence.

Python SDK, including optional runtime integrations:

```bash
python -m venv .venv-license-audit
# Activate the environment, then:
python -m pip install --upgrade pip
python -m pip install -e "sdk/python[all]"
python -m pip install pip-licenses
pip-licenses --format=json --with-urls --with-license-file \
  > python-third-party-licenses.json
```

Node production dependency tree:

```bash
npm ci
npx --yes license-checker --production --summary
npx --yes license-checker --production --json \
  > node-third-party-licenses.json
```

These commands generate an inventory; they do not make a legal compatibility
decision. Review unknown, custom, dual, copyleft, source-available, or
restrictive license expressions manually. Confirm that all required notices
are included in source and binary distributions. Include licenses for
container base images and operating-system packages in the deployment SBOM
review as well.

Do not describe the dependency set as fully audited until the reports have
been reviewed and any required notices or remediation have been completed.
Do not copy the report output into the repository without reviewing it for
accuracy and reproducibility.

## Contributions

Contributions are accepted under Apache License 2.0 and require the
[Developer Certificate of Origin](../DCO) sign-off. We do not currently
require a CLA. A contributor must have the right to submit every part of
their contribution under the stated license.

## Releases and previously published packages

The Apache 2.0 grant applies to repository revisions and package artifacts
that actually include this licensing change. It does not retroactively change
the license of previously published PyPI artifacts, tagged source releases,
or copies already distributed under earlier terms. The next SDK release must
include the Apache license file and correct package metadata in both the wheel
and source distribution.

## Legal review

This document describes the project's intended licensing model; it is not
legal advice. Obtain qualified legal review of the final release, third-party
dependency inventory, trademark policy, and any separate hosted-service or
enterprise agreements.


### Follow-up exact-head inventory — 2026-12-27

A second clean-environment inventory was generated on PR #155 head
`750f7634b4d4bc2ea4650b32b8a5557fd4dda265`. The
[License and SDK Distribution Check run](https://github.com/721189/Synapse-Memory/actions/runs/52110507736)
completed both jobs successfully. Its
[third-party license inventory artifact](https://github.com/721189/Synapse-Memory/actions/runs/52110507736/artifacts/17976068173)
contains 131 Python distribution records and 190 Node package records
(189 third-party entries plus the private first-party gateway workspace).
The ZIP SHA-256 is
`895ee5e16e6442e8522a147a4df9be3eaec1a0b0e35eeae456861800384daee7`.

The fresh report reproduces the material findings above:

- Python: 14 NVIDIA proprietary-labelled distributions, one
  `NVIDIA Proprietary Software` label, and `cuda-toolkit==13.2.2` marked
  `UNKNOWN`. These arrive through the opt-in local-model dependency graph,
  not the base SDK dependencies. `scipy==1.18.1` lists bundled OpenBLAS,
  LAPACK, GCC Runtime Library Exception and LGPL components in its wheel
  notices. The report also confirms `psycopg2-binary==2.9.13`,
  `certifi==2026.11.20`, `dirtyjson==1.0.8`,
  `meteorjson==3.13.0`, and `tqdm==4.70.2` for manual notice review.
- Node: 189 third-party package records: MIT 152, BSD-3-Clause 13,
  Apache-2.0 11, ISC 6, MPL-2.0 4, CC-BY-4.0 1, BSD-2-Clause 1, and
  0BSD 1. The remaining record is the first-party private workspace, not a
  third-party package; root `package.json` declares Apache-2.0.
- The separate SDK build job passed its Apache-2.0 package metadata check.
  That check verifies package metadata/build output, not dependency-license
  compatibility, legal acceptance, or inclusion of all-extras dependencies
  in the published SDK wheel.

This is a reproducibility and metadata check at the current candidate head,
not an independent legal review. The CUDA unknown/proprietary entries remain
a hold for any GPU/local-model image or distribution that redistributes those
components. Qualified legal review is still required for special-license
obligations and final artifact scope before release approval.

### Current Node lockfile metadata audit — 2026-12-31

The current PR #155 candidate's `package-lock.json` (lockfile v3; Git blob ID `8015a698ab6b1098e19e227149fbe43d1244f5a0`) contains 277 third-party package entries. All 277 have a populated `license` field in lockfile metadata; this does not establish that all licenses are compatible or that every package is shipped in the production image.

| Lockfile license expression | Entries |
|---|---:|
| MIT | 201 |
| Apache-2.0 | 30 |
| MPL-2.0 | 24 |
| BSD-3-Clause | 13 |
| ISC | 6 |
| CC-BY-4.0 | 1 |
| BSD-2-Clause | 1 |
| 0BSD | 1 |

The 24 MPL-2.0 entries are 12 platform packages for `lightningcss@1.32.0` and 12 for `lightningcss@1.33.0`; all are marked development dependencies in the lockfile. The single CC-BY-4.0 entry is `caniuse-lite@1.0.30001819`, also marked development-only. No lockfile package has a missing license field or an `UNKNOWN`, `UNLICENSED`, or `LicenseRef-*` expression. These are package-manager metadata findings only: preserve the actual MPL texts and CC-BY attribution when applicable, and inspect generated build output before making a distribution-scope decision.

The Node lockfile is more recent than the historical resolved inventories above. The exact-head CI job `Generate resolved dependency license inventories` must also complete and its generated Python and Node reports must be reviewed before this candidate is treated as inventoried. The Python `[all]` extra still includes the optional local-model stack; the December 27 report identified NVIDIA proprietary/unknown CUDA components in that optional dependency graph. This remains a hold for redistribution of local-model/GPU images until a component-level redistribution and notice review is completed. It is not evidence that the default SDK wheel or default engine image contains those CUDA components.


### Exact-head resolved dependency inventory — 2026-12-31

The inventory artifact from PR #155 commit `5f8dd2963f216655340119c7040cb5037a0f9d99` was generated by License and SDK Distribution Check run [52969613712](https://github.com/721189/Synapse-Memory/actions/runs/52969613712). Artifact [18331472084](https://github.com/721189/Synapse-Memory/actions/runs/52969613712/artifacts/18331472084) has SHA-256 `9abd59496bc995e19f2fabf4cd73d039004b0744b8b27848acc96266e15596f3`.

That artifact contains 131 Python distribution records and 185 resolved Node records. The Node report represents 184 third-party package/version records plus the repository's own private `synapse-memory-gateway@1.3.1` workspace record. The first-party workspace record is marked `UNLICENSED` by `license-checker` because the package is private; the root `package.json` declares `Apache-2.0`. It is not a third-party dependency and is not published as a public npm package.

Node third-party license expressions in that artifact:

| Expression | Resolved records |
|---|---:|
| MIT | 147 |
| BSD-3-Clause | 13 |
| Apache-2.0 | 11 |
| ISC | 6 |
| MPL-2.0 | 4 |
| CC-BY-4.0 | 1 |
| BSD-2-Clause | 1 |
| 0BSD | 1 |

The four MPL records are `lightningcss` and platform-specific packages across two versions. The CC-BY-4.0 record is `caniuse-lite`. Preserve applicable license text and attribution in any binary or source artifact that contains them; the inventory alone does not establish which files survive the production build.

Python all-extras report findings:

- 15 NVIDIA-associated distributions carry a proprietary label: `nvidia-cublas`, `nvidia-cuda-cccl`, `nvidia-cuda-cupti`, `nvidia-cuda-nvrtc`, `nvidia-cuda-runtime`, `nvidia-cudnn-cu13`, `nvidia-cufft`, `nvidia-cufile`, `nvidia-cusolver`, `nvidia-cusparse`, `nvidia-cusparselt-cu13`, `nvidia-nccl-cu13`, `nvidia-nvjitlink`, `nvidia-nvshmem-cu13`, and `nvidia-nvtx`.
- `cuda-toolkit==13.2.2` is reported as `UNKNOWN`. `nvidia-nvjitlink==13.5.79` also has an unknown project URL in the report.
- Other manual notice/compatibility reviews include `psycopg2-binary==2.9.13` (LGPL with an OpenSSL linking exception), `certifi==2026.11.20` (MPL-2.0), `tqdm==4.70.2` (MPL-2.0/MIT), `meteorjson==3.13.0` (MPL-2.0 with Apache/MIT alternative), `dirtyjson==1.0.8` (AFL/MIT), and `scipy==1.18.1`, whose wheel metadata lists bundled OpenBLAS/LAPACK and GCC-runtime components with additional GPL/LGPL notices. Dual-license/alternative-license records should be assessed under the exact chosen option and applicable notice obligations.

The Python inventory job for run 52969613712 installed `sdk/python[all]`. The project declares `local-models` separately and includes `sentence-transformers` in `all`; the Docker engine image installs `[pgvector]` by default and only adds `[local-models]` when `INSTALL_LOCAL_MODELS=true`. Accordingly, the NVIDIA/CUDA findings are a release hold for the optional local-model/GPU dependency graph and any image/artifact that redistributes those components. They are not evidence that the base SDK wheel or default engine image contains the CUDA stack.

**Inventory coverage improvement:** review of the workflow showed that a single `[all]` report did not include the separate `mcp` and `dev` extras and did not distinguish default SDK dependencies from optional packages. The workflow now creates two isolated Python reports: base SDK runtime dependencies (`python-core-licenses.json`) and the union of all runtime extras plus MCP and dev tooling (`python-all-extras-licenses.json`), both including license files. The older artifact above remains an accurate historical snapshot of the `[all]` install only. Both reports from the new exact-head run must be reviewed before the licensing inventory can be marked complete.

The SDK build job for commit `5f8dd2963f216655340119c7040cb5037a0f9d99` passed its Apache-2.0 wheel/sdist metadata and license-file checks. This does not authorize redistribution of the proprietary/unknown CUDA components or replace qualified legal review. The default SDK artifact's required dependencies remain distinct from optional extras; inspect each actual published artifact and container image separately.


### Exact-head resolved dependency inventory — 2026-12-31 (commit 13e1951)

The clean-environment inventory was generated by License and SDK Distribution Check run [52974725020](https://github.com/721189/Synapse-Memory/actions/runs/52974725020) for PR #155 commit `13e195128002d0755b9a679823950f04bb9e40bf`. Artifact [18334705172](https://github.com/721189/Synapse-Memory/actions/runs/52974725020/artifacts/18334705172) has SHA-256 `e5f10b3bb6216e40a136a26e0f3d8d22b5327bf1c66e97d9251000872c3819be`.

The artifact contains 23 base Python runtime distributions, 154 Python distributions in the aggregate optional/runtime/development inventory, and 185 Node records. The Node report contains 184 third-party packages plus the private first-party `synapse-memory-gateway@1.3.1` workspace record. That workspace is marked `UNLICENSED` by the scanner because it is private; the root package declares Apache-2.0. It is not a third-party package or public npm release.

The base Python inventory has no `UNKNOWN` or proprietary-labelled distribution. The all-extras inventory flags 15 NVIDIA-associated proprietary-labelled distributions: `nvidia-cublas`, `nvidia-cuda-cccl`, `nvidia-cuda-cupti`, `nvidia-cuda-nvrtc`, `nvidia-cuda-runtime`, `nvidia-cudnn-cu13`, `nvidia-cufft`, `nvidia-cufile`, `nvidia-cusolver`, `nvidia-cusparse`, `nvidia-cusparselt`, `nvidia-nccl-cu13`, `nvidia-nvjitlink`, `nvidia-nvshmem-cu13`, and `nvidia-nvtx`. It also reports `cuda-toolkit==13.2.2` as `UNKNOWN`; `nvidia-nvjitlink==13.5.79` has an unknown project URL. These findings remain a hold for redistribution of optional local-model/GPU dependencies until component-level NVIDIA terms, redistributable-file scope, source URLs and notice obligations are reviewed. They are not evidence that the base SDK wheel or default engine image includes CUDA binaries.

The Node third-party license counts are MIT 147, BSD-3-Clause 13, Apache-2.0 11, ISC 6, MPL-2.0 4, CC-BY-4.0 1, BSD-2-Clause 1 and 0BSD 1. Preserve applicable MPL notices and CC-BY attribution where those components are present in a distributed artifact. The report is dependency metadata, not a determination of production bundle contents.

Additional manual review remains required for `psycopg2-binary==2.9.13` (LGPL with OpenSSL linking exception), `certifi` (MPL-2.0), `tqdm` (MPL/MIT), `meteorjson` (MPL with Apache/MIT alternative), `dirtyjson` (AFL/MIT), and `scipy==1.18.1`, whose wheel notices identify bundled OpenBLAS/LAPACK and GCC runtime components with GPL/GCC Runtime Library Exception and LGPL notices. Review actual shipped artifacts and include applicable texts/attributions. The successful SDK metadata job does not constitute a dependency-compatibility or legal sign-off.

The inventory workflow completed successfully, as did the separate SDK wheel/sdist build and Apache-2.0 metadata checks. Qualified licensing review remains pending; do not mark the dependency set legally cleared or publish GPU-enabled artifacts on the basis of this inventory alone.


### Exact-head resolved dependency inventory — 2026-12-31 (commit b613cec)

The latest clean-environment dependency inventory was generated by License and SDK Distribution Check run [52984664619](https://github.com/721189/Synapse-Memory/actions/runs/52984664619) for PR #155 source/test head `b613cec32479af9218e17fdf7821a17bdbbe9832`. Artifact [18337328547](https://github.com/721189/Synapse-Memory/actions/runs/52984664619/artifacts/18337328547) has SHA-256 `c1ed9d17d70d72344a1faff910e85c0485feca57183740ec1198f1c7c23e6189`. The archive was downloaded and its SHA-256 independently recomputed before reviewing the three reports.

The artifact contains 23 base Python runtime distributions, 154 Python distributions in the expanded all-extras inventory, and 185 Node records. The Node report contains 184 third-party packages plus the private first-party `synapse-memory-gateway@1.3.1` workspace record. The workspace record is marked `UNLICENSED` by the scanner because it is private; the root package declares Apache-2.0. It is not a third-party dependency or public npm release.

The base Python inventory contains no `UNKNOWN` or proprietary-labelled distribution. The all-extras inventory flags 15 NVIDIA-associated proprietary-labelled distributions: `nvidia-cublas`, `nvidia-cuda-cccl`, `nvidia-cuda-cupti`, `nvidia-cuda-nvrtc`, `nvidia-cuda-runtime`, `nvidia-cudnn-cu13`, `nvidia-cufft`, `nvidia-cufile`, `nvidia-cusolver`, `nvidia-cusparse`, `nvidia-cusparselt-cu13`, `nvidia-nccl-cu13`, `nvidia-nvjitlink`, `nvidia-nvshmem-cu13`, and `nvidia-nvtx`. `cuda-toolkit==13.2.2` is `UNKNOWN`; `nvidia-nvjitlink==13.5.79` has an unknown project URL. These findings remain a hold for redistribution of optional local-model/GPU dependencies until component-level NVIDIA terms, redistributable-file scope, source URLs and notice obligations are reviewed. They are not evidence that the base SDK wheel or default engine image contains CUDA binaries.

Node third-party license counts are MIT 147, BSD-3-Clause 13, Apache-2.0 11, ISC 6, MPL-2.0 4, CC-BY-4.0 1, BSD-2-Clause 1 and 0BSD 1. Preserve applicable MPL texts and CC-BY attribution where these packages or derived data are present in a distributed artifact; the report alone does not establish actual production bundle contents.

Additional manual review remains required for `psycopg2-binary==2.9.13` (LGPL with OpenSSL linking exception), `certifi==2026.11.20` (MPL-2.0), `tqdm==4.70.2` (MPL-2.0 AND MIT), `meteorjson==3.13.0` (MPL-2.0 AND Apache-2.0 OR MIT), `dirtyjson==1.0.8` (AFL/MIT), and `scipy==1.18.1`, whose wheel notices list OpenBLAS/LAPACK and GCC runtime components, including GPL-3.0-or-later WITH GCC Runtime Library Exception and LGPL-2.1-or-later notices. Review actual shipped artifacts and include applicable notices. The passing SDK wheel/sdist Apache-2.0 metadata job is not a dependency-compatibility or legal sign-off.

The inventory job installed the distinct base SDK dependency set and the expanded union of optional runtime extras, MCP and development tooling. The default engine image installs the `pgvector` extra; local-model/GPU dependencies are opt-in. Any artifact that redistributes the flagged NVIDIA/CUDA packages remains on hold pending qualified component-level review. The inventory reports metadata; it does not prove what is included in a particular wheel, image or deployment bundle.

The workflow and SDK distribution jobs both passed on this head. Qualified licensing review remains pending. Do not mark the complete dependency graph legally cleared or publish GPU-enabled artifacts on the basis of this automated inventory.


### Latest exact-head resolved dependency inventory — 2026-12-31 (commit 92dc441)

The clean-environment inventory was generated by License and SDK Distribution Check [run 52987528873](https://github.com/721189/Synapse-Memory/actions/runs/52987528873) on PR #155 source/test head `92dc441f19a5ca6244def8ae81bb7461fa3e5773`. Artifact [18337844373](https://github.com/721189/Synapse-Memory/actions/runs/52987528873/artifacts/18337844373) has SHA-256 `4cc0ff29742dd4475bd459e2ead8c999967f18132b323032e3f5291278235bc3`; the downloaded ZIP's SHA-256 was recomputed and matched the artifact digest.

The artifact contains 23 base Python runtime distributions, 154 Python distributions in the expanded all-extras inventory, and 185 Node records (184 third-party dependencies plus the private first-party `synapse-memory-gateway@1.3.1` workspace record). The base Python inventory has no unknown or proprietary-labelled distribution. The optional/all-extras inventory continues to report 15 NVIDIA-associated proprietary-labelled distributions and `cuda-toolkit==13.2.2` as `UNKNOWN`. The Node counts remain MIT 147, BSD-3-Clause 13, Apache-2.0 11, ISC 6, MPL-2.0 4, CC-BY-4.0 1, BSD-2-Clause 1 and 0BSD 1, plus the private workspace record marked `UNLICENSED` by the scanner.

The exact-head report reproduces the special-license triage documented above: optional NVIDIA/CUDA components, `psycopg2-binary` (LGPL with OpenSSL linking exception), MPL/dual-license dependencies, AFL/MIT `dirtyjson`, and SciPy wheel-bundled OpenBLAS/LAPACK/GCC runtime notices. This report is a dependency metadata inventory, not a legal compatibility decision or a record of exactly which packages are shipped in every wheel/image. Do not redistribute optional GPU/local-model artifacts containing flagged components until qualified component-level review and required notice handling are complete. Qualified licensing sign-off remains pending.


### Latest final-head dependency inventory — 2026-12-31 (PR head 7d951d2)

The dependency inventory for final PR head `7d951d2e1764410865e9c4082380bfd7027738b9` was generated by License and SDK Distribution Check [run 52989263128](https://github.com/721189/Synapse-Memory/actions/runs/52989263128). Artifact [18338938249](https://github.com/721189/Synapse-Memory/actions/runs/52989263128/artifacts/18338938249) has SHA-256 `e16f69cc87793f1b080289d723590280febd642103af67ac8a65ad607cecc7a8`; the downloaded ZIP SHA-256 was independently recomputed and matched. The reports contain 23 base Python records, 154 expanded all-extras Python records, and 185 Node records. The base Python inventory has no unknown/proprietary-labelled dependencies. The optional/all-extras inventory retains 15 NVIDIA-associated proprietary-labelled packages and `cuda-toolkit==13.2.2` marked `UNKNOWN`; optional GPU/local-model redistribution remains blocked pending qualified component-level review. Node license counts and special-license review findings match the prior exact-head snapshots in this file. This final workflow is a docs/configuration-only follow-up to the already tested source/test head `92dc441`; the dependency graph is unchanged.
