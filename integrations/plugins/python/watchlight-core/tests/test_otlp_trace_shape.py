"""The shape of the OTLP trace, against the real OTel SDK with in-memory
exporters.

* Every span of a run shares one trace id, derived from its
  ``execution_id``; the run's root span id is derived the same way, and
  every other span's id from its ``event_id``. Any exporter, any batch
  and any export order gives the same ids.
* The run's terminal event is its root span and lasts the run's
  ``duration_ms``; ``agent.started`` and every other span are children of
  it. A run with no terminal event has no root span, and a second
  terminal event is a zero-length child.
* A sub-agent's run is its own trace, linked to its parent's root.
* None of the spans is ever parented to, or adds events to, a span the
  process has open.
* The decision counters: ``wl.authz.requests`` counts tool and model
  decisions once per call, ``wl.tool.calls`` counts each call once, and
  the ``decision`` label is ``Allow``, ``Deny`` or ``none``.
* The run handle stamps the run's real ``duration_ms`` on its terminal
  event, and exposes its exporter through ``otlp_exporter()``.
"""

from __future__ import annotations

import hashlib
import random
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

from watchlight_core.otlp import (
    MAX_SPAN_DURATION_MS,
    OtlpConfig,
    OtlpProfile,
    WatchlightOtlpExporter,
)

from .test_otlp_publish_export import (  # noqa: F401 — fixtures
    _clean_otlp_env,
    _handle,
    _Plugin,
)

ASYNC_TEST_TIMEOUT_S = 30

_ENDPOINT = "http://collector.invalid:4318"
_EXEC = "exec_shape_1"
_T0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=timezone.utc)
_MS = 1_000_000  # nanoseconds


# ─── The expected ids, computed here independently of the module ─────


def h_trace(execution_id: str) -> int:
    digest = hashlib.sha256(b"wl-otlp-trace-v1\x00" + execution_id.encode()).digest()
    return int.from_bytes(digest[:16], "big") or 1


def h_root(execution_id: str) -> int:
    digest = hashlib.sha256(b"wl-otlp-root-v1\x00" + execution_id.encode()).digest()
    return int.from_bytes(digest[:8], "big") or 1


def h_span(event_id: str) -> int:
    digest = hashlib.sha256(b"wl-otlp-span-v1\x00" + event_id.encode()).digest()
    return int.from_bytes(digest[:8], "big") or 1


def _ts(at_ms: int) -> str:
    return (_T0 + timedelta(milliseconds=at_ms)).isoformat().replace("+00:00", "Z")


def _ns(at_ms: int) -> int:
    return int(_T0.timestamp()) * 1_000_000_000 + at_ms * _MS


# ─── The OTel SDK, in memory ─────────────────────────────────────────


@pytest.fixture
def otel(monkeypatch):
    """Route every exporter built in the test to the OTel SDK's in-memory
    exporters, with synchronous processors. Spans and logs of every
    exporter go to one sink; each exporter gets its own metric reader."""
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

    sink = SimpleNamespace(
        spans=InMemorySpanExporter(),
        readers=[],
        logs=(
            getattr(logs_export, "InMemoryLogRecordExporter", None)
            or logs_export.InMemoryLogExporter
        )(),
    )

    def reader(_exporter: Any) -> Any:
        sink.readers.append(metrics_export.InMemoryMetricReader())
        return sink.readers[-1]

    monkeypatch.setattr(http_trace, "OTLPSpanExporter", lambda **_kw: sink.spans)
    monkeypatch.setattr(http_metric, "OTLPMetricExporter", lambda **_kw: object())
    monkeypatch.setattr(http_log, "OTLPLogExporter", lambda **_kw: sink.logs)
    monkeypatch.setattr(trace_export, "BatchSpanProcessor", trace_export.SimpleSpanProcessor)
    monkeypatch.setattr(metrics_export, "PeriodicExportingMetricReader", reader)
    monkeypatch.setattr(logs_export, "BatchLogRecordProcessor", logs_export.SimpleLogRecordProcessor)
    return sink


def _exporter(profile: OtlpProfile = OtlpProfile.STANDARD) -> WatchlightOtlpExporter:
    return WatchlightOtlpExporter(OtlpConfig(profile=profile, endpoint=_ENDPOINT))


def _spans(sink) -> List[Any]:
    return list(sink.spans.get_finished_spans())


