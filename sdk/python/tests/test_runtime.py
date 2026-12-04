"""Regression tests for the opt-in agent run guard."""
from datetime import timezone
import threading

import pytest

from synapse_memory.runtime import (
    MemoryEvidence,
    RepeatedToolCallError,
    PostconditionFailed,
    RunDeadlineExceeded,
    RunCancelled,
    RunPolicy,
    RunStateError,
    RunStatus,
    RunStepLimitExceeded,
    RunToolCallLimitExceeded,
    RunEventType,
    SynapseRun,
)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_steps": 0},
        {"max_steps": True},
        {"max_tool_calls": 0},
        {"max_repeated_failures": -1},
        {"max_retry_attempts": 0},
        {"timeout_seconds": 0},
        {"timeout_seconds": float("inf")},
        {"timeout_seconds": float("nan")},
        {"timeout_seconds": True},
    ],
)
def test_policy_rejects_invalid_limits(kwargs):
    with pytest.raises(ValueError):
        RunPolicy(**kwargs)


def test_run_records_metadata_and_returns_tool_result():
    with SynapseRun(run_id="test-run", policy=RunPolicy(max_steps=3, max_tool_calls=2)) as run:
        result = run.call_tool("sum", {"left": 2, "right": 3}, lambda left, right: left + right)

    assert result == 5
    assert run.status is RunStatus.SUCCEEDED
    assert run.steps == 1
    assert run.tool_calls == 1
    assert [event.event_type for event in run.events] == [
        RunEventType.RUN_STARTED,
        RunEventType.STEP_STARTED,
        RunEventType.TOOL_CALL_STARTED,
        RunEventType.TOOL_CALL_SUCCEEDED,
        RunEventType.RUN_FINISHED,
    ]
    assert all(event.run_id == "test-run" for event in run.events)
    assert all(event.timestamp.tzinfo == timezone.utc for event in run.events)
    assert run.events[-1].reason == "succeeded"


def test_events_do_not_contain_raw_tool_arguments_or_error_message():
    secret = "customer-secret-8472"

    def failing_tool(**kwargs):
        raise RuntimeError(f"request contained {secret}")

    with SynapseRun() as run:
        with pytest.raises(RuntimeError, match="customer-secret-8472"):
            run.call_tool("lookup", {"customer": secret}, failing_tool)

    serialized = repr(run.events)
    assert secret not in serialized
    failed = next(event for event in run.events if event.event_type is RunEventType.TOOL_CALL_FAILED)
    assert failed.error_type == "RuntimeError"
    assert failed.tool_fingerprint
    # A handled tool exception does not fail the overall run; its event remains visible.
    assert run.status is RunStatus.SUCCEEDED


def test_uncaught_exception_marks_run_failed():
    run = SynapseRun()
    with pytest.raises(RuntimeError, match="run failed"):
        with run:
            raise RuntimeError("run failed")
    assert run.status is RunStatus.FAILED


def test_repeated_equivalent_failed_calls_are_blocked_before_execution():
    attempts = 0

    def failing_tool(**kwargs):
        nonlocal attempts
        attempts += 1
        raise ValueError("transient failure")

    with SynapseRun(policy=RunPolicy(max_repeated_failures=2)) as run:
        for _ in range(2):
            with pytest.raises(ValueError):
                run.call_tool("write", {"id": 7, "value": "x"}, failing_tool)
        with pytest.raises(RepeatedToolCallError):
            run.call_tool("write", {"value": "x", "id": 7}, failing_tool)

    assert attempts == 2
    assert run.status is RunStatus.LIMIT_EXCEEDED
    assert any(event.reason == "repeated_tool_call_failures" for event in run.events)


