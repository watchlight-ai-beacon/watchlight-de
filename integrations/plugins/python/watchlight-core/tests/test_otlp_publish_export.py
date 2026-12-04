"""OTLP export from the run handle: publish first, export only what was
accepted.

Every publish of :class:`BaseRunHandle` goes through
:func:`watchlight_core.otlp.publish_and_export`. These tests prove:

* a batch is exported only when the backend's publish returns ``True``;
  ``False``, a raise or an unknown result exports nothing;
* an exporter that raises or hangs never changes a publish result, an
  authorize result or lineage, and the flush at run close is bounded;
* the exporter dedupes on ``event_id`` (bounded, thread-safe), and an
  event without one is still exported;
* lifecycle events and a deny ``policy_decision_made`` are exported;
* the ``from_env()`` matrix, and that a backend refuses to build on a bad
  ``WL_OTLP_*`` setting;
* with the profile off, OpenTelemetry is never imported;
* the same behaviour under ``InProcessClient`` and ``SidecarBackend``;
* a prompt or tool argument never reaches an exported span, log or metric;
* the langgraph plugin's own export and the handle's never export an
  event twice.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from watchlight_core import BaseRunHandle, OtlpConfigurationError, publish_and_export
from watchlight_core.otlp import (
    OtlpConfig,
    OtlpProfile,
    WatchlightOtlpExporter,
    _signal_endpoint,
    flush_at_run_close,
    run_exporter_for,
)
from watchlight_core import otlp as _otlp_module
from watchlight_core.telemetry import GovernanceTelemetry
from watchlight_core_testing import MockApdpClient, bind_test_run

ASYNC_TEST_TIMEOUT_S = 30

_OTLP_LOGGER = _otlp_module.logger.name

_OTLP_ENV = (
    "WL_OTLP_PROFILE",
    "WL_OTLP_ENDPOINT",
    "WL_OTLP_HEADERS",
    "WL_OTLP_SAMPLE_RATE",
    "WL_OTLP_RESOURCE_ATTRIBUTES",
    "WL_OTLP_GOVERNANCE_ANOMALY_FLOOR",
)


@pytest.fixture(autouse=True)
def _clean_otlp_env(monkeypatch):
    for name in _OTLP_ENV:
        monkeypatch.delenv(name, raising=False)
    WatchlightOtlpExporter._reset_from_env()
    yield
    WatchlightOtlpExporter._reset_from_env()


# ─── Doubles ─────────────────────────────────────────────────────────


class _Recording(WatchlightOtlpExporter):
    """An enabled exporter that records each redacted event it would turn
    into a signal, after the real dedupe and redaction. No OTel SDK."""

    def __init__(self) -> None:
        super().__init__(
            OtlpConfig(profile=OtlpProfile.STANDARD, endpoint="http://collector.invalid:4318")
        )
        self.exported: List[Dict[str, Any]] = []
        self._record_lock = threading.Lock()

    def _init_otel_sdk(self) -> None:  # no SDK, no network
        return None

    def _export_one(self, event: Dict[str, Any]) -> bool:
        with self._record_lock:
            self.exported.append(event)
        return True

    def types(self) -> List[str]:
        return [e.get("event_type") for e in self.exported]


class _Raising(WatchlightOtlpExporter):
    def __init__(self) -> None:
        super().__init__(OtlpConfig())
        self.calls = 0

    def export_events(self, events):  # type: ignore[override]
        self.calls += 1
        raise RuntimeError("exporter is broken")


class _Backend:
    """A backend whose publish answers with ``result`` (or raises it)."""

    def __init__(self, result: Any) -> None:
        self.result = result
        self.batches: List[List[Dict[str, Any]]] = []

    async def publish_events(self, run, events):
        self.batches.append(list(events))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class _Plugin(GovernanceTelemetry):
    def __init__(self, exporter: Optional[WatchlightOtlpExporter] = None) -> None:
        super().__init__()
        self.apdp = MockApdpClient()
        self.tenant_id = "tenant-acme"
        self.log_decisions = False
        self.kill_signal_registry = None
        if exporter is not None:
            self.otlp_exporter = exporter


class _Handle(BaseRunHandle):
    _observation_source = "testfw.workload"


def _handle(plugin: _Plugin, execution_id: str = "exec_otlp_root") -> _Handle:
    handle = bind_test_run(
        _Handle(
            plugin=plugin,
            agent_uuid="agent-uuid-otlp",
            session_id="ses_otlp_001",
            execution_id=execution_id,
        ),
        "sst_otlp.sig",
    )
    handle._aentered = True
    return handle


def _event(event_type: str = "execution_started", event_id: Optional[str] = "evt_1") -> Dict[str, Any]:
    event: Dict[str, Any] = {
        "event_type": event_type,
        "execution_id": "exec_x",
        "agent_id": "agent-x",
        "payload": {},
        "metadata": {"source": "testfw.workload"},
    }
    if event_id is not None:
        event["event_id"] = event_id
    return event


_DENY_PAYLOAD = {
    "principal": 'Agent::"agent-uuid-otlp"',
    "action": "execute",
    "resource": 'Tool::"shell"',
    "decision": "Deny",
    "reason": "denied by policy",
}


# ─── publish_and_export: export only on a True publish ──────────────


@pytest.mark.asyncio
async def test_export_happens_only_when_the_publish_returns_true():
    rec = _Recording()
    backend = _Backend(True)
    assert await publish_and_export(backend, None, [_event()], rec) is True
    assert rec.types() == ["execution_started"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [False, None, 1, "ok", {"accepted": 1}, MagicMock()],
    ids=["false", "none", "one", "string", "dict", "mock"],
)
async def test_a_refused_or_unknown_publish_exports_nothing(result):
    """``False`` is a refusal; anything that is not exactly ``True`` is an
    unknown outcome. Neither exports, and the result comes back as is."""
    rec = _Recording()
    out = await publish_and_export(_Backend(result), None, [_event()], rec)
    assert out is result
    assert rec.exported == []


@pytest.mark.asyncio
async def test_a_publish_that_raises_propagates_and_exports_nothing():
    rec = _Recording()
    with pytest.raises(ConnectionError):
        await publish_and_export(_Backend(ConnectionError("down")), None, [_event()], rec)
    assert rec.exported == []


@pytest.mark.asyncio
async def test_an_exporter_that_raises_leaves_the_result_unchanged():
    raising = _Raising()
    backend = _Backend(True)
    assert await publish_and_export(backend, None, [_event()], raising) is True
    assert raising.calls == 1
    assert len(backend.batches) == 1


@pytest.mark.asyncio
async def test_no_exporter_publishes_as_before():
    backend = _Backend(True)
    assert await publish_and_export(backend, None, [_event()], None) is True
    assert len(backend.batches) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [True, False])
async def test_the_decorator_exports_only_what_the_server_accepted(accepted):
    from watchlight_core import watchlight

    rec = _Recording()
    backend = _Backend(accepted)

    @watchlight(agent_id="agent-deco", apdp_client=backend, otlp_exporter=rec)
    async def work() -> str:
        return "done"

    assert await work() == "done"
    assert len(backend.batches) == 2
    assert rec.types() == (["execution_started", "execution_completed"] if accepted else [])


# ─── Dedupe on event_id ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_same_event_id_is_exported_once():
    rec = _Recording()
    backend = _Backend(True)
    batch = [_event("execution_started", "evt_dup"), _event("execution_completed", "evt_other")]
    await publish_and_export(backend, None, batch, rec)
    await publish_and_export(backend, None, batch, rec)
    rec.export_events([_event("execution_started", "evt_dup")])
    assert sorted(e["event_id"] for e in rec.exported) == ["evt_dup", "evt_other"]


def test_an_event_without_an_event_id_is_always_exported():
    rec = _Recording()
    rec.export_events([_event(event_id=None), _event(event_id=None)])
    rec.export_events([_event(event_id="")])
    assert len(rec.exported) == 3


def test_the_dedupe_memory_is_bounded():
    class _Small(_Recording):
        DEDUPE_CAPACITY = 2

    rec = _Small()
    for eid in ("a", "b", "c"):
        rec.export_events([_event(event_id=eid)])
    assert len(rec._seen) == 2
    # "a" was evicted (least recently seen), so it is exported again;
    # "c" is still remembered.
    rec.export_events([_event(event_id="a"), _event(event_id="c")])
    assert [e["event_id"] for e in rec.exported] == ["a", "b", "c", "a"]


def test_the_dedupe_is_thread_safe():
    rec = _Recording()
    batch = [_event(event_id=f"evt_{i}") for i in range(300)]
    start = threading.Barrier(8)

    def worker():
        start.wait()
        rec.export_events(batch)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ids = [e["event_id"] for e in rec.exported]
    assert sorted(ids) == sorted(f"evt_{i}" for i in range(300))


# ─── The run handle: every publish site exports ──────────────────────


@pytest.mark.asyncio
async def test_lifecycle_and_deny_events_are_exported_from_the_handle():
    rec = _Recording()
    plugin = _Plugin(rec)
    handle = _handle(plugin)
    await handle.publish_observation("policy_decision_made", payload=dict(_DENY_PAYLOAD))
    await handle.complete()

    published = [e["event_type"] for e in plugin.apdp.published_events]
    assert published == ["execution_started", "policy_decision_made", "execution_completed"]
    assert rec.types() == published
    deny = rec.exported[1]
    assert deny["payload"]["decision"] == "Deny"
    # The export is the published event, redacted (same event_id).
    assert [e["event_id"] for e in rec.exported] == [
        e["event_id"] for e in plugin.apdp.published_events
    ]


@pytest.mark.asyncio
async def test_terminate_exports_execution_failed():
    rec = _Recording()
    plugin = _Plugin(rec)
    handle = _handle(plugin)
    await handle.terminate(reason="run_failed: KeyError")
    assert rec.types() == ["execution_failed"]


@pytest.mark.asyncio
async def test_a_refused_publish_from_the_handle_is_not_exported():
    rec = _Recording()
    plugin = _Plugin(rec)
    handle = _handle(plugin)

    async def refuse(run, events):
        return False

    plugin.apdp.publish_events = refuse
    await handle.complete()  # the lifecycle emit fails; close still completes
    assert rec.exported == []


@pytest.mark.asyncio
async def test_a_raising_exporter_changes_no_handle_outcome():
    """The same run with a raising exporter and with none: the same
    authorize result, the same published lineage, the same close."""

    async def run_once(exporter):
        plugin = _Plugin(exporter)
        handle = _handle(plugin)
        decision = await handle.authorize_action("execute", "noop")
        await handle.publish_observation("policy_decision_made", payload=dict(_DENY_PAYLOAD))
        await handle.complete()
        return decision, [e["event_type"] for e in plugin.apdp.published_events], handle._completed

    raising = _Raising()
    with_raising = await run_once(raising)
    baseline = await run_once(None)
    assert with_raising == baseline
    assert raising.calls == len(with_raising[1])


@pytest.mark.asyncio
async def test_the_plugin_otlp_attribute_is_shared_with_the_handle():
    """Some plugins keep their exporter as ``plugin.otlp``. The handle uses
    that exporter too, so the two share one dedupe memory."""
    rec = _Recording()
    plugin = _Plugin()
    plugin.otlp = rec
    assert run_exporter_for(plugin) is rec
    plugin.otlp_exporter = other = _Recording()
    assert run_exporter_for(plugin) is other
    # Anything that is not an exporter is ignored.
    assert run_exporter_for(MagicMock()) is WatchlightOtlpExporter.from_env()


# ─── from_env() ──────────────────────────────────────────────────────


def test_from_env_unset_is_off():
    exporter = WatchlightOtlpExporter.from_env()
    assert exporter.enabled is False
    assert exporter.export_events([_event()]) == 0
    assert exporter.flush() is True


def test_from_env_is_one_exporter_per_process():
    first = WatchlightOtlpExporter.from_env()
    assert WatchlightOtlpExporter.from_env() is first

    WatchlightOtlpExporter._reset_from_env()
    seen: List[WatchlightOtlpExporter] = []
    start = threading.Barrier(8)

    def worker():
        start.wait()
        seen.append(WatchlightOtlpExporter.from_env())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({id(e) for e in seen}) == 1


def test_from_env_profile_without_endpoint_raises(monkeypatch):
    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    with pytest.raises(OtlpConfigurationError, match="WL_OTLP_ENDPOINT"):
        WatchlightOtlpExporter.from_env()
    # Nothing was cached: it raises again.
    with pytest.raises(OtlpConfigurationError):
        WatchlightOtlpExporter.from_env()
    assert issubclass(OtlpConfigurationError, ValueError)


def test_explicit_profile_without_endpoint_raises():
    with pytest.raises(OtlpConfigurationError):
        WatchlightOtlpExporter(OtlpConfig(profile=OtlpProfile.METRICS))


def test_from_env_profile_without_the_extra_raises(monkeypatch):
    """Simulate a missing ``[otlp]`` extra: the exporter's import fails."""
    monkeypatch.setenv("WL_OTLP_PROFILE", "metrics")
    monkeypatch.setenv("WL_OTLP_ENDPOINT", "http://collector.invalid:4318")
    for name in (
        "opentelemetry.exporter.otlp.proto.http.metric_exporter",
        "opentelemetry.exporter.otlp.proto.http.trace_exporter",
    ):
        monkeypatch.setitem(sys.modules, name, None)
    with pytest.raises(ImportError, match=r"watchlight-agent-sdk\[otlp\]"):
        WatchlightOtlpExporter.from_env()


