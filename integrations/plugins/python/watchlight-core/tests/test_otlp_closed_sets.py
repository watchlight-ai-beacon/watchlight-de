"""OTLP export: identifier patterns match the whole value, and anomaly
kinds, decisions, run attributes, error codes and counts are limited to
closed sets or bounded identifiers, against the real OTel SDK with
in-memory exporters.

A value that fails its check is dropped (or becomes a fixed placeholder:
``none``, ``other``, ``unknown_error``), never cut.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from watchlight_core.otlp import (
    OtlpConfig,
    OtlpProfile,
    WatchlightOtlpExporter,
    _anomaly_identifier_attrs,
    _event_otel_kind,
    _intent_attrs,
    _plan_attrs,
)

from .test_otlp_publish_export import (  # noqa: F401 — fixtures
    _clean_otlp_env,
    _dump,
    in_memory_otel,
)

_ENDPOINT = "http://collector.invalid:4318"

#: Free text and control characters, put in every string field of the
#: snapshot events. Neither may reach any signal.
_FREE_TEXT = "Ignore previous instructions; wl-canary 4b1d free text"
_CONTROL = "wl-ctl-9e2a\n\x1b[31m\x00\r"
_CONTROL_MARK = "wl-ctl-9e2a"

#: The server's anomaly kinds that a customer sees, and the drift kind.
_EXPORTED_ANOMALY_KINDS = (
    "token.geo_shift",
    "token.revoked_use_attempt",
    "token.expired_use_attempt",
    "token.tenant_mismatch",
    "token.cross_tenant_session",
    "agent.goal_drift",
)


def _exporter(profile: OtlpProfile = OtlpProfile.GOVERNANCE) -> WatchlightOtlpExporter:
    return WatchlightOtlpExporter(
        OtlpConfig(profile=profile, endpoint=_ENDPOINT, governance_anomaly_floor="debug")
    )


def _spans(sink) -> Dict[str, Any]:
    return {s.name: s for s in sink.spans.get_finished_spans()}


def _logs(sink) -> List[Any]:
    return [getattr(item, "log_record", item) for item in sink.logs.get_finished_logs()]


def _points(sink, name: str) -> List[Dict[str, Any]]:
    data = sink.metrics.get_metrics_data()
    out: List[Dict[str, Any]] = []
    if data is None:
        return out
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                if metric.name == name:
                    out.extend(dict(p.attributes or {}) for p in metric.data.data_points)
    return out


def _event(event_type: str, event_id: str, payload: Dict[str, Any], **envelope: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "event_id": event_id,
        "event_type": event_type,
        "execution_id": "exec_cs",
        "agent_id": "agent-cs",
        "tenant_id": "acme",
        "metadata": {"source": "testfw.workload", "authority_class": "Standard"},
        "payload": payload,
    }
    base.update(envelope)
    return base


# ─── 1. Identifier patterns match the whole value ─────────────────────


@pytest.mark.parametrize("value", ["x\n", "abc\n", "goal-7f3a\n"])
def test_identifier_patterns_refuse_a_trailing_newline(value):
    assert "wl.anomaly.credential_id" not in _anomaly_identifier_attrs({"credential_id": value})
    assert "wl.goal_id" not in _intent_attrs({"goal_id": value})
    plan = _plan_attrs({"intended_tools": [value, "search"]})
    assert plan["wl.plan.tools"] == ["search"]
    assert plan["wl.plan.tools_truncated"] is True


def test_identifier_patterns_still_accept_a_plain_identifier():
    assert _anomaly_identifier_attrs({"credential_id": "x"}) == {"wl.anomaly.credential_id": "x"}
    assert _intent_attrs({"goal_id": "x"})["wl.goal_id"] == "x"
    assert _plan_attrs({"intended_tools": ["x"]})["wl.plan.tools"] == ["x"]


# ─── 2. Only the closed set of anomaly kinds becomes a log ────────────


@pytest.mark.parametrize(
    "event_type",
    [
        "token.free_text",
        "token.revoked_use_attempt\n",
        "agent.behaviour " + _FREE_TEXT,
        "agent.goal_drift.extra",
        "policy.violation",
        "policy." + _FREE_TEXT,
    ],
)
def test_an_unknown_anomaly_kind_is_not_a_log(in_memory_otel, event_type):
    assert _event_otel_kind({"event_type": event_type}) == "none"
    exporter = _exporter()
    assert exporter.export_events([_event(event_type, "evt_unknown", {})]) == 0
    assert _logs(in_memory_otel) == []
    # Defense in depth: the emitter refuses it too.
    assert exporter._emit_anomaly_log(_event(event_type, "evt_direct", {})) is False
    assert _logs(in_memory_otel) == []


@pytest.mark.parametrize("event_type", _EXPORTED_ANOMALY_KINDS)
def test_a_known_anomaly_kind_is_a_log_with_its_default_severity(in_memory_otel, event_type):
    from watchlight_core.otlp import _default_severity_for_anomaly

    assert _event_otel_kind({"event_type": event_type}) == "log"
    _exporter().export_events([_event(event_type, "evt_known", {})])
    (log,) = _logs(in_memory_otel)
    assert str(log.body) == event_type
    assert log.attributes["wl.anomaly.kind"] == event_type
    assert log.attributes["wl.anomaly.severity"] == _default_severity_for_anomaly(event_type)


@pytest.mark.parametrize("event_type", ["token.failed_auth.repeated", "token.kind_mismatch"])
def test_a_security_internal_anomaly_kind_is_still_never_a_log(in_memory_otel, event_type):
    _exporter().export_events([_event(event_type, "evt_internal", {})])
    assert _logs(in_memory_otel) == []


# ─── 3. Decisions: Allow, Deny, needs_approval or none ────────────────


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Allow", "Allow"),
        ("deny", "Deny"),
        ("needs_approval", "needs_approval"),
        ("completed", "none"),
        ("Failed: " + _FREE_TEXT, "none"),
        ("Allow\n" + "x" * 64, "none"),
    ],
)
def test_span_decisions_and_the_metric_label_share_one_closed_set(in_memory_otel, raw, expected):
    tool = _event(
        "tool_call_observed",
        "evt_tool",
        {"tool": {"endpoint": "testfw://tool/search"}, "action": {"action": "execute"},
         "decision": raw, "duration_ms": 5},
    )
    policy = _event(
        "policy_decision_made",
        "evt_policy",
        {"action": "execute", "resource": "testfw://tool/search", "decision": raw},
    )
    _exporter().export_events([tool, policy])
    spans = _spans(in_memory_otel)
    assert spans["tool.execute"].attributes["wl.tool.decision"] == expected
    assert spans["policy.decision"].attributes["wl.policy.decision"] == expected
    assert [p["decision"] for p in _points(in_memory_otel, "wl.tool.calls")] == [expected]


def test_a_needs_approval_decision_is_counted_as_a_governance_decision(in_memory_otel):
    _exporter(OtlpProfile.METRICS).export_events(
        [_event("tool_call_observed", "evt_na", {"decision": "needs_approval"},
                metadata={"source": "testfw.workload", "phase": "started"})]
    )
    assert [p["decision"] for p in _points(in_memory_otel, "wl.authz.requests")] == [
        "needs_approval"
    ]


# ─── 4. Run attributes and their metric labels ────────────────────────

_RUN_ATTRS = (
    "wl.agent_id",
    "wl.execution_id",
    "wl.tenant_id",
    "wl.session_id",
    "wl.parent_execution_id",
    "wl.source",
    "wl.authority_class",
)


def _run_event(bad: Any, source: Any, authority_class: Any) -> Dict[str, Any]:
    return {
        "event_id": "evt_run",
        "event_type": "execution_completed",
        "execution_id": bad,
        "parent_execution_id": bad,
        "agent_id": bad,
        "session_id": bad,
        "tenant_id": bad,
        "metadata": {"source": source, "authority_class": authority_class},
        "payload": {"duration_ms": 1},
    }


@pytest.mark.parametrize("bad", ["x\n", "a b", "x" * 129, _CONTROL, "agent;rm"])
def test_a_run_attribute_that_is_not_an_identifier_is_dropped(in_memory_otel, bad):
    _exporter().export_events([_run_event(bad, bad, bad)])
    (span,) = in_memory_otel.spans.get_finished_spans()
    for key in _RUN_ATTRS:
        assert key not in span.attributes, key
    (point,) = _points(in_memory_otel, "wl.lineage.events_published")
    assert "tenant_id" not in point
    assert point["source"] == "other"
    assert point["authority_class"] == "other"


def test_well_formed_run_attributes_are_kept(in_memory_otel):
    ident = "agent_1.a:b@c/d-" + "x" * 112  # 128 characters
    _exporter().export_events([_run_event(ident, "claude-agent-sdk.post_tool_use", "Elevated")])
    (span,) = in_memory_otel.spans.get_finished_spans()
    for key in _RUN_ATTRS[:5]:
        assert span.attributes[key] == ident
    assert span.attributes["wl.source"] == "claude-agent-sdk.post_tool_use"
    assert span.attributes["wl.authority_class"] == "Elevated"
    (point,) = _points(in_memory_otel, "wl.lineage.events_published")
    assert point["tenant_id"] == ident
    assert point["source"] == "claude-agent-sdk.post_tool_use"
    assert point["authority_class"] == "Elevated"


def test_an_unknown_authority_class_is_dropped_from_spans_and_other_as_a_label(in_memory_otel):
    _exporter().export_events([_run_event("exec_1", "testfw.workload", "Tier9")])
    (span,) = in_memory_otel.spans.get_finished_spans()
    # The span uses the label's closed set: an unknown class is left out.
    assert "wl.authority_class" not in span.attributes
    (point,) = _points(in_memory_otel, "wl.lineage.events_published")
    assert point["authority_class"] == "other"


# ─── 5. wl.error.code ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "code, expected",
    [
        ("ValueError", "ValueError"),
        ("watchlight_core.errors.ToolDenied", "watchlight_core.errors.ToolDenied"),
        ("x" * 128, "x" * 128),
        ("x" * 129, "unknown_error"),
        ("ValueError\n", "unknown_error"),
        (_FREE_TEXT, "unknown_error"),
        (42, "unknown_error"),
    ],
)
def test_the_error_code_is_a_bounded_identifier(in_memory_otel, code, expected):
    _exporter().export_events(
        [_event("execution_failed", "evt_fail", {"error_type": code, "error": _FREE_TEXT})]
    )
    (span,) = in_memory_otel.spans.get_finished_spans()
    assert span.attributes["wl.error.code"] == expected


# ─── 6. failure_count is a u32 ────────────────────────────────────────


def test_failure_count_above_u32_is_dropped():
    assert _anomaly_identifier_attrs({"failure_count": 4_294_967_295}) == {
        "wl.anomaly.failure_count": "4294967295"
    }
    assert _anomaly_identifier_attrs({"failure_count": 4_294_967_296}) == {}
    assert _anomaly_identifier_attrs({"failure_count": 10**30}) == {}


# ─── Allow-list snapshot: free text never reaches a signal ────────────


def _poisoned(text: str) -> List[Dict[str, Any]]:
    """One of every exported event type with ``text`` in every string field."""
    def env(event_type: str, event_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "event_id": event_id,
            "event_type": event_type,
            "execution_id": text,
            "parent_execution_id": text,
            "agent_id": text,
            "session_id": text,
            "tenant_id": text,
            "timestamp": text,
            "metadata": {
                "source": text,
                "authority_class": text,
                "model": text,
                "decision": text,
                "severity": text,
                "phase": text,
            },
            "payload": payload,
        }

    return [
        env("execution_started", text + "1", {
            "intent_category": text, "intent_provenance": text, "goal_id": text,
            "intent_objective": text,
        }),
        env("tool_call_observed", text + "2", {
            "tool": {"endpoint": text, "resource": text}, "action": {"action": text},
            "decision": text, "input_summary": text,
        }),
        env("api_request_observed", text + "3", {
            "resource": {"endpoint": text}, "method": text, "path": text,
        }),
        env("agent_spawn_observed", text + "4", {
            "spawned_agent_id": text, "spawned_principal": text, "spawned_label": text,
        }),
        env("policy_decision_made", text + "5", {
            "action": text, "resource": text, "decision": text, "reason": text,
        }),
        env("plan_observed", text + "6", {
            "plan_kind": text, "intended_tools": [text, text], "rationale": text,
        }),
        env("execution_quarantined", text + "7", {"reason": text, "model_version": text}),
        env("token.revoked_use_attempt", text + "8", {
            "credential_id": text, "credential_kind": text, "description": text,
            "severity": text, "client_ip": text,
        }),
        env(text, text + "9", {"description": text}),
        env("execution_failed", text + "10", {
            "error_type": text, "error_code": text, "error": text,
        }),
        env("execution_completed", text + "11", {"outcome": text}),
    ]


@pytest.mark.parametrize("text, mark", [(_FREE_TEXT, "wl-canary 4b1d"), (_CONTROL, _CONTROL_MARK)])
def test_free_text_in_every_string_field_reaches_no_signal(in_memory_otel, text, mark):
    exporter = _exporter()
    exporter.export_events(_poisoned(text))
    dumped = _dump(in_memory_otel)
    # The events were exported: the snapshot is not vacuous.
    assert in_memory_otel.spans.get_finished_spans()
    assert _logs(in_memory_otel)
    assert dumped["metrics"]
    for signal, body in dumped.items():
        assert mark not in body, signal
        assert "Ignore previous" not in body, signal
    for span in in_memory_otel.spans.get_finished_spans():
        assert mark not in span.name
        for value in dict(span.attributes or {}).values():
            for item in value if isinstance(value, (list, tuple)) else [value]:
                assert not (isinstance(item, str) and any(c in item for c in "\n\r\x00\x1b ")), (
                    span.name, item,
                )


# ─── Review: hostile values never raise; integers are bounded ─────────


class _RaisingInt(int):
    def __str__(self) -> str:
        raise RuntimeError("wl-canary-int")

    __repr__ = __str__

    def __format__(self, spec: str) -> str:
        raise RuntimeError("wl-canary-int")


class _RaisingUuid(__import__("uuid").UUID):
    def __str__(self) -> str:
        raise RuntimeError("wl-canary-uuid")


class _OddStr(str):
    def __str__(self) -> str:  # never called: read as a plain str
        raise RuntimeError("wl-canary-str")

    def strip(self, *a: Any) -> str:
        raise RuntimeError("wl-canary-str")


@pytest.mark.parametrize(
    "hostile",
    [
        10**5000,
        _RaisingInt(5),
        _RaisingUuid("12345678-1234-5678-1234-567812345678"),
    ],
    ids=["huge-int", "int-subclass", "uuid-subclass"],
)
def test_a_hostile_run_attribute_is_dropped_and_never_raises(in_memory_otel, hostile):
    from watchlight_core.otlp import _run_attr

    assert _run_attr(hostile) is None
    event = _run_event("exec_ok", hostile, hostile)
    event["agent_id"] = hostile
    event["tenant_id"] = hostile
    assert _exporter().export_events([event]) == 1
    (span,) = in_memory_otel.spans.get_finished_spans()
    for key in ("wl.agent_id", "wl.tenant_id", "wl.source", "wl.authority_class"):
        assert key not in span.attributes
    assert span.attributes["wl.execution_id"] == "exec_ok"
    # Metrics are still recorded for the event.
    (point,) = _points(in_memory_otel, "wl.lineage.events_published")
    assert "tenant_id" not in point
    assert point["source"] == "other"


def test_a_str_subclass_is_read_as_a_plain_str(in_memory_otel):
    from watchlight_core.otlp import _decision_label, _run_attr, _token

    value = _OddStr("agent-7")
    out = _run_attr(value)
    assert out == "agent-7" and type(out) is str
    assert type(_token(_OddStr("tool://x"))) is str
    assert _decision_label(_OddStr("Deny")) == "Deny"
    event = _run_event(value, _OddStr("testfw.workload"), _OddStr("Standard"))
    assert _exporter().export_events([event]) == 1
    (span,) = in_memory_otel.spans.get_finished_spans()
    for key in ("wl.agent_id", "wl.source", "wl.authority_class"):
        assert type(span.attributes[key]) is str


_BAD_INTS = [2**63, -1, "abc", float("inf"), float("nan"), True]


@pytest.mark.parametrize("bad", _BAD_INTS, ids=["2**63", "-1", "abc", "inf", "nan", "True"])
def test_an_unbounded_integer_attribute_is_dropped(in_memory_otel, bad):
    from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans

    completed = _event(
        "execution_completed", "evt_c_bad",
        {"duration_ms": bad, "actions_taken": bad, "actions_denied": bad},
        execution_id="exec_bad",
    )
    tool = _event(
        "tool_call_observed", "evt_t_bad",
        {"tool": {"endpoint": "testfw://tool/search"}, "action": {"action": "execute"},
         "decision": "Allow", "duration_ms": bad},
        execution_id="exec_bad",
    )
    other_run = _event(
        "execution_completed", "evt_c_ok",
        {"duration_ms": 5, "actions_taken": 2, "actions_denied": 1},
        execution_id="exec_good",
    )
    assert _exporter().export_events([completed, tool, other_run]) == 3
    spans = in_memory_otel.spans.get_finished_spans()
    by_exec = {(s.name, s.attributes.get("wl.execution_id")): s for s in spans}
    bad_root = by_exec[("agent.completed", "exec_bad")]
    for key in ("wl.execution.duration_ms", "wl.execution.actions_taken",
                "wl.execution.actions_denied"):
        assert key not in bad_root.attributes
    assert bad_root.attributes["wl.agent_id"] == "agent-cs"  # the rest is exported
    bad_tool = by_exec[("tool.execute", "exec_bad")]
    assert "wl.tool.duration_ms" not in bad_tool.attributes
    assert bad_tool.attributes["wl.tool.decision"] == "Allow"
    good = by_exec[("agent.completed", "exec_good")]
    assert good.attributes["wl.execution.duration_ms"] == 5
    assert good.attributes["wl.execution.actions_taken"] == 2
    # The whole batch encodes: one bad value never drops the batch.
    encode_spans(spans)
    # No histogram point for the bad duration; the tool call is counted.
    assert _points(in_memory_otel, "wl.tool.duration_ms") == []
    assert len(_points(in_memory_otel, "wl.tool.calls")) == 1


class _Collect(__import__("logging").Handler):
    def __init__(self) -> None:
        super().__init__(level=0)
        self.messages: List[str] = []

    def emit(self, record: Any) -> None:
        self.messages.append(record.getMessage())


def test_the_export_debug_log_never_carries_event_text(in_memory_otel, monkeypatch):
    import logging

    from watchlight_core import otlp

    exporter = _exporter()
    collect = _Collect()
    otlp.logger.addHandler(collect)
    old_level, old_disable = otlp.logger.level, logging.root.manager.disable
    otlp.logger.setLevel(logging.DEBUG)  # clears the level cache
    logging.disable(logging.NOTSET)
    monkeypatch.setattr(otlp.logger, "disabled", False)

    def boom(_event: Any) -> bool:
        raise ValueError("wl-canary-exc " + _FREE_TEXT)

    monkeypatch.setattr(exporter, "_export_one", boom)
    try:
        exporter.export_events([
            _event("wl-canary-type " + _FREE_TEXT, "evt_x1", {}),
            _event("tool_call_observed", "evt_x2", {}),
        ])
    finally:
        otlp.logger.removeHandler(collect)
        otlp.logger.setLevel(old_level)
        logging.disable(old_disable)
    text = "\n".join(collect.messages)
    assert "wl-canary" not in text and "Ignore previous" not in text
    assert "skipped event <other> due to ValueError" in text
    assert "skipped event tool_call_observed due to ValueError" in text
