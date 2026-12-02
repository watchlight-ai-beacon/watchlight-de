"""Provider-hosted tools on a model call in a governed run.

A provider runs a hosted tool (web search, a remote MCP server) on its own
servers, inside the model call; no tool wrap sees it. The gate's model wrap
marks each governed model call with its run; the provider SDK gate decides
every hosted tool on the request the SDK actually sends, and the LangChain
layer refuses a chat model class whose requests might not go through a
wrapped SDK. A run counts as live for its whole life, so a tool-binding
provider request outside a governed model call is refused.

Driven through real ``create_governed_agent`` graphs with the real
``ChatAnthropic`` pointed at a local listener: a refused call opens no
connection.
"""

from __future__ import annotations

import socket
import threading
from typing import Any, Dict, Iterator, List

import pytest

langchain_anthropic = pytest.importorskip("langchain_anthropic")

import anthropic  # noqa: E402
from langchain_core.callbacks.manager import CallbackManager  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402
from langchain_core.utils.function_calling import convert_to_openai_tool  # noqa: E402

from watchlight_core import GovernanceUnavailable, langchain_backstop, provider_sdk_gate  # noqa: E402
from watchlight_core.hosted_tools import HostedToolRefused  # noqa: E402
from watchlight_core.langchain_backstop import UnknownModelClassRefused  # noqa: E402
from watchlight_core.provider_sdk_gate import UnmarkedToolBindingRefused  # noqa: E402
from watchlight_core_testing.conformance import (  # noqa: E402
    HOSTED_TOOL_PLUGINS_PENDING,
    HOSTED_TOOL_PLUGINS_REQUIRED,
    HostedToolConformanceProbe,
    check_hosted_tool_gate_wired,
)

from watchlight_langchain import WatchlightLangChainPlugin, create_governed_agent  # noqa: E402

from _scripted import PROMPT, ScriptedChatModel, call, turns  # noqa: E402
from conftest import ROOT_SLUG, ROOT_UUID, events, nothing_open, terminals  # noqa: E402

MCP_URL = "https://mcp.docs.example/mcp"
WEB_SEARCH = {"type": "web_search_20250305", "name": "web_search", "max_uses": 1}


