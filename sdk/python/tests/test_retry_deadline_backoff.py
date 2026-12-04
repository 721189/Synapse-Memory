"""Retry backoff must never outlive the cooperative run deadline."""

import threading
import time
from unittest.mock import patch

import pytest

from synapse_memory.runtime import (
    RunCancelled,
    RunDeadlineExceeded,
    RunEventType,
    RunPolicy,
    RunStatus,
    SynapseRun,
)


def test_safe_retry_backoff_is_capped_to_remaining_run_deadline():
    clock = [100.0]

    def transient_failure(**_kwargs):
        raise ConnectionError("temporary unavailable")

    def wait_until_timeout(_event, timeout=None):
        assert timeout == pytest.approx(0.9)
        clock[0] = 101.1
        return False

    run = SynapseRun(
        run_id="retry-deadline-backoff",
        policy=RunPolicy(timeout_seconds=1.0, max_retry_attempts=2),
    )
    with (
        patch("synapse_memory.runtime.time.monotonic", side_effect=lambda: clock[0]),
        patch("synapse_memory.runtime.threading.Event.wait", autospec=True, side_effect=wait_until_timeout) as wait,
        pytest.raises(RunDeadlineExceeded),
    ):
        with run:
            clock[0] = 100.1
            run.call_tool_with_retry(
                "read_status",
                {"resource_id": "res-42"},
                transient_failure,
                retry_safe=True,
                retry_on=(ConnectionError,),
                retry_delay_seconds=300.0,
            )

    wait.assert_called_once()
    assert run.status is RunStatus.TIMED_OUT
    assert run.tool_calls == 1


def test_safe_retry_backoff_is_interrupted_by_cooperative_cancellation():
    run = SynapseRun(policy=RunPolicy(max_retry_attempts=2))
    errors = []

    def transient_failure(**_kwargs):
        raise ConnectionError("temporary unavailable")

    def execute_retry():
        try:
            with run:
                run.call_tool_with_retry(
                    "read_status",
                    {"resource_id": "res-43"},
                    transient_failure,
                    retry_safe=True,
                    retry_on=(ConnectionError,),
                    retry_delay_seconds=30.0,
                )
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=execute_retry)
    worker.start()

    # Wait until Event.wait() has registered a real waiter on the cancellation
    # event. Merely observing entry into Event.wait() leaves a race where cancel()
    # can happen before the worker is actually blocked.
    condition = run._cancel_requested._cond
    deadline = time.monotonic() + 3
    parked = False
    while time.monotonic() < deadline:
        with condition:
            if condition._waiters:
                parked = True
                break
        time.sleep(0.001)

    assert parked, "retry worker never parked on the cancellation event"
    assert run.cancel() is True
    worker.join(timeout=3)

    assert not worker.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], RunCancelled)
    assert run.status is RunStatus.ABORTED
    assert run.tool_calls == 1
    assert sum(
        event.event_type is RunEventType.TOOL_CALL_STARTED
        for event in run.events
    ) == 1
    assert any(
        event.event_type is RunEventType.RUN_CANCELLED
        for event in run.events
    )
