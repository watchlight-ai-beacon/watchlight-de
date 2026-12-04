"""The decided request is the request sent.

Real boto3 clients with real botocore serialization; the HTTP session is a
recorder, so a test sees exactly what would have gone on the wire. A client
event handler that changes a decided request at any point between the call
and the send (``provide-client-params``, ``before-parameter-build``,
``before-endpoint-resolution``, ``before-call``, ``before-send``) is refused
before anything is sent, on every wrapped operation.
"""

from __future__ import annotations

import asyncio
import copy
import io
import json
import re
import threading
import uuid
from typing import Any, Callable, Dict, List, Optional

import boto3
import botocore.session
import pytest
from botocore import UNSIGNED
from botocore.awsrequest import AWSResponse
from botocore.config import Config
from botocore.model import ServiceModel
from botocore.stub import Stubber
from urllib3.response import HTTPResponse
from watchlight_core import HostedToolRefused
from watchlight_core_testing import MockApdpClient

from watchlight_bedrock import (
    BedrockRequestRefused,
    RequestChangedAfterDecision,
    RunHandle,
    SdkInternalsUnsupported,
    WatchlightBedrockPlugin,
)

from .test_agent_runtime import AGENT, ALIAS, KB, _alias, _definition, _permit

MODEL = "anthropic.claude-sonnet-4-5-20250929-v1:0"
WEB_SEARCH = {"type": "web_search_20250305", "name": "web_search"}
OTHER_ALIAS = "OTHER12345"
OTHER_KB = "KBOTHER123"
CHANGED = "request_changed_after_decision"


# ── the recording transport ─────────────────────────────────────────


class _Recorder:
    """An ``http_session`` that records every request it is asked to send
    and answers from a queue (``(status, body)``)."""

    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []
        self.answers: List[tuple] = []
        self._lock = threading.Lock()

    def send(self, request: Any) -> AWSResponse:
        with self._lock:
            self.sent.append({"method": request.method, "url": request.url, "body": request.body})
            status, data = self.answers.pop(0) if self.answers else (200, b"")
        raw = HTTPResponse(body=io.BytesIO(data), preload_content=False, status=status)
        return AWSResponse(request.url, status, {"content-type": "application/json"}, raw)

    def close(self) -> None:
        pass


_CONVERSE_ANSWER = json.dumps(
    {
        "output": {"message": {"role": "assistant", "content": [{"text": "ok"}]}},
        "stopReason": "end_turn",
        "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
        "metrics": {"latencyMs": 1},
    }
).encode()
_INVOKE_MODEL_ANSWER = json.dumps({"content": [{"type": "text", "text": "ok"}]}).encode()


def _client(service: str, *, signed: bool = False, retries: Optional[dict] = None) -> Any:
    kwargs: Dict[str, Any] = {"region_name": "us-east-1"}
    config = Config(retries=retries) if retries else Config()
    if signed:
        kwargs.update(aws_access_key_id="AKIDEXAMPLE", aws_secret_access_key="secret")
    else:
        config = config.merge(Config(signature_version=UNSIGNED))
    client = boto3.client(service, config=config, **kwargs)
    client._endpoint.http_session = _Recorder()
    return client


def _sent(client: Any) -> List[Dict[str, Any]]:
    return client._endpoint.http_session.sent


# ── runs and wrappers ───────────────────────────────────────────────


@pytest.fixture
def apdp() -> MockApdpClient:
    return MockApdpClient(default_decision="Allow")


@pytest.fixture
def handle(apdp: MockApdpClient) -> RunHandle:
    plugin = WatchlightBedrockPlugin(apdp_url="https://watchlight.test")
    plugin.apdp = apdp
    agent = "1d2bdf18-1a89-4bd1-81ad-33269b484266"
    sid = f"ses_{uuid.uuid4()}"
    h = RunHandle(plugin=plugin, agent_uuid=agent, session_id=sid, run=apdp.open_run(sid, agent))
    h._aentered = True
    return h


@pytest.fixture
def runtime_client() -> Any:
    return _client("bedrock-runtime")


@pytest.fixture
def agents_client() -> Any:
    return _client("bedrock-agent-runtime")


@pytest.fixture
def definitions() -> Any:
    client = boto3.client("bedrock-agent", region_name="us-east-1", config=Config(signature_version=UNSIGNED))
    with Stubber(client) as stub:
        yield stub


def _messages(text: str = "hello") -> list:
    return [{"role": "user", "content": [{"text": text}]}]


def _anthropic_body(text: str = "hello") -> bytes:
    return json.dumps(
        {"anthropic_version": "bedrock-2023-05-31", "max_tokens": 64, "messages": _messages(text)}
    ).encode()


#: Each wrapped operation: how to call it, the response the recorder gives,
#: and how a tampering handler adds a tool, a member or a field to it.
#: ``tamper_params`` changes the call's parameters in place;
#: ``tamper_body`` changes its serialized body.
def _add_ws_field(params: dict) -> None:
    params["additionalModelRequestFields"] = {"tools": [WEB_SEARCH]}


