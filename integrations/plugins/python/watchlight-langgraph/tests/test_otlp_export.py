"""OpenTelemetry export from a governed LangGraph run.

* ``otlp_exporter=`` is stored as ``plugin.otlp_exporter``, the attribute
  core's run handle reads; anything but an exporter or ``None`` is refused.
* With only ``WL_OTLP_PROFILE`` and ``WL_OTLP_ENDPOINT`` set, every event
  the run publishes is exported: the run's lifecycle, its callback
  handler's events (each model call, each tool call, a plan) and a
  sub-agent's lifecycle, which the plugin publishes on its own path.
  Nothing is exported twice.
* The same with an explicit exporter, and with a real OTLP/HTTP receiver.
* No prompt, tool argument, objective or plan rationale reaches the
  receiver.
* End to end, a governed ReAct run (an allowed tool, a denied tool and a
  sub-agent) is one trace per run rooted at ``agent.completed``, with the
  allowed call's real duration, the denied call once as Deny, each call
  counted once and the sub-agent's trace linked to the run's root.

The "real receiver" test runs a local OTLP/HTTP server (Python's
``ThreadingHTTPServer`` decoding the protobuf ``ExportTraceServiceRequest``)
that the OpenTelemetry SDK's own OTLP/HTTP exporter sends to; the other
tests route the SDK's exporters to its in-memory ones.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from watchlight_core import OtlpConfig, OtlpProfile, WatchlightOtlpExporter
from watchlight_core_testing import MockApdpClient

from watchlight_langgraph import WatchlightLangGraphPlugin
from watchlight_langgraph.governance import ToolDenied

from .scripted_anthropic import ScriptedChat

agents = pytest.importorskip("langchain.agents")

ROOT_UUID = "11111111-1111-4111-8111-aaaaaaaaaaaa"
CHILD_UUID = "11111111-1111-4111-8111-bbbbbbbbbbbb"

_OTLP_ENV = (
    "WL_OTLP_PROFILE",
    "WL_OTLP_ENDPOINT",
    "WL_OTLP_HEADERS",
    "WL_OTLP_SAMPLE_RATE",
    "WL_OTLP_RESOURCE_ATTRIBUTES",
    "WL_OTLP_GOVERNANCE_ANOMALY_FLOOR",
    "WL_OTLP_EXPORT_TIMEOUT_SECONDS",
    # OpenTelemetry's own switch: "true" makes every provider a no-op, so
    # nothing is exported. A CI lane sets it to keep other suites quiet; the
    # tests that need it set it themselves.
    "OTEL_SDK_DISABLED",
)

_CANARY = "wl-canary-7c2f-prompt-or-argument"


@pytest.fixture(autouse=True)
def _clean_otlp_env(monkeypatch):
    for name in _OTLP_ENV:
        monkeypatch.delenv(name, raising=False)
    WatchlightOtlpExporter._reset_from_env()
    yield
    built = WatchlightOtlpExporter._from_env_instance
    WatchlightOtlpExporter._reset_from_env()
    if built is not None:
        _shutdown(built)


def _shutdown(exporter: WatchlightOtlpExporter) -> None:
    def run() -> None:
        for p in (exporter._tracer_provider, exporter._meter_provider, exporter._logger_provider):
            if p is not None:
                try:
                    p.shutdown()
                except Exception:  # noqa: BLE001
                    pass

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(5)


@pytest.fixture
def in_memory_otel(monkeypatch):
    """Route the OTLP/HTTP exporters to the OTel SDK's in-memory ones, with
    synchronous processors: no network, no timing."""
    pytest.importorskip("opentelemetry.sdk.trace")
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    import opentelemetry.exporter.otlp.proto.http._log_exporter as http_log
    import opentelemetry.exporter.otlp.proto.http.metric_exporter as http_metric
    import opentelemetry.exporter.otlp.proto.http.trace_exporter as http_trace
    import opentelemetry.sdk._logs.export as logs_export
    import opentelemetry.sdk.metrics.export as metrics_export
    import opentelemetry.sdk.trace.export as trace_export
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    sink = SimpleNamespace(spans=InMemorySpanExporter(), metrics=metrics_export.InMemoryMetricReader())
    logs = (getattr(logs_export, "InMemoryLogRecordExporter", None) or logs_export.InMemoryLogExporter)()
    monkeypatch.setattr(http_trace, "OTLPSpanExporter", lambda **_kw: sink.spans)
    monkeypatch.setattr(http_metric, "OTLPMetricExporter", lambda **_kw: object())
    monkeypatch.setattr(http_log, "OTLPLogExporter", lambda **_kw: logs)
    monkeypatch.setattr(trace_export, "BatchSpanProcessor", trace_export.SimpleSpanProcessor)
    monkeypatch.setattr(metrics_export, "PeriodicExportingMetricReader", lambda _exporter: sink.metrics)
    monkeypatch.setattr(logs_export, "BatchLogRecordProcessor", logs_export.SimpleLogRecordProcessor)
    return sink


ran: List[str] = []


@tool
def lookup(q: str) -> str:
    """Look something up."""
    ran.append("lookup")
    return "found"


@tool
def search(q: str) -> str:
    """Search."""
    ran.append("search")
    return "results"


@tool
def send_email(to: str) -> str:
    """Send an email."""
    ran.append("send_email")
    return "sent"


def _call(name: str, args: Dict[str, Any], call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _backend() -> MockApdpClient:
    backend = MockApdpClient(default_decision="Allow")
    backend.known_agents["research-analyst"] = ROOT_UUID
    backend.known_agents["child-agent"] = CHILD_UUID
    backend.decisions[("execute", "send_email")] = "Deny"
    return backend


def _plugin(backend: MockApdpClient, **kw: Any) -> WatchlightLangGraphPlugin:
    plugin = WatchlightLangGraphPlugin(apdp_url="https://server.test", **kw)
    plugin.apdp = backend  # type: ignore[assignment]
    return plugin


def _events(backend: MockApdpClient, event_type: str) -> List[Dict[str, Any]]:
    return [e for e in backend.published_events if e.get("event_type") == event_type]


def _agent(*answers: AIMessage, tools: List[Any]) -> Any:
    return agents.create_agent(ScriptedChat([*answers, AIMessage(content="done")]), tools)


async def _governed_run(plugin: WatchlightLangGraphPlugin) -> None:
    """One run: an allowed tool, a sub-agent that runs a tool of its own,
    then a denied tool, which ends the run with ``ToolDenied``."""
    ran.clear()
    first = _agent(_call("lookup", {"q": _CANARY}, "c1"), tools=[lookup])
    sub = _agent(_call("search", {"q": _CANARY}, "c2"), tools=[search])
    last = _agent(_call("send_email", {"to": _CANARY}, "c3"), tools=[send_email])
    with pytest.raises(ToolDenied):
        async with await plugin.start_run(agent_slug="research-analyst") as handle:
            handle.callback_handler(async_handler=True)
            await first.ainvoke({"messages": [HumanMessage(_CANARY)]})
            child = await handle.spawn_subagent(
                "child-agent",
                child_intent={"category": "research", "objective": _CANARY},
                allowed_tools=["search"],
            )
            async with child:
                child.callback_handler(async_handler=True)
                await sub.ainvoke({"messages": [HumanMessage(_CANARY)]})
            await last.ainvoke({"messages": [HumanMessage(_CANARY)]})
    assert ran == ["lookup", "search"]  # the denied tool never ran


def _tool_records(backend: MockApdpClient) -> List[Dict[str, Any]]:
    """The tool records that are a call's one record: unphased or
    ``completed``."""
    return [
        e for e in _events(backend, "tool_call_observed")
        if (e.get("metadata") or {}).get("phase") != "started"
    ]


def _spans(sink: Any) -> List[Dict[str, Any]]:
    return [
        {"name": s.name, "attrs": dict(s.attributes or {})} for s in sink.spans.get_finished_spans()
    ]


def _terminal(backend: MockApdpClient) -> List[Dict[str, Any]]:
    return [
        e for e in backend.published_events
        if e["event_type"] in ("execution_completed", "execution_failed")
    ]


def _closed(backend: MockApdpClient) -> set:
    """The executions a terminal event was published for."""
    return {e["execution_id"] for e in _terminal(backend)}


def _assert_run_exported(spans: List[Dict[str, Any]], backend: MockApdpClient) -> None:
    by_name = Counter(s["name"] for s in spans)
    started = {s["attrs"].get("wl.execution_id") for s in spans if s["name"] == "agent.started"}
    published_started = {e["execution_id"] for e in _events(backend, "execution_started")}
    assert len(published_started) == 2  # the root and the sub-agent
    assert started == published_started
    agents_seen = {s["attrs"].get("wl.agent_id") for s in spans if s["name"] == "agent.started"}
    assert agents_seen == {ROOT_UUID, CHILD_UUID}
    # Each run's close is exported, whichever terminal event it published:
    # the sub-agent's (which the plugin publishes on its own path) and the
    # root's.
    closed = {
        (s["attrs"].get("wl.execution_id"), s["name"])
        for s in spans
        if s["name"] in ("agent.completed", "agent.failed")
    }
    assert closed == {
        (e["execution_id"], "agent." + e["event_type"].split("_", 1)[1]) for e in _terminal(backend)
    }
    assert {eid for eid, _ in closed} == published_started

    tools = [s for s in spans if s["name"].startswith("tool.")]
    decided = {
        (s["attrs"].get("wl.tool.resource", "").rsplit("/", 1)[-1], s["attrs"].get("wl.tool.decision"))
        for s in tools
    }
    # An allowed call has two records (``started`` and ``completed``), both
    # with the gate's decision; only the ``completed`` one is a span. The
    # denied tool never starts: the gate records it once, unphased, Deny.
    assert decided == {
        ("lookup", "Allow"),
        ("search", "Allow"),  # the sub-agent's tool call
        ("send_email", "Deny"),
    }
    assert sorted(s["attrs"].get("wl.tool.resource", "").rsplit("/", 1)[-1] for s in tools) == [
        "lookup", "search", "send_email",
    ]
    # A sub-agent's start carries the intent category the server derived
    # at the spawn; the root's start has none.
    categories = {
        s["attrs"].get("wl.agent_id"): s["attrs"].get("wl.intent.category")
        for s in spans
        if s["name"] == "agent.started" and s["attrs"].get("wl.source") == "langgraph.spawn"
    }
    assert categories == {CHILD_UUID: "research"}
    assert {
        s["attrs"].get("wl.intent.category")
        for s in spans
        if s["name"] == "agent.started" and s["attrs"].get("wl.agent_id") == ROOT_UUID
    } == {"unknown"}

    # Nothing is exported twice: one span per published event.
    assert by_name["agent.started"] == len(_events(backend, "execution_started"))
    assert by_name["agent.completed"] == len(_events(backend, "execution_completed"))
    assert by_name["agent.failed"] == len(_events(backend, "execution_failed"))
    # A ``started`` record makes no span; every other tool record makes one.
    assert len(tools) == len(_tool_records(backend)) == 3
    assert by_name["api.request"] == len(_events(backend, "api_request_observed")) > 0
    assert _CANARY not in json.dumps(spans, default=str)


@pytest.mark.asyncio
async def test_the_environment_alone_exports_the_whole_run(monkeypatch, in_memory_otel):
    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    monkeypatch.setenv("WL_OTLP_ENDPOINT", "http://collector.invalid:4318")
    backend = _backend()
    plugin = _plugin(backend)
    assert plugin.otlp_exporter is None
    await _governed_run(plugin)
    _assert_run_exported(_spans(in_memory_otel), backend)


@pytest.mark.asyncio
async def test_an_explicit_exporter_exports_the_whole_run(in_memory_otel):
    exporter = WatchlightOtlpExporter(
        OtlpConfig(profile=OtlpProfile.STANDARD, endpoint="http://collector.invalid:4318")
    )
    backend = _backend()
    plugin = _plugin(backend, otlp_exporter=exporter)
    assert plugin.otlp_exporter is exporter
    await _governed_run(plugin)
    _assert_run_exported(_spans(in_memory_otel), backend)
    assert WatchlightOtlpExporter._from_env_instance is None or not (
        WatchlightOtlpExporter._from_env_instance.enabled
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [None, "off"])
async def test_with_export_off_nothing_is_exported_and_the_run_is_unchanged(
    monkeypatch, in_memory_otel, profile
):
    if profile is not None:
        monkeypatch.setenv("WL_OTLP_PROFILE", profile)
        monkeypatch.setenv("WL_OTLP_ENDPOINT", "http://collector.invalid:4318")
    backend = _backend()
    await _governed_run(_plugin(backend))
    assert in_memory_otel.spans.get_finished_spans() == ()
    assert len({e["execution_id"] for e in _events(backend, "execution_started")}) == 2
    assert len(_closed(backend)) == 2


@pytest.mark.asyncio
async def test_an_exporter_that_raises_changes_nothing(in_memory_otel):
    class _Broken(WatchlightOtlpExporter):
        def export_events(self, events: Any) -> int:
            raise RuntimeError("receiver exploded")

    class _BrokenEnabled(WatchlightOtlpExporter):
        def export_events(self, events: Any) -> int:
            raise RuntimeError("receiver exploded")

    for exporter in (
        _Broken(OtlpConfig()),
        _BrokenEnabled(OtlpConfig(profile=OtlpProfile.STANDARD, endpoint="http://collector.invalid:4318")),
    ):
        backend = _backend()
        # _governed_run asserts the allowed tools ran, the denied one did
        # not, and the run still ends with ToolDenied.
        await _governed_run(_plugin(backend, otlp_exporter=exporter))
        assert len({e["execution_id"] for e in _events(backend, "execution_started")}) == 2
        assert len(_closed(backend)) == 2
        decisions = sorted(
            (e["payload"]["tool"]["identifier"], e["payload"].get("decision"))
            for e in _tool_records(backend)
        )
        assert decisions == [("lookup", "Allow"), ("search", "Allow"), ("send_email", "Deny")]


@pytest.mark.asyncio
async def test_otel_sdk_disabled_turns_export_off_and_changes_nothing(monkeypatch, in_memory_otel):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    monkeypatch.setenv("WL_OTLP_ENDPOINT", "http://collector.invalid:4318")
    backend = _backend()
    await _governed_run(_plugin(backend))
    assert in_memory_otel.spans.get_finished_spans() == ()
    assert len(_closed(backend)) == 2


def test_otlp_exporter_must_be_an_exporter():
    with pytest.raises(TypeError):
        _plugin(_backend(), otlp_exporter=object())
    with pytest.raises(TypeError):
        _plugin(_backend(), otlp_exporter="http://collector.invalid:4318")


@pytest.mark.asyncio
async def test_the_callback_handler_refuses_a_non_exporter():
    backend = _backend()
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        with pytest.raises(TypeError):
            handle.callback_handler(otlp_exporter=object())


def test_a_profile_without_an_endpoint_fails_at_construction(monkeypatch):
    from watchlight_core import OtlpConfigurationError

    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    with pytest.raises(OtlpConfigurationError):
        WatchlightLangGraphPlugin(apdp_url="http://localhost", apdp_api_key="k")


# ─── A real OTLP/HTTP receiver ───────────────────────────────────────


class _Receiver:
    """A local OTLP/HTTP receiver that decodes the trace requests it gets."""

    def __init__(self) -> None:
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )

        spans: List[Dict[str, Any]] = []
        self.spans = spans

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/v1/traces":
                    req = ExportTraceServiceRequest()
                    req.ParseFromString(body)
                    for rs in req.resource_spans:
                        for ss in rs.scope_spans:
                            for s in ss.spans:
                                attrs = {}
                                for kv in s.attributes:
                                    v = kv.value
                                    attrs[kv.key] = getattr(v, v.WhichOneof("value")) if v.WhichOneof("value") else None
                                spans.append({"name": s.name, "attrs": attrs})
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_a: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.mark.asyncio
async def test_a_real_receiver_gets_the_run_from_the_environment(monkeypatch):
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    receiver = _Receiver()
    try:
        monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
        monkeypatch.setenv("WL_OTLP_ENDPOINT", receiver.url)
        backend = _backend()
        await _governed_run(_plugin(backend))
        await asyncio.to_thread(WatchlightOtlpExporter.from_env().flush, 5)
        deadline = time.monotonic() + 10
        want = len(_terminal(backend))
        while time.monotonic() < deadline:
            if sum(s["name"] in ("agent.completed", "agent.failed") for s in receiver.spans) >= want:
                break
            await asyncio.sleep(0.05)
        _assert_run_exported(list(receiver.spans), backend)
    finally:
        receiver.close()


@pytest.mark.asyncio
async def test_a_quarantined_run_exports_its_quarantine_without_the_reason(monkeypatch, in_memory_otel):
    from watchlight_core import AgentQuarantinedError

    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    monkeypatch.setenv("WL_OTLP_ENDPOINT", "http://collector.invalid:4318")
    backend = _backend()
    backend.default_decision = "Quarantine"
    backend.quarantine_payload = {
        "reason": "tool_diversity " + _CANARY,
        "anomaly_score": 0.91,
        "policy_id": "forbid-" + _CANARY,
    }
    with pytest.raises(AgentQuarantinedError):
        async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
            await handle.authorize_action("execute", "Tool::lookup")
    spans = _spans(in_memory_otel)
    (quarantine,) = [s for s in spans if s["name"] == "agent.quarantine"]
    assert quarantine["attrs"]["wl.quarantine.trigger"] == "policy"
    # The run's close is exported too, whichever terminal event it publishes.
    assert [s["name"] for s in spans if s["name"] in ("agent.completed", "agent.failed")] == [
        "agent." + e["event_type"].split("_", 1)[1] for e in _terminal(backend)
    ]
    assert _CANARY not in json.dumps(spans, default=str)


@pytest.mark.asyncio
async def test_a_plan_the_handler_records_is_exported_without_its_rationale(monkeypatch, in_memory_otel):
    """LangChain's agent-action callback (which ``create_agent`` graphs do
    not fire) becomes a ``plan_observed``; it is exported with the plan's
    kind and tools, and never its rationale (the tool input)."""
    from types import SimpleNamespace

    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    monkeypatch.setenv("WL_OTLP_ENDPOINT", "http://collector.invalid:4318")
    backend = _backend()
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handler = handle.callback_handler(async_handler=True)
        await handler.on_chain_start({"name": "agent"}, {"input": _CANARY}, run_id="r1")
        await handler.on_agent_action(
            SimpleNamespace(tool="lookup", tool_input={"q": _CANARY}), run_id="r2", parent_run_id="r1"
        )
        await handler.on_chain_end({}, run_id="r1")
    assert len(_events(backend, "plan_observed")) == 1
    spans = _spans(in_memory_otel)
    (plan,) = [s for s in spans if s["name"] == "plan.observed"]
    assert plan["attrs"]["wl.plan.kind"] == "incremental"
    assert tuple(plan["attrs"]["wl.plan.tools"]) == ("lookup",)
    assert _CANARY not in json.dumps(spans, default=str)


@pytest.mark.asyncio
async def test_a_tool_refused_outside_the_tool_node_is_exported_as_a_deny(monkeypatch, in_memory_otel):
    """A tool started outside the run's ``ToolNode`` is refused and recorded
    as a denied tool call; the record is exported with ``Deny`` and without
    the call's argument."""
    from watchlight_core.langchain_tool_backstop import UngovernedToolCall

    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    monkeypatch.setenv("WL_OTLP_ENDPOINT", "http://collector.invalid:4318")
    backend = _backend()
    async with await _plugin(backend).start_run(agent_slug="research-analyst"):
        with pytest.raises(UngovernedToolCall):
            lookup.invoke({"q": _CANARY})
    spans = _spans(in_memory_otel)
    denied = [s for s in spans if s["name"].startswith("tool.")]
    assert [
        (s["attrs"].get("wl.tool.resource"), s["attrs"].get("wl.tool.decision")) for s in denied
    ] == [("langgraph://tool/lookup", "Deny")]
    assert _CANARY not in json.dumps(spans, default=str)


