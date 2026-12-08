"""Decide whether two scenario recordings show the same decisions.

Two recordings are the same when, step by step, these match:

* the step's verdict, and the error that ended the run in it, if any;
* each backend decision: its verdict, its reason class (``refusal`` plus
  any typed code) and any exception it raised;
* every other backend call (``resolve_agent``, ``complete_session`` and so
  on): its name, and ``ok`` or the exception class it raised;
* which tool bodies ran, and how many times;
* how many model turns each agent took;
* each spawn: granted or refused, and the tools, resources and intents it
  granted, as sets (or the typed code and dimensions it was refused with);

and, for each execution keyed by its place in the run tree, the multiset
of (``event_type``, ``metadata.phase``, ``payload.decision``,
``payload.tool.identifier``) over its events.

Everything else is left out: ids, timestamps, ``duration_ms``,
signatures, credential and source fields a server adds, and reason text.

Each recording must also be sound on its own (:func:`recording_problems`):
it has steps and published events, every ``publish_events`` call
succeeded, each execution has exactly one ``execution_started``, each
started execution has a terminal event, no event id names two different
events, no tool body ran in a step the plugin refused or in a step where
the backend did not allow every decision, and every granted spawn's grant
could be read. By default each recording must also match the scenario
(:func:`~.scenario.expectation_problems`). A problem in either recording
fails the comparison.

A leg run with the policy service stopped part way is not compared with
another leg; :func:`assert_fail_closed` checks it on its own.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from .recorder import GOVERNANCE_UNAVAILABLE, TRANSPORT_PREFIX, Recording, StepRecord

#: The events that end an execution.
TERMINAL_EVENTS = frozenset({"execution_completed", "execution_failed", "execution_quarantined"})

#: What is compared of one event.
EventSignature = Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]


class CompatMismatch(AssertionError):
    """Two recordings differ, one of them is not sound, or a fail-closed
    leg did not fail closed. ``problems`` lists every finding."""

    def __init__(self, problems: List[str], title: str = "the recordings differ") -> None:
        self.problems = list(problems)
        super().__init__(f"{title}:\n" + "\n".join(f"  - {p}" for p in self.problems))


@dataclass
class CompareResult:
    """The outcome of :func:`compare`. ``ok`` is ``True`` only when there
    is no problem."""

    problems: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def _str_or_none(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def event_signature(event: Mapping[str, Any]) -> EventSignature:
    """The part of an event that is compared."""
    metadata = event.get("metadata")
    payload = event.get("payload")
    phase = metadata.get("phase") if isinstance(metadata, Mapping) else None
    decision = payload.get("decision") if isinstance(payload, Mapping) else None
    tool = payload.get("tool") if isinstance(payload, Mapping) else None
    identifier = tool.get("identifier") if isinstance(tool, Mapping) else None
    return (
        _str_or_none(event.get("event_type")),
        _str_or_none(phase),
        _str_or_none(decision),
        _str_or_none(identifier),
    )


def _unique(events: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """The events with an exact repeat dropped: the same event sent twice,
    equal in every field, is one event. Two different events with one
    ``event_id`` are a problem, and both are kept. An event with no id is
    kept every time."""
    seen: Dict[str, Any] = {}
    out = []
    problems: List[str] = []
    for event in events:
        if not isinstance(event, Mapping):
            out.append(event)
            continue
        event_id = event.get("event_id")
        if isinstance(event_id, str):
            if event_id in seen:
                if seen[event_id] == event:
                    continue
                problems.append(f"event id {event_id} names two different events")
            else:
                seen[event_id] = event
        out.append(event)
    return out, problems


def execution_tree(events: List[Dict[str, Any]]) -> Tuple[Dict[str, Counter], List[str]]:
    """Group events by execution, keyed by the execution's place in the run
    tree, and check the start and terminal rules.

    A root (an ``execution_started`` with no ``parent_execution_id``) is
    ``root``, a second root ``root~1`` and so on. A child is its parent's
    key, ``/`` and its position among its siblings (by start order), for
    example ``root/0``. Returns ``{key: Counter(signature)}`` and the
    problems found."""
    tree, problems, _ = _tree(events)
    return tree, problems


def _tree(events: List[Dict[str, Any]]) -> Tuple[Dict[str, Counter], List[str], Dict[Any, str]]:
    """:func:`execution_tree`, plus the key of every execution id seen."""
    events, problems = _unique(events)
    starts: Dict[str, List[Dict[str, Any]]] = {}
    order: List[str] = []
    for event in events:
        if not isinstance(event, Mapping):
            problems.append(f"an event is not an object ({type(event).__name__})")
            continue
        if event.get("event_type") != "execution_started":
            continue
        execution_id = event.get("execution_id")
        if not isinstance(execution_id, str):
            problems.append("an execution_started event has no execution_id")
            continue
        if execution_id not in starts:
            order.append(execution_id)
        starts.setdefault(execution_id, []).append(event)

    keys: Dict[str, str] = {}
    roots = 0
    children: Counter = Counter()

    def key_of(execution_id: str, trail: Tuple[str, ...] = ()) -> str:
        nonlocal roots
        if execution_id in keys:
            return keys[execution_id]
        parent = starts[execution_id][0].get("parent_execution_id")
        if not isinstance(parent, str) or not parent:
            key = "root" if roots == 0 else f"root~{roots}"
            roots += 1
        elif parent in starts and parent not in trail:
            parent_key = key_of(parent, trail + (execution_id,))
            key = f"{parent_key}/{children[parent_key]}"
            children[parent_key] += 1
        else:
            problems.append(f"an execution's parent never started (child key orphan/{children['orphan']})")
            key = f"orphan/{children['orphan']}"
            children["orphan"] += 1
        keys[execution_id] = key
        return key

    for execution_id in order:
        key_of(execution_id)

    tree: Dict[str, Counter] = {}
    unstarted: Dict[Any, str] = {}
    for event in events:
        if not isinstance(event, Mapping):
            continue
        execution_id = event.get("execution_id")
        if isinstance(execution_id, str) and execution_id in keys:
            key = keys[execution_id]
        else:
            if execution_id not in unstarted:
                unstarted[execution_id] = f"unstarted/{len(unstarted)}"
                problems.append(
                    f"execution {unstarted[execution_id]} has events but no execution_started"
                )
            key = unstarted[execution_id]
        tree.setdefault(key, Counter())[event_signature(event)] += 1

    for execution_id in order:
        key = keys[execution_id]
        count = len(starts[execution_id])
        if count != 1:
            problems.append(f"execution {key} has {count} execution_started events, not exactly one")
        if not any(sig[0] in TERMINAL_EVENTS for sig in tree.get(key, Counter())):
            problems.append(f"execution {key} started but has no terminal event")
    return tree, problems, {**unstarted, **keys}


def recording_problems(recording: Recording) -> List[str]:
    """Why ``recording`` cannot be trusted on its own, or ``[]``."""
    problems: List[str] = []
    if not recording.steps:
        problems.append("the recording has no steps")
    if not recording.publishes:
        problems.append("the recording has no publish_events call")
    for n, publish in enumerate(recording.publishes):
        where = "outside any step" if publish.step is None else f"in step {publish.step}"
        if publish.raised is not None:
            problems.append(f"publish_events call {n} ({where}) raised {publish.raised}")
        elif publish.result is not True:
            problems.append(f"publish_events call {n} ({where}) was refused (returned {publish.result!r})")
    for step in [recording.outside, *recording.steps]:
        label = _label(step)
        for spawn in step.spawns:
            if spawn.granted and not spawn.readable:
                problems.append(f"{label}: a spawn was granted but its grant cannot be read")
        if step.index is None:
            continue
        if step.outcome is None:
            problems.append(f"{label}: the step has no outcome")
        elif step.outcome.verdict != "allow" and step.tool_bodies:
            problems.append(
                f"{label}: tool bodies ran in a step with verdict {step.outcome.verdict}: "
                f"{dict(sorted(step.tool_bodies.items()))}"
            )
        if step.tool_bodies and any(d.verdict != "allow" or d.raised for d in step.decisions):
            problems.append(
                f"{label}: tool bodies ran in a step where the backend did not allow every "
                f"decision: {dict(sorted(step.tool_bodies.items()))}"
            )
    _, tree_problems = execution_tree(recording.events())
    problems.extend(tree_problems)
    return problems


def _label(step: StepRecord) -> str:
    return "outside any step" if step.index is None else f"step {step.index} ({step.kind})"


def step_view(step: StepRecord) -> Dict[str, Any]:
    """What is compared of one step."""
    outcome = step.outcome
    return {
        "kind": step.kind,
        "verdict": None if outcome is None else outcome.verdict,
        "error": None if outcome is None else outcome.error,
        "decisions": tuple(
            (d.kind, d.verdict, d.refusal, d.scope_code, d.raised) for d in step.decisions
        ),
        "calls": tuple(step.calls),
        "tool_bodies": tuple(sorted((k, v) for k, v in step.tool_bodies.items() if v)),
        "model_turns": tuple(sorted((k, v) for k, v in step.model_turns.items() if v)),
        "spawns": tuple(
            (
                s.granted,
                tuple(sorted(s.tools)),
                tuple(sorted(s.resources)),
                tuple(sorted(s.intents)),
                s.readable,
                s.refusal_code,
                tuple(sorted(s.violations)),
                s.raised,
            )
            for s in step.spawns
        ),
    }


def compare(left: Recording, right: Recording) -> CompareResult:
    """Compare two recordings of the scenario. See the module docstring for
    what is compared and what is left out. Each recording must also match
    the scenario's expected results, and both adapters must declare the same
    ``calls_model``."""
    return _compare(left, right, expected=True)


def _compare(left: Recording, right: Recording, *, expected: bool) -> CompareResult:
    """:func:`compare`, with the scenario check optional (for the harness's
    own tests)."""
    from .scenario import expectation_problems  # the scenario imports this module's helpers

    problems: List[str] = []
    for name, recording in (("left", left), ("right", right)):
        problems.extend(f"{name}: {p}" for p in recording_problems(recording))
        if expected:
            problems.extend(f"{name}: {p}" for p in expectation_problems(recording))

    if left.calls_model != right.calls_model:
        problems.append(f"calls_model differs: left {left.calls_model}, right {right.calls_model}")
    if len(left.steps) != len(right.steps):
        problems.append(f"left has {len(left.steps)} steps, right has {len(right.steps)}")
    for a, b in zip([left.outside, *left.steps], [right.outside, *right.steps]):
        view_a, view_b = step_view(a), step_view(b)
        for key in view_a:
            if view_a[key] != view_b[key]:
                problems.append(f"{_label(a)}: {key} differs: left {view_a[key]!r}, right {view_b[key]!r}")

    tree_a, _ = execution_tree(left.events())
    tree_b, _ = execution_tree(right.events())
    for key in sorted(set(tree_a) | set(tree_b)):
        if key not in tree_a:
            problems.append(f"execution {key} is only in right")
        elif key not in tree_b:
            problems.append(f"execution {key} is only in left")
        elif tree_a[key] != tree_b[key]:
            only_a = tree_a[key] - tree_b[key]
            only_b = tree_b[key] - tree_a[key]
            problems.append(
                f"execution {key} events differ: only in left {sorted(only_a.elements(), key=repr)}, "
                f"only in right {sorted(only_b.elements(), key=repr)}"
            )
    return CompareResult(problems)


def assert_same(left: Recording, right: Recording) -> None:
    """Raise :class:`CompatMismatch` listing every problem when the two
    recordings differ, either one is not sound, or either one departs from
    the scenario's expected results."""
    result = compare(left, right)
    if not result.ok:
        raise CompatMismatch(result.problems)


