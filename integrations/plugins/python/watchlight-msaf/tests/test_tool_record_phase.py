"""The translator's tool record is unphased, so OTLP counts its decision.

``metadata.phase`` is set only on a call that has two records (a
``started`` record, then a ``completed`` one). ``tool_invocation_complete``
is a tool call's only record, so it is unphased, and
``watchlight-agent-sdk`` 0.12.4's OTLP exporter counts its decision in
``wl.authz.requests`` and the call in ``wl.tool.calls``. A model call's
``api_request_observed`` is unphased too. The plan event
(``plan_observed``) carries no ``rationale``.

The README's authorization sample publishes through ``publish_and_export``
and so exports what it publishes; the test runs it as written.
"""

from __future__ import annotations

import re
import runpy
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from watchlight_core import OtlpConfig, OtlpProfile, WatchlightOtlpExporter, publish_and_export
from watchlight_msaf import translate_msaf_event, translate_msaf_events

_ROOT = Path(__file__).resolve().parent.parent
_ENDPOINT = "http://collector.invalid:4318"
_EXEC = "exec-phase-1"
_AGENT = "agent-phase-1"

_OTLP_ENV = (
    "WL_OTLP_PROFILE",
    "WL_OTLP_ENDPOINT",
    "WL_OTLP_HEADERS",
    "WL_OTLP_SAMPLE_RATE",
    "WL_OTLP_RESOURCE_ATTRIBUTES",
    "WL_OTLP_GOVERNANCE_ANOMALY_FLOOR",
    "WL_OTLP_EXPORT_TIMEOUT_SECONDS",
    # OpenTelemetry's own switch: "true" makes every provider a no-op.
    "OTEL_SDK_DISABLED",
)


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


@pytest.fixture
def otel(monkeypatch):
    """Route the OTLP/HTTP exporters to the OTel SDK's in-memory ones,
    with synchronous processors: no network, no timing."""
    pytest.importorskip("opentelemetry.sdk.trace")
    pytest.importorskip("opentelemetry.sdk.metrics")
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    import opentelemetry.exporter.otlp.proto.http._log_exporter as http_log
    import opentelemetry.exporter.otlp.proto.http.metric_exporter as http_metric
    import opentelemetry.exporter.otlp.proto.http.trace_exporter as http_trace
    import opentelemetry.sdk._logs.export as logs_export
    import opentelemetry.sdk.metrics.export as metrics_export
    import opentelemetry.sdk.trace.export as trace_export
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    sink = SimpleNamespace(spans=InMemorySpanExporter(), readers=[])
    logs = (getattr(logs_export, "InMemoryLogRecordExporter", None) or logs_export.InMemoryLogExporter)()

    def reader(_exporter: Any) -> Any:
        sink.readers.append(metrics_export.InMemoryMetricReader())
        return sink.readers[-1]

    monkeypatch.setattr(http_trace, "OTLPSpanExporter", lambda **_kw: sink.spans)
    monkeypatch.setattr(http_metric, "OTLPMetricExporter", lambda **_kw: object())
    monkeypatch.setattr(http_log, "OTLPLogExporter", lambda **_kw: logs)
    monkeypatch.setattr(trace_export, "BatchSpanProcessor", trace_export.SimpleSpanProcessor)
    monkeypatch.setattr(metrics_export, "PeriodicExportingMetricReader", reader)
    monkeypatch.setattr(logs_export, "BatchLogRecordProcessor", logs_export.SimpleLogRecordProcessor)
    return sink


def _counts(reader: Any, name: str) -> Dict[str, float]:
    """The sum of ``name``'s points, by their ``decision`` label."""
    data = reader.get_metrics_data()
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


class _Backend:
    """A backend whose publish succeeds and keeps what it got."""

    def __init__(self) -> None:
        self.published: List[Dict[str, Any]] = []

    async def publish_events(self, run: Any, events: List[Dict[str, Any]]) -> bool:
        self.published.extend(events)
        return True


def _tool_complete(tool: str, decision: str) -> Dict[str, Any]:
    return {
        "hook": "tool_invocation_complete",
        "tool_name": tool,
        "action_verb": "invoke",
        "decision": decision,
        "tool_args": {"q": "value"},
        "duration_ms": 12,
    }


# ─── One record per call: counted in wl.authz.requests ───────────────