def _by_name(sink) -> Dict[str, List[Any]]:
    out: Dict[str, List[Any]] = {}
    for span in _spans(sink):
        out.setdefault(span.name, []).append(span)
    return out


def _counts(reader, name: str) -> Dict[str, float]:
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
                        value = point.count  # a histogram point
                    out[label] = out.get(label, 0) + value
    return out


def _event(
    event_type: str,
    event_id: str,
    at_ms: int,
    *,
    payload: Optional[Dict[str, Any]] = None,
    metadata: Optional[Dict[str, Any]] = None,
    execution_id: Optional[str] = _EXEC,
    parent: Optional[str] = None,
) -> Dict[str, Any]:
    event: Dict[str, Any] = {
        "event_id": event_id,
        "event_type": event_type,
        "timestamp": _ts(at_ms),
        "agent_id": "agent-shape",
        "tenant_id": "acme",
        "metadata": {"source": "testfw.workload", **(metadata or {})},
        "payload": dict(payload or {}),
    }
    if execution_id is not None:
        event["execution_id"] = execution_id
    if parent is not None:
        event["parent_execution_id"] = parent
    return event


def _tool(event_id: str, at_ms: int, *, decision: Any = None, duration_ms: Any = None,
          phase: Optional[str] = None, action: str = "search", **kw: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "tool": {"endpoint": "tool://search"},
        "action": {"action": action},
    }
    if decision is not None:
        payload["decision"] = decision
    if duration_ms is not None:
        payload["duration_ms"] = duration_ms
    metadata = {"phase": phase} if phase is not None else None
    return _event("tool_call_observed", event_id, at_ms, payload=payload, metadata=metadata, **kw)


def _run_events(execution_id: str = _EXEC) -> List[Dict[str, Any]]:
    """One run: started, plan, tool (Allow, 40 ms), api, quarantine and
    completed (500 ms)."""
    kw = {"execution_id": execution_id}
    return [
        _event("execution_started", f"{execution_id}-started", 0,
               payload={"intent_category": "research"}, **kw),
        _event("plan_observed", f"{execution_id}-plan", 50,
               payload={"intended_tools": ["search"], "plan_kind": "upfront"}, **kw),
        _tool(f"{execution_id}-tool", 140, decision="Allow", duration_ms=40, **kw),
        _event("api_request_observed", f"{execution_id}-api", 200,
               payload={"resource": {"endpoint": "https://llm.example/v1"}, "method": "POST"},
               metadata={"model": "model-x"}, **kw),
        _event("execution_quarantined", f"{execution_id}-quarantine", 300, payload={}, **kw),
        _event("execution_completed", f"{execution_id}-completed", 500,
               payload={"duration_ms": 500, "actions_taken": 1}, **kw),
    ]


def _roots(spans: List[Any]) -> List[Any]:
    return [s for s in spans if s.parent is None]


# ─── 1. One run, shuffled, in two batches ────────────────────────────


def test_one_run_is_one_trace_under_its_terminal_root(otel):
    events = _run_events()
    random.Random(7).shuffle(events)
    exporter = _exporter()
    exporter.export_events(events[:3])
    exporter.export_events(events[3:])

    spans = _spans(otel)
    assert len(spans) == 6
    assert {s.context.trace_id for s in spans} == {h_trace(_EXEC)}
    (root,) = _roots(spans)
    assert root.name == "agent.completed"
    assert root.context.span_id == h_root(_EXEC)
    assert root.end_time == _ns(500)
    assert root.end_time - root.start_time == 500 * _MS
    for span in spans:
        if span is root:
            continue
        assert span.parent.span_id == h_root(_EXEC)
        assert span.parent.trace_id == h_trace(_EXEC)
    by_name = _by_name(otel)
    (tool,) = by_name["tool.search"]
    assert tool.context.span_id == h_span(f"{_EXEC}-tool")
    assert tool.end_time == _ns(140)
    assert tool.end_time - tool.start_time == 40 * _MS
    for name, at_ms in (("agent.started", 0), ("plan.observed", 50), ("api.request", 200),
                        ("agent.quarantine", 300)):
        (span,) = by_name[name]
        assert span.start_time == span.end_time == _ns(at_ms), name
    # agent.started keeps its intent attributes as a child.
    assert by_name["agent.started"][0].attributes["wl.intent.category"] == "research"


# ─── 2. Two processes ────────────────────────────────────────────────


