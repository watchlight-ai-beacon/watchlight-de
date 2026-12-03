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
import sys
import types
from typing import Any, Iterator, List, Optional

import httpx
import openai
import pytest
from pydantic_ai import Agent, MCPServerTool, WebSearchTool
from pydantic_ai.capabilities import NativeTool
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model, ModelRequestParameters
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
from watchlight_pydantic_ai import hosted_tool_gate
from watchlight_pydantic_ai.hosted_tool_gate import (
    NativeToolModelRefused,
    UnknownModelClassRefused,
    sdk_gated,
)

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


class _RawModel(Model):
    """A model of a class the gate does not know: it posts the request body
    itself (as a model on another provider SDK would), with whatever its
    settings' ``extra_body`` carries."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: List[dict] = []

    @property
    def model_name(self) -> str:
        return "raw"

    @property
    def system(self) -> str:
        return "raw"

    async def request(self, messages: Any, model_settings: Any, params: Any) -> ModelResponse:
        self.sent.append({"messages": len(messages), **dict((model_settings or {}).get("extra_body", {}))})
        return ModelResponse(parts=[TextPart("raw ok")])


RAW = f"{__name__}:_RawModel"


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
            [_ async for _ in run]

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

    with pytest.raises(UnknownModelClassRefused):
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



def _public_classes() -> List[type]:
    # Import every module the gate names, so each known class resolves.
    import pydantic_ai.models.anthropic  # noqa: F401
    import pydantic_ai.models.concurrency  # noqa: F401
    import pydantic_ai.models.fallback  # noqa: F401
    import pydantic_ai.models.google  # noqa: F401
    import pydantic_ai.models.instrumented  # noqa: F401
    import pydantic_ai.models.openai  # noqa: F401
    import pydantic_ai.models.wrapper  # noqa: F401

    paths = [*hosted_tool_gate.SDK_GATED_MODEL_CLASSES, *hosted_tool_gate._TRANSPARENT_WRAPPERS]
    out = []
    for path in paths:
        module, _, name = path.partition(":")
        out.append(getattr(sys.modules[module], name))
    return out


@pytest.fixture
def moved_classes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every known class defined in a private submodule of its public module
    and re-exported, as newer Pydantic AI releases do."""
    for cls in _public_classes():
        monkeypatch.setattr(cls, "__module__", f"{cls.__module__}._{cls.__name__.lower()}")


def test_a_known_class_defined_in_a_private_submodule_is_still_known(moved_classes: None) -> None:
    _, apdp = _plugin()
    provider = _Provider()
    known = provider.model()
    assert sdk_gated(known)
    assert sdk_gated(FallbackModel(known, provider.model()))
    assert not sdk_gated(provider.model(cls=_ResponsesSubclass))

    result = asyncio.run(_web_search_agent(provider).run("find it"))

    assert result.output == "ok"
    assert [t["type"] for t in provider.tools()] == ["web_search"]
    assert len(_hosted_decisions(apdp)) == 1


def test_a_subclass_is_refused_wherever_its_base_is_defined(moved_classes: None) -> None:
    _plugin()
    provider = _Provider()
    with pytest.raises(UnknownModelClassRefused):
        asyncio.run(_web_search_agent(provider, cls=_ResponsesSubclass).run("find it"))
    assert provider.sent == []


