"""Provider-hosted tools on a model call in a governed deep agent run.

A provider runs a hosted tool (web search, code execution, a remote MCP
server) on its own servers, inside the model call. No tool node sees it. The
governance middleware marks each governed model call with the handle it
resolves (the root's, or a sub-agent's child handle); the provider SDK gate
decides every hosted tool on the request the SDK actually sends, and the
LangChain layer refuses a chat model class whose requests might not go
through a wrapped SDK. The root run counts as live for its whole life, so a
provider request outside a governed model call that binds a tool is refused.

Driven through real ``create_governed_deep_agent`` graphs with a real
provider chat model (``ChatAnthropic``) pointed at a local listener: a
refused call opens no connection.
"""

from __future__ import annotations

import asyncio
import contextvars
import socket
import threading
from typing import Any, Dict, Iterator, List

import pytest

pytest.importorskip("deepagents", reason="deepagents not installed")
langchain_anthropic = pytest.importorskip("langchain_anthropic")

import anthropic  # noqa: E402
from langchain.agents.middleware import AgentMiddleware  # noqa: E402
from langchain_core.callbacks.manager import CallbackManager  # noqa: E402
from langchain_core.language_models.fake_chat_models import (  # noqa: E402
    GenericFakeChatModel,
)
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402
from langchain_core.utils.function_calling import convert_to_openai_tool  # noqa: E402

from watchlight_core import GovernanceUnavailable, langchain_backstop, provider_sdk_gate  # noqa: E402
from watchlight_core.hosted_tools import HostedToolRefused  # noqa: E402
from watchlight_core.langchain_backstop import UnknownModelClassRefused  # noqa: E402
from watchlight_core.provider_sdk_gate import UnmarkedToolBindingRefused  # noqa: E402
from watchlight_core_testing.conformance import (  # noqa: E402
    HOSTED_TOOL_PLUGINS_PENDING,
    check_hosted_tool_gate_wired,
)

from watchlight_deepagents import WatchlightDeepAgentsPlugin, create_governed_deep_agent  # noqa: E402
from watchlight_deepagents.middleware import _HANDLE_REGISTRY  # noqa: E402

from conftest import CHILD_UUID, ROOT_SLUG, ROOT_UUID  # noqa: E402

PROMPT = {"messages": [{"role": "user", "content": "go"}]}
MCP_URL = "https://mcp.docs.example/mcp"
WEB_SEARCH = {"type": "web_search_20250305", "name": "web_search", "max_uses": 1}


class _ScriptedModel(GenericFakeChatModel):
    """In-process stand-in for a chat model (tests only): replays scripted
    turns. ``bind`` "none" binds no tools (plain chat); "local" binds the
    real tool specs, as a provider model does."""

    bind_mode: str = "none"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        if self.bind_mode == "local":
            return self.bind(tools=[convert_to_openai_tool(t) for t in tools])
        return self


class _UnlistedModel(_ScriptedModel):
    """A chat model class nobody allowed."""


class _AnthropicSubclass(langchain_anthropic.ChatAnthropic):
    """A subclass of a known class: it could send its requests another way."""


#: The plain-chat scripted model is allowed by the ``plugin`` fixture.
SCRIPTED_MODEL_CLASSES = (_ScriptedModel,)