def test_two_exporters_give_the_same_trace_and_root(otel):
    events = _run_events()
    first, second = _exporter(), _exporter()
    second.export_events(events[3:])  # the terminal event first
    first.export_events(events[:3])
    spans = _spans(otel)
    assert len(spans) == 6
    assert {s.context.trace_id for s in spans} == {h_trace(_EXEC)}
    (root,) = _roots(spans)
    assert root.context.span_id == h_root(_EXEC)
    assert all(s.parent.span_id == h_root(_EXEC) for s in spans if s is not root)


# ─── 3. A sub-agent's run ────────────────────────────────────────────


def test_a_child_run_is_its_own_trace_linked_to_its_parent(otel):
    child, parent = "exec_shape_child", "exec_shape_parent"
    _exporter().export_events(
        [
            _event("execution_started", "c-started", 0, execution_id=child, parent=parent),
            _tool("c-tool", 10, decision="Allow", execution_id=child),
            _event("execution_completed", "c-completed", 30, execution_id=child,
                   parent=parent, payload={"duration_ms": 30}),
        ]
    )
    spans = _spans(otel)
    assert {s.context.trace_id for s in spans} == {h_trace(child)}
    by_name = _by_name(otel)
    (root,) = _roots(spans)
    assert root is by_name["agent.completed"][0]
    for span in (root, by_name["agent.started"][0]):
        (link,) = span.links
        assert (link.context.trace_id, link.context.span_id) == (h_trace(parent), h_root(parent))
        assert dict(link.attributes or {}) == {}
    assert by_name["tool.search"][0].links == ()


# ─── 4. No terminal event ────────────────────────────────────────────


def test_a_run_that_never_ends_has_no_root(otel):
    events = [e for e in _run_events() if e["event_type"] != "execution_completed"]
    _exporter().export_events(events)
    spans = _spans(otel)
    assert len(spans) == 5
    assert _roots(spans) == []
    assert {s.context.trace_id for s in spans} == {h_trace(_EXEC)}
    assert {s.parent.span_id for s in spans} == {h_root(_EXEC)}


# ─── 5. Two terminal events ──────────────────────────────────────────


def test_a_second_terminal_event_is_a_zero_length_child(otel):
    _exporter().export_events(
        [
            _event("execution_failed", "f-1", 100, payload={"error": "x", "duration_ms": 100}),
            _event("execution_failed", "f-2", 200, payload={"error": "y", "duration_ms": 200}),
        ]
    )
    spans = _spans(otel)
    assert [s.name for s in spans] == ["agent.failed", "agent.failed"]
    (root,) = _roots(spans)
    assert root.context.span_id == h_root(_EXEC)
    assert root.end_time - root.start_time == 100 * _MS
    (second,) = [s for s in spans if s is not root]
    assert second.parent.span_id == h_root(_EXEC)
    assert second.context.span_id == h_span("f-2")
    assert second.start_time == second.end_time == _ns(200)
    assert second.status.status_code.name == "ERROR"


# ─── 6. Counters ─────────────────────────────────────────────────────


def test_counters_for_a_pre_call_tool_shape(otel):
    """One event per call, published before the call: Allow, Deny, and a
    call with no decision (a declare-intent call)."""
    exporter = _exporter(OtlpProfile.METRICS)
    exporter.export_events(
        [
            _tool("t-allow", 10, decision="Allow"),
            _tool("t-deny", 20, decision="Deny"),
            _tool("t-intent", 30, action="declare_intent"),
        ]
    )
    (reader,) = otel.readers
    assert _counts(reader, "wl.authz.requests") == {"Allow": 1, "Deny": 1}
    assert _counts(reader, "wl.tool.calls") == {"Allow": 1, "Deny": 1, "none": 1}
    assert _counts(reader, "wl.tool.duration_ms") == {}


def test_counters_for_a_single_completed_record(otel):
    """The shape watchlight-adk and watchlight-msaf publish up to their
    current versions: one record per call, marked completed. Its decision
    is not counted (a completed record never is); the calls are."""
    exporter = _exporter(OtlpProfile.METRICS)
    exporter.export_events(
        [
            _tool("t-adk-allow", 10, decision="Allow", phase="completed", duration_ms=4),
            _tool("t-adk-deny", 20, decision="Deny", phase="completed"),
        ]
    )
    (reader,) = otel.readers
    assert _counts(reader, "wl.authz.requests") == {}
    assert _counts(reader, "wl.tool.calls") == {"Allow": 1, "Deny": 1}
    assert sum(_counts(reader, "wl.tool.calls").values()) == 2


