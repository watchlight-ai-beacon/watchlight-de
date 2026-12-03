"""watchlight-langchain beside watchlight-langgraph and watchlight-deepagents.

One LangChain-governing Watchlight plugin per process while a run is live: a
live langchain run refuses a langgraph or deepagents root, and a live
langgraph or deepagents run refuses a langchain root, with
``OtherPluginGoverns`` before anything is opened, registered or run. A
langchain run closed by a handoff no longer blocks the other plugins. A
langchain sub-agent runs under its root's claim.

These tests need all three plugins, which only this package's CI job
installs, so they live here. They never skip."""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable, Iterator, List

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.types import Command
from typing_extensions import Annotated

from watchlight_core import provider_sdk_gate, root_admission
from watchlight_core import langchain_tool_backstop as backstop
from watchlight_core_testing import MockApdpClient
from watchlight_langchain import OtherPluginGoverns, WatchlightLangChainPlugin, create_governed_agent
from watchlight_langchain import _lifecycle as lc

ROOT_SLUG = "research-agent"
ROOT_UUID = "11111111-1111-4111-8111-111111111111"
PROMPT = {"messages": [{"role": "user", "content": "go"}]}


class ScriptedChatModel(GenericFakeChatModel):
    """Replays scripted turns, binds no tools (tests only); counts calls."""

    calls: int = 0

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(self, *args: Any, **kwargs: Any) -> Any:
        object.__setattr__(self, "calls", self.calls + 1)
        return super()._generate(*args, **kwargs)


SCRIPTED_CHAT_MODEL = f"{__name__}:ScriptedChatModel"


def call(name: str, args: Any = None, call_id: str = "c1") -> Any:
    return {"name": name, "args": args if args is not None else {"q": "x"}, "id": call_id}


def turns(*calls: Any) -> Iterator[AIMessage]:
    out = [AIMessage(content="", tool_calls=[{**c, "type": "tool_call"}]) for c in calls]
    return iter(out + [AIMessage(content="done")])


def scripted(*calls: Any) -> ScriptedChatModel:
    return ScriptedChatModel(messages=turns(*calls))


def _forget_langchain_runs() -> None:
    for entry in list(lc._REGISTRY.values()):
        lc.release_hosted_gate(entry.handle)
        if entry.timer is not None:
            entry.timer.cancel()
    lc._REGISTRY.clear()
    lc._RUN_OWNERS.clear()
    for handle in lc._EXPLICIT:
        lc.release_hosted_gate(handle)
    lc._EXPLICIT.clear()
    lc._UNCLOSED.clear()
    with backstop._lock:
        backstop._pending.clear()


@pytest.fixture(autouse=True)
def _fresh_langchain_state() -> Iterator[None]:
    _forget_langchain_runs()
    yield
    _forget_langchain_runs()


@pytest.fixture
def mock_apdp() -> MockApdpClient:
    client = MockApdpClient()
    client.known_agents[ROOT_SLUG] = ROOT_UUID
    return client


@pytest.fixture
def plugin(mock_apdp: MockApdpClient) -> WatchlightLangChainPlugin:
    p = WatchlightLangChainPlugin(
        apdp_url="http://localhost", tenant_id="acme", log_decisions=False,
        allowed_model_classes=[SCRIPTED_CHAT_MODEL],
    )
    p.apdp = mock_apdp
    return p


def terminals(mock_apdp: MockApdpClient) -> List[str]:
    return [
        e["event_type"] for e in mock_apdp.published_events
        if e.get("event_type") in ("execution_completed", "execution_failed")
    ]


def nothing_open() -> bool:
    return not lc._REGISTRY and not provider_sdk_gate.live()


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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


# ── a handoff frees the process for the other plugins ────────────────


@tool
def handoff(tool_call_id: Annotated[str, InjectedToolCallId]) -> Command:
    """Hands the conversation to another agent."""
    return Command(
        goto="other",
        graph=Command.PARENT,
        update={"messages": [ToolMessage(content="handed off", tool_call_id=tool_call_id)]},
    )


async def _langgraph_run_opens() -> None:
    from watchlight_langgraph import WatchlightLangGraphPlugin

    graph_plugin = WatchlightLangGraphPlugin(apdp_url="https://apdp.test")
    graph_plugin.apdp = _mock()
    handle = await graph_plugin.start_run(agent_slug=ROOT_SLUG)
    await handle.complete()


@pytest.mark.asyncio
async def test_a_langgraph_run_opens_after_a_top_level_handoff(plugin, mock_apdp):
    from langgraph.errors import ParentCommand

    mock_apdp.default_decision = "Allow"
    agent = create_governed_agent(scripted(call("handoff", {})), [handoff], agent_slug=ROOT_SLUG, plugin=plugin)
    with pytest.raises(ParentCommand):
        await agent.ainvoke(PROMPT)
    assert terminals(mock_apdp) == ["execution_completed"] and nothing_open()
    await _langgraph_run_opens()


@pytest.mark.asyncio
async def test_a_langgraph_run_opens_after_a_handoff_inside_a_parent_graph(plugin, mock_apdp):
    from langchain.agents import AgentState
    from langgraph.graph import END, START, StateGraph

    mock_apdp.default_decision = "Allow"
    agent = create_governed_agent(scripted(call("handoff", {})), [handoff], agent_slug=ROOT_SLUG, plugin=plugin)
    graph = StateGraph(AgentState)
    graph.add_node("agent", agent, destinations=("other",))
    graph.add_node("other", lambda state: {})
    graph.add_edge(START, "agent")
    graph.add_edge("other", END)
    await graph.compile().ainvoke(PROMPT)
    assert terminals(mock_apdp) == ["execution_completed"] and nothing_open()
    await _langgraph_run_opens()


# ── a langchain sub-agent ─────────────────────────────────────────────

CHILD_SLUG = "research-subagent"
CHILD_UUID = "22222222-2222-4222-8222-222222222222"


@pytest.mark.asyncio
async def test_a_running_langchain_subagent_refuses_a_langgraph_root(plugin, mock_apdp):
    """The sub-agent runs under its root's claim: while it runs, another
    plugin's root is refused; once the tree has ended, it opens."""
    from watchlight_core import RequestedScope
    from watchlight_langchain import create_governed_subagent
    from watchlight_langgraph import WatchlightLangGraphPlugin
    from watchlight_langgraph import tool_gate

    mock_apdp.default_decision = "Allow"
    mock_apdp.known_agents[CHILD_SLUG] = CHILD_UUID
    other = _mock()
    graph_plugin = WatchlightLangGraphPlugin(apdp_url="https://apdp.test")
    graph_plugin.apdp = other

    async def check() -> None:
        with pytest.raises(OtherPluginGoverns) as err:
            await graph_plugin.start_run(agent_slug=ROOT_SLUG)
        assert (err.value.owner, err.value.governing) == (tool_gate.OWNER, lc.OWNER)

    def start(held: Any) -> Any:
        child = create_governed_subagent(scripted(call("hold")), [held], plugin=plugin)
        research = plugin.subagent(
            child,
            name="research",
            description="Research a question.",
            agent_slug=CHILD_SLUG,
            scope=RequestedScope(allowed_tools=["hold"]),
        )
        parent = create_governed_agent(
            scripted(call("research", {"request": "go"})), [research], agent_slug=ROOT_SLUG, plugin=plugin
        )
        return parent.ainvoke(PROMPT)

    await _while_live(start, check)
    assert other.published_events == [] and other.authorize_calls == []
    assert terminals(mock_apdp) == ["execution_completed", "execution_completed"] and nothing_open()
    await _langgraph_run_opens()
