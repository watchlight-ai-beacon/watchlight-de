"""No tool argument value, prompt text or model output text leaves the
process in a lineage event.

A governed ReAct turn runs a real ``create_agent`` graph with a scripted
model against a recording backend; nothing leaves the machine. A sentinel
value sits in the tool call's argument, in the system prompt and in the
model's final answer. The run's handler also receives the hooks a ReAct
agent executor fires for the same turn: the plan-stage
``on_agent_action`` and ``on_agent_finish``. Every event the
backend records, of every type, must be free of the sentinel: lineage
carries argument names and types, and counts, only.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from langchain_core.agents import AgentAction, AgentFinish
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
async def test_no_argument_prompt_or_output_text_reaches_lineage() -> None:
    backend = _Backend()
    model = ScriptedChat(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "lookup_account", "args": {"account": SENTINEL}, "id": "call_1"}
                ],
            ),
            AIMessage(content=f"the account is {SENTINEL}"),
        ]
    )
    agent = agents.create_agent(
        model, [lookup_account], system_prompt=f"{SENTINEL} You look up accounts."
    )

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
        # The hook a ReAct agent executor fires with the answer.
        await handler.on_agent_finish(
            finish=AgentFinish(
                return_values={"output": f"the account is {SENTINEL}"},
                log=f"Final answer: {SENTINEL}",
            ),
            run_id="run_finish",
            parent_run_id="run_root",
        )

    events = backend.published_events
    for event in events:
        rendered = json.dumps(event, default=str)
        assert SENTINEL not in rendered, (
            f"a {event.get('event_type')} event carried an argument value, "
            "prompt text or model output text"
        )

    # Not vacuous: the plan, the tool call and the model calls are in lineage.
    plans = _events_of(events, "plan_observed")
    assert plans, "the plan event must be in lineage"
    assert plans[0]["payload"]["intended_tools"] == ["lookup_account"]
    assert "rationale" not in plans[0]["payload"]
    assert _events_of(events, "tool_call_observed"), "the tool call must be in lineage"
    # The handler's value-free summary reaches the published tool event.
    assert _events_of(events, "tool_call_observed")[0]["payload"]["input_summary"] == "1 args: account(str)"
    model_calls = _events_of(events, "api_request_observed")
    assert model_calls, "the model calls must be in lineage"
    assert model_calls[0]["metadata"]["prompt_summary"] == "2 messages"
    # The agent's finish does not end the run: the run's close sends its one
    # terminal event, which carries no outcome text.
    (finished,) = _events_of(events, "execution_completed")
    assert finished["metadata"]["source"] == "langgraph.run_handle_close"
    assert finished["payload"]["outcome"] == "completed"