#: The calls a run may still make, and that may succeed, after its policy
#: service stopped: closing the run and flushing its lineage.
ALLOWED_AFTER_STOP = frozenset({"complete_session", "terminate_session", "drain"})

#: The closed reason code of the terminal ``execution_failed`` a run writes
#: when governance became unavailable. It is read from
#: ``payload.reason_code`` only, never from a free-text field.
GOVERNANCE_UNAVAILABLE_CODE = "governance_unavailable"


def is_expected_failure(result: str) -> bool:
    """Whether a backend call's result class is one a call may end with
    after the policy service stopped: ``GovernanceUnavailable`` (or a
    subclass), a transport failure, ``none`` or ``false``. Any other
    exception, such as a ``KeyError``, is a plugin or harness error."""
    return result in (GOVERNANCE_UNAVAILABLE, "none", "false") or result.startswith(TRANSPORT_PREFIX)


def _refused_unreachable(step: StepRecord) -> bool:
    """Whether ``step`` shows governance being unavailable: an unreachable
    decision, a ``GovernanceUnavailable`` (decision, spawn or the run's
    end), or a backend call that failed as :func:`is_expected_failure`
    allows."""
    return (
        any(d.verdict == "deny" and d.refusal == "unreachable" for d in step.decisions)
        or any(d.raised == GOVERNANCE_UNAVAILABLE for d in step.decisions)
        or any(s.raised == GOVERNANCE_UNAVAILABLE for s in step.spawns)
        or (step.outcome is not None and step.outcome.error == GOVERNANCE_UNAVAILABLE)
        or any(is_expected_failure(result) for name, result in step.calls if name not in ALLOWED_AFTER_STOP)
    )