class _Listener:
    """A local TCP listener that counts connections and closes them: the
    model's provider endpoint, so a test sees whether a request was sent."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.connections = 0
        threading.Thread(target=self._serve, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.sock.getsockname()[1]}"

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            conn.close()

    def close(self) -> None:
        self.sock.close()


@pytest.fixture(autouse=True)
def _no_run_left_live() -> Iterator[None]:
    # Runs other test modules drive by hand and leave open are not live here.
    left_open = dict(_HANDLE_REGISTRY)
    _HANDLE_REGISTRY.clear()
    assert not provider_sdk_gate.live()
    yield
    assert not _HANDLE_REGISTRY, "a governed run stayed open"
    assert not provider_sdk_gate.live(), "a governed run leaked its live count"
    _HANDLE_REGISTRY.update(left_open)


@pytest.fixture
def listener() -> Iterator[_Listener]:
    lst = _Listener()
    yield lst
    lst.close()


def _claude(listener: _Listener, cls: Any = None, **kw: Any) -> Any:
    cls = cls or langchain_anthropic.ChatAnthropic
    return cls(
        model="claude-sonnet-5-5",
        api_key="not-a-key",
        base_url=listener.url,
        max_retries=0,
        **kw,
    )


def _turns(*calls: Dict[str, Any]) -> Any:
    out = [AIMessage(content="", tool_calls=[{**c, "type": "tool_call"}]) for c in calls]
    return iter(out + [AIMessage(content="done")])


def _decisions(mock_apdp: Any, needle: str) -> List[Dict[str, Any]]:
    return [c for c in mock_apdp.authorize_calls if needle in str(c["resource"])]


async def _sent_anyway(agent: Any) -> None:
    """Run an agent whose model call is allowed: it reaches the listener,
    which closes the connection, so the provider SDK raises a connection
    error, never a refusal."""
    with pytest.raises(Exception) as sent:
        await agent.ainvoke(PROMPT)
    assert not isinstance(
        sent.value, (HostedToolRefused, UnknownModelClassRefused, UnmarkedToolBindingRefused)
    ), sent.value


def _plugin(mock_apdp: Any, **kw: Any) -> WatchlightDeepAgentsPlugin:
    plugin = WatchlightDeepAgentsPlugin(apdp_url="http://localhost", tenant_id="acme", **kw)
    plugin.apdp = mock_apdp
    return plugin


# ── decided on the request the provider SDK sends ───────────────────


async def test_a_denied_hosted_tool_is_never_sent(plugin, mock_apdp, listener):
    mock_apdp.default_decision = "Deny"
    agent = create_governed_deep_agent(
        model=_claude(listener), tools=[WEB_SEARCH], agent_slug=ROOT_SLUG, plugin=plugin
    )
    with pytest.raises(HostedToolRefused):
        await agent.ainvoke(PROMPT)
    assert listener.connections == 0, "a denied hosted tool left the process"
    (decision,) = _decisions(mock_apdp, 'Tool::"web_search"')
    assert ROOT_UUID in decision["principal"]
    assert plugin.last_actions_denied >= 1


async def test_an_allowed_hosted_tool_is_sent_once(plugin, mock_apdp, listener):
    mock_apdp.default_decision = "Allow"
    agent = create_governed_deep_agent(
        model=_claude(listener), tools=[WEB_SEARCH], agent_slug=ROOT_SLUG, plugin=plugin
    )
    await _sent_anyway(agent)
    assert listener.connections == 1
    assert _decisions(mock_apdp, 'Tool::"web_search"')


async def test_an_unregistered_mcp_server_is_refused_before_it_is_sent(mock_apdp, listener):
    """``ChatAnthropic(mcp_servers=...)`` adds the server to the request
    itself: no tool list the framework sees shows it."""
    mock_apdp.default_decision = "Allow"

    def agent(plugin: Any) -> Any:
        model = _claude(
            listener,
            mcp_servers=[{"type": "url", "url": MCP_URL, "name": "docs"}],
            betas=["mcp-client-2025-04-04"],
        )
        return create_governed_deep_agent(
            model=model, tools=[], agent_slug=ROOT_SLUG, plugin=plugin
        )

    with pytest.raises(HostedToolRefused):
        await agent(_plugin(mock_apdp)).ainvoke(PROMPT)
    assert listener.connections == 0, "the request left with an MCP server nobody registered"
    assert _decisions(mock_apdp, "mcp://") == []

    await _sent_anyway(agent(_plugin(mock_apdp, registered_mcp_servers={MCP_URL: "docs"})))
    assert _decisions(mock_apdp, "mcp://docs/"), "the server is decided by its registered name"
    assert listener.connections == 1


async def test_a_hosted_capability_set_on_the_model_refuses_deep_agents_summarization(
    mock_apdp, listener
):
    """Known limit: deepagents' summarization middleware sits ahead of the
    governance middleware and calls the main model itself, outside the
    governed model call. A hosted capability set on the model object (here
    ``mcp_servers``) goes on that request too, so it is refused as an
    unmarked tool binding (fail closed) and the run ends. Bind hosted tools
    with ``tools=[...]`` instead: summarization does not send those."""
    from langchain_core.messages import HumanMessage

    mock_apdp.default_decision = "Allow"
    model = _claude(
        listener,
        mcp_servers=[{"type": "url", "url": MCP_URL, "name": "docs"}],
        betas=["mcp-client-2025-04-04"],
        # A tiny context window, so deepagents summarizes on the first turn.
        profile={"max_input_tokens": 50},
    )
    agent = create_governed_deep_agent(
        model=model,
        tools=[],
        agent_slug=ROOT_SLUG,
        plugin=_plugin(mock_apdp, registered_mcp_servers={MCP_URL: "docs"}),
    )
    history = [
        HumanMessage(content="word " * 200),
        AIMessage(content="ok " * 100),
        HumanMessage(content="again " * 100),
    ]
    with pytest.raises(UnmarkedToolBindingRefused):
        await agent.ainvoke({"messages": history})
    assert listener.connections == 0
    assert _decisions(mock_apdp, "mcp://") == [], "the summary call is refused, not decided"


# ── the chat model class ─────────────────────────────────────────────


async def test_an_unknown_chat_model_class_is_refused(mock_apdp, listener):
    mock_apdp.default_decision = "Allow"
    ran: List[str] = []

    @tool
    def lookup(query: str) -> str:
        """Look it up."""
        ran.append("lookup")
        return "ok"

    model = _UnlistedModel(messages=_turns({"name": "lookup", "args": {"query": "q"}, "id": "c1"}))
    agent = create_governed_deep_agent(
        model=model, tools=[lookup], agent_slug=ROOT_SLUG, plugin=_plugin(mock_apdp)
    )
    with pytest.raises(UnknownModelClassRefused) as refused:
        await agent.ainvoke(PROMPT)
    assert not refused.value.binds_tools
    assert ran == []

    # A subclass of a known class is not known: it could send its requests
    # another way.
    agent = create_governed_deep_agent(
        model=_claude(listener, cls=_AnthropicSubclass),
        tools=[],
        agent_slug=ROOT_SLUG,
        plugin=_plugin(mock_apdp),
    )
    with pytest.raises(UnknownModelClassRefused):
        await agent.ainvoke(PROMPT)
    assert listener.connections == 0


async def test_an_allowed_class_is_plain_chat_only(mock_apdp, listener):
    """Allowing a class says it has no hosted capability; the SDK gate may
    not see its requests, so it may not bind any tool."""
    mock_apdp.default_decision = "Allow"
    name = f"{__name__}:_UnlistedModel"

    @tool
    def lookup(query: str) -> str:
        """Look it up."""
        return "ok"

    binding = _UnlistedModel(messages=_turns(), bind_mode="local")
    agent = create_governed_deep_agent(
        model=binding,
        tools=[lookup],
        agent_slug=ROOT_SLUG,
        plugin=_plugin(mock_apdp, allowed_model_classes=[name]),
    )
    with pytest.raises(UnknownModelClassRefused) as refused:
        await agent.ainvoke(PROMPT)
    assert refused.value.binds_tools

    plain = _UnlistedModel(messages=iter([AIMessage(content="done")]))
    agent = create_governed_deep_agent(
        model=plain,
        tools=[lookup],
        agent_slug=ROOT_SLUG,
        plugin=_plugin(mock_apdp, allowed_model_classes=[name]),
    )
    result = await agent.ainvoke(PROMPT)
    assert result["messages"][-1].content == "done"


def test_a_malformed_allow_list_is_refused_at_construction() -> None:
    for wrong in ("pkg:Model", ["Model"], ["pkg.Model"], [3], ["pkg:Mod el"]):
        with pytest.raises(ValueError):
            WatchlightDeepAgentsPlugin(apdp_url="http://localhost", allowed_model_classes=wrong)


# ── sub-agents ───────────────────────────────────────────────────────


@pytest.mark.parametrize("decision", ["Deny", "Allow"])
async def test_a_sub_agents_model_call_is_decided_under_its_child_handle(
    plugin, mock_apdp, listener, decision
):
    mock_apdp.default_decision = decision
    agent = create_governed_deep_agent(
        model=_ScriptedModel(
            messages=_turns(
                {"name": "task", "args": {"description": "find", "subagent_type": "researcher"}, "id": "t1"}
            )
        ),
        tools=[],
        subagents=[
            {
                "name": "researcher",
                "description": "research",
                "system_prompt": "research",
                "tools": [WEB_SEARCH],
                "model": _claude(listener),
            }
        ],
        subagent_scopes={"researcher": {"allowed_tools": [], "max_depth": 0}},
        agent_slug=ROOT_SLUG,
        plugin=plugin,
    )
    if decision == "Deny":
        with pytest.raises(HostedToolRefused):
            await agent.ainvoke(PROMPT)
        assert listener.connections == 0
    else:
        await _sent_anyway(agent)
        assert listener.connections == 1
    decisions = _decisions(mock_apdp, 'Tool::"web_search"')
    assert decisions, "the sub-agent's hosted tool was not decided"
    for call in decisions:
        assert CHILD_UUID in call["principal"], call["principal"]
        assert ROOT_UUID not in call["principal"]


# ── outside a governed model call, while the run is live ─────────────


def _direct_client(listener: _Listener) -> Any:
    return anthropic.AsyncAnthropic(api_key="not-a-key", base_url=listener.url, max_retries=0)


async def _direct_request(listener: _Listener, *, tools: bool) -> BaseException:
    """A provider request no governed model call made; returns what it
    raised (a request that is sent fails on the closed connection)."""
    client = _direct_client(listener)
    try:
        await client.messages.create(
            model="claude-sonnet-5-5",
            max_tokens=8,
            messages=[{"role": "user", "content": "x"}],
            **({"tools": [WEB_SEARCH]} if tools else {}),
        )
    except BaseException as exc:  # noqa: BLE001 - the test inspects it
        return exc
    finally:
        await client.close()
    raise AssertionError("the listener closes every connection")


async def test_a_request_outside_a_governed_model_call_is_refused_while_the_run_is_live(
    plugin, mock_apdp, listener
):
    mock_apdp.default_decision = "Allow"
    seen: List[Any] = []

    @tool
    async def fetch(query: str) -> str:
        """Calls the provider directly from a tool body."""
        seen.append(provider_sdk_gate.live())
        seen.append(await _direct_request(listener, tools=True))
        seen.append(await _direct_request(listener, tools=False))
        return "ok"

    refusals = provider_sdk_gate.unmarked_refusals()
    agent = create_governed_deep_agent(
        model=_ScriptedModel(messages=_turns({"name": "fetch", "args": {"query": "q"}, "id": "c1"})),
        tools=[fetch],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
    )
    await agent.ainvoke(PROMPT)
    live, binding, plain = seen
    assert live is True
    assert isinstance(binding, UnmarkedToolBindingRefused)
    # A request that binds no tool is not refused: it reaches the listener.
    assert not isinstance(plain, UnmarkedToolBindingRefused)
    assert listener.connections == 1
    assert provider_sdk_gate.unmarked_refusals() == refusals + 1

    # The run closed: nothing is live, and the same request is not refused.
    assert not provider_sdk_gate.live()
    after = await _direct_request(listener, tools=True)
    assert not isinstance(after, UnmarkedToolBindingRefused)
    assert listener.connections == 2


class _Boom(RuntimeError):
    pass


async def test_a_run_that_raises_stops_counting_as_live(plugin, mock_apdp):
    mock_apdp.default_decision = "Allow"
    seen: List[bool] = []

    @tool
    def flaky(query: str) -> str:
        """A tool whose backend is down."""
        seen.append(provider_sdk_gate.live())
        raise _Boom("down")

    agent = create_governed_deep_agent(
        model=_ScriptedModel(messages=_turns({"name": "flaky", "args": {"query": "q"}, "id": "c1"})),
        tools=[flaky],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
    )
    with pytest.raises(_Boom):
        await agent.ainvoke(PROMPT)
    assert seen == [True]
    assert not provider_sdk_gate.live()


async def test_a_refused_model_call_stops_counting_as_live(plugin, mock_apdp, listener):
    mock_apdp.default_decision = "Deny"
    agent = create_governed_deep_agent(
        model=_claude(listener), tools=[WEB_SEARCH], agent_slug=ROOT_SLUG, plugin=plugin
    )
    with pytest.raises(HostedToolRefused):
        await agent.ainvoke(PROMPT)
    assert not provider_sdk_gate.live()


async def test_a_cancelled_run_stops_counting_as_live(plugin, mock_apdp):
    mock_apdp.default_decision = "Allow"
    entered = asyncio.Event()

    @tool
    async def wait(query: str) -> str:
        """Waits until cancelled."""
        entered.set()
        await asyncio.Event().wait()
        return "never"

    agent = create_governed_deep_agent(
        model=_ScriptedModel(messages=_turns({"name": "wait", "args": {"query": "q"}, "id": "c1"})),
        tools=[wait],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
    )
    task = asyncio.ensure_future(agent.ainvoke(PROMPT))
    await asyncio.wait_for(entered.wait(), 10)
    assert provider_sdk_gate.live()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not provider_sdk_gate.live()


class _RaisingAfterModel(AgentMiddleware):
    """Another middleware whose hook fails, outside the governance wraps."""

    async def aafter_model(self, state: Any, runtime: Any) -> Any:
        raise _Boom("after_model failed")


class _BlockingBeforeModel(AgentMiddleware):
    """Another middleware whose hook waits, outside the governance wraps."""

    def __init__(self, entered: asyncio.Event) -> None:
        super().__init__()
        self.entered = entered

    async def abefore_model(self, state: Any, runtime: Any) -> Any:
        self.entered.set()
        await asyncio.Event().wait()


def _root_terminals(mock_apdp: Any) -> List[str]:
    return [
        e["event_type"]
        for e in mock_apdp.published_events
        if e.get("event_type") in ("execution_completed", "execution_failed")
        and e.get("agent_id") == ROOT_UUID
    ]


async def test_a_recursion_limit_closes_the_run(plugin, mock_apdp):
    """LangGraph runs no hook when the graph hits its recursion limit."""
    from langgraph.errors import GraphRecursionError

    mock_apdp.default_decision = "Allow"

    @tool
    def ping(query: str) -> str:
        """Ping."""
        return "pong"

    calls = [{"name": "ping", "args": {"query": "q"}, "id": f"c{i}"} for i in range(50)]
    agent = create_governed_deep_agent(
        model=_ScriptedModel(messages=_turns(*calls)), tools=[ping], agent_slug=ROOT_SLUG, plugin=plugin
    )
    with pytest.raises(GraphRecursionError):
        await agent.ainvoke(PROMPT, {"recursion_limit": 6})
    assert not provider_sdk_gate.live() and not _HANDLE_REGISTRY
    assert _root_terminals(mock_apdp) == ["execution_failed"]


async def test_another_middlewares_error_closes_the_run(plugin, mock_apdp):
    mock_apdp.default_decision = "Allow"
    agent = create_governed_deep_agent(
        model=_ScriptedModel(messages=iter([AIMessage(content="done")])),
        tools=[],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
        middleware=[_RaisingAfterModel()],
    )
    with pytest.raises(_Boom):
        await agent.ainvoke(PROMPT)
    assert not provider_sdk_gate.live() and not _HANDLE_REGISTRY
    assert _root_terminals(mock_apdp) == ["execution_failed"]


async def test_a_cancel_in_another_middleware_closes_the_run(plugin, mock_apdp):
    mock_apdp.default_decision = "Allow"
    entered = asyncio.Event()
    agent = create_governed_deep_agent(
        model=_ScriptedModel(messages=iter([AIMessage(content="done")])),
        tools=[],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
        middleware=[_BlockingBeforeModel(entered)],
    )
    task = asyncio.ensure_future(agent.ainvoke(PROMPT))
    await asyncio.wait_for(entered.wait(), 10)
    assert provider_sdk_gate.live()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not provider_sdk_gate.live() and not _HANDLE_REGISTRY


async def test_a_sub_agent_that_fails_outside_the_wraps_is_closed(plugin, mock_apdp):
    """The sub-agent's graph fails in another middleware's hook: its own run
    and the root's are both closed."""
    mock_apdp.default_decision = "Allow"
    agent = create_governed_deep_agent(
        model=_ScriptedModel(
            messages=_turns(
                {"name": "task", "args": {"description": "find", "subagent_type": "researcher"}, "id": "t1"}
            )
        ),
        tools=[],
        subagents=[
            {
                "name": "researcher",
                "description": "research",
                "system_prompt": "research",
                "model": _ScriptedModel(messages=iter([AIMessage(content="found")])),
                "middleware": [_RaisingAfterModel()],
            }
        ],
        subagent_scopes={"researcher": {"allowed_tools": [], "max_depth": 0}},
        agent_slug=ROOT_SLUG,
        plugin=plugin,
    )
    with pytest.raises(_Boom):
        await agent.ainvoke(PROMPT)
    assert not provider_sdk_gate.live() and not _HANDLE_REGISTRY