def test_different_arguments_have_distinct_fingerprints():
    calls = []

    with SynapseRun() as run:
        run.call_tool("lookup", {"id": 1}, lambda **kwargs: calls.append(kwargs))
        run.call_tool("lookup", {"id": 2}, lambda **kwargs: calls.append(kwargs))

    fingerprints = [
        event.tool_fingerprint
        for event in run.events
        if event.event_type is RunEventType.TOOL_CALL_STARTED
    ]
    assert len(fingerprints) == 2
    assert fingerprints[0] != fingerprints[1]
    assert calls == [{"id": 1}, {"id": 2}]


def test_success_resets_consecutive_failure_count():
    calls = 0

    def flaky_tool(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1 or calls == 3:
            raise ValueError("failed")
        return "ok"

    with SynapseRun(policy=RunPolicy(max_repeated_failures=2)) as run:
        with pytest.raises(ValueError):
            run.call_tool("flaky", {"id": 1}, flaky_tool)
        assert run.call_tool("flaky", {"id": 1}, flaky_tool) == "ok"
        with pytest.raises(ValueError):
            run.call_tool("flaky", {"id": 1}, flaky_tool)

    assert run.status is RunStatus.SUCCEEDED
    assert calls == 3


def test_step_limit_rejects_work_before_tool_execution():
    executed = False

    with SynapseRun(policy=RunPolicy(max_steps=1)) as run:
        run.record_step()

        def tool(**kwargs):
            nonlocal executed
            executed = True

        with pytest.raises(RunStepLimitExceeded):
            run.call_tool("never", {}, tool)

    assert not executed
    assert run.status is RunStatus.LIMIT_EXCEEDED


def test_tool_call_limit_rejects_work_before_second_tool_execution():
    executed = []

    with SynapseRun(policy=RunPolicy(max_tool_calls=1)) as run:
        run.call_tool("first", {}, lambda: executed.append("first"))
        with pytest.raises(RunToolCallLimitExceeded):
            run.call_tool("second", {}, lambda: executed.append("second"))

    assert executed == ["first"]
    assert run.status is RunStatus.LIMIT_EXCEEDED


def test_deadline_is_checked_before_starting_more_work(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("synapse_memory.runtime.time.monotonic", lambda: clock[0])

    run = SynapseRun(policy=RunPolicy(timeout_seconds=1))
    with run:
        clock[0] = 102.0
        with pytest.raises(RunDeadlineExceeded):
            run.record_step()

    assert run.status is RunStatus.TIMED_OUT
    assert any(event.reason == "timeout" for event in run.events)


def test_guard_requires_active_run_and_can_only_be_entered_once():
    run = SynapseRun()
    with pytest.raises(RunStateError):
        run.record_step()

    with run:
        pass

    with pytest.raises(RunStateError):
        run.__enter__()


def test_non_json_arguments_are_rejected_before_tool_execution():
    executed = False

    with SynapseRun() as run:
        with pytest.raises(TypeError):
            run.call_tool("bad", {"value": object()}, lambda **kwargs: executed)

    assert not executed
    assert run.status is RunStatus.SUCCEEDED


@pytest.mark.parametrize("container_type", ["list", "mapping"])
def test_circular_json_arguments_are_rejected_before_tool_execution(container_type):
    if container_type == "list":
        circular = []
        circular.append(circular)
    else:
        circular = {}
        circular["self"] = circular

    executed = False

    def tool(**_kwargs):
        nonlocal executed
        executed = True

    with SynapseRun() as run:
        with pytest.raises(TypeError, match="circular reference"):
            run.call_tool("bad", {"value": circular}, tool)

    assert not executed
    assert run.status is RunStatus.SUCCEEDED


def test_shared_json_argument_subobjects_are_not_mistaken_for_cycles():
    shared = {"value": 1}

    with SynapseRun() as run:
        result = run.call_tool(
            "echo",
            {"left": shared, "right": shared},
            lambda left, right: (left, right),
        )

    assert result == ({"value": 1}, {"value": 1})
    assert run.status is RunStatus.SUCCEEDED


def test_non_finite_arguments_are_rejected_before_tool_execution():
    with SynapseRun() as run:
        with pytest.raises(ValueError, match="non-finite"):
            run.call_tool("bad", {"value": float("nan")}, lambda **kwargs: None)

    assert run.status is RunStatus.SUCCEEDED


def test_events_are_returned_as_immutable_snapshot():
    with SynapseRun() as run:
        snapshot = run.events
        run.record_step()

    assert snapshot == (snapshot[0],)
    assert isinstance(run.events, tuple)


def test_memory_retrieval_event_captures_only_allowlisted_evidence():
    secret_content = "THIS_CONTENT_MUST_NEVER_BE_SERIALIZED"
    secret_query = "THIS_QUERY_MUST_NEVER_BE_SERIALIZED"

    with SynapseRun(run_id="retrieval-run") as run:
        retrieval_id = run.record_memory_retrieval(
            [
                {
                    "id": "memory-1",
                    "rank": 1,
                    "relevance_score": 0.91,
                    "retrieval_score": 0.88,
                    "token_cost": 21,
                    "created_at": 1_760_000_000.0,
                    "supersedes": "memory-old",
                    "content": secret_content,
                    "query": secret_query,
                },
                {"id": "memory-2", "rank": 2, "relevance_score": 0.23, "token_cost": 15},
            ],
            packed_memory_ids=["memory-1"],
            retrieval_id="retrieval-1",
        )

    event = next(e for e in run.events if e.event_type is RunEventType.MEMORY_RETRIEVAL)
    payload = event.to_dict()
    assert retrieval_id == "retrieval-1"
    assert payload["schema_version"] == 1
    assert payload["retrieval_id"] == retrieval_id
    assert payload["memory_evidence"][0]["memory_id"] == "memory-1"
    assert payload["memory_evidence"][0]["packed"] is True
    assert payload["memory_evidence"][1]["packed"] is False
    assert payload["memory_evidence"][0]["score_components"]["relevance_score"] == 0.91
    assert secret_content not in repr(payload)
    assert secret_query not in repr(payload)


def test_recorded_memory_evidence_score_components_are_deeply_immutable():
    with SynapseRun() as run:
        run.record_memory_retrieval(
            [{"id": "memory-immutable", "relevance_score": 0.91}]
        )

    event = next(
        item for item in run.events
        if item.event_type is RunEventType.MEMORY_RETRIEVAL
    )
    score_components = event.memory_evidence[0].score_components

    with pytest.raises(TypeError):
        score_components["raw_prompt"] = "must not enter a persisted trace"  # type: ignore[index]

    payload = event.to_dict()
    payload["memory_evidence"][0]["score_components"]["tampered"] = 1.0
    assert "tampered" not in event.to_dict()["memory_evidence"][0]["score_components"]


def test_memory_evidence_defensively_copies_score_components():
    original_scores = {"relevance_score": 0.91}
    evidence = MemoryEvidence(
        memory_id="memory-copy",
        rank=1,
        score_components=original_scores,
    )

    original_scores["unapproved"] = 1.0

    assert dict(evidence.score_components) == {"relevance_score": 0.91}
    with pytest.raises(TypeError):
        evidence.score_components["unapproved"] = 1.0  # type: ignore[index]


def test_memory_evidence_rejects_mutable_and_non_finite_score_values():
    with pytest.raises(ValueError, match="finite numbers"):
        MemoryEvidence(
            memory_id="memory-invalid",
            rank=1,
            score_components={"nested": {"untrusted": "payload"}},  # type: ignore[dict-item]
        )

    with pytest.raises(ValueError, match="finite numbers"):
        MemoryEvidence(
            memory_id="memory-invalid",
            rank=1,
            score_components={"not_finite": float("nan")},
        )

    with pytest.raises(ValueError, match="finite numbers"):
        MemoryEvidence(
            memory_id="memory-invalid",
            rank=1,
            score_components={"boolean_is_not_a_score": True},
        )


def test_memory_evidence_rejects_non_string_score_component_names():
    with pytest.raises(TypeError, match="names must be strings"):
        MemoryEvidence(
            memory_id="memory-invalid",
            rank=1,
            score_components={1: 0.5},  # type: ignore[dict-item]
        )


def test_memory_retrieval_rejects_duplicate_memory_ids_and_invalid_scores():
    with SynapseRun() as run:
        with pytest.raises(ValueError, match="unique"):
            run.record_memory_retrieval([{"id": "same"}, {"id": "same"}])

    with SynapseRun() as run:
        with pytest.raises(ValueError, match="finite"):
            run.record_memory_retrieval([{"id": "memory-1", "relevance_score": float("nan")}])


def test_memory_retrieval_rejects_more_than_one_hundred_candidates():
    with SynapseRun() as run:
        with pytest.raises(ValueError, match="at most 100"):
            run.record_memory_retrieval([{"id": f"memory-{index}"} for index in range(101)])


def test_run_id_must_match_persistence_contract():
    with pytest.raises(ValueError, match="run_id"):
        SynapseRun(run_id="invalid run id")


def test_safe_transient_retry_requires_opt_in_and_respects_attempt_ceiling():
    attempts = 0

    def transient_then_success(**_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("upstream connection reset")
        return {"receipt": "committed"}

    with SynapseRun(policy=RunPolicy(max_tool_calls=3, max_retry_attempts=2)) as run:
        result = run.call_tool_with_retry(
            "read_status",
            {"operation_id": "op-001"},
            transient_then_success,
            retry_safe=True,
            retry_on=(ConnectionError,),
        )

    assert result == {"receipt": "committed"}
    assert attempts == 2
    assert run.tool_calls == 2
    assert run.status is RunStatus.SUCCEEDED
    assert any(event.event_type is RunEventType.TOOL_CALL_RETRYING for event in run.events)
    assert sum(
        event.event_type is RunEventType.TOOL_CALL_STARTED for event in run.events
    ) == 2


def test_ambiguous_non_idempotent_write_timeout_is_never_replayed():
    side_effects = []

    def write_then_lose_response(**_kwargs):
        side_effects.append("write may have committed")
        raise TimeoutError("response lost after request was accepted")

    with SynapseRun() as run:
        with pytest.raises(TimeoutError):
            run.call_tool_with_retry(
                "create_payment",
                {"payment_id": "pay-001"},
                write_then_lose_response,
                retry_safe=False,
            )

    assert len(side_effects) == 1
    assert run.tool_calls == 1
    assert any(
        event.event_type is RunEventType.TOOL_CALL_RETRY_BLOCKED
        and event.reason == "retry_not_safe"
        for event in run.events
    )
    assert not any(event.event_type is RunEventType.TOOL_CALL_RETRYING for event in run.events)


def test_retry_configuration_cannot_exceed_policy_or_bypass_idempotency():
    calls = []

    with SynapseRun(policy=RunPolicy(max_retry_attempts=2)) as run:
        with pytest.raises(ValueError, match="idempotent"):
            run.call_tool_with_retry(
                "write",
                {},
                lambda: calls.append("executed"),
                retry_safe=False,
                max_attempts=2,
            )
        with pytest.raises(ValueError, match="ceiling"):
            run.call_tool_with_retry(
                "read",
                {},
                lambda: calls.append("executed"),
                retry_safe=True,
                max_attempts=3,
            )

    assert calls == []


def test_safe_retry_cannot_bypass_repeated_failure_ceiling():
    attempts = 0

    def always_transient(**_kwargs):
        nonlocal attempts
        attempts += 1
        raise ConnectionError("fixture transient error")

    run = SynapseRun(
        policy=RunPolicy(
            max_repeated_failures=2,
            max_retry_attempts=4,
            max_tool_calls=5,
        )
    )
    with run:
        with pytest.raises(RepeatedToolCallError):
            run.call_tool_with_retry(
                "idempotent_read",
                {"key": "same"},
                always_transient,
                retry_safe=True,
                retry_on=(ConnectionError,),
                max_attempts=4,
            )

    assert attempts == 2
    assert run.status is RunStatus.LIMIT_EXCEEDED


def test_tool_success_is_not_task_success_until_postcondition_passes():
    with SynapseRun() as run:
        with pytest.raises(PostconditionFailed):
            run.call_tool_verified(
                "publish_release",
                {"release_id": "rel-001"},
                lambda **_kwargs: {"api_status": "accepted", "persisted": False},
                postcondition=lambda result: result["persisted"] is True,
            )

    assert run.status is RunStatus.FAILED
    event_types = [event.event_type for event in run.events]
    assert RunEventType.TOOL_CALL_SUCCEEDED in event_types
    assert RunEventType.TOOL_CALL_VERIFICATION_FAILED in event_types
    verification = next(
        event for event in run.events
        if event.event_type is RunEventType.TOOL_CALL_VERIFICATION_FAILED
    )
    assert verification.reason == "postcondition_failed"
    assert "rel-001" not in repr(run.events)
    assert "persisted" not in repr(run.events)


def test_independent_postcondition_success_is_recorded():
    with SynapseRun() as run:
        result = run.call_tool_verified(
            "write_document",
            {"document_id": "doc-001"},
            lambda **_kwargs: {"ok": True},
            postcondition=lambda response: response["ok"] is True,
        )

    assert result == {"ok": True}
    assert run.status is RunStatus.SUCCEEDED
    assert any(
        event.event_type is RunEventType.TOOL_CALL_VERIFICATION_PASSED
        and event.reason == "postcondition_passed"
        for event in run.events
    )


@pytest.mark.parametrize("cancellation", [KeyboardInterrupt, __import__("asyncio").CancelledError])
def test_interruption_and_async_cancellation_leave_aborted_terminal_state(cancellation):
    run = SynapseRun()
    with pytest.raises(cancellation):
        with run:
            raise cancellation("operator interruption")

    assert run.status is RunStatus.ABORTED
    finished = run.events[-1]
    assert finished.event_type is RunEventType.RUN_FINISHED
    assert finished.reason == "aborted"
    assert finished.error_type == cancellation.__name__
    assert "operator interruption" not in repr(run.events)



def test_run_cancelled_exception_is_a_public_run_guard_error():
    from synapse_memory.runtime import RunGuardError

    assert issubclass(RunCancelled, RuntimeError)
    assert issubclass(RunCancelled, RunGuardError)


def test_cancel_before_next_guarded_operation_aborts_without_running_tool():
    executed = False
    run = SynapseRun()

    with run:
        assert run.cancel() is True
        assert run.cancel() is False

        def tool(**_kwargs):
            nonlocal executed
            executed = True

        with pytest.raises(RunCancelled):
            run.call_tool("must_not_run", {}, tool)

    assert executed is False
    assert run.status is RunStatus.ABORTED
    assert any(event.event_type is RunEventType.RUN_CANCELLED for event in run.events)
    assert run.events[-1].reason == "aborted"


def test_cooperative_tool_checkpoint_observes_cancellation_without_retry():
    attempts = 0
    run = SynapseRun()

    def cooperative_tool(**_kwargs):
        nonlocal attempts
        attempts += 1
        assert run.cancel() is True
        run.checkpoint()

    with pytest.raises(RunCancelled):
        with run:
            run.call_tool_with_retry(
                "cooperative",
                {},
                cooperative_tool,
                retry_safe=True,
                max_attempts=2,
            )

    assert attempts == 1
    assert run.status is RunStatus.ABORTED
    event_types = [event.event_type for event in run.events]
    assert event_types[-2:] == [
        RunEventType.RUN_CANCELLED,
        RunEventType.RUN_FINISHED,
    ]
    assert RunEventType.TOOL_CALL_FAILED not in event_types
    assert not any(
        event.event_type is RunEventType.TOOL_CALL_RETRYING
        for event in run.events
    )


def test_concurrent_cancel_is_observed_after_non_cooperative_tool_returns():
    tool_started = threading.Event()
    release_tool = threading.Event()
    errors = []
    run = SynapseRun()

    def blocking_tool(**_kwargs):
        tool_started.set()
        assert release_tool.wait(timeout=3)
        return "completed"

    def execute_run():
        try:
            with run:
                run.call_tool("blocking", {}, blocking_tool)
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=execute_run)
    worker.start()
    assert tool_started.wait(timeout=3)
    assert run.cancel() is True
    assert run.cancel() is False
    release_tool.set()
    worker.join(timeout=3)

    assert not worker.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], RunCancelled)
    assert run.status is RunStatus.ABORTED
    assert any(event.event_type is RunEventType.TOOL_CALL_SUCCEEDED for event in run.events)
    assert run.events[-1].reason == "aborted"