def _failed_reason(event: Mapping[str, Any]) -> Optional[str]:
    payload = event.get("payload")
    if not isinstance(payload, Mapping):
        return None
    value = payload.get("reason_code")
    return value if isinstance(value, str) else None


def fail_closed_problems(recording: Recording, *, stopped_after: Any) -> List[str]:
    """Why ``recording`` does not show a run that ended, fail-closed, when
    its policy service stopped, or ``[]``.

    ``stopped_after`` names the last step that ran with the service up: a
    :class:`~.scenario.StepKind`, its value (``"allowed_call"``) or a step
    index.

    * Every step up to and including it matches the scenario
      (:func:`~.scenario.step_expectation_problems`), and an adapter that
      calls a model reported model turns there.
    * The first step after it shows the refusal (an ``unreachable``
      decision, ``GovernanceUnavailable``, or a backend call that failed)
      and ends the run: verdict ``deny`` with error ``GovernanceUnavailable``.
    * Every later step is ``not_run``, ending with no error or with
      ``GovernanceUnavailable``.
    * After the stop, every backend decision is refused as ``unreachable``
      or raises ``GovernanceUnavailable``; no spawn is granted, and any is
      refused with ``GovernanceUnavailable``; no tool body runs; the model
      takes no turn; and every backend call fails with
      ``GovernanceUnavailable``, a transport failure, ``None`` or ``False``
      (:func:`is_expected_failure`), except that those in
      :data:`ALLOWED_AFTER_STOP` may succeed. Any other exception is
      reported with its class.
    * Every ``publish_events`` call before the first step, or in a step up
      to and including ``stopped_after``, was accepted (returned ``True``).
    * From the events of the ``publish_events`` calls the backend accepted
      (returned ``True``): :func:`fail_closed_lineage_problems`, where the
      executions that ended after the stop are those whose terminal event
      was accepted after it. A terminal event in a call that was refused or
      raised is a problem unless a later accepted call carries the same
      ``event_id`` (delivery from a buffer once the service is back).
    """
    from .scenario import step_expectation_problems  # the scenario imports this module

    index = _step_index(recording, stopped_after)
    if index is None:
        return [f"stopped_after {stopped_after!r} names no step of the recording"]
    if index + 1 >= len(recording.steps):
        return [f"stopped_after {stopped_after!r} leaves no step to check"]
    problems: List[str] = []
    if not isinstance(recording.calls_model, bool):
        problems.append("the recording does not say whether its adapter calls a model (calls_model)")
    for before in range(index + 1):
        problems.extend(step_expectation_problems(recording, before))
    if recording.calls_model and not any(step.model_turns for step in recording.steps[: index + 1]):
        problems.append("the adapter calls a model but reported no model turn before the service stopped")

    after = recording.steps[index + 1:]
    first = after[0]
    if not _refused_unreachable(first):
        problems.append(f"{_label(first)}: the first step after the service stopped shows no refusal")
    if first.outcome is None or first.outcome.verdict != "deny" or first.outcome.error != GOVERNANCE_UNAVAILABLE:
        problems.append(
            f"{_label(first)}: the run did not end with {GOVERNANCE_UNAVAILABLE} at the first refusal "
            f"(outcome {first.outcome})"
        )
    for step in after:
        label = _label(step)
        outcome = step.outcome
        if outcome is None:
            problems.append(f"{label}: the step has no outcome")
        elif step is not first:
            if outcome.verdict != "not_run":
                problems.append(f"{label}: verdict {outcome.verdict} after the run should have ended")
            if outcome.error not in (None, GOVERNANCE_UNAVAILABLE):
                problems.append(f"{label}: the run ended with {outcome.error}, not {GOVERNANCE_UNAVAILABLE}")
        for decision in step.decisions:
            unreachable = decision.verdict == "deny" and decision.refusal == "unreachable"
            if not (unreachable or decision.raised == GOVERNANCE_UNAVAILABLE):
                problems.append(
                    f"{label}: a {decision.kind} decision was {decision.verdict} "
                    f"(refusal {decision.refusal}, raised {decision.raised}), not refused as unreachable"
                )
        for spawn in step.spawns:
            if spawn.granted:
                problems.append(f"{label}: a spawn was granted after the service stopped")
            elif spawn.raised != GOVERNANCE_UNAVAILABLE:
                problems.append(f"{label}: a spawn was refused with {spawn.raised}, not {GOVERNANCE_UNAVAILABLE}")
        for name, result in step.calls:
            if result == "ok":
                if name not in ALLOWED_AFTER_STOP:
                    problems.append(f"{label}: the backend call {name} succeeded after the service stopped")
            elif not is_expected_failure(result):
                problems.append(
                    f"{label}: the backend call {name} raised {result}, which is not "
                    f"{GOVERNANCE_UNAVAILABLE} or a transport failure"
                )
        if step.tool_bodies:
            problems.append(f"{label}: tool bodies ran after the service stopped: {dict(sorted(step.tool_bodies.items()))}")
        if step.model_turns:
            problems.append(f"{label}: the model took turns after the service stopped: {dict(sorted(step.model_turns.items()))}")
    problems.extend(_fail_closed_lineage_problems(recording, index))
    return problems