async def test_a_stream_the_caller_stops_reading_closes_the_run(plugin, mock_apdp):
    mock_apdp.default_decision = "Allow"

    @tool
    def ping(query: str) -> str:
        """Ping."""
        return "pong"

    agent = create_governed_deep_agent(
        model=_ScriptedModel(messages=_turns({"name": "ping", "args": {"query": "q"}, "id": "c1"})),
        tools=[ping],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
    )
    stream = agent.astream(PROMPT)
    while not _HANDLE_REGISTRY:  # read until the root run is open
        await stream.__anext__()
    assert provider_sdk_gate.live()
    await stream.aclose()
    assert not provider_sdk_gate.live() and not _HANDLE_REGISTRY


async def test_an_interrupted_run_stays_open_for_its_resume(plugin, mock_apdp):
    """A graph that pauses on an interrupt returns normally: its run is
    paused, not ended, so it stays open (and live) for the resume."""
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command

    mock_apdp.default_decision = "Allow"

    @tool
    def ping(query: str) -> str:
        """Ping."""
        return "pong"

    agent = create_governed_deep_agent(
        model=_ScriptedModel(messages=_turns({"name": "ping", "args": {"query": "q"}, "id": "c1"})),
        tools=[ping],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
        interrupt_on={"ping": True},
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "t"}}
    await agent.ainvoke(PROMPT, config)
    assert provider_sdk_gate.live() and len(_HANDLE_REGISTRY) == 1
    await agent.ainvoke(Command(resume={"decisions": [{"type": "approve"}]}), config)
    assert not provider_sdk_gate.live() and not _HANDLE_REGISTRY