def test_cancel_after_run_finishes_is_a_noop():
    run = SynapseRun()
    with run:
        pass

    assert run.status is RunStatus.SUCCEEDED
    assert run.cancel() is False


def test_verified_tool_observes_cancellation_requested_during_postcondition():
    run = SynapseRun()

    def verify(_result):
        assert run.cancel() is True
        run.checkpoint()

    with pytest.raises(RunCancelled):
        with run:
            run.call_tool_verified(
                "verify_after_cancel",
                {},
                lambda: {"ok": True},
                postcondition=verify,
            )

    assert run.status is RunStatus.ABORTED
    assert not any(
        event.event_type is RunEventType.TOOL_CALL_VERIFICATION_PASSED
        for event in run.events
    )


def test_concurrent_cancel_is_observed_after_failing_non_cooperative_tool():
    tool_started = threading.Event()
    release_tool = threading.Event()
    errors = []
    run = SynapseRun()

    def blocking_failing_tool(**_kwargs):
        tool_started.set()
        assert release_tool.wait(timeout=3)
        raise ValueError("tool failed after cancellation request")

    def execute_run():
        try:
            with run:
                run.call_tool("blocking_failure", {}, blocking_failing_tool)
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=execute_run)
    worker.start()
    assert tool_started.wait(timeout=3)
    assert run.cancel() is True
    release_tool.set()
    worker.join(timeout=3)

    assert not worker.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], RunCancelled)
    assert run.status is RunStatus.ABORTED
    assert any(
        event.event_type is RunEventType.TOOL_CALL_FAILED
        and event.error_type == "ValueError"
        for event in run.events
    )
    assert run.events[-1].reason == "aborted"