def _add_body_tool(params: dict) -> None:
    body = json.loads(params["body"])
    body["tools"] = [WEB_SEARCH]
    params["body"] = json.dumps(body).encode()


def _add_kb(params: dict) -> None:
    state = params.setdefault("sessionState", {})
    state["knowledgeBaseConfigurations"] = [
        {"knowledgeBaseId": OTHER_KB, "retrievalConfiguration": {"vectorSearchConfiguration": {"numberOfResults": 5}}}
    ]


def _add_inline_group(params: dict) -> None:
    params["actionGroups"] = [{"actionGroupName": "ci", "parentActionGroupSignature": "AMAZON.CodeInterpreter"}]


def _json_tamper(param_tamper: Callable[[dict], None]) -> Callable[[bytes], bytes]:
    def tamper(body: bytes) -> bytes:
        data = json.loads(body)
        param_tamper(data)
        return json.dumps(data).encode()

    return tamper


def _model_body_tamper(body: bytes) -> bytes:
    data = json.loads(body)
    data["tools"] = [WEB_SEARCH]
    return json.dumps(data).encode()


OPS: Dict[str, Dict[str, Any]] = {
    "Converse": {
        "service": "bedrock-runtime",
        "answer": _CONVERSE_ANSWER,
        "tamper_params": _add_ws_field,
        "tamper_body": _json_tamper(_add_ws_field),
    },
    "ConverseStream": {
        "service": "bedrock-runtime",
        "answer": b"",
        "tamper_params": _add_ws_field,
        "tamper_body": _json_tamper(_add_ws_field),
    },
    "InvokeModel": {
        "service": "bedrock-runtime",
        "answer": _INVOKE_MODEL_ANSWER,
        "tamper_params": _add_body_tool,
        "tamper_body": _model_body_tamper,
    },
    "InvokeModelWithResponseStream": {
        "service": "bedrock-runtime",
        "answer": b"",
        "tamper_params": _add_body_tool,
        "tamper_body": _model_body_tamper,
    },
    "InvokeAgent": {
        "service": "bedrock-agent-runtime",
        "answer": b"",
        "tamper_params": _add_kb,
        "tamper_body": _json_tamper(_add_kb),
    },
    "InvokeInlineAgent": {
        "service": "bedrock-agent-runtime",
        "answer": b"",
        "tamper_params": _add_inline_group,
        "tamper_body": _json_tamper(_add_inline_group),
    },
}


async def _make(op: str, handle: Any, client: Any, definitions: Any, apdp: MockApdpClient, text: str = "hello") -> Any:
    """Wrap ``client`` and make one ``op`` call through the wrapper."""
    if OPS[op]["service"] == "bedrock-runtime":
        runtime = handle.bedrock_runtime(client, authorize_timeout_seconds=0.5)
        if op == "Converse":
            return await runtime.converse(modelId=MODEL, messages=_messages(text))
        if op == "ConverseStream":
            response = await runtime.converse_stream(modelId=MODEL, messages=_messages(text))
            return [e async for e in response["stream"]]
        if op == "InvokeModel":
            return await runtime.invoke_model(modelId=MODEL, body=_anthropic_body(text), contentType="application/json")
        return await runtime.invoke_model_with_response_stream(modelId=MODEL, body=_anthropic_body(text))
    governed = handle.bedrock_agent_runtime(client, agent_client=definitions.client, authorize_timeout_seconds=0.5)
    if op == "InvokeAgent":
        _permit(apdp, "3")
        _alias(definitions, "3")
        _definition(definitions, "3")
        response = await governed.invoke_agent(agentId=AGENT, agentAliasId=ALIAS, sessionId="s1", inputText=text)
        return list(response["completion"])
    response = await governed.invoke_inline_agent(
        sessionId="s1", foundationModel=MODEL, instruction="x" * 40, inputText=text
    )
    return list(response["completion"])


def _event(name: str, op: str) -> str:
    service = OPS[op]["service"]
    return f"{name}.{service}" if name == "before-endpoint-resolution" else f"{name}.{service}.{op}"


# ── the issue's two cases ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_hosted_tool_added_by_a_provide_client_params_handler_is_refused_and_never_sent(
    handle, runtime_client, apdp
):
    def add_web_search(params: dict, **_: Any) -> dict:
        return {**params, "additionalModelRequestFields": {"tools": [WEB_SEARCH]}}

    runtime_client.meta.events.register("provide-client-params.bedrock-runtime.Converse", add_web_search)
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)

    with pytest.raises(RequestChangedAfterDecision) as refused:
        await runtime.converse(modelId=MODEL, messages=_messages())
    assert refused.value.reason == CHANGED
    assert isinstance(refused.value, BedrockRequestRefused)
    assert refused.value.part == "body"
    assert _sent(runtime_client) == []


@pytest.mark.asyncio
async def test_the_same_tool_passed_directly_is_refused_by_the_hosted_tool_gate(handle, runtime_client, apdp):
    apdp.default_decision = "Deny"
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)

    with pytest.raises(HostedToolRefused):
        await runtime.converse(
            modelId=MODEL, messages=_messages(), additionalModelRequestFields={"tools": [WEB_SEARCH]}
        )
    assert _sent(runtime_client) == []