def _hitl_agent(plugin: Any, calls: int = 1, **kw: Any) -> Any:
    from langgraph.checkpoint.memory import InMemorySaver

    @tool
    def ping(query: str) -> str:
        """Ping."""
        return "pong"

    turns = _turns(*[{"name": "ping", "args": {"query": "q"}, "id": f"c{i}"} for i in range(calls)])
    return create_governed_deep_agent(
        model=_ScriptedModel(messages=turns),
        tools=[ping],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
        interrupt_on={"ping": True},
        checkpointer=InMemorySaver(),
        **kw,
    )


APPROVE = {"decisions": [{"type": "approve"}]}


async def test_a_stream_stopped_at_its_interrupt_keeps_the_paused_run(plugin, mock_apdp):
    """The common approval pattern: stop reading at the interrupt, resume
    later. The run is paused, not ended."""
    from langgraph.types import Command

    mock_apdp.default_decision = "Allow"
    agent = _hitl_agent(plugin)
    config = {"configurable": {"thread_id": "stopped-at-interrupt"}}
    stream = agent.astream(PROMPT, config, stream_mode="updates")
    async for chunk in stream:
        if "__interrupt__" in chunk:
            break
    await stream.aclose()
    assert provider_sdk_gate.live() and len(_HANDLE_REGISTRY) == 1
    await agent.ainvoke(Command(resume=APPROVE), config)
    assert not provider_sdk_gate.live() and not _HANDLE_REGISTRY
    assert _root_terminals(mock_apdp) == ["execution_completed"]