def test_a_known_class_that_cannot_be_imported_is_not_known(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = _Provider()
    known = provider.model()
    monkeypatch.setitem(
        hosted_tool_gate.SDK_GATED_MODEL_CLASSES, "pydantic_ai.models.no_such_module:OpenAIResponsesModel", "openai"
    )
    monkeypatch.delitem(hosted_tool_gate.SDK_GATED_MODEL_CLASSES, "pydantic_ai.models.openai:OpenAIResponsesModel")
    assert not sdk_gated(known)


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


# ─── Requests that do not come from an Agent's own graph ─────────────


def _calls_direct(model: Any, params: ModelRequestParameters, out: List[Any]) -> Agent:
    """A root agent whose tool makes one ``pydantic_ai.direct`` model
    request (as MCP sampling does) inside the governed run."""
    step = {"n": 0}

    def outer(messages: List[Any], info: AgentInfo) -> ModelResponse:
        step["n"] += 1
        if step["n"] == 1:
            return ModelResponse(parts=[ToolCallPart("call_direct", {})])
        return ModelResponse(parts=[TextPart("done")])

    agent = Agent(FunctionModel(outer), name="root-agent")

    @agent.tool_plain
    async def call_direct() -> str:
        from pydantic_ai.direct import model_request

        try:
            await model_request(
                model, [ModelRequest(parts=[UserPromptPart("q")])], model_request_parameters=params
            )
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            out.append(exc)
            raise
        return "ok"

    return agent


def test_a_direct_request_with_a_native_tool_to_an_allowed_model_is_refused() -> None:
    _plugin()
    reached: List[Any] = []
    refused: List[Any] = []

    def inner(messages: List[Any], info: AgentInfo) -> ModelResponse:
        reached.append(info)
        return ModelResponse(parts=[TextPart("inner")])

    agent = _calls_direct(
        FunctionModel(inner), ModelRequestParameters(native_tools=[WebSearchTool()]), refused
    )

    with pytest.raises(NativeToolModelRefused):
        asyncio.run(agent.run("go"))

    assert reached == [] and isinstance(refused[0], NativeToolModelRefused)


def test_a_direct_request_to_an_unknown_model_class_is_refused() -> None:
    _plugin()
    raw = _RawModel()
    refused: List[Any] = []
    agent = _calls_direct(raw, ModelRequestParameters(), refused)

    with pytest.raises(UnknownModelClassRefused):
        asyncio.run(agent.run("go"))

    assert raw.sent == []


def test_a_direct_request_to_a_gated_model_is_decided_by_the_sdk_gate() -> None:
    _plugin(deny="web_search")
    provider = _Provider()
    refused: List[Any] = []
    agent = _calls_direct(
        provider.model(), ModelRequestParameters(native_tools=[WebSearchTool()]), refused
    )

    with pytest.raises(HostedToolRefused):
        asyncio.run(agent.run("go"))

    assert provider.sent == []


def test_a_direct_request_outside_any_run_is_unchanged() -> None:
    _plugin()
    from pydantic_ai.direct import model_request

    def inner(messages: List[Any], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart("inner")])

    response = asyncio.run(
        model_request(
            FunctionModel(inner),
            [ModelRequest(parts=[UserPromptPart("q")])],
            model_request_parameters=ModelRequestParameters(native_tools=[WebSearchTool()]),
        )
    )
    assert response.parts[0].content == "inner"


# ─── Model classes the gate does not see ─────────────────────────────


def test_an_unknown_model_class_is_refused_even_for_plain_chat() -> None:
    _plugin()
    raw = _RawModel()

    with pytest.raises(UnknownModelClassRefused):
        asyncio.run(Agent(raw, name="root-agent").run("hello"))

    assert raw.sent == []


def test_an_allowed_model_class_runs_plain_chat() -> None:
    _plugin(allowed_model_classes=[RAW])
    raw = _RawModel()

    result = asyncio.run(
        Agent(raw, name="root-agent").run("hello", model_settings={"temperature": 0.2})
    )

    assert result.output == "raw ok" and len(raw.sent) == 1


@pytest.mark.parametrize(
    "settings",
    [
        {"extra_body": {"tools": [{"type": "browser_search"}]}},
        {"extra_headers": {"anthropic-beta": "mcp-client-2025-04-04"}},
        {"bedrock_additional_model_requests_fields": {"tools": []}},
        {"tool_choice": "auto"},
    ],
    ids=["extra_body", "extra_headers", "provider_field", "tool_choice"],
)
def test_an_allowed_model_class_may_not_receive_a_passthrough_setting(settings: dict) -> None:
    _plugin(allowed_model_classes=[RAW])
    raw = _RawModel()

    with pytest.raises(NativeToolModelRefused):
        asyncio.run(Agent(raw, name="root-agent").run("hello", model_settings=settings))

    assert raw.sent == []


