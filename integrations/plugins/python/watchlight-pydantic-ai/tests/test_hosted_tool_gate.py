"""Provider-hosted tools on a model request of a governed Pydantic AI run.

A provider runs a hosted tool (web search, code execution, a remote MCP
server) on its own servers, inside the model call; Pydantic AI calls these
native tools. The instrumentation marks each governed run's context for the
provider SDK gate, which decides every hosted tool on the request body the
SDK actually sends, and a request that carries native tools to a model whose
requests the gate does not see is refused.

These tests drive real ``pydantic_ai.Agent`` runs, opened by the plugin's
instrumentation, with a real ``OpenAIResponsesModel`` whose ``openai`` client
sends to a mock transport: a refused request never reaches the transport.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
from typing import Any, Iterator, List, Optional

import httpx
import openai
import pytest
from pydantic_ai import Agent, MCPServerTool, WebSearchTool
from pydantic_ai.capabilities import NativeTool
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.fallback import FallbackModel
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.providers.openai import OpenAIProvider
from watchlight_core import GovernanceUnavailable, provider_sdk_gate
from watchlight_core.hosted_tools import HostedToolRefused
from watchlight_core.provider_sdk_gate import UnmarkedToolBindingRefused
from watchlight_core_testing import MockApdpClient
from watchlight_core_testing.conformance import (
    HOSTED_TOOL_PLUGINS_PENDING,
    check_hosted_tool_gate_wired,
    check_required_hosted_tool_plugin,
)

from watchlight_pydantic_ai import WatchlightPydanticAIPlugin, current_handle
from watchlight_pydantic_ai.hosted_tool_gate import NativeToolModelRefused, sdk_gated

ROOT_UUID = "11111111-1111-4111-8111-aaaaaaaaaaaa"
CHILD_UUID = "11111111-1111-4111-8111-bbbbbbbbbbbb"
MCP_URL = "https://mcp.docs.example/mcp"

RESPONSE = {
    "id": "resp_1",
    "object": "response",
    "created_at": 0,
    "model": "gpt-4o",
    "status": "completed",
    "output": [
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "ok", "annotations": []}],
        }
    ],
    "parallel_tool_calls": True,
    "tool_choice": "auto",
    "tools": [],
}


class _Provider:
    """The model's provider endpoint: records each request the SDK sent,
    with the run the SDK gate saw it in."""

    def __init__(self, *, status: int = 200, hold: bool = False) -> None:
        self.sent: List[dict] = []
        self.runs: List[Any] = []
        self.handles: List[Any] = []
        self.status = status
        self.hold = hold
        self.reached = asyncio.Event() if hold else None

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(json.loads(request.content or b"{}"))
        self.runs.append(provider_sdk_gate.current_run())
        self.handles.append(current_handle())
        if self.reached is not None:
            self.reached.set()
            await asyncio.Event().wait()  # until cancelled
        return httpx.Response(self.status, json=RESPONSE if self.status == 200 else {"error": {}})

    def model(self, cls: type = OpenAIResponsesModel) -> Any:
        client = openai.AsyncOpenAI(
            api_key="test",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.handle)),
        )
        return cls("gpt-4o", provider=OpenAIProvider(openai_client=client))

    def tools(self, index: int = -1) -> List[dict]:
        return self.sent[index].get("tools") or []


class _ResponsesSubclass(OpenAIResponsesModel):
    """A subclass of a known class: it could send its requests another way."""


@pytest.fixture(autouse=True)
def _no_live_run_left() -> Iterator[None]:
    yield
    assert not provider_sdk_gate.live(), "a governed run leaked its live count"


def _plugin(
    *, deny: Optional[str] = None, **kw: Any
) -> "tuple[WatchlightPydanticAIPlugin, MockApdpClient]":
    plugin = WatchlightPydanticAIPlugin(apdp_url="http://localhost", **kw)
    apdp = MockApdpClient(default_decision="Allow")
    apdp.known_agents["root-agent"] = ROOT_UUID
    apdp.known_agents["child-agent"] = CHILD_UUID
    if deny is not None:
        apdp.decisions[("execute", deny)] = "Deny"
    plugin.apdp = apdp  # type: ignore[assignment]
    return plugin, apdp


def _hosted_decisions(apdp: MockApdpClient) -> List[dict]:
    return [c for c in apdp.authorize_calls if "web_search" in str(c.get("resource"))]


def _web_search_agent(provider: _Provider, name: str = "root-agent", **kw: Any) -> Agent:
    return Agent(provider.model(**kw), name=name, capabilities=[NativeTool(WebSearchTool())])


# ─── Decided on the body the SDK sends ───────────────────────────────


def test_a_denied_hosted_tool_is_never_sent() -> None:
    _plugin(deny="web_search")
    provider = _Provider()
    agent = _web_search_agent(provider)

    with pytest.raises(HostedToolRefused):
        asyncio.run(agent.run("find it"))

    assert provider.sent == []


def test_an_allowed_hosted_tool_is_sent_once() -> None:
    _, apdp = _plugin()
    provider = _Provider()
    agent = _web_search_agent(provider)

    result = asyncio.run(agent.run("find it"))

    assert result.output == "ok"
    assert len(provider.sent) == 1
    assert [t["type"] for t in provider.tools()] == ["web_search"]
    assert len(_hosted_decisions(apdp)) == 1
    # Sent while the run was marked, under the run's own handle.
    assert provider.runs[0] is provider.handles[0] is not None


def test_a_remote_mcp_server_that_is_not_registered_is_refused() -> None:
    _plugin()
    provider = _Provider()
    agent = Agent(
        provider.model(),
        name="root-agent",
        capabilities=[NativeTool(MCPServerTool(id="docs", url=MCP_URL))],
    )

    with pytest.raises(HostedToolRefused):
        asyncio.run(agent.run("look it up"))

    assert provider.sent == []


def test_a_registered_remote_mcp_server_is_decided_and_sent() -> None:
    _, apdp = _plugin(registered_mcp_servers={MCP_URL: "docs"})
    provider = _Provider()
    agent = Agent(
        provider.model(),
        name="root-agent",
        capabilities=[NativeTool(MCPServerTool(id="docs", url=MCP_URL))],
    )

    asyncio.run(agent.run("look it up"))

    assert len(provider.sent) == 1
    assert [t["type"] for t in provider.tools()] == ["mcp"]
    assert any("docs" in str(c.get("resource")) for c in apdp.authorize_calls)


def test_registered_mcp_servers_must_map_urls_to_names() -> None:
    with pytest.raises(ValueError):
        WatchlightPydanticAIPlugin(
            apdp_url="http://localhost", registered_mcp_servers={MCP_URL: 1}  # type: ignore[dict-item]
        )


def test_a_nested_agents_request_is_decided_under_its_own_handle() -> None:
    _, apdp = _plugin()
    provider = _Provider()
    child = _web_search_agent(provider, name="child-agent")
    parent_handles: List[Any] = []

    def parent_model(messages: List[Any], info: AgentInfo) -> ModelResponse:
        if any(isinstance(p, ToolReturnPart) for m in messages for p in getattr(m, "parts", [])):
            return ModelResponse(parts=[TextPart("done")])
        return ModelResponse(parts=[ToolCallPart("consult", {})])

    parent = Agent(FunctionModel(parent_model), name="root-agent")

    @parent.tool_plain
    async def consult() -> str:
        parent_handles.append(provider_sdk_gate.current_run())
        result = await child.run("search")
        # Back in the parent's context: the parent's mark again.
        assert provider_sdk_gate.current_run() is parent_handles[0]
        return str(result.output)

    asyncio.run(parent.run("go"))

    assert len(provider.sent) == 1
    child_handle = provider.runs[0]
    assert child_handle is provider.handles[0]
    assert child_handle is not parent_handles[0]
    assert str(child_handle.agent_uuid) == CHILD_UUID
    assert str(parent_handles[0].agent_uuid) == ROOT_UUID
    (decision,) = _hosted_decisions(apdp)
    assert decision["execution_id"] == child_handle.execution_id


def test_a_nested_agents_denied_hosted_tool_is_never_sent() -> None:
    _plugin(deny="web_search")
    provider = _Provider()
    child = _web_search_agent(provider, name="child-agent")

    def parent_model(messages: List[Any], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("consult", {})])

    parent = Agent(FunctionModel(parent_model), name="root-agent")

    @parent.tool_plain
    async def consult() -> str:
        result = await child.run("search")
        return str(result.output)

    with pytest.raises(HostedToolRefused):
        asyncio.run(parent.run("go"))

    assert provider.sent == []


# ─── Every entry point ───────────────────────────────────────────────


def test_run_sync_decides_its_requests() -> None:
    _plugin(deny="web_search")
    provider = _Provider()
    agent = _web_search_agent(provider)

    with pytest.raises(HostedToolRefused):
        agent.run_sync("find it")

    assert provider.sent == []


def test_run_sync_sends_an_allowed_hosted_tool_once() -> None:
    _plugin()
    provider = _Provider()
    agent = _web_search_agent(provider)

    assert agent.run_sync("find it").output == "ok"

    assert len(provider.sent) == 1
    assert provider.runs[0] is not None


def test_iter_sends_an_allowed_hosted_tool_once() -> None:
    _plugin()
    provider = _Provider()
    agent = _web_search_agent(provider)

    async def drive() -> None:
        async with agent.iter("find it") as run:
            async for _ in run:
                pass

    asyncio.run(drive())

    assert len(provider.sent) == 1


def test_run_stream_decides_its_requests() -> None:
    _plugin(deny="web_search")
    provider = _Provider()
    agent = _web_search_agent(provider)

    async def drive() -> None:
        async with agent.run_stream("find it") as result:
            await result.get_output()

    with pytest.raises(HostedToolRefused):
        asyncio.run(drive())

    assert provider.sent == []


def test_run_stream_sync_decides_its_requests() -> None:
    _plugin(deny="web_search")
    provider = _Provider()
    agent = _web_search_agent(provider)

    with pytest.raises(HostedToolRefused):
        agent.run_stream_sync("find it").get_output()

    assert provider.sent == []


# ─── Models the SDK gate does not see ────────────────────────────────


def test_a_function_model_with_a_native_tool_is_refused() -> None:
    _plugin()
    called: List[Any] = []

    def model(messages: List[Any], info: AgentInfo) -> ModelResponse:
        called.append(info)
        return ModelResponse(parts=[TextPart("ok")])

    agent = Agent(
        FunctionModel(model), name="root-agent", capabilities=[NativeTool(WebSearchTool())]
    )

    with pytest.raises(NativeToolModelRefused):
        asyncio.run(agent.run("find it"))

    assert called == []


def test_a_function_model_with_a_native_tool_is_refused_when_streamed() -> None:
    _plugin()
    called: List[Any] = []

    async def stream(messages: List[Any], info: AgentInfo) -> Any:
        called.append(info)
        yield "ok"

    agent = Agent(
        FunctionModel(stream_function=stream),
        name="root-agent",
        capabilities=[NativeTool(WebSearchTool())],
    )

    async def drive() -> None:
        async with agent.run_stream("find it") as result:
            await result.get_output()

    with pytest.raises(NativeToolModelRefused):
        asyncio.run(drive())

    assert called == []


def test_a_function_model_without_native_tools_still_runs() -> None:
    _plugin()

    def model(messages: List[Any], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart("plain chat")])

    agent = Agent(FunctionModel(model), name="root-agent")

    assert asyncio.run(agent.run("hello")).output == "plain chat"


def test_a_subclass_of_a_known_model_with_a_native_tool_is_refused() -> None:
    _plugin()
    provider = _Provider()
    agent = _web_search_agent(provider, cls=_ResponsesSubclass)

    with pytest.raises(NativeToolModelRefused):
        asyncio.run(agent.run("find it"))

    assert provider.sent == []


def test_which_models_the_gate_sees() -> None:
    provider = _Provider()
    known = provider.model()
    assert sdk_gated(known)
    assert sdk_gated(FallbackModel(known, provider.model()))
    assert not sdk_gated(FallbackModel(known, FunctionModel(lambda m, i: ModelResponse(parts=[]))))
    assert not sdk_gated(provider.model(cls=_ResponsesSubclass))
    assert not sdk_gated(None)


# ─── A replaced wrap refuses the run ─────────────────────────────────


def test_a_replaced_model_request_wrap_refuses_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic_ai import _agent_graph

    _plugin()
    provider = _Provider()
    agent = _web_search_agent(provider)
    original = _agent_graph.model_request

    async def replaced(*args: Any, **kwargs: Any) -> Any:
        return await original(*args, **kwargs)

    monkeypatch.setattr(_agent_graph, "model_request", replaced)

    with pytest.raises(GovernanceUnavailable):
        asyncio.run(agent.run("find it"))

    assert provider.sent == []


def test_a_replaced_sdk_wrap_refuses_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from openai import _base_client

    _plugin()
    provider = _Provider()
    agent = _web_search_agent(provider)
    wrapped = _base_client.AsyncAPIClient.request

    async def replaced(*args: Any, **kwargs: Any) -> Any:
        return await wrapped(*args, **kwargs)

    monkeypatch.setattr(_base_client.AsyncAPIClient, "request", replaced)

    with pytest.raises(GovernanceUnavailable):
        asyncio.run(agent.run("find it"))

    assert provider.sent == []


# ─── Live count and unmarked requests ────────────────────────────────


def test_a_request_outside_the_runs_context_is_refused_while_it_is_live() -> None:
    _plugin()
    sent: List[Any] = []
    outcome: List[BaseException] = []
    client = openai.OpenAI(
        api_key="test",
        max_retries=0,
        http_client=httpx.Client(
            transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200, json=RESPONSE))
        ),
    )

    def unmarked() -> None:
        try:
            client.responses.create(model="gpt-4o", input="x", tools=[{"type": "web_search"}])
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            outcome.append(exc)

    def model(messages: List[Any], info: AgentInfo) -> ModelResponse:
        assert provider_sdk_gate.live()
        contextvars.Context().run(unmarked)
        return ModelResponse(parts=[TextPart("ok")])

    agent = Agent(FunctionModel(model), name="root-agent")
    asyncio.run(agent.run("go"))

    assert len(outcome) == 1 and isinstance(outcome[0], UnmarkedToolBindingRefused)
    assert sent == []


def test_nothing_is_live_after_a_run_ends_normally() -> None:
    _plugin()
    provider = _Provider()
    asyncio.run(_web_search_agent(provider).run("find it"))
    assert not provider_sdk_gate.live()
    assert provider_sdk_gate.current_run() is None


def test_nothing_is_live_after_a_run_fails() -> None:
    _plugin()
    provider = _Provider(status=500)

    with pytest.raises(Exception):
        asyncio.run(_web_search_agent(provider).run("find it"))

    assert len(provider.sent) == 1
    assert not provider_sdk_gate.live()


def test_nothing_is_live_after_a_run_is_cancelled() -> None:
    _plugin()

    async def drive() -> None:
        provider = _Provider(hold=True)
        task = asyncio.ensure_future(_web_search_agent(provider).run("find it"))
        assert provider.reached is not None
        await asyncio.wait_for(provider.reached.wait(), 10)
        assert provider_sdk_gate.live()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(drive())
    assert not provider_sdk_gate.live()


def test_nothing_is_live_after_a_refused_run_stream_sync() -> None:
    _plugin(deny="web_search")
    provider = _Provider()
    result: Optional[Any] = None
    with pytest.raises(HostedToolRefused):
        result = _web_search_agent(provider).run_stream_sync("find it")
        result.get_output()
    del result
    assert not provider_sdk_gate.live()


# ─── Invariant 19 ────────────────────────────────────────────────────


def test_invariant_19_passes_through_the_plugins_wiring() -> None:
    plugin, _ = _plugin()
    assert asyncio.run(check_hosted_tool_gate_wired(plugin, "watchlight_pydantic_ai")) == "ok"


def test_the_plugin_is_required_and_no_longer_pending() -> None:
    assert "watchlight-pydantic-ai" not in HOSTED_TOOL_PLUGINS_PENDING
    assert asyncio.run(check_required_hosted_tool_plugin("watchlight_pydantic_ai")) == "ok"
