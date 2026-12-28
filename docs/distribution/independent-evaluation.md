# Independent technical evaluation (15–20 minutes)

This is a small, reproducible first-pass evaluation for a developer who does not
already use Synapse Memory. It requires no audience, account, API key, model
provider, database, or external service. It runs synthetic local functions
against the published SDK.

It is designed to let an external developer inspect specific behaviors and
decide whether a deeper evaluation is worthwhile. It is **not** an independent
security audit, production benchmark, customer validation, or proof that Synapse
improves agent task success.

## Prerequisites

- Python 3.10 or newer
- Git
- A terminal

## Run from a clean environment

```bash
git clone --depth 1 https://github.com/721189/Synapse-Memory.git
cd Synapse-Memory
python -m venv .venv
```

Activate the environment:

```bash
# macOS / Linux
source .venv/bin/activate

# Windows PowerShell
.venv\Scripts\Activate.ps1
```

Install the exact published SDK version and run the evaluator:

```bash
python -m pip install --upgrade pip
python -m pip install "synapse-memory-engine==1.5.2"
python examples/independent_agent_reliability_eval.py
```

Expected final line:

```text
PASS: all five synthetic evaluation cases satisfied their assertions.
```

The script prints a JSON report with the observed counts, statuses, and event
checks. Preserve the complete output when reporting a result; do not report only
the most favorable case.

## What the five cases test

1. **Repeated failure boundary:** compares a three-attempt unguarded synthetic
   loop with the same repeated failure routed through `SynapseRun`. The guard
   should admit two executions and block the third equivalent call.
2. **Ambiguous write retry:** a synthetic write raises a timeout. With
   `retry_safe=False`, the SDK should not replay it automatically.
3. **Explicitly safe retry:** a synthetic read fails once with a connection
   error and succeeds on the second attempt when the caller explicitly opts in
   to replay safety.
4. **Independent postcondition:** a tool returns `accepted=True` but
   `persisted=False`; the run should record verification failure rather than
   treating tool acceptance as task completion.
5. **Trace privacy:** a fixture secret is placed in tool arguments and an
   exception message; serialized run events should not contain it.

## Independent reviewer checklist

A reviewer should not merely trust the `PASS` line. Inspect the source and
answer these questions:

- Does the control case use the same synthetic failure as the guarded case?
- Is the third equivalent call rejected before the function executes?
- Does the unsafe-write case execute exactly once?
- Is safe retry opt-in rather than inferred by the library?
- Does the postcondition fail when the external-state predicate is false?
- Are raw fixture arguments and exception messages absent from serialized events?
- Are the limitations in the report consistent with what the script actually tests?

A reviewer can also change the fixture inputs, add a new failure case, or run
the existing SDK tests:

```bash
python -m pip install -e sdk/python
python -m pip install pytest
python -m pytest sdk/python/tests/test_runtime.py -q
```

## Report results

Please report:

- OS and Python version.
- SDK version and repository commit.
- Whether the script completed.
- Any failed assertion or setup issue.
- One behavior that was useful, one limitation, and whether a real workload
  would justify a deeper test.

Do not include customer data, credentials, API keys, raw prompts, or private
agent traces in a public issue. Use the repository's private security-reporting
process for vulnerabilities.

## Evidence boundary

This script is a synthetic functional check of the opt-in synchronous run
guard. It does not test arbitrary framework calls, interrupt a running
synchronous tool, prove idempotency, validate memory retrieval quality, measure
production latency, or establish that a customer's workflow is safer. The
caller remains responsible for correctly declaring an operation replay-safe
and for supplying a meaningful postcondition.

A successful run means only that these five local assertions passed on that
environment. Customer value requires a separate evaluation on a representative,
authorized workload with agreed success criteria.
