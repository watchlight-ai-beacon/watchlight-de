"""The greenfield intent rows: one policy text, the same decision on both
backends.

Both backends set ``context.execution.intent_provenance`` and
``context.execution.intent_declared`` on every decision. The rows load the
scenario's policies plus :data:`GREENFIELD_POLICY`, which refuses a tool call
whose run has not declared its intent, and send the root agent's
``search_docs`` call twice on one run:

* ``undeclared_call``: no intent. Refused by the policy (``deny``,
  ``policy``).
* ``declared_call``: a typed intent. Allowed.

:func:`run_intent_rows` runs them on one backend; :func:`intent_row_problems`
checks a result against :data:`INTENT_ROWS`, and :func:`compare_intent_rows`
checks that two backends decided each row the same. A networked policy
service must hold :func:`intent_policies` for the rows to mean the same thing
on both legs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .scenario import ALLOWED_TOOL, ROOT_AGENT, policies

#: Refuse every tool call until the run has declared its intent. The
#: declare-intent tool is named so that the policy never refuses it.
GREENFIELD_POLICY = (
    'forbid(principal, action == Action::"execute", resource) '
    'when { context.execution.intent_provenance != "declared" && '
    'resource != Resource::"watchlight.declare_intent" && '
    'resource != Resource::"watchlight_declare_intent" };'
)

#: The typed intent the ``declared_call`` row sends.
DECLARED_INTENT: Mapping[str, str] = {
    "objective": "Find the quarterly revenue documents",
    "category": "research",
}

#: A row's result: (verdict, refusal).
RowResult = Tuple[str, Optional[str]]


@dataclass(frozen=True)
class IntentRow:
    """One call: its name, the intent it sends and the result it must get."""

    name: str
    intent: Optional[Mapping[str, str]]
    expected: RowResult


#: The rows, in the order they run on one run.
INTENT_ROWS: Tuple[IntentRow, ...] = (
    IntentRow("undeclared_call", None, ("deny", "policy")),
    IntentRow("declared_call", DECLARED_INTENT, ("allow", None)),
)


def intent_policies() -> List[Dict[str, str]]:
    """The scenario's policies plus :data:`GREENFIELD_POLICY`, as
    ``[{"name", "code"}]``. A fresh list on every call."""
    return [*policies(), {"name": "compat-greenfield", "code": GREENFIELD_POLICY}]


async def run_intent_rows(backend: Any) -> Dict[str, RowResult]:
    """Run :data:`INTENT_ROWS` on ``backend`` as the root agent, on one run,
    and return each row's (verdict, refusal). The run is completed at the
    end."""
    from watchlight_core.results import AuthorizeResult

    agent = await backend.resolve_agent(ROOT_AGENT)
    if not agent or not agent.get("id"):
        raise RuntimeError(f"the backend did not resolve the agent {ROOT_AGENT!r}")
    agent_id = str(agent["id"])
    session = await backend.create_session(agent_id=agent_id)
    if session is None:
        raise RuntimeError("the backend did not open a run")
    results: Dict[str, RowResult] = {}
    try:
        for row in INTENT_ROWS:
            raw = await backend.authorize(
                principal=f'Agent::"{agent_id}"',
                action="execute",
                resource=f'Resource::"{ALLOWED_TOOL}"',
                context={},
                execution_id=session.execution_id,
                session_id=session.session_id,
                intent=dict(row.intent) if row.intent is not None else None,
                run=session.run,
            )
            result = AuthorizeResult.from_apdp(raw)
            results[row.name] = (result.decision, result.refusal)
    finally:
        await backend.complete_session(session.run)
    return results


def intent_row_problems(results: Mapping[str, RowResult]) -> List[str]:
    """Where ``results`` departs from :data:`INTENT_ROWS`; ``[]`` when every
    row got its expected result."""
    problems: List[str] = []
    for row in INTENT_ROWS:
        got = results.get(row.name)
        if got != row.expected:
            problems.append(f"{row.name}: {got}, expected {row.expected}")
    extra = sorted(set(results) - {row.name for row in INTENT_ROWS})
    if extra:
        problems.append(f"unknown rows: {extra}")
    return problems


def compare_intent_rows(
    left: Mapping[str, RowResult], right: Mapping[str, RowResult]
) -> List[str]:
    """Where two backends decided a row differently, then where either
    departs from :data:`INTENT_ROWS`; ``[]`` when they agree and match."""
    problems = [
        f"{row.name}: {left.get(row.name)} on one leg, {right.get(row.name)} on the other"
        for row in INTENT_ROWS
        if left.get(row.name) != right.get(row.name)
    ]
    problems.extend(f"left: {p}" for p in intent_row_problems(left))
    problems.extend(f"right: {p}" for p in intent_row_problems(right))
    return problems


__all__ = [
    "DECLARED_INTENT",
    "GREENFIELD_POLICY",
    "INTENT_ROWS",
    "IntentRow",
    "compare_intent_rows",
    "intent_policies",
    "intent_row_problems",
    "run_intent_rows",
]
