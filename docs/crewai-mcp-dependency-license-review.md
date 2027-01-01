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
option to inspect only the CrewAI example environment. The corrected inventory
from the successful January 1, 2027 run contains **75 packages** in
`crewai-example-third-party-licenses.json` (workflow run [#3326](https://github.com/721189/Synapse-Memory/actions/runs/53194489426)).
This is the corrected count; the earlier 75-entry inventory was generated with
the scanner installed in the same environment and must not be treated as the
corrected result.

- No `pymupdf`, `pymupdf4llm`, or `pymupdf-layout` packages are present.
- The earlier `crewai-tools[mcp]` dependency was removed because it brought
  in an unrelated PDF-processing dependency tree.
- The scanner reports `UNKNOWN` for four distributions:
  `crewai==1.15.56`, `crewai-cli==1.15.56`, `crewai-core==1.15.56`, and
  `cel-python==0.5.0`.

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

The upstream repository currently declares Apache-2.0 in its project metadata
and includes an Apache-2.0 LICENSE file:

- https://github.com/cloud-custodian/cel-python/blob/main/pyproject.toml
- https://github.com/cloud-custodian/cel-python/blob/main/LICENSE

The current upstream metadata inspected identifies a later project version
than the installed 0.5.0 release. Therefore this note does **not** replace the
0.5.0 scanner result with an assumed license. Exact release-level confirmation
remains outstanding; `cel-python==0.5.0` remains `UNKNOWN` in the inventory.

## Reproduction and maintenance

The workflow resolves the example dependencies from
`examples/crewai_mcp/pyproject.toml`, generates a uv lock for the validation
run, and uploads it as the `crewai-example-uv-lock` artifact from workflow run
[#3326](https://github.com/721189/Synapse-Memory/actions/runs/53194489426).
That artifact was generated from PR head `196dc3ca06d8167a92af6aded34b3c847c80a213`.
The repository does not currently check in `examples/crewai_mcp/uv.lock`; the
artifact must still be committed to make local dependency resolution identical
by default.

Re-run the inventory whenever the example dependency manifest or lock changes.
Do not infer license compatibility solely from a dependency name or an
automated scanner result.
