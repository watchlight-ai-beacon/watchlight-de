"""The hosted-tool conformance hook (invariant 19) for this plugin.

Imported only when the conformance run calls
:meth:`WatchlightDeepAgentsPlugin.conformance_hosted_tool_call`. The probe's
request goes through this plugin's own seam: the governance middleware's
``awrap_model_call`` resolves the run handle, marks the call for the
provider SDK gate and runs the model, which sends the request through the
real ``anthropic`` SDK. The probe's transport records the body actually
sent; a refused request never reaches it.
"""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult


class _ConformanceHandle:
    """The run handle under the hosted-tool conformance probe: the probe
    answers the hosted-tool decisions; anything else is refused."""

    async def authorize_action_detailed(self, *_args: Any, **_kw: Any) -> Any:
        from watchlight_core.results import AuthorizeResult

        return AuthorizeResult("deny", reason="conformance_probe_only")

    async def publish_observation(self, *_args: Any, **_kw: Any) -> None:
        return None


class _ConformanceProbeChatModel(BaseChatModel):
    """The chat model the conformance hook runs: it sends its bound request
    through the ``anthropic`` SDK, whose transport hands the body actually
    sent to the probe's recording client."""

    client: Any = None
    request: Any = None

    @property
    def _llm_type(self) -> str:
        return "watchlight-conformance-probe"

    def _generate(self, *_a: Any, **_kw: Any) -> ChatResult:
        raise RuntimeError("the conformance probe model is async only")

    async def _agenerate(self, *_a: Any, **_kw: Any) -> ChatResult:
        await self.client.post("/v1/messages", body=self.request, cast_to=object)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=""))])


async def hosted_tool_call(plugin: Any, probe: Any) -> None:
    """One governed model call of ``probe.request`` through the governance
    middleware's model-call wrap, with ``probe.wrap(...)`` as the run
    handle and ``probe.registered_mcp_servers`` as the registry."""
    import anthropic
    from anthropic import _base_client

    from .middleware import _ACTIVE_HANDLE, build_governance_middleware

    hx = getattr(_base_client, "httpx2", None) or _base_client.httpx

    async def send(request: Any) -> Any:
        await probe.model_client.call(json.loads(request.content or b"{}"))
        return hx.Response(200, json={})

    client = anthropic.AsyncAnthropic(
        api_key="conformance-probe",
        max_retries=0,
        http_client=hx.AsyncClient(transport=hx.MockTransport(send)),
    )
    # The plugin as configured, with the probe's registry and the probe's
    # own chat model class allowed (it binds no tool in LangChain's view;
    # its request is decided by the SDK gate like any other).
    view = copy.copy(plugin)
    view.registered_mcp_servers = dict(probe.registered_mcp_servers)
    view.allowed_model_classes = [f"{__name__}:_ConformanceProbeChatModel"]
    middleware = build_governance_middleware(
        plugin=view,
        agent_slug="conformance-probe",
        subagent_scopes={},
        subagent_slugs={},
        is_child=False,
    )
    model = _ConformanceProbeChatModel(client=client, request=probe.request)

    async def handler(request: Any) -> Any:
        return await request.model.ainvoke("probe")

    # The handle is resolved by the middleware from the active-handle
    # context variable (no graph state carries a run token here).
    token = _ACTIVE_HANDLE.set(probe.wrap(_ConformanceHandle()))
    try:
        await middleware.awrap_model_call(SimpleNamespace(state=None, model=model), handler)
    finally:
        _ACTIVE_HANDLE.reset(token)
        await client.close()