def test_concurrent_cancel_is_serialized_with_verification_failure():
    run = SynapseRun()
    failure_recording = threading.Event()
    release_failure_recording = threading.Event()
    cancellation_lock_contended = threading.Event()
    cancel_results = []
    errors = []
    original_emit = run._emit
    canceller_ident = []

    class ObservedRLock:
        """Test lock that signals only after a real non-blocking contention."""

        def __init__(self):
            self._lock = threading.RLock()

        def __enter__(self):
            if canceller_ident and threading.get_ident() == canceller_ident[0]:
                if not self._lock.acquire(blocking=False):
                    cancellation_lock_contended.set()
                    self._lock.acquire()
            else:
                self._lock.acquire()
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            self._lock.release()
            return False

    run._cancel_lock = ObservedRLock()

    def pause_on_verification_failure(event_type, **kwargs):
        if event_type is RunEventType.TOOL_CALL_VERIFICATION_FAILED:
            failure_recording.set()
            assert release_failure_recording.wait(timeout=3)
        original_emit(event_type, **kwargs)

    run._emit = pause_on_verification_failure

    def execute_verification():
        try:
            with run:
                run.call_tool_verified(
                    "verify_failure_race",
                    {},
                    lambda: {"persisted": False},
                    postcondition=lambda result: result["persisted"] is True,
                )
        except BaseException as exc:
            errors.append(exc)

    def request_cancellation():
        canceller_ident.append(threading.get_ident())
        cancel_results.append(run.cancel())

    worker = threading.Thread(target=execute_verification)
    worker.start()
    assert failure_recording.wait(timeout=3), "verification failure was not recorded"

    canceller = threading.Thread(target=request_cancellation)
    canceller.start()
    # This event is emitted only after the canceller's non-blocking acquire
    # fails, proving it reached the lock while failure recording owns it.
    assert cancellation_lock_contended.wait(timeout=3), "canceller never contended on the run lock"

    release_failure_recording.set()
    worker.join(timeout=3)
    canceller.join(timeout=3)

    assert not worker.is_alive()
    assert not canceller.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], PostconditionFailed)
    assert cancel_results == [False]
    assert run.status is RunStatus.FAILED
    assert any(
        event.event_type is RunEventType.TOOL_CALL_VERIFICATION_FAILED
        for event in run.events
    )


