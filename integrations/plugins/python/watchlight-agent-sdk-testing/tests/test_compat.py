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
    assert_same,
    compare,
    expectation_problems,
    policies,
    recording_problems,
    run_scenario,
)
from watchlight_core_testing.compat.adapters.langchain import LangChainAdapter
from watchlight_core_testing.compat.recorder import Decision, scope_code_of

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
    assert spawn.granted and spawn.tools == {"search_docs"} and spawn.resources == {"search_docs"}
    child = recording.steps[STEP[StepKind.CHILD_OUT_OF_SCOPE]]
    assert child.outcome == StepOutcome("deny") and child.tool_bodies == {}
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
    step.spawns[0] = dataclasses.replace(step.spawns[0], tools=frozenset({"search_docs", "send_report"}))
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
    assert recording_problems(recorder.recording)[0].startswith("publish_events call 0 (in step 0) was refused")


def test_the_recorder_records_and_raises_a_failing_publish() -> None:
    recorder = Recorder(_Backend(ConnectionError("down")))
    with pytest.raises(ConnectionError):
        asyncio.run(recorder.publish_events(None, [{"event_type": "x"}]))
    assert recorder.recording.publishes[0].raised == "ConnectionError"
    assert "raised ConnectionError" in recording_problems(recorder.recording)[0]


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
        ({"decision": "Deny", "details": {"reason_code": "not_a_scope_code"}}, None),
    ],
)
def test_scope_code_of(answer: Dict[str, Any], code: Any) -> None:
    assert scope_code_of(answer) == code


def test_a_step_outcome_refuses_an_unknown_verdict() -> None:
    with pytest.raises(ValueError):
        StepOutcome("maybe")


# ── the README's examples run as written ────────────────────────────────


def _readme_blocks() -> List[str]:
    import pathlib
    import re

    readme = (pathlib.Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Cross-backend conformance", 1)[1].split("\n## ", 1)[0]
    return re.findall(r"```python\n(.*?)```", section, re.S)


def test_the_readme_has_both_examples() -> None:
    assert len(_readme_blocks()) == 2


def test_the_readme_langchain_example_runs(tmp_path: Any) -> None:
    script = tmp_path / "readme_langchain_example.py"
    script.write_text(_readme_blocks()[0], encoding="utf-8")
    namespace = runpy.run_path(str(script), run_name="__readme__")
    namespace["test_langchain_decides_the_same_on_every_run"]()


def test_the_readme_adapter_example_runs(tmp_path: Any, capsys: pytest.CaptureFixture) -> None:
    script = tmp_path / "readme_adapter_example.py"
    script.write_text(_readme_blocks()[1], encoding="utf-8")
    runpy.run_path(str(script), run_name="__readme__")
    assert capsys.readouterr().out.splitlines() == [
        "root_start allow {}",
        "allowed_call allow {'search_docs': 1}",
        "denied_call deny {}",
        "spawn allow {}",
        "child_out_of_scope deny {}",
        "end allow {}",
    ]