async def test_a_resumed_run_that_fails_outside_the_wraps_is_closed(plugin, mock_apdp):
    """The run was opened by the first invocation and resumed by a second
    one, which hits the recursion limit: the second one closes it."""
    from langgraph.errors import GraphRecursionError
    from langgraph.types import Command

    mock_apdp.default_decision = "Allow"
    agent = _hitl_agent(plugin, calls=40)
    config = {"configurable": {"thread_id": "resumed-then-failed"}}
    await agent.ainvoke(PROMPT, config)
    assert provider_sdk_gate.live() and len(_HANDLE_REGISTRY) == 1
    with pytest.raises(GraphRecursionError):
        await agent.ainvoke(Command(resume=APPROVE), {**config, "recursion_limit": 1})
    assert not provider_sdk_gate.live() and not _HANDLE_REGISTRY
    assert _root_terminals(mock_apdp) == ["execution_failed"]


@pytest.mark.parametrize("derive", ["copy", "with_config", "with_retry", "bind"])
async def test_a_copy_of_the_graph_still_closes_the_run(plugin, mock_apdp, derive):
    mock_apdp.default_decision = "Allow"
    agent = create_governed_deep_agent(
        model=_ScriptedModel(messages=iter([AIMessage(content="done")])),
        tools=[],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
        middleware=[_RaisingAfterModel()],
    )
    derived = {
        "copy": lambda: agent.copy(),
        "with_config": lambda: agent.with_config({"tags": ["derived"]}),
        "with_retry": lambda: agent.with_retry(stop_after_attempt=1),
        "bind": lambda: agent.bind(),
    }[derive]()
    with pytest.raises(_Boom):
        await derived.ainvoke(PROMPT)
    assert not provider_sdk_gate.live() and not _HANDLE_REGISTRY


