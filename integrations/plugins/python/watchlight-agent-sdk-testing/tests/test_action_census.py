"""The action census: every action a decision is sent for is classified."""

from __future__ import annotations

import asyncio

import pytest

from watchlight_core import GOVERNANCE_ACTIONS
from watchlight_core_testing import MockApdpClient
from watchlight_core_testing import action_census
from watchlight_core_testing.action_census import (
    recorded_actions,
    register_tool_actions,
    unclassified,
)


def test_an_unknown_action_is_unclassified() -> None:
    assert unclassified({"execute", 'Action::"spawn_subagent"', "grp/path", "transmogrify"}) == {
        "transmogrify"
    }


def test_a_registered_custom_action_is_a_tool_action() -> None:
    register_tool_actions("census-custom-verb")
    assert unclassified({"census-custom-verb", 'Action::"census-custom-verb"'}) == set()


@pytest.mark.parametrize("name", sorted(GOVERNANCE_ACTIONS) + ["", None])
def test_a_governance_action_or_an_empty_name_cannot_be_registered(name: object) -> None:
    with pytest.raises(ValueError):
        register_tool_actions(name)  # type: ignore[arg-type]


def test_a_mocked_decision_is_recorded() -> None:
    action_census.install()
    client = MockApdpClient()
    asyncio.run(
        client.authorize(
            principal='Agent::"a"',
            action='Action::"census-recorded"',
            resource='Resource::"r"',
            context={},
            execution_id="exec_x",
            session_id="ses_x",
        )
    )
    assert 'Action::"census-recorded"' in recorded_actions()
    # Registered here so the session's own census accepts it.
    register_tool_actions("census-recorded")