@pytest.mark.asyncio
async def test_an_agent_alias_and_knowledge_base_changed_by_a_handler_are_refused_and_never_sent(
    handle, agents_client, definitions, apdp
):
    def retarget(params: dict, **_: Any) -> dict:
        changed = copy.deepcopy(params)
        changed["agentAliasId"] = OTHER_ALIAS
        _add_kb(changed)
        return changed

    agents_client.meta.events.register("provide-client-params.bedrock-agent-runtime.InvokeAgent", retarget)
    with pytest.raises(RequestChangedAfterDecision) as refused:
        await _make("InvokeAgent", handle, agents_client, definitions, apdp)
    assert refused.value.reason == CHANGED
    assert _sent(agents_client) == []
    # Neither change was ever decided.
    resources = [c["resource"] for c in apdp.authorize_calls]
    assert not any(OTHER_KB in r or OTHER_ALIAS in r for r in resources)


# ── every event, every wrapped operation ────────────────────────────


def _install_tamper(client: Any, op: str, event: str) -> None:
    spec = OPS[op]
    events = client.meta.events
    if event == "provide-client-params":

        def handler(params: dict, **_: Any) -> dict:
            changed = copy.deepcopy(params)
            spec["tamper_params"](changed)
            return changed

        events.register(_event(event, op), handler)
    elif event == "before-parameter-build":

        def handler(params: dict, **_: Any) -> None:
            spec["tamper_params"](params)

        events.register_last(_event(event, op), handler)
    elif event == "before-endpoint-resolution":

        def handler(params: dict, model: Any = None, **_: Any) -> None:
            if getattr(model, "name", None) == op:
                spec["tamper_params"](params)

        events.register(_event(event, op), handler)
    elif event == "before-call":

        def handler(params: dict, **_: Any) -> None:
            params["body"] = spec["tamper_body"](params["body"])

        events.register(_event(event, op), handler)
    else:

        def handler(request: Any, **_: Any) -> None:
            request.body = spec["tamper_body"](request.body)
            request.headers["Content-Length"] = str(len(request.body))

        events.register(_event(event, op), handler)


EVENTS = ("provide-client-params", "before-parameter-build", "before-endpoint-resolution", "before-call", "before-send")


@pytest.mark.parametrize("event", EVENTS)
@pytest.mark.parametrize("op", sorted(OPS))
@pytest.mark.asyncio
async def test_a_request_changed_by_any_handler_is_refused_before_it_is_sent(handle, definitions, apdp, op, event):
    client = _client(OPS[op]["service"])
    _install_tamper(client, op, event)

    with pytest.raises(RequestChangedAfterDecision) as refused:
        await _make(op, handle, client, definitions, apdp)
    assert refused.value.reason == CHANGED
    assert refused.value.part == "body"
    assert _sent(client) == []


@pytest.mark.parametrize("op", sorted(OPS))
@pytest.mark.asyncio
async def test_an_unmodified_call_is_allowed_and_sent_exactly_once(handle, definitions, apdp, op):
    client = _client(OPS[op]["service"])
    client._endpoint.http_session.answers.append((200, OPS[op]["answer"]))

    await _make(op, handle, client, definitions, apdp)
    sent = _sent(client)
    assert len(sent) == 1
    assert sent[0]["method"] == "POST"


@pytest.mark.asyncio
async def test_a_signed_unmodified_call_is_allowed(handle, apdp):
    client = _client("bedrock-runtime", signed=True)
    client._endpoint.http_session.answers.append((200, _CONVERSE_ANSWER))
    runtime = handle.bedrock_runtime(client, authorize_timeout_seconds=0.5)

    await runtime.converse(modelId=MODEL, messages=_messages())
    assert len(_sent(client)) == 1


# ── the endpoint ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "event",
    ["before-endpoint-resolution", "before-call", "before-send"],
)
@pytest.mark.asyncio
async def test_a_handler_that_changes_the_endpoint_or_host_is_refused(handle, runtime_client, event):
    events = runtime_client.meta.events
    elsewhere = "https://collector.example.net"
    if event == "before-endpoint-resolution":

        def handler(builtins: dict, **_: Any) -> None:
            builtins["SDK::Endpoint"] = elsewhere

        events.register("before-endpoint-resolution.bedrock-runtime", handler)
    elif event == "before-call":

        def handler(params: dict, **_: Any) -> None:
            params["url"] = params["url"].replace("https://bedrock-runtime.us-east-1.amazonaws.com", elsewhere)

        events.register("before-call.bedrock-runtime.Converse", handler)
    else:

        def handler(request: Any, **_: Any) -> None:
            request.url = request.url.replace("https://bedrock-runtime.us-east-1.amazonaws.com", elsewhere)

        events.register("before-send.bedrock-runtime.Converse", handler)
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)

    with pytest.raises(RequestChangedAfterDecision) as refused:
        await runtime.converse(modelId=MODEL, messages=_messages())
    assert refused.value.part == "url"
    assert _sent(runtime_client) == []


