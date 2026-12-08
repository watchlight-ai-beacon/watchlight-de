"""Decide whether two scenario recordings show the same decisions.

Two recordings are the same when, step by step, these match:

* the step's verdict, and the error that ended the run in it, if any;
* each backend decision: its verdict, its reason class (``refusal`` plus
  any typed scope code) and any exception it raised;
* which tool bodies ran, and how many times;
* each spawn: granted or refused, and the tools, resources and intents it
  granted, as sets (or the typed code and dimensions it was refused with);

and, for each execution keyed by its place in the run tree, the multiset
of (``event_type``, ``metadata.phase``, ``payload.decision``,
``payload.tool.identifier``) over its events.

Everything else is left out: ids, timestamps, ``duration_ms``,
signatures, credential and source fields a server adds, and reason text.

Each recording must also be sound on its own (:func:`recording_problems`):
every ``publish_events`` call succeeded, each execution has exactly one
``execution_started``, each started execution has a terminal event, no
tool body ran in a refused step, and every granted spawn's grant could be
read. A problem in either recording fails the comparison.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .recorder import Recording, StepRecord

#: The events that end an execution.
TERMINAL_EVENTS = frozenset({"execution_completed", "execution_failed", "execution_quarantined"})

#: What is compared of one event.
EventSignature = Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]


class CompatMismatch(AssertionError):
    """Two recordings differ, or one of them is not sound. ``problems``
    lists every finding."""

    def __init__(self, problems: List[str]) -> None:
        self.problems = list(problems)
        super().__init__("the recordings differ:\n" + "\n".join(f"  - {p}" for p in self.problems))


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


def _unique(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The events with a repeated ``event_id`` dropped: the same event sent
    twice is one event. An event with no id is kept every time."""
    seen = set()
    out = []
    for event in events:
        if not isinstance(event, Mapping):
            out.append(event)
            continue
        event_id = event.get("event_id")
        if isinstance(event_id, str):
            if event_id in seen:
                continue
            seen.add(event_id)
        out.append(event)
    return out


def execution_tree(events: List[Dict[str, Any]]) -> Tuple[Dict[str, Counter], List[str]]:
    """Group events by execution, keyed by the execution's place in the run
    tree, and check the start and terminal rules.

    A root (an ``execution_started`` with no ``parent_execution_id``) is
    ``root``, a second root ``root~1`` and so on. A child is its parent's
    key, ``/`` and its position among its siblings (by start order), for
    example ``root/0``. Returns ``{key: Counter(signature)}`` and the
    problems found."""
    events = _unique(events)
    problems: List[str] = []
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
    return tree, problems


def recording_problems(recording: Recording) -> List[str]:
    """Why ``recording`` cannot be trusted on its own, or ``[]``."""
    problems: List[str] = []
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
        "tool_bodies": tuple(sorted((k, v) for k, v in step.tool_bodies.items() if v)),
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
    what is compared and what is left out."""
    problems: List[str] = []
    for name, recording in (("left", left), ("right", right)):
        problems.extend(f"{name}: {p}" for p in recording_problems(recording))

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
    recordings differ or either one is not sound."""
    result = compare(left, right)
    if not result.ok:
        raise CompatMismatch(result.problems)
