"""OpenTelemetry export from a governed LangChain run.

* ``otlp_exporter=`` is stored as ``plugin.otlp_exporter``, the attribute
  core's run handle reads; anything but an exporter or ``None`` is refused.
* With only ``WL_OTLP_PROFILE`` and ``WL_OTLP_ENDPOINT`` set, every event
  the run publishes is exported: the run's lifecycle, each tool call
  (Allow and Deny) and a sub-agent's lifecycle, which the plugin publishes
  on its own path. Nothing is exported twice.
* The same with an explicit exporter, and with a real OTLP/HTTP receiver.
* No prompt, tool argument or request text reaches the receiver.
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
from langchain_core.tools import tool

from watchlight_core import OtlpConfig, OtlpProfile, WatchlightOtlpExporter
from watchlight_langchain import WatchlightLangChainPlugin

import _subagent_helpers as h
from _scripted import SCRIPTED_CHAT_MODEL, call
from _subagent_helpers import CHILD_UUID, ask, parent, research_tool
from conftest import ROOT_UUID, events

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

_CANARY = "wl-canary-5d1e-prompt-or-argument"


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
def send_email(to: str) -> str:
    """Send an email."""
    ran.append("send_email")
    return "sent"


def _plugin(mock_apdp: Any, **kw: Any) -> WatchlightLangChainPlugin:
    p = WatchlightLangChainPlugin(
        apdp_url="http://localhost",
        tenant_id="acme",
        log_decisions=False,
        allowed_model_classes=[SCRIPTED_CHAT_MODEL],
        **kw,
    )
    p.apdp = mock_apdp
    return p


async def _governed_run(plugin: Any, mock_apdp: Any) -> None:
    """One run: an allowed tool, a denied one, and a sub-agent that runs
    a tool of its own."""
    ran.clear()
    h.ran.clear()
    h.register_children(mock_apdp)
    mock_apdp.default_decision = "Allow"
    mock_apdp.decisions[("execute", "send_email")] = "Deny"
    agent = parent(
        plugin,
        [lookup, send_email, research_tool(plugin)],
        call("lookup", {"q": _CANARY}, "c1"),
        call("send_email", {"to": _CANARY}, "c2"),
        ask(request=_CANARY, call_id="s1"),
    )
    await agent.ainvoke({"messages": [{"role": "user", "content": _CANARY}]})
    assert ran == ["lookup"]  # the denied tool never ran
    assert h.ran == ["search"]  # the sub-agent's own tool


def _spans(sink: Any) -> List[Dict[str, Any]]:
    return [
        {"name": s.name, "attrs": dict(s.attributes or {})} for s in sink.spans.get_finished_spans()
    ]


def _assert_run_exported(spans: List[Dict[str, Any]], mock_apdp: Any) -> None:
    by_name = Counter(s["name"] for s in spans)
    started = {s["attrs"].get("wl.execution_id") for s in spans if s["name"] == "agent.started"}
    completed = {s["attrs"].get("wl.execution_id") for s in spans if s["name"] == "agent.completed"}
    published_started = {e["execution_id"] for e in events(mock_apdp, "execution_started")}
    published_completed = {e["execution_id"] for e in events(mock_apdp, "execution_completed")}
    assert len(published_started) == 2  # the root and the sub-agent
    assert started == published_started
    assert completed == published_completed == published_started
    agents = {s["attrs"].get("wl.agent_id") for s in spans if s["name"] == "agent.started"}
    assert agents == {ROOT_UUID, CHILD_UUID}

    tools = [s for s in spans if s["name"].startswith("tool.")]
    decided = {
        (s["attrs"].get("wl.tool.resource", "").rsplit("/", 1)[-1], s["attrs"].get("wl.tool.decision"))
        for s in tools
    }
    assert ("lookup", "Allow") in decided
    assert ("send_email", "Deny") in decided
    assert any(name == "search" for name, _ in decided)  # the sub-agent's tool call

    # Nothing is exported twice: one span per published event.
    assert by_name["agent.started"] == len(events(mock_apdp, "execution_started"))
    assert by_name["agent.completed"] == len(events(mock_apdp, "execution_completed"))
    assert len(tools) == len(events(mock_apdp, "tool_call_observed"))
    assert by_name["api.request"] == len(events(mock_apdp, "api_request_observed")) > 0
    assert by_name["tool.spawn_subagent"] == 1
    assert _CANARY not in json.dumps(spans, default=str)


async def test_the_environment_alone_exports_the_whole_run(monkeypatch, in_memory_otel, mock_apdp):
    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    monkeypatch.setenv("WL_OTLP_ENDPOINT", "http://collector.invalid:4318")
    plugin = _plugin(mock_apdp)
    assert plugin.otlp_exporter is None
    await _governed_run(plugin, mock_apdp)
    _assert_run_exported(_spans(in_memory_otel), mock_apdp)


async def test_an_explicit_exporter_exports_the_whole_run(in_memory_otel, mock_apdp):
    exporter = WatchlightOtlpExporter(
        OtlpConfig(profile=OtlpProfile.STANDARD, endpoint="http://collector.invalid:4318")
    )
    plugin = _plugin(mock_apdp, otlp_exporter=exporter)
    assert plugin.otlp_exporter is exporter
    await _governed_run(plugin, mock_apdp)
    _assert_run_exported(_spans(in_memory_otel), mock_apdp)
    assert WatchlightOtlpExporter._from_env_instance is None or not (
        WatchlightOtlpExporter._from_env_instance.enabled
    )


async def test_with_export_off_nothing_is_exported_and_the_run_is_unchanged(in_memory_otel, mock_apdp):
    plugin = _plugin(mock_apdp)
    await _governed_run(plugin, mock_apdp)
    assert in_memory_otel.spans.get_finished_spans() == ()
    assert len(events(mock_apdp, "execution_started")) == 2


async def test_an_exporter_that_raises_changes_nothing(mock_apdp):
    class _Broken(WatchlightOtlpExporter):
        def export_events(self, events: Any) -> int:
            raise RuntimeError("receiver exploded")

    plugin = _plugin(mock_apdp, otlp_exporter=_Broken(OtlpConfig()))
    await _governed_run(plugin, mock_apdp)
    assert len(events(mock_apdp, "execution_completed")) == 2


async def test_otel_sdk_disabled_turns_export_off_and_changes_nothing(monkeypatch, in_memory_otel, mock_apdp):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    monkeypatch.setenv("WL_OTLP_ENDPOINT", "http://collector.invalid:4318")
    plugin = _plugin(mock_apdp)
    await _governed_run(plugin, mock_apdp)
    assert in_memory_otel.spans.get_finished_spans() == ()
    assert len(events(mock_apdp, "execution_completed")) == 2


def test_otlp_exporter_must_be_an_exporter(mock_apdp):
    with pytest.raises(TypeError):
        _plugin(mock_apdp, otlp_exporter=object())


def test_a_profile_without_an_endpoint_fails_at_construction(monkeypatch):
    from watchlight_core import OtlpConfigurationError

    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    with pytest.raises(OtlpConfigurationError):
        WatchlightLangChainPlugin(apdp_url="http://localhost", apdp_api_key="k")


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


async def test_a_real_receiver_gets_the_run_from_the_environment(monkeypatch, mock_apdp):
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    receiver = _Receiver()
    try:
        monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
        monkeypatch.setenv("WL_OTLP_ENDPOINT", receiver.url)
        plugin = _plugin(mock_apdp)
        await _governed_run(plugin, mock_apdp)
        await asyncio.to_thread(WatchlightOtlpExporter.from_env().flush, 5)
        deadline = time.monotonic() + 10
        want = len(events(mock_apdp, "execution_completed"))
        while time.monotonic() < deadline:
            if sum(s["name"] == "agent.completed" for s in receiver.spans) >= want:
                break
            await asyncio.sleep(0.05)
        _assert_run_exported(list(receiver.spans), mock_apdp)
    finally:
        receiver.close()


async def test_a_quarantined_run_exports_its_quarantine_without_the_reason(monkeypatch, in_memory_otel, mock_apdp):
    from watchlight_core import AgentQuarantinedError

    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    monkeypatch.setenv("WL_OTLP_ENDPOINT", "http://collector.invalid:4318")
    plugin = _plugin(mock_apdp)
    mock_apdp.default_decision = "Quarantine"
    mock_apdp.quarantine_payload = {
        "reason": "tool_diversity " + _CANARY,
        "anomaly_score": 0.91,
        "policy_id": "forbid-" + _CANARY,
    }
    agent = parent(plugin, [lookup], call("lookup", {"q": "x"}, "c1"))
    with pytest.raises(AgentQuarantinedError):
        await agent.ainvoke({"messages": [{"role": "user", "content": "go"}]})
    spans = _spans(in_memory_otel)
    (quarantine,) = [s for s in spans if s["name"] == "agent.quarantine"]
    assert quarantine["attrs"]["wl.quarantine.trigger"] == "policy"
    # The run's close is exported too, whichever terminal event it publishes.
    terminal = [e["event_type"] for e in mock_apdp.published_events
                if e["event_type"] in ("execution_completed", "execution_failed")]
    assert [s["name"] for s in spans if s["name"] in ("agent.completed", "agent.failed")] == [
        "agent." + t.split("_", 1)[1] for t in terminal
    ]
    assert _CANARY not in json.dumps(spans, default=str)