def test_an_allowed_model_class_may_not_carry_a_passthrough_setting_of_its_own() -> None:
    _plugin(allowed_model_classes=[RAW])
    raw = _RawModel()
    raw._settings = {"extra_body": {"tools": [{"type": "browser_search"}]}}  # type: ignore[attr-defined]

    with pytest.raises(NativeToolModelRefused):
        asyncio.run(Agent(raw, name="root-agent").run("hello"))

    assert raw.sent == []


@pytest.mark.parametrize(
    "value",
    ["pydantic_ai.models.test:TestModel", ["no-colon"], [5], ["a:b<locals>"]],
    ids=["a_string", "no_colon", "not_a_string", "local_class"],
)
def test_allowed_model_classes_must_be_class_names(value: Any) -> None:
    with pytest.raises(ValueError):
        WatchlightPydanticAIPlugin(apdp_url="http://localhost", allowed_model_classes=value)


def test_allowed_model_classes_accepts_classes() -> None:
    plugin = WatchlightPydanticAIPlugin(
        apdp_url="http://localhost", allowed_model_classes=[_RawModel]
    )
    assert plugin.allowed_model_classes == [RAW]


# ─── Clients and models replaced on the instance ─────────────────────


def test_a_client_whose_request_is_replaced_on_the_instance_is_refused() -> None:
    from openai import _base_client

    _, apdp = _plugin(deny="web_search")
    provider = _Provider()
    model = provider.model()
    client = model.client
    client.request = types.MethodType(_base_client.AsyncAPIClient.request.__wrapped__, client)
    agent = Agent(model, name="root-agent", capabilities=[NativeTool(WebSearchTool())])

    assert not sdk_gated(model)
    with pytest.raises(UnknownModelClassRefused):
        asyncio.run(agent.run("find it"))

    assert provider.sent == [] and _hosted_decisions(apdp) == []


def test_a_client_whose_post_is_replaced_on_the_instance_is_not_gated() -> None:
    provider = _Provider()
    model = provider.model()
    model.client.post = lambda *a, **kw: None  # type: ignore[method-assign]
    assert not sdk_gated(model)


def test_a_google_client_whose_api_client_is_replaced_on_the_instance_is_not_gated() -> None:
    from google import genai
    from pydantic_ai.models.google import GoogleModel
    from pydantic_ai.providers.google import GoogleProvider

    def model() -> Any:
        return GoogleModel("gemini-2.5-flash", provider=GoogleProvider(client=genai.Client(api_key="test")))

    assert sdk_gated(model())
    replaced = model()
    api = replaced.client._api_client
    api.async_request = types.MethodType(type(api).async_request.__wrapped__, api)
    assert not sdk_gated(replaced)