def test_counters_for_a_two_phase_tool_shape(otel):
    """A started event carrying the decision and a completed event carrying
    the duration: one decision, one call, one span."""
    exporter = _exporter()
    exporter.export_events(
        [
            _tool("t-start", 10, decision="Allow", phase="started"),
            _tool("t-end", 35, decision="Allow", phase="completed", duration_ms=25),
        ]
    )
    (reader,) = otel.readers
    assert _counts(reader, "wl.authz.requests") == {"Allow": 1}
    assert _counts(reader, "wl.tool.calls") == {"Allow": 1}
    assert sum(_counts(reader, "wl.tool.duration_ms").values()) == 1
    (span,) = _spans(otel)
    assert span.name == "tool.search"
    assert span.context.span_id == h_span("t-end")
    assert span.end_time - span.start_time == 25 * _MS


def test_a_policy_decision_is_a_span_not_a_count(otel):
    exporter = _exporter()
    exporter.export_events(
        [
            _event("policy_decision_made", "p-1", 10,
                   payload={"action": "execute", "resource": "Tool::x", "decision": "Deny"}),
        ]
    )
    (reader,) = otel.readers
    assert _counts(reader, "wl.authz.requests") == {}
    (span,) = _spans(otel)
    assert span.name == "policy.decision"
    assert span.parent.span_id == h_root(_EXEC)
    assert span.start_time == span.end_time


def test_model_decisions_and_labels(otel):
    """A model call's decision is ``metadata.decision``; a completed half
    is not counted again; any other decision value is ``none``."""
    exporter = _exporter(OtlpProfile.METRICS)
    api = "api_request_observed"
    exporter.export_events(
        [
            _event(api, "a-deny", 10, metadata={"decision": "Deny"}),
            _event(api, "a-done", 20, metadata={"decision": "Allow", "phase": "completed"}),
            _event(api, "a-none", 30),
            _tool("t-odd", 40, decision="completed", phase="completed"),
            _tool("t-junk", 50, decision="x" * 300),
        ]
    )
    (reader,) = otel.readers
    assert _counts(reader, "wl.authz.requests") == {"Deny": 1}
    assert _counts(reader, "wl.tool.calls") == {"none": 2}



def _label_values(reader) -> List[Any]:
    """Every ``decision`` label value any metric point carries."""
    data = reader.get_metrics_data()
    out: List[Any] = []
    if data is None:
        return out
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                for point in metric.data.data_points:
                    attrs = dict(point.attributes or {})
                    if "decision" in attrs:
                        out.append(attrs["decision"])
    return out


def _all_strings(reader, spans: List[Any]) -> str:
    data = reader.get_metrics_data()
    parts = [data.to_json() if data is not None else ""]
    for span in spans:
        parts.append(span.to_json())
    return "\n".join(parts)


def test_needs_approval_is_its_own_decision_label(otel):
    """``needs_approval`` is its own ``decision`` value (it used to be
    ``none``), matched ignoring case and ``_``; counted from unphased or
    started records only. Anything else is ``none`` and is not counted."""
    _DECISIONS = {"Allow", "Deny", "needs_approval", "none"}
    exporter = _exporter()
    exporter.export_events(
        [
            _tool("na-1", 10, decision="needs_approval"),
            _tool("na-2", 20, decision="NeedsApproval"),
        ]
    )
    (reader,) = otel.readers
    assert _counts(reader, "wl.authz.requests") == {"needs_approval": 2}
    assert _counts(reader, "wl.tool.calls") == {"needs_approval": 2}
    spans = _spans(otel)
    assert [s.attributes["wl.tool.decision"] for s in spans] == ["needs_approval"] * 2

    # A completed needs_approval record adds nothing to authz.
    exporter.export_events([_tool("na-done", 30, decision="needs_approval", phase="completed")])
    assert _counts(reader, "wl.authz.requests") == {"needs_approval": 2}

    canary = ("wl-canary-decision-" * 20)[:300]
    fuzz = ["Pending", "", None, 7, "allow ", "DENY", canary]
    for i, value in enumerate(fuzz):
        payload: Dict[str, Any] = {"tool": {"endpoint": "tool://search"},
                                   "action": {"action": "search"}, "decision": value}
        exporter.export_events([_event("tool_call_observed", f"fz-{i}", 40 + i, payload=payload)])
    authz = _counts(reader, "wl.authz.requests")
    # The non-decisions ("Pending", "", None, 7, the canary) count 0.
    assert authz == {"needs_approval": 2, "Allow": 1, "Deny": 1}
    labels = _label_values(reader)
    assert labels and set(labels) <= _DECISIONS
    spans = _spans(otel)
    for span in spans:
        if "wl.tool.decision" in span.attributes:
            assert span.attributes["wl.tool.decision"] in _DECISIONS
    assert "wl-canary-decision" not in _all_strings(reader, spans)

