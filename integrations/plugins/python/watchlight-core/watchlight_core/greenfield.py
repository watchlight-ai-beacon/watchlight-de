"""The greenfield sample policy: refuse every action until the run has
declared its intent, except the governance decisions a run needs before it
can declare.

:data:`GOVERNANCE_ACTIONS` is the closed set of those actions, by exact
name. :func:`greenfield_require_declared_policy` renders the one sample
policy from it; the docs show that text.

How the set was found: every plugin's test suite and the cross-backend
scenario were run with a recorder on the decisions they send, and each action
name seen was classified with :func:`classify_action`. A test in each
plugin's suite keeps that census: an action name that is in neither
:data:`GOVERNANCE_ACTIONS` nor :data:`TOOL_ACTIONS` fails it.
"""

from __future__ import annotations

import re
from typing import FrozenSet, Optional

from .actions import ACTION_CONVENTIONS, DEFAULT_ACTION

#: The governance decisions a run needs before it can declare its intent:
#:
#: * ``spawn_subagent``: starting a sub-agent;
#: * ``open_declared_root``: opening a declared root run (decided by a
#:   networked policy service when a run opens);
#: * ``chat``: a model-turn decision, where a plugin authorizes one (Google
#:   ADK, before each model call);
#: * ``invoke_agent_version``: the run-setup decision before a numbered AWS
#:   Bedrock agent version is invoked.
GOVERNANCE_ACTIONS: FrozenSet[str] = frozenset(
    {"spawn_subagent", "open_declared_root", "chat", "invoke_agent_version"}
)

#: The tool-call action names the plugins send: the core verbs
#: (:data:`~watchlight_core.actions.DEFAULT_ACTION` and every verb in
#: :data:`~watchlight_core.actions.ACTION_CONVENTIONS`) and DeepAgents'
#: ``write``. An AWS Bedrock action-group call is ``<group>/<path>``
#: (see :func:`classify_action`), and a custom ``action=`` names its own.
TOOL_ACTIONS: FrozenSet[str] = frozenset(
    {DEFAULT_ACTION, "write", *(verb for _prefixes, verb in ACTION_CONVENTIONS)}
)

#: An AWS Bedrock action-group call: ``<action group>/<API path>``.
_BEDROCK_ACTION_GROUP = re.compile(r"[^/\s]+/\S*")

GOVERNANCE = "governance"
TOOL = "tool"


def classify_action(action: str) -> Optional[str]:
    """``"governance"`` for a name in :data:`GOVERNANCE_ACTIONS`, ``"tool"``
    for a name in :data:`TOOL_ACTIONS` or an AWS Bedrock ``<group>/<path>``,
    else ``None`` (not classified). A ``Action::"<name>"`` reference is read
    as its name."""
    match = re.fullmatch(r'Action::"(.*)"', action)
    name = match.group(1) if match else action
    if name in GOVERNANCE_ACTIONS:
        return GOVERNANCE
    if name in TOOL_ACTIONS or _BEDROCK_ACTION_GROUP.fullmatch(name):
        return TOOL
    return None


#: The ``@id`` of the sample policy.
GREENFIELD_POLICY_ID = "greenfield-require-declared-intent"


def greenfield_require_declared_policy() -> str:
    """The greenfield sample policy, rendered from
    :data:`GOVERNANCE_ACTIONS`: it forbids every action other than those
    governance actions unless the decision's
    ``context.execution.intent_provenance`` is ``declared``. Each key is
    tested with ``has`` first, so a decision without it stays refused."""
    actions = ", ".join(f'Action::"{name}"' for name in sorted(GOVERNANCE_ACTIONS))
    return (
        f'@id("{GREENFIELD_POLICY_ID}")\n'
        "forbid(principal, action, resource)\n"
        "when {\n"
        f"    !(action in [{actions}])\n"
        "}\n"
        "unless {\n"
        "    context has execution &&\n"
        "    context.execution has intent_provenance &&\n"
        '    context.execution.intent_provenance == "declared"\n'
        "};"
    )


__all__ = [
    "GOVERNANCE",
    "GOVERNANCE_ACTIONS",
    "GREENFIELD_POLICY_ID",
    "TOOL",
    "TOOL_ACTIONS",
    "classify_action",
    "greenfield_require_declared_policy",
]
