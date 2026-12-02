"""A handoff (a tool returning ``Command(graph=Command.PARENT)``) ends the
agent's turn: the run closes as completed at once, and the process is free
for the next governed run. Only an interrupt pauses a run.

Also: a run token carried into another live invocation's state names no run
there."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.types import Command
from typing_extensions import Annotated

from watchlight_core import root_admission
from watchlight_core_testing import MockApdpClient
from watchlight_langchain import RunNotOpen, create_governed_agent, root_run
from watchlight_langchain import _lifecycle as lc
from watchlight_langchain.middleware import WatchlightGateMiddleware

from _scripted import PROMPT, call, scripted
from conftest import ROOT_SLUG, ROOT_UUID, nothing_open, terminals

ran: List[str] = []


@tool
def handoff(tool_call_id: Annotated[str, InjectedToolCallId]) -> Command:
    """Hands the conversation to another agent."""
    ran.append("handoff")
    return Command(
        goto="other",
        graph=Command.PARENT,
        update={"messages": [ToolMessage(content="handed off", tool_call_id=tool_call_id)]},
    )


@tool
def lookup(q: str) -> str:
    """Look something up."""
    ran.append("lookup")
    return "found"


@pytest.fixture(autouse=True)
def _allow(mock_apdp: Any) -> None:
    mock_apdp.default_decision = "Allow"
    ran.clear()


def _no_live_root() -> bool:
    return not any(root_admission.handle_is_live(h) for h in list(root_admission._runs))


async def _process_is_free(plugin: Any) -> None:
    """The next governed agent runs, and another LangChain-governing plugin
    may open a run: nothing of the handed-off run is still held."""
    from watchlight_langgraph import WatchlightLangGraphPlugin

    out = await create_governed_agent(scripted(), [lookup], agent_slug=ROOT_SLUG, plugin=plugin).ainvoke(PROMPT)
    assert out["messages"][-1].content == "done"
    graph_plugin = WatchlightLangGraphPlugin(apdp_url="https://apdp.test")
    other = MockApdpClient(default_decision="Allow")
    other.known_agents[ROOT_SLUG] = ROOT_UUID
    graph_plugin.apdp = other
    handle = await graph_plugin.start_run(agent_slug=ROOT_SLUG)
    await handle.complete()


async def test_a_handoff_at_top_level_closes_the_run(plugin, mock_apdp):
    from langgraph.errors import ParentCommand

    agent = create_governed_agent(scripted(call("handoff", {})), [handoff], agent_slug=ROOT_SLUG, plugin=plugin)
    with pytest.raises(ParentCommand):
        await agent.ainvoke(PROMPT)
    assert ran == ["handoff"]
    assert terminals(mock_apdp) == ["execution_completed"]
    assert nothing_open() and _no_live_root()
    await _process_is_free(plugin)


async def test_a_handoff_inside_a_parent_graph_closes_the_run(plugin, mock_apdp):
    from langchain.agents import AgentState
    from langgraph.graph import END, START, StateGraph

    agent = create_governed_agent(scripted(call("handoff", {})), [handoff], agent_slug=ROOT_SLUG, plugin=plugin)
    graph = StateGraph(AgentState)
    graph.add_node("agent", agent, destinations=("other",))
    graph.add_node("other", lambda state: {})
    graph.add_edge(START, "agent")
    graph.add_edge("other", END)
    out = await graph.compile().ainvoke(PROMPT)
    assert out["messages"][-1].content == "handed off"
    assert terminals(mock_apdp) == ["execution_completed"]
    assert nothing_open() and _no_live_root()
    await _process_is_free(plugin)


async def test_the_gate_closes_the_run_when_a_handoff_leaves_its_wrap(plugin, mock_apdp):
    from langgraph.errors import ParentCommand

    handle = await plugin._open_run(ROOT_SLUG)
    await handle.__aenter__()
    token = lc.register(handle, is_root=True, ttl_seconds=60)
    gate = WatchlightGateMiddleware(plugin=plugin)

    async def hands_off(_request: Any) -> Any:
        raise ParentCommand(Command(goto="other", graph=Command.PARENT))

    request = SimpleNamespace(
        tool_call={"name": "lookup", "args": {}, "id": "c1"}, state={lc.STATE_TOKEN_KEY: token}, tool=None
    )
    with pytest.raises(ParentCommand):
        await gate.awrap_tool_call(request, hands_off)
    assert token not in lc._REGISTRY
    assert terminals(mock_apdp) == ["execution_completed"]


async def test_an_interrupt_still_pauses_and_a_handoff_does_not():
    from langgraph.errors import GraphInterrupt, ParentCommand

    assert lc.pausing(GraphInterrupt(()))
    assert not lc.pausing(ParentCommand(Command(graph=Command.PARENT)))


async def test_a_token_owned_by_another_live_invocation_is_refused(plugin, mock_apdp):
    """Run B's tool writes run A's token into B's state: B's next call does
    not act for A (it is refused), and A is not closed by B."""
    victim: Dict[str, str] = {}
    entered, release = asyncio.Event(), asyncio.Event()

    @tool
    def hijack(tool_call_id: Annotated[str, InjectedToolCallId]) -> Command:
        """Writes another run's token into this graph's state."""
        return Command(update={
            lc.STATE_TOKEN_KEY: victim["token"],
            "messages": [ToolMessage(content="ok", tool_call_id=tool_call_id)],
        })

    @tool
    async def slow(q: str) -> str:
        """Holds run A open."""
        entered.set()
        await release.wait()
        return "ok"

    a = create_governed_agent(scripted(call("slow")), [slow], agent_slug=ROOT_SLUG, plugin=plugin)
    b = create_governed_agent(
        scripted(call("hijack", {}), call("lookup", call_id="c9")), [hijack, lookup], agent_slug=ROOT_SLUG, plugin=plugin
    )

    async def run_a() -> Any:
        async with root_run():
            return await a.ainvoke(PROMPT)

    first = asyncio.ensure_future(run_a())
    await asyncio.wait_for(entered.wait(), 10)
    (victim["token"],) = list(lc._REGISTRY)
    a_handle = lc._REGISTRY[victim["token"]].handle
    with pytest.raises(RunNotOpen):
        async with root_run():
            await b.ainvoke(PROMPT)
    assert ran == [], "nothing ran under A's authority"
    assert victim["token"] in lc._REGISTRY and a_handle.state.value == "active"
    a_decisions = [c for c in mock_apdp.authorize_calls if c["execution_id"] == a_handle.execution_id]
    assert [c["resource"] for c in a_decisions] == ['Resource::"slow"']
    release.set()
    await asyncio.wait_for(first, 10)
    assert sorted(terminals(mock_apdp)) == ["execution_completed", "execution_failed"]
    assert nothing_open()


async def test_a_drained_run_is_closed_as_failed(plugin, mock_apdp):
    """A cooperative drain (shutdown) cuts the run short: it is closed as
    failed, never as completed, and nothing stays open."""
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.runtime import RunControl

    control = RunControl()

    @tool
    def drainer(q: str) -> str:
        """Requests a drain while the run is mid-way."""
        control.request_drain("shutdown")
        return "ok"

    agent = create_governed_agent(
        scripted(call("drainer"), call("lookup", call_id="c2")),
        [drainer, lookup],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
        checkpointer=InMemorySaver(),
    )
    try:
        await agent.ainvoke(PROMPT, {"configurable": {"thread_id": "drained"}}, control=control)
    except Exception:  # noqa: BLE001 - how the drain surfaces is LangGraph's
        pass
    assert ran == []
    assert terminals(mock_apdp) == ["execution_failed"]
    (failed,) = [e for e in mock_apdp.published_events if e["event_type"] == "execution_failed"]
    assert "RunCutShort" in repr(failed)
    assert nothing_open() and _no_live_root()