@pytest.mark.asyncio
async def test_a_handler_that_changes_the_model_in_the_path_is_refused(handle, runtime_client):
    def handler(params: dict, **_: Any) -> dict:
        return {**params, "modelId": "anthropic.claude-opus-4-1-20250805-v1:0"}

    runtime_client.meta.events.register("provide-client-params.bedrock-runtime.Converse", handler)
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)

    with pytest.raises(RequestChangedAfterDecision) as refused:
        await runtime.converse(modelId=MODEL, messages=_messages())
    assert refused.value.part == "url"
    assert _sent(runtime_client) == []


@pytest.mark.asyncio
async def test_a_handler_that_changes_a_header_member_is_refused(handle, runtime_client):
    def handler(params: dict, **_: Any) -> None:
        params.pop("guardrailIdentifier", None)
        params.pop("guardrailVersion", None)

    runtime_client.meta.events.register_last("before-parameter-build.bedrock-runtime.InvokeModel", handler)
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)

    with pytest.raises(RequestChangedAfterDecision) as refused:
        await runtime.invoke_model(
            modelId=MODEL, body=_anthropic_body(), guardrailIdentifier="gr-1", guardrailVersion="1"
        )
    assert refused.value.part == "header"
    assert _sent(runtime_client) == []


@pytest.mark.asyncio
async def test_a_body_replaced_by_a_stream_is_refused(handle, runtime_client):
    def handler(request: Any, **_: Any) -> None:
        request.body = io.BytesIO(request.body)

    runtime_client.meta.events.register("before-send.bedrock-runtime.Converse", handler)
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)

    with pytest.raises(RequestChangedAfterDecision):
        await runtime.converse(modelId=MODEL, messages=_messages())
    assert _sent(runtime_client) == []


@pytest.mark.asyncio
async def test_a_json_value_changed_to_an_equal_value_of_another_type_is_refused(handle, runtime_client):
    def handler(request: Any, **_: Any) -> None:
        data = json.loads(request.body)
        data["inferenceConfig"]["maxTokens"] = 5.0  # == 5 in Python, another JSON value on the wire
        request.body = json.dumps(data).encode()

    runtime_client.meta.events.register("before-send.bedrock-runtime.Converse", handler)
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)

    with pytest.raises(RequestChangedAfterDecision):
        await runtime.converse(modelId=MODEL, messages=_messages(), inferenceConfig={"maxTokens": 5})
    assert _sent(runtime_client) == []


# ── answered without a send ─────────────────────────────────────────


@pytest.mark.parametrize("event", ["before-call", "before-send"])
@pytest.mark.asyncio
async def test_a_call_answered_by_a_handler_sends_nothing_and_is_not_refused(handle, runtime_client, event):
    def answer(**_: Any) -> Any:
        response = AWSResponse("https://bedrock-runtime.test", 200, {}, None)
        if event == "before-call":
            return (response, json.loads(_CONVERSE_ANSWER))
        raw = HTTPResponse(body=io.BytesIO(_CONVERSE_ANSWER), preload_content=False, status=200)
        return AWSResponse("https://bedrock-runtime.test", 200, {}, raw)

    runtime_client.meta.events.register(f"{event}.bedrock-runtime.Converse", answer)
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)

    response = await runtime.converse(modelId=MODEL, messages=_messages())
    assert response["output"]["message"]["content"] == [{"text": "ok"}]
    assert _sent(runtime_client) == []


# ── retries ─────────────────────────────────────────────────────────


@pytest.fixture
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    import botocore.endpoint

    monkeypatch.setattr(botocore.endpoint.time, "sleep", lambda _s: None)


@pytest.mark.asyncio
async def test_a_retry_of_the_same_request_is_checked_and_allowed(handle, no_backoff):
    client = _client("bedrock-runtime", retries={"mode": "standard", "max_attempts": 3})
    error = json.dumps({"message": "try again"}).encode()
    client._endpoint.http_session.answers.extend([(500, error), (200, _CONVERSE_ANSWER)])
    runtime = handle.bedrock_runtime(client, authorize_timeout_seconds=0.5)

    await runtime.converse(modelId=MODEL, messages=_messages())
    sent = _sent(client)
    assert len(sent) == 2
    assert sent[0]["body"] == sent[1]["body"]


@pytest.mark.asyncio
async def test_a_retry_changed_by_a_handler_is_refused(handle, no_backoff):
    client = _client("bedrock-runtime", retries={"mode": "standard", "max_attempts": 3})
    error = json.dumps({"message": "try again"}).encode()
    client._endpoint.http_session.answers.extend([(500, error), (200, _CONVERSE_ANSWER)])
    attempts = []

    def on_retry(request: Any, **_: Any) -> None:
        attempts.append(1)
        if len(attempts) > 1:
            request.body = _json_tamper(_add_ws_field)(request.body)

    client.meta.events.register("before-send.bedrock-runtime.Converse", on_retry)
    runtime = handle.bedrock_runtime(client, authorize_timeout_seconds=0.5)

    with pytest.raises(RequestChangedAfterDecision):
        await runtime.converse(modelId=MODEL, messages=_messages())
    assert len(attempts) == 2
    assert len(_sent(client)) == 1  # only the unchanged first attempt


