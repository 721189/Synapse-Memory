# Prospect evaluation: 15–20 minute local run

This is a short, no-customer-data evaluation of Synapse Memory's deterministic safeguards. It is intended to help an engineering team decide whether a deeper integration test is worth its time.

It is **not** a production benchmark, an agent-framework comparison, a security certification, or evidence that Synapse improves a team's real task-success rate.

## What you will evaluate

The local report exercises ten deterministic scenarios:

- Repeated equivalent tool failures are blocked before another execution.
- An explicitly retry-safe transient read can recover.
- An ambiguous non-idempotent write is not automatically replayed.
- Protected task context remains present across 40 API retrieval turns.
- Corrected evidence supersedes outdated evidence.
- Untrusted memory cannot grant itself elevated trust.
- Tenant-scoped memory and run-trace reads are checked.
- Step, tool-call, cooperative-deadline, and token-budget limits are enforced.
- A tool's success response can be rejected when its supplied postcondition fails.
- Cancellation leaves a clear terminal run state.

The fixtures use synthetic data and local SQLite/API test plumbing. They do not call an LLM, customer API, or external service.

## Run it

Prerequisites: Git, Python 3.10+, and a terminal.

```bash
git clone --depth 1 https://github.com/721189/Synapse-Memory.git
cd Synapse-Memory
python -m venv .venv
```

Activate the virtual environment:

```bash
# macOS / Linux
source .venv/bin/activate

# Windows PowerShell
.venv\Scripts\Activate.ps1
```

Install the SDK and its test dependencies:

```bash
python -m pip install --upgrade pip
python -m pip install -e "sdk/python[dev]"
```

Generate the evaluation report:

```python
import json
import os
from pathlib import Path

# Isolate this process before importing the API module. The evaluation must
# never connect to a database or Redis instance configured in the caller's shell.
for key in ("DATABASE_URL", "POSTGRES_URL", "REDIS_URL"):
    os.environ.pop(key, None)
os.environ["SYNAPSE_STORAGE_BACKEND"] = "sqlite"
os.environ["SYNAPSE_SQLITE_DB_PATH"] = ":memory:"

from synapse_memory.fault_injection_report import build_fault_injection_report

report = build_fault_injection_report()
output = Path("artifacts/agent-reliability-evaluation.json")
output.parent.mkdir(parents=True, exist_ok=True)
output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\\n", encoding="utf-8")

print(json.dumps(report["summary"], indent=2))
print(f"Report: {output}")
if not report["summary"]["all_passed"]:
    raise SystemExit(1)
```

Run the same snippet from macOS, Linux, or Windows PowerShell; it uses the editable SDK installation and does not rely on shell-specific environment-variable syntax. The API fixture uses in-memory SQLite, and the process removes inherited database/Redis connection settings before importing the API module. These changes affect only this Python process.

A successful run exits with code 0 and reports ten passed scenarios. A non-zero exit means at least one scenario failed; inspect `diagnostics.failed_scenarios` in the JSON report.

## Suggested 15–20 minute review

| Time | Activity | What to check |
|---|---|---|
| 0–5 min | Clone and install | Python version, install friction, dependency conflicts |
| 5–8 min | Run the report | Exit code, passed/failed count, reproducibility |
| 8–13 min | Inspect three scenarios | Repeated failure, safe retry, ambiguous write |
| 13–17 min | Check fit | Does one scenario resemble a failure mode in your agent? |
| 17–20 min | Decide next step | Stop, request a focused integration test, or schedule a technical discussion |

Start with the three execution scenarios because they are easiest to map to an existing tool-using agent. Do not infer that the other scenarios apply to your architecture without testing them.

## Interpreting the current CI evidence

The report produced by CI for commit `4d8e37b2a34d6720a07980c55ce5f43215d14b3e` recorded:

- 10/10 synthetic scenarios passed.
- The repeated-failure fixture executed the tool twice and blocked the third equivalent attempt.
- The explicit safe-retry control succeeded; the reported false-positive stop rate for the small labeled fixture set was 0%.
- The protected goal remained present across 40 API retrieval turns, with zero measured token-budget overshoot.
- Tenant-scoped memory and trace reads were denied in the SQLite fixture.
- 242 metadata events were emitted and persisted in that CI run.

These are results from one synthetic CI fixture run, not a guarantee about another team's workload. The report's baseline reference counts are illustrative unguarded-behavior references, not a paired performance benchmark against a named framework or production agent. Timing is runner-specific and must not be used as an application SLO.

CI run and artifact: https://github.com/721189/Synapse-Memory/actions/runs/48966273427

## What this does not establish

- No real agent-framework integration was exercised by this synthetic report.
- No customer workload, real-world task-success rate, or cost reduction was measured.
- The SQLite tenant fixture does not replace PostgreSQL row-level-security validation with the production runtime role.
- No independent security review or production deployment review is implied.
- The report does not prove that Synapse should replace native framework persistence or an observability product.

Review the [full fault-injection methodology](../agent-reliability-fault-injection.md), [technical evaluation guide](technical-evaluation-guide.md), and [security policy](../../SECURITY.md) before using real data.

## Evaluation feedback template

Share only non-sensitive findings. Do not send prompts, memory contents, customer identifiers, credentials, or raw traces.

```text
Agent framework/runtime:
Language and deployment model:
Scenario most relevant to our workload:
Current approach:
Observed fit or mismatch:
Integration blocker:
What evidence would justify a deeper evaluation:
Decision: stop / investigate / focused integration test
```

A positive local run is a reason to investigate fit—not a production endorsement. The next meaningful test is a small, isolated integration against one representative workflow, with the team's own acceptance criteria.