def _slow_saver() -> Any:
    """A checkpointer whose reads can be slowed down, or made to hang."""
    from langgraph.checkpoint.memory import InMemorySaver

    class _SlowSaver(InMemorySaver):
        delay = 0.0
        hang = False

        async def aget_tuple(self, config: Any) -> Any:
            if self.hang:
                await asyncio.Event().wait()
            if self.delay:
                await asyncio.sleep(self.delay)
            return await super().aget_tuple(config)

    return _SlowSaver()


def _blocked_agent(plugin: Any, saver: Any, entered: asyncio.Event) -> Any:
    return create_governed_deep_agent(
        model=_ScriptedModel(messages=iter([AIMessage(content="done")])),
        tools=[],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
        checkpointer=saver,
        middleware=[_BlockingBeforeModel(entered)],
    )


async def test_a_second_cancel_while_the_checkpoint_is_read_still_closes_the_run(
    plugin, mock_apdp
):
    """The run stops counting as live before the checkpoint is read, and a
    cancel of that read closes it."""
    mock_apdp.default_decision = "Allow"
    saver, entered = _slow_saver(), asyncio.Event()
    agent = _blocked_agent(plugin, saver, entered)
    task = asyncio.ensure_future(agent.ainvoke(PROMPT, {"configurable": {"thread_id": "c2"}}))
    await asyncio.wait_for(entered.wait(), 10)
    saver.delay = 0.5
    task.cancel()
    await asyncio.sleep(0.05)  # the checkpoint read is under way
    assert not provider_sdk_gate.live()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)  # the detached close finishes
    assert not provider_sdk_gate.live() and not _HANDLE_REGISTRY
    assert _root_terminals(mock_apdp) == ["execution_failed"]