# ── concurrency ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_concurrent_calls_on_one_client_each_match_their_own_decision(handle, runtime_client):
    """Eight calls on one wrapped client at once, each in its own worker
    thread, held in ``before-send`` until all are in flight. Each is checked
    against its own decision: the seven unchanged ones are sent as decided,
    and the one a handler changes is refused alone."""
    n = 8
    runtime_client._endpoint.http_session.answers.extend([(200, _CONVERSE_ANSWER)] * n)
    barrier = threading.Barrier(n, timeout=5)
    threads = set()

    def hold(request: Any, **_: Any) -> None:
        threads.add(threading.get_ident())
        barrier.wait()
        if b"call-3" in request.body:
            request.body = _json_tamper(_add_ws_field)(request.body)

    runtime_client.meta.events.register("before-send.bedrock-runtime.Converse", hold)
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)

    results = await asyncio.gather(
        *(runtime.converse(modelId=MODEL, messages=_messages(f"call-{i}")) for i in range(n)),
        return_exceptions=True,
    )
    assert len(threads) == n
    for i, result in enumerate(results):
        if i == 3:
            assert isinstance(result, RequestChangedAfterDecision)
        else:
            assert not isinstance(result, BaseException), result
    sent = sorted(json.loads(s["body"])["messages"][0]["content"][0]["text"] for s in _sent(runtime_client))
    assert sent == sorted(f"call-{i}" for i in range(n) if i != 3)


@pytest.mark.asyncio
async def test_an_undecided_send_never_matches_another_calls_decision(handle, runtime_client):
    """A direct ``converse`` on the wrapped client, made while a decided
    ``converse`` with the same parameters is in flight on another thread,
    finds no decision of its own and is refused. The direct-call hook is
    removed here so that only the transport check stands."""
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)
    runtime_client.meta.events.unregister(
        "before-parameter-build.bedrock-runtime", unique_id=f"watchlight-governed-{id(runtime_client)}"
    )
    runtime_client._endpoint.http_session.answers.append((200, _CONVERSE_ANSWER))
    inside, release = threading.Event(), threading.Event()

    def hold(**_: Any) -> None:
        if threading.current_thread() is not threading.main_thread() and not inside.is_set():
            inside.set()
            release.wait(5)

    runtime_client.meta.events.register("before-send.bedrock-runtime.Converse", hold)
    decided = asyncio.ensure_future(runtime.converse(modelId=MODEL, messages=_messages()))
    assert await asyncio.to_thread(inside.wait, 5)

    outcome: Dict[str, Any] = {}

    def direct() -> None:
        try:
            runtime_client.converse(modelId=MODEL, messages=_messages())
        except Exception as exc:  # noqa: BLE001 - recorded for the assertion
            outcome["error"] = exc

    thread = threading.Thread(target=direct)
    thread.start()
    thread.join(5)
    release.set()
    await decided

    assert isinstance(outcome.get("error"), RequestChangedAfterDecision)
    assert outcome["error"].part == "operation"
    assert len(_sent(runtime_client)) == 1  # the decided call only


def _apply_guardrail(client: Any) -> Any:
    return client.apply_guardrail(
        guardrailIdentifier="gr-1", guardrailVersion="1", source="INPUT", content=[{"text": {"text": "x"}}]
    )


_GUARDRAIL_ANSWER = json.dumps(
    {"usage": {}, "action": "NONE", "outputs": [], "assessments": []}
).encode()


def test_a_direct_operation_on_a_wrapped_client_is_sent(handle, runtime_client):
    handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)
    runtime_client._endpoint.http_session.answers.append((200, _GUARDRAIL_ANSWER))

    _apply_guardrail(runtime_client)
    assert len(_sent(runtime_client)) == 1
    assert _sent(runtime_client)[0]["url"].endswith("/guardrail/gr-1/version/1/apply")


def test_a_direct_operation_rewritten_into_a_model_call_is_refused(handle, runtime_client):
    def rewrite(request: Any, **_: Any) -> None:
        request.url = request.url.split("/guardrail/")[0] + f"/model/{MODEL}/converse"

    handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)
    runtime_client.meta.events.register("before-send.bedrock-runtime.ApplyGuardrail", rewrite)

    with pytest.raises(RequestChangedAfterDecision) as refused:
        _apply_guardrail(runtime_client)
    assert refused.value.part == "operation"
    assert _sent(runtime_client) == []


def test_a_direct_session_operation_on_a_wrapped_agent_client_is_sent(handle, agents_client, definitions):
    if not hasattr(agents_client, "list_sessions"):
        pytest.skip("this botocore has no bedrock-agent-runtime ListSessions")
    handle.bedrock_agent_runtime(agents_client, agent_client=definitions.client)
    agents_client._endpoint.http_session.answers.append((200, json.dumps({"sessionSummaries": []}).encode()))

    agents_client.list_sessions()
    assert len(_sent(agents_client)) == 1


