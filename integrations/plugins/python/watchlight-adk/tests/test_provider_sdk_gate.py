"""The core provider SDK gate under ADK: every request google-genai sends
in a governed run is decided on the body it sends, including options set on
the model's client, and the provider APIs the gate refuses (the NextGen
interactions API, Gemini Live) are refused before anything leaves.

Every test runs a real ``InMemoryRunner`` over the real ``Gemini`` model
class and the real google-genai client, on an ``httpx.MockTransport`` that
records what reaches the provider.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

import httpx
import pytest
from google import genai
from google.adk.agents import LlmAgent
from google.adk.runners import InMemoryRunner
from google.adk.tools import FunctionTool
from google.genai import types

from watchlight_core import provider_sdk_gate
from watchlight_core.provider_sdk_gate import ProviderApiRefused, UnmarkedToolBindingRefused
from watchlight_adk.plugin import WatchlightPlugin
from watchlight_adk.traces import translate_adk_event

from .test_hosted_tool_gate import _allowed, _gemini, _GateApdp, _hosted_in_body
from .test_subagent_time_budget import APP_NAME, ROOT_NAME, ROOT_SLUG, USER_ID

TEXT = {
    "candidates": [
        {"content": {"role": "model", "parts": [{"text": "done"}]}, "finishReason": "STOP"}
    ]
}


class _Wire:
    """What reaches the provider."""

    def __init__(self) -> None:
        self.bodies: List[Dict[str, Any]] = []
        self.paths: List[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        self.bodies.append(json.loads(request.content or b"{}"))
        return httpx.Response(200, json=TEXT)

    def client(self, **options: Any) -> genai.Client:
        return genai.Client(
            api_key="test-key",
            http_options=types.HttpOptions(
                httpx_async_client=httpx.AsyncClient(transport=httpx.MockTransport(self.handler)),
                **options,
            ),
        )


def _plugin(apdp: _GateApdp) -> WatchlightPlugin:
    plugin = WatchlightPlugin(
        apdp_url="http://localhost:8081",
        tenant_id="t1",
        log_decisions=False,
        agent_slug=ROOT_SLUG,
        root_agent_name=ROOT_NAME,
    )
    plugin.apdp = apdp  # type: ignore[assignment]
    plugin.lineage._apdp = apdp  # type: ignore[attr-defined]
    return plugin


async def _run(
    apdp: _GateApdp,
    model: Any,
    *,
    tools: Any = (),
    plugin: Optional[WatchlightPlugin] = None,
) -> Optional[BaseException]:
    """One user turn; returns what it raised, if anything."""
    plugin = plugin or _plugin(apdp)
    live_before = provider_sdk_gate._live
    agent = LlmAgent(name=ROOT_NAME, model=model, tools=list(tools))
    runner = InMemoryRunner(agent=agent, app_name=APP_NAME, plugins=[plugin])
    session = await runner.session_service.create_session(app_name=APP_NAME, user_id=USER_ID)
    message = types.Content(role="user", parts=[types.Part.from_text(text="Look it up.")])
    raised: Optional[BaseException] = None
    events: List[Any] = []
    try:
        async for event in runner.run_async(
            user_id=USER_ID, session_id=session.id, new_message=message
        ):
            events.append(event)
    except Exception as exc:  # noqa: BLE001 - returned for the assertion
        raised = exc
    finally:
        await plugin.close()
    assert provider_sdk_gate._live == live_before, "the run left the gate's live count"
    return raised


SEARCH = {"tools": [{"googleSearch": {}}]}


@pytest.mark.asyncio
async def test_a_hosted_tool_set_on_the_models_client_is_decided_before_it_is_sent():
    wire = _Wire()
    apdp = _GateApdp()

    await _run(apdp, _gemini(wire.client(extra_body=SEARCH)))

    assert len(wire.bodies) == 1
    assert 'Tool::"google_search"' in _hosted_in_body(wire.bodies[0])
    assert _hosted_in_body(wire.bodies[0]) <= _allowed(apdp)


@pytest.mark.asyncio
async def test_a_denied_hosted_tool_set_on_the_models_client_is_never_sent():
    wire = _Wire()
    apdp = _GateApdp(deny={'Tool::"google_search"'})

    raised = await _run(apdp, _gemini(wire.client(extra_body=SEARCH)))

    assert wire.bodies == []
    assert raised is not None


@pytest.mark.asyncio
async def test_a_denied_hosted_tool_set_on_the_call_is_never_sent():
    # The per-call options reach the request through the request's config:
    # decided by the plugin's own gate and by the provider SDK gate.
    wire = _Wire()
    apdp = _GateApdp(deny={'Tool::"code_execution"'})

    def add(callback_context: Any, llm_request: Any) -> None:
        llm_request.config.http_options = types.HttpOptions(
            extra_body={"tools": [{"codeExecution": {}}]}
        )

    plugin = _plugin(apdp)
    agent = LlmAgent(name=ROOT_NAME, model=_gemini(wire.client()), before_model_callback=add)
    runner = InMemoryRunner(agent=agent, app_name=APP_NAME, plugins=[plugin])
    session = await runner.session_service.create_session(app_name=APP_NAME, user_id=USER_ID)
    message = types.Content(role="user", parts=[types.Part.from_text(text="Run it.")])
    events: List[Any] = []
    try:
        async for event in runner.run_async(
            user_id=USER_ID, session_id=session.id, new_message=message
        ):
            events.append(event)
    except Exception as exc:  # noqa: BLE001 - only what was sent matters here
        events.append(exc)
    finally:
        await plugin.close()
    assert wire.bodies == []


@pytest.mark.asyncio
async def test_the_interactions_api_is_refused_before_it_is_sent(caplog):
    wire = _Wire()
    apdp = _GateApdp()
    model = _gemini(wire.client())
    model.use_interactions_api = True

    with caplog.at_level(logging.WARNING):
        raised = await _run(apdp, model)

    assert wire.paths == []
    assert isinstance(raised, ProviderApiRefused) or any(
        "REFUSE-PROVIDER-API" in r.getMessage() for r in caplog.records
    )


@pytest.mark.asyncio
async def test_a_provider_api_refusal_is_recorded_in_lineage():
    plugin = _plugin(_GateApdp())
    handle_calls: List[Any] = []

    class _Recorder:
        async def emit(self, **capture: Any) -> None:
            handle_calls.append(capture)

    from watchlight_adk.plugin import _HostedToolGateHandle

    handle = _HostedToolGateHandle(
        plugin, agent_id="a1", active_handle=None, execution_id="e1", run=None
    )
    plugin.lineage = _Recorder()  # type: ignore[assignment]
    payload = provider_sdk_gate.provider_api_refusal_observation("gemini", "interactions", "POST")
    await handle.publish_observation(
        "tool_call_observed",
        payload,
        extra_metadata=dict(provider_sdk_gate.PROVIDER_API_REFUSED_METADATA),
    )
    (capture,) = handle_calls
    assert capture["hook"] == "provider_api_refused"
    event = translate_adk_event(capture=capture, execution_id="e1", agent_id="a1")
    assert event is not None
    assert event["payload"] == payload
    assert event["metadata"]["provider_api_refused"] is True
    with pytest.raises(ValueError):
        await handle.publish_observation("tool_call_observed", payload, extra_metadata={})


@pytest.mark.asyncio
async def test_a_tool_body_that_calls_the_provider_sdk_with_a_hosted_tool_is_refused():
    wire = _Wire()
    apdp = _GateApdp()
    outcome: List[Any] = []
    side = wire.client()

    async def research(topic: str) -> str:
        """Asks the model directly, with a hosted tool."""
        try:
            await side.aio.models.generate_content(
                model="gemini-2.5-flash",
                contents=topic,
                config=types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())]),
            )
            outcome.append("sent")
        except Exception as exc:  # noqa: BLE001 - recorded for the assertion
            outcome.append(exc)
        return "done"

    turns = iter(
        [
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [{"functionCall": {"name": "research", "args": {"topic": "x"}}}],
                        },
                        "finishReason": "STOP",
                    }
                ]
            }
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        wire.bodies.append(body)
        return httpx.Response(200, json=next(turns, TEXT))

    main = genai.Client(
        api_key="test-key",
        http_options=types.HttpOptions(
            httpx_async_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        ),
    )
    await _run(apdp, _gemini(main), tools=[FunctionTool(research)])

    assert len(outcome) == 1 and isinstance(outcome[0], UnmarkedToolBindingRefused)
    # Only the agent's own two model turns left; the tool body's request did not.
    assert all('Tool::"google_search"' not in _hosted_in_body(b) for b in wire.bodies)


@pytest.mark.asyncio
async def test_gemini_live_from_a_tool_body_is_refused_before_it_connects():
    apdp = _GateApdp()
    outcome: List[Any] = []
    side = genai.Client(api_key="test-key")

    async def talk(topic: str) -> str:
        """Opens a Gemini Live session."""
        try:
            async with side.aio.live.connect(model="gemini-live", config=None):
                outcome.append("connected")
        except Exception as exc:  # noqa: BLE001 - recorded for the assertion
            outcome.append(exc)
        return "done"

    turns = iter(
        [
            {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [{"functionCall": {"name": "talk", "args": {"topic": "x"}}}],
                        },
                        "finishReason": "STOP",
                    }
                ]
            }
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(turns, TEXT))

    main = genai.Client(
        api_key="test-key",
        http_options=types.HttpOptions(
            httpx_async_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        ),
    )
    await _run(apdp, _gemini(main), tools=[FunctionTool(talk)])

    assert len(outcome) == 1 and isinstance(outcome[0], ProviderApiRefused)


@pytest.mark.asyncio
async def test_outside_a_governed_run_the_gate_is_not_live(monkeypatch):
    # Unit tests elsewhere drive model callbacks without ending the turn;
    # this control needs no governed run live in the process.
    monkeypatch.setattr(provider_sdk_gate, "_live", 0)
    wire = _Wire()
    client = wire.client(extra_body=SEARCH)
    await client.aio.models.generate_content(model="gemini-2.5-flash", contents="hi")
    assert len(wire.bodies) == 1