def test_a_backend_refuses_to_build_on_a_bad_otlp_setting(monkeypatch):
    """The misconfiguration fails when the backend (so the plugin) is
    built, before any run."""
    from watchlight_core import ApdpClient, SidecarBackend

    monkeypatch.setenv("WL_OTLP_PROFILE", "governance")
    with pytest.raises(OtlpConfigurationError):
        ApdpClient("http://localhost:8081", auto_probe=False)
    with pytest.raises(OtlpConfigurationError):
        SidecarBackend(socket_path="/nonexistent/wl.sock")


def test_a_misconfiguration_found_in_a_run_turns_export_off_not_governance(monkeypatch, caplog):
    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    with caplog.at_level("ERROR", logger=_OTLP_LOGGER):
        assert run_exporter_for(_Plugin()) is None
    assert any("Governance is not affected" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_run_with_a_bad_otlp_setting_still_governs(monkeypatch):
    plugin = _Plugin()  # MockApdpClient: no environment check of its own
    plugin.apdp.default_decision = "Allow"
    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    handle = _handle(plugin)
    decision = await handle.authorize_action("execute", "noop")
    await handle.complete()
    assert decision is True
    assert [e["event_type"] for e in plugin.apdp.published_events] == [
        "execution_started",
        "execution_completed",
    ]


def test_headers_never_appear_in_the_config_repr():
    cfg = OtlpConfig(
        profile=OtlpProfile.STANDARD,
        endpoint="http://c:4318",
        headers={"x-api-key": "header-secret-value"},
    )
    assert "header-secret-value" not in repr(cfg)


def test_a_malformed_header_entry_is_never_logged(monkeypatch, caplog):
    monkeypatch.setenv("WL_OTLP_HEADERS", "Bearer header-secret-value,k=v")
    with caplog.at_level("DEBUG", logger=_OTLP_LOGGER):
        cfg = OtlpConfig.from_env()
    assert cfg.headers == {"k": "v"}
    assert "header-secret-value" not in caplog.text


@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        ("http://c:4318", "http://c:4318/v1/traces"),
        ("http://c:4318/", "http://c:4318/v1/traces"),
        ("https://c.example/otlp", "https://c.example/otlp/v1/traces"),
        ("http://c:4318/v1/traces", "http://c:4318/v1/traces"),
        ("http://c:4318/v1/metrics", "http://c:4318/v1/traces"),
    ],
)
def test_each_signal_goes_to_its_own_path(endpoint, expected):
    assert _signal_endpoint(endpoint, "traces") == expected
    assert _signal_endpoint(endpoint, "logs").endswith("/v1/logs")


