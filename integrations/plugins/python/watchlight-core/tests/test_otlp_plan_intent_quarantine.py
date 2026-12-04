"""OTLP export of plan, intent and quarantine, against the real OTel SDK
with in-memory exporters.

Every attribute comes from an allow-list: the tests pad each event with
fields that must never leave the process and require the exported keys to
EQUAL the expected set. A canary string in every free-text field must reach
no span, span event, log or metric label.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Set

import pytest

from watchlight_core import AgentQuarantinedError, publish_and_export
from watchlight_core.otlp import OtlpConfig, OtlpProfile, WatchlightOtlpExporter

from .test_otlp_publish_export import (  # noqa: F401 — fixtures
    _Backend,
    _clean_otlp_env,
    _dump,
    _handle,
    _Plugin,
    in_memory_otel,
)

ASYNC_TEST_TIMEOUT_S = 30

_CANARY = "wl-canary-5d1e0b7a-never-exported"
_ENDPOINT = "http://collector.invalid:4318"

#: Every signal carries these (``_common_span_attrs``) for the envelope below.
_COMMON = {
    "wl.agent_id",
    "wl.execution_id",
    "wl.tenant_id",
    "wl.session_id",
    "wl.parent_execution_id",
    "wl.source",
    "wl.authority_class",
}
_COMMON_LABELS = {"tenant_id", "source", "authority_class"}

#: Fields that must never be exported, padded onto every payload.
_PADDING = {
    "rationale": _CANARY,
    "intent_objective": _CANARY,
    "reason": _CANARY,
    "policy_id": _CANARY,
    "anomaly_score": 0.97,
    "threshold": 0.5,
    "contributing_features": [{"name": _CANARY, "value": 1.0, "contribution": 0.9}],
    "scope": {"allowed_tools": [_CANARY]},
    "zz_extra": _CANARY,
}


def _envelope(event_type: str, event_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "event_id": event_id,
        "event_type": event_type,
        "execution_id": "exec_piq",
        "parent_execution_id": "exec_piq_parent",
        "agent_id": "agent-piq",
        "session_id": "ses_piq",
        "tenant_id": "acme",
        "zz_extra": _CANARY,
        "metadata": {
            "source": "testfw.workload",
            "authority_class": "Standard",
            "zz_extra": _CANARY,
            "prompt_summary": _CANARY,
        },
        "payload": {**_PADDING, **payload},
    }


def _started(**payload: Any) -> Dict[str, Any]:
    base = {
        "principal": {"agent_id": "agent-piq"},
        "intent_category": {"custom": _CANARY},
        "intent_provenance": "declared",
        "goal_id": "goal-7f3a",
    }
    base.update(payload)
    return _envelope("execution_started", "evt_piq_start", base)


def _plan(tools: List[str], kind: str = "upfront", event_id: str = "evt_piq_plan") -> Dict[str, Any]:
    return _envelope("plan_observed", event_id, {"intended_tools": tools, "plan_kind": kind})


def _quarantine(model_version: Any = "11111111-2222-3333-4444-555555555555") -> Dict[str, Any]:
    payload: Dict[str, Any] = {}
    if model_version is not None:
        payload["model_version"] = model_version
    return _envelope("execution_quarantined", "evt_piq_quar", payload)


def _exporter(profile: OtlpProfile, floor: str = "info") -> WatchlightOtlpExporter:
    return WatchlightOtlpExporter(
        OtlpConfig(profile=profile, endpoint=_ENDPOINT, governance_anomaly_floor=floor)
    )


def _spans(sink) -> Dict[str, Any]:
    return {s.name: s for s in sink.spans.get_finished_spans()}


def _logs(sink) -> List[Any]:
    return [getattr(item, "log_record", item) for item in sink.logs.get_finished_logs()]


def _metric_points(sink) -> Dict[str, List[Dict[str, Any]]]:
    data = sink.metrics.get_metrics_data()
    out: Dict[str, List[Dict[str, Any]]] = {}
    if data is None:
        return out
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                out.setdefault(metric.name, []).extend(
                    dict(p.attributes or {}) for p in metric.data.data_points
                )
    return out


def _keys(attributes: Any) -> Set[str]:
    return set(dict(attributes or {}))


# ─── 1. Allow-list: exported keys EQUAL the expected set ─────────────


def test_every_signal_exports_exactly_its_allow_list(in_memory_otel):
    exporter = _exporter(OtlpProfile.GOVERNANCE)
    exporter.export_events([_started(), _plan(["search", "fetch"]), _quarantine()])
    # A plan seen while another span is current is still its own span: it
    # never becomes an event on the current span.
    with exporter._tracer.start_as_current_span("outer"):
        exporter.export_events([_plan(["search"], kind="incremental", event_id="evt_piq_plan2")])

    spans = _spans(in_memory_otel)
    assert _keys(spans["agent.started"].attributes) == _COMMON | {
        "wl.intent.category",
        "wl.intent.provenance",
        "wl.goal_id",
    }
    plan_keys = _COMMON | {
        "wl.plan.kind",
        "wl.plan.tool_count",
        "wl.plan.tools",
        "wl.plan.tools_truncated",
    }
    plans = [s for s in in_memory_otel.spans.get_finished_spans() if s.name == "plan.observed"]
    assert len(plans) == 2
    for plan_span in plans:
        assert _keys(plan_span.attributes) == plan_keys
    assert spans["outer"].events == ()
    quarantine_keys = _COMMON | {"wl.quarantine.trigger", "wl.quarantine.severity"}
    assert _keys(spans["agent.quarantine"].attributes) == quarantine_keys

    (log,) = _logs(in_memory_otel)
    assert _keys(log.attributes) == quarantine_keys | {"wl.anomaly.kind", "wl.anomaly.severity"}
    assert str(log.body) == "execution_quarantined"

    points = _metric_points(in_memory_otel)
    assert [set(p) for p in points["wl.quarantine.events"]] == [_COMMON_LABELS | {"trigger"}]
    assert {frozenset(p) for p in points["wl.plan.events"]} == {
        frozenset(_COMMON_LABELS | {"plan_kind"})
    }


def test_the_allow_listed_values(in_memory_otel):
    exporter = _exporter(OtlpProfile.GOVERNANCE)
    exporter.export_events(
        [
            _started(),
            _plan(["search", "fetch", "search"], kind="incremental"),
            _quarantine(model_version=None),
        ]
    )
    spans = _spans(in_memory_otel)
    started = spans["agent.started"].attributes
    assert started["wl.intent.category"] == "custom"
    assert started["wl.intent.provenance"] == "declared"
    assert started["wl.goal_id"] == "goal-7f3a"
    plan = spans["plan.observed"].attributes
    assert plan["wl.plan.kind"] == "incremental"
    assert tuple(plan["wl.plan.tools"]) == ("search", "fetch")  # duplicates collapse, in order
    assert plan["wl.plan.tool_count"] == 3
    assert plan["wl.plan.tools_truncated"] is False
    quarantine = spans["agent.quarantine"]
    assert quarantine.attributes["wl.quarantine.trigger"] == "policy"
    assert quarantine.attributes["wl.quarantine.severity"] == "high"
    assert quarantine.status.status_code.name == "ERROR"
    (log,) = _logs(in_memory_otel)
    assert log.attributes["wl.anomaly.kind"] == "execution_quarantined"
    assert log.attributes["wl.anomaly.severity"] == "high"
    assert log.severity_text == "high"


@pytest.mark.parametrize(
    ("payload", "category", "provenance"),
    [
        ({"intent_category": "research", "intent_provenance": "plugin_derived"}, "research", "plugin_derived"),
        ({"intent_category": "custom:" + _CANARY, "intent_provenance": "nonsense"}, "custom", "unknown"),
        ({"intent_category": _CANARY, "intent_provenance": None}, "unknown", "unknown"),
        ({"intent_category": None, "goal_id": "bad goal " + _CANARY}, "unknown", "declared"),
    ],
)
def test_intent_attributes_are_bounded(in_memory_otel, payload, category, provenance):
    _exporter(OtlpProfile.STANDARD).export_events([_started(**payload)])
    attrs = _spans(in_memory_otel)["agent.started"].attributes
    assert attrs["wl.intent.category"] == category
    assert attrs["wl.intent.provenance"] == provenance
    if "goal_id" in payload:
        assert "wl.goal_id" not in attrs  # not an identifier: not exported
    assert _CANARY not in json.dumps(dict(attrs))


# ─── 2. Canary on every free-text field ──────────────────────────────


def test_the_canary_reaches_no_signal(in_memory_otel):
    long_tool = ("t" + _CANARY.replace("-", "_")) * 6  # about 200 characters: invalid
    assert len(long_tool) > 128
    invalid_tool = "bad tool " + _CANARY
    valid_cut = "x" * 63 + _CANARY.replace("-", "_")  # valid, cut at 64: canary is past the cut
    exporter = _exporter(OtlpProfile.GOVERNANCE)
    exporter.export_events(
        [
            _started(intent_objective=_CANARY, intent_category={"custom": _CANARY}),
            _plan(["search", long_tool, invalid_tool, valid_cut], kind=_CANARY),
            _quarantine(model_version=_CANARY),
        ]
    )
    dumped = _dump(in_memory_otel)
    assert "agent.quarantine" in dumped["spans"] and "plan.observed" in dumped["spans"]
    assert "execution_quarantined" in dumped["logs"]
    assert "wl.plan.events" in dumped["metrics"]
    for kind, text in dumped.items():
        assert _CANARY not in text, f"the canary reached the exported {kind}"
        assert _CANARY.replace("-", "_") not in text, f"the canary reached the exported {kind}"
    plan = _spans(in_memory_otel)["plan.observed"].attributes
    assert tuple(plan["wl.plan.tools"]) == ("search", "x" * 63 + "w")
    assert plan["wl.plan.kind"] == "unknown"
    assert plan["wl.plan.tools_truncated"] is True


# ─── 3. Profiles ─────────────────────────────────────────────────────


def _events() -> List[Dict[str, Any]]:
    return [_started(), _plan(["search"]), _quarantine()]


def test_metrics_profile_exports_counters_only(in_memory_otel):
    exporter = _exporter(OtlpProfile.METRICS)
    assert exporter.export_events(_events()) == 3
    assert in_memory_otel.spans.get_finished_spans() == ()
    assert _logs(in_memory_otel) == []
    points = _metric_points(in_memory_otel)
    assert {"wl.plan.events", "wl.quarantine.events", "wl.lineage.events_published"} <= set(points)


def test_standard_profile_exports_spans_but_no_quarantine_log(in_memory_otel):
    exporter = _exporter(OtlpProfile.STANDARD)
    exporter.export_events(_events())
    with exporter._tracer.start_as_current_span("outer"):
        exporter.export_events([_plan(["fetch"], event_id="evt_piq_plan2")])
    spans = _spans(in_memory_otel)
    assert {"agent.started", "plan.observed", "agent.quarantine", "outer"} <= set(spans)
    assert "wl.intent.category" in spans["agent.started"].attributes
    # The plan is a span of its own, never an event on the current span.
    assert spans["outer"].events == ()
    plans = [s for s in in_memory_otel.spans.get_finished_spans() if s.name == "plan.observed"]
    assert len(plans) == 2
    assert _logs(in_memory_otel) == []
    assert "wl.quarantine.events" in _metric_points(in_memory_otel)


def test_governance_profile_adds_the_log_and_respects_the_floor(in_memory_otel):
    _exporter(OtlpProfile.GOVERNANCE).export_events(_events())
    assert [str(log.body) for log in _logs(in_memory_otel)] == ["execution_quarantined"]


def test_a_critical_floor_suppresses_the_quarantine_log(in_memory_otel):
    _exporter(OtlpProfile.GOVERNANCE, floor="critical").export_events(_events())
    assert _logs(in_memory_otel) == []
    assert "agent.quarantine" in _spans(in_memory_otel)


def test_off_profile_exports_nothing(in_memory_otel):
    exporter = WatchlightOtlpExporter(OtlpConfig())
    assert exporter.export_events(_events()) == 0
    assert in_memory_otel.spans.get_finished_spans() == ()
    assert in_memory_otel.endpoints == {}  # no OTel pipeline was ever built


# ─── 4. Bounds ───────────────────────────────────────────────────────


def test_sixty_four_tools_export_thirty_two(in_memory_otel):
    tools = [f"tool_{i:02d}" for i in range(64)]
    _exporter(OtlpProfile.STANDARD).export_events([_plan(tools)])
    attrs = _spans(in_memory_otel)["plan.observed"].attributes
    assert tuple(attrs["wl.plan.tools"]) == tuple(tools[:32])
    assert attrs["wl.plan.tool_count"] == 64
    assert attrs["wl.plan.tools_truncated"] is True


def test_duplicates_collapse_without_truncation(in_memory_otel):
    _exporter(OtlpProfile.STANDARD).export_events([_plan(["a", "b", "a", "b", "c"])])
    attrs = _spans(in_memory_otel)["plan.observed"].attributes
    assert tuple(attrs["wl.plan.tools"]) == ("a", "b", "c")
    assert attrs["wl.plan.tool_count"] == 5
    assert attrs["wl.plan.tools_truncated"] is False


def test_a_plan_with_no_open_span_becomes_a_short_span(in_memory_otel):
    _exporter(OtlpProfile.STANDARD).export_events([_plan(["search"])])
    spans = _spans(in_memory_otel)
    assert set(spans) == {"plan.observed"}
    assert spans["plan.observed"].events == ()


# ─── 5. End to end through a real run handle ─────────────────────────


@pytest.mark.asyncio
async def test_a_run_handle_exports_its_plan_and_quarantine(in_memory_otel):
    exporter = _exporter(OtlpProfile.GOVERNANCE)
    plugin = _Plugin(exporter)
    plugin.apdp.default_decision = "Quarantine"
    plugin.apdp.quarantine_payload = {
        "reason": "tool_diversity " + _CANARY,
        "anomaly_score": 0.91,
        "contributing_features": [
            {"name": "tool_diversity", "value": 12.0, "baseline_median": 3.0,
             "baseline_p95": 6.0, "contribution": 0.42},
        ],
        "model_version": "11111111-2222-3333-4444-555555555555",
        "policy_id": "forbid-" + _CANARY,
    }
    handle = _handle(plugin, execution_id="exec_e2e")
    await handle.publish_observation(
        "plan_observed",
        payload={"intended_tools": ["search", "fetch"], "plan_kind": "upfront", "rationale": _CANARY},
    )
    with pytest.raises(AgentQuarantinedError):
        await handle.authorize_action("execute", "Tool::search")
    await handle.complete()

    published = [e["event_type"] for e in plugin.apdp.published_events]
    assert "plan_observed" in published and "execution_quarantined" in published
    spans = _spans(in_memory_otel)
    assert {"agent.started", "plan.observed", "agent.quarantine"} <= set(spans)
    assert spans["plan.observed"].attributes["wl.execution_id"] == "exec_e2e"
    assert tuple(spans["plan.observed"].attributes["wl.plan.tools"]) == ("search", "fetch")
    assert spans["agent.quarantine"].attributes["wl.quarantine.trigger"] == "anomaly_model"
    assert spans["agent.quarantine"].attributes["wl.execution_id"] == "exec_e2e"
    assert [str(log.body) for log in _logs(in_memory_otel)] == ["execution_quarantined"]
    for kind, text in _dump(in_memory_otel).items():
        assert _CANARY not in text, f"the canary reached the exported {kind}"


@pytest.mark.asyncio
async def test_the_helper_exports_a_plan_only_when_accepted(in_memory_otel):
    exporter = _exporter(OtlpProfile.STANDARD)
    await publish_and_export(_Backend(False), None, [_plan(["search"])], exporter)
    assert in_memory_otel.spans.get_finished_spans() == ()
    await publish_and_export(_Backend(True), None, [_plan(["search"])], exporter)
    assert set(_spans(in_memory_otel)) == {"plan.observed"}


# ─── 6. Anomaly logs: only well-formed identifiers ───────────────────

_ANOMALY_KINDS = [
    "token.revoked_use_attempt",
    "token.expired_use_attempt",
    "token.tenant_mismatch",
    "token.cross_tenant_session",
    "token.geo_shift",
]
_ANOMALY_IDS = {
    "wl.anomaly.credential_id",
    "wl.anomaly.credential_kind",
    "wl.anomaly.asn",
    "wl.anomaly.prior_asn",
    "wl.anomaly.failure_count",
}


def _record_text(record: Any) -> str:
    to_json = getattr(record, "to_json", None)
    parts = [str(record.body), repr(dict(record.attributes or {})), str(record.severity_text)]
    if callable(to_json):
        parts.append(to_json())
    return "\n".join(parts)


@pytest.mark.parametrize("kind", _ANOMALY_KINDS)
def test_anomaly_log_exports_exactly_its_allow_list(in_memory_otel, kind):
    exporter = _exporter(OtlpProfile.GOVERNANCE, floor="info")
    well_formed = _envelope(
        kind,
        f"evt_anom_ok_{kind}",
        {
            "client_ip": "203.0.113.7",
            "user_agent": _CANARY,
            "credential_id": "6f1c2d3e-4b5a-4c6d-8e7f-0a1b2c3d4e5f",
            "credential_kind": "plugin",
            "asn": 64500,
            "prior_asn": 64501,
            "failure_count": 3,
            "asn_organization": _CANARY,
            "description": _CANARY,
            "zz_unknown_key": _CANARY,
        },
    )
    malformed = [
        _envelope(kind, f"evt_anom_bad_{kind}_{i}", payload)
        for i, payload in enumerate(
            [
                {"client_ip": "203.0.113.8", "credential_id": "a b", "credential_kind": "root",
                 "asn": "AS64500", "prior_asn": -1, "failure_count": "3"},
                {"credential_id": "x" * 129, "credential_kind": "Plugin",
                 "asn": 2**32, "prior_asn": True, "failure_count": -1},
            ]
        )
    ]
    exporter.export_events([well_formed] + malformed)  # never raises

    records = _logs(in_memory_otel)
    assert len(records) == 3
    ok, *bad = records
    # (1) A well-formed payload: exactly the allow-list.
    assert _keys(ok.attributes) == _COMMON | {"wl.anomaly.kind", "wl.anomaly.severity"} | _ANOMALY_IDS
    assert str(ok.body) == kind
    assert ok.attributes["wl.anomaly.credential_kind"] == "plugin"
    assert ok.attributes["wl.anomaly.asn"] == "64500"
    assert ok.attributes["wl.anomaly.prior_asn"] == "64501"
    assert ok.attributes["wl.anomaly.failure_count"] == "3"
    # (2) A malformed payload: those keys are dropped.
    for record in bad:
        assert str(record.body) == kind
        assert _keys(record.attributes) == _COMMON | {"wl.anomaly.kind", "wl.anomaly.severity"}
    # (3) The client IP never, and no canary anywhere.
    for record in records:
        assert "wl.anomaly.client_ip" not in _keys(record.attributes)
        text = _record_text(record)
        assert "203.0.113" not in text
        assert _CANARY not in text


# ─── Anomaly log kinds are a closed set ──────────────────────────────

_AGENT_ANOMALY_KINDS = [
    "agent.goal_drift",
    "agent.behavior_outlier",
    "agent.subagent_intent_drift",
    "agent.plan_act_mismatch",
]

_AGENT_PADDING = {
    "anomaly_score": 0.9,
    "threshold": 0.5,
    "raw_path_length": 7,
    "contributing_features": [{"name": _CANARY, "value": 1.0, "contribution": 0.9}],
    "goal_hash_hex": _CANARY,
    "model_version": _CANARY,
    "planned_tools_at_time": [_CANARY],
    "description": _CANARY,
}


def test_anomaly_log_kinds_are_a_closed_set(in_memory_otel):
    import watchlight_core.otlp as otlp

    # The exportable kinds: the 11 anomaly kinds less the two that are
    # never exported (token.failed_auth.repeated, token.kind_mismatch).
    assert getattr(otlp, "_ANOMALY_LOG_KINDS", None) == frozenset(
        {
            "token.geo_shift",
            "token.revoked_use_attempt",
            "token.expired_use_attempt",
            "token.tenant_mismatch",
            "token.cross_tenant_session",
            "agent.goal_drift",
            "agent.behavior_outlier",
            "agent.subagent_intent_drift",
            "agent.plan_act_mismatch",
        }
    )

    exporter = _exporter(OtlpProfile.GOVERNANCE, floor="info")
    # Each agent kind: one log, body == kind, exactly the allow-list.
    for kind in _AGENT_ANOMALY_KINDS:
        for given, expected in ((None, "warn"), ("high", "high"), ("bogus", "warn")):
            in_memory_otel.logs.clear()
            payload = dict(_AGENT_PADDING)
            if given is not None:
                payload["severity"] = given
            exporter.export_events([_envelope(kind, f"evt_{kind}_{given}", payload)])
            (record,) = _logs(in_memory_otel)
            assert str(record.body) == kind
            assert _keys(record.attributes) == _COMMON | {"wl.anomaly.kind", "wl.anomaly.severity"}
            assert record.attributes["wl.anomaly.kind"] == kind
            assert record.attributes["wl.anomaly.severity"] == expected, (kind, given)
            assert _CANARY not in _record_text(record)

    # These make no log.
    in_memory_otel.logs.clear()
    for i, kind in enumerate(
        [
            "agent.unknown_kind",
            "policy.violation",
            "token.made_up",
            "baseline.integrity_violation",
            "token.failed_auth.repeated",
            "token.kind_mismatch",
        ]
    ):
        exporter.export_events([_envelope(kind, f"evt_none_{i}", dict(_AGENT_PADDING))])
    assert _logs(in_memory_otel) == []
