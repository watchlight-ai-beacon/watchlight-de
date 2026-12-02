"""No argument value and no prompt text leaves the process: the decision
service sees argument names, count and types only, and no published event
carries a value, for tool calls and for model calls."""

from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from watchlight_langchain import create_governed_agent

from _scripted import ScriptedChatModel, call, scripted
from conftest import ROOT_SLUG

SECRET = "sk-live-do-not-send-0123456789"
PROMPT_SECRET = "patient-record-4471-do-not-send"


@tool
def send_email(to: str, body: str) -> str:
    """Send an email."""
    return "sent"


def _everything_sent(mock_apdp: Any) -> str:
    return json.dumps(
        {"authorize": mock_apdp.authorize_calls, "events": mock_apdp.published_events},
        default=repr,
    )


async def test_no_argument_value_reaches_the_decision_service(plugin, mock_apdp):
    mock_apdp.default_decision = "Allow"
    agent = create_governed_agent(
        scripted(call("send_email", {"to": SECRET, "body": SECRET})),
        [send_email],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
    )
    await agent.ainvoke({"messages": [{"role": "user", "content": "go"}]})
    (decision,) = mock_apdp.authorize_calls
    assert decision["context"]["tool_args"] == {
        "arg_count": 2,
        "arg_names": ["body", "to"],
        "arg_types": {"body": "str", "to": "str"},
    }
    sent = _everything_sent(mock_apdp)
    assert SECRET not in sent
    (observed,) = [e for e in mock_apdp.published_events if e["event_type"] == "tool_call_observed"]
    assert observed["payload"]["input_summary"] == "2 args: to(str), body(str)"
    assert observed["payload"]["arg_key_summary"] == "body,to"


async def test_no_prompt_or_answer_text_leaves_with_a_model_call(plugin, mock_apdp):
    model = ScriptedChatModel(messages=iter([AIMessage(content=f"answer {PROMPT_SECRET}")]))
    agent = create_governed_agent(model, [], agent_slug=ROOT_SLUG, plugin=plugin)
    out = await agent.ainvoke(
        {"messages": [{"role": "user", "content": f"summarise {PROMPT_SECRET}"}]}
    )
    assert PROMPT_SECRET in out["messages"][-1].content  # the model did answer
    (model_call,) = [
        e for e in mock_apdp.published_events if e["event_type"] == "api_request_observed"
    ]
    assert model_call["payload"]["resource"]["identifier"] == "scripted-local-model"
    assert (model_call["payload"]["method"], model_call["payload"]["path"]) == ("", "")
    assert PROMPT_SECRET not in _everything_sent(mock_apdp)


async def test_a_system_prompt_does_not_leave_either(plugin, mock_apdp):
    agent = create_governed_agent(
        ScriptedChatModel(messages=iter([AIMessage(content="ok")])),
        [],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
        system_prompt=f"You hold {PROMPT_SECRET}.",
    )
    await agent.ainvoke({"messages": [{"role": "user", "content": "hi"}]})
    assert PROMPT_SECRET not in _everything_sent(mock_apdp)
