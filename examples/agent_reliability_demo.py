"""Reproducible local demo: block an equivalent tool call after repeated failures.

No database, API key, model provider, network access, or external service is
required. The tool is deliberately synthetic; this demonstrates the guard's
local admission behavior, not real-world task reliability.
"""

from __future__ import annotations

import json

from synapse_memory.runtime import (
    RepeatedToolCallError,
    RunPolicy,
    SynapseRun,
)

attempts = 0


def flaky_customer_lookup(*, customer_id: str) -> str:
    """Stand-in for a read-only API call that repeatedly times out."""
    global attempts
    attempts += 1
    raise TimeoutError(f"simulated timeout for {customer_id}")


run = SynapseRun(
    run_id="synapse-distribution-demo",
    policy=RunPolicy(
        max_steps=5,
        max_tool_calls=5,
        max_repeated_failures=2,
    ),
)

with run:
    for attempt_number in range(1, 4):
        try:
            run.call_tool(
                "customer_lookup",
                {"customer_id": "demo-customer-001"},
                flaky_customer_lookup,
            )
        except RepeatedToolCallError:
            print(
                f"[{attempt_number}/3] BLOCKED: equivalent call reached "
                "the configured consecutive-failure limit."
            )
            break
        except TimeoutError:
            print(f"[{attempt_number}/3] FAILED: simulated upstream timeout.")

blocked_events = [
    event for event in run.events
    if event.event_type.value == "tool_call.blocked"
]
assert attempts == 2, f"Expected exactly two tool executions, got {attempts}."
assert len(blocked_events) == 1, "Expected exactly one blocked-call event."
assert blocked_events[0].reason == "repeated_tool_call_failures"
assert run.status.value == "limit_exceeded"

print(
    json.dumps(
        {
            "run_id": run.run_id,
            "run_status": run.status.value,
            "tool_executions": attempts,
            "blocked_event": blocked_events[0].event_type.value,
            "block_reason": blocked_events[0].reason,
            "events": [
                {
                    "type": event.event_type.value,
                    "tool": event.tool_name,
                    "reason": event.reason,
                    "error_type": event.error_type,
                }
                for event in run.events
            ],
        },
        indent=2,
    )
)
print("PASS: the third equivalent call was blocked before tool execution.")
