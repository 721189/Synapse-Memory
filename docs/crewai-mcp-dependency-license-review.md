# CrewAI example dependency-license review

This note records the automated dependency inventory and source checks for
`examples/crewai_mcp/`. It is an engineering evidence record, not legal advice
or a formal legal clearance.

## Automated inventory

The `License and SDK Distribution Check` workflow on PR #164 produces a
`third-party-license-inventory` artifact from the pinned CrewAI example
environment.

The first inventory attempt installed `pip-licenses` into the same virtual
environment as the example, so the scanner and its own dependencies were
included in the package count. The workflow now installs the scanner in a
separate environment and uses its `--python` option to inspect only the CrewAI
host environment.

The final reduced-host inventory from workflow run
[#1046](https://github.com/721189/Synapse-Memory/actions/runs/53283448233)
contains **64 packages** in `crewai-example-third-party-licenses.json`.
The workflow completed successfully and uploaded artifact
`third-party-license-inventory` (artifact ID `18460121025`, ZIP SHA-256
`d8a1d7a96a7632e4fd2a2cc62c06a99dafff21b54aef5712877f47251f8100a7`).
The extracted CrewAI inventory JSON is 24,266 bytes with SHA-256
`f8960f5ae53f0765c53d7146c7489259c1b4935dbc275e48e2fd3b453f477098`.

- No `pymupdf`, `pymupdf4llm`, or `pymupdf-layout` packages are present.
- The CrewAI host pins `crewai==1.15.56` and `python-dotenv==1.2.5` only. It
  no longer installs `mcp==1.30.0` or `crewai-tools[mcp]`; CrewAI's native
  `Agent.mcps` transport supplies the host-side MCP client. The published
  Synapse server gets its `mcp` extra in the isolated `uvx` subprocess.
- The scanner reports `UNKNOWN` for four distributions:
  `crewai==1.15.56`, `crewai-cli==1.15.56`, `crewai-core==1.15.56`, and
  `cel-python==0.5.0`.
- Other raw license expressions worth retaining for downstream review include
  `certifi==2026.11.20`
  (`MPL-2.0; Mozilla Public License 2.0 (MPL 2.0)`),
  `tqdm==4.70.2` (`MPL-2.0 AND MIT`),
  `Pygments==2.21.1` (`BSD-2-Clause`), `cffi==2.1.1` (`MIT-0`), and
  `uv==0.14.0` (`MIT OR Apache-2.0`). The raw scanner output retains its
  exact metadata strings for all 64 packages; do not normalize or replace
  those values in this note.

## Source checks for scanner UNKNOWN entries

### CrewAI distributions

The three CrewAI distributions are pinned to 1.15.56 and originate from the
same upstream repository. The `1.15.56` tag's root `LICENSE` file contains
the MIT License:

- https://github.com/crewAIInc/crewAI/tree/1.15.56
- https://github.com/crewAIInc/crewAI/blob/1.15.56/LICENSE

The inventory is not silently rewritten: the raw scanner output still records
`UNKNOWN`. This source-level check is documented separately because the
published package metadata did not provide a license value that the scanner
could use.

### cel-python

The resolved environment contains `cel-python==0.5.0`. Its PyPI release
metadata does not report a license field:

- https://pypi.org/project/cel-python/0.5.0/

A version-specific third-party source scan for `cel-python==0.5.0`
reports **Apache-2.0 detected from the LICENSE file in the package source**:

- https://licensie.com/python/packages/cel-python/0.5.0/

This is materially stronger than inferring the license from the current
upstream branch: the scan is for the exact published version. However, PyPI
still does not report a license field for 0.5.0, and PyPI reports that the
release files were uploaded without provenance. The current upstream
repository also declares Apache-2.0 and includes the license file:

- https://github.com/cloud-custodian/cel-python/blob/main/pyproject.toml
- https://github.com/cloud-custodian/cel-python/blob/main/LICENSE

Accordingly, keep the raw inventory's `UNKNOWN` value unchanged. Record the
version-specific source scan as supporting evidence, not as a replacement for
the scanner metadata or a legal clearance. A reviewer can independently
confirm the LICENSE file in the 0.5.0 source archive before treating the
finding as closed.

## Reproduction and maintenance

The workflow resolves the host environment from
`examples/crewai_mcp/pyproject.toml`, then runs `uv sync --locked`,
the offline configuration suite, and the live local MCP bridge smoke test.
The lock artifact from the CrewAI job is checked against the PR branch's
manifest and committed by the dedicated same-repository PR job.

The committed `examples/crewai_mcp/uv.lock` has Git blob SHA
`386aa86fc363172ae77a5ec9c4f94442965fc21d`, SHA-256
`0a93e697743d671ab8f599096ec2a9fe9c8f1dbe8dcba943481d87e208c153e7`,
and size 194,875 bytes. It contains 69 lock package records; the root project
depends only on CrewAI and python-dotenv. No standalone `mcp` package is
present in the host lock. CI's `uv lock --check` verification passed before
the lock was committed. The README now standardizes on `uv sync --locked`
and `uv run --locked` commands.

Re-run the inventory whenever the example dependency manifest or lock changes.
Do not infer license compatibility solely from a dependency name or an
automated scanner result.