# ─── 7. The customer's own span ──────────────────────────────────────


def test_a_customer_span_is_never_a_parent_and_gets_no_events(otel):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    customer_sink = InMemorySpanExporter()
    customer = TracerProvider()
    customer.add_span_processor(SimpleSpanProcessor(customer_sink))
    tracer = customer.get_tracer("customer-app")
    exporter = _exporter()
    policy = _event("policy_decision_made", "p-2", 400,
                    payload={"action": "execute", "resource": "Tool::x", "decision": "Allow"})
    with tracer.start_as_current_span("customer.request") as current:
        exporter.export_events(_run_events() + [policy])
        # The exporter's own tracer has no current span either.
        with exporter._tracer.start_as_current_span("outer"):
            exporter.export_events([_tool("t-inner", 450, decision="Allow")])
    own = current.get_span_context()

    ours = [s for s in _spans(otel) if s.name != "outer"]
    assert len(ours) == 8
    for span in ours:
        assert span.context.trace_id == h_trace(_EXEC)
        assert span.parent is None or span.parent.span_id == h_root(_EXEC)
        assert span.context.trace_id != own.trace_id
    (customer_span,) = customer_sink.get_finished_spans()
    assert customer_span.events == ()
    (outer,) = _by_name(otel)["outer"]
    assert outer.events == ()


# ─── 8. Malformed input never raises ─────────────────────────────────


def test_malformed_times_and_durations_never_raise(otel):
    exporter = _exporter(OtlpProfile.GOVERNANCE)
    before = time.time_ns()
    bad_ts = [_tool(f"t-ts-{i}", 0, decision="Allow", duration_ms=40) for i in range(4)]
    for event, ts in zip(bad_ts, ["not-a-time", 12345, None, "2026-13-45T99:00:00Z"]):
        event["timestamp"] = ts
    events = bad_ts + [
        _tool("t-neg", 10, duration_ms=-5),
        _tool("t-float", 20, duration_ms=1.5),
        _tool("t-bool", 30, duration_ms=True),
        _tool("t-huge", 40, duration_ms=10**30),
        _event("execution_completed", "c-huge", 9 * 24 * 3600 * 1000,
               payload={"duration_ms": 10**30}),
        _event("execution_failed", "f-noexec", 60, execution_id=None,
               payload={"error": "x", "duration_ms": -1}),
        _event("execution_started", "s-noexec", 70, execution_id=None),
        _event("token.revoked_use_attempt", "l-1", 80, payload={"severity": "high"}),
    ]
    assert exporter.export_events(events) == len(events)
    after = time.time_ns()
    spans = {s.context.span_id: s for s in _spans(otel)}
    for i in range(4):
        span = spans[h_span(f"t-ts-{i}")]
        assert span.start_time == span.end_time
        assert before <= span.end_time <= after
    for event_id in ("t-neg", "t-float", "t-bool"):
        span = spans[h_span(event_id)]
        assert span.start_time == span.end_time
    huge = spans[h_span("t-huge")]
    assert huge.end_time - huge.start_time == MAX_SPAN_DURATION_MS * _MS
    root = spans[h_root(_EXEC)]
    assert root.end_time - root.start_time == MAX_SPAN_DURATION_MS * _MS
    # No execution_id: a root with random ids, as before.
    no_exec = [s for s in _spans(otel) if "wl.execution_id" not in (s.attributes or {})]
    assert len(no_exec) == 2
    assert all(s.parent is None for s in no_exec)
    assert len({s.context.trace_id for s in no_exec}) == 2
    assert h_trace(_EXEC) not in {s.context.trace_id for s in no_exec}
    # The anomaly log carries the run's trace and root span.
    (log,) = [getattr(i, "log_record", i) for i in otel.logs.get_finished_logs()]
    assert (log.trace_id, log.span_id) == (h_trace(_EXEC), h_root(_EXEC))


