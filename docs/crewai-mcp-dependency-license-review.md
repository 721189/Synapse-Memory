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
included in the package count. This was identified during review. The workflow
now installs the scanner in a separate environment and uses its `--python`
option to inspect only the CrewAI example environment. The final inventory
from workflow run [#1042](https://github.com/721189/Synapse-Memory/actions/runs/53208193377)
on the final PR head contains **75 packages** in
`crewai-example-third-party-licenses.json`. The run completed successfully
and uploaded artifact `third-party-license-inventory` (artifact ID
`18428303054`, SHA-256
`df02bafcb4cc7a981c58ff52c510da64f40b498fb015585366509fde1eaab870`).
The earlier corrected run #3326 had the same package count; the initial
shared-scanner inventory is superseded and must not be treated as the final
result.

- No `pymupdf`, `pymupdf4llm`, or `pymupdf-layout` packages are present.
- The earlier `crewai-tools[mcp]` dependency was removed because it brought
  in an unrelated PDF-processing dependency tree.
- The scanner reports `UNKNOWN` for four distributions:
  `crewai==1.15.56`, `crewai-cli==1.15.56`, `crewai-core==1.15.56`, and
  `cel-python==0.5.0`.
- Other reported license expressions worth retaining for downstream review
  include `certifi==2026.11.20` (`MPL-2.0`),
  `tqdm==4.70.2` (`MPL-2.0 AND MIT`),
  `Pygments==2.21.1` (`BSD-2-Clause`), and `cffi==2.1.1`
  (`MIT-0`). The raw scanner output retains the full metadata strings for
  all packages; do not normalize or replace those values in this note.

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

The workflow resolves the example dependencies from
`examples/crewai_mcp/pyproject.toml`, generates a uv lock for the validation
run, and uploads it as the `crewai-example-uv-lock` artifact from workflow run
[#3326](https://github.com/721189/Synapse-Memory/actions/runs/53194489426).
That artifact was generated from PR head `196dc3ca06d8167a92af6aded34b3c847c80a213`.
The artifact was recovered, validated against the current
`examples/crewai_mcp/pyproject.toml`, and committed as
`examples/crewai_mcp/uv.lock`. The manifest blob SHA was identical at the
artifact source commit and the PR head before the lockfile commit. The committed
lockfile's Git blob SHA is `7cf03e20a5a5ce8f33236744d543494a4f48b03f`, matching
the recovered artifact byte-for-byte (239,481 bytes). Local `uv lock --check`
and `uv sync --locked --dry-run` both pass and resolve 81 lock entries / 75
installable packages. The example README now uses `uv sync --locked` and
locked `uv run` commands.

Re-run the inventory whenever the example dependency manifest or lock changes.
Do not infer license compatibility solely from a dependency name or an
automated scanner result.
