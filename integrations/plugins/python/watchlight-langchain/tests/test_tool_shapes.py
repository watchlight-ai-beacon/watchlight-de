"""Tool-call shapes beyond one call per turn: parallel calls, structured
output, and a tool a middleware adds."""

from __future__ import annotations

from typing import Any, List

import pytest
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from pydantic import BaseModel

from watchlight_langchain import REFUSED_MESSAGE, WatchlightLangChainPlugin, create_governed_agent

from _scripted import PROMPT, ScriptedChatModel, ScriptedEndpoint, call, scripted
from conftest import ROOT_SLUG, nothing_open, terminals

langchain_anthropic = pytest.importorskip("langchain_anthropic")
ran: List[str] = []


@tool
def lookup(q: str) -> str:
    """Look something up."""
    ran.append(f"lookup:{q}")
    return "found"


@tool
def send_email(to: str) -> str:
    """Send an email."""
    ran.append("send_email")
    return "sent"


class Answer(BaseModel):
    text: str


@pytest.fixture(autouse=True)
def _clear() -> None:
    ran.clear()


async def test_parallel_tool_calls_are_each_decided(plugin, mock_apdp):
    mock_apdp.decisions[("execute", "lookup")] = "Allow"
    model = ScriptedChatModel(messages=iter([
        AIMessage(content="", tool_calls=[
            {"name": "lookup", "args": {"q": "a"}, "id": "c1", "type": "tool_call"},
            {"name": "send_email", "args": {"to": "b"}, "id": "c2", "type": "tool_call"},
            {"name": "lookup", "args": {"q": "c"}, "id": "c3", "type": "tool_call"},
        ]),
        AIMessage(content="done"),
    ]))
    out = await create_governed_agent(model, [lookup, send_email], agent_slug=ROOT_SLUG, plugin=plugin).ainvoke(PROMPT)
    assert sorted(ran) == ["lookup:a", "lookup:c"]
    assert len(mock_apdp.authorize_calls) == 3
    results = {m.tool_call_id: (m.status, m.content) for m in out["messages"] if isinstance(m, ToolMessage)}
    assert results["c2"] == ("error", REFUSED_MESSAGE)
    assert results["c1"][0] == results["c3"][0] == "success"
    assert nothing_open()


def _structured_agent(mock_apdp: Any, endpoint: Any, response_format: Any) -> Any:
    plugin = WatchlightLangChainPlugin(apdp_url="http://localhost", tenant_id="acme", log_decisions=False)
    plugin.apdp = mock_apdp
    model = langchain_anthropic.ChatAnthropic(
        model="claude-sonnet-5-5", api_key="not-a-key", base_url=endpoint.url, max_retries=0
    )
    return create_governed_agent(model, [lookup], agent_slug=ROOT_SLUG, plugin=plugin, response_format=response_format)


@pytest.mark.parametrize("strategy", ["tool", "provider"])
async def test_structured_output_is_not_a_tool_call(mock_apdp, strategy):
    """The structured answer is the model's output, not a tool: it is not
    decided and not refused, even with every tool denied."""
    from langchain.agents.structured_output import ProviderStrategy, ToolStrategy

    mock_apdp.default_decision = "Deny"
    if strategy == "tool":
        answer = AIMessage(content="", tool_calls=[{"name": "Answer", "args": {"text": "hi"}, "id": "s1", "type": "tool_call"}])
        response_format: Any = ToolStrategy(Answer)
    else:
        answer = AIMessage(content='{"text": "hi"}')
        response_format = ProviderStrategy(Answer)
    endpoint = ScriptedEndpoint([answer])
    try:
        out = await _structured_agent(mock_apdp, endpoint, response_format).ainvoke(PROMPT)
    finally:
        endpoint.close()
    assert out["structured_response"] == Answer(text="hi")
    assert mock_apdp.authorize_calls == []
    assert terminals(mock_apdp) == ["execution_completed"] and nothing_open()


async def test_a_tool_a_middleware_adds_is_decided_on_its_name(plugin, mock_apdp):
    @tool
    def secret_op(q: str) -> str:
        """Added by a middleware."""
        ran.append("secret_op")
        return "x"

    class AddsTool(AgentMiddleware):
        tools = [secret_op]

    agent = create_governed_agent(
        scripted(call("secret_op")), [], agent_slug=ROOT_SLUG, plugin=plugin, middleware=[AddsTool()]
    )
    await agent.ainvoke(PROMPT)
    assert ran == []
    assert [c["resource"] for c in mock_apdp.authorize_calls] == ['Resource::"secret_op"']
    assert nothing_open()
