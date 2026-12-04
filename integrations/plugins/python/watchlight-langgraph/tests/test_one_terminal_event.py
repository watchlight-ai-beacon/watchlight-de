"""A run has exactly one terminal event, sent when the run ends.

A nested error (a tool, a model call or an inner chain) does not end the
run: the run may recover from it. Each test runs a governed run through
the plugin (``start_run``, the run's own callback handler, a real
``create_agent`` graph with a scripted model) and checks:

* a tool that raises once, when the agent recovers (the error goes back to
  the model, or the application catches it), leaves one
  ``execution_completed`` and no ``execution_failed``; the OTLP root is
  ``agent.completed`` and the tool keeps its ``completed`` / ``raised``
  record;
* an error that escapes the run leaves exactly one ``execution_failed``;
  the OTLP root is ``agent.failed`` and spans the run;
* a cancel reported through ``on_tool_error`` is not a terminal event;
* a gate deny the application catches leaves a completed run; one that
  escapes leaves one ``execution_failed``;
* a sub-agent with a nested tool error has exactly one terminal event;
* the exception's text appears in no event and no span.
"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from typing import Any, Dict, List

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from watchlight_core_testing import MockApdpClient

from watchlight_langgraph import WatchlightLangGraphPlugin
from watchlight_langgraph.governance import ToolDenied

from .scripted_anthropic import ScriptedChat
from .test_otlp_export import _clean_otlp_env, in_memory_otel  # noqa: F401 - fixtures

agents = pytest.importorskip("langchain.agents")

ROOT_UUID = "11111111-1111-4111-8111-cccccccccccc"
CHILD_UUID = "11111111-1111-4111-8111-dddddddddddd"
CANARY = "wl-canary-3b9e-exception-text"
_TERMINAL = ("execution_completed", "execution_failed")


@tool
def flaky_fetch(q: str) -> str:
    """Fetch a record; this one always fails."""
    threading.Event().wait(0.05)  # a measurable body, so the run has a real length
    raise RuntimeError(f"upstream refused {CANARY}")


@tool
def lookup(q: str) -> str:
    """Look something up."""
    return "found"


@tool
def send_email(to: str) -> str:
    """Send an email."""
    return "sent"


def _call(name: str, call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": {"q": "x"}, "id": call_id}])


def _email(call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": "send_email", "args": {"to": "x"}, "id": call_id}])


def _backend() -> MockApdpClient:
    backend = MockApdpClient(default_decision="Allow")
    backend.known_agents["research-analyst"] = ROOT_UUID
    backend.known_agents["child-agent"] = CHILD_UUID
    backend.decisions[("execute", "send_email")] = "Deny"
    return backend


def _plugin(backend: MockApdpClient) -> WatchlightLangGraphPlugin:
    plugin = WatchlightLangGraphPlugin(apdp_url="https://server.test")
    plugin.apdp = backend  # type: ignore[assignment]
    return plugin


def _recovering_middleware() -> Any:
    """The application's own handling: a tool error goes back to the model
    as an error message, so the run goes on."""
    from langchain.agents.middleware import AgentMiddleware

    class ErrorAsMessage(AgentMiddleware):
        async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
            try:
                return await handler(request)
            except RuntimeError:
                call = request.tool_call
                return ToolMessage(
                    content="failed", tool_call_id=call["id"], name=call["name"], status="error"
                )

    return ErrorAsMessage()


def _terminal(backend: MockApdpClient, execution_id: str) -> List[str]:
    return [
        e["event_type"]
        for e in backend.published_events
        if e.get("event_type") in _TERMINAL and e.get("execution_id") == execution_id
    ]


def _assert_value_free(backend: MockApdpClient, sink: Any = None) -> None:
    assert CANARY not in json.dumps(backend.published_events, default=str)
    if sink is not None:
        spans = [
            {"name": s.name, "attrs": dict(s.attributes or {})}
            for s in sink.spans.get_finished_spans()
        ]
        assert CANARY not in json.dumps(spans, default=str)


def _raised_record(backend: MockApdpClient, execution_id: str) -> Dict[str, Any]:
    (record,) = [
        e
        for e in backend.published_events
        if e.get("event_type") == "tool_call_observed"
        and e.get("execution_id") == execution_id
        and (e.get("metadata") or {}).get("phase") == "completed"
    ]
    return record


def _otlp_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    monkeypatch.setenv("WL_OTLP_ENDPOINT", "http://collector.invalid:4318")


def _root_span(sink: Any, execution_id: str) -> Any:
    spans = [
        s for s in sink.spans.get_finished_spans()
        if (s.attributes or {}).get("wl.execution_id") == execution_id
    ]
    (root,) = [s for s in spans if s.parent is None]
    assert all(s.parent.span_id == root.context.span_id for s in spans if s is not root)
    return root, spans


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["error_to_model", "app_catches"])
async def test_a_tool_error_the_run_recovers_from_completes_the_run(
    recovery: str, monkeypatch: pytest.MonkeyPatch, in_memory_otel: Any  # noqa: F811
) -> None:
    _otlp_env(monkeypatch)
    backend = _backend()
    model = ScriptedChat([_call("flaky_fetch", "c1"), AIMessage(content="done")])
    middleware = [_recovering_middleware()] if recovery == "error_to_model" else []
    agent = agents.create_agent(model, [flaky_fetch], middleware=middleware)

    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True)
        if recovery == "app_catches":
            # The error escapes the graph, through each of its steps; the
            # application catches it and the run goes on.
            with pytest.raises(RuntimeError):
                await agent.ainvoke({"messages": [HumanMessage("fetch")]})
        else:
            await agent.ainvoke({"messages": [HumanMessage("fetch")]})
        execution_id = handle.execution_id

    assert _terminal(backend, execution_id) == ["execution_completed"]
    record = _raised_record(backend, execution_id)
    assert record["payload"]["tool"]["identifier"] == "flaky_fetch"
    assert record["metadata"]["completion"] == "raised"

    root, spans = _root_span(in_memory_otel, execution_id)
    assert root.name == "agent.completed"
    assert not any(s.name == "agent.failed" for s in spans)
    assert any(
        s.name.startswith("tool.")
        and (s.attributes or {}).get("wl.tool.resource", "").endswith("/flaky_fetch")
        for s in spans
    )
    _assert_value_free(backend, in_memory_otel)


@pytest.mark.asyncio
async def test_an_error_that_escapes_the_run_fails_it_once(
    monkeypatch: pytest.MonkeyPatch, in_memory_otel: Any  # noqa: F811
) -> None:
    _otlp_env(monkeypatch)
    backend = _backend()
    model = ScriptedChat([_call("flaky_fetch", "c1"), AIMessage(content="done")])
    agent = agents.create_agent(model, [flaky_fetch])
    ids: List[str] = []

    with pytest.raises(RuntimeError):
        async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
            ids.append(handle.execution_id)
            handle.callback_handler(async_handler=True)
            await agent.ainvoke({"messages": [HumanMessage("fetch")]})
    (execution_id,) = ids

    assert _terminal(backend, execution_id) == ["execution_failed"]
    (failed,) = [
        e for e in backend.published_events if e.get("event_type") == "execution_failed"
    ]
    # The exception's class only.
    assert failed["payload"]["error"] == "run_failed: RuntimeError"
    assert _raised_record(backend, execution_id)["metadata"]["completion"] == "raised"

    root, spans = _root_span(in_memory_otel, execution_id)
    assert root.name == "agent.failed"
    # Not zero-length: it spans the run, which includes the tool's body.
    assert root.end_time - root.start_time >= 50_000_000
    tolerance = 2_000_000  # the run's duration is sent in whole milliseconds
    assert all(root.start_time <= s.start_time + tolerance for s in spans)
    assert all(s.end_time <= root.end_time for s in spans)
    assert sum(s.name in ("agent.completed", "agent.failed") for s in spans) == 1
    _assert_value_free(backend, in_memory_otel)


@pytest.mark.asyncio
async def test_a_cancel_reported_through_on_tool_error_is_not_a_terminal_event() -> None:
    # The locked langchain-core does not report a cancel through
    # on_tool_error; newer ones do. Drive the run's handler the way they do.
    backend = _backend()
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handler = handle.callback_handler(async_handler=True)
        root, call = uuid.uuid4(), uuid.uuid4()
        await handler.on_chain_start({"name": "LangGraph"}, {}, run_id=root, parent_run_id=None)
        await handler.on_tool_start(
            {"name": "lookup"}, "{}", run_id=call, parent_run_id=root, inputs={"q": "x"}
        )
        await handler.on_tool_error(asyncio.CancelledError(), run_id=call, parent_run_id=root)
        await handler.on_chain_end({}, run_id=root, parent_run_id=None)
        execution_id = handle.execution_id

    assert _terminal(backend, execution_id) == ["execution_completed"]
    calls = [
        e for e in backend.published_events
        if e.get("event_type") == "tool_call_observed" and e.get("execution_id") == execution_id
    ]
    assert len(calls) == 1  # the start only: a cancelled call has no end record


@pytest.mark.asyncio
async def test_a_gate_deny_the_application_catches_completes_the_run() -> None:
    backend = _backend()
    model = ScriptedChat([_email("c1"), AIMessage(content="done")])
    agent = agents.create_agent(model, [send_email])

    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True)
        with pytest.raises(ToolDenied):
            await agent.ainvoke({"messages": [HumanMessage("email")]})
        execution_id = handle.execution_id

    assert _terminal(backend, execution_id) == ["execution_completed"]
    _assert_value_free(backend)


@pytest.mark.asyncio
async def test_a_gate_deny_that_escapes_fails_the_run_once() -> None:
    backend = _backend()
    model = ScriptedChat([_email("c1"), AIMessage(content="done")])
    agent = agents.create_agent(model, [send_email])
    ids: List[str] = []

    with pytest.raises(ToolDenied):
        async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
            ids.append(handle.execution_id)
            handle.callback_handler(async_handler=True)
            # A graph that completed first: its end is not the run's end.
            await agents.create_agent(
                ScriptedChat([_call("lookup", "c0"), AIMessage(content="ok")]), [lookup]
            ).ainvoke({"messages": [HumanMessage("look")]})
            await agent.ainvoke({"messages": [HumanMessage("email")]})
    (execution_id,) = ids

    assert _terminal(backend, execution_id) == ["execution_failed"]
    (failed,) = [
        e for e in backend.published_events if e.get("event_type") == "execution_failed"
    ]
    assert failed["payload"]["error"] == "run_failed: ToolDenied"


@pytest.mark.asyncio
@pytest.mark.parametrize("child_ends", ["recovers", "raises"])
async def test_a_sub_agent_with_a_nested_tool_error_has_one_terminal_event(
    child_ends: str,
) -> None:
    backend = _backend()
    middleware = [_recovering_middleware()] if child_ends == "recovers" else []
    sub = agents.create_agent(
        ScriptedChat([_call("flaky_fetch", "c2"), AIMessage(content="child done")]),
        [flaky_fetch],
        middleware=middleware,
    )

    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True)
        child = await handle.spawn_subagent(
            "child-agent",
            child_intent={"category": "research", "objective": "Collect the filings"},
            allowed_tools=["flaky_fetch"],
        )
        try:
            async with child:
                child.callback_handler(async_handler=True)
                await sub.ainvoke({"messages": [HumanMessage("fetch")]})
        except RuntimeError:
            assert child_ends == "raises"
        root_id, child_id = handle.execution_id, child.execution_id

    expected = "execution_completed" if child_ends == "recovers" else "execution_failed"
    assert _terminal(backend, child_id) == [expected]
    assert _terminal(backend, root_id) == ["execution_completed"]
    assert _raised_record(backend, child_id)["metadata"]["completion"] == "raised"
    _assert_value_free(backend)


def _model_failing_once(answers: List[AIMessage]) -> Any:
    """A ``ScriptedChat`` whose provider answers the first request with an
    error that carries the canary, then plays ``answers``."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from .scripted_anthropic import _as_messages_response, langchain_anthropic

    state = {"n": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - http.server API
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            state["n"] += 1
            if state["n"] == 1:
                status = 400
                body = {
                    "type": "error",
                    "error": {"type": "invalid_request_error", "message": f"refused {CANARY}"},
                }
            else:
                status = 200
                body = _as_messages_response(answers[min(state["n"] - 2, len(answers) - 1)])
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return langchain_anthropic.ChatAnthropic(
        model="claude-sonnet-5-5",
        api_key="not-a-key",
        base_url=f"http://127.0.0.1:{server.server_address[1]}",
        max_retries=0,
    )


def _retry_model_once() -> Any:
    """The application's own handling: a model error is retried once."""
    from langchain.agents.middleware import AgentMiddleware

    class RetryOnce(AgentMiddleware):
        async def awrap_model_call(self, request: Any, handler: Any) -> Any:
            try:
                return await handler(request)
            except Exception:  # noqa: BLE001 - the test's recovery
                return await handler(request)

    return RetryOnce()


def _model_records(backend: MockApdpClient, execution_id: str) -> List[Dict[str, Any]]:
    return [
        e for e in backend.published_events
        if e.get("event_type") == "api_request_observed" and e.get("execution_id") == execution_id
    ]


@pytest.mark.asyncio
async def test_a_model_error_the_run_recovers_from_is_recorded_and_completes_the_run(
    monkeypatch: pytest.MonkeyPatch, in_memory_otel: Any  # noqa: F811
) -> None:
    _otlp_env(monkeypatch)
    backend = _backend()
    model = _model_failing_once([AIMessage(content="done")])
    agent = agents.create_agent(model, [lookup], middleware=[_retry_model_once()])

    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True)
        await agent.ainvoke({"messages": [HumanMessage("answer")]})
        execution_id = handle.execution_id

    assert _terminal(backend, execution_id) == ["execution_completed"]
    records = _model_records(backend, execution_id)
    raised = [e for e in records if (e.get("metadata") or {}).get("completion") == "raised"]
    assert len(raised) == 1, records
    (end,) = raised
    # Value-free: the exception's class only.
    # (``AnthropicInvalidRequestError`` with the locked langchain-anthropic).
    error_type = end["metadata"]["error_type"]
    assert error_type.isidentifier() and error_type.endswith("Error"), error_type
    assert end["metadata"]["phase"] == "completed"
    assert isinstance(end["payload"].get("duration_ms"), int)
    # Its start is the ``started`` half; the retry is a model call of its own.
    phases = sorted(str((e.get("metadata") or {}).get("phase")) for e in records)
    assert phases == ["None", "completed", "started"], phases
    root, spans = _root_span(in_memory_otel, execution_id)
    assert root.name == "agent.completed"
    assert sum(s.name in ("agent.completed", "agent.failed") for s in spans) == 1
    _assert_value_free(backend, in_memory_otel)


