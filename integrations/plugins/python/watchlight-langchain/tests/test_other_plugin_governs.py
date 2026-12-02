"""One LangChain-governing Watchlight plugin per process while a run is
live. A live langchain run refuses a langgraph or deepagents root, and a
live langgraph or deepagents run refuses a langchain root, with
``OtherPluginGoverns`` before anything is opened, registered or run."""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, List

import pytest
from langchain_core.tools import tool

from watchlight_core import root_admission
from watchlight_core_testing import MockApdpClient
from watchlight_langchain import OtherPluginGoverns, create_governed_agent
from watchlight_langchain import _lifecycle as lc

from _scripted import PROMPT, SCRIPTED_CHAT_MODEL, ScriptedChatModel, call, scripted, turns
from conftest import ROOT_SLUG, ROOT_UUID, nothing_open, terminals

ran: List[str] = []


@pytest.fixture(autouse=True)
def _clear() -> None:
    ran.clear()


def _mock() -> MockApdpClient:
    client = MockApdpClient(default_decision="Allow")
    client.known_agents[ROOT_SLUG] = ROOT_UUID
    return client


def _held(entered: asyncio.Event, release: asyncio.Event) -> Any:
    @tool
    async def hold(q: str) -> str:
        """Holds its run open until released."""
        entered.set()
        await release.wait()
        return "held"

    return hold


@tool
def lookup(q: str) -> str:
    """Look something up."""
    ran.append("lookup")
    return "found"


async def _while_live(start: Callable[[Any], Awaitable[Any]], check: Callable[[], Awaitable[None]]) -> None:
    """Run ``start`` until its run is live inside a held tool, run
    ``check`` from an unrelated task, then let the first run finish."""
    entered, release = asyncio.Event(), asyncio.Event()
    first = asyncio.ensure_future(start(_held(entered, release)))
    waiting = asyncio.ensure_future(entered.wait())
    await asyncio.wait({first, waiting}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
    if not entered.is_set():
        waiting.cancel()
        await first  # raises what stopped the first run
        raise AssertionError("the first run never reached its held tool")
    try:
        await asyncio.ensure_future(check())
    finally:
        release.set()
        await asyncio.wait_for(first, 10)


# ── langchain first ───────────────────────────────────────────────────


def _langchain_agent(plugin: Any, held: Any) -> Any:
    return create_governed_agent(scripted(call("hold")), [held], agent_slug=ROOT_SLUG, plugin=plugin)


async def test_a_live_langchain_run_refuses_a_langgraph_root(plugin, mock_apdp):
    from watchlight_langgraph import WatchlightLangGraphPlugin
    from watchlight_langgraph import tool_gate

    mock_apdp.default_decision = "Allow"
    other = _mock()
    graph_plugin = WatchlightLangGraphPlugin(apdp_url="https://apdp.test")
    graph_plugin.apdp = other

    async def check() -> None:
        with pytest.raises(OtherPluginGoverns) as err:
            await graph_plugin.start_run(agent_slug=ROOT_SLUG)
        assert (err.value.owner, err.value.governing) == (tool_gate.OWNER, lc.OWNER)

    await _while_live(lambda held: _langchain_agent(plugin, held).ainvoke(PROMPT), check)
    assert other.published_events == [] and other.authorize_calls == []
    assert terminals(mock_apdp) == ["execution_completed"] and nothing_open()


async def test_a_live_langchain_run_refuses_a_deepagents_root(plugin, mock_apdp):
    from langchain.agents import create_agent

    from watchlight_deepagents import WatchlightDeepAgentsPlugin
    from watchlight_deepagents import middleware as da_middleware

    mock_apdp.default_decision = "Allow"
    other = _mock()
    deep_plugin = WatchlightDeepAgentsPlugin(
        apdp_url="https://apdp.test", allowed_model_classes=[SCRIPTED_CHAT_MODEL]
    )
    deep_plugin.apdp = other
    deep_model = scripted(call("lookup"))
    deep = create_agent(deep_model, [lookup], middleware=[deep_plugin.middleware(ROOT_SLUG)])

    async def check() -> None:
        with pytest.raises(OtherPluginGoverns) as err:
            await deep.ainvoke(PROMPT)
        assert (err.value.owner, err.value.governing) == (da_middleware.OWNER, lc.OWNER)

    await _while_live(lambda held: _langchain_agent(plugin, held).ainvoke(PROMPT), check)
    assert ran == [] and deep_model.calls == 0
    assert other.published_events == []
    assert root_admission._pending_roots == 0


# ── the other plugin first ────────────────────────────────────────────


async def _refused_langchain_root(plugin: Any, mock_apdp: Any, governing: str) -> None:
    model = scripted(call("lookup"))
    agent = create_governed_agent(model, [lookup], agent_slug=ROOT_SLUG, plugin=plugin)
    with pytest.raises(OtherPluginGoverns) as err:
        await agent.ainvoke(PROMPT)
    assert (err.value.owner, err.value.governing) == (lc.OWNER, governing)
    assert ran == [] and model.calls == 0
    assert mock_apdp.published_events == [] and mock_apdp.authorize_calls == []
    assert not lc._REGISTRY and root_admission._pending_roots == 0


async def test_a_live_langgraph_run_refuses_a_langchain_root(plugin, mock_apdp):
    from langchain.agents import create_agent

    from watchlight_langgraph import WatchlightLangGraphPlugin
    from watchlight_langgraph import tool_gate

    graph_plugin = WatchlightLangGraphPlugin(
        apdp_url="https://apdp.test", allowed_model_classes=[SCRIPTED_CHAT_MODEL]
    )
    graph_plugin.apdp = _mock()

    async def start(held: Any) -> None:
        async with await graph_plugin.start_run(agent_slug=ROOT_SLUG):
            await create_agent(ScriptedChatModel(messages=turns(call("hold"))), [held]).ainvoke(PROMPT)

    await _while_live(start, lambda: _refused_langchain_root(plugin, mock_apdp, tool_gate.OWNER))
    with tool_gate._lock:
        tool_gate._live.clear()


async def test_a_live_deepagents_run_refuses_a_langchain_root(plugin, mock_apdp):
    from langchain.agents import create_agent

    from watchlight_deepagents import WatchlightDeepAgentsPlugin
    from watchlight_deepagents import middleware as da_middleware

    deep_plugin = WatchlightDeepAgentsPlugin(
        apdp_url="https://apdp.test", allowed_model_classes=[SCRIPTED_CHAT_MODEL]
    )
    deep_plugin.apdp = _mock()

    async def start(held: Any) -> None:
        deep = create_agent(
            scripted(call("hold")), [held], middleware=[deep_plugin.middleware(ROOT_SLUG)]
        )
        await deep.ainvoke(PROMPT)

    await _while_live(start, lambda: _refused_langchain_root(plugin, mock_apdp, da_middleware.OWNER))


async def test_an_explicit_langchain_run_is_live_for_the_rule(plugin, mock_apdp):
    from watchlight_langgraph import WatchlightLangGraphPlugin

    graph_plugin = WatchlightLangGraphPlugin(apdp_url="https://apdp.test")
    graph_plugin.apdp = _mock()
    async with await plugin.start_run(ROOT_SLUG):
        with pytest.raises(OtherPluginGoverns):
            await graph_plugin.start_run(agent_slug=ROOT_SLUG)
    # Closed: it no longer blocks.
    handle = await graph_plugin.start_run(agent_slug=ROOT_SLUG)
    await handle.complete()
