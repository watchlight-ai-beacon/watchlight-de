"""A reserved governance action name cannot be an ADK tool's action.

``action_map`` values are checked when the plugin is built, and every
decision the plugin makes for a tool is checked again before the backend is
asked. Only the plugin's own model-turn decision (``chat``) is made under a
governance name.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from watchlight_core import GOVERNANCE_ACTIONS, ReservedActionError
from watchlight_core.results import REFUSAL_INVALID_REQUEST, refusal_of
from watchlight_adk import WatchlightPlugin

NAMES = sorted(GOVERNANCE_ACTIONS)
FORMS = [*NAMES, *(f'Action::"{n}"' for n in NAMES)]


class _SpyBackend:
    def __init__(self) -> None:
        self.actions: List[Any] = []

    async def authorize(self, **kwargs: Any) -> Dict[str, Any]:
        self.actions.append(kwargs.get("action"))
        return {"decision": "Allow", "reason": "", "details": {}}

    async def close(self) -> None:
        return None


def _plugin(**kwargs: Any) -> WatchlightPlugin:
    return WatchlightPlugin(agent_slug="agent-a", root_agent_name="a", log_decisions=False, **kwargs)


@pytest.mark.parametrize("form", FORMS)
def test_action_map_refuses_a_reserved_name_at_construction(form: str) -> None:
    with pytest.raises(ReservedActionError) as excinfo:
        _plugin(action_map={"reply_to_customer": form})
    assert "reply_to_customer" in str(excinfo.value)


def test_action_map_takes_a_tool_action() -> None:
    plugin = _plugin(action_map={"reply_to_customer": "send"})
    assert plugin.action_map == {"reply_to_customer": "send"}


@pytest.mark.asyncio
@pytest.mark.parametrize("form", FORMS)
async def test_a_tool_decision_under_a_reserved_name_never_reaches_the_backend(form: str) -> None:
    plugin = _plugin()
    spy = _SpyBackend()
    plugin.apdp = spy
    answer = await plugin._authorize_checked(
        principal='Agent::"a"', action=form, resource='Tool::"reply_to_customer"', context={}
    )
    assert answer["decision"] == "Deny"
    assert refusal_of(answer) == REFUSAL_INVALID_REQUEST
    assert spy.actions == []


@pytest.mark.asyncio
async def test_the_model_turn_decision_still_reaches_the_backend() -> None:
    plugin = _plugin()
    spy = _SpyBackend()
    plugin.apdp = spy
    answer = await plugin._authorize_checked(
        governance=True,
        principal='Agent::"a"',
        action='Action::"chat"',
        resource='Model::"gemini-chat"',
        context={},
    )
    assert answer["decision"] == "Allow"
    assert spy.actions == ['Action::"chat"']
