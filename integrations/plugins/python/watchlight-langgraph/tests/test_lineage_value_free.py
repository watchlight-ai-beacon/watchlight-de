"""No tool argument value leaves the process in a lineage event.

A governed ReAct turn runs a real ``create_agent`` graph with a scripted
model against a recording backend; nothing leaves the machine. The tool
call's argument holds a sentinel value. The run's handler also receives
the plan-stage ``on_agent_action`` hook a ReAct agent executor fires for
the same call. Every event the backend records, of every type, must be
free of the sentinel: lineage carries argument names and types only.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from langchain_core.agents import AgentAction
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from watchlight_core_testing import MockApdpClient

from watchlight_langgraph import WatchlightLangGraphPlugin

from .scripted_anthropic import ScriptedChat

AGENT_UUID = "11111111-1111-4111-8111-111111111111"
SENTINEL = "SENTINEL-7f3a"

agents = pytest.importorskip("langchain.agents")


@tool
def lookup_account(account: str) -> str:
    """Look up an account."""
    return "found"


class _Backend(MockApdpClient):
    """Allows every action; records every published batch."""

    def __init__(self) -> None:
        super().__init__(default_decision="Allow")
        self.known_agents["research-analyst"] = AGENT_UUID


def _plugin(backend: MockApdpClient) -> WatchlightLangGraphPlugin:
    plugin = WatchlightLangGraphPlugin(apdp_url="https://server.test")
    plugin.apdp = backend  # type: ignore[assignment]
    return plugin


def _events_of(events: List[Dict[str, Any]], event_type: str) -> List[Dict[str, Any]]:
    return [e for e in events if e.get("event_type") == event_type]


@pytest.mark.asyncio
async def test_a_tool_argument_value_never_reaches_lineage() -> None:
    backend = _Backend()
    model = ScriptedChat(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "lookup_account", "args": {"account": SENTINEL}, "id": "call_1"}
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    agent = agents.create_agent(model, [lookup_account])

    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handler = handle.callback_handler(async_handler=True)
        # The plan-stage hook a ReAct agent executor fires for the call.
        await handler.on_agent_action(
            action=AgentAction(
                tool="lookup_account",
                tool_input={"account": SENTINEL},
                log="",
            ),
            run_id="run_plan",
            parent_run_id="run_root",
        )
        await agent.ainvoke(
            {"messages": [HumanMessage("look up the account")]},
            config={"callbacks": [handler]},
        )

    events = backend.published_events
    for event in events:
        rendered = json.dumps(event, default=str)
        assert SENTINEL not in rendered, (
            f"a {event.get('event_type')} event carried a tool argument value"
        )

    # Not vacuous: the plan, the tool call and the model calls are in lineage.
    plans = _events_of(events, "plan_observed")
    assert plans, "the plan event must be in lineage"
    assert plans[0]["payload"]["intended_tools"] == ["lookup_account"]
    assert plans[0]["payload"]["rationale"] == "1 args: account(str)"
    assert _events_of(events, "tool_call_observed"), "the tool call must be in lineage"
    assert _events_of(events, "api_request_observed"), "the model calls must be in lineage"