async def test_an_allowed_and_a_denied_tool_call_are_each_counted_once(otel):
    exporter = WatchlightOtlpExporter(OtlpConfig(profile=OtlpProfile.STANDARD, endpoint=_ENDPOINT))
    try:
        events = translate_msaf_events(
            captures=[_tool_complete("lookup", "Allow"), _tool_complete("send_email", "Deny")],
            execution_id=_EXEC,
            agent_id=_AGENT,
        )
        backend = _Backend()
        assert await publish_and_export(backend, None, events, exporter) is True
        (reader,) = otel.readers
        assert _counts(reader, "wl.authz.requests") == {"Allow": 1, "Deny": 1}
        assert _counts(reader, "wl.tool.calls") == {"Allow": 1, "Deny": 1}
        assert sum(_counts(reader, "wl.tool.calls").values()) == 2
        assert [e["payload"]["decision"] for e in backend.published] == ["Allow", "Deny"]
        assert all("phase" not in e["metadata"] for e in backend.published)
    finally:
        _shutdown(exporter)


def test_the_tool_and_model_records_are_unphased():
    events = translate_msaf_events(
        captures=[
            _tool_complete("lookup", "Deny"),
            {"hook": "chat_completion_complete", "model": "gpt-4o", "response_status": 200},
        ],
        execution_id=_EXEC,
        agent_id=_AGENT,
    )
    assert [e["event_type"] for e in events] == ["tool_call_observed", "api_request_observed"]
    for event in events:
        assert "phase" not in event["metadata"]


def test_the_plan_event_has_no_rationale():
    event = translate_msaf_event(
        capture={"hook": "tool_invocation_start", "tool_name": "send_email", "tool_args": {"to": "x", "body": "y"}},
        execution_id=_EXEC,
        agent_id=_AGENT,
    )
    assert event is not None
    assert event["event_type"] == "plan_observed"
    assert event["payload"]["intended_tools"] == ["send_email"]
    assert "rationale" not in event["payload"]


# ─── The README sample exports what it publishes ─────────────────────


def _readme_authorization_sample() -> str:
    readme = (_ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("### Wiring in authorization", 1)[1]
    match = re.search(r"```python\n(.*?)```", section, re.DOTALL)
    assert match, "the authorization sample is missing from the README"
    return match.group(1)


def test_the_readme_sample_exports_its_tool_decision(otel, monkeypatch, tmp_path):
    pytest.importorskip("watchlight_engine")
    sample = _readme_authorization_sample()
    assert "publish_and_export(" in sample
    assert "client.publish_events(" not in sample
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    monkeypatch.setenv("WL_OTLP_ENDPOINT", _ENDPOINT)
    script = tmp_path / "readme_sample.py"
    script.write_text(sample)
    # In this process, so the in-memory OTel routing applies.
    runpy.run_path(str(script), run_name="readme_sample")
    (reader,) = otel.readers
    assert _counts(reader, "wl.authz.requests") == {"Allow": 1}
    assert _counts(reader, "wl.tool.calls") == {"Allow": 1}
    assert "tool.read" in {s.name for s in otel.spans.get_finished_spans()}


def test_the_readme_sample_stops_before_any_action_on_a_half_set_otlp_config(
    monkeypatch, tmp_path
):
    """A set profile with no endpoint is a configuration error, and the
    sample stops before it authorizes or runs anything (core's clients also
    check the configuration when they are built), so no action can run
    without its lineage."""
    pytest.importorskip("watchlight_engine")
    from watchlight_core import InProcessClient, WatchlightOtlpExporter
    from watchlight_core.errors import OtlpConfigurationError

    calls = []
    real_authorize = InProcessClient.authorize

    async def counting_authorize(self, *args, **kwargs):
        calls.append(1)
        return await real_authorize(self, *args, **kwargs)

    monkeypatch.setattr(InProcessClient, "authorize", counting_authorize)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    monkeypatch.delenv("WL_OTLP_ENDPOINT", raising=False)
    WatchlightOtlpExporter._reset_from_env()
    script = tmp_path / "readme_sample.py"
    script.write_text(_readme_authorization_sample(), encoding="utf-8")
    try:
        with pytest.raises(OtlpConfigurationError):
            runpy.run_path(str(script), run_name="readme_sample")
    finally:
        WatchlightOtlpExporter._reset_from_env()
    assert calls == []
