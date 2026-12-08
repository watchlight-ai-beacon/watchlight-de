"""The greenfield intent rows: one policy text, the same decision on both
backends.

Both backends set ``context.execution.intent_provenance`` and
``context.execution.intent_declared`` on every decision. The rows load the
scenario's policies plus :data:`GREENFIELD_POLICY` (the sample policy,
:func:`watchlight_core.greenfield_require_declared_policy`), which refuses
every action but the governance actions unless the decision's provenance is
``declared``, and send ``search_docs`` calls (``Action::"execute"``) and
``write_file`` calls (``Action::"write"``, the shape DeepAgents sends for a
file write).

On one root run:

* ``undeclared_call``: no intent. Refused by the policy (``deny``,
  ``policy``).
* ``undeclared_write`` (row h): no intent, ``Action::"write"`` on
  ``write_file``. Refused by the policy (``deny``, ``policy``).
* ``declared_call``: a typed intent. Allowed.
* ``declared_write``: a typed intent, ``Action::"write"`` on
  ``write_file``. Allowed, so row h is refused by the policy and nothing else.
* ``sensitive_without_justification`` (row d): an intent in
  ``system_administration`` with no justification. Refused by intent
  validation (``deny``, ``policy``).
* ``financial_with_justification`` (row e): a ``financial_operation`` intent
  with a justification. It needs human approval: a networked policy service
  holds it (``needs_approval``); the in-process engine has no approver and
  refuses it (``deny``, ``approval_unavailable``), the pair
  :data:`APPROVAL_EQUIVALENCE` names.

Each sub-agent row opens its own root run and starts a sub-agent that the
scenario permits to call ``search_docs``. The policy refuses every governed
sub-agent's tool call on both backends (``deny``, ``policy``):

* ``child_of_declaring_parent`` (row a): the parent's call carries a typed
  intent before the spawn; the sub-agent's call carries none.
* ``child_of_undeclared_parent`` (row b): the parent never declares.
* ``child_declares_itself`` (row c): the parent never declares; the
  sub-agent's call carries a typed intent.

A sub-agent's typed intent is still validated, and the policies keyed on it
still apply:

* ``child_financial_with_justification`` (row f): the sub-agent's call
  carries a ``financial_operation`` intent with a justification. It needs
  human approval: ``needs_approval`` networked, ``deny`` /
  ``approval_unavailable`` in process (:data:`APPROVAL_EQUIVALENCE`).
* ``child_sensitive_without_justification`` (row g): the sub-agent's call
  carries a ``system_administration`` intent without a justification.
  Refused by intent validation on both backends (``deny``, ``policy``).

A sub-agent's provenance is never ``declared`` on either backend. The values
may still differ (the in-process engine reports ``absent`` for every
sub-agent; a networked service can report ``plugin_derived`` for a child of a
parent whose lineage records an intent). Decisions are compared;
provenance values are only reported (:func:`compare_intent_rows_report`).

:func:`run_intent_rows` runs the rows on one backend;
:func:`intent_row_problems` checks a result against :data:`INTENT_ROWS` for
its leg, and :func:`compare_intent_rows` checks that the networked and
in-process legs decided each row the same, or by the one pair
:data:`LEG_EXCEPTIONS` holds (:data:`APPROVAL_EQUIVALENCE`). A networked policy service must hold
:func:`intent_policies` for the rows to mean the same thing on both legs.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from watchlight_core.greenfield import greenfield_require_declared_policy

from .scenario import ALLOWED_TOOL, CHILD_AGENT, ROOT_AGENT, policies

#: The greenfield sample policy, exactly as
#: :func:`watchlight_core.greenfield_require_declared_policy` renders it: every
#: action but :data:`watchlight_core.GOVERNANCE_ACTIONS` is refused unless the
#: decision's ``context.execution.intent_provenance`` is ``declared``.
GREENFIELD_POLICY = greenfield_require_declared_policy()

#: The file-write tool of rows ``undeclared_write`` and ``declared_write``,
#: decided as ``Action::"write"`` (the action DeepAgents sends for it).
WRITE_TOOL = "write_file"
#: The action those rows send.
WRITE_ACTION = "write"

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
CHILD = "child"


@dataclass(frozen=True)
class IntentRow:
    """One call: its name, where it runs, the intent it sends and the
    result it must get. A ``child`` row's ``intent`` is the sub-agent's;
    ``parent_declares`` makes the parent's call before the spawn carry
    :data:`DECLARED_INTENT`."""

    name: str
    intent: Optional[Mapping[str, str]]
    expected: RowResult
    runs_as: str = ROOT
    parent_declares: bool = False
    action: str = "execute"
    resource: str = ALLOWED_TOOL


#: The rows. Root rows run in order on one run; each child row on its own.
INTENT_ROWS: Tuple[IntentRow, ...] = (
    IntentRow("undeclared_call", None, ("deny", "policy")),
    IntentRow(
        "undeclared_write", None, ("deny", "policy"),
        action=WRITE_ACTION, resource=WRITE_TOOL,
    ),
    IntentRow("declared_call", DECLARED_INTENT, ("allow", None)),
    IntentRow(
        "declared_write", DECLARED_INTENT, ("allow", None),
        action=WRITE_ACTION, resource=WRITE_TOOL,
    ),
    IntentRow("sensitive_without_justification", SENSITIVE_INTENT, ("deny", "policy")),
    IntentRow("financial_with_justification", FINANCIAL_INTENT, ("needs_approval", None)),
    IntentRow(
        "child_of_declaring_parent", None, ("deny", "policy"),
        runs_as=CHILD, parent_declares=True,
    ),
    IntentRow("child_of_undeclared_parent", None, ("deny", "policy"), runs_as=CHILD),
    IntentRow("child_declares_itself", DECLARED_INTENT, ("deny", "policy"), runs_as=CHILD),
    IntentRow(
        "child_financial_with_justification", FINANCIAL_INTENT, ("needs_approval", None),
        runs_as=CHILD,
    ),
    IntentRow(
        "child_sensitive_without_justification", SENSITIVE_INTENT, ("deny", "policy"),
        runs_as=CHILD,
    ),
)

#: A row's observed ``context.execution.intent_provenance``; ``None`` when
#: the answer does not carry it.
Provenance = Optional[str]


@dataclass(frozen=True)
class LegEquivalence:
    """A networked result and the in-process result that means the same,
    wherever the pair occurs."""

    networked: RowResult
    in_process: RowResult
    why: str


#: A call that needs human approval: a networked policy service holds it;
#: the in-process engine has no approver and refuses it, with a typed
#: refusal that says so.
APPROVAL_EQUIVALENCE = LegEquivalence(
    networked=("needs_approval", None),
    in_process=("deny", "approval_unavailable"),
    why=(
        "the call needs human approval; the in-process engine has no "
        "approver, so it refuses the call as approval_unavailable"
    ),
)

#: The only way two legs may differ on a row: the one typed equivalence,
#: applied wherever the pair occurs (rows e and f today). Every other
#: difference fails.
LEG_EXCEPTIONS: Tuple[LegEquivalence, ...] = (APPROVAL_EQUIVALENCE,)

#: The two legs.
NETWORKED = "networked"
IN_PROCESS = "in_process"
_LEGS = (NETWORKED, IN_PROCESS)


def legs_equivalent(networked: Optional[RowResult], in_process: Optional[RowResult]) -> bool:
    """Whether the two legs' results are the same, or exactly a pair
    :data:`LEG_EXCEPTIONS` holds."""
    if networked == in_process:
        return True
    return any(
        (networked, in_process) == (rule.networked, rule.in_process) for rule in LEG_EXCEPTIONS
    )


def expected_result(row: IntentRow, leg: str) -> RowResult:
    """What ``row`` must get on ``leg`` (``networked`` or ``in_process``).
    A row's ``expected`` is its networked result; on the in-process leg, a
    result :data:`LEG_EXCEPTIONS` maps is replaced by its in-process
    pair."""
    if leg not in _LEGS:
        raise ValueError(f"leg must be one of {_LEGS}")
    if leg == IN_PROCESS:
        for rule in LEG_EXCEPTIONS:
            if row.expected == rule.networked:
                return rule.in_process
    return row.expected


def intent_policies() -> List[Dict[str, str]]:
    """The scenario's policies, a permit for the root agent's
    ``Action::"write"`` on :data:`WRITE_TOOL`, and :data:`GREENFIELD_POLICY`,
    as ``[{"name", "code"}]``. A fresh list on every call."""
    write = (
        f'permit(principal is Agent, action == Action::"{WRITE_ACTION}", '
        f'resource == Resource::"{WRITE_TOOL}") '
        f'when {{ principal.name == "{ROOT_AGENT}" }};'
    )
    return [
        *policies(),
        {"name": "compat-write", "code": write},
        {"name": "compat-greenfield", "code": GREENFIELD_POLICY},
    ]


async def _agent_id(backend: Any, slug: str) -> str:
    agent = await backend.resolve_agent(slug)
    if not agent or not agent.get("id"):
        raise RuntimeError(f"the backend did not resolve the agent {slug!r}")
    return str(agent["id"])


def _provenance_of(raw: Any) -> Provenance:
    """The answer's ``details.context.execution.intent_provenance``, or
    ``None``. Read for the report only; never compared."""
    try:
        value = raw["details"]["context"]["execution"]["intent_provenance"]
    except (KeyError, TypeError):
        return None
    return value if isinstance(value, str) else None


async def _decide(
    backend: Any,
    agent_id: str,
    intent: Optional[Mapping[str, str]],
    *,
    action: str = "execute",
    resource: str = ALLOWED_TOOL,
    **call: Any,
) -> Tuple[RowResult, Provenance]:
    from watchlight_core._cedar_entities import shape_for_backend
    from watchlight_core.results import AuthorizeResult

    # The terms a run handle sends: shaped for the backend as a plugin's are.
    principal, action, resource = shape_for_backend(
        backend, f'Agent::"{agent_id}"', action, resource
    )
    raw = await backend.authorize(
        principal=principal,
        action=action,
        resource=resource,
        intent=dict(intent) if intent is not None else None,
        **call,
    )
    result = AuthorizeResult.from_apdp(raw)
    return (result.decision, result.refusal), _provenance_of(raw)


async def _root_rows(
    backend: Any, results: Dict[str, RowResult], provenance: Dict[str, Provenance]
) -> None:
    agent_id = await _agent_id(backend, ROOT_AGENT)
    session = await backend.create_session(agent_id=agent_id)
    if session is None:
        raise RuntimeError("the backend did not open a run")
    try:
        for row in INTENT_ROWS:
            if row.runs_as != ROOT:
                continue
            results[row.name], provenance[row.name] = await _decide(
                backend, agent_id, row.intent,
                action=row.action,
                resource=row.resource,
                context={},
                execution_id=session.execution_id,
                session_id=session.session_id,
                run=session.run,
            )
    finally:
        await backend.complete_session(session.run)


async def _child_row(
    backend: Any,
    row: IntentRow,
    results: Dict[str, RowResult],
    provenance: Optional[Dict[str, Provenance]] = None,
) -> None:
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
        if row.parent_declares:
            # The parent's own call carries the typed intent before the spawn.
            await _decide(
                backend, parent_id, DECLARED_INTENT,
                context={},
                execution_id=session.execution_id,
                session_id=session.session_id,
                run=session.run,
            )
        request = spawn_subagent_request_to_dict(
            SpawnSubagentRequest(
                parent_agent_id=uuid.UUID(parent_id),
                child_agent_id=uuid.UUID(child_id),
                parent_run_handle_id=uuid.UUID(str(session.root_run_handle_id)),
                # The sub-agent is granted the category its own calls carry,
                # so the call reaches its decision rather than the scope
                # check.
                child_intent=ChildIntent(
                    category=(row.intent or {}).get("category", "research"),
                    objective="Summarise the documents",
                ),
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
        results[row.name], observed = await _decide(
            backend, child_id, row.intent,
            context={"run_handle_id": handle},
            execution_id=response.get("child_execution_id"),
            session_id=response.get("child_session_id") or f"ses_{handle}",
            run=response["child_run"],
        )
        if provenance is not None:
            provenance[row.name] = observed
        await backend.complete_session(response["child_run"])
    finally:
        await backend.complete_session(session.run)


async def run_intent_rows(
    backend: Any, provenance: Optional[Dict[str, Provenance]] = None
) -> Dict[str, RowResult]:
    """Run :data:`INTENT_ROWS` on ``backend`` and return each row's
    (verdict, refusal). Every run is completed at the end. When
    ``provenance`` is a dict, each row's observed
    ``context.execution.intent_provenance`` is written into it, for
    :func:`compare_intent_rows_report`."""
    results: Dict[str, RowResult] = {}
    observed: Dict[str, Provenance] = {}
    await _root_rows(backend, results, observed)
    for row in INTENT_ROWS:
        if row.runs_as == CHILD:
            await _child_row(backend, row, results, observed)
    if provenance is not None:
        provenance.update(observed)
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
    """Where the two legs decided a row differently, other than by a pair
    :data:`LEG_EXCEPTIONS` holds, then where either leg departs from
    :data:`INTENT_ROWS`; ``[]`` when they agree and match."""
    problems: List[str] = []
    for row in INTENT_ROWS:
        left, right = networked.get(row.name), in_process.get(row.name)
        if legs_equivalent(left, right):
            continue
        problems.append(f"{row.name}: {left} networked, {right} in process")
    problems.extend(f"networked: {p}" for p in intent_row_problems(networked, NETWORKED))
    problems.extend(f"in process: {p}" for p in intent_row_problems(in_process, IN_PROCESS))
    return problems


@dataclass(frozen=True)
class IntentComparison:
    """The result of :func:`compare_intent_rows_report`. ``problems`` gate
    (they are exactly :func:`compare_intent_rows`); ``reported_not_gated``
    lists the rows whose observed provenance values differ between the legs,
    for a person to read. It never fails a check."""

    problems: List[str]
    reported_not_gated: List[str]


def compare_intent_rows_report(
    networked: Mapping[str, RowResult],
    in_process: Mapping[str, RowResult],
    networked_provenance: Optional[Mapping[str, Provenance]] = None,
    in_process_provenance: Optional[Mapping[str, Provenance]] = None,
) -> IntentComparison:
    """:func:`compare_intent_rows`, plus a "reported, not gated" section: each
    row whose observed ``intent_provenance`` differs between the legs (for
    example a sub-agent row that is ``absent`` in process and
    ``plugin_derived`` networked). Decisions are compared; provenance
    values are only reported."""
    reported: List[str] = []
    left = networked_provenance or {}
    right = in_process_provenance or {}
    for row in INTENT_ROWS:
        a, b = left.get(row.name), right.get(row.name)
        if a != b:
            reported.append(
                f"{row.name}: intent_provenance {a} networked, {b} in process (reported, not gated)"
            )
    return IntentComparison(compare_intent_rows(networked, in_process), reported)


__all__ = [
    "CHILD",
    "DECLARED_INTENT",
    "FINANCIAL_INTENT",
    "GREENFIELD_POLICY",
    "INTENT_ROWS",
    "IN_PROCESS",
    "WRITE_ACTION",
    "WRITE_TOOL",
    "IntentComparison",
    "IntentRow",
    "LegEquivalence",
    "APPROVAL_EQUIVALENCE",
    "legs_equivalent",
    "LEG_EXCEPTIONS",
    "NETWORKED",
    "ROOT",
    "SENSITIVE_INTENT",
    "compare_intent_rows",
    "compare_intent_rows_report",
    "expected_result",
    "intent_policies",
    "intent_row_problems",
    "run_intent_rows",
]
