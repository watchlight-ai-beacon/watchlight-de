"""The greenfield intent rows: one policy text, the same decision on both
backends.

Both backends set ``context.execution.intent_provenance`` and
``context.execution.intent_declared`` on every decision. The rows load the
scenario's policies plus :data:`GREENFIELD_POLICY`, which refuses a tool call
unless its provenance is ``declared``, and send ``search_docs`` calls:

On one root run:

* ``undeclared_call``: no intent. Refused by the policy (``deny``,
  ``policy``).
* ``declared_call``: a typed intent. Allowed.
* ``sensitive_without_justification``: an intent in
  ``system_administration`` with no justification. Refused by intent
  validation (``deny``, ``policy``).
* ``financial_with_justification``: a ``financial_operation`` intent with a
  justification. It needs human approval: a networked policy service holds
  it (``needs_approval``); the in-process engine has no approver and refuses
  it (``deny``, ``approval_unavailable``). This is the one row in
  :data:`LEG_EXCEPTIONS`.

On a second root run, which never declares:

* ``child_of_undeclared_parent``: the run starts a sub-agent, which calls
  ``search_docs`` with no intent. The scenario permits the call for the
  sub-agent; the policy refuses it (``deny``, ``policy``).

:func:`run_intent_rows` runs them on one backend; :func:`intent_row_problems`
checks a result against :data:`INTENT_ROWS` for its leg, and
:func:`compare_intent_rows` checks that the networked and in-process legs
decided each row the same, allowing only the pairs :data:`LEG_EXCEPTIONS`
names. A networked policy service must hold :func:`intent_policies` for the
rows to mean the same thing on both legs.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .scenario import ALLOWED_TOOL, CHILD_AGENT, ROOT_AGENT, policies

#: Refuse every tool call unless the run has declared its intent. Scoped to
#: ``Action::"execute"`` (tool calls), so a run's setup decisions and a
#: sub-agent spawn are never refused by it. Each key is
#: tested with ``has`` before it is read, so a decision without it stays
#: refused. The declare-intent tool is named so that the policy never refuses
#: it.
GREENFIELD_POLICY = (
    'forbid(principal, action == Action::"execute", resource) '
    'when { resource != Resource::"watchlight.declare_intent" && '
    'resource != Resource::"watchlight_declare_intent" } '
    'unless { context has execution && context.execution has intent_provenance && '
    'context.execution.intent_provenance == "declared" };'
)

#: The typed intent the ``declared_call`` row sends.
DECLARED_INTENT: Mapping[str, str] = {
    "objective": "Find the quarterly revenue documents",
    "category": "research",
}

#: A category that needs a justification, declared without one.
SENSITIVE_INTENT: Mapping[str, str] = {
    "objective": "Rotate the service credentials",
    "category": "system_administration",
}

#: A category that needs human approval, declared with a justification.
FINANCIAL_INTENT: Mapping[str, str] = {
    "objective": "Pay the supplier invoice",
    "category": "financial_operation",
    "justification": "The invoice is due today",
}

#: A row's result: (verdict, refusal).
RowResult = Tuple[str, Optional[str]]

#: Where a row runs.
ROOT = "root"
CHILD_OF_UNDECLARED_PARENT = "child_of_undeclared_parent"


@dataclass(frozen=True)
class IntentRow:
    """One call: its name, where it runs, the intent it sends and the
    result it must get."""

    name: str
    intent: Optional[Mapping[str, str]]
    expected: RowResult
    runs_as: str = ROOT


#: The rows. Root rows run in order on one run; the child row on its own.
INTENT_ROWS: Tuple[IntentRow, ...] = (
    IntentRow("undeclared_call", None, ("deny", "policy")),
    IntentRow("declared_call", DECLARED_INTENT, ("allow", None)),
    IntentRow("sensitive_without_justification", SENSITIVE_INTENT, ("deny", "policy")),
    IntentRow("financial_with_justification", FINANCIAL_INTENT, ("needs_approval", None)),
    IntentRow(
        "child_of_undeclared_parent", None, ("deny", "policy"),
        runs_as=CHILD_OF_UNDECLARED_PARENT,
    ),
)


@dataclass(frozen=True)
class LegException:
    """A row whose legs may differ, and the exact pair they may differ by."""

    row: str
    networked: RowResult
    in_process: RowResult
    why: str


#: The only rows whose legs may differ. Every other row must match.
LEG_EXCEPTIONS: Tuple[LegException, ...] = (
    LegException(
        row="financial_with_justification",
        networked=("needs_approval", None),
        in_process=("deny", "approval_unavailable"),
        why=(
            "the call needs human approval; the in-process engine has no "
            "approver, so it refuses the call"
        ),
    ),
)

#: The two legs.
NETWORKED = "networked"
IN_PROCESS = "in_process"
_LEGS = (NETWORKED, IN_PROCESS)


def leg_exception(row: str) -> Optional[LegException]:
    """The :data:`LEG_EXCEPTIONS` entry for ``row``, or ``None``."""
    for exception in LEG_EXCEPTIONS:
        if exception.row == row:
            return exception
    return None


def expected_result(row: IntentRow, leg: str) -> RowResult:
    """What ``row`` must get on ``leg`` (``networked`` or ``in_process``)."""
    if leg not in _LEGS:
        raise ValueError(f"leg must be one of {_LEGS}")
    exception = leg_exception(row.name)
    if exception is None:
        return row.expected
    return exception.networked if leg == NETWORKED else exception.in_process


def intent_policies() -> List[Dict[str, str]]:
    """The scenario's policies plus :data:`GREENFIELD_POLICY`, as
    ``[{"name", "code"}]``. A fresh list on every call."""
    return [*policies(), {"name": "compat-greenfield", "code": GREENFIELD_POLICY}]


async def _agent_id(backend: Any, slug: str) -> str:
    agent = await backend.resolve_agent(slug)
    if not agent or not agent.get("id"):
        raise RuntimeError(f"the backend did not resolve the agent {slug!r}")
    return str(agent["id"])


async def _decide(backend: Any, agent_id: str, intent: Optional[Mapping[str, str]], **call: Any) -> RowResult:
    from watchlight_core._cedar_entities import shape_for_backend
    from watchlight_core.results import AuthorizeResult

    # The terms a run handle sends: shaped for the backend as a plugin's are.
    principal, action, resource = shape_for_backend(
        backend, f'Agent::"{agent_id}"', "execute", ALLOWED_TOOL
    )
    raw = await backend.authorize(
        principal=principal,
        action=action,
        resource=resource,
        intent=dict(intent) if intent is not None else None,
        **call,
    )
    result = AuthorizeResult.from_apdp(raw)
    return (result.decision, result.refusal)


async def _root_rows(backend: Any, results: Dict[str, RowResult]) -> None:
    agent_id = await _agent_id(backend, ROOT_AGENT)
    session = await backend.create_session(agent_id=agent_id)
    if session is None:
        raise RuntimeError("the backend did not open a run")
    try:
        for row in INTENT_ROWS:
            if row.runs_as != ROOT:
                continue
            results[row.name] = await _decide(
                backend, agent_id, row.intent,
                context={},
                execution_id=session.execution_id,
                session_id=session.session_id,
                run=session.run,
            )
    finally:
        await backend.complete_session(session.run)


async def _child_row(backend: Any, row: IntentRow, results: Dict[str, RowResult]) -> None:
    from watchlight_core.scope import (
        ChildIntent,
        RequestedScope,
        ResourceMatcher,
        SpawnSubagentRequest,
        spawn_subagent_request_to_dict,
    )

    parent_id = await _agent_id(backend, ROOT_AGENT)
    child_id = await _agent_id(backend, CHILD_AGENT)
    session = await backend.create_session(agent_id=parent_id)
    if session is None:
        raise RuntimeError("the backend did not open a run")
    if not session.root_run_handle_id:
        raise RuntimeError("the backend did not mint a run handle for the root run")
    try:
        request = spawn_subagent_request_to_dict(
            SpawnSubagentRequest(
                parent_agent_id=uuid.UUID(parent_id),
                child_agent_id=uuid.UUID(child_id),
                parent_run_handle_id=uuid.UUID(str(session.root_run_handle_id)),
                child_intent=ChildIntent(category="research", objective="Summarise the documents"),
                requested_scope=RequestedScope(
                    allowed_tools=[ALLOWED_TOOL],
                    allowed_resources=[ResourceMatcher(matcher=ALLOWED_TOOL)],
                    allowed_intents=[],
                    max_depth=0,
                    time_budget_seconds=600,
                ),
            )
        )
        response = await backend.spawn_subagent(session.run, request)
        handle = str(response["child_run_handle_id"])
        results[row.name] = await _decide(
            backend, child_id, row.intent,
            context={"run_handle_id": handle},
            execution_id=response.get("child_execution_id"),
            session_id=response.get("child_session_id") or f"ses_{handle}",
            run=response["child_run"],
        )
        await backend.complete_session(response["child_run"])
    finally:
        await backend.complete_session(session.run)


async def run_intent_rows(backend: Any) -> Dict[str, RowResult]:
    """Run :data:`INTENT_ROWS` on ``backend`` and return each row's
    (verdict, refusal). Every run is completed at the end."""
    results: Dict[str, RowResult] = {}
    await _root_rows(backend, results)
    for row in INTENT_ROWS:
        if row.runs_as == CHILD_OF_UNDECLARED_PARENT:
            await _child_row(backend, row, results)
    return results


def intent_row_problems(results: Mapping[str, RowResult], leg: str) -> List[str]:
    """Where ``results`` from ``leg`` departs from :data:`INTENT_ROWS`;
    ``[]`` when every row got the result it must get on that leg."""
    problems: List[str] = []
    for row in INTENT_ROWS:
        got = results.get(row.name)
        want = expected_result(row, leg)
        if got != want:
            problems.append(f"{row.name}: {got}, expected {want} on the {leg} leg")
    extra = sorted(set(results) - {row.name for row in INTENT_ROWS})
    if extra:
        problems.append(f"unknown rows: {extra}")
    return problems


def compare_intent_rows(
    networked: Mapping[str, RowResult], in_process: Mapping[str, RowResult]
) -> List[str]:
    """Where the two legs decided a row differently, other than by the exact
    pair :data:`LEG_EXCEPTIONS` names for that row, then where either leg
    departs from :data:`INTENT_ROWS`; ``[]`` when they agree and match."""
    problems: List[str] = []
    for row in INTENT_ROWS:
        left, right = networked.get(row.name), in_process.get(row.name)
        if left == right:
            continue
        exception = leg_exception(row.name)
        if exception is not None and (left, right) == (exception.networked, exception.in_process):
            continue
        problems.append(f"{row.name}: {left} networked, {right} in process")
    problems.extend(f"networked: {p}" for p in intent_row_problems(networked, NETWORKED))
    problems.extend(f"in process: {p}" for p in intent_row_problems(in_process, IN_PROCESS))
    return problems


__all__ = [
    "CHILD_OF_UNDECLARED_PARENT",
    "DECLARED_INTENT",
    "FINANCIAL_INTENT",
    "GREENFIELD_POLICY",
    "INTENT_ROWS",
    "IN_PROCESS",
    "IntentRow",
    "LEG_EXCEPTIONS",
    "LegException",
    "NETWORKED",
    "ROOT",
    "SENSITIVE_INTENT",
    "compare_intent_rows",
    "expected_result",
    "intent_policies",
    "intent_row_problems",
    "leg_exception",
    "run_intent_rows",
]
