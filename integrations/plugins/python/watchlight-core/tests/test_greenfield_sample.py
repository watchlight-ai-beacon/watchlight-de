"""The greenfield sample policy and the closed set of governance actions.

``greenfield_require_declared_policy()`` forbids every action but
``GOVERNANCE_ACTIONS`` until the run declares. Every tool-call shape a plugin
sends is refused through a run handle on the in-process engine until the run
declares, and allowed after; every governance action is left alone.
"""

from uuid import uuid4

import pytest

pytest.importorskip("watchlight_engine")

import watchlight_core  # noqa: E402
from watchlight_core.actions import ACTION_CONVENTIONS, DEFAULT_ACTION  # noqa: E402
from watchlight_core.greenfield import (  # noqa: E402
    GOVERNANCE,
    GOVERNANCE_ACTIONS,
    TOOL,
    TOOL_ACTIONS,
    classify_action,
    greenfield_require_declared_policy,
)
from watchlight_core.in_process_client import InProcessClient  # noqa: E402
from watchlight_core.results import REFUSAL_POLICY  # noqa: E402
from watchlight_core_testing.action_census import register_tool_actions  # noqa: E402

PERMIT_ALL = "permit(principal, action, resource);"

# ``archive`` stands for a custom ``action=``: the action census reads it as a
# tool action.
register_tool_actions("archive")
INTENT = {"objective": "Tidy the reports", "category": "research"}

#: Every tool-call shape the plugins send: the core verbs, DeepAgents'
#: ``write``, an AWS Bedrock ``<group>/<path>`` and a custom ``action=``.
TOOL_SHAPES = sorted(TOOL_ACTIONS) + ["research_tools/write_ledger_entry", "archive"]


def test_the_governance_actions_are_exactly_these() -> None:
    assert isinstance(GOVERNANCE_ACTIONS, frozenset)
    assert GOVERNANCE_ACTIONS == {
        "spawn_subagent", "open_declared_root", "chat", "invoke_agent_version"
    }
    assert watchlight_core.GOVERNANCE_ACTIONS is GOVERNANCE_ACTIONS
    assert watchlight_core.greenfield_require_declared_policy is greenfield_require_declared_policy


def test_no_action_is_both_a_tool_and_a_governance_action() -> None:
    assert not (GOVERNANCE_ACTIONS & TOOL_ACTIONS)
    assert DEFAULT_ACTION in TOOL_ACTIONS
    for _prefixes, verb in ACTION_CONVENTIONS:
        assert verb in TOOL_ACTIONS


@pytest.mark.parametrize(
    "action, expected",
    [
        ("spawn_subagent", GOVERNANCE),
        ('Action::"chat"', GOVERNANCE),
        ("execute", TOOL),
        ('Action::"write"', TOOL),
        ("research_tools/write_ledger_entry", TOOL),
        ("research_tools/", TOOL),
        ("archive", None),
        ("", None),
        ("/path", None),
        ("spawn_subagent ", None),
    ],
)
def test_classify_action(action: str, expected: object) -> None:
    assert classify_action(action) == expected


def test_the_rendered_policy_names_every_governance_action_and_only_those() -> None:
    text = greenfield_require_declared_policy()
    assert text.startswith('@id("greenfield-require-declared-intent")\nforbid(principal, action, resource)')
    for action in GOVERNANCE_ACTIONS:
        assert f'Action::"{action}"' in text
    assert text.count('Action::"') == len(GOVERNANCE_ACTIONS)
    assert 'context.execution.intent_provenance == "declared"' in text


def _handle(client: InProcessClient):
    from watchlight_core.run_handle import BaseRunHandle
    from watchlight_core.telemetry import GovernanceTelemetry

    class Plugin(GovernanceTelemetry):
        def __init__(self) -> None:
            super().__init__()
            self.apdp = client
            self.tenant_id = None
            self.log_decisions = False

    handle = BaseRunHandle(plugin=Plugin(), agent_uuid=str(uuid4()), session_id="ses_x")
    handle._aentered = True
    return handle


def _client(*codes: str) -> InProcessClient:
    return InProcessClient(
        [{"name": f"p{i}", "code": c} for i, c in enumerate(codes)], audit_path=None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("action", TOOL_SHAPES)
async def test_every_tool_shape_is_refused_until_the_run_declares(action: str) -> None:
    handle = _handle(_client(PERMIT_ALL, greenfield_require_declared_policy()))
    undeclared = await handle.authorize_action_detailed(action=action, resource="report")
    assert (undeclared.decision, undeclared.refusal) == ("deny", REFUSAL_POLICY)
    declared = await handle.authorize_action_detailed(action=action, resource="report", intent=INTENT)
    assert declared.decision == "allow"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    # ``open_declared_root`` is decided only when a run opens; a client
    # decision naming it is refused whatever the policies say.
    "action", sorted(GOVERNANCE_ACTIONS - {"open_declared_root"})
)
async def test_the_governance_actions_are_left_alone(action: str) -> None:
    handle = _handle(_client(PERMIT_ALL, greenfield_require_declared_policy()))
    result = await handle.authorize_action_detailed(action=action, resource="report")
    assert result.decision == "allow"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", TOOL_SHAPES)
async def test_without_the_sample_every_tool_shape_is_allowed(action: str) -> None:
    handle = _handle(_client(PERMIT_ALL))
    result = await handle.authorize_action_detailed(action=action, resource="report")
    assert result.decision == "allow"