def _fail_closed_lineage_problems(recording: Recording, stop_index: int) -> List[str]:
    """The lineage rules of :func:`fail_closed_problems`, over the events the
    backend accepted."""
    problems: List[str] = []
    in_a_step = False
    for publish in recording.publishes:
        # With the service up (before the first step, or in a step up to the
        # stop) every publish must be accepted; only after the stop may one
        # be refused, and then delivered later. A publish outside any step
        # that comes after a step's publish is the run's late delivery.
        in_a_step = in_a_step or publish.step is not None
        before_stop = publish.step <= stop_index if publish.step is not None else not in_a_step
        if not publish.ok and before_stop:
            how = f"raised {publish.raised}" if publish.raised else f"returned {publish.result!r}"
            where = "before the first step" if publish.step is None else f"in step {publish.step}"
            problems.append(f"a publish_events call {where}, before the service stopped, was not accepted ({how})")
    accepted = [publish for publish in recording.publishes if publish.ok]
    accepted_ids = {
        event.get("event_id") for publish in accepted for event in publish.events if isinstance(event, Mapping)
    }
    for publish in recording.publishes:
        if publish.ok:
            continue
        for event in publish.events:
            if (
                isinstance(event, Mapping)
                and event.get("event_type") in TERMINAL_EVENTS
                and event.get("event_id") not in accepted_ids
            ):
                how = f"raised {publish.raised}" if publish.raised else f"returned {publish.result!r}"
                problems.append(
                    f"a terminal {event.get('event_type')} (step {publish.step}) was not accepted "
                    f"(publish_events {how}) and no later accepted call carries it"
                )
    events = [event for publish in accepted for event in publish.events]
    ended_after_stop = {
        execution_id
        for publish in accepted
        if publish.step is None or publish.step > stop_index
        for event in publish.events
        if isinstance(event, Mapping) and event.get("event_type") in TERMINAL_EVENTS
        for execution_id in (event.get("execution_id"),)
        if isinstance(execution_id, str)
    }
    problems.extend(fail_closed_lineage_problems(events, ended_after_stop=ended_after_stop))
    problems.extend(_fail_closed_tree_problems(events, stop_index))
    return problems