# ─── End to end: one governed ReAct run ──────────────────────────────


def _metric(sink: Any, name: str) -> Dict[str, float]:
    """A counter's or histogram's points by their ``decision`` label."""
    data = sink.metrics.get_metrics_data()
    out: Dict[str, float] = {}
    if data is None:
        return out
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                if metric.name != name:
                    continue
                for point in metric.data.data_points:
                    label = dict(point.attributes or {}).get("decision", "")
                    value = getattr(point, "value", None)
                    if value is None:
                        value = point.count
                    out[label] = out.get(label, 0) + value
    return out


@pytest.mark.asyncio
async def test_a_governed_react_run_exports_one_trace_with_real_tool_records(
    monkeypatch, in_memory_otel
):
    """One allowed tool, one tool policy denies and one sub-agent: one trace
    per run rooted at ``agent.completed``, the allowed call with a real
    duration, the denied call once as Deny, each call counted once, and the
    sub-agent's trace linked to the run's root."""
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import ToolMessage

    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    monkeypatch.setenv("WL_OTLP_ENDPOINT", "http://collector.invalid:4318")

    @tool
    def slow_lookup(q: str) -> str:
        """Look something up, slowly."""
        # A body that takes a measurable time.
        threading.Event().wait(0.05)
        return "found"

    class RefusalAsMessage(AgentMiddleware):
        """The application's own handling: a refused tool becomes an error
        message to the model, so the run goes on."""

        async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
            try:
                return await handler(request)
            except ToolDenied:
                call = request.tool_call
                return ToolMessage(
                    content="refused", tool_call_id=call["id"], name=call["name"], status="error"
                )

    ran.clear()
    model = ScriptedChat(
        [
            _call("slow_lookup", {"q": _CANARY}, "c1"),
            _call("send_email", {"to": _CANARY}, "c2"),
            AIMessage(content="done"),
        ]
    )
    react = agents.create_agent(model, [slow_lookup, send_email], middleware=[RefusalAsMessage()])
    child_agent = agents.create_agent(ScriptedChat([AIMessage(content="child done")]), [])

    backend = _backend()
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True)
        await react.ainvoke({"messages": [HumanMessage(_CANARY)]})
        child = await handle.spawn_subagent(
            "child-agent",
            child_intent={"category": "research", "objective": "Collect the Q3 filings"},
            allowed_tools=["search"],
        )
        async with child:
            child.callback_handler(async_handler=True)
            await child_agent.ainvoke({"messages": [HumanMessage(_CANARY)]})
        root_id, child_id = handle.execution_id, child.execution_id
    assert "send_email" not in ran

    spans = list(in_memory_otel.spans.get_finished_spans())
    by_exec: Dict[str, List[Any]] = {}
    for s in spans:
        by_exec.setdefault((s.attributes or {}).get("wl.execution_id"), []).append(s)
    assert set(by_exec) == {root_id, child_id}

    roots = {}
    for exec_id, run_spans in by_exec.items():
        # One trace per run.
        assert len({s.context.trace_id for s in run_spans}) == 1
        (root,) = [s for s in run_spans if s.parent is None]
        assert root.name == "agent.completed"
        assert all(
            s.parent.span_id == root.context.span_id for s in run_spans if s is not root
        )
        roots[exec_id] = root
    assert roots[root_id].context.trace_id != roots[child_id].context.trace_id

    # The sub-agent's trace links to the run's root.
    child_links = {
        (link.context.trace_id, link.context.span_id)
        for s in by_exec[child_id]
        if s.name in ("agent.completed", "agent.started")
        for link in s.links
    }
    assert child_links == {(roots[root_id].context.trace_id, roots[root_id].context.span_id)}

    tools = [s for s in by_exec[root_id] if s.name.startswith("tool.")]
    by_tool = {
        (s.attributes or {}).get("wl.tool.resource", "").rsplit("/", 1)[-1]: s for s in tools
    }
    assert sorted(by_tool) == ["send_email", "slow_lookup"] and len(tools) == 2
    allowed, denied = by_tool["slow_lookup"], by_tool["send_email"]
    assert allowed.attributes["wl.tool.decision"] == "Allow"
    assert allowed.attributes["wl.tool.duration_ms"] >= 50
    assert allowed.end_time - allowed.start_time >= 50_000_000  # a real span length
    assert denied.attributes["wl.tool.decision"] == "Deny"
    assert denied.end_time == denied.start_time

    # The lineage behind it: two records for the allowed call, one for the
    # denied one.
    records = sorted(
        (e["payload"]["tool"]["identifier"], (e.get("metadata") or {}).get("phase"), e["payload"].get("decision"))
        for e in _events(backend, "tool_call_observed")
    )
    assert records == [
        ("send_email", None, "Deny"),
        ("slow_lookup", "completed", "Allow"),
        ("slow_lookup", "started", "Allow"),
    ]

    assert _metric(in_memory_otel, "wl.authz.requests") == {"Allow": 1, "Deny": 1}
    assert _metric(in_memory_otel, "wl.tool.calls") == {"Allow": 1, "Deny": 1}
    # One duration point: the allowed call (the denied one has no body).
    assert sum(_metric(in_memory_otel, "wl.tool.duration_ms").values()) == 1
    assert _CANARY not in json.dumps(
        [{"name": s.name, "attrs": dict(s.attributes or {})} for s in spans], default=str
    )