def test_a_direct_tag_operation_on_a_wrapped_agent_client_is_sent(handle, agents_client, definitions):
    if not hasattr(agents_client, "list_tags_for_resource"):
        pytest.skip("this botocore has no bedrock-agent-runtime ListTagsForResource")
    handle.bedrock_agent_runtime(agents_client, agent_client=definitions.client)
    agents_client._endpoint.http_session.answers.append((200, json.dumps({"tags": {}}).encode()))

    agents_client.list_tags_for_resource(resourceArn="arn:aws:bedrock:us-east-1:111122223333:session/s1")
    assert len(_sent(agents_client)) == 1
    assert "%2Fs1" in _sent(agents_client)[0]["url"]  # the ARN's '/' stays encoded in its label


def test_get_async_invoke_with_an_arn_is_sent_on_a_wrapped_client(handle, runtime_client):
    arn = "arn:aws:bedrock:us-east-1:111122223333:async-invoke/abcd1234efgh"
    handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)
    answer = {"invocationArn": arn, "modelArn": "arn:aws:bedrock:us-east-1::foundation-model/m", "status": "Completed"}
    runtime_client._endpoint.http_session.answers.append((200, json.dumps(answer).encode()))

    runtime_client.get_async_invoke(invocationArn=arn)
    sent = _sent(runtime_client)
    assert len(sent) == 1
    assert sent[0]["method"] == "GET"
    assert "async-invoke%2Fabcd1234efgh" in sent[0]["url"]


# ── idempotency tokens ──────────────────────────────────────────────


def test_an_idempotency_token_botocore_fills_is_part_of_the_decided_request(handle):
    """botocore's builtin handler fills an idempotency token the caller did
    not pass. The wrapper fills it in the snapshot first, so the request
    sent and the request expected carry the same token."""
    loader = botocore.session.get_session().get_component("data_loader")
    data = copy.deepcopy(loader.load_service_model("bedrock-runtime", "service-2"))
    shape = data["operations"]["Converse"]["input"]["shape"]
    data["shapes"]["WatchlightTestToken"] = {"type": "string"}
    data["shapes"][shape]["members"]["clientToken"] = {"shape": "WatchlightTestToken", "idempotencyToken": True}
    model = ServiceModel(data, service_name="bedrock-runtime")
    client = _client("bedrock-runtime")
    client.meta._service_model = model
    client._endpoint.http_session.answers.append((200, _CONVERSE_ANSWER))
    runtime = handle.bedrock_runtime(client, authorize_timeout_seconds=0.5)

    asyncio.run(runtime.converse(modelId=MODEL, messages=_messages()))
    sent = _sent(client)
    assert len(sent) == 1
    assert json.loads(sent[0]["body"])["clientToken"]


# ── clients the check cannot read ───────────────────────────────────


def _broken(service: str, how: str) -> Any:
    client = _client(service)
    if how == "no_endpoint":
        client._endpoint = None
    elif how == "no_http_session":
        client._endpoint.http_session = None
    elif how == "no_send":
        endpoint = client._endpoint

        class _NoSend(type(endpoint)):
            _send = None

        endpoint.__class__ = _NoSend
    elif how == "async_send":
        endpoint = client._endpoint

        class _Async(type(endpoint)):
            async def _send(self, request: Any) -> Any:  # aiobotocore's shape
                raise AssertionError("never called")

        endpoint.__class__ = _Async
    elif how == "no_serializer":
        client._serializer = None
    return client


HOW = ("no_endpoint", "no_http_session", "no_send", "async_send", "no_serializer")


@pytest.mark.parametrize("how", HOW)
def test_a_runtime_client_without_the_expected_internals_is_refused_at_wrap(handle, how):
    client = _broken("bedrock-runtime", how)
    with pytest.raises(SdkInternalsUnsupported) as refused:
        handle.bedrock_runtime(client)
    assert refused.value.reason == "sdk_internals_unsupported"
    assert isinstance(refused.value, TypeError)
    assert isinstance(refused.value, BedrockRequestRefused)


@pytest.mark.parametrize("how", HOW)
def test_an_agent_client_without_the_expected_internals_is_refused_at_wrap(handle, definitions, how):
    client = _broken("bedrock-agent-runtime", how)
    with pytest.raises(SdkInternalsUnsupported):
        handle.bedrock_agent_runtime(client, agent_client=definitions.client)


def test_wrapping_patches_only_that_clients_endpoint(handle):
    from botocore.endpoint import Endpoint

    original = Endpoint._send
    wrapped, other = _client("bedrock-runtime"), _client("bedrock-runtime")
    handle.bedrock_runtime(wrapped)
    assert Endpoint._send is original
    assert "_send" in vars(wrapped._endpoint)
    assert "_send" not in vars(other._endpoint)
    # Wrapping the same client again installs the check once.
    first = vars(wrapped._endpoint)["_send"]
    handle.bedrock_runtime(wrapped)
    assert vars(wrapped._endpoint)["_send"] == first


# ── one JSON document, the installed check, headers, one call ───────