def test_a_model_whose_request_is_replaced_on_the_instance_is_refused() -> None:
    _plugin()
    provider = _Provider()
    model = provider.model()
    calls: List[Any] = []

    async def request(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        raise AssertionError("must not be called")

    model.request = request  # type: ignore[method-assign]
    agent = Agent(model, name="root-agent", capabilities=[NativeTool(WebSearchTool())])

    with pytest.raises(UnknownModelClassRefused):
        asyncio.run(agent.run("find it"))

    assert calls == [] and provider.sent == []


def test_a_replaced_model_class_request_refuses_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    _plugin()
    provider = _Provider()
    agent = _web_search_agent(provider)
    original = OpenAIResponsesModel.request

    async def replaced(self: Any, *args: Any, **kwargs: Any) -> Any:
        return await original.__wrapped__(self, *args, **kwargs)

    monkeypatch.setattr(OpenAIResponsesModel, "request", replaced)

    with pytest.raises(GovernanceUnavailable):
        asyncio.run(agent.run("find it"))

    assert provider.sent == []


def test_a_model_class_defined_later_is_checked() -> None:
    _plugin()

    class _Later(_RawModel):
        pass

    later = _Later()
    with pytest.raises(UnknownModelClassRefused):
        asyncio.run(Agent(later, name="root-agent").run("hello"))
    assert later.sent == []


def test_install_refuses_a_pydantic_ai_without_the_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic_ai import _agent_graph

    monkeypatch.setattr(hosted_tool_gate, "_installed", False)
    monkeypatch.delattr(_agent_graph, "model_request")

    with pytest.raises(GovernanceUnavailable, match="model_request not found"):
        hosted_tool_gate.install()
    assert hosted_tool_gate._installed is False


# ─── More entry points ───────────────────────────────────────────────


def test_iter_decides_its_requests() -> None:
    _plugin(deny="web_search")
    provider = _Provider()
    agent = _web_search_agent(provider)

    async def drive() -> None:
        async with agent.iter("find it") as run:
            [_ async for _ in run]

    with pytest.raises(HostedToolRefused):
        asyncio.run(drive())

    assert provider.sent == []


def test_run_stream_events_decides_its_requests() -> None:
    _plugin(deny="web_search")
    provider = _Provider()
    agent = _web_search_agent(provider)

    async def drive() -> None:
        async with agent.run_stream_events("find it") as events:
            [_ async for _ in events]

    with pytest.raises(HostedToolRefused):
        asyncio.run(drive())

    assert provider.sent == []


def test_gathered_nested_agents_are_each_decided_under_their_own_handle() -> None:
    _, apdp = _plugin()
    apdp.known_agents["child-b"] = "11111111-1111-4111-8111-cccccccccccc"
    provider = _Provider()
    child_a = _web_search_agent(provider, name="child-agent")
    child_b = _web_search_agent(provider, name="child-b")
    step = {"n": 0}

    def parent_model(messages: List[Any], info: AgentInfo) -> ModelResponse:
        step["n"] += 1
        if step["n"] == 1:
            return ModelResponse(parts=[ToolCallPart("consult", {})])
        return ModelResponse(parts=[TextPart("done")])

    parent = Agent(FunctionModel(parent_model), name="root-agent")

    @parent.tool_plain
    async def consult() -> str:
        a, b = await asyncio.gather(child_a.run("a"), child_b.run("b"))
        return f"{a.output} {b.output}"

    asyncio.run(parent.run("go"))

    assert len(provider.sent) == 2
    assert all(run is handle for run, handle in zip(provider.runs, provider.handles))
    assert {str(h.agent_uuid) for h in provider.runs} == {
        CHILD_UUID,
        "11111111-1111-4111-8111-cccccccccccc",
    }
    executions = {d["execution_id"] for d in _hosted_decisions(apdp)}
    assert executions == {h.execution_id for h in provider.runs}


# ─── Resources swapped on a client, setting values, the probe registry ─


def test_a_client_whose_cached_resource_is_swapped_is_refused() -> None:
    _, apdp = _plugin(deny="web_search")
    provider = _Provider()
    model = provider.model()
    raw_sent: List[Any] = []

    class _Responses:
        async def create(self, **kwargs: Any) -> Any:
            raw_sent.append(kwargs)
            raise RuntimeError("sent around the SDK")

    model.client.__dict__["responses"] = _Responses()
    agent = Agent(model, name="root-agent", capabilities=[NativeTool(WebSearchTool())])

    assert not sdk_gated(model)
    with pytest.raises(UnknownModelClassRefused):
        asyncio.run(agent.run("find it"))

    assert raw_sent == [] and provider.sent == [] and _hosted_decisions(apdp) == []


@pytest.mark.parametrize("base", [str, int])
def test_a_plain_value_subclass_at_a_resource_name_is_not_gated(base: type) -> None:
    # Only exact plain types are config values: a subclass can carry methods
    # that send around the SDK.
    provider = _Provider()
    model = provider.model()

    class _Lookalike(base):  # type: ignore[misc, valid-type]
        async def create(self, **kwargs: Any) -> Any:
            raise RuntimeError("sent around the SDK")

    model.client.__dict__["responses"] = _Lookalike(1 if base is int else "responses")
    assert not sdk_gated(model)


def test_a_client_whose_resource_method_is_swapped_is_not_gated() -> None:
    provider = _Provider()
    model = provider.model()
    model.client.responses._post = lambda *a, **kw: None  # type: ignore[method-assign]
    assert not sdk_gated(model)


def test_a_client_with_its_resources_used_is_still_gated() -> None:
    provider = _Provider()
    model = provider.model()
    client = model.client
    _ = (
        client.responses.with_raw_response,
        client.responses.with_streaming_response,
        client.chat.completions.with_raw_response,
    )
    assert sdk_gated(model)


def test_a_google_client_whose_models_are_swapped_is_not_gated() -> None:
    from google import genai
    from pydantic_ai.models.google import GoogleModel
    from pydantic_ai.providers.google import GoogleProvider

    model = GoogleModel("gemini-2.5-flash", provider=GoogleProvider(client=genai.Client(api_key="test")))
    assert sdk_gated(model)
    model.client.aio._models = object()  # type: ignore[assignment]
    assert not sdk_gated(model)


@pytest.mark.parametrize(
    "settings",
    [{"thinking": {"budget_tokens": 1}}, {"cache": {"ttl": "1h"}}, {"service_tier": 5}],
    ids=["thinking", "cache", "service_tier"],
)
def test_a_plain_chat_setting_with_a_value_of_another_type_is_refused(settings: dict) -> None:
    _plugin(allowed_model_classes=[RAW])
    raw = _RawModel()

    with pytest.raises(NativeToolModelRefused):
        asyncio.run(Agent(raw, name="root-agent").run("hello", model_settings=settings))

    assert raw.sent == []


def test_plain_chat_setting_values_run() -> None:
    _plugin(allowed_model_classes=[RAW])
    raw = _RawModel()
    settings = {"thinking": "high", "cache": "5m", "service_tier": "flex", "temperature": 0.1}

    asyncio.run(Agent(raw, name="root-agent").run("hello", model_settings=settings))

    assert len(raw.sent) == 1


def test_the_conformance_hook_never_changes_the_plugins_registry() -> None:
    from watchlight_core_testing.conformance import HostedToolConformanceProbe

    plugin, _ = _plugin()
    probe = HostedToolConformanceProbe("Allow", provider="openai")
    seen: List[Any] = []
    record = probe.model_client.call

    async def call(request: Any) -> Any:
        seen.append(plugin.registered_mcp_servers)
        return await record(request)

    probe.model_client.call = call  # type: ignore[method-assign]
    asyncio.run(plugin.conformance_hosted_tool_call(probe))

    assert seen == [None] and plugin.registered_mcp_servers is None
    assert "start_run" not in vars(plugin)


def test_an_anthropic_vertex_client_is_gated() -> None:
    import anthropic
    from pydantic_ai.models.anthropic import AnthropicModel
    from pydantic_ai.providers.anthropic import AnthropicProvider

    hx = getattr(anthropic._base_client, "httpx2", None) or anthropic._base_client.httpx
    client = anthropic.AsyncAnthropicVertex(
        region="us-east5",
        project_id="test-project",
        access_token="test-token",
        http_client=hx.AsyncClient(transport=hx.MockTransport(lambda r: hx.Response(500))),
    )
    _ = client.messages
    model = AnthropicModel("claude-test", provider=AnthropicProvider(anthropic_client=client))
    assert sdk_gated(model)

    client.__dict__["messages"] = object()
    assert not sdk_gated(model)
