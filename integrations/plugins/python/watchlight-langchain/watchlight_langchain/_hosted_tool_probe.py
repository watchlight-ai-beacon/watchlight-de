"""The hosted-tool conformance hook (invariant 19) for this plugin.

The probe's request goes through the gate middleware's own model-call wrap:
it resolves the run, marks the call for the provider SDK gate and runs the
model, which sends the request through the real ``anthropic`` SDK on a mock
transport. A refused request never reaches the transport.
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
    """The run under the probe: the probe answers the hosted-tool
    decisions; anything else is refused."""

    is_quarantined = False
    state = None  # never ended

    async def authorize_action_detailed(self, *_args: Any, **_kw: Any) -> Any:
        from watchlight_core.results import AuthorizeResult

        return AuthorizeResult("deny", reason="conformance_probe_only")

    async def publish_observation(self, *_args: Any, **_kw: Any) -> None:
        return None


class _ConformanceProbeChatModel(BaseChatModel):
    """Sends its bound request through the ``anthropic`` SDK."""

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
    import anthropic
    from anthropic import _base_client

    from . import _lifecycle as lc
    from .middleware import WatchlightGateMiddleware

    hx = getattr(_base_client, "httpx2", None) or _base_client.httpx

    async def send(request: Any) -> Any:
        await probe.model_client.call(json.loads(request.content or b"{}"))
        return hx.Response(200, json={})

    client = anthropic.AsyncAnthropic(
        api_key="conformance-probe",
        max_retries=0,
        http_client=hx.AsyncClient(transport=hx.MockTransport(send)),
    )
    view = copy.copy(plugin)
    view.registered_mcp_servers = dict(probe.registered_mcp_servers)
    view.allowed_model_classes = [f"{__name__}:_ConformanceProbeChatModel"]
    gate = WatchlightGateMiddleware(plugin=view)
    model = _ConformanceProbeChatModel(client=client, request=probe.request)

    async def handler(request: Any) -> Any:
        return await request.model.ainvoke("probe")

    token = lc.register(probe.wrap(_ConformanceHandle()), is_root=False, ttl_seconds=60)
    try:
        await gate.awrap_model_call(
            SimpleNamespace(state={lc.STATE_TOKEN_KEY: token}, model=model), handler
        )
    finally:
        lc.detach(token)
        await client.close()