def test_a_log_without_a_run_never_takes_the_application_span(otel):
    from opentelemetry.sdk.trace import TracerProvider

    app = TracerProvider().get_tracer("customer-app")
    exporter = _exporter(OtlpProfile.GOVERNANCE)
    anomaly = _event("token.revoked_use_attempt", "l-noexec", 10,
                     execution_id=None, payload={"severity": "high"})
    with app.start_as_current_span("customer.request") as current:
        assert exporter.export_events([anomaly]) == 1
    own = current.get_span_context()
    (log,) = [getattr(i, "log_record", i) for i in otel.logs.get_finished_logs()]
    assert log.trace_id != own.trace_id
    assert log.span_id != own.span_id
    assert (log.trace_id, log.span_id) == (0, 0)


def test_the_quarantine_log_carries_the_quarantine_span(otel):
    exporter = _exporter(OtlpProfile.GOVERNANCE)
    exporter.export_events([_event("execution_quarantined", "q-1", 10, payload={})])
    (span,) = _spans(otel)
    (log,) = [getattr(i, "log_record", i) for i in otel.logs.get_finished_logs()]
    assert (log.trace_id, log.span_id) == (h_trace(_EXEC), h_span("q-1"))
    assert span.context.span_id == h_span("q-1")


# ─── 9. The id generator ─────────────────────────────────────────────


def test_pending_ids_are_cleared_when_start_span_raises(otel, monkeypatch):
    exporter = _exporter()
    generator = exporter._id_generator
    seen: List[Tuple[Optional[int], Optional[int]]] = []

    def boom(*_a: Any, **_kw: Any) -> Any:
        seen.append(generator.pending())
        raise RuntimeError("start_span failed")

    monkeypatch.setattr(exporter._tracer, "start_span", boom)
    completed = _event("execution_completed", "c-1", 10, payload={"duration_ms": 10})
    assert exporter.export_events([completed, _tool("t-1", 5)]) == 0
    assert seen == [(h_trace(_EXEC), h_root(_EXEC)), (None, h_span("t-1"))]
    assert generator.pending() == (None, None)
    monkeypatch.undo()
    # A root that failed to start is not remembered as emitted.
    exporter.export_events([_event("execution_completed", "c-2", 20, payload={"duration_ms": 20})])
    (root,) = _spans(otel)
    assert root.parent is None and root.context.span_id == h_root(_EXEC)


def test_the_id_generator_is_random_with_nothing_pending(otel):
    generator = _exporter()._id_generator
    assert generator.pending() == (None, None)
    assert generator.generate_trace_id() != generator.generate_trace_id()
    assert generator.is_trace_id_random() is True


# ─── 10. The allow-list is unchanged ─────────────────────────────────


def test_phase_is_read_but_never_exported(otel):
    exporter = _exporter()
    exporter.export_events([_tool("t-c", 10, decision="Allow", phase="completed", duration_ms=3)])
    (span,) = _spans(otel)
    assert all("phase" not in key for key in dict(span.attributes))
    (reader,) = otel.readers
    assert "phase" not in reader.get_metrics_data().to_json()


# ─── 11. Bounded state ───────────────────────────────────────────────


def test_the_root_memory_is_bounded(otel):
    exporter = _exporter()
    exporter.export_events(
        [
            _event("execution_completed", f"c-{i}", 10, execution_id=f"exec_bound_{i}",
                   payload={"duration_ms": 1})
            for i in range(10_000)
        ]
    )
    assert len(exporter._roots) == WatchlightOtlpExporter.ROOT_CAPACITY == 4096
    assert len(_roots(_spans(otel))) == 10_000


# ─── The run handle ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_run_handle_stamps_the_real_duration(otel):
    plugin = _Plugin(_exporter())
    handle = _handle(plugin, execution_id="exec_shape_handle")
    assert handle._run_started_monotonic is None
    await handle.publish_observation("plan_observed", payload={"intended_tools": ["a"], "plan_kind": "upfront"})
    assert handle._run_started_monotonic is not None
    handle._run_started_monotonic -= 1.5  # the run started 1.5 s ago
    await handle.complete()
    (completed,) = [e for e in plugin.apdp.published_events
                    if e["event_type"] == "execution_completed"]
    assert 1500 <= completed["payload"]["duration_ms"] < 60_000
    (root,) = _roots(_spans(otel))
    assert root.name == "agent.completed"
    assert root.end_time - root.start_time == completed["payload"]["duration_ms"] * _MS


