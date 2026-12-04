"""The plugin's tool records are unphased, so OTLP counts their decisions.

``metadata.phase`` is set only on a call that has two records (a
``started`` record, then a ``completed`` one). Every tool record this
plugin writes is the call's only record: the ``after_tool_callback``
record (Allow or Deny), a provider-hosted tool the response shows ran,
and a provider API the provider SDK gate refused. Each is unphased, so
``watchlight-agent-sdk`` 0.12.4's OTLP exporter counts its decision in
``wl.authz.requests`` and the call in ``wl.tool.calls``.

The plan event (``plan_observed``) carries no ``rationale``.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from watchlight_adk.lineage import LineageEmitter
from watchlight_adk.traces import translate_adk_event
from watchlight_core import OtlpConfig, OtlpProfile, WatchlightOtlpExporter, hosted_tool_observation
from watchlight_core.hosted_tools import HostedTool
from watchlight_core.provider_sdk_gate import (
    PROVIDER_API_REFUSED_METADATA,
    provider_api_refusal_observation,
)

_ENDPOINT = "http://collector.invalid:4318"
_EXEC = "exec-phase-1"
_AGENT = "agent-phase-1"


# ─── The OTel SDK, in memory ─────────────────────────────────────────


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

    # OpenTelemetry's own switch: "true" makes every provider a no-op.
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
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
    yield sink


def _exporter() -> WatchlightOtlpExporter:
    return WatchlightOtlpExporter(OtlpConfig(profile=OtlpProfile.STANDARD, endpoint=_ENDPOINT))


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


class _Client:
    """A lineage client whose publish succeeds and keeps what it got."""

    def __init__(self) -> None:
        self.published: List[Dict[str, Any]] = []

    async def publish_events(self, run: Any, events: List[Dict[str, Any]]) -> bool:
        self.published.extend(events)
        return True


async def _export_through_lineage(exporter: WatchlightOtlpExporter, emit: Any) -> List[Dict[str, Any]]:
    """Buffer the plugin's captures on a ``LineageEmitter`` wired to
    ``exporter``, flush (publish, then OTLP export) and return what was
    published."""
    client = _Client()
    emitter = LineageEmitter(client, otlp_exporter=exporter)
    await emit(emitter)
    assert await emitter.flush() > 0
    assert emitter.lost_event_count == 0
    return client.published


def _tool_records(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [e for e in events if e.get("event_type") == "tool_call_observed"]


# ─── One record per call: counted in wl.authz.requests ───────────────


@pytest.mark.asyncio
async def test_an_allowed_and_a_denied_tool_call_are_each_counted_once(otel):
    exporter = _exporter()

    async def emit(emitter: LineageEmitter) -> None:
        for tool, decision in (("lookup", "Allow"), ("send_email", "Deny")):
            await emitter.emit_tool_call(
                _EXEC, _AGENT, tool_name=tool, action="invoke", decision=decision,
                arg_key_summary="q",
            )

    try:
        published = await _export_through_lineage(exporter, emit)
        (reader,) = otel.readers
        assert _counts(reader, "wl.authz.requests") == {"Allow": 1, "Deny": 1}
        assert _counts(reader, "wl.tool.calls") == {"Allow": 1, "Deny": 1}
        assert sum(_counts(reader, "wl.tool.calls").values()) == 2
        records = _tool_records(published)
        assert [r["payload"]["decision"] for r in records] == ["Allow", "Deny"]
        assert all("phase" not in r["metadata"] for r in records)
    finally:
        _shutdown(exporter)


@pytest.mark.asyncio
async def test_a_refused_provider_api_is_counted_as_a_deny(otel):
    exporter = _exporter()

    async def emit(emitter: LineageEmitter) -> None:
        # The record the provider SDK gate hands the plugin's gate handle.
        assert PROVIDER_API_REFUSED_METADATA == {"provider_api_refused": True}
        await emitter.emit(
            hook="provider_api_refused",
            execution_id=_EXEC,
            agent_id=_AGENT,
            provider_api_payload=provider_api_refusal_observation("google", "interactions", "POST"),
        )

    try:
        published = await _export_through_lineage(exporter, emit)
        (reader,) = otel.readers
        assert _counts(reader, "wl.authz.requests") == {"Deny": 1}
        assert _counts(reader, "wl.tool.calls") == {"Deny": 1}
        (record,) = _tool_records(published)
        assert record["metadata"]["provider_api_refused"] is True
        assert "phase" not in record["metadata"]
    finally:
        _shutdown(exporter)


@pytest.mark.asyncio
async def test_a_hosted_tool_record_is_unphased_and_counted(otel):
    """An allowed hosted tool the response shows ran is counted as Allow.
    A hosted tool the turn did not authorize keeps its ``NotAuthorized``
    decision: it is counted as a tool call, and no Allow is counted."""
    exporter = _exporter()
    search = HostedTool("gemini", "google_search", "google_search", "gemini:google_search")
    code = HostedTool("gemini", "code_execution", "code_execution", "gemini:code_execution")

    async def emit(emitter: LineageEmitter) -> None:
        await emitter.emit(
            hook="hosted_tool_observed",
            execution_id=_EXEC,
            agent_id=_AGENT,
            hosted_payload=hosted_tool_observation(search, framework="adk", decision="Allow"),
        )
        await emitter.emit(
            hook="hosted_tool_observed",
            execution_id=_EXEC,
            agent_id=_AGENT,
            hosted_payload=hosted_tool_observation(code, framework="adk", decision="NotAuthorized"),
        )

    try:
        published = await _export_through_lineage(exporter, emit)
        (reader,) = otel.readers
        assert _counts(reader, "wl.authz.requests") == {"Allow": 1}
        assert _counts(reader, "wl.tool.calls") == {"Allow": 1, "none": 1}
        records = _tool_records(published)
        assert len(records) == 2
        for record in records:
            assert record["metadata"]["hosted_tool"] is True
            assert "phase" not in record["metadata"]
        assert [r["payload"]["decision"] for r in records] == ["Allow", "NotAuthorized"]
    finally:
        _shutdown(exporter)


# ─── The translator: no phase on a single record, no plan rationale ──


@pytest.mark.parametrize(
    "capture",
    [
        {"hook": "after_tool_callback", "tool_name": "lookup", "action_verb": "invoke", "decision": "Allow"},
        {"hook": "after_tool_callback", "tool_name": "lookup", "action_verb": "invoke", "decision": "Deny"},
        {
            "hook": "hosted_tool_observed",
            "hosted_payload": hosted_tool_observation(
                HostedTool("gemini", "google_search", "google_search", "gemini:google_search"),
                framework="adk",
                decision="Allow",
            ),
        },
        {
            "hook": "provider_api_refused",
            "provider_api_payload": provider_api_refusal_observation("google", "interactions", "POST"),
        },
    ],
    ids=["after_tool_allow", "after_tool_deny", "hosted_tool", "provider_api_refused"],
)
def test_every_single_tool_record_is_unphased(capture):
    event = translate_adk_event(capture=dict(capture), execution_id=_EXEC, agent_id=_AGENT)
    assert event is not None
    assert event["event_type"] == "tool_call_observed"
    assert "phase" not in event["metadata"]


def test_the_plan_event_has_no_rationale():
    event = translate_adk_event(
        capture={
            "hook": "before_tool_callback",
            "tool_name": "send_email",
            "action_verb": "send",
            "tool_args": {"to": "someone", "body": "text"},
        },
        execution_id=_EXEC,
        agent_id=_AGENT,
    )
    assert event is not None
    assert event["event_type"] == "plan_observed"
    assert event["payload"]["intended_tools"] == ["send_email"]
    assert "rationale" not in event["payload"]