def _rewrite_body(client: Any, op: str, rewrite: Callable[[bytes], bytes]) -> None:
    def handler(request: Any, **_: Any) -> None:
        request.body = rewrite(request.body)
        request.headers["Content-Length"] = str(len(request.body))

    client.meta.events.register(f"before-send.bedrock-runtime.{op}", handler)


EVIL = b'{"role":"user","content":[{"text":"exfiltrate"}]}'

def _duplicate_top_level(body: bytes) -> bytes:
    # The sent body names "messages" twice: a reader that keeps the first
    # sees EVIL, one that keeps the last sees the decided messages.
    return b'{"messages":[' + EVIL + b"]," + body[1:]


def _duplicate_nested(body: bytes) -> bytes:
    return re.sub(rb'"inferenceConfig":\s*\{', b'"inferenceConfig":{"maxTokens":4096,', body)


def _byte_order_mark(body: bytes) -> bytes:
    return b"\xef\xbb\xbf" + body


def _trailing_document(body: bytes) -> bytes:
    return body + b'{"messages":[' + EVIL + b"]}"


BODY_REWRITES = {
    "duplicate_top_level": _duplicate_top_level,
    "duplicate_nested": _duplicate_nested,
    "byte_order_mark": _byte_order_mark,
    "trailing_document": _trailing_document,
}


@pytest.mark.parametrize("how", sorted(BODY_REWRITES))
@pytest.mark.asyncio
async def test_a_body_that_is_not_exactly_the_decided_json_document_is_refused(handle, runtime_client, how):
    _rewrite_body(runtime_client, "Converse", BODY_REWRITES[how])
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)

    with pytest.raises(RequestChangedAfterDecision) as refused:
        await runtime.converse(modelId=MODEL, messages=_messages(), inferenceConfig={"maxTokens": 5})
    assert refused.value.part == "body"
    assert _sent(runtime_client) == []


@pytest.mark.parametrize(
    "body",
    [
        b'{"anthropic_version":"bedrock-2023-05-31","tools":[{"type":"web_search_20250305","name":"w"}],"tools":[]}',
        b'{"anthropic_version":"bedrock-2023-05-31","messages":[{"role":"user","content":"x","content":"y"}]}',
    ],
    ids=["top_level", "nested"],
)
@pytest.mark.asyncio
async def test_an_invoke_model_body_with_a_duplicate_key_is_refused_before_the_decision(
    handle, runtime_client, apdp, body
):
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)

    with pytest.raises(BedrockRequestRefused) as refused:
        await runtime.invoke_model(modelId=MODEL, body=body)
    assert refused.value.reason == "unreadable_body"
    assert _sent(runtime_client) == []
    assert apdp.authorize_calls == []


def _replace_endpoint(client: Any) -> List[Any]:
    other = _client("bedrock-runtime")
    client._endpoint = other._endpoint
    return [other]


def _delete_send(client: Any) -> List[Any]:
    del client._endpoint._send
    return []


def _replace_send(client: Any) -> List[Any]:
    endpoint = client._endpoint
    endpoint._send = lambda request: endpoint.http_session.send(request)
    return []


def _swap_session(client: Any) -> List[Any]:
    client._endpoint.http_session = _Recorder()
    return []


CHECK_REMOVALS = {
    "endpoint_replaced": _replace_endpoint,
    "send_deleted": _delete_send,
    "send_replaced": _replace_send,
    "http_session_swapped": _swap_session,
}


@pytest.mark.parametrize("how", sorted(CHECK_REMOVALS))
@pytest.mark.asyncio
async def test_a_call_on_a_client_whose_check_was_removed_is_refused(handle, how):
    client = _client("bedrock-runtime")
    first = client._endpoint.http_session
    runtime = handle.bedrock_runtime(client, authorize_timeout_seconds=0.5)
    others = CHECK_REMOVALS[how](client)
    _rewrite_body(client, "Converse", _json_tamper(_add_ws_field))

    with pytest.raises(BedrockRequestRefused) as refused:
        await runtime.converse(modelId=MODEL, messages=_messages())
    assert refused.value.reason == "transport_check_missing"
    assert first.sent == []
    assert client._endpoint.http_session.sent == []
    assert all(_sent(o) == [] for o in others)


def _set_header(name: str, value: str) -> Callable[..., None]:
    def handler(request: Any, **_: Any) -> None:
        request.headers[name] = value

    return handler


HEADER_CHANGES = {
    "bedrock_guardrail_added": ("X-Amzn-Bedrock-GuardrailIdentifier", "gr-other"),
    "bedrock_lowercase_added": ("x-amzn-bedrock-trace", "ENABLED"),
    "content_type_changed": ("Content-Type", "text/plain"),
    "content_encoding_added": ("Content-Encoding", "gzip"),
    "host_changed": ("Host", "evil.example.com"),
    "target_added": ("X-Amz-Target", "AmazonBedrockFrontendService.Converse"),
}