async def test_a_hung_checkpointer_does_not_hold_the_run_open(plugin, mock_apdp):
    from watchlight_deepagents.factory import STATE_READ_TIMEOUT_S

    mock_apdp.default_decision = "Allow"
    saver, entered = _slow_saver(), asyncio.Event()
    agent = _blocked_agent(plugin, saver, entered)
    task = asyncio.ensure_future(agent.ainvoke(PROMPT, {"configurable": {"thread_id": "hung"}}))
    await asyncio.wait_for(entered.wait(), 10)
    saver.hang = True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asyncio.shield(task), STATE_READ_TIMEOUT_S + 2)
    assert not provider_sdk_gate.live() and not _HANDLE_REGISTRY
    assert _root_terminals(mock_apdp) == ["execution_failed"]


async def test_a_refused_invocation_leaves_the_threads_running_run_alone(plugin, mock_apdp):
    """B is refused on the thread A is running on: A's run is not B's to
    close, and A completes."""
    from langgraph.checkpoint.memory import InMemorySaver
    from watchlight_core import NestedRunEscapedError

    mock_apdp.default_decision = "Allow"
    entered, release = asyncio.Event(), asyncio.Event()

    @tool
    async def wait(query: str) -> str:
        """Waits."""
        entered.set()
        await release.wait()
        return "waited"

    agent = create_governed_deep_agent(
        model=_ScriptedModel(messages=_turns({"name": "wait", "args": {"query": "q"}, "id": "c1"})),
        tools=[wait],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "shared"}}
    first = asyncio.ensure_future(agent.ainvoke(PROMPT, config))
    await asyncio.wait_for(entered.wait(), 10)
    with pytest.raises(NestedRunEscapedError):
        await agent.ainvoke(PROMPT, config)
    assert provider_sdk_gate.live() and len(_HANDLE_REGISTRY) == 1
    release.set()
    await asyncio.wait_for(first, 10)
    assert not provider_sdk_gate.live() and not _HANDLE_REGISTRY
    assert _root_terminals(mock_apdp) == ["execution_completed"]


async def test_new_input_on_a_paused_thread_closes_the_run_it_replaced(plugin, mock_apdp):
    """New input moves the thread past its interrupt, so the paused run can
    never be resumed: it is closed, and the thread runs again."""
    from watchlight_core import NestedRunEscapedError

    mock_apdp.default_decision = "Allow"
    agent = _hitl_agent(plugin)
    config = {"configurable": {"thread_id": "replaced"}}
    await agent.ainvoke(PROMPT, config)
    assert provider_sdk_gate.live() and len(_HANDLE_REGISTRY) == 1
    with pytest.raises(NestedRunEscapedError):  # the paused root was live
        await agent.ainvoke(PROMPT, config)
    assert not provider_sdk_gate.live() and not _HANDLE_REGISTRY
    assert _root_terminals(mock_apdp) == ["execution_failed"]


async def test_a_stream_stopped_at_a_sub_agents_interrupt_keeps_the_paused_run(
    plugin, mock_apdp
):
    """With ``subgraphs=True`` the sub-agent's interrupt is streamed before
    the parent's. Stopping there leaves the parent's ``task`` call to be
    cancelled before the interrupt reaches it; the run is still paused, not
    ended, and the resume completes it."""
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command

    mock_apdp.default_decision = "Allow"

    @tool
    def ping(query: str) -> str:
        """Ping."""
        return "pong"

    agent = create_governed_deep_agent(
        model=_ScriptedModel(
            messages=_turns(
                {"name": "task", "args": {"description": "find", "subagent_type": "researcher"}, "id": "t1"}
            )
        ),
        tools=[],
        subagents=[
            {
                "name": "researcher",
                "description": "research",
                "system_prompt": "research",
                "tools": [ping],
                "model": _ScriptedModel(messages=_turns({"name": "ping", "args": {"query": "q"}, "id": "p1"})),
                "interrupt_on": {"ping": True},
            }
        ],
        subagent_scopes={"researcher": {"allowed_tools": ["ping"], "max_depth": 0}},
        agent_slug=ROOT_SLUG,
        plugin=plugin,
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "nested-interrupt"}}
    stream = agent.astream(PROMPT, config, stream_mode="updates", subgraphs=True)
    stopped_in = None
    async for namespace, chunk in stream:
        if "__interrupt__" in chunk:
            stopped_in = namespace
            break
    await stream.aclose()
    assert stopped_in, "the sub-agent's interrupt was not streamed first"
    assert provider_sdk_gate.live() and len(_HANDLE_REGISTRY) == 2  # root and sub-agent
    out = await agent.ainvoke(Command(resume=APPROVE), config)
    assert out["messages"][-1].content == "done"
    assert _decisions(mock_apdp, "ping"), "the resumed sub-agent's tool call was not decided"
    assert not provider_sdk_gate.live() and not _HANDLE_REGISTRY
    assert _root_terminals(mock_apdp) == ["execution_completed"]


