"""Small, offline evaluation of SynapseRun guard behavior.

All tools and failures are synthetic. This script compares one unguarded retry
loop with the opt-in guard and exercises retry safety, postcondition checks,
and metadata-only trace output. It does not measure production reliability.
"""
from __future__ import annotations

import json

from synapse_memory.runtime import (
    PostconditionFailed,
    RepeatedToolCallError,
    RunEventType,
    RunPolicy,
    RunStatus,
    SynapseRun,
)


def event_types(run: SynapseRun) -> list[str]:
    return [event.event_type.value for event in run.events]


# Case 1: same synthetic transient failure, with and without a run guard.
baseline_attempts = 0


def baseline_flaky_tool() -> None:
    global baseline_attempts
    baseline_attempts += 1
    raise TimeoutError("synthetic upstream timeout")


for _ in range(3):
    try:
        baseline_flaky_tool()
    except TimeoutError:
        pass

guarded_attempts = 0


def guarded_flaky_tool() -> None:
    global guarded_attempts
    guarded_attempts += 1
    raise TimeoutError("synthetic upstream timeout")


guard = SynapseRun(
    run_id="independent-eval-repeat-failure",
    policy=RunPolicy(max_repeated_failures=2, max_steps=5, max_tool_calls=5),
)
with guard:
    for _ in range(3):
        try:
            guard.call_tool("read_status", {"record_id": "fixture-1"}, guarded_flaky_tool)
        except RepeatedToolCallError:
            break
        except TimeoutError:
            continue

assert baseline_attempts == 3
assert guarded_attempts == 2
assert guard.status is RunStatus.LIMIT_EXCEEDED
assert any(
    event.event_type is RunEventType.TOOL_CALL_BLOCKED
    for event in guard.events
)

# Case 2: a write with an ambiguous timeout must not be automatically replayed.
write_effects: list[str] = []


def ambiguous_write() -> None:
    write_effects.append("write-attempted")
    raise TimeoutError("synthetic response lost after request")


unsafe_retry = SynapseRun(run_id="independent-eval-unsafe-retry")
with unsafe_retry:
    try:
        unsafe_retry.call_tool_with_retry(
            "create_record",
            {"record_id": "fixture-write-1"},
            ambiguous_write,
            retry_safe=False,
        )
    except TimeoutError:
        pass

assert len(write_effects) == 1
assert any(
    event.event_type is RunEventType.TOOL_CALL_RETRY_BLOCKED
    and event.reason == "retry_not_safe"
    for event in unsafe_retry.events
)

# Case 3: an explicitly replay-safe read can retry a transient error.
read_attempts = 0


def transient_read() -> dict[str, str]:
    global read_attempts
    read_attempts += 1
    if read_attempts == 1:
        raise ConnectionError("synthetic connection reset")
    return {"state": "ready"}


safe_retry = SynapseRun(
    run_id="independent-eval-safe-retry",
    policy=RunPolicy(max_retry_attempts=2, max_tool_calls=3, max_steps=3),
)
with safe_retry:
    read_result = safe_retry.call_tool_with_retry(
        "read_status",
        {"record_id": "fixture-read-1"},
        transient_read,
        retry_safe=True,
        retry_on=(ConnectionError,),
        max_attempts=2,
    )

assert read_attempts == 2
assert read_result == {"state": "ready"}
assert safe_retry.status is RunStatus.SUCCEEDED
assert any(
    event.event_type is RunEventType.TOOL_CALL_RETRYING
    for event in safe_retry.events
)

# Case 4: tool acceptance is not treated as completion without a postcondition.
verification = SynapseRun(run_id="independent-eval-postcondition")
with verification:
    try:
        verification.call_tool_verified(
            "publish_record",
            {"record_id": "fixture-publish-1"},
            lambda **_kwargs: {"accepted": True, "persisted": False},
            postcondition=lambda result: result.get("persisted") is True,
        )
    except PostconditionFailed:
        pass

assert verification.status is RunStatus.FAILED
assert any(
    event.event_type is RunEventType.TOOL_CALL_VERIFICATION_FAILED
    for event in verification.events
)

# Case 5: trace serialization must not contain raw arguments or exception text.
secret = "fixture-sensitive-value"
privacy = SynapseRun(run_id="independent-eval-trace-privacy")
with privacy:
    try:
        privacy.call_tool(
            "private_lookup",
            {"customer_reference": secret},
            lambda **_kwargs: (_ for _ in ()).throw(
                RuntimeError("synthetic failure containing " + secret)
            ),
        )
    except RuntimeError:
        pass

serialized_trace = json.dumps([event.to_dict() for event in privacy.events])
assert secret not in serialized_trace

report = {
    "evaluation_type": "offline_synthetic_behavior_check",
    "cases": {
        "unguarded_vs_guarded_repeated_failure": {
            "unguarded_tool_executions": baseline_attempts,
            "guarded_tool_executions": guarded_attempts,
            "guard_status": guard.status.value,
            "blocked_event_present": any(
                event.event_type is RunEventType.TOOL_CALL_BLOCKED
                for event in guard.events
            ),
        },
        "ambiguous_write_retry": {
            "tool_executions": len(write_effects),
            "retry_blocked_event_present": any(
                event.event_type is RunEventType.TOOL_CALL_RETRY_BLOCKED
                for event in unsafe_retry.events
            ),
        },
        "explicitly_safe_transient_retry": {
            "tool_executions": read_attempts,
            "result": read_result,
            "run_status": safe_retry.status.value,
        },
        "independent_postcondition": {
            "run_status": verification.status.value,
            "verification_failed_event_present": any(
                event.event_type is RunEventType.TOOL_CALL_VERIFICATION_FAILED
                for event in verification.events
            ),
        },
        "trace_privacy": {
            "raw_fixture_secret_absent": secret not in serialized_trace,
        },
    },
    "limitations": [
        "Synthetic local functions only; no model, framework, database, or network.",
        "The unguarded comparison is a small control case, not a general benchmark.",
        "Results do not establish customer value, production reliability, or performance.",
    ],
}
print(json.dumps(report, indent=2, sort_keys=True))
print("PASS: all five synthetic evaluation cases satisfied their assertions.")
