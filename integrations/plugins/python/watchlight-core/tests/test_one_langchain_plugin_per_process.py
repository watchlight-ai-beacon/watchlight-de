"""watchlight-langgraph and watchlight-deepagents on one agent: while one
plugin's run is live in the process, the other refuses to open a run with
OtherPluginGoverns, and works again once that run has ended. Before, a
deepagents-governed agent run inside a langgraph run opened a second root
run and every tool call was decided twice."""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest

pytest.importorskip("watchlight_langgraph")
pytest.importorskip("watchlight_deepagents")
pytest.importorskip("watchlight_engine")
agents = pytest.importorskip("langchain.agents")

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel  # noqa: E402
from langchain_core.messages import AIMessage, HumanMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402

from watchlight_core import InProcessClient  # noqa: E402
from watchlight_core.langchain_tool_backstop import OtherPluginGoverns  # noqa: E402
from watchlight_deepagents import WatchlightDeepAgentsPlugin  # noqa: E402
from watchlight_langgraph import WatchlightLangGraphPlugin  # noqa: E402

POLICIES = [
    {
        "name": "tools",
        "code": 'permit(principal is Agent, action == Action::"execute", resource);',
    },
    {"name": "model", "code": 'permit(principal is Agent, action, resource == Resource::"model");'},
]

ran: List[str] = []


@tool
def lookup(q: str) -> str:
    """Look something up."""
    ran.append("lookup")
    return "found"


class _Chat(GenericFakeChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any) -> "_Chat":
        return self


def _agent(middleware: list) -> Any:
    model = _Chat(
        messages=iter(
            [
                AIMessage(content="", tool_calls=[{"name": "lookup", "args": {"q": "x"}, "id": "call_1"}]),
                AIMessage(content="done"),
            ]
        )
    )
    return agents.create_agent(model, [lookup], middleware=middleware)


def _deepagents_middleware() -> Any:
    # A governed deep agent model call must use a known provider chat model
    # class or an allowed one; the scripted _Chat is allowed as plain chat.
    plugin = WatchlightDeepAgentsPlugin(
        governance=InProcessClient(POLICIES), allowed_model_classes=[f"{__name__}:_Chat"]
    )
    return plugin.middleware("research-agent")


def _langgraph() -> WatchlightLangGraphPlugin:
    return WatchlightLangGraphPlugin(governance=InProcessClient(POLICIES))


@pytest.fixture(autouse=True)
def _clear():
    ran.clear()


@pytest.mark.asyncio
async def test_a_deepagents_agent_inside_a_langgraph_run_is_refused():
    async with await _langgraph().start_run(agent_slug="research-agent"):
        with pytest.raises(OtherPluginGoverns) as err:
            await _agent([_deepagents_middleware()]).ainvoke({"messages": [HumanMessage("go")]})
    assert err.value.owner == "watchlight-deepagents"
    assert err.value.governing == "watchlight-langgraph"
    assert ran == [], "the tool must not run"


@pytest.mark.asyncio
async def test_a_langgraph_run_in_another_task_refuses_a_deepagents_root():
    opened = asyncio.Event()
    release = asyncio.Event()

    async def langgraph_run() -> None:
        async with await _langgraph().start_run(agent_slug="other-agent"):
            opened.set()
            await release.wait()

    task = asyncio.create_task(langgraph_run())
    await asyncio.wait_for(opened.wait(), timeout=10)
    try:
        with pytest.raises(OtherPluginGoverns):
            await _agent([_deepagents_middleware()]).ainvoke({"messages": [HumanMessage("go")]})
    finally:
        release.set()
        await task
    assert ran == []


@pytest.mark.asyncio
async def test_a_live_deepagents_root_refuses_a_langgraph_run():
    started = asyncio.Event()
    release = asyncio.Event()
    lg = _langgraph()

    @tool
    async def wait_here(q: str) -> str:
        """Wait until released."""
        started.set()
        await release.wait()
        return "released"

    model = _Chat(
        messages=iter(
            [
                AIMessage(content="", tool_calls=[{"name": "wait_here", "args": {"q": "x"}, "id": "call_w"}]),
                AIMessage(content="done"),
            ]
        )
    )
    deep_agent = agents.create_agent(model, [wait_here], middleware=[_deepagents_middleware()])
    task = asyncio.create_task(deep_agent.ainvoke({"messages": [HumanMessage("go")]}))
    await asyncio.wait_for(started.wait(), timeout=10)
    try:
        with pytest.raises(OtherPluginGoverns) as err:
            await lg.start_run(agent_slug="research-agent")
        assert err.value.owner == "watchlight-langgraph"
        assert err.value.governing == "watchlight-deepagents"
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=10)


@pytest.mark.asyncio
async def test_each_plugin_works_again_once_the_other_run_ended():
    async with await _langgraph().start_run(agent_slug="research-agent"):
        pass
    out = await _agent([_deepagents_middleware()]).ainvoke({"messages": [HumanMessage("go")]})
    assert ran == ["lookup"]
    assert out["messages"][-1].content == "done"
    async with await _langgraph().start_run(agent_slug="research-agent"):
        pass


@pytest.mark.asyncio
async def test_two_langgraph_runs_still_coexist():
    lg = _langgraph()
    async with await lg.start_run(agent_slug="research-agent"):
        async with await _langgraph().start_run(agent_slug="other-agent"):
            pass
