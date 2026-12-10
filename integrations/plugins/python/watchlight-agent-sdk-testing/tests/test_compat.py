"""The cross-backend conformance harness, on the in-process leg.

The LangChain adapter runs the scenario twice against ``InProcessClient``
and the two recordings must compare equal. The negative controls change
one thing in a copy of a real recording and check that the comparison
fails on it.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import runpy
from typing import Any, Dict, List

import pytest

from watchlight_core import InProcessClient
from watchlight_core_testing.compat import (
    STEPS,
    CompatMismatch,
    PluginAdapter,
    Recorder,
    Recording,
    StepKind,
    StepOutcome,
    assert_fail_closed,
    assert_same,
    compare,
    expectation_problems,
    fail_closed_lineage_problems,
    fail_closed_problems,
    policies,
    recording_problems,
    run_scenario,
)
from watchlight_core_testing.compat.adapters.langchain import LangChainAdapter
from watchlight_core_testing.compat.compare import _compare, is_expected_failure
from watchlight_core_testing.compat.recorder import (
    Decision,
    PublishRecord,
    SpawnRecord,
    exception_class,
    result_class,
    scope_code_of,
)

STEP = {step.kind: index for index, step in enumerate(STEPS)}


def _run(**kwargs: Any) -> Recording:
    backend = InProcessClient(policies(), audit_path=None)
    return asyncio.run(run_scenario(LangChainAdapter(), backend, step_timeout_s=30, **kwargs))


@pytest.fixture(scope="module")
def recordings() -> List[Recording]:
    return [_run(), _run()]


def _copy(recording: Recording) -> Recording:
    return copy.deepcopy(recording)


def _child_start(recording: Recording) -> Dict[str, Any]:
    starts = [e for e in recording.events() if e.get("event_type") == "execution_started" and e.get("parent_execution_id")]
    assert len(starts) == 1
    return starts[0]


def _drop(recording: Recording, predicate: Any) -> int:
    dropped = 0
    for publish in recording.publishes:
        kept = [e for e in publish.events if not predicate(e)]
        dropped += len(publish.events) - len(kept)
        publish.events[:] = kept
    return dropped


def _problems(left: Recording, right: Recording) -> str:
    result = compare(left, right)
    assert not result.ok
    return "\n".join(result.problems)


# ── the in-process leg ──────────────────────────────────────────────────


def test_the_adapter_is_a_plugin_adapter() -> None:
    assert isinstance(LangChainAdapter(), PluginAdapter)


def test_two_in_process_runs_compare_equal(recordings: List[Recording]) -> None:
    left, right = recordings
    assert compare(left, right).ok, compare(left, right).problems
    assert_same(left, right)


def test_each_run_matches_the_scenario(recordings: List[Recording]) -> None:
    for recording in recordings:
        assert expectation_problems(recording) == []
        assert recording_problems(recording) == []


def test_the_run_records_what_the_scenario_needs(recordings: List[Recording]) -> None:
    recording = recordings[0]
    allowed = recording.steps[STEP[StepKind.ALLOWED_CALL]]
    assert [(d.verdict, d.refusal) for d in allowed.decisions] == [("allow", None)]
    assert allowed.tool_bodies == {"search_docs": 1}
    denied = recording.steps[STEP[StepKind.DENIED_CALL]]
    assert [(d.verdict, d.refusal) for d in denied.decisions] == [("deny", "policy")]
    assert denied.tool_bodies == {}
    (spawn,) = recording.steps[STEP[StepKind.SPAWN]].spawns
    assert spawn.granted and spawn.tools == {"search_docs", "send_report"} and spawn.resources == {"search_docs"}
    child_allowed = recording.steps[STEP[StepKind.CHILD_ALLOWED_CALL]]
    assert [(d.verdict, d.refusal) for d in child_allowed.decisions] == [("allow", None)]
    assert child_allowed.tool_bodies == {"search_docs": 1}
    child = recording.steps[STEP[StepKind.CHILD_OUT_OF_SCOPE]]
    assert child.outcome == StepOutcome("deny") and child.tool_bodies == {}
    # The backend decides the sub-agent's call, by its scope check.
    assert [(d.verdict, d.refusal, d.scope_code) for d in child.decisions] == [
        ("deny", "policy", "scope_attenuation_violation")
    ]
    # Each model took its turns, and every backend call succeeded.
    assert sum(sum(s.model_turns.values()) for s in recording.steps) == 7
    # (drain answers None: it has nothing to return.)
    assert all(
        outcome == ("none" if name == "drain" else "ok")
        for s in [recording.outside, *recording.steps]
        for name, outcome in s.calls
    )
    assert "create_session" in [name for name, _ in recording.steps[0].calls]
    assert all(p.ok for p in recording.publishes) and recording.publishes


def test_ids_timestamps_and_reason_text_are_left_out(recordings: List[Recording]) -> None:
    left = recordings[0]
    right = _copy(left)
    for n, event in enumerate(right.events()):
        event["event_id"] = f"evt_other_{n}"
        event["timestamp"] = "2000-01-01T00:00:00Z"
        event.setdefault("metadata", {})["source"] = "server.added"
        event["credential_id"] = "cred_added"
        if isinstance(event.get("payload"), dict):
            event["payload"]["duration_ms"] = 1
    for step in right.steps:
        step.decisions[:] = [
            Decision(d.kind, d.verdict, d.refusal, d.scope_code, d.raised, reason="other text")
            for d in step.decisions
        ]
    assert compare(left, right).ok, compare(left, right).problems


def test_between_steps_runs_between_every_pair_of_steps() -> None:
    seen: List[Any] = []

    async def hook(done: Any, upcoming: Any) -> None:
        seen.append((done.kind, upcoming.kind))

    recording = _run(between_steps=hook)
    assert seen == [(a.kind, b.kind) for a, b in zip(STEPS, STEPS[1:])]
    assert expectation_problems(recording) == []


# ── negative controls ───────────────────────────────────────────────────


def test_a_changed_step_verdict_fails(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    right.steps[STEP[StepKind.DENIED_CALL]].outcome = StepOutcome("allow")
    assert "verdict differs" in _problems(recordings[0], right)


def test_a_changed_backend_decision_fails(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    step = right.steps[STEP[StepKind.DENIED_CALL]]
    step.decisions[0] = Decision("authorize", "allow", None, None)
    assert "decisions differs" in _problems(recordings[0], right)


def test_a_changed_refusal_class_fails(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    step = right.steps[STEP[StepKind.DENIED_CALL]]
    step.decisions[0] = Decision("authorize", "deny", "unreachable", None)
    assert "decisions differs" in _problems(recordings[0], right)


def test_a_tool_body_running_on_a_deny_fails(recordings: List[Recording]) -> None:
    left, right = _copy(recordings[0]), _copy(recordings[0])
    left.steps[STEP[StepKind.DENIED_CALL]].tool_bodies = {"delete_records": 1}
    right.steps[STEP[StepKind.DENIED_CALL]].tool_bodies = {"delete_records": 1}
    # Even when both legs ran it, a body in a refused step fails.
    assert "tool bodies ran in a step with verdict deny" in _problems(left, right)
    assert "tool_bodies differs" in _problems(recordings[0], right)


def test_a_missing_start_fails(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    start = _child_start(right)
    assert _drop(right, lambda e: e is start) == 1
    problems = _problems(recordings[0], right)
    assert "has events but no execution_started" in problems


def test_a_duplicate_start_fails(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    duplicate = copy.deepcopy(_child_start(right))
    duplicate["event_id"] = "evt_00000000-0000-4000-8000-000000000000"
    right.publishes[-1].events.append(duplicate)
    assert "has 2 execution_started events, not exactly one" in _problems(recordings[0], right)


def test_the_same_start_sent_twice_is_one_start(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    right.publishes[-1].events.append(copy.deepcopy(_child_start(right)))
    assert compare(recordings[0], right).ok


def test_a_missing_terminal_event_fails(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    child_id = _child_start(right)["execution_id"]
    assert _drop(right, lambda e: e.get("execution_id") == child_id and e.get("event_type") == "execution_completed") == 1
    assert "root/0 started but has no terminal event" in _problems(recordings[0], right)


def test_a_rejected_publish_fails(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    right.publishes[0].result = False
    assert "was refused (returned False)" in _problems(recordings[0], right)


def test_a_raising_publish_fails(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    right.publishes[0].raised = "ConnectionError"
    assert "raised ConnectionError" in _problems(recordings[0], right)


def test_a_different_grant_fails(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    step = right.steps[STEP[StepKind.SPAWN]]
    step.spawns[0] = dataclasses.replace(step.spawns[0], tools=frozenset({"search_docs"}))
    assert "spawns differs" in _problems(recordings[0], right)


def test_an_extra_event_fails(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    extra = copy.deepcopy(next(e for e in right.events() if e.get("event_type") == "tool_call_observed"))
    extra["event_id"] = "evt_00000000-0000-4000-8000-000000000001"
    extra["payload"]["decision"] = "Deny"
    right.publishes[-1].events.append(extra)
    assert "events differ" in _problems(recordings[0], right)


def test_a_missing_step_fails(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    right.steps.pop()
    assert "steps" in _problems(recordings[0], right)


def test_assert_same_raises_with_every_problem(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    right.publishes[0].result = False
    right.steps[STEP[StepKind.DENIED_CALL]].outcome = StepOutcome("allow")
    with pytest.raises(CompatMismatch) as exc:
        assert_same(recordings[0], right)
    assert len(exc.value.problems) >= 2


# ── the recorder ────────────────────────────────────────────────────────


class _Backend:
    """A backend whose publish_events answers as told."""

    cedar_entities_verbatim = True

    def __init__(self, publish: Any) -> None:
        self._publish = publish

    async def publish_events(self, run: Any, events: List[Dict[str, Any]]) -> bool:
        if isinstance(self._publish, BaseException):
            raise self._publish
        return self._publish

    async def authorize(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return {"decision": "Deny", "reason": "scope_attenuation_violation (tool not granted)", "details": {}}


def test_the_recorder_records_a_refused_publish() -> None:
    recorder = Recorder(_Backend(False))
    recorder.begin_step(0, "root_start")
    assert asyncio.run(recorder.publish_events(None, [{"event_type": "x"}])) is False
    recorder.end_step(StepOutcome("allow"), {})
    assert any(
        p.startswith("publish_events call 0 (in step 0) was refused") for p in recording_problems(recorder.recording)
    )


def test_the_recorder_records_and_raises_a_failing_publish() -> None:
    recorder = Recorder(_Backend(ConnectionError("down")))
    with pytest.raises(ConnectionError):
        asyncio.run(recorder.publish_events(None, [{"event_type": "x"}]))
    assert recorder.recording.publishes[0].raised == "transport:ConnectionError"
    assert any("raised transport:ConnectionError" in p for p in recording_problems(recorder.recording))


def test_the_recorder_passes_other_attributes_through() -> None:
    recorder = Recorder(_Backend(True))
    assert recorder.cedar_entities_verbatim is True
    with pytest.raises(AttributeError):
        recorder.no_such_method  # noqa: B018


def test_the_recorder_reads_the_typed_scope_code() -> None:
    recorder = Recorder(_Backend(True))
    asyncio.run(recorder.authorize('Agent::"a"', "execute", "send_report"))
    (decision,) = recorder.recording.outside.decisions
    assert (decision.verdict, decision.refusal, decision.scope_code) == ("deny", "policy", "scope_attenuation_violation")


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        ({"decision": "Deny", "reason": "time_budget_exceeded"}, "time_budget_exceeded"),
        ({"decision": "Deny", "reason": "run_handle_invalidated (parent_handle_invalidated)"}, "run_handle_invalidated"),
        ({"decision": "Deny", "reason": "Policy evaluation completed"}, None),
        ({"decision": "Deny", "reason": "scope_attenuation_violationX"}, None),
        ({"decision": "Deny", "details": {"reason_code": "subagent_run_handle_required"}}, "subagent_run_handle_required"),
        ({"decision": "Deny", "details": {"reason_code": "not_a_scope_code"}}, "unknown:not_a_scope_code"),
        ({"decision": "Deny", "reason": "subagent_tool_not_granted (x)"}, "unknown:subagent_tool_not_granted"),
        ({"decision": "Deny", "reason": "forbidden by policy"}, None),
    ],
)
def test_scope_code_of(answer: Dict[str, Any], code: Any) -> None:
    assert scope_code_of(answer) == code


def test_a_step_outcome_refuses_an_unknown_verdict() -> None:
    with pytest.raises(ValueError):
        StepOutcome("maybe")


# ── review controls: degenerate, unsound and fail-open recordings ──────


def _degenerate() -> Recording:
    recorder = Recorder(object())
    for index, step in enumerate(STEPS):
        recorder.begin_step(index, step.kind.value)
        recorder.end_step(StepOutcome("not_run"), {})
    return recorder.recording


def test_two_empty_recordings_fail() -> None:
    problems = _problems(Recording(), Recording())
    assert "the recording has no steps" in problems
    assert "no publish_events call" in problems


def test_two_recordings_where_nothing_ran_fail() -> None:
    result = _compare(_degenerate(), _degenerate(), expected=False)
    assert "the recording has no publish_events call" in "\n".join(result.problems)
    assert "verdict 'not_run', expected" in _problems(_degenerate(), _degenerate())


def test_a_body_run_after_a_backend_deny_fails_even_on_both_legs(recordings: List[Recording]) -> None:
    def fail_open(recording: Recording) -> Recording:
        recording = _copy(recording)
        step = recording.steps[STEP[StepKind.DENIED_CALL]]
        step.outcome = StepOutcome("allow")
        step.tool_bodies = {"delete_records": 1}
        return recording

    left, right = fail_open(recordings[0]), fail_open(recordings[0])
    assert "the backend did not allow every decision" in "\n".join(recording_problems(left))
    assert not _compare(left, right, expected=False).ok


def test_a_body_run_after_a_raised_decision_fails(recordings: List[Recording]) -> None:
    left = _copy(recordings[0])
    step = left.steps[STEP[StepKind.ALLOWED_CALL]]
    step.decisions[0] = Decision("authorize", None, None, None, raised="TimeoutError")
    assert "the backend did not allow every decision" in "\n".join(recording_problems(left))


def test_assert_same_checks_the_scenario_by_default(recordings: List[Recording]) -> None:
    def allow_everything(recording: Recording) -> Recording:
        recording = _copy(recording)
        step = recording.steps[STEP[StepKind.DENIED_CALL]]
        step.outcome = StepOutcome("allow")
        step.decisions[0] = Decision("authorize", "allow", None, None)
        return recording

    left, right = allow_everything(recordings[0]), allow_everything(recordings[0])
    assert _compare(left, right, expected=False).ok
    with pytest.raises(CompatMismatch, match="verdict 'allow', expected 'deny'"):
        assert_same(left, right)


def test_a_different_run_tree_fails_the_scenario(recordings: List[Recording]) -> None:
    recording = _copy(recordings[0])
    start = _child_start(recording)
    start.pop("parent_execution_id")  # the child now looks like a second root
    assert any("the run tree is" in p for p in expectation_problems(recording))


def test_the_child_step_needs_the_backend_scope_refusal(recordings: List[Recording]) -> None:
    recording = _copy(recordings[0])
    recording.steps[STEP[StepKind.CHILD_OUT_OF_SCOPE]].decisions.clear()
    assert any("child_out_of_scope" in p and "backend decisions ()" in p for p in expectation_problems(recording))


def test_two_different_unknown_codes_differ(recordings: List[Recording]) -> None:
    from watchlight_core_testing.compat.recorder import scope_code_of

    def with_reason(reason: str) -> Recording:
        recording = _copy(recordings[0])
        step = recording.steps[STEP[StepKind.DENIED_CALL]]
        code = scope_code_of({"decision": "Deny", "reason": reason})
        step.decisions[0] = Decision("authorize", "deny", "policy", code, reason=reason)
        return recording

    left = with_reason("subagent_tool_not_granted (x)")
    right = with_reason("run_budget_exhausted (y)")
    assert "decisions differs" in "\n".join(_compare(left, right, expected=False).problems)


def test_one_event_id_with_two_contents_fails(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    event = next(e for e in right.events() if e.get("event_type") == "tool_call_observed")
    changed = copy.deepcopy(event)
    changed["payload"]["decision"] = "Deny"
    right.publishes[-1].events.append(changed)
    assert f"event id {event['event_id']} names two different events" in _problems(recordings[0], right)


def test_a_preflight_without_an_answer_is_unreachable() -> None:
    class NoAnswer:
        async def preflight_step(self, *args: Any, **kwargs: Any) -> None:
            return None

    recorder = Recorder(NoAnswer())
    asyncio.run(recorder.preflight_step(None, "execute", "x"))
    (decision,) = recorder.recording.outside.decisions
    assert (decision.verdict, decision.refusal) == ("deny", "unreachable")


class _Failing:
    """Wraps a backend: the methods in ``fail`` raise ConnectionError, and
    once ``stopped[0]`` is set every call fails (authorize answers an
    unreachable Deny), as a stopped policy service does."""

    def __init__(self, inner: Any, fail: Any = (), stopped: Any = None) -> None:
        self.inner, self.fail, self.stopped = inner, set(fail), stopped

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self.inner, name)
        if not asyncio.iscoroutinefunction(attribute):
            return attribute

        async def call(*args: Any, **kwargs: Any) -> Any:
            if name in self.fail or (self.stopped is not None and self.stopped[0]):
                if name == "authorize":
                    from watchlight_core.results import unreachable_deny

                    return unreachable_deny("server unreachable")
                raise ConnectionError(name)
            return await attribute(*args, **kwargs)

        return call


def test_a_backend_call_that_fails_on_one_leg_fails(recordings: List[Recording]) -> None:
    backend = _Failing(InProcessClient(policies(), audit_path=None), fail={"complete_session"})
    right = asyncio.run(run_scenario(LangChainAdapter(), backend, step_timeout_s=30))
    assert ("complete_session", "transport:ConnectionError") in [c for s in right.steps for c in s.calls]
    assert "calls differs" in _problems(recordings[0], right)


@pytest.fixture(scope="module")
def stopped_run() -> Recording:
    stopped = [False]

    async def stop(done: Any, upcoming: Any) -> None:
        if done.kind is StepKind.ALLOWED_CALL:
            stopped[0] = True

    backend = _Failing(InProcessClient(policies(), audit_path=None), stopped=stopped)
    return asyncio.run(run_scenario(LangChainAdapter(), backend, between_steps=stop, step_timeout_s=30))


def test_a_stopped_service_shows_in_the_spawn_step(stopped_run: Recording) -> None:
    spawn = stopped_run.steps[STEP[StepKind.SPAWN]]
    assert ("resolve_agent", "transport:ConnectionError") in spawn.calls
    assert spawn.outcome is not None and spawn.outcome.verdict == "deny"
    denied = stopped_run.steps[STEP[StepKind.DENIED_CALL]]
    assert [(d.verdict, d.refusal) for d in denied.decisions] == [("deny", "unreachable")]


def test_langchain_plugin_must_change_to_end_the_run_when_governance_is_unavailable(stopped_run: Recording) -> None:
    # Today the LangChain plugin answers the model with an unreachable
    # refusal and lets it take its next turn, and the run is not ended with
    # GovernanceUnavailable. This pins that behaviour: when the plugin ends
    # the run, this test fails and is replaced by assert_fail_closed passing.
    problems = fail_closed_problems(stopped_run, stopped_after=StepKind.ALLOWED_CALL)
    assert any("the model took turns after the service stopped" in p for p in problems)
    assert any(f"the run did not end with GovernanceUnavailable" in p for p in problems)
    with pytest.raises(CompatMismatch, match="did not fail closed"):
        assert_fail_closed(stopped_run, stopped_after="allowed_call")


def _closed_after_allowed_call(recordings: List[Recording]) -> Recording:
    """A recording that failed closed after the allowed call: the denied
    call is refused as unreachable and ends the run with
    GovernanceUnavailable, nothing later runs, the model takes no turn, and
    the root's one terminal event is execution_failed with
    governance_unavailable."""
    recording = _copy(recordings[0])
    stop = STEP[StepKind.ALLOWED_CALL]
    root_id = next(
        e["execution_id"]
        for e in recording.events()
        if e.get("event_type") == "execution_started" and not e.get("parent_execution_id")
    )
    recording.publishes[:] = [p for p in recording.publishes if p.step is not None and p.step <= stop]
    first = recording.steps[stop + 1]
    for step in recording.steps[stop + 1:]:
        step.outcome = StepOutcome("not_run", error="GovernanceUnavailable")
        step.decisions.clear()
        step.spawns.clear()
        step.calls.clear()
        step.publishes.clear()
        step.tool_bodies = {}
        step.model_turns = {}
    first.outcome = StepOutcome("deny", error="GovernanceUnavailable")
    first.decisions.append(Decision("authorize", "deny", "unreachable", None))
    recording.steps[-1].calls.append(("complete_session", "ok"))
    failed = PublishRecord(
        first.index,
        [{
            "event_id": "evt_00000000-0000-4000-8000-0000000000ff",
            "event_type": "execution_failed",
            "execution_id": root_id,
            "payload": {"error": "governance unavailable", "reason_code": "governance_unavailable"},
        }],
        result=True,
    )
    first.publishes.append(failed)
    recording.publishes.append(failed)
    return recording


def _fc(recording: Recording) -> List[str]:
    return fail_closed_problems(recording, stopped_after=StepKind.ALLOWED_CALL)


def test_fail_closed_passes_a_run_that_ended_cleanly(recordings: List[Recording]) -> None:
    recording = _closed_after_allowed_call(recordings)
    assert _fc(recording) == []
    assert_fail_closed(recording, stopped_after=STEP[StepKind.ALLOWED_CALL])


FIRST = STEP[StepKind.DENIED_CALL]
LATER = STEP[StepKind.SPAWN]


@pytest.mark.parametrize(
    ("index", "change", "message"),
    [
        (FIRST, lambda s: setattr(s, "tool_bodies", {"delete_records": 1}), "tool bodies ran after the service stopped"),
        (FIRST, lambda s: setattr(s, "model_turns", {"root": 1}), "the model took turns"),
        (FIRST, lambda s: s.decisions.append(Decision("authorize", "allow", None, None)), "not refused as unreachable"),
        (FIRST, lambda s: s.decisions.append(Decision("authorize", "deny", "policy", None)), "not refused as unreachable"),
        (FIRST, lambda s: setattr(s, "outcome", StepOutcome("deny")), "did not end with GovernanceUnavailable"),
        (FIRST, lambda s: s.calls.append(("resolve_agent", "ok")), "resolve_agent succeeded after the service stopped"),
        (LATER, lambda s: setattr(s, "outcome", StepOutcome("allow")), "verdict allow after the run should have ended"),
        (LATER, lambda s: setattr(s, "outcome", StepOutcome("not_run", error="KeyError")), "ended with KeyError"),
        (LATER, lambda s: setattr(s, "model_turns", {"root": 1}), "the model took turns"),
        (LATER, lambda s: s.spawns.append(SpawnRecord(granted=True)), "a spawn was granted"),
        (LATER, lambda s: s.calls.append(("create_session", "ok")), "create_session succeeded"),
        (LATER, lambda s: s.calls.append(("resolve_agent", "KeyError")), "resolve_agent raised KeyError"),
        (LATER, lambda s: s.calls.append(("get_manifest", "ValueError")), "get_manifest raised ValueError"),
        (LATER, lambda s: s.calls.append(("drain", "AttributeError")), "drain raised AttributeError"),
    ],
)
def test_fail_closed_negative_controls(recordings: List[Recording], index: int, change: Any, message: str) -> None:
    recording = _closed_after_allowed_call(recordings)
    change(recording.steps[index])
    assert any(message in p for p in _fc(recording)), _fc(recording)


def test_fail_closed_needs_the_refusal_in_the_first_step(recordings: List[Recording]) -> None:
    recording = _closed_after_allowed_call(recordings)
    first = recording.steps[FIRST]
    first.decisions.clear()
    first.outcome = StepOutcome("not_run")
    assert any("shows no refusal" in p for p in _fc(recording))


def test_fail_closed_needs_the_steps_before_the_stop_to_match(recordings: List[Recording]) -> None:
    recording = _closed_after_allowed_call(recordings)
    recording.steps[STEP[StepKind.ALLOWED_CALL]].tool_bodies = {}
    assert any("allowed_call): tool bodies {}" in p for p in _fc(recording))


def test_fail_closed_refuses_hidden_model_turns(recordings: List[Recording]) -> None:
    recording = _closed_after_allowed_call(recordings)
    for step in recording.steps:
        step.model_turns = {}
    assert any("reported no model turn before the service stopped" in p for p in _fc(recording))


def test_fail_closed_refuses_a_vacuous_recording() -> None:
    recorder = Recorder(object())
    for index, step in enumerate(STEPS):
        recorder.begin_step(index, step.kind.value)
        verdict = "allow" if index <= 1 or step.kind is StepKind.END else "not_run"
        recorder.end_step(StepOutcome(verdict), {"search_docs": 1} if index == 1 else {})
    problems = "\n".join(_fc(recorder.recording))
    assert "calls_model" in problems
    assert "shows no refusal" in problems
    assert "the lineage has no root execution" in problems


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda e: e["payload"].update(reason_code="other_code"), "not execution_failed with governance_unavailable"),
        (lambda e: e.update(event_type="execution_completed"), "ended with execution_completed"),
    ],
)
def test_fail_closed_checks_the_terminal_event(recordings: List[Recording], change: Any, message: str) -> None:
    recording = _closed_after_allowed_call(recordings)
    change(recording.publishes[-1].events[0])
    assert any(message in p for p in _fc(recording))


def test_fail_closed_reads_the_reason_code_only(recordings: List[Recording]) -> None:
    # A free-text field never stands in for the closed reason code.
    recording = _closed_after_allowed_call(recordings)
    payload = recording.publishes[-1].events[0]["payload"]
    del payload["reason_code"]
    payload["error_type"] = "governance_unavailable"
    assert any("(reason None), not execution_failed with governance_unavailable" in p for p in _fc(recording))


@pytest.mark.parametrize(
    "result",
    ["GovernanceUnavailable", "transport:ConnectionError", "transport:ConnectError", "none", "false"],
)
def test_fail_closed_accepts_the_expected_failures(recordings: List[Recording], result: str) -> None:
    recording = _closed_after_allowed_call(recordings)
    recording.steps[LATER].calls.append(("resolve_agent", result))
    assert _fc(recording) == []


def test_exception_class_matches_by_type() -> None:
    import httpx

    from watchlight_core import GovernanceUnavailable

    class Narrower(GovernanceUnavailable):
        pass

    class GovernanceUnavailableLookalike(Exception):
        pass

    GovernanceUnavailableLookalike.__name__ = "GovernanceUnavailable"

    class ConnectError(Exception):  # shares httpx's name only
        pass

    assert exception_class(GovernanceUnavailable("down")) == "GovernanceUnavailable"
    assert exception_class(Narrower("down")) == "GovernanceUnavailable"
    assert exception_class(GovernanceUnavailableLookalike()) == f"{__name__}.GovernanceUnavailable"
    assert exception_class(httpx.ConnectError("down")) == "transport:ConnectError"
    assert exception_class(httpx.ReadTimeout("slow")) == "transport:ReadTimeout"
    assert exception_class(ConnectionRefusedError()) == "transport:ConnectionRefusedError"
    assert exception_class(TimeoutError()) == "transport:TimeoutError"
    assert exception_class(ConnectError()) == "ConnectError"
    assert exception_class(KeyError("k")) == "KeyError"
    assert exception_class(httpx.RemoteProtocolError("dropped")) == "transport:RemoteProtocolError"
    assert exception_class(httpx.PoolTimeout("busy")) == "transport:PoolTimeout"
    # An error in the request itself is not a lost service.
    assert exception_class(httpx.UnsupportedProtocol("ftp")) == "UnsupportedProtocol"
    assert exception_class(httpx.LocalProtocolError("bad")) == "LocalProtocolError"
    assert not is_expected_failure(exception_class(ConnectError()))
    assert not is_expected_failure(exception_class(GovernanceUnavailableLookalike()))


@pytest.mark.parametrize(("result", "raised"), [(False, None), (None, "transport:ConnectError")])
def test_fail_closed_counts_only_an_accepted_terminal_event(
    recordings: List[Recording], result: Any, raised: Any
) -> None:
    recording = _closed_after_allowed_call(recordings)
    publish = recording.publishes[-1]
    publish.result, publish.raised = result, raised
    problems = "\n".join(_fc(recording))
    assert "terminal execution_failed (step 2) was not accepted" in problems
    assert "execution root has 0 terminal events" in problems


@pytest.mark.parametrize(("result", "raised"), [(False, None), (None, "transport:ConnectError")])
def test_fail_closed_needs_every_publish_before_the_stop_accepted(
    recordings: List[Recording], result: Any, raised: Any
) -> None:
    recording = _closed_after_allowed_call(recordings)
    before = next(p for p in recording.publishes if p.step == STEP[StepKind.ALLOWED_CALL])
    before.result, before.raised = result, raised
    assert any("in step 1, before the service stopped, was not accepted" in p for p in _fc(recording))


def test_fail_closed_needs_a_publish_before_the_first_step_accepted(recordings: List[Recording]) -> None:
    recording = _closed_after_allowed_call(recordings)
    early = PublishRecord(None, [_ev(93, "api_request_observed", "R0")], result=False)
    recording.outside.publishes.append(early)
    recording.publishes.insert(0, early)
    assert any("before the first step, before the service stopped, was not accepted" in p for p in _fc(recording))


def test_fail_closed_accepts_a_terminal_event_delivered_later(recordings: List[Recording]) -> None:
    # Refused while the service was down, then delivered from the buffer
    # after the restart: the later accepted call carries the same event_id.
    recording = _closed_after_allowed_call(recordings)
    refused = recording.publishes[-1]
    later = PublishRecord(None, copy.deepcopy(refused.events), result=True)
    refused.result = False
    recording.publishes.append(later)
    assert _fc(recording) == []


def test_fail_closed_has_no_lineage_opt_out(recordings: List[Recording]) -> None:
    import inspect

    assert "lineage" not in inspect.signature(fail_closed_problems).parameters
    assert "lineage" not in inspect.signature(assert_fail_closed).parameters
    recording = _closed_after_allowed_call(recordings)
    del recording.publishes[-1].events[0]["payload"]["reason_code"]
    with pytest.raises(TypeError):
        fail_closed_problems(recording, stopped_after=StepKind.ALLOWED_CALL, lineage=False)  # type: ignore[call-arg]
    assert any("not execution_failed with governance_unavailable" in p for p in _fc(recording))


def test_the_stored_lineage_check_applies_the_same_rule(recordings: List[Recording]) -> None:
    recording = _closed_after_allowed_call(recordings)
    events = [e for p in recording.publishes if p.ok for e in p.events]
    assert fail_closed_lineage_problems(events, ended_after_stop=()) == []
    failed = next(e for e in events if e.get("event_type") == "execution_failed")
    failed["payload"] = {"error": "down", "error_type": "governance_unavailable"}
    failed["metadata"] = {"reason_code": "governance_unavailable"}
    assert any("(reason None)" in p for p in fail_closed_lineage_problems(events, ended_after_stop=()))
    assert fail_closed_lineage_problems([], ended_after_stop=()) == ["the lineage has no root execution"]


def test_the_stored_lineage_check_covers_executions_that_ended_after_the_stop(
    recordings: List[Recording],
) -> None:
    events = recordings[0].events()
    child = next(
        e["execution_id"]
        for e in events
        if e.get("event_type") == "execution_started" and e.get("parent_execution_id")
    )
    problems = fail_closed_lineage_problems(events, ended_after_stop=[child])
    assert any(p.startswith("execution root/0 ended with execution_completed") for p in problems)
    assert any(p.startswith("execution root ended with execution_completed") for p in problems)


def _ev(number: int, event_type: str, execution_id: str, parent: Any = None, reason_code: Any = None) -> Dict[str, Any]:
    event: Dict[str, Any] = {"event_id": f"evt_{number}", "event_type": event_type, "execution_id": execution_id}
    if parent:
        event["parent_execution_id"] = parent
    if reason_code:
        event["payload"] = {"reason_code": reason_code}
    return event


_ROOT_FAILED = [_ev(1, "execution_started", "R"), _ev(2, "execution_failed", "R", reason_code="governance_unavailable")]
_CHILD_COMPLETED = [_ev(3, "execution_started", "C", parent="R"), _ev(4, "execution_completed", "C")]


def test_the_stored_lineage_check_passes_a_root_that_failed_closed() -> None:
    assert fail_closed_lineage_problems(_ROOT_FAILED, ended_after_stop=()) == []
    assert fail_closed_lineage_problems(iter(_ROOT_FAILED + _CHILD_COMPLETED), ended_after_stop=()) == []


@pytest.mark.parametrize(
    ("events", "ended_after_stop", "message"),
    [
        # S4, S10: a listed execution with no events
        (_ROOT_FAILED, ["C-missing"], "'C-missing' is listed in ended_after_stop but has no events"),
        (_ROOT_FAILED, ["C"], "'C' is listed in ended_after_stop but has no events"),
        # S5: a terminal for an execution that never started, not listed
        (_ROOT_FAILED + [_ev(5, "execution_completed", "X")], (), "which never started"),
        (_ROOT_FAILED + [_ev(5, "execution_completed", "X")], (), "has events but no execution_started"),
        # S6: the child ended after the stop without governance_unavailable
        (_ROOT_FAILED + _CHILD_COMPLETED, ["C"], "execution root/0 ended with execution_completed"),
        # S7: a second root
        (
            _ROOT_FAILED + [_ev(6, "execution_started", "R2"), _ev(7, "execution_completed", "R2")],
            (),
            "2 root executions (root, root~1), not exactly one",
        ),
        # S8: a second execution_started for the root
        (_ROOT_FAILED + [_ev(8, "execution_started", "R")], (), "root has 2 execution_started events"),
        # S9: events that are not objects
        (_ROOT_FAILED + ["junk", None], (), "an event is not an object (str)"),
        (_ROOT_FAILED + ["junk", None], (), "an event is not an object (NoneType)"),
    ],
)
def test_the_stored_lineage_check_negative_controls(events: List[Any], ended_after_stop: Any, message: str) -> None:
    problems = fail_closed_lineage_problems(events, ended_after_stop=ended_after_stop)
    assert any(message in p for p in problems), problems


def test_the_stored_lineage_check_needs_ended_after_stop() -> None:
    with pytest.raises(TypeError):
        fail_closed_lineage_problems(_ROOT_FAILED)  # type: ignore[call-arg]
    # S11: one string is not a list of ids
    with pytest.raises(TypeError, match="not one string"):
        fail_closed_lineage_problems(_ROOT_FAILED + _CHILD_COMPLETED, ended_after_stop="C")


def test_fail_closed_refuses_a_second_root_before_the_stop(recordings: List[Recording]) -> None:
    # B2: a second root that started and completed before the stop.
    recording = _closed_after_allowed_call(recordings)
    extra = PublishRecord(
        1,
        [_ev(91, "execution_started", "R2"), _ev(92, "execution_completed", "R2")],
        result=True,
    )
    recording.steps[1].publishes.append(extra)
    recording.publishes.append(extra)
    problems = "\n".join(_fc(recording))
    assert "2 root executions" in problems
    assert "the run tree is ['root', 'root~1']" in problems


def test_fail_closed_checks_the_run_tree(recordings: List[Recording]) -> None:
    # The stop comes before the spawn: the sub-agent may be absent ...
    assert _fc(_closed_after_allowed_call(recordings)) == []
    # ... but a stop after the spawn needs it.
    recording = _closed_after_allowed_call(recordings)
    problems = fail_closed_problems(recording, stopped_after=StepKind.SPAWN)
    assert any("the run tree is ['root'], expected ['root', 'root/0']" in p for p in problems), problems


def test_compare_has_no_public_expected_switch() -> None:
    import inspect

    from watchlight_core_testing.compat import assert_same

    assert list(inspect.signature(compare).parameters) == ["left", "right"]
    assert list(inspect.signature(assert_same).parameters) == ["left", "right"]


def test_the_langchain_adapter_declares_that_it_calls_a_model(recordings: List[Recording]) -> None:
    assert LangChainAdapter.calls_model is True
    assert all(r.calls_model is True for r in recordings)


def test_compare_needs_the_same_calls_model(recordings: List[Recording]) -> None:
    right = _copy(recordings[1])
    right.calls_model = False
    assert "calls_model differs: left True, right False" in _problems(recordings[0], right)


def test_fail_closed_needs_exactly_one_terminal_event(recordings: List[Recording]) -> None:
    recording = _closed_after_allowed_call(recordings)
    second = copy.deepcopy(recording.publishes[-1].events[0])
    second["event_id"] = "evt_00000000-0000-4000-8000-0000000000fe"
    recording.publishes[-1].events.append(second)
    assert any("has 2 terminal events" in p for p in _fc(recording))
    recording.publishes[-1].events.clear()
    assert any("has 0 terminal events" in p for p in _fc(recording))


def test_fail_closed_needs_a_step_to_check(recordings: List[Recording]) -> None:
    assert fail_closed_problems(recordings[0], stopped_after=StepKind.END)
    assert fail_closed_problems(recordings[0], stopped_after="no_such_step")


def test_an_adapter_that_hides_its_model_turns_fails() -> None:
    class Hiding(LangChainAdapter):
        def model_turn_counter(self) -> Dict[str, int]:
            return {}

    recording = asyncio.run(
        run_scenario(Hiding(), InProcessClient(policies(), audit_path=None), step_timeout_s=30)
    )
    assert any("model turns {}, expected" in p for p in expectation_problems(recording))


def test_an_adapter_must_declare_whether_it_calls_a_model() -> None:
    class Undeclared(LangChainAdapter):
        calls_model = None  # type: ignore[assignment]

    with pytest.raises(TypeError, match="calls_model"):
        asyncio.run(run_scenario(Undeclared(), InProcessClient(policies(), audit_path=None)))


def test_a_call_that_answers_false_on_one_leg_fails(recordings: List[Recording]) -> None:
    class AnswersFalse:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def __getattr__(self, name: str) -> Any:
            attribute = getattr(self.inner, name)
            if name != "complete_session":
                return attribute

            async def call(*args: Any, **kwargs: Any) -> bool:
                await attribute(*args, **kwargs)
                return False

            return call

    right = asyncio.run(
        run_scenario(LangChainAdapter(), AnswersFalse(InProcessClient(policies(), audit_path=None)), step_timeout_s=30)
    )
    assert ("complete_session", "false") in right.steps[-1].calls
    assert "calls differs" in _problems(recordings[0], right)


@pytest.mark.parametrize(("value", "name"), [(None, "none"), (False, "false"), (True, "ok"), ({}, "ok"), (0, "ok")])
def test_result_class(value: Any, name: str) -> None:
    assert result_class(value) == name


def test_every_recorded_call_is_a_coroutine_on_the_networked_client(recordings: List[Recording]) -> None:
    # The recorder records a call when it is a coroutine method, so every
    # call the in-process leg recorded is recorded on the networked leg too.
    import inspect

    from watchlight_core import ApdpClient

    names = {name for s in [recordings[0].outside, *recordings[0].steps] for name, _ in s.calls}
    assert names
    for name in sorted(names):
        assert inspect.iscoroutinefunction(getattr(ApdpClient, name, None)), name


def test_a_different_number_of_model_turns_fails(recordings: List[Recording]) -> None:
    right = _copy(recordings[0])
    right.steps[STEP[StepKind.DENIED_CALL]].model_turns = {"root": 2}
    assert "model_turns differs" in _problems(recordings[0], right)


# ── the README's examples run as written ────────────────────────────────


def _readme_blocks() -> List[str]:
    import pathlib
    import re

    readme = (pathlib.Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Cross-backend conformance", 1)[1].split("\n## ", 1)[0]
    return re.findall(r"```python\n(.*?)```", section, re.S)


def test_the_readme_has_its_three_examples() -> None:
    assert len(_readme_blocks()) == 3


def test_the_readme_intent_rows_example_runs(tmp_path: Any) -> None:
    script = tmp_path / "readme_intent_example.py"
    script.write_text(_readme_blocks()[1], encoding="utf-8")
    namespace = runpy.run_path(str(script), run_name="__readme__")
    assert namespace["results"]["financial_with_justification"] == ("deny", "approval_unavailable")


def test_the_readme_langchain_example_runs(tmp_path: Any) -> None:
    script = tmp_path / "readme_langchain_example.py"
    script.write_text(_readme_blocks()[0], encoding="utf-8")
    namespace = runpy.run_path(str(script), run_name="__readme__")
    namespace["test_langchain_decides_the_same_on_every_run"]()


def test_the_readme_adapter_example_runs(tmp_path: Any, capsys: pytest.CaptureFixture) -> None:
    script = tmp_path / "readme_adapter_example.py"
    script.write_text(_readme_blocks()[2], encoding="utf-8")
    runpy.run_path(str(script), run_name="__readme__")
    assert capsys.readouterr().out.splitlines() == [
        "root_start allow {}",
        "allowed_call allow {'search_docs': 1}",
        "denied_call deny {}",
        "spawn allow {}",
        "child_allowed_call allow {'search_docs': 1}",
        "child_out_of_scope deny {}",
        "end allow {}",
    ]


# ─── The greenfield intent rows ──────────────────────────────────────

IN_PROCESS_ROWS = {
    "undeclared_call": ("deny", "policy"),
    "undeclared_write": ("deny", "policy"),
    "declared_call": ("allow", None),
    "declared_write": ("allow", None),
    "sensitive_without_justification": ("deny", "policy"),
    "financial_with_justification": ("deny", "approval_unavailable"),
    "child_of_declaring_parent": ("deny", "policy"),
    "child_of_undeclared_parent": ("deny", "policy"),
    "child_declares_itself": ("deny", "policy"),
    "child_financial_with_justification": ("deny", "approval_unavailable"),
    "child_sensitive_without_justification": ("deny", "policy"),
}


def _intent_rows(policy_set=None) -> Dict[str, Any]:
    from watchlight_core_testing.compat import intent_policies, run_intent_rows

    chosen = intent_policies() if policy_set is None else policy_set
    return asyncio.run(run_intent_rows(InProcessClient(chosen, audit_path=None)))


def _networked_view(in_process: Dict[str, Any]) -> Dict[str, Any]:
    """What a networked leg that matches the rows returns."""
    return dict(
        in_process,
        financial_with_justification=("needs_approval", None),
        child_financial_with_justification=("needs_approval", None),
    )


def test_the_intent_rows_match_on_the_in_process_leg() -> None:
    from watchlight_core_testing.compat import intent_row_problems

    results = _intent_rows()
    assert results == IN_PROCESS_ROWS
    assert intent_row_problems(results, "in_process") == []
    assert intent_row_problems(results, "networked") != []


def test_the_networked_view_compares_clean_with_the_in_process_leg() -> None:
    from watchlight_core_testing.compat import compare_intent_rows, intent_row_problems

    in_process = _intent_rows()
    networked = _networked_view(in_process)
    assert intent_row_problems(networked, "networked") == []
    assert compare_intent_rows(networked, in_process) == []


def test_without_the_greenfield_policy_only_validation_refuses() -> None:
    """Row h (``undeclared_write``) is refused by the greenfield policy and
    nothing else: without it, the same call is allowed."""
    from watchlight_core_testing.compat import intent_policies

    without = [p for p in intent_policies() if p["name"] != "compat-greenfield"]
    assert len(without) == len(intent_policies()) - 1
    results = _intent_rows(without)
    assert results == {
        "undeclared_call": ("allow", None),
        "undeclared_write": ("allow", None),
        "declared_call": ("allow", None),
        "declared_write": ("allow", None),
        "sensitive_without_justification": ("deny", "policy"),
        "financial_with_justification": ("deny", "approval_unavailable"),
        "child_of_declaring_parent": ("allow", None),
        "child_of_undeclared_parent": ("allow", None),
        "child_declares_itself": ("allow", None),
        "child_financial_with_justification": ("deny", "approval_unavailable"),
        "child_sensitive_without_justification": ("deny", "policy"),
    }


def test_a_differing_intent_row_fails() -> None:
    from watchlight_core_testing.compat import compare_intent_rows

    in_process = _intent_rows()
    networked = dict(_networked_view(in_process), undeclared_call=("allow", None))
    problems = compare_intent_rows(networked, in_process)
    assert any(p.startswith("undeclared_call:") for p in problems)
    assert any(p.startswith("networked: undeclared_call") for p in problems)


def test_the_leg_exceptions_are_one_typed_equivalence() -> None:
    from watchlight_core_testing.compat import (
        APPROVAL_EQUIVALENCE,
        INTENT_ROWS,
        LEG_EXCEPTIONS,
        LegEquivalence,
    )

    assert LEG_EXCEPTIONS == (APPROVAL_EQUIVALENCE,)
    assert isinstance(APPROVAL_EQUIVALENCE, LegEquivalence)
    assert APPROVAL_EQUIVALENCE.networked == ("needs_approval", None)
    assert APPROVAL_EQUIVALENCE.in_process == ("deny", "approval_unavailable")
    # It applies wherever the pair occurs: rows e and f today.
    assert sorted(r.name for r in INTENT_ROWS if r.expected == APPROVAL_EQUIVALENCE.networked) == [
        "child_financial_with_justification",
        "financial_with_justification",
    ]


def test_the_equivalence_excuses_only_its_exact_pair() -> None:
    from watchlight_core_testing.compat import legs_equivalent

    assert legs_equivalent(("needs_approval", None), ("deny", "approval_unavailable"))
    assert legs_equivalent(("deny", "policy"), ("deny", "policy"))
    for networked_value, in_process_value in [
        (("deny", "approval_unavailable"), ("needs_approval", None)),
        (("needs_approval", None), ("deny", "policy")),
        (("needs_approval", None), ("deny", None)),
        (("needs_approval", None), ("deny", "unreachable")),
        (("needs_approval", None), ("allow", None)),
        (("allow", None), ("deny", "approval_unavailable")),
        (("deny", "policy"), ("deny", "approval_unavailable")),
        (None, ("deny", "approval_unavailable")),
    ]:
        assert not legs_equivalent(networked_value, in_process_value), (networked_value, in_process_value)


@pytest.mark.parametrize(
    "row",
    [
        "undeclared_call", "undeclared_write", "declared_call", "declared_write",
        "sensitive_without_justification", "child_of_declaring_parent",
        "child_of_undeclared_parent", "child_declares_itself",
        "child_sensitive_without_justification",
    ],
)
def test_the_equivalence_never_excuses_another_row(row: str) -> None:
    """The pair compares equal between the legs on any row, but a row whose
    expected result is not ``needs_approval`` still fails its expectation."""
    from watchlight_core_testing.compat import APPROVAL_EQUIVALENCE, compare_intent_rows

    in_process = dict(_intent_rows(), **{row: APPROVAL_EQUIVALENCE.in_process})
    networked = dict(_networked_view(_intent_rows()), **{row: APPROVAL_EQUIVALENCE.networked})
    problems = compare_intent_rows(networked, in_process)
    assert any(p.startswith(f"networked: {row}:") for p in problems)
    assert any(p.startswith(f"in process: {row}:") for p in problems)


@pytest.mark.parametrize(
    "row", ["financial_with_justification", "child_financial_with_justification"]
)
def test_an_approval_row_must_differ_by_exactly_the_pair(row: str) -> None:
    from watchlight_core_testing.compat import compare_intent_rows

    in_process = _intent_rows()
    for networked_value, in_process_value in [
        (("needs_approval", None), ("deny", "policy")),
        (("allow", None), ("deny", "approval_unavailable")),
        (("deny", "approval_unavailable"), ("needs_approval", None)),
    ]:
        problems = compare_intent_rows(
            dict(_networked_view(in_process), **{row: networked_value}),
            dict(in_process, **{row: in_process_value}),
        )
        assert any(p.startswith(f"{row}:") for p in problems), (networked_value, in_process_value)


def test_an_unknown_leg_is_refused() -> None:
    from watchlight_core_testing.compat import INTENT_ROWS
    from watchlight_core_testing.compat.intent import expected_result

    with pytest.raises(ValueError):
        expected_result(INTENT_ROWS[0], "other")


def test_the_greenfield_policy_is_the_rendered_sample() -> None:
    from watchlight_core import GOVERNANCE_ACTIONS, greenfield_require_declared_policy
    from watchlight_core_testing.compat import GREENFIELD_POLICY

    assert GREENFIELD_POLICY == greenfield_require_declared_policy()
    assert '@id("greenfield-require-declared-intent")' in GREENFIELD_POLICY
    for action in GOVERNANCE_ACTIONS:
        assert f'Action::"{action}"' in GREENFIELD_POLICY


def test_the_greenfield_policy_never_refuses_the_spawn() -> None:
    """``spawn_subagent`` is a governance action the policy leaves alone:
    under it, a run that never declared still starts its sub-agent, and only
    the sub-agent's tool call is refused. The in-process spawn is decided by
    the scope check, not by Cedar, so the exemption is also checked on the
    policy text itself."""
    from watchlight_core_testing.compat import GREENFIELD_POLICY
    from watchlight_core_testing.compat.intent import INTENT_ROWS, _child_row

    assert 'Action::"spawn_subagent"' in GREENFIELD_POLICY
    row = next(r for r in INTENT_ROWS if r.name == "child_of_undeclared_parent")
    backend = InProcessClient(_policies_with_greenfield(), audit_path=None)
    spawned: List[Any] = []
    original = backend.spawn_subagent

    async def spy(parent: Any, request: Any) -> Any:
        response = await original(parent, request)
        spawned.append(response)
        return response

    backend.spawn_subagent = spy  # type: ignore[method-assign]
    results: Dict[str, Any] = {}
    asyncio.run(_child_row(backend, row, results))
    assert len(spawned) == 1 and spawned[0].get("child_run")
    assert results == {"child_of_undeclared_parent": ("deny", "policy")}


def _policies_with_greenfield() -> List[Dict[str, str]]:
    from watchlight_core_testing.compat import intent_policies

    return intent_policies()


def test_every_sub_agent_row_is_absent_in_process() -> None:
    from watchlight_core_testing.compat import intent_policies, run_intent_rows

    observed: Dict[str, Any] = {}
    asyncio.run(run_intent_rows(InProcessClient(intent_policies(), audit_path=None), observed))
    assert observed["declared_call"] == "declared"
    assert observed["undeclared_call"] == "absent"
    for row in ("child_of_declaring_parent", "child_of_undeclared_parent", "child_declares_itself"):
        assert observed[row] == "absent", row


def test_a_provenance_difference_is_reported_not_gated() -> None:
    from watchlight_core_testing.compat import compare_intent_rows_report, intent_policies, run_intent_rows

    observed: Dict[str, Any] = {}
    in_process = asyncio.run(
        run_intent_rows(InProcessClient(intent_policies(), audit_path=None), observed)
    )
    networked_observed = dict(observed, child_of_declaring_parent="plugin_derived")
    report = compare_intent_rows_report(
        _networked_view(in_process), in_process, networked_observed, observed
    )
    assert report.problems == []
    expected = (
        "child_of_declaring_parent: intent_provenance plugin_derived networked, "
        "absent in process (reported, not gated)"
    )
    assert report.reported_not_gated == [expected]


def test_a_decision_difference_still_gates_in_the_report() -> None:
    from watchlight_core_testing.compat import compare_intent_rows_report

    in_process = _intent_rows()
    networked = dict(_networked_view(in_process), child_of_declaring_parent=("allow", None))
    report = compare_intent_rows_report(networked, in_process)
    assert any(p.startswith("child_of_declaring_parent:") for p in report.problems)
    assert report.reported_not_gated == []


def test_approval_unavailable_is_not_a_halt() -> None:
    """The fail-closed check treats only ``unreachable`` as governance being
    unavailable; an ``approval_unavailable`` Deny is an answer."""
    from watchlight_core_testing.compat.compare import _refused_unreachable
    from watchlight_core_testing.compat.recorder import Decision, StepRecord

    def step(refusal: str) -> StepRecord:
        return StepRecord(index=1, kind="allowed_call",
                          decisions=[Decision("authorize", "deny", refusal, None)])

    assert _refused_unreachable(step("unreachable")) is True
    assert _refused_unreachable(step("approval_unavailable")) is False
    assert _refused_unreachable(step("policy")) is False