@pytest.mark.asyncio
async def test_a_failed_run_stamps_the_real_duration():
    plugin = _Plugin()
    handle = _handle(plugin, execution_id="exec_shape_failed")
    handle._mark_run_started()
    handle._run_started_monotonic -= 0.25
    await handle.terminate(reason="run_failed: KeyError")
    (failed,) = [e for e in plugin.apdp.published_events if e["event_type"] == "execution_failed"]
    assert 250 <= failed["payload"]["duration_ms"] < 60_000


def test_a_run_never_started_reports_zero():
    handle = _handle(_Plugin())
    assert handle._build_execution_completed_event()["payload"]["duration_ms"] == 0
    assert handle._build_execution_failed_event("x")["payload"]["duration_ms"] == 0


def test_the_start_is_recorded_once():
    handle = _handle(_Plugin())
    handle._mark_run_started()
    first = handle._run_started_monotonic
    handle._mark_run_started()
    assert handle._run_started_monotonic == first


def test_otlp_exporter_is_public_and_never_raises(monkeypatch):
    exporter = WatchlightOtlpExporter(OtlpConfig())
    handle = _handle(_Plugin(exporter))
    assert handle.otlp_exporter() is exporter
    assert handle._otlp_exporter() is exporter

    import watchlight_core.run_handle as run_handle_module

    def broken(_plugin: Any) -> Any:
        raise RuntimeError("resolution failed")

    monkeypatch.setattr(run_handle_module, "run_exporter_for", broken)
    other = _handle(_Plugin())
    assert other.otlp_exporter() is None
    assert other._otlp_exporter() is None


@pytest.mark.asyncio
async def test_entering_the_run_records_its_start():
    plugin = _Plugin()
    handle = _handle(plugin, execution_id="exec_shape_enter")
    handle._aentered = False
    assert handle._run_started_monotonic is None
    async with handle:
        assert handle._run_started_monotonic is not None
    (completed,) = [e for e in plugin.apdp.published_events
                    if e["event_type"] == "execution_completed"]
    assert completed["payload"]["duration_ms"] >= 0


@pytest.mark.asyncio
async def test_a_quarantined_completion_stamps_the_real_duration(otel):
    from watchlight_core import AgentQuarantinedError

    plugin = _Plugin(_exporter())
    plugin.apdp.default_decision = "Quarantine"
    plugin.apdp.quarantine_payload = {
        "reason": "tool_diversity",
        "anomaly_score": 0.91,
        "contributing_features": [],
        "model_version": "11111111-2222-3333-4444-555555555555",
        "policy_id": "forbid-quarantine",
    }
    handle = _handle(plugin, execution_id="exec_shape_quarantined")
    handle._mark_run_started()
    handle._run_started_monotonic -= 0.75  # the run started 0.75 s ago
    with pytest.raises(AgentQuarantinedError):
        await handle.authorize_action("execute", "Tool::search")
    await handle.complete()
    (completed,) = [e for e in plugin.apdp.published_events
                    if e["event_type"] == "execution_completed"]
    assert completed["payload"]["outcome"] == "quarantined"
    assert 750 <= completed["payload"]["duration_ms"] < 60_000
    (root,) = _roots(_spans(otel))
    assert root.name == "agent.completed"
    assert root.end_time - root.start_time == completed["payload"]["duration_ms"] * _MS



# ─── Free text never leaves: error text and policy reasons ───────────

_SENTINEL = "wl-sentinel-3e8c1f40-free-text"


def _everything(sink) -> str:
    """Every span (name, status, attributes, events, links), every metric
    and every log the in-memory receivers got, as text."""
    parts = [s.to_json() for s in sink.spans.get_finished_spans()]
    for reader in sink.readers:
        data = reader.get_metrics_data()
        parts.append(data.to_json() if data is not None else "")
    for item in sink.logs.get_finished_logs():
        record = getattr(item, "log_record", item)
        parts.append(str(record.body))
        parts.append(repr(dict(record.attributes or {})))
        to_json = getattr(record, "to_json", None)
        if callable(to_json):
            parts.append(to_json())
    return "\n".join(parts)