@pytest.mark.asyncio
async def test_a_cancelled_model_call_keeps_its_start_only() -> None:
    # The handler is driven the way langchain-core reports a cancelled
    # model call through on_llm_error.
    backend = _backend()
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handler = handle.callback_handler(async_handler=True)
        root, call = uuid.uuid4(), uuid.uuid4()
        await handler.on_chain_start({"name": "LangGraph"}, {}, run_id=root, parent_run_id=None)
        await handler.on_chat_model_start(
            {"name": "ChatAnthropic"}, [[HumanMessage("x")]], run_id=call, parent_run_id=root,
            invocation_params={"model": "claude-sonnet-5-5"},
        )
        await handler.on_llm_error(asyncio.CancelledError(), run_id=call, parent_run_id=root)
        await handler.on_chain_end({}, run_id=root, parent_run_id=None)
        execution_id = handle.execution_id

    assert _terminal(backend, execution_id) == ["execution_completed"]
    (start,) = _model_records(backend, execution_id)
    assert "phase" not in (start.get("metadata") or {})
    assert "completion" not in (start.get("metadata") or {})


@pytest.mark.asyncio
async def test_a_terminal_event_for_another_execution_never_suppresses_the_runs_own() -> None:
    # A handler the run made for another execution id sends that
    # execution's end; the run still sends its own when it closes.
    backend = _backend()
    other = "exec_other_" + uuid.uuid4().hex
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handler = handle.callback_handler(
            execution_id=other, async_handler=True, attach=False
        )
        root = uuid.uuid4()
        await handler.on_chain_start({"name": "LangGraph"}, {}, run_id=root, parent_run_id=None)
        await handler.on_chain_end({}, run_id=root, parent_run_id=None)
        await handler.flush()
        execution_id = handle.execution_id

    assert _terminal(backend, other) == ["execution_completed"]
    assert _terminal(backend, execution_id) == ["execution_completed"]