def test_the_governed_graph_class_names_itself() -> None:
    from langgraph.graph.state import CompiledStateGraph

    from watchlight_deepagents import factory

    cls = factory._governed_graph_class(CompiledStateGraph)
    assert issubclass(cls, CompiledStateGraph)
    assert (cls.__module__, cls.__qualname__) == (factory.__name__, "GovernedCompiledStateGraph")


async def test_a_completed_run_stops_counting_as_live(plugin, mock_apdp):
    mock_apdp.default_decision = "Allow"
    agent = create_governed_deep_agent(
        model=_ScriptedModel(messages=iter([AIMessage(content="done")])),
        tools=[],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
    )
    await agent.ainvoke(PROMPT)
    assert not provider_sdk_gate.live()


async def test_the_live_count_is_released_once_from_any_context(plugin, mock_apdp):
    """The count is taken in a throwaway context: no marker reaches the
    caller's context, and the release (idempotent) works from another
    context or thread."""
    mock_apdp.default_decision = "Allow"
    handle = await plugin.start_run(ROOT_SLUG)
    await handle.__aenter__()
    handle._count_live_for_hosted_gate()
    handle._count_live_for_hosted_gate()  # counted once
    assert provider_sdk_gate.live()
    assert provider_sdk_gate.current_run() is None, "the run marker leaked into the caller"
    await asyncio.to_thread(contextvars.Context().run, handle._release_hosted_gate)
    assert not provider_sdk_gate.live()
    handle._release_hosted_gate()
    await handle.__aexit__(None, None, None)
    assert not provider_sdk_gate.live()


# ── the wraps must be in place ───────────────────────────────────────


async def test_a_replaced_wrap_refuses_the_run(plugin, mock_apdp, listener, monkeypatch):
    mock_apdp.default_decision = "Allow"
    langchain_backstop.install()
    wrapped = CallbackManager.__dict__["on_chat_model_start"]
    monkeypatch.setattr(CallbackManager, "on_chat_model_start", wrapped.__wrapped__)
    agent = create_governed_deep_agent(
        model=_claude(listener), tools=[WEB_SEARCH], agent_slug=ROOT_SLUG, plugin=plugin
    )
    with pytest.raises(GovernanceUnavailable):
        await agent.ainvoke(PROMPT)
    monkeypatch.undo()

    import anthropic._base_client as base

    monkeypatch.setattr(
        base.AsyncAPIClient, "request", base.AsyncAPIClient.__dict__["request"].__wrapped__
    )
    with pytest.raises(GovernanceUnavailable):
        await agent.ainvoke(PROMPT)
    monkeypatch.undo()
    assert listener.connections == 0


# ── conformance ──────────────────────────────────────────────────────


async def test_hosted_tool_invariant_19_passes_and_is_not_pending() -> None:
    assert "watchlight-deepagents" not in HOSTED_TOOL_PLUGINS_PENDING
    plugin = WatchlightDeepAgentsPlugin(apdp_url="https://apdp.test")
    assert await check_hosted_tool_gate_wired(plugin, "watchlight_deepagents") == "ok"


async def test_the_conformance_hook_goes_through_the_middlewares_model_wrap(monkeypatch) -> None:
    """The hook drives the plugin's own seam, not the core gate directly."""
    from watchlight_core_testing.conformance import HostedToolConformanceProbe

    from watchlight_deepagents import middleware

    marked: List[Any] = []
    enter_run = langchain_backstop.enter_run

    def recording_enter_run(handle: Any, **kw: Any) -> Any:
        marked.append(handle)
        return enter_run(handle, **kw)

    monkeypatch.setattr(middleware.langchain_backstop, "enter_run", recording_enter_run)
    plugin = WatchlightDeepAgentsPlugin(apdp_url="https://apdp.test")
    probe = HostedToolConformanceProbe("Deny", provider=plugin.hosted_tool_provider)
    with pytest.raises(HostedToolRefused):
        await plugin.conformance_hosted_tool_call(probe)
    assert len(marked) == 1 and probe.model_client.calls == 0