@pytest.mark.asyncio
async def test_error_text_and_policy_reasons_are_never_exported(otel):
    exporter = _exporter(OtlpProfile.GOVERNANCE)
    exporter.export_events(
        [
            _event("execution_started", "s-free", 0),
            _event("policy_decision_made", "p-free", 10,
                   payload={"action": "execute", "resource": "Tool::x",
                            "decision": "Deny", "reason": _SENTINEL}),
            _event("execution_quarantined", "q-free", 20, payload={}),
            _event("token.revoked_use_attempt", "l-free", 30, payload={"severity": "high"}),
            _event("execution_failed", "f-free", 40,
                   payload={"error": _SENTINEL, "error_type": "KeyError", "duration_ms": 40}),
            _event("execution_failed", "f-free-2", 50,
                   payload={"error": _SENTINEL, "duration_ms": 50}),
        ]
    )
    # And through a real run handle, whose terminate reason is the error.
    plugin = _Plugin(exporter)
    handle = _handle(plugin, execution_id="exec_shape_free_text")
    await handle.terminate(reason="run_failed: " + _SENTINEL)
    assert any(_SENTINEL in str(e["payload"].get("error", ""))
               for e in plugin.apdp.published_events)  # lineage keeps it

    by_name = _by_name(otel)
    failed = by_name["agent.failed"]
    assert len(failed) == 3
    for span in failed:
        assert span.status.status_code.name == "ERROR"
        assert span.status.description == "execution_failed"
    assert {s.attributes.get("wl.error.code") for s in failed} >= {"KeyError"}
    assert len(otel.logs.get_finished_logs()) == 2  # positive control
    text = _everything(otel)
    assert "execution_failed" in text and "policy.decision" in text
    assert _SENTINEL not in text


def test_the_policy_decision_span_exports_exactly_its_allow_list(otel):
    exporter = _exporter()
    exporter.export_events(
        [
            _event("policy_decision_made", "p-keys", 10,
                   payload={"action": "execute", "resource": "Tool::x",
                            "decision": "Allow", "reason": _SENTINEL}),
        ]
    )
    (span,) = _spans(otel)
    assert set(dict(span.attributes)) == {
        "wl.agent_id",
        "wl.execution_id",
        "wl.tenant_id",
        "wl.source",
        "wl.policy.action",
        "wl.policy.resource",
        "wl.policy.decision",
    }
    assert "wl.policy.reason" not in dict(span.attributes)



def test_an_anomaly_log_exports_no_free_text(otel):
    exporter = _exporter(OtlpProfile.GOVERNANCE)
    exporter.export_events(
        [
            _event("token.revoked_use_attempt", "l-desc", 10,
                   payload={"description": _SENTINEL, "severity": "critical " + _SENTINEL}),
            _event("agent.goal_drift", "l-meta", 20,
                   payload={"description": _SENTINEL},
                   metadata={"severity": _SENTINEL}),
        ]
    )
    records = [getattr(i, "log_record", i) for i in otel.logs.get_finished_logs()]
    assert len(records) == 2  # still emitted, at the kind's default
    by_kind = {r.attributes["wl.anomaly.kind"]: r for r in records}
    revoked = by_kind["token.revoked_use_attempt"]
    assert str(revoked.body) == "token.revoked_use_attempt"
    assert revoked.severity_text == "high"
    assert revoked.attributes["wl.anomaly.severity"] == "high"
    drift = by_kind["agent.goal_drift"]
    assert str(drift.body) == "agent.goal_drift"
    assert drift.severity_text == "warn"
    assert drift.attributes["wl.anomaly.severity"] == "warn"
    assert _SENTINEL not in _everything(otel)
    for record in records:
        assert _SENTINEL not in str(record.body)
        assert _SENTINEL not in repr(dict(record.attributes or {}))
        assert _SENTINEL not in str(record.severity_text)


def test_a_known_anomaly_severity_is_kept(otel):
    exporter = _exporter(OtlpProfile.GOVERNANCE)
    exporter.export_events(
        [_event("token.expired_use_attempt", "l-known", 10, payload={"severity": "Error"})]
    )
    (item,) = otel.logs.get_finished_logs()
    record = getattr(item, "log_record", item)
    assert record.severity_text == "error"
    assert record.attributes["wl.anomaly.severity"] == "error"
