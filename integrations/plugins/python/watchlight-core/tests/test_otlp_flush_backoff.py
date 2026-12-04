"""A receiver that is down or never answers costs one bounded wait, not
one per run close, and never piles up flush threads.

* At most one flush is in flight per exporter.
* After a flush fails or runs past its bound, closes skip the flush for a
  cool-down (30 s, doubling to 5 min) or until the flush in flight
  succeeds; then flushing resumes.
* The endpoint is checked when the exporter is built.
* The run's exporter is built off the event loop when the run starts.
"""

from __future__ import annotations

import asyncio
import os
import socket
import threading
import time
import warnings
from typing import Any, List

import pytest

from watchlight_core import OtlpConfigurationError
from watchlight_core.otlp import OtlpConfig, OtlpProfile, WatchlightOtlpExporter

from .test_otlp_publish_export import (  # noqa: F401 — fixture
    _clean_otlp_env,
    _handle,
    _Plugin,
    _Recording,
)

ASYNC_TEST_TIMEOUT_S = 120


def _flush_threads(exclude: Any = ()) -> List[threading.Thread]:
    return [
        t
        for t in threading.enumerate()
        if t.name.startswith("watchlight-otlp") and t.is_alive() and t not in exclude
    ]


class _BlackHole:
    """A TCP listener that accepts connections and never answers."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(128)
        self.port = self.sock.getsockname()[1]
        self.conns: List[socket.socket] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        self.sock.settimeout(0.1)
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            self.conns.append(conn)  # held open, never read or answered

    def close(self) -> None:
        self._stop.set()
        for conn in self.conns:
            conn.close()
        self.sock.close()


def _refused_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens: connections are refused
    return port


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


@pytest.fixture(params=["black_hole", "refused"])
def dead_endpoint(request):
    pytest.importorskip("opentelemetry.sdk.trace")
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http")
    if request.param == "black_hole":
        hole = _BlackHole()
        yield f"http://127.0.0.1:{hole.port}"
        hole.close()
    else:
        yield f"http://127.0.0.1:{_refused_port()}"


@pytest.mark.asyncio
async def test_a_dead_receiver_costs_one_close_and_one_thread(dead_endpoint):
    exporter = WatchlightOtlpExporter(
        OtlpConfig(profile=OtlpProfile.STANDARD, endpoint=dead_endpoint)
    )
    earlier = set(_flush_threads())  # another test's exporter may still be flushing
    try:
        latencies: List[float] = []
        most_threads = 0
        for i in range(50):
            handle = _handle(_Plugin(exporter), execution_id=f"exec_dead_{i}")
            started = time.monotonic()
            await handle.complete()
            latencies.append(time.monotonic() - started)
            most_threads = max(most_threads, len(_flush_threads(earlier)))
            if i >= 1:
                assert latencies[-1] < 0.1, f"close {i + 1} waited {latencies[-1]:.2f}s"
        assert latencies[0] < 2.0 + 0.5  # the first close waits at most the bound
        assert most_threads <= 1, f"{most_threads} flush threads were live at once"
        assert len(_flush_threads(earlier)) <= 1
    finally:
        _shutdown(exporter)


# ─── The cool-down, and flushing resuming ────────────────────────────


class _Provider:
    """A provider whose flush answers ``ok``, or blocks until released."""

    def __init__(self, ok: bool = True, block: bool = False) -> None:
        self.ok = ok
        self.release = threading.Event()
        if not block:
            self.release.set()
        self.calls = 0

    def force_flush(self, timeout_millis: int = 0) -> bool:
        self.calls += 1
        self.release.wait(30)
        return self.ok


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _exporter_with(provider: _Provider) -> Any:
    rec = _Recording()
    rec._tracer_provider = provider
    rec._clock = _Clock()
    return rec


def _wait_idle(rec: Any) -> None:
    deadline = time.monotonic() + 5
    while rec._flush_inflight and time.monotonic() < deadline:
        threading.Event().wait(0.01)
    assert not rec._flush_inflight


def test_a_failed_flush_backs_off_then_resumes_when_the_receiver_returns():
    provider = _Provider(ok=False)
    rec = _exporter_with(provider)
    rec._flush_dirty = True
    assert rec.flush(timeout_s=1) is False
    assert provider.calls == 1
    assert rec._flush_retry_at == rec._clock.now + 30

    # During the cool-down every flush is skipped without calling the receiver.
    rec._flush_dirty = True
    for _ in range(10):
        assert rec.flush(timeout_s=1) is False
    assert provider.calls == 1

    # A second failure doubles the cool-down, up to the cap.
    rec._clock.now += 31
    assert rec.flush(timeout_s=1) is False
    assert provider.calls == 2
    assert rec._flush_backoff_s == 60
    for _ in range(10):
        rec._clock.now = rec._flush_retry_at + 1
        rec.flush(timeout_s=1)
    assert rec._flush_backoff_s == WatchlightOtlpExporter.FLUSH_BACKOFF_MAX_S

    # The receiver comes back: after the cool-down the flush runs, succeeds
    # and clears the cool-down, so the next one runs at once.
    provider.ok = True
    rec._clock.now = rec._flush_retry_at + 1
    calls = provider.calls
    assert rec.flush(timeout_s=1) is True
    assert provider.calls == calls + 1
    assert rec._flush_backoff_s == 0 and rec._flush_retry_at == 0
    rec._flush_dirty = True
    assert rec.flush(timeout_s=1) is True
    assert provider.calls == calls + 2


def test_a_timed_out_flush_backs_off_and_its_success_clears_it():
    provider = _Provider(ok=True, block=True)
    rec = _exporter_with(provider)
    rec._flush_dirty = True
    started = time.monotonic()
    assert rec.flush(timeout_s=0.2) is False
    assert time.monotonic() - started < 1.0
    assert rec._flush_retry_at > rec._clock.now  # backing off already

    # In flight: no second thread, no second call.
    rec._flush_dirty = True
    assert rec.flush(timeout_s=0.2) is False
    assert provider.calls == 1
    assert len([t for t in _flush_threads() if t.name == "watchlight-otlp-flush"]) <= 1

    # The receiver answers: the flush in flight succeeds and clears the
    # cool-down, so flushing resumes at once.
    provider.release.set()
    _wait_idle(rec)
    assert rec._flush_retry_at == 0
    assert rec.flush(timeout_s=1) is True
    assert provider.calls == 2


@pytest.mark.asyncio
async def test_run_closes_skip_while_a_flush_is_in_flight():
    provider = _Provider(ok=True, block=True)
    rec = _exporter_with(provider)
    try:
        first = _handle(_Plugin(rec), execution_id="exec_a")
        started = time.monotonic()
        await first.complete()
        assert time.monotonic() - started < 2.0 + 0.5
        for i in range(20):
            h = _handle(_Plugin(rec), execution_id=f"exec_b{i}")
            started = time.monotonic()
            await h.complete()
            assert time.monotonic() - started < 0.1
        assert provider.calls == 1
    finally:
        provider.release.set()
    _wait_idle(rec)


# ─── The endpoint is checked ─────────────────────────────────────────


@pytest.mark.parametrize(
    "endpoint",
    [
        "otel-collector:4318",
        "collector.example/v1/traces",
        "ftp://collector:4318",
        "http://",
        "http://collector:4318/?token=abc",
        "http://collector:4318/#frag",
        "http://collector:4318/V1/traces",
        "http://collector:4318/v1/Metrics",
        "http://user:secret@collector:4318",
        "http://collector:notaport",
    ],
)
def test_a_bad_endpoint_is_refused(endpoint):
    with pytest.raises(OtlpConfigurationError) as excinfo:
        WatchlightOtlpExporter(OtlpConfig(profile=OtlpProfile.METRICS, endpoint=endpoint))
    assert "secret" not in str(excinfo.value) and "abc" not in str(excinfo.value)


@pytest.mark.parametrize(
    "endpoint",
    ["http://collector:4318", "https://otlp.example/base/", "HTTPS://c:4318/v1/traces"],
)
def test_a_good_endpoint_is_accepted(endpoint):
    from watchlight_core.otlp import OtlpProfile as P, _validate_endpoint

    assert _validate_endpoint(endpoint, P.METRICS) == endpoint.strip()


def test_the_export_timeout_is_bounded(monkeypatch):
    monkeypatch.setenv("WL_OTLP_EXPORT_TIMEOUT_SECONDS", "120")
    cfg = OtlpConfig.from_env()
    assert WatchlightOtlpExporter(cfg)._export_timeout_s() == 30.0
    assert OtlpConfig().export_timeout_s == 5.0


# ─── The exporter is built off the event loop ────────────────────────


@pytest.mark.asyncio
async def test_the_run_builds_its_exporter_off_the_loop_when_it_starts(monkeypatch):
    import watchlight_core.run_handle as run_handle_module

    calls: List[str] = []
    original = run_handle_module.run_exporter_for

    def spy(plugin):
        calls.append(threading.current_thread().name)
        return original(plugin)

    monkeypatch.setattr(run_handle_module, "run_exporter_for", spy)
    WatchlightOtlpExporter._reset_from_env()
    plugin = _Plugin()
    handle = _handle(plugin)
    handle._aentered = False
    loop_thread = threading.current_thread().name
    async with handle:
        assert len(calls) == 1
        assert calls[0] != loop_thread
        published = len(plugin.apdp.published_events)
    assert published >= 1
    assert len(calls) == 1  # resolved once, at the start
    await asyncio.sleep(0)


# ─── A forked child does not inherit a flush in flight ───────────────


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_can_flush_while_the_parent_is_flushing():
    provider = _Provider(ok=True, block=True)
    rec = _exporter_with(provider)
    rec._flush_dirty = True
    assert rec._begin_flush(5) is not None
    assert rec._flush_inflight
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # fork with threads running
            pid = os.fork()
        if pid == 0:  # the child
            code = 1
            try:
                ok = not rec._flush_inflight and rec._flush_retry_at == 0
                rec._tracer_provider = _Provider(ok=True)
                rec._flush_dirty = True
                done = rec._begin_flush(5)
                if ok and done is not None and done.wait(5) and done.ok:
                    code = 0
            finally:
                os._exit(code)
        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
        assert rec._flush_inflight  # the parent's flush is untouched
    finally:
        provider.release.set()
    _wait_idle(rec)


# ─── An unusable configuration is recorded once per process ──────────


def test_an_unusable_environment_is_tried_once_per_process(monkeypatch, caplog):
    import logging

    from watchlight_core import otlp as otlp_module

    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")  # and no endpoint
    builds: List[int] = []
    original = WatchlightOtlpExporter.from_env.__func__

    def counting(cls):
        builds.append(1)
        return original(cls)

    monkeypatch.setattr(WatchlightOtlpExporter, "from_env", classmethod(counting))
    caplog.set_level(logging.DEBUG, logger=otlp_module.logger.name)
    for _ in range(5):
        assert otlp_module.run_exporter_for(object()) is None
    assert len(builds) == 1
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    debugs = [r for r in caplog.records if "earlier in this process" in r.getMessage()]
    assert len(errors) == 1
    assert len(debugs) == 4 and all(r.levelno == logging.DEBUG for r in debugs)
    assert otlp_module.env_exporter_built()  # the run start skips the worker thread
    WatchlightOtlpExporter._reset_from_env()
    assert not otlp_module.env_exporter_built()
