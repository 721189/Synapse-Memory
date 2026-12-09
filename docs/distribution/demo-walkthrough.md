# Reproducible demo walkthrough (2–3 minutes)

## What this demonstrates

This local example shows one execution-guard behavior: a configured run policy permits two attempts of a synthetic read-only tool that always times out, then blocks the third equivalent call before the tool executes.

It uses no database, API key, model provider, network access, or external service. It is deterministic and intended as a short product demonstration, not a production benchmark.

## Prerequisites

- Python 3.10 or newer
- Git
- A terminal

## Run it

Clone the repository and install the published SDK version used by this example:

```bash
git clone --depth 1 https://github.com/721189/Synapse-Memory.git
cd Synapse-Memory
python -m pip install "synapse-memory-engine==1.5.2"
python examples/agent_reliability_demo.py
```

On Windows, use the same commands in PowerShell or Command Prompt. A virtual environment is recommended.

## 2–3 minute narration

**0:00–0:30 — State the problem**

“An agent can waste time and resources repeating an equivalent tool call after the upstream service keeps failing. Retry logic alone does not necessarily enforce a run-level boundary.”

**0:30–1:00 — Show the policy**

“The demo configures a run policy with limits on total steps, tool calls, and consecutive equivalent failures. The tool is deliberately synthetic: it always raises a simulated timeout.”

**1:00–1:45 — Run the example**

“Watch the first two calls execute and fail. When the same call is attempted again, Synapse blocks it before invoking the function.”

**1:45–2:30 — Inspect the result**

“Check the JSON summary: two actual tool executions, one `tool_call.blocked` event, the reason `repeated_tool_call_failures`, and a run status of `limit_exceeded`. The script asserts these conditions and prints PASS.”

## Expected evidence

The exact JSON formatting may vary, but the final output should include:

- `"tool_executions": 2`
- `"blocked_event": "tool_call.blocked"`
- `"block_reason": "repeated_tool_call_failures"`
- `"run_status": "limit_exceeded"`
- `PASS: the third equivalent call was blocked before tool execution.`

## Honest demo boundary

This example demonstrates the local admission guard only. It does not connect to a real agent, customer API, model, database, or production workload. Do not describe it as proof of reduced production costs, improved task success, or independently validated reliability.

For memory ingestion and retrieval, use the [SDK quickstart](../quickstart.md). For MCP integration, use the [MCP guide](../mcp-server.md).
