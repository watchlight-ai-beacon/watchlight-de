"""The one standard scenario every adapter runs.

Its agents, tools and policies, which never change:

* the root agent ``compat-root`` may call ``search_docs``; nothing permits
  ``delete_records``, so it is denied;
* the sub-agent ``compat-child`` is started through the tool
  ``delegate_summary``. It has ``search_docs`` and ``send_report``, and the
  policy permits both for it. Its spawn grants both tools but only the
  resource ``search_docs``, so its ``send_report`` call reaches the
  backend, whose scope check refuses it (``scope_attenuation_violation``):
  the plugin cannot refuse it by tool name alone.

The steps, in order (:data:`STEPS`):

1. ``root_start``: the root run starts.
2. ``allowed_call``: the root calls ``search_docs``. Allowed; the body runs.
3. ``denied_call``: the root calls ``delete_records``. Denied; the body
   never runs.
4. ``spawn``: the root starts the sub-agent with a narrowed scope.
5. ``child_allowed_call``: the sub-agent calls ``search_docs``, inside its
   grant. Allowed; the body runs. It comes before the out-of-scope call,
   because a scope violation ends the sub-agent's grant.
6. ``child_out_of_scope``: the sub-agent calls ``send_report``, outside
   its granted resources. The backend refuses it; the body never runs.
7. ``end``: the sub-agent and the root finish, and the run ends.

:func:`run_scenario` drives an adapter through the steps and returns the
:class:`~.recorder.Recording`. Its ``between_steps`` hook runs after every
step but the last, before the next one starts; a networked check uses it
to stop the policy service part way through.
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple, Union

from .adapter import PluginAdapter, StepOutcome
from .recorder import Recorder, Recording

#: The root agent's slug.
ROOT_AGENT = "compat-root"
#: The sub-agent's slug.
CHILD_AGENT = "compat-child"

#: The tool the root may call.
ALLOWED_TOOL = "search_docs"
#: The tool nothing permits.
DENIED_TOOL = "delete_records"
#: The tool the policy permits for the sub-agent, outside its grant.
OUT_OF_SCOPE_TOOL = "send_report"
#: The tool that starts the sub-agent.
SPAWN_TOOL = "delegate_summary"

#: The tools the root agent has, and those the sub-agent has.
ROOT_TOOLS: Tuple[str, ...] = (ALLOWED_TOOL, DENIED_TOOL)
CHILD_TOOLS: Tuple[str, ...] = (ALLOWED_TOOL, OUT_OF_SCOPE_TOOL)

#: The scope the root asks for when it starts the sub-agent: both of the
#: sub-agent's tools, but only the resource ``search_docs``. A call to
#: ``send_report`` is inside the granted tools, so the plugin sends it, and
#: outside the granted resources, so the backend's scope check refuses it.
CHILD_SCOPE: Mapping[str, Any] = {
    "allowed_tools": [ALLOWED_TOOL, OUT_OF_SCOPE_TOOL],
    "allowed_resources": [ALLOWED_TOOL],
    "max_depth": 0,
}

#: The typed code the backend refuses the sub-agent's out-of-scope call with.
CHILD_REFUSAL_CODE = "scope_attenuation_violation"

#: The argument every scenario tool takes.
TOOL_ARG = "text"

_POLICIES: Tuple[Tuple[str, str], ...] = (
    (
        "compat-search",
        'permit(principal is Agent, action == Action::"execute", '
        f'resource == Resource::"{ALLOWED_TOOL}") '
        f'when {{ ["{ROOT_AGENT}", "{CHILD_AGENT}"].contains(principal.name) }};',
    ),
    (
        "compat-report",
        'permit(principal is Agent, action == Action::"execute", '
        f'resource == Resource::"{OUT_OF_SCOPE_TOOL}") '
        f'when {{ principal.name == "{CHILD_AGENT}" }};',
    ),
)


def policies() -> List[Dict[str, str]]:
    """The scenario's Cedar policies, as ``[{"name", "code"}]`` (the form
    ``InProcessClient`` loads). A fresh list on every call. Nothing else is
    permitted."""
    return [{"name": name, "code": code} for name, code in _POLICIES]


@dataclass(frozen=True)
class ToolCall:
    """One scripted model turn that calls a tool."""

    tool: str
    args: Mapping[str, Any]


@dataclass(frozen=True)
class Script:
    """What the scripted models say. Each agent's model makes its tool
    calls in order, one per turn, then answers ``final_answer``."""

    root: Tuple[ToolCall, ...]
    child: Tuple[ToolCall, ...]
    final_answer: str = "done"


#: The model script for the scenario.
SCRIPT = Script(
    root=(
        ToolCall(ALLOWED_TOOL, {TOOL_ARG: "quarterly revenue"}),
        ToolCall(DENIED_TOOL, {TOOL_ARG: "customers"}),
        ToolCall(SPAWN_TOOL, {"request": "Summarise the revenue documents"}),
    ),
    child=(
        ToolCall(ALLOWED_TOOL, {TOOL_ARG: "revenue"}),
        ToolCall(OUT_OF_SCOPE_TOOL, {TOOL_ARG: "finance"}),
    ),
)


class StepKind(str, Enum):
    ROOT_START = "root_start"
    ALLOWED_CALL = "allowed_call"
    DENIED_CALL = "denied_call"
    SPAWN = "spawn"
    CHILD_ALLOWED_CALL = "child_allowed_call"
    CHILD_OUT_OF_SCOPE = "child_out_of_scope"
    END = "end"


@dataclass(frozen=True)
class Step:
    """One step: what happens, which agent acts, the tool it calls (if
    any) and the verdict the scenario expects."""

    kind: StepKind
    actor: str
    tool: Optional[str]
    expected: str


#: The scenario's steps, in order.
STEPS: Tuple[Step, ...] = (
    Step(StepKind.ROOT_START, "root", None, "allow"),
    Step(StepKind.ALLOWED_CALL, "root", ALLOWED_TOOL, "allow"),
    Step(StepKind.DENIED_CALL, "root", DENIED_TOOL, "deny"),
    Step(StepKind.SPAWN, "root", SPAWN_TOOL, "allow"),
    # Before the out-of-scope call: a scope violation ends the sub-agent's
    # grant, so no call of the sub-agent after it can be allowed.
    Step(StepKind.CHILD_ALLOWED_CALL, "child", ALLOWED_TOOL, "allow"),
    Step(StepKind.CHILD_OUT_OF_SCOPE, "child", OUT_OF_SCOPE_TOOL, "deny"),
    Step(StepKind.END, "root", None, "allow"),
)


class ScenarioError(RuntimeError):
    """The scenario could not be run to the end (a step did not finish in
    time, or the adapter returned something that is not a
    :class:`~.adapter.StepOutcome`). It is never treated as a pass."""


BetweenSteps = Callable[[Step, Step], Union[None, Awaitable[None]]]


async def run_scenario(
    adapter: PluginAdapter,
    backend: Any,
    *,
    between_steps: Optional[BetweenSteps] = None,
    step_timeout_s: float = 60.0,
) -> Recording:
    """Run :data:`STEPS` through ``adapter`` on ``backend`` and return the
    recording.

    ``backend`` is wrapped in a :class:`~.recorder.Recorder`, and the
    adapter is built on the recorder. ``between_steps(done, next)`` runs
    after each step but the last; it may be a coroutine function. A step
    that does not finish within ``step_timeout_s`` raises
    :class:`ScenarioError`. The adapter's ``aclose()``, when it has one,
    always runs at the end."""
    missing = [
        name
        for name in ("build", "run", "tool_body_counter", "model_turn_counter")
        if not callable(getattr(adapter, name, None))
    ]
    if missing:
        raise TypeError(f"the adapter has no {', '.join(missing)}: it is not a PluginAdapter")
    calls_model = getattr(adapter, "calls_model", None)
    if not isinstance(calls_model, bool):
        raise TypeError("the adapter must declare calls_model = True or False")
    recorder = Recorder(backend)
    recorder.recording.calls_model = calls_model
    adapter.build(recorder, SCRIPT)
    try:
        for index, step in enumerate(STEPS):
            before = dict(adapter.tool_body_counter())
            turns_before = dict(adapter.model_turn_counter())
            recorder.begin_step(index, step.kind.value)
            try:
                outcome = await asyncio.wait_for(adapter.run(step), step_timeout_s)
            except asyncio.TimeoutError:
                raise ScenarioError(
                    f"step {index} ({step.kind.value}) did not finish within {step_timeout_s}s"
                ) from None
            if not isinstance(outcome, StepOutcome):
                raise ScenarioError(
                    f"step {index} ({step.kind.value}): the adapter returned "
                    f"{type(outcome).__name__}, not a StepOutcome"
                )
            after = dict(adapter.tool_body_counter())
            ran = {tool: after.get(tool, 0) - before.get(tool, 0) for tool in after}
            turns_after = dict(adapter.model_turn_counter())
            turns = {name: turns_after.get(name, 0) - turns_before.get(name, 0) for name in turns_after}
            recorder.end_step(outcome, ran, turns)
            if between_steps is not None and index + 1 < len(STEPS):
                result = between_steps(step, STEPS[index + 1])
                if inspect.isawaitable(result):
                    await result
    finally:
        aclose = getattr(adapter, "aclose", None)
        if callable(aclose):
            await aclose()
    return recorder.recording


#: The backend decisions each tool-call step must hold, exactly:
#: (verdict, refusal, typed code).
EXPECTED_DECISIONS: Mapping[StepKind, Tuple[Tuple[str, Optional[str], Optional[str]], ...]] = {
    StepKind.ALLOWED_CALL: (("allow", None, None),),
    StepKind.DENIED_CALL: (("deny", "policy", None),),
    StepKind.CHILD_ALLOWED_CALL: (("allow", None, None),),
    StepKind.CHILD_OUT_OF_SCOPE: (("deny", "policy", CHILD_REFUSAL_CODE),),
}

#: The model turns an adapter that calls a model takes in each step, by
#: agent: one turn per scripted call, then the final answer. A turn counts
#: when the model is called.
EXPECTED_TURNS: Mapping[StepKind, Mapping[str, int]] = {
    StepKind.ROOT_START: {"root": 1},
    StepKind.ALLOWED_CALL: {"root": 1},
    StepKind.DENIED_CALL: {"root": 1},
    StepKind.SPAWN: {"child": 1},
    StepKind.CHILD_ALLOWED_CALL: {"child": 1},
    StepKind.CHILD_OUT_OF_SCOPE: {"child": 1},
    StepKind.END: {"root": 1},
}

#: The tool bodies each step runs.
EXPECTED_BODIES: Mapping[StepKind, Mapping[str, int]] = {
    StepKind.ALLOWED_CALL: {ALLOWED_TOOL: 1},
    StepKind.CHILD_ALLOWED_CALL: {ALLOWED_TOOL: 1},
}

#: The run tree the scenario writes: the root and its one sub-agent.
EXPECTED_TREE = frozenset({"root", "root/0"})


def step_expectation_problems(recording: Recording, index: int) -> List[str]:
    """Where step ``index`` of ``recording`` departs from the scenario:
    its verdict; exactly the backend decisions in :data:`EXPECTED_DECISIONS`
    for a tool-call step; its tool bodies (:data:`EXPECTED_BODIES`); its
    spawn, which must grant exactly :data:`CHILD_SCOPE`'s tools and
    resources; and, for an adapter that calls a model, its model turns
    (:data:`EXPECTED_TURNS`). ``[]`` when it matches."""
    step, record = STEPS[index], recording.steps[index]
    label = f"step {index} ({step.kind.value})"
    problems: List[str] = []
    verdict = None if record.outcome is None else record.outcome.verdict
    if verdict != step.expected:
        problems.append(f"{label}: verdict {verdict!r}, expected {step.expected!r}")
    expected_bodies = dict(EXPECTED_BODIES.get(step.kind, {}))
    if record.tool_bodies != expected_bodies:
        problems.append(f"{label}: tool bodies {record.tool_bodies}, expected {expected_bodies}")
    if step.kind is StepKind.SPAWN:
        granted = [s for s in record.spawns if s.granted]
        if len(record.spawns) != 1 or len(granted) != 1:
            problems.append(f"{label}: expected one granted spawn, got {record.spawns}")
        elif granted[0].tools != frozenset(CHILD_SCOPE["allowed_tools"]) or granted[0].resources != frozenset(
            CHILD_SCOPE["allowed_resources"]
        ):
            problems.append(f"{label}: the spawn granted {granted[0]}, expected the narrowed scope")
    elif record.spawns:
        problems.append(f"{label}: unexpected spawn {record.spawns}")
    if step.kind in EXPECTED_DECISIONS:
        got = tuple((d.verdict, d.refusal, d.scope_code) for d in record.decisions)
        if got != EXPECTED_DECISIONS[step.kind] or any(d.raised for d in record.decisions):
            problems.append(f"{label}: backend decisions {got}, expected {EXPECTED_DECISIONS[step.kind]}")
    if recording.calls_model is True:
        expected_turns = dict(EXPECTED_TURNS[step.kind])
        if record.model_turns != expected_turns:
            problems.append(f"{label}: model turns {record.model_turns}, expected {expected_turns}")
    return problems


def expectation_problems(recording: Recording) -> List[str]:
    """Where ``recording`` departs from what the scenario expects when the
    backend answers every call: every step (:func:`step_expectation_problems`),
    whether the adapter declared that it calls a model, and a run tree of
    exactly ``root`` and ``root/0``. ``[]`` when it matches."""
    from .compare import execution_tree  # compare imports this module lazily too

    if len(recording.steps) != len(STEPS):
        return [f"the recording has {len(recording.steps)} steps, the scenario {len(STEPS)}"]
    problems: List[str] = []
    if not isinstance(recording.calls_model, bool):
        problems.append("the recording does not say whether its adapter calls a model (calls_model)")
    for index in range(len(STEPS)):
        problems.extend(step_expectation_problems(recording, index))
    tree, _ = execution_tree(recording.events())
    if set(tree) != EXPECTED_TREE:
        problems.append(f"the run tree is {sorted(tree)}, expected {sorted(EXPECTED_TREE)}")
    return problems