# ─── Profile OFF never imports OpenTelemetry ─────────────────────────

_OFF_NEVER_IMPORTS_OTEL = r"""
import asyncio, os, sys
for name in list(os.environ):
    if name.startswith("WL_OTLP_"):
        del os.environ[name]
import watchlight_core
from watchlight_core import ApdpClient, WatchlightOtlpExporter, publish_and_export
from watchlight_core.otlp import flush_at_run_close, run_exporter_for

class Backend:
    async def publish_events(self, run, events):
        return True

async def main():
    ApdpClient("http://localhost:8081", auto_probe=False)
    exporter = WatchlightOtlpExporter.from_env()
    assert exporter.enabled is False
    assert run_exporter_for(object()) is exporter
    event = {"event_type": "execution_started", "event_id": "evt_1", "payload": {}}
    assert await publish_and_export(Backend(), None, [event], exporter) is True
    exporter.flush()
    await flush_at_run_close(exporter)

asyncio.run(main())
print("CORE:" + watchlight_core.__file__)
loaded = sorted(m for m in sys.modules if m == "opentelemetry" or m.startswith("opentelemetry."))
print("LOADED:" + ",".join(loaded))
"""


def test_profile_off_never_imports_opentelemetry():
    env = {k: v for k, v in os.environ.items() if not k.startswith("WL_OTLP_")}
    # Another installed package can load OpenTelemetry through pydantic's
    # plugin entry points; this test is about watchlight_core alone.
    env["PYDANTIC_DISABLE_PLUGINS"] = "__all__"
    # The child imports the watchlight_core under test, whatever else the
    # interpreter's environment points at.
    import watchlight_core

    package_root = str(Path(watchlight_core.__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (package_root, env.get("PYTHONPATH", "")) if p
    )
    # nosemgrep: community.python.lang.security.audit.dangerous-subprocess-use-audit runs this interpreter on a constant script, no outside input
    out = subprocess.run(
        [sys.executable, "-c", _OFF_NEVER_IMPORTS_OTEL],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    assert "CORE:" + str(Path(watchlight_core.__file__)) in out.stdout, out.stdout
    assert out.stdout.rstrip().endswith("LOADED:"), out.stdout


# ─── Backends: InProcessClient and SidecarBackend ────────────────────


@pytest.mark.asyncio
async def test_in_process_client_exports_only_what_it_accepts(tmp_path):
    pytest.importorskip("watchlight_engine")
    from watchlight_core import InProcessClient

    client = InProcessClient(
        [{"name": "admin-all", "code": 'permit(principal == User::"admin", action, resource);'}],
        audit_path=str(tmp_path / "audit.jsonl"),
    )
    rec = _Recording()
    session = await client.create_session(agent_id="admin")
    assert await publish_and_export(client, session.run, [_event(event_id="evt_ok")], rec) is True
    # An unknown run is refused: nothing is exported.
    assert await publish_and_export(client, "run-unknown", [_event(event_id="evt_no")], rec) is False
    assert [e["event_id"] for e in rec.exported] == ["evt_ok"]


@pytest.mark.asyncio
async def test_sidecar_backend_exports_only_what_it_accepts():
    from watchlight_core.sidecar_backend import SidecarBackend

    from .wl_local_standin import StandInConnector

    base = Path(tempfile.mkdtemp(prefix="wlo", dir="/tmp"))
    connector = await StandInConnector(base, "unix").start()
    backend = SidecarBackend(socket_path=connector.socket_path)
    try:
        info = await backend.create_session("agent-1")
        rec = _Recording()
        assert await publish_and_export(backend, info.run, [_event(event_id="evt_ok")], rec) is True
        # No run, and an event over the frame limit: refused, not exported.
        assert await publish_and_export(backend, None, [_event(event_id="evt_norun")], rec) is False
        big = _event(event_id="evt_big")
        big["payload"] = {"blob": "x" * (2 * 1024 * 1024)}
        assert await publish_and_export(backend, info.run, [big], rec) is False
        assert [e["event_id"] for e in rec.exported] == ["evt_ok"]
    finally:
        await backend.close()
        await connector.stop()
        shutil.rmtree(base, ignore_errors=True)


# ─── Flush is bounded ────────────────────────────────────────────────


class _HangingProvider:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.calls = 0

    def force_flush(self, timeout_millis: int = 0) -> bool:
        self.calls += 1
        self.release.wait(30)
        return True


def test_flush_is_bounded_and_never_raises():
    rec = _Recording()
    hang = _HangingProvider()
    rec._tracer_provider = hang

    class _Boom:
        def force_flush(self, timeout_millis: int = 0) -> bool:
            raise RuntimeError("receiver down")

    rec._meter_provider = _Boom()
    rec._flush_dirty = True
    started = time.monotonic()
    try:
        assert rec.flush(timeout_s=0.2) is False
    finally:
        hang.release.set()
    assert time.monotonic() - started < 2.0

    rec._tracer_provider = None
    rec._flush_retry_at = 0.0  # past the cool-down
    rec._flush_dirty = True
    deadline = time.monotonic() + 5
    while rec._flush_inflight and time.monotonic() < deadline:
        threading.Event().wait(0.01)
    assert rec.flush(timeout_s=0.2) is False  # the raising provider reports, never raises


def test_flush_with_nothing_exported_does_nothing():
    rec = _Recording()
    hang = _HangingProvider()
    rec._tracer_provider = hang
    assert rec.flush(timeout_s=0.2) is True
    assert hang.calls == 0


@pytest.mark.asyncio
async def test_run_close_flush_is_bounded_and_changes_nothing():
    rec = _Recording()
    hang = _HangingProvider()
    rec._tracer_provider = hang
    plugin = _Plugin(rec)
    handle = _handle(plugin)
    started = time.monotonic()
    try:
        await handle.complete()
        await handle.complete()  # idempotent: one flush per run close
        assert time.monotonic() - started < 2.0 + 1.0
    finally:
        hang.release.set()
    assert handle._completed is True
    assert rec.types() == ["execution_completed"]
    assert hang.calls == 1


@pytest.mark.asyncio
async def test_a_disabled_exporter_is_never_flushed():
    class _Off(WatchlightOtlpExporter):
        flushed = False

        def _begin_flush(self, timeout_s, on_done=None):
            type(self).flushed = True
            return None

    await flush_at_run_close(_Off(OtlpConfig()))
    assert _Off.flushed is False


# ─── The real OTel SDK, in memory: redaction canary and signals ──────


@pytest.fixture
def in_memory_otel(monkeypatch):
    """Route the exporter's OTLP/HTTP exporters to the OTel SDK's in-memory
    exporters, with synchronous processors: no network, no timing."""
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
        metrics=metrics_export.InMemoryMetricReader(),
        logs=(
            getattr(logs_export, "InMemoryLogRecordExporter", None)
            or logs_export.InMemoryLogExporter
        )(),
        endpoints={},
        headers={},
    )

    def factory(signal: str, target: Any):
        def make(endpoint=None, headers=None, **_kw):
            sink.endpoints[signal] = endpoint
            sink.headers[signal] = headers
            return target

        return make

    monkeypatch.setattr(http_trace, "OTLPSpanExporter", factory("traces", sink.spans))
    monkeypatch.setattr(http_metric, "OTLPMetricExporter", factory("metrics", object()))
    monkeypatch.setattr(http_log, "OTLPLogExporter", factory("logs", sink.logs))
    monkeypatch.setattr(trace_export, "BatchSpanProcessor", trace_export.SimpleSpanProcessor)
    monkeypatch.setattr(metrics_export, "PeriodicExportingMetricReader", lambda _exporter: sink.metrics)
    monkeypatch.setattr(logs_export, "BatchLogRecordProcessor", logs_export.SimpleLogRecordProcessor)
    return sink


def _dump(sink) -> Dict[str, str]:
    """Everything the in-memory receivers got, as text."""
    spans = [s.to_json() for s in sink.spans.get_finished_spans()]
    logs = []
    for item in sink.logs.get_finished_logs():
        record = getattr(item, "log_record", item)
        to_json = getattr(record, "to_json", None)
        logs.append(
            to_json()
            if callable(to_json)
            else json.dumps({"body": str(record.body), "attributes": dict(record.attributes or {})})
        )
    data = sink.metrics.get_metrics_data()
    metrics = data.to_json() if data is not None else ""
    return {"spans": "\n".join(spans), "logs": "\n".join(logs), "metrics": metrics}


_CANARY = "wl-canary-7f3a91d2-secret-prompt"
_TOOL_CANARY = "wl-canary-0c55e8b4-tool-argument"


def _canary_events() -> List[Dict[str, Any]]:
    envelope = {"execution_id": "exec_canary", "agent_id": "agent-canary", "tenant_id": "acme"}
    leaky_metadata = {
        "source": "testfw.workload",
        "prompt_summary": _CANARY,
        "prompts": [_CANARY],
        "messages": [{"role": "user", "content": _CANARY}],
        "input_str": _CANARY,
    }
    return [
        {
            **envelope,
            "event_id": "evt_c1",
            "event_type": "execution_started",
            "metadata": dict(leaky_metadata),
            "payload": {"intent_objective": _CANARY, "prompts": [_CANARY]},
        },
        {
            **envelope,
            "event_id": "evt_c2",
            "event_type": "tool_call_observed",
            "metadata": dict(leaky_metadata),
            "payload": {
                "tool": {"endpoint": "tool://shell"},
                "action": {"action": "run"},
                "decision": "Allow",
                "tool_args": {"cmd": _TOOL_CANARY},
                "tool_input": _TOOL_CANARY,
                "input_summary": _TOOL_CANARY,
                "input_str": _TOOL_CANARY,
            },
        },
        {
            **envelope,
            "event_id": "evt_c3",
            "event_type": "api_request_observed",
            "metadata": {**leaky_metadata, "model": "model-x"},
            "payload": {
                "resource": {"endpoint": "https://llm.example/v1"},
                "method": "POST",
                "path": "/v1/messages",
                "prompts": [_CANARY],
                "messages": [{"role": "user", "content": _CANARY}],
                "prompt_summary": _CANARY,
            },
        },
        {
            **envelope,
            "event_id": "evt_c4",
            "event_type": "policy_decision_made",
            "metadata": dict(leaky_metadata),
            "payload": {
                **_DENY_PAYLOAD,
                "rationale": _CANARY,
                "tool_args": {"cmd": _TOOL_CANARY},
                "policies_matched": ["policy-internal-id"],
            },
        },
        {
            **envelope,
            "event_id": "evt_c5",
            "event_type": "token.revoked_use_attempt",
            "metadata": dict(leaky_metadata),
            "payload": {"severity": "high", "log": _CANARY, "outcome": _CANARY},
        },
        {
            **envelope,
            "event_id": "evt_c6",
            "event_type": "execution_completed",
            "metadata": dict(leaky_metadata),
            "payload": {"duration_ms": 5, "actions_taken": 1, "outcome": _CANARY},
        },
    ]


@pytest.mark.asyncio
async def test_a_prompt_or_tool_argument_never_reaches_any_signal(in_memory_otel):
    exporter = WatchlightOtlpExporter(
        OtlpConfig(
            profile=OtlpProfile.GOVERNANCE,
            endpoint="http://collector.invalid:4318",
            headers={"x-api-key": "k"},
        )
    )
    # Through the helper, as a run handle publishes.
    assert await publish_and_export(_Backend(True), None, _canary_events(), exporter) is True
    # And through a real handle, with a prompt in caller metadata.
    plugin = _Plugin(exporter)
    handle = _handle(plugin, execution_id="exec_canary_handle")
    await handle.publish_observation(
        "policy_decision_made",
        payload=dict(_DENY_PAYLOAD),
        extra_metadata={"prompt_summary": _CANARY, "input_str": _TOOL_CANARY},
    )
    await handle.complete()

    dumped = _dump(in_memory_otel)
    # Positive controls: each signal kind was exported, with the run's ids.
    assert "exec_canary" in dumped["spans"] and "exec_canary_handle" in dumped["spans"]
    assert "token.revoked_use_attempt" in dumped["logs"]
    assert "wl.authz.requests" in dumped["metrics"]
    for kind, text in dumped.items():
        assert _CANARY not in text, f"a prompt reached the exported {kind}"
        assert _TOOL_CANARY not in text, f"a tool argument reached the exported {kind}"
        assert "policy-internal-id" not in text, f"policy internals reached the exported {kind}"
    # The redaction never touched what lineage got.
    assert any(
        (e.get("metadata") or {}).get("prompt_summary") == _CANARY
        for e in plugin.apdp.published_events
    )


@pytest.mark.asyncio
async def test_lifecycle_and_a_deny_become_spans_and_metrics(in_memory_otel):
    exporter = WatchlightOtlpExporter(
        OtlpConfig(profile=OtlpProfile.STANDARD, endpoint="http://collector.invalid:4318/")
    )
    plugin = _Plugin(exporter)
    handle = _handle(plugin, execution_id="exec_deny")
    await handle.publish_observation("policy_decision_made", payload=dict(_DENY_PAYLOAD))
    await handle.terminate(reason="policy_terminate: denied")

    spans = {s.name: s for s in in_memory_otel.spans.get_finished_spans()}
    assert {"agent.started", "policy.decision", "agent.failed"} <= set(spans)
    decision = spans["policy.decision"]
    assert decision.attributes["wl.policy.decision"] == "Deny"
    assert decision.attributes["wl.execution_id"] == "exec_deny"
    metrics = _dump(in_memory_otel)["metrics"]
    # A policy_decision_made is a span, not a count: wl.authz.requests is
    # fed by the tool and model calls that carry the decision.
    assert '"decision": "Deny"' not in metrics
    assert "wl.authz.requests" not in metrics
    assert '"type": "execution_failed"' in metrics
    # Every signal went to its own path under the one endpoint.
    assert in_memory_otel.endpoints == {
        "traces": "http://collector.invalid:4318/v1/traces",
        "metrics": "http://collector.invalid:4318/v1/metrics",
    }


@pytest.mark.asyncio
async def test_from_env_builds_a_working_exporter(in_memory_otel, monkeypatch):
    monkeypatch.setenv("WL_OTLP_PROFILE", "governance")
    monkeypatch.setenv("WL_OTLP_ENDPOINT", "https://otlp.example:4318")
    monkeypatch.setenv("WL_OTLP_HEADERS", "x-api-key=receiver-key")
    exporter = WatchlightOtlpExporter.from_env()
    assert exporter.enabled is True
    assert in_memory_otel.endpoints["logs"] == "https://otlp.example:4318/v1/logs"
    assert in_memory_otel.headers["traces"] == {"x-api-key": "receiver-key"}
    # A run whose plugin passes no exporter exports through it.
    plugin = _Plugin()
    handle = _handle(plugin, execution_id="exec_env")
    await handle.complete()
    assert "exec_env" in _dump(in_memory_otel)["spans"]
    assert exporter.flush(timeout_s=1) is True


# ─── langgraph: the plugin's export and the handle's never double up ─


@pytest.mark.asyncio
async def test_langgraph_events_are_never_exported_twice():
    pytest.importorskip("watchlight_langgraph")
    from watchlight_langgraph import WatchlightLangGraphPlugin

    rec = _Recording()
    plugin = WatchlightLangGraphPlugin(apdp_url="http://localhost")
    plugin.apdp = MockApdpClient()
    plugin.apdp.known_agents["lg-agent"] = "11111111-1111-4111-8111-aaaaaaaaaaaa"
    # The same exporter on the plugin (the handle's) and on the callback
    # handler (the plugin's own export path).
    plugin.otlp_exporter = rec
    handle = await plugin.start_run("lg-agent")
    async with handle:
        handler = handle.callback_handler(otlp_exporter=rec)
        handler.on_chain_start(serialized={"name": "agent"}, inputs={}, run_id="r1")
        handler.on_chain_end(outputs={}, run_id="r1")
        await handler.flush()
        # A second flush of the same batch (a retry path) re-exports nothing.
        rec.export_events(list(plugin.apdp.published_events))

    published = plugin.apdp.published_events
    exported_ids = [e["event_id"] for e in rec.exported]
    assert len(exported_ids) == len(set(exported_ids)), "an event was exported twice"
    # Both paths were live: every published event was exported once.
    assert sorted(exported_ids) == sorted(e["event_id"] for e in published)
    assert "execution_completed" in rec.types()