class _BindingModel(ScriptedChatModel):
    """Binds the real tool specs, as a provider model does."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self.bind(tools=[convert_to_openai_tool(t) for t in tools])


class _UnlistedModel(ScriptedChatModel):
    """A chat model class nobody allowed."""


class _AnthropicSubclass(langchain_anthropic.ChatAnthropic):
    """A subclass of a known class: it could send its requests another way."""


class _Listener:
    """A local TCP listener that counts connections and closes them."""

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


@pytest.fixture
def listener() -> Iterator[_Listener]:
    lst = _Listener()
    yield lst
    lst.close()


@pytest.fixture(autouse=True)
def _nothing_left_live() -> Iterator[None]:
    assert not provider_sdk_gate.live()
    yield
    assert nothing_open(), "a governed run stayed open or leaked its live count"


def _claude(listener: _Listener, cls: Any = None, **kw: Any) -> Any:
    cls = cls or langchain_anthropic.ChatAnthropic
    return cls(model="claude-sonnet-5-5", api_key="not-a-key", base_url=listener.url, max_retries=0, **kw)


def _plugin(mock_apdp: Any, **kw: Any) -> WatchlightLangChainPlugin:
    plugin = WatchlightLangChainPlugin(apdp_url="http://localhost", tenant_id="acme", log_decisions=False, **kw)
    plugin.apdp = mock_apdp
    return plugin


def _decisions(mock_apdp: Any, needle: str) -> List[Dict[str, Any]]:
    return [c for c in mock_apdp.authorize_calls if needle in str(c["resource"])]


async def _sent_anyway(agent: Any) -> None:
    """An allowed model call reaches the listener, which closes the
    connection: the SDK raises a connection error, never a refusal."""
    with pytest.raises(Exception) as sent:
        await agent.ainvoke(PROMPT)
    assert not isinstance(
        sent.value, (HostedToolRefused, UnknownModelClassRefused, UnmarkedToolBindingRefused)
    ), sent.value


async def test_a_denied_hosted_tool_is_never_sent_and_reaches_lineage(mock_apdp, listener):
    mock_apdp.default_decision = "Deny"
    agent = create_governed_agent(
        _claude(listener), [WEB_SEARCH], agent_slug=ROOT_SLUG, plugin=_plugin(mock_apdp)
    )
    with pytest.raises(HostedToolRefused):
        await agent.ainvoke(PROMPT)
    assert listener.connections == 0, "a denied hosted tool left the process"
    (decision,) = _decisions(mock_apdp, 'Tool::"web_search"')
    assert ROOT_UUID in decision["principal"]
    hosted = [e for e in events(mock_apdp, "tool_call_observed") if e["metadata"].get("hosted_tool")]
    assert [(e["payload"]["tool"]["endpoint"], e["payload"]["decision"]) for e in hosted] == [
        ("langchain://hosted/anthropic/web_search", "Deny")
    ]
    assert terminals(mock_apdp) == ["execution_failed"]


async def test_an_allowed_hosted_tool_is_sent_once(mock_apdp, listener):
    mock_apdp.default_decision = "Allow"
    agent = create_governed_agent(
        _claude(listener), [WEB_SEARCH], agent_slug=ROOT_SLUG, plugin=_plugin(mock_apdp)
    )
    await _sent_anyway(agent)
    assert listener.connections == 1
    assert _decisions(mock_apdp, 'Tool::"web_search"')


async def test_an_unregistered_mcp_server_is_refused_before_it_is_sent(mock_apdp, listener):
    mock_apdp.default_decision = "Allow"

    def agent(plugin: Any) -> Any:
        model = _claude(
            listener,
            mcp_servers=[{"type": "url", "url": MCP_URL, "name": "docs"}],
            betas=["mcp-client-2025-04-04"],
        )
        return create_governed_agent(model, [], agent_slug=ROOT_SLUG, plugin=plugin)

    with pytest.raises(HostedToolRefused):
        await agent(_plugin(mock_apdp)).ainvoke(PROMPT)
    assert listener.connections == 0
    assert _decisions(mock_apdp, "mcp://") == []

    await _sent_anyway(agent(_plugin(mock_apdp, registered_mcp_servers={MCP_URL: "docs"})))
    assert _decisions(mock_apdp, "mcp://docs/")
    assert listener.connections == 1


async def test_an_unknown_chat_model_class_is_refused_and_reaches_lineage(mock_apdp, listener):
    mock_apdp.default_decision = "Allow"
    ran: List[str] = []

    @tool
    def lookup(q: str) -> str:
        """Look it up."""
        ran.append("lookup")
        return "ok"

    model = _UnlistedModel(messages=turns(call("lookup")))
    agent = create_governed_agent(model, [lookup], agent_slug=ROOT_SLUG, plugin=_plugin(mock_apdp))
    with pytest.raises(UnknownModelClassRefused):
        await agent.ainvoke(PROMPT)
    assert ran == [] and model.calls == 0
    refused = [
        e for e in events(mock_apdp, "api_request_observed") if e["payload"].get("response_status") == 403
    ]
    assert len(refused) == 1 and refused[0]["metadata"]["refused"] == "UnknownModelClassRefused"

    agent = create_governed_agent(
        _claude(listener, cls=_AnthropicSubclass), [], agent_slug=ROOT_SLUG, plugin=_plugin(mock_apdp)
    )
    with pytest.raises(UnknownModelClassRefused):
        await agent.ainvoke(PROMPT)
    assert listener.connections == 0


async def test_an_allowed_class_is_plain_chat_only(mock_apdp):
    mock_apdp.default_decision = "Allow"
    name = f"{__name__}:_BindingModel"

    @tool
    def lookup(q: str) -> str:
        """Look it up."""
        return "ok"

    agent = create_governed_agent(
        _BindingModel(messages=turns()),
        [lookup],
        agent_slug=ROOT_SLUG,
        plugin=_plugin(mock_apdp, allowed_model_classes=[name]),
    )
    with pytest.raises(UnknownModelClassRefused) as refused:
        await agent.ainvoke(PROMPT)
    assert refused.value.binds_tools


def test_a_malformed_allow_list_is_refused_at_construction() -> None:
    for wrong in ("pkg:Model", ["Model"], ["pkg.Model"], [3], ["pkg:Mod el"]):
        with pytest.raises(ValueError):
            WatchlightLangChainPlugin(apdp_url="http://localhost", allowed_model_classes=wrong)


async def _direct_request(listener: _Listener, *, tools: bool) -> BaseException:
    client = anthropic.AsyncAnthropic(api_key="not-a-key", base_url=listener.url, max_retries=0)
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
    async def fetch(q: str) -> str:
        """Calls the provider directly from a tool body."""
        seen.append(provider_sdk_gate.live())
        seen.append(await _direct_request(listener, tools=True))
        seen.append(await _direct_request(listener, tools=False))
        return "ok"

    agent = create_governed_agent(
        ScriptedChatModel(messages=turns(call("fetch"))), [fetch], agent_slug=ROOT_SLUG, plugin=plugin
    )
    await agent.ainvoke(PROMPT)
    live, binding, plain = seen
    assert live is True
    assert isinstance(binding, UnmarkedToolBindingRefused)
    assert not isinstance(plain, UnmarkedToolBindingRefused)
    assert listener.connections == 1
    assert not provider_sdk_gate.live()
    after = await _direct_request(listener, tools=True)
    assert not isinstance(after, UnmarkedToolBindingRefused)


async def test_a_replaced_wrap_refuses_the_run(mock_apdp, listener, monkeypatch):
    mock_apdp.default_decision = "Allow"
    langchain_backstop.install()
    wrapped = CallbackManager.__dict__["on_chat_model_start"]
    monkeypatch.setattr(CallbackManager, "on_chat_model_start", wrapped.__wrapped__)
    agent = create_governed_agent(
        _claude(listener), [WEB_SEARCH], agent_slug=ROOT_SLUG, plugin=_plugin(mock_apdp)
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


async def test_hosted_tool_invariant_19_passes_and_is_required() -> None:
    assert "watchlight-langchain" in HOSTED_TOOL_PLUGINS_REQUIRED
    assert "watchlight-langchain" not in HOSTED_TOOL_PLUGINS_PENDING
    plugin = WatchlightLangChainPlugin(apdp_url="https://apdp.test")
    assert await check_hosted_tool_gate_wired(plugin, "watchlight_langchain") == "ok"


async def test_the_conformance_hook_goes_through_the_gates_model_wrap(monkeypatch) -> None:
    from watchlight_langchain import middleware

    marked: List[Any] = []
    enter_run = langchain_backstop.enter_run

    def recording_enter_run(handle: Any, **kw: Any) -> Any:
        marked.append(handle)
        return enter_run(handle, **kw)

    monkeypatch.setattr(middleware.langchain_backstop, "enter_run", recording_enter_run)
    plugin = WatchlightLangChainPlugin(apdp_url="https://apdp.test")
    probe = HostedToolConformanceProbe("Deny", provider=plugin.hosted_tool_provider)
    with pytest.raises(HostedToolRefused):
        await plugin.conformance_hosted_tool_call(probe)
    assert len(marked) == 1 and probe.model_client.calls == 0
