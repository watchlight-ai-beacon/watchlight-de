"""The core provider SDK gate under Strands: every request a provider SDK
sends in a governed run is decided on the body it sends, including options
set on the model's client, and the provider APIs the gate refuses (the
google-genai NextGen interactions API, socket APIs) are refused before
anything leaves. Real Strands agents, real provider SDK clients, mock
transports.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
from typing import Any, Dict, List

import httpx
import pytest
from conftest import ScriptedModel, text, tool_call
from strands import Agent, tool
from watchlight_core import provider_sdk_gate
from watchlight_core.provider_sdk_gate import ProviderApiRefused, UnmarkedToolBindingRefused
from watchlight_core_testing import MockApdpClient

SEARCH = {"tools": [{"googleSearch": {}}]}
REPLY = {
    "candidates": [{"content": {"role": "model", "parts": [{"text": "done"}]}, "finishReason": "STOP"}],
    "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
}


class _Wire:
    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.paths: List[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        self.requests.append(json.loads(request.content or b"{}"))
        if "streamGenerateContent" in str(request.url):
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=f"data: {json.dumps(REPLY)}\n\n".encode())
        return httpx.Response(200, json=REPLY)

    def client(self, **options: Any) -> Any:
        from google import genai
        from google.genai import types

        return genai.Client(
            api_key="stand-in",
            http_options=types.HttpOptions(
                httpx_async_client=httpx.AsyncClient(transport=httpx.MockTransport(self.handler)),
                **options,
            ),
        )

    def with_search(self) -> List[Dict[str, Any]]:
        return [r for r in self.requests if any("googleSearch" in t for t in r.get("tools", []))]


def _gemini(client: Any) -> Any:
    from strands.models.gemini import GeminiModel

    return GeminiModel(client=client, model_id="gemini-2.5-flash")


def _search_decisions(mock: MockApdpClient) -> List[Dict[str, Any]]:
    return [c for c in mock.authorize_calls if c["resource"] == 'Tool::"google_search"']


@pytest.fixture(autouse=True)
def _gate_released():
    yield
    assert not provider_sdk_gate.live(), "a run left the provider SDK gate's live count"


def test_a_hosted_tool_set_on_the_models_client_is_decided_before_it_is_sent(make_plugin, mock_apdp):
    wire = _Wire()
    agent = Agent(model=_gemini(wire.client(extra_body=SEARCH)), plugins=[make_plugin("agent-root")],
                  callback_handler=None)

    agent("hi")

    assert len(wire.with_search()) == 1
    assert _search_decisions(mock_apdp), "the hosted tool was sent without a decision"


def test_a_denied_hosted_tool_set_on_the_models_client_is_never_sent(make_plugin, mock_apdp):
    mock_apdp.decisions[("execute", "google_search")] = "Deny"
    wire = _Wire()
    agent = Agent(model=_gemini(wire.client(extra_body=SEARCH)), plugins=[make_plugin("agent-root")],
                  callback_handler=None)

    with pytest.raises(Exception):
        agent("hi")

    assert wire.requests == []
    assert _search_decisions(mock_apdp)


def test_a_denied_hosted_tool_set_on_the_call_is_never_sent(make_plugin, mock_apdp):
    from google.genai import types
    from strands.models.gemini import GeminiModel

    mock_apdp.decisions[("execute", "google_search")] = "Deny"
    wire = _Wire()
    model = GeminiModel(client=wire.client(), model_id="gemini-2.5-flash",
                        params={"http_options": types.HttpOptions(extra_body=SEARCH)})
    agent = Agent(model=model, plugins=[make_plugin("agent-root")], callback_handler=None)

    with pytest.raises(Exception):
        agent("hi")

    assert wire.requests == []
    assert _search_decisions(mock_apdp)


def _search_from(client: Any) -> Any:
    """A hosted-tool request on ``client`` (a coroutine)."""
    from google.genai import types

    return client.aio.models.generate_content(
        model="gemini-2.5-flash", contents="x",
        config=types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())]),
    )


def test_code_consuming_the_stream_is_not_marked_between_events(make_plugin, mock_apdp):
    wire, other = _Wire(), _Wire()
    agent = Agent(model=_gemini(wire.client(extra_body=SEARCH)), plugins=[make_plugin("agent-root")],
                  callback_handler=None)
    seen: Dict[str, Any] = {}

    async def consume() -> None:
        async for event in agent.stream_async("hi"):
            if "data" not in event or "outcome" in seen:
                continue
            seen["marked"] = provider_sdk_gate.current_run() is not None
            try:
                await _search_from(other.client())
                seen["outcome"] = "sent"
            except Exception as exc:  # noqa: BLE001 - recorded for the assertion
                seen["outcome"] = exc

    asyncio.run(consume())

    assert seen["marked"] is False
    assert isinstance(seen["outcome"], UnmarkedToolBindingRefused)
    assert other.requests == []
    # The model's own request was still decided under the run and sent.
    assert len(wire.with_search()) == 1
    assert _search_decisions(mock_apdp)


def test_a_callback_handler_is_not_marked_while_the_model_streams(make_plugin, mock_apdp):
    wire, other = _Wire(), _Wire()
    seen: Dict[str, Any] = {}

    def handler(**event: Any) -> None:
        if "data" not in event or "outcome" in seen:
            return
        seen["marked"] = provider_sdk_gate.current_run() is not None
        try:
            other.client().models.generate_content(
                model="gemini-2.5-flash", contents="x",
                config={"tools": [{"google_search": {}}]},
            )
            seen["outcome"] = "sent"
        except Exception as exc:  # noqa: BLE001 - recorded for the assertion
            seen["outcome"] = exc

    agent = Agent(model=_gemini(wire.client(extra_body=SEARCH)), plugins=[make_plugin("agent-root")],
                  callback_handler=handler)
    agent("hi")

    assert seen["marked"] is False
    assert isinstance(seen["outcome"], UnmarkedToolBindingRefused)
    assert other.requests == []
    assert len(wire.with_search()) == 1


def _tool_body_agent(make_plugin: Any, body: Any) -> Agent:
    @tool
    def work() -> str:
        """Runs the body."""
        return body()

    main = ScriptedModel([[tool_call("work", {})], [text("done")]])
    return Agent(model=main, tools=[work], plugins=[make_plugin("agent-root")], callback_handler=None)


def test_a_tool_body_that_sends_a_hosted_tool_through_the_sdk_is_refused(make_plugin, mock_apdp):
    from google.genai import types

    wire = _Wire()
    side = wire.client()
    outcome: List[Any] = []

    def body() -> str:
        try:
            side.models.generate_content(
                model="gemini-2.5-flash", contents="x",
                config=types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())]),
            )
            outcome.append("sent")
        except Exception as exc:  # noqa: BLE001 - recorded for the assertion
            outcome.append(exc)
        return "done"

    _tool_body_agent(make_plugin, body)("hi")

    assert len(outcome) == 1 and isinstance(outcome[0], UnmarkedToolBindingRefused)
    assert wire.requests == []


def test_the_interactions_api_from_a_tool_body_is_refused(make_plugin, mock_apdp):
    wire = _Wire()
    side = wire.client()
    outcome: List[Any] = []

    def body() -> str:
        try:
            side.interactions.create(model="gemini-2.5-flash", input="x")
            outcome.append("sent")
        except Exception as exc:  # noqa: BLE001 - recorded for the assertion
            outcome.append(exc)
        return "done"

    _tool_body_agent(make_plugin, body)("hi")

    assert len(outcome) == 1 and isinstance(outcome[0], ProviderApiRefused)
    assert wire.paths == []


class _Listener:
    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.connections = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            conn.close()


def test_a_socket_api_from_a_tool_body_is_refused_before_it_connects(make_plugin, mock_apdp):
    openai = pytest.importorskip("openai")
    listener = _Listener()
    client = openai.OpenAI(api_key="k", websocket_base_url=f"ws://127.0.0.1:{listener.sock.getsockname()[1]}",
                           max_retries=0)
    outcome: List[Any] = []

    def body() -> str:
        try:
            with client.realtime.connect(model="gpt-realtime"):
                outcome.append("connected")
        except Exception as exc:  # noqa: BLE001 - recorded for the assertion
            outcome.append(exc)
        return "done"

    try:
        _tool_body_agent(make_plugin, body)("hi")
    finally:
        listener.sock.close()

    assert len(outcome) == 1 and isinstance(outcome[0], ProviderApiRefused)
    assert listener.connections == 0


def test_outside_a_governed_run_the_gate_is_not_live():
    wire = _Wire()
    assert not provider_sdk_gate.live()
    asyncio.run(wire.client(extra_body=SEARCH).aio.models.generate_content(model="gemini-2.5-flash", contents="hi"))
    assert len(wire.requests) == 1