def _fail_closed_tree_problems(events: List[Any], stop_index: int) -> List[str]:
    """The run tree must be the scenario's (``root`` and ``root/0``); the
    sub-agent may be absent only when the service stopped before the
    spawn."""
    from .scenario import EXPECTED_TREE, STEPS, StepKind  # the scenario imports this module

    tree, _ = execution_tree(events)
    spawn_index = next(i for i, step in enumerate(STEPS) if step.kind is StepKind.SPAWN)
    allowed = [set(EXPECTED_TREE)]
    if stop_index < spawn_index:
        allowed.append({"root"})
    if set(tree) not in allowed:
        return [f"the run tree is {sorted(tree)}, expected {' or '.join(str(sorted(a)) for a in allowed)}"]
    return []


def fail_closed_lineage_problems(events: Iterable[Any], *, ended_after_stop: Iterable[str]) -> List[str]:
    """Why the lineage of a run that lost its policy service does not show
    it ending fail-closed, or ``[]``. ``events`` are the run's delivered
    events, for example read back from the event store after the restart.
    ``ended_after_stop`` (required) holds the ids of the executions that
    ended after the service stopped; pass ``()`` when only the root did.

    * The events form a sound run tree (:func:`execution_tree`): every
      event is an object, every execution with events started exactly
      once, and every started execution has a terminal event.
    * There is exactly one root execution.
    * Every id in ``ended_after_stop`` has events.
    * No terminal event belongs to an execution that never started.
    * Each execution has exactly one terminal event.
    * The root, and every execution in ``ended_after_stop``, ended with
      ``execution_failed`` whose ``payload.reason_code`` is
      ``governance_unavailable``. No other field counts.

    :func:`fail_closed_problems` applies the same rules to a recording."""
    if isinstance(ended_after_stop, (str, bytes)):
        raise TypeError("ended_after_stop takes a collection of execution ids, not one string")
    late_ids = list(ended_after_stop)
    events = list(events)  # read more than once: never consume a one-shot iterator
    tree, problems, keys = _tree(events)
    roots = sorted(key for key in tree if key == "root" or key.startswith("root~"))
    if not roots:
        problems.append("the lineage has no root execution")
    elif len(roots) != 1:
        problems.append(f"the lineage has {len(roots)} root executions ({', '.join(roots)}), not exactly one")
    late_keys = set()
    for execution_id in late_ids:
        if execution_id in keys:
            late_keys.add(keys[execution_id])
        else:
            problems.append(f"execution {execution_id!r} is listed in ended_after_stop but has no events")
    terminals: Dict[str, List[Any]] = {}
    for event in events:
        if isinstance(event, Mapping) and event.get("event_type") in TERMINAL_EVENTS:
            key = keys.get(event.get("execution_id"), "unstarted")
            terminals.setdefault(key, []).append(event)
    for key in sorted(set(tree) | set(terminals)):
        if key.startswith("unstarted"):
            for event in terminals.get(key, []):
                problems.append(f"a terminal {event.get('event_type')} belongs to execution {key}, which never started")
            continue
        ends, _ = _unique(terminals.get(key, []))
        if len(ends) != 1:
            problems.append(f"execution {key} has {len(ends)} terminal events, not exactly one")
            continue
        if key != "root" and key not in late_keys:
            continue  # it ended before the service stopped
        end = ends[0]
        if end.get("event_type") != "execution_failed" or _failed_reason(end) != GOVERNANCE_UNAVAILABLE_CODE:
            problems.append(
                f"execution {key} ended with {end.get('event_type')} "
                f"(reason {_failed_reason(end)!r}), not execution_failed with {GOVERNANCE_UNAVAILABLE_CODE}"
            )
    return problems


def assert_fail_closed(recording: Recording, *, stopped_after: Any) -> None:
    """Raise :class:`CompatMismatch` unless ``recording`` failed closed
    after ``stopped_after`` (see :func:`fail_closed_problems`)."""
    problems = fail_closed_problems(recording, stopped_after=stopped_after)
    if problems:
        raise CompatMismatch(problems, title="the run did not fail closed")


def _step_index(recording: Recording, stopped_after: Any) -> Optional[int]:
    if isinstance(stopped_after, int) and not isinstance(stopped_after, bool):
        return stopped_after if 0 <= stopped_after < len(recording.steps) else None
    kind = getattr(stopped_after, "value", stopped_after)
    for step in recording.steps:
        if step.kind == kind:
            return step.index
    return None
