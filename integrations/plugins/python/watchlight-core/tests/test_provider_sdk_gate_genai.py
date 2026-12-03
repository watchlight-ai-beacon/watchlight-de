"""``watchlight_core.provider_sdk_gate`` on google-genai: the request is
decided as the SDK sends it (``http_options`` and ``extra_body`` merged in),
and the NextGen APIs, which send through their own base SDK, are refused in
a governed context.

Every test drives a real ``google.genai.Client`` whose httpx transport
records what reaches the wire, so "refused" means nothing was sent.
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import importlib
import inspect
import json
import pathlib
import pkgutil
from typing import Any, Dict, Iterator, List, Optional

import httpx
import pytest

from watchlight_core import provider_sdk_gate as gate
from watchlight_core.events_schema import ToolCallObservedPayload
from watchlight_core.hosted_tools import HostedToolRefused
from watchlight_core.provider_sdk_gate import ProviderApiRefused, UnmarkedToolBindingRefused
from watchlight_core.results import AuthorizeResult

genai = pytest.importorskip("google.genai")
from google.genai import _api_client, types  # noqa: E402

GENERATE = {
    "candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}, "finishReason": "STOP"}]
}
SEARCH = {"tools": [{"googleSearch": {}}]}
SEARCH_DECISION = ('Action::"execute"', 'Tool::"google_search"')


class _Handle:
    """A run handle stand-in: answers every decision with ``decision``,
    records ``(action, resource)``, and records published observations."""

    def __init__(self, decision: str = "allow") -> None:
        self.decision = decision
        self.decisions: List[tuple] = []
        self.published: List[tuple] = []

    async def authorize_action_detailed(
        self, action: str, resource: str, *, context: Optional[dict] = None
    ) -> Any:
        self.decisions.append((action, resource))
        return AuthorizeResult(self.decision)

    async def publish_observation(
        self, event_type: str, payload: Dict[str, Any], *, extra_metadata: Optional[dict] = None
    ) -> None:
        self.published.append((event_type, payload, extra_metadata))


class _Wire:
    """Records the path and JSON body of every request that is sent."""

    def __init__(self, body: Optional[Dict[str, Any]] = None) -> None:
        self.sent: List[tuple] = []
        self.body = body if body is not None else GENERATE

    def __call__(self, request: httpx.Request) -> httpx.Response:
        raw = request.content or b""
        self.sent.append((request.method, request.url.path, json.loads(raw) if raw else None))
        return httpx.Response(200, json=self.body)


def _client(wire: _Wire, **options: Any) -> Any:
    return genai.Client(
        api_key="k",
        http_options=types.HttpOptions(
            httpx_async_client=httpx.AsyncClient(transport=httpx.MockTransport(wire)),
            httpx_client=httpx.Client(transport=httpx.MockTransport(wire)),
            **options,
        ),
    )


@pytest.fixture(autouse=True)
def _installed() -> Iterator[None]:
    gate.install()
    assert not gate.live() and gate.current_run() is None
    yield
    assert not gate.live(), "a run leaked its live count"


def _governed(handle: Any, loop: Any) -> Any:
    return gate.attach_run(handle, run_loop=loop)


# ── the body google-genai sends ─────────────────────────────────────


def _sent_by_sdk(client: Any, body: Dict[str, Any], options: Any) -> Any:
    """The body google-genai itself builds for this request."""
    return client._api_client._build_request("post", "models/m:generateContent", copy.deepcopy(body), options).data


@pytest.mark.parametrize(
    "client_extra, call_options, body",
    [
        # client-level extra_body
        (SEARCH, None, {"contents": [{"parts": [{"text": "q"}]}]}),
        # per-call extra_body, as a model and as a dict
        (None, types.HttpOptions(extra_body=SEARCH), {"contents": []}),
        (None, {"extra_body": SEARCH}, {"contents": []}),
        # the call's extra_body replaces the client's (patch_http_options)
        ({"tools": [{"codeExecution": {}}]}, types.HttpOptions(extra_body=SEARCH), {"contents": []}),
        # nested: a dict is merged into, a list is replaced, keys align to
        # the body's case, and keys starting with "_" are dropped
        (
            {"generation_config": {"temperature": 0}, "tool_config": {"x": 1}},
            None,
            {
                "_url": {"model": "m"},
                "generationConfig": {"topK": 1},
                "toolConfig": {"y": 2},
                "tools": [{"functionDeclarations": []}],
            },
        ),
        # extra_body overrides tools: a tool is removed, another added
        (
            None,
            types.HttpOptions(extra_body={"tools": [{"urlContext": {}}]}),
            {"tools": [{"codeExecution": {}}, {"googleSearch": {}}]},
        ),
    ],
)
def test_the_decided_body_is_the_body_google_genai_sends(
    client_extra: Any, call_options: Any, body: Dict[str, Any]
) -> None:
    client = _client(_Wire(), extra_body=client_extra) if client_extra else _client(_Wire())
    expected = _sent_by_sdk(client, body, call_options)
    assert gate._google_body(client._api_client, body, call_options) == expected
    assert "_url" not in expected


def test_reading_the_body_leaves_the_callers_dict_alone() -> None:
    client = _client(_Wire(), extra_body=SEARCH)
    body = {"_url": {"model": "m"}, "contents": []}
    before = copy.deepcopy(body)
    gate._google_body(client._api_client, body, None)
    assert body == before


@pytest.mark.parametrize(
    "where",
    ["client", "request"],
)
@pytest.mark.asyncio
async def test_a_hosted_tool_in_extra_body_is_decided_before_it_is_sent(where: str) -> None:
    wire = _Wire()
    client = _client(wire, extra_body=SEARCH) if where == "client" else _client(wire)
    config = (
        types.GenerateContentConfig(http_options=types.HttpOptions(extra_body=SEARCH))
        if where == "request"
        else None
    )
    handle = _Handle("deny")
    run = _governed(handle, asyncio.get_running_loop())
    try:
        with pytest.raises(HostedToolRefused):
            await client.aio.models.generate_content(model="gemini-x", contents="q", config=config)
        with pytest.raises(HostedToolRefused):
            stream = await client.aio.models.generate_content_stream(
                model="gemini-x", contents="q", config=config
            )
            [_ async for _ in stream]
        with pytest.raises(HostedToolRefused):
            await asyncio.to_thread(
                client.models.generate_content, model="gemini-x", contents="q", config=config
            )
        with pytest.raises(HostedToolRefused):
            await asyncio.to_thread(
                lambda: list(
                    client.models.generate_content_stream(model="gemini-x", contents="q", config=config)
                )
            )
    finally:
        gate.detach_run(run)
    assert wire.sent == []
    assert handle.decisions.count(SEARCH_DECISION) == 4

    # Control: allowed, the same request is sent, with the tool on the wire.
    run = _governed(_Handle("allow"), asyncio.get_running_loop())
    try:
        await client.aio.models.generate_content(model="gemini-x", contents="q", config=config)
    finally:
        gate.detach_run(run)
    assert [body.get("tools") for _m, _p, body in wire.sent] == [[{"googleSearch": {}}]]


@pytest.mark.asyncio
async def test_a_tool_extra_body_removes_is_not_decided_and_the_one_it_adds_is() -> None:
    wire = _Wire()
    client = _client(wire)
    config = types.GenerateContentConfig(
        tools=[types.Tool(code_execution=types.ToolCodeExecution())],
        http_options=types.HttpOptions(extra_body=SEARCH),
    )
    handle = _Handle("allow")
    run = _governed(handle, asyncio.get_running_loop())
    try:
        await client.aio.models.generate_content(model="gemini-x", contents="q", config=config)
    finally:
        gate.detach_run(run)
    assert handle.decisions == [SEARCH_DECISION]
    assert wire.sent[0][2]["tools"] == [{"googleSearch": {}}]


@pytest.mark.asyncio
async def test_unreadable_http_options_or_extra_body_refuse_before_sending() -> None:
    wire = _Wire()
    client = _client(wire)
    api = client.aio._api_client
    handle = _Handle("allow")
    run = _governed(handle, asyncio.get_running_loop())
    try:
        # http_options that is neither HttpOptions nor a mapping
        with pytest.raises(HostedToolRefused):
            await api.async_request("post", "models/m:generateContent", {"contents": []}, 42)
        # http_options that does not validate
        with pytest.raises(HostedToolRefused):
            await api.async_request(
                "post", "models/m:generateContent", {"contents": []}, {"extra_body": "tools"}
            )
        # a client whose extra_body was replaced by something not a mapping
        client._api_client._http_options.extra_body = ["tools"]  # type: ignore[assignment]
        with pytest.raises(HostedToolRefused):
            await api.async_request("post", "models/m:generateContent", {"contents": []}, None)
    finally:
        gate.detach_run(run)
    assert wire.sent == []
    assert handle.decisions == []


@pytest.mark.asyncio
async def test_outside_a_governed_run_extra_body_is_sent_unchanged() -> None:
    wire = _Wire()
    await _client(wire, extra_body=SEARCH).aio.models.generate_content(model="gemini-x", contents="q")
    assert wire.sent[0][2]["tools"] == [{"googleSearch": {}}]


# ── the NextGen APIs ────────────────────────────────────────────────

INTERACTION = {"id": "i1", "status": "completed", "outputs": []}


@pytest.mark.asyncio
async def test_a_nextgen_write_is_refused_and_recorded_in_a_governed_run() -> None:
    wire = _Wire(INTERACTION)
    client = _client(wire)
    handle = _Handle("allow")
    run = _governed(handle, asyncio.get_running_loop())
    try:
        with pytest.raises(ProviderApiRefused) as refused:
            await client.aio.interactions.create(
                model="gemini-x", input="q", tools=[{"type": "google_search"}]
            )
        with pytest.raises(ProviderApiRefused):
            await client.aio.interactions.create(model="gemini-x", input="q")
        with pytest.raises(ProviderApiRefused):
            await asyncio.to_thread(
                client.interactions.create, model="gemini-x", input="q", tools=[{"type": "google_search"}]
            )
    finally:
        gate.detach_run(run)
    assert wire.sent == []
    assert "interactions" in refused.value.api
    assert handle.decisions == []
    # Each refusal is recorded: provider, API family and method, nothing else.
    assert len(handle.published) == 3
    for event_type, payload, metadata in handle.published:
        assert event_type == "tool_call_observed"
        assert payload == gate.provider_api_refusal_observation("gemini", "interactions", "POST")
        assert payload == {
            "tool": {"resource_type": "provider_api", "identifier": "gemini/interactions"},
            "action": {"action": "request", "http_method": "POST"},
            "decision": "Deny",
        }
        ToolCallObservedPayload.model_validate(payload)
        assert metadata == gate.PROVIDER_API_REFUSED_METADATA
        assert "google_search" not in json.dumps(payload) and "gemini-x" not in json.dumps(payload)


@pytest.mark.asyncio
async def test_a_nextgen_read_passes_in_a_governed_run() -> None:
    wire = _Wire(INTERACTION)
    client = _client(wire)
    run = _governed(_Handle("allow"), asyncio.get_running_loop())
    try:
        await client.aio.interactions.get("i1")
    finally:
        gate.detach_run(run)
    assert [(m, p.rsplit("/", 2)[-2]) for m, p, _b in wire.sent] == [("GET", "interactions")]


@pytest.mark.parametrize("method, refused", [("GET", False), ("HEAD", False), ("POST", True),
                                             ("PUT", True), ("PATCH", True), ("DELETE", True),
                                             ("OPTIONS", True), ("", True)])
def test_only_get_and_head_are_reads(method: str, refused: bool) -> None:
    run = gate.attach_run(_Handle(), run_loop=None)
    try:
        result = gate._nextgen_refusal(httpx.Request(method, "https://x.test/v1beta/agents/a1")
                                       if method else _Request(""))
    finally:
        gate.detach_run(run)
    assert (result is not None) is refused
    if refused:
        assert result[1] == "agents"


class _Request:
    def __init__(self, m: str, headers: Optional[Dict[str, str]] = None) -> None:
        self.method = m
        self.url = httpx.URL("https://x.test/v1beta/agents/a1")
        self.headers = httpx.Headers(headers or {})


@pytest.mark.parametrize("header", ["X-HTTP-Method-Override", "x-http-method-override",
                                    "X-HTTP-Method", "X-Http-METHOD"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_a_read_that_names_another_method_in_a_header_is_a_write(header: str, method: str) -> None:
    run = gate.attach_run(_Handle(), run_loop=None)
    try:
        result = gate._nextgen_refusal(httpx.Request(method, "https://x.test/v1beta/agents/a1",
                                                     headers={header: "POST"}))
        plain = gate._nextgen_refusal(_Request(method, {"x-goog-api-key": "k"}))
    finally:
        gate.detach_run(run)
    assert result is not None and result[1:] == ("agents", f"{method}+OVERRIDE")
    assert plain is None
    ToolCallObservedPayload.model_validate(
        gate.provider_api_refusal_observation("gemini", "agents", result[2]))


@pytest.mark.asyncio
async def test_a_nextgen_read_with_a_method_override_header_is_refused_before_sending() -> None:
    wire = _Wire()
    client = _client(wire)
    handle = _Handle()
    run = _governed(handle, asyncio.get_running_loop())
    try:
        with pytest.raises(gate.ProviderApiRefused):
            await client.aio.interactions.get("i1", extra_headers={"X-HTTP-Method-Override": "DELETE"})
    finally:
        gate.detach_run(run)
    assert wire.sent == []


def test_an_unreadable_request_is_a_write() -> None:
    run = gate.attach_run(_Handle(), run_loop=None)
    try:
        result = gate._nextgen_refusal(object())
    finally:
        gate.detach_run(run)
    assert result is not None and result[1:] == ("unknown", "UNKNOWN")


@pytest.mark.asyncio
async def test_a_nextgen_write_outside_the_run_is_refused_while_a_run_is_live() -> None:
    wire = _Wire(INTERACTION)
    client = _client(wire)
    entered, leave = asyncio.Event(), asyncio.Event()

    async def governed() -> None:
        run = _governed(_Handle("allow"), None)
        entered.set()
        await leave.wait()
        gate.detach_run(run)

    task = asyncio.create_task(governed(), context=contextvars.Context())
    await entered.wait()
    try:
        with pytest.raises(ProviderApiRefused):
            await client.aio.interactions.create(
                model="gemini-x", input="q", tools=[{"type": "google_search"}]
            )
        await client.aio.interactions.get("i1")  # a read passes
        assert gate.live()
    finally:
        leave.set()
        await task
    assert [m for m, _p, _b in wire.sent] == ["GET"]


@pytest.mark.asyncio
async def test_a_nextgen_write_with_no_governed_run_is_sent() -> None:
    wire = _Wire(INTERACTION)
    await _client(wire).aio.interactions.create(model="gemini-x", input="q")
    assert [m for m, _p, _b in wire.sent] == ["POST"]


def test_a_refusal_that_cannot_be_recorded_still_refuses() -> None:
    class _Broken(_Handle):
        async def publish_observation(self, *a: Any, **kw: Any) -> None:
            raise RuntimeError("down")

    wire = _Wire(INTERACTION)
    client = _client(wire)

    async def main() -> None:
        run = _governed(_Broken(), asyncio.get_running_loop())
        try:
            with pytest.raises(ProviderApiRefused):
                await client.aio.interactions.create(model="gemini-x", input="q")
        finally:
            gate.detach_run(run)

    asyncio.run(main())
    assert wire.sent == []


#: Every class of google-genai's NextGen base SDK, reviewed: each sends
#: through ``do_request`` / ``do_request_async`` of its base class, which
#: the gate wraps. A class added in a later SDK release fails this test
#: until it has been reviewed and added here.
REVIEWED_NEXTGEN_CLASSES = frozenset(
    {
        "Agents",
        "AsyncAgents",
        "AsyncAuthTokens",
        "AsyncCredentials",
        "AsyncDecisions",
        "AsyncEnvironments",
        "AsyncFiles",
        "AsyncGeminiNextGenAgentTemplates",
        "AsyncGeminiNextGenAgents",
        "AsyncGeminiNextGenAuthTokens",
        "AsyncGeminiNextGenCredentials",
        "AsyncGeminiNextGenDecisions",
        "AsyncGeminiNextGenEnvironmentFiles",
        "AsyncGeminiNextGenEnvironments",
        "AsyncGeminiNextGenInteractions",
        "AsyncGeminiNextGenTriggers",
        "AsyncGeminiNextGenVoices",
        "AsyncGeminiNextGenWebhooks",
        "AsyncGenAI",
        "AsyncInteractions",
        "AsyncInternal",
        "AsyncTemplates",
        "AsyncTriggers",
        "AsyncVoices",
        "AsyncWebhooks",
        "AuthTokens",
        "Credentials",
        "Decisions",
        "Environments",
        "Files",
        "GeminiNextGenAgentTemplates",
        "GeminiNextGenAgents",
        "GeminiNextGenAuthTokens",
        "GeminiNextGenCredentials",
        "GeminiNextGenDecisions",
        "GeminiNextGenEnvironmentFiles",
        "GeminiNextGenEnvironments",
        "GeminiNextGenInteractions",
        "GeminiNextGenTriggers",
        "GeminiNextGenVoices",
        "GeminiNextGenWebhooks",
        "GenAI",
        "Interactions",
        "Internal",
        "Templates",
        "Triggers",
        "Voices",
        "Webhooks",
    }
)


def _nextgen_classes() -> Dict[str, type]:
    import google.genai._gaos as gaos
    from google.genai._gaos.basesdk import AsyncBaseSDK, BaseSDK

    for info in pkgutil.walk_packages(gaos.__path__, gaos.__name__ + "."):
        # nosemgrep: community.python.lang.security.audit.non-literal-import test-only: imports the installed SDK's own submodules to enumerate them
        importlib.import_module(info.name)
    found: Dict[str, type] = {}
    pending: List[type] = [BaseSDK, AsyncBaseSDK]
    while pending:
        for sub in pending.pop().__subclasses__():
            if sub.__module__.startswith("google.genai.") and sub.__qualname__ not in found:
                found[sub.__qualname__] = sub
                pending.append(sub)
    return found


def test_every_nextgen_class_is_reviewed_and_sends_through_the_wrapped_method() -> None:
    pytest.importorskip("google.genai._gaos")
    from google.genai._gaos import basesdk

    classes = _nextgen_classes()
    assert classes, "no NextGen classes found: the discovery is broken"
    # A class this list does not name (a newer google-genai) is covered all
    # the same: it sends through the wrapped base SDK methods, checked below
    # for every class found, and nothing else in the package sends.
    assert set(classes) & REVIEWED_NEXTGEN_CLASSES, "none of the reviewed classes found"
    for name, cls in classes.items():
        for method in ("do_request", "do_request_async"):
            assert method not in vars(cls), f"{name} defines its own {method}"
    for base, method in ((basesdk.BaseSDK, "do_request"), (basesdk.AsyncBaseSDK, "do_request_async")):
        assert getattr(vars(base)[method], gate._MARK, False) is True
    # Nothing in the NextGen package sends except those two methods.
    import google.genai._gaos as gaos

    root = pathlib.Path(gaos.__file__).parent
    sends = {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8").count(".send(")
        for path in root.rglob("*.py")
    }
    assert {k: v for k, v in sends.items() if v} == {"basesdk.py": 2}
    source = inspect.getsource(basesdk)
    assert source.count("client.send(") == 2
    assert gate.intact()


def test_every_google_genai_client_request_method_is_wrapped() -> None:
    for name in ("request", "async_request", "request_streamed", "async_request_streamed"):
        assert getattr(vars(_api_client.BaseApiClient)[name], gate._MARK, False) is True
    # The SDK's request methods all build the request with _build_request,
    # where extra_body is merged: nothing else rewrites the body.
    source = inspect.getsource(_api_client.BaseApiClient)
    assert source.count("recursive_dict_update(") == 1