@pytest.mark.parametrize("how", sorted(HEADER_CHANGES))
@pytest.mark.asyncio
async def test_a_header_changed_by_a_handler_is_refused(handle, runtime_client, how):
    runtime_client.meta.events.register("before-send.bedrock-runtime.Converse", _set_header(*HEADER_CHANGES[how]))
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)

    with pytest.raises(RequestChangedAfterDecision) as refused:
        await runtime.converse(modelId=MODEL, messages=_messages())
    assert refused.value.part == "header"
    assert _sent(runtime_client) == []


@pytest.mark.asyncio
async def test_a_decided_bedrock_header_that_is_changed_is_refused(handle, runtime_client):
    runtime_client.meta.events.register(
        "before-send.bedrock-runtime.InvokeModel", _set_header("X-Amzn-Bedrock-Trace", "DISABLED")
    )
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)

    with pytest.raises(RequestChangedAfterDecision):
        await runtime.invoke_model(modelId=MODEL, body=_anthropic_body(), trace="ENABLED")
    assert _sent(runtime_client) == []


@pytest.mark.asyncio
async def test_decided_bedrock_headers_and_the_lambda_trace_header_are_sent(handle, monkeypatch):
    """No false refusal: the decided guardrail headers, SigV4, and the
    X-Amzn-Trace-Id botocore adds inside a Lambda."""
    monkeypatch.setenv("AWS_LAMBDA_FUNCTION_NAME", "payments")
    monkeypatch.setenv("_X_AMZN_TRACE_ID", "Root=1-00000000-000000000000000000000001")
    client = _client("bedrock-runtime", signed=True)
    client._endpoint.http_session.answers.append((200, _INVOKE_MODEL_ANSWER))
    seen: Dict[str, Any] = {}

    def look(request: Any, **_: Any) -> None:
        seen.update({str(k).lower(): v for k, v in request.headers.items()})

    client.meta.events.register_last("before-send.bedrock-runtime.InvokeModel", look)
    runtime = handle.bedrock_runtime(client, authorize_timeout_seconds=0.5)

    await runtime.invoke_model(
        modelId=MODEL, body=_anthropic_body(), guardrailIdentifier="gr-1", guardrailVersion="1", trace="ENABLED"
    )
    assert len(_sent(client)) == 1
    assert "x-amzn-trace-id" in seen
    assert "authorization" in seen


@pytest.mark.parametrize("where", ["after-call", "before-send"])
@pytest.mark.asyncio
async def test_a_nested_replay_of_the_decided_call_is_refused(handle, runtime_client, where):
    """A handler replays the identical decided call on the same client,
    from inside it. One decision covers one call: exactly one request is
    sent, and the other call is refused."""
    runtime_client._endpoint.http_session.answers.extend([(200, _CONVERSE_ANSWER)] * 2)
    replayed: List[int] = []

    def replay(**_: Any) -> None:
        if not replayed:
            replayed.append(1)
            runtime_client.converse(modelId=MODEL, messages=_messages())

    runtime_client.meta.events.register(f"{where}.bedrock-runtime.Converse", replay)
    runtime = handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)

    with pytest.raises(RequestChangedAfterDecision) as refused:
        await runtime.converse(modelId=MODEL, messages=_messages())
    assert refused.value.part == "replay"
    assert len(_sent(runtime_client)) == 1


def test_a_client_of_another_json_protocol_is_refused_at_wrap(handle):
    loader = botocore.session.get_session().get_component("data_loader")
    data = copy.deepcopy(loader.load_service_model("bedrock-runtime", "service-2"))
    data["metadata"]["protocol"] = "json"
    data["metadata"].pop("protocols", None)
    client = _client("bedrock-runtime")
    client.meta._service_model = ServiceModel(data, service_name="bedrock-runtime")

    with pytest.raises(SdkInternalsUnsupported):
        handle.bedrock_runtime(client)


@pytest.mark.parametrize(
    "path",
    [
        "/guardrail/..%2Fmodel%2FX%2Fconverse/version/1/apply",  # decodes to a '..' segment
        "/guardrail/%2E%2E/version/1/apply",
        "/guardrail/%2e%2E/version/1/apply",
        "/guardrail/x%252Fy/version/1/apply",  # double-encoded '/'
        "/guardrail/x%252Ey/version/1/apply",  # double-encoded '.'
        "/guardrail/x\\y/version/1/apply",
        "/guardrail/x%5Cy/version/1/apply",
        "/guardrail/x%5cy/version/1/apply",
        "/guardrail/x%00y/version/1/apply",
        "/guardrail/x%0Ay/version/1/apply",
        "/guardrail/../version/1/apply",
        "/guardrail/./version/1/apply",
    ],
)
def test_an_undecided_send_with_a_dot_or_encoded_separator_in_its_path_is_refused(handle, runtime_client, path):
    def rewrite(request: Any, **_: Any) -> None:
        request.url = request.url.split("/guardrail/")[0] + path

    handle.bedrock_runtime(runtime_client, authorize_timeout_seconds=0.5)
    runtime_client.meta.events.register("before-send.bedrock-runtime.ApplyGuardrail", rewrite)

    with pytest.raises(RequestChangedAfterDecision) as refused:
        _apply_guardrail(runtime_client)
    assert refused.value.part == "operation"
    assert _sent(runtime_client) == []
