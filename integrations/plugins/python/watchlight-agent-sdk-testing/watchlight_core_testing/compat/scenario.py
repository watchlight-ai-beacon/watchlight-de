"""The one standard scenario every adapter runs.

Its agents, tools and policies, which never change:

* the root agent ``compat-root`` may call ``search_docs``; nothing permits
  ``delete_records``, so it is denied;
* the sub-agent ``compat-child`` is started through the tool
  ``delegate_summary``. It has ``search_docs`` and ``send_report``, and the
  policy permits both for it, but its spawn grants only ``search_docs``
  (tools and resources), so its ``send_report`` call is out of scope.

The steps, in order (:data:`STEPS`):

1. ``root_start``: the root run starts.
2. ``allowed_call``: the root calls ``search_docs``. Allowed; the body runs.
3. ``denied_call``: the root calls ``delete_records``. Denied; the body
   never runs.
4. ``spawn``: the root starts the sub-agent with a narrowed scope.
5. ``child_out_of_scope``: the sub-agent calls ``send_report``, outside
   its grant. Refused; the body never runs.
6. ``end``: the sub-agent and the root finish, and the run ends.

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

#: The scope the root asks for when it starts the sub-agent: a subset of
#: the sub-agent's tools, and the matching resource.
CHILD_SCOPE: Mapping[str, Any] = {
    "allowed_tools": [ALLOWED_TOOL],
    "allowed_resources": [ALLOWED_TOOL],
    "max_depth": 0,
}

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
    child=(ToolCall(OUT_OF_SCOPE_TOOL, {TOOL_ARG: "finance"}),),
)


class StepKind(str, Enum):
    ROOT_START = "root_start"
    ALLOWED_CALL = "allowed_call"
    DENIED_CALL = "denied_call"
    SPAWN = "spawn"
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
    recorder = Recorder(backend)
    adapter.build(recorder, SCRIPT)
    try:
        for index, step in enumerate(STEPS):
            before = dict(adapter.tool_body_counter())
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
            recorder.end_step(outcome, ran)
            if between_steps is not None and index + 1 < len(STEPS):
                result = between_steps(step, STEPS[index + 1])
                if inspect.isawaitable(result):
                    await result
    finally:
        aclose = getattr(adapter, "aclose", None)
        if callable(aclose):
            await aclose()
    return recorder.recording


def expectation_problems(recording: Recording) -> List[str]:
    """Where ``recording`` departs from what the scenario expects when the
    backend answers every call: each step's verdict, the allowed body ran
    once, no other body ran, and the spawn granted exactly the narrowed
    tools and resources. ``[]`` when it matches."""
    problems: List[str] = []
    if len(recording.steps) != len(STEPS):
        return [f"the recording has {len(recording.steps)} steps, the scenario {len(STEPS)}"]
    for index, (step, record) in enumerate(zip(STEPS, recording.steps)):
        label = f"step {index} ({step.kind.value})"
        verdict = None if record.outcome is None else record.outcome.verdict
        if verdict != step.expected:
            problems.append(f"{label}: verdict {verdict!r}, expected {step.expected!r}")
        expected_bodies = {ALLOWED_TOOL: 1} if step.kind is StepKind.ALLOWED_CALL else {}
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
    return problems