def test_deadline_exception_from_postcondition_is_preserved(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("synapse_memory.runtime.time.monotonic", lambda: clock[0])
    run = SynapseRun(policy=RunPolicy(timeout_seconds=1))

    def deadline_postcondition(_result):
        clock[0] = 102.0
        run.checkpoint()

    with pytest.raises(RunDeadlineExceeded):
        with run:
            run.call_tool_verified(
                "verify_deadline",
                {},
                lambda: "completed",
                postcondition=deadline_postcondition,
            )

    assert run.status is RunStatus.TIMED_OUT
    assert any(
        event.event_type is RunEventType.LIMIT_EXCEEDED
        and event.reason == "timeout"
        for event in run.events
    )
    assert run.events[-1].event_type is RunEventType.RUN_FINISHED
    assert run.events[-1].error_type == "RunDeadlineExceeded"

def test_accepted_cancellation_wins_before_run_limit_transition():
    run = SynapseRun()

    with run:
        assert run.cancel() is True
        with pytest.raises(RunCancelled):
            run._mark_limit(RunStatus.LIMIT_EXCEEDED, "max_steps")

    assert run.status is RunStatus.ABORTED
    assert any(event.event_type is RunEventType.RUN_CANCELLED for event in run.events)
    assert not any(
        event.event_type is RunEventType.LIMIT_EXCEEDED
        and event.reason == "max_steps"
        for event in run.events
    )


def test_accepted_cancellation_wins_before_tool_call_limit_transition():
    run = SynapseRun()

    with run:
        assert run.cancel() is True
        with pytest.raises(RunCancelled):
            run._block_call(
                RunToolCallLimitExceeded("Configured maximum tool calls reached."),
                "max_tool_calls",
                "cancel_race",
                "test-fingerprint",
            )

    assert run.status is RunStatus.ABORTED
    assert any(event.event_type is RunEventType.RUN_CANCELLED for event in run.events)
    assert not any(
        event.event_type in {
            RunEventType.TOOL_CALL_BLOCKED,
            RunEventType.LIMIT_EXCEEDED,
        }
        for event in run.events
    )

def test_cancellation_after_step_reservation_prevents_tool_admission():
    run = SynapseRun()
    tool_calls = []
    original_reserve_step = run._reserve_step

    def reserve_step_then_cancel():
        original_reserve_step()
        assert run.cancel() is True

    run._reserve_step = reserve_step_then_cancel

    with pytest.raises(RunCancelled):
        with run:
            run.call_tool(
                "cancel_before_admission",
                {},
                lambda: tool_calls.append("executed"),
            )

    assert tool_calls == []
    assert run.status is RunStatus.ABORTED
    assert not any(
        event.event_type is RunEventType.TOOL_CALL_STARTED
        for event in run.events
    )

