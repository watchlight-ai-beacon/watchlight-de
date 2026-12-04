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
    # The callback handler records a tool call when it starts and when it
    # ends; the end carries ``completed``.
    assert decided == {
        ("lookup", None), ("lookup", "completed"),
        ("search", None), ("search", "completed"),  # the sub-agent's tool call
    }
    # A denied tool never starts, so the plugin publishes no tool event for
    # it and none is exported (the server records the decision itself).
    assert "send_email" not in json.dumps(tools)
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
    assert len(tools) == len(_events(backend, "tool_call_observed"))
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
async def test_with_export_off_nothing_is_exported_and_the_run_is_unchanged(in_memory_otel):
    backend = _backend()
    await _governed_run(_plugin(backend))
    assert in_memory_otel.spans.get_finished_spans() == ()
    assert len({e["execution_id"] for e in _events(backend, "execution_started")}) == 2
    assert len(_closed(backend)) == 2


@pytest.mark.asyncio
async def test_an_exporter_that_raises_changes_nothing():
    class _Broken(WatchlightOtlpExporter):
        def export_events(self, events: Any) -> int:
            raise RuntimeError("receiver exploded")

    backend = _backend()
    await _governed_run(_plugin(backend, otlp_exporter=_Broken(OtlpConfig())))
    assert len({e["execution_id"] for e in _events(backend, "execution_started")}) == 2
    assert len(_closed(backend)) == 2
    assert _events(backend, "tool_call_observed")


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
