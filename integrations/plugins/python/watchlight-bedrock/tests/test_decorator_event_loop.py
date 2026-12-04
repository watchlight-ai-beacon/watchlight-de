"""The decorator's event loop, against a real keep-alive HTTP server.

``watchlight_bedrock_action`` is synchronous and the plugin is async. Every
step of a decorated invocation (opening the run, the decision, closing the
run) runs on one event loop per process, owned by a daemon thread, so the
cached plugin's HTTP client and its pooled keep-alive connections stay
usable across invocations. These tests use the real ``ApdpClient`` (no
mocks) against a local HTTP/1.1 server that keeps connections open.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import select
import signal
import threading
import time
import uuid
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from watchlight_core import _wire

from watchlight_bedrock import watchlight_bedrock_action
from watchlight_bedrock import plugin as plugin_module

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

_CRED_ENV = (
    "WATCHLIGHT_PLUGIN_TOKEN",
    "WATCHLIGHT_APDP_TOKEN",
    "WL_APDP_BEARER",
    "WL_STAGING_APDP_TOKEN",
    "WATCHLIGHT_TENANT_ID",
    "WATCHLIGHT_CREDENTIAL_FILE",
    "WATCHLIGHT_CREDENTIAL_AWS_SECRET_ID",
)

ALLOWED = ("tools/allowed", "tools/denied")


def _event(api_path: str = "/allowed") -> dict:
    return {
        "messageVersion": "1.0",
        "agent": {"id": "AGENT12345", "name": "research", "alias": "ALIAS12345"},
        "actionGroup": "tools",
        "apiPath": api_path,
        "httpMethod": "GET",
        "parameters": [],
        "sessionId": "bedrock-session",
    }


class _Context:
    """A Lambda context whose remaining time is fixed."""

    def __init__(self, remaining_ms: int) -> None:
        self._remaining_ms = remaining_ms

    def get_remaining_time_in_millis(self) -> int:
        return self._remaining_ms


class _LambdaContext:
    """A Lambda context whose remaining time runs down with the clock, as
    the real one does."""

    def __init__(self, budget_ms: int) -> None:
        self._deadline = time.monotonic() + budget_ms / 1000.0

    def get_remaining_time_in_millis(self) -> int:
        return max(0, int((self._deadline - time.monotonic()) * 1000))


class KeepAliveServer:
    """A loopback HTTP/1.1 server that keeps connections open and answers
    the requests ``ApdpClient`` makes for a decorated invocation.

    It records ``(connection, method, path)`` for every request. The
    decision is Allow unless the authorize body names an action ending in
    ``/denied``. ``stall_authorize`` makes ``/authorize`` wait until the
    test ends.
    """

    def __init__(self) -> None:
        self.requests: list = []
        self.event_types: list = []
        self.stall_authorize = False
        self.stall_complete = False
        self.release_complete = threading.Event()
        self.stalled = threading.Event()
        self.release = threading.Event()
        self.agent_id = str(uuid.uuid4())
        self._lock = threading.Lock()
        server = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                with server._lock:
                    server.requests.append((self.client_address, self.command, self.path))
                out = server.answer(self.path, body)
                payload = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_PUT = do_DELETE = _answer

            def log_message(self, *args):  # keep the test output quiet
                pass

        class _Server(ThreadingHTTPServer):
            # Room for every concurrent connect of the thread test (the
            # default backlog of 5 refuses some on macOS).
            request_queue_size = 64

        self.httpd = _Server(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def answer(self, path: str, body: bytes) -> dict:
        if path == "/health":
            return {"auth": "ok"}
        if path == "/agents/resolve":
            return {"id": self.agent_id, "slug": "research-agent"}
        if path == "/sessions":
            sid = str(uuid.uuid4())
            return {
                "session": {"id": sid, "agent_id": self.agent_id},
                "session_token": f"{_wire.RUN_CREDENTIAL_PREFIX}{sid}",
                "execution_id": f"exec_{sid}",
            }
        if path == "/constraints/manifest":
            return {"manifest": {"agent_id": self.agent_id}}
        if path == "/authorize":
            if self.stall_authorize:
                self.stalled.set()
                self.release.wait(30)
            action = json.loads(body or b"{}").get("action", "")
            return {"decision": "Deny" if '/denied"' in action else "Allow"}
        if path.startswith("/sessions/") and path.endswith("/complete"):
            if self.stall_complete:
                self.release_complete.wait(30)
            return {}
        if path == "/v1/events":
            events = json.loads(body or b"[]")
            if isinstance(events, dict):
                events = events.get("events", [])
            with self._lock:
                self.event_types.extend(
                    e.get("event_type") for e in events if isinstance(e, dict)
                )
        return {}

    def wait_for(self, predicate, timeout: float = 10.0) -> bool:
        """Wait (bounded) until ``predicate(self)`` holds."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if predicate(self):
                    return True
            # nosemgrep: community.python.lang.best-practice.arbitrary-sleep bounded poll with a deadline while a server thread records requests
            time.sleep(0.02)
        return False

    def closed_sessions(self) -> list:
        return [
            r[2] for r in self.requests
            if r[2].startswith("/sessions/") and r[2].endswith("/complete")
        ]

    def paths(self, path: str) -> list:
        with self._lock:
            return [r for r in self.requests if r[2] == path]

    def connections(self) -> set:
        with self._lock:
            return {r[0] for r in self.requests}

    def close(self) -> None:
        self.release.set()
        self.release_complete.set()
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    for name in _CRED_ENV:
        monkeypatch.delenv(name, raising=False)
    plugin_module._PLUGIN_CACHE.clear()
    yield
    plugin_module._wait_for_pending(10)
    _close_cached_clients()
    plugin_module._PLUGIN_CACHE.clear()


def _close_cached_clients() -> None:
    """Close the cached plugins' clients on the loop they belong to, so a
    test leaves no open connection behind."""
    runner = plugin_module._LOOP_RUNNER
    if runner is None or not runner.usable():
        return
    for plugin in list(plugin_module._PLUGIN_CACHE.values()):
        client = getattr(plugin.apdp, "_client", None)
        # nosemgrep: community.python.lang.maintainability.is-function-without-parentheses httpx.AsyncClient.is_closed is a property, not a method
        if client is not None and not client.is_closed:
            plugin_module._run(client.aclose())


@pytest.fixture
def server():
    srv = KeepAliveServer()
    try:
        yield srv
    finally:
        srv.close()


def _handler(url: str, ran: list):
    @watchlight_bedrock_action(
        allowed_agent_ids=["AGENT12345"],
        apdp_url=url,
        tenant_id="tenant-a",
        apdp_api_key="test-key-1f3e5d7c",
        fallback_agent_slug="research-agent",
        fallback_allowed_actions=list(ALLOWED),
    )
    def handler(event, context):
        ran.append(event["apiPath"])
        return {"ok": event["apiPath"]}

    return handler


def _status(result: dict) -> int:
    return result["response"]["httpStatusCode"]


def test_two_invocations_reuse_one_keepalive_connection(server, caplog, capfd):
    ran: list = []
    handler = _handler(server.url, ran)

    first = handler(_event(), None)
    # The run is closed in the background; on Lambda that finishes
    # before the environment freezes or as it thaws.
    assert plugin_module._wait_for_pending(10)
    second = handler(_event(), None)
    assert plugin_module._wait_for_pending(10)

    assert first == {"ok": "/allowed"}
    assert second == {"ok": "/allowed"}
    assert ran == ["/allowed", "/allowed"]
    assert len(server.paths("/authorize")) == 2
    # Both invocations (resolve, session, manifest, decision, close) went
    # over one reused TCP connection.
    assert len(server.connections()) == 1, server.requests

    (plugin,) = plugin_module._PLUGIN_CACHE.values()
    pool = plugin.apdp.client._transport._pool
    assert pool._keepalive_expiry == plugin_module._KEEPALIVE_EXPIRY_S == 30.0

    out, err = capfd.readouterr()
    assert "Event loop is closed" not in caplog.text + out + err


def test_a_denied_invocation_does_not_run_the_body(server):
    ran: list = []
    handler = _handler(server.url, ran)

    result = handler(_event("/denied"), None)

    assert _status(result) == 403
    assert ran == []


@pytest.mark.asyncio
async def test_handler_called_inside_a_running_event_loop_is_decided(server):
    asyncio.get_running_loop()  # this test runs inside a loop
    ran: list = []
    handler = _handler(server.url, ran)

    allowed = handler(_event("/allowed"), None)
    denied = handler(_event("/denied"), None)

    assert allowed == {"ok": "/allowed"}
    assert _status(denied) == 403
    assert ran == ["/allowed"]


def test_eight_threads_each_get_their_own_decision(server):
    ran: list = []
    handler = _handler(server.url, ran)
    paths = ["/allowed" if i % 2 == 0 else "/denied" for i in range(8)]
    results: dict = {}
    errors: list = []
    barrier = threading.Barrier(len(paths))

    def _call(i: int) -> None:
        try:
            barrier.wait(10)
            results[i] = handler(_event(paths[i]), None)
        except BaseException as e:  # noqa: BLE001 — reported below
            errors.append(e)

    threads = [threading.Thread(target=_call, args=(i,)) for i in range(len(paths))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert errors == []
    assert len(results) == len(paths)
    for i, path in enumerate(paths):
        if path == "/allowed":
            assert results[i] == {"ok": "/allowed"}, results[i]
        else:
            assert _status(results[i]) == 403, results[i]
    assert sorted(ran) == ["/allowed"] * 4
    assert len(server.paths("/authorize")) == 8
    # One plugin for the one configuration.
    assert len(plugin_module._PLUGIN_CACHE) == 1


def test_a_decision_slower_than_the_remaining_time_is_refused(server):
    ran: list = []
    handler = _handler(server.url, ran)
    # Warm the plugin, so the bound applies to the decision.
    assert handler(_event(), _Context(60_000)) == {"ok": "/allowed"}
    server.stall_authorize = True

    # 1.5 s left, less the 0.5 s margin: each step waits at most 1 s.
    started = time.monotonic()
    result = handler(_event(), _Context(1_500))
    elapsed = time.monotonic() - started

    assert _status(result) == 500
    assert "StepTimeout" in json.dumps(result)
    assert ran == ["/allowed"]  # only the warm-up call ran its body
    assert elapsed < 2.0, elapsed  # one bounded decision; the close does not wait


def test_a_timed_out_decision_still_closes_its_run(server):
    """With a context that runs down, the decision uses up the time to the
    margin. The run is closed anyway, in the background, with its
    ``execution_completed`` event."""
    ran: list = []
    handler = _handler(server.url, ran)
    assert handler(_event(), None) == {"ok": "/allowed"}  # warm plugin
    assert plugin_module._wait_for_pending(10)
    closed_before = len(server.closed_sessions())
    completed_before = server.event_types.count("execution_completed")
    server.stall_authorize = True

    result = handler(_event(), _LambdaContext(1_500))

    assert _status(result) == 500
    assert "StepTimeout" in json.dumps(result)
    assert ran == ["/allowed"]
    server.release.set()  # the stalled request may now end
    assert server.wait_for(lambda s: len(s.closed_sessions()) == closed_before + 1)
    assert server.wait_for(
        lambda s: s.event_types.count("execution_completed") == completed_before + 1
    )


def test_a_body_that_leaves_no_time_still_closes_its_run(server):
    ran: list = []

    @watchlight_bedrock_action(
        allowed_agent_ids=["AGENT12345"],
        apdp_url=server.url,
        tenant_id="tenant-a",
        apdp_api_key="test-key-1f3e5d7c",
        fallback_agent_slug="research-agent",
        fallback_allowed_actions=list(ALLOWED),
    )
    def slow_handler(event, context):
        # Leave less than the 0.5 s margin.
        while context.get_remaining_time_in_millis() > 200:
            # nosemgrep: community.python.lang.best-practice.arbitrary-sleep simulates a handler body that uses up the Lambda time on purpose
            time.sleep(0.02)
        ran.append(event["apiPath"])
        return {"ok": event["apiPath"]}

    result = slow_handler(_event(), _LambdaContext(2_000))

    assert result == {"ok": "/allowed"}
    assert ran == ["/allowed"]
    assert server.wait_for(lambda s: len(s.closed_sessions()) == 1)
    assert server.wait_for(lambda s: s.event_types.count("execution_completed") == 1)


def test_a_run_opened_just_after_the_bound_is_closed(server, monkeypatch):
    """The race at the bound: the run opens on the loop, then the loop is
    held past the bound before the result reaches the caller. The call is
    refused and the run nobody will use is closed."""
    ran: list = []
    handler = _handler(server.url, ran)
    assert handler(_event(), None) == {"ok": "/allowed"}  # warm plugin
    assert plugin_module._wait_for_pending(10)
    (plugin,) = plugin_module._PLUGIN_CACHE.values()
    original = plugin.start_run

    async def _late_start_run(*args, **kwargs):
        handle = await original(*args, **kwargs)
        # Hold the loop thread past the bound, so the cancel cannot reach
        # this step before it returns its handle.
        # nosemgrep: community.python.lang.best-practice.arbitrary-sleep, community.python.lang.correctness.sync-sleep-in-async-code blocks the loop thread on purpose so the cancel arrives after the step returns
        time.sleep(1.3)
        return handle

    monkeypatch.setattr(plugin, "start_run", _late_start_run)
    closed_before = len(server.closed_sessions())

    result = handler(_event(), _Context(1_500))  # each step waits 1 s

    assert _status(result) == 500
    assert "StepTimeout" in json.dumps(result)
    assert ran == ["/allowed"]
    assert server.wait_for(lambda s: len(s.closed_sessions()) == closed_before + 1)
    # The late run was never decided on: only the warm-up call's decision.
    assert len(server.paths("/authorize")) == 1


def test_a_step_finishing_just_after_the_bound_goes_to_on_abandoned():
    """Deterministic: the step blocks the loop thread past the bound and
    then returns. The caller is refused, and the result is handed to
    ``on_abandoned`` (never dropped)."""
    seen: list = []
    cleaned = threading.Event()

    async def _step():
        # nosemgrep: community.python.lang.best-practice.arbitrary-sleep, community.python.lang.correctness.sync-sleep-in-async-code blocks the loop thread on purpose so the cancel arrives after the step returns
        time.sleep(1.2)  # holds the loop thread; the cancel arrives too late
        return "late-handle"

    async def _cleanup(value):
        seen.append(value)
        cleaned.set()

    with pytest.raises(plugin_module.StepTimeout):
        plugin_module._run(_step(), _Context(1_500), on_abandoned=_cleanup)

    assert cleaned.wait(5)
    assert seen == ["late-handle"]


def test_an_abandoned_step_is_cleaned_up_on_the_loop_it_ran_on():
    """The cleanup runs on the step's own loop, never on the process's
    current one (which may have been rebuilt with other clients)."""
    other = plugin_module._LoopRunner()
    assert other is not plugin_module._loop_runner()
    ran_on: list = []
    cleaned = threading.Event()

    async def _step():
        # nosemgrep: community.python.lang.best-practice.arbitrary-sleep, community.python.lang.correctness.sync-sleep-in-async-code blocks the loop thread on purpose so the cancel arrives after the step returns
        time.sleep(1.2)
        return "late-handle"

    async def _cleanup(value):
        ran_on.append(threading.get_ident())
        cleaned.set()

    try:
        with pytest.raises(plugin_module.StepTimeout):
            plugin_module._run(
                _step(), _Context(1_500), runner=other, on_abandoned=_cleanup
            )
        assert cleaned.wait(5)
        assert ran_on == [other.thread.ident]
    finally:
        other.loop.call_soon_threadsafe(other.loop.stop)
        other.thread.join(5)
        other.loop.close()


def test_a_result_delivered_before_the_caller_gave_up_is_cleaned_up_by_the_caller():
    """The other order of the same race: the step's result is handed over
    before the caller gives up, but the caller has not read it yet."""
    seen: list = []

    async def _cleanup(value):
        seen.append(value)

    async def _step():
        return "handle"

    handoff = plugin_module._Handoff(_cleanup)
    assert asyncio.run(handoff.guard(_step())) == "handle"
    runner = plugin_module._loop_runner()
    pending: concurrent.futures.Future = concurrent.futures.Future()

    assert plugin_module._give_up(pending, handoff, runner) is True
    assert pending.cancelled()
    assert plugin_module._wait_for_pending(5)
    assert seen == ["handle"]


def test_a_loop_thread_that_stops_mid_call_refuses_and_is_rebuilt(server):
    ran: list = []
    handler = _handler(server.url, ran)
    assert handler(_event(), None) == {"ok": "/allowed"}  # warm plugin
    assert plugin_module._wait_for_pending(10)
    old_runner = plugin_module._loop_runner()
    server.stall_authorize = True
    results: list = []

    caller = threading.Thread(target=lambda: results.append(handler(_event(), _Context(20_000))))
    started = time.monotonic()
    caller.start()
    assert server.stalled.wait(10)
    old_runner.loop.call_soon_threadsafe(old_runner.loop.stop)
    caller.join(10)
    elapsed = time.monotonic() - started

    assert not caller.is_alive()
    (result,) = results
    assert _status(result) == 500
    assert "LoopStoppedRefused" in json.dumps(result)
    assert ran == ["/allowed"]
    assert elapsed < 5, elapsed  # refused when the loop stopped, not at the bound

    server.stall_authorize = False
    server.release.set()
    assert handler(_event(), None) == {"ok": "/allowed"}
    new_runner = plugin_module._loop_runner()
    assert new_runner is not old_runner and new_runner.usable()
    assert ran == ["/allowed", "/allowed"]
    old_runner.loop.close()


def test_no_time_left_is_refused_before_any_request(server):
    ran: list = []
    handler = _handler(server.url, ran)
    assert handler(_event(), None) == {"ok": "/allowed"}
    before = len(server.requests)

    result = handler(_event(), _Context(400))  # less than the margin

    assert _status(result) == 500
    assert ran == ["/allowed"]
    assert len(server.requests) == before


@pytest.mark.parametrize(
    "remaining, expected",
    [
        (60_000, plugin_module._DEFAULT_STEP_TIMEOUT_S),
        (1_500, 1.0),
        (500, 0.0),
        (-5, 0.0),
        (float("nan"), 0.0),
        ("1000", 0.0),
        (True, 0.0),
    ],
)
def test_step_timeout_follows_the_lambda_remaining_time(remaining, expected):
    assert plugin_module._step_timeout(_Context(remaining)) == pytest.approx(expected)


def test_step_timeout_without_a_lambda_context_uses_the_default():
    assert plugin_module._step_timeout(None) == plugin_module._DEFAULT_STEP_TIMEOUT_S
    assert plugin_module._step_timeout(object()) == plugin_module._DEFAULT_STEP_TIMEOUT_S


def test_step_timeout_with_an_unreadable_remaining_time_refuses():
    class _Broken:
        def get_remaining_time_in_millis(self):
            raise RuntimeError("no clock")

    assert plugin_module._step_timeout(_Broken()) == 0.0


def test_run_on_the_loop_thread_raises_at_once():
    runner = plugin_module._loop_runner()

    async def _reenter():
        plugin_module._run(asyncio.sleep(0))

    future = asyncio.run_coroutine_threadsafe(_reenter(), runner.loop)
    with pytest.raises(plugin_module.LoopReentryRefused):
        future.result(timeout=5)


def test_a_handler_called_on_the_loop_thread_is_refused(server):
    ran: list = []
    handler = _handler(server.url, ran)
    assert handler(_event(), None) == {"ok": "/allowed"}  # warm plugin
    runner = plugin_module._loop_runner()

    async def _call_on_loop():
        return handler(_event(), None)

    future = asyncio.run_coroutine_threadsafe(_call_on_loop(), runner.loop)
    result = future.result(timeout=5)

    assert _status(result) == 500
    assert "LoopReentryRefused" in json.dumps(result)
    assert ran == ["/allowed"]


def test_a_changed_pid_builds_a_new_loop_and_new_plugins(server, monkeypatch):
    ran: list = []
    handler = _handler(server.url, ran)
    assert handler(_event(), None) == {"ok": "/allowed"}
    old_runner = plugin_module._loop_runner()
    (old_plugin,) = plugin_module._PLUGIN_CACHE.values()

    # As a forked child would see it: the runner was built under another pid.
    monkeypatch.setattr(old_runner, "pid", old_runner.pid + 1)
    assert handler(_event(), None) == {"ok": "/allowed"}

    new_runner = plugin_module._loop_runner()
    (new_plugin,) = plugin_module._PLUGIN_CACHE.values()
    assert new_runner is not old_runner
    assert new_runner.loop is not old_runner.loop
    assert new_plugin is not old_plugin
    assert new_plugin.apdp.client is not old_plugin.apdp.client
    assert ran == ["/allowed", "/allowed"]
    # The old runner's thread is left alone (it belongs to the "parent");
    # close its client and stop it so the test leaves one loop behind.
    asyncio.run_coroutine_threadsafe(
        old_plugin.apdp._client.aclose(), old_runner.loop
    ).result(timeout=5)
    old_runner.loop.call_soon_threadsafe(old_runner.loop.stop)
    old_runner.thread.join(5)
    old_runner.loop.close()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="the platform has no os.fork")
def test_a_forked_child_decides_on_its_own_loop(server):
    ran: list = []
    handler = _handler(server.url, ran)
    assert handler(_event(), None) == {"ok": "/allowed"}
    assert plugin_module._wait_for_pending(10)
    parent_runner = plugin_module._loop_runner()
    (parent_plugin,) = plugin_module._PLUGIN_CACHE.values()
    before = len(server.paths("/authorize"))

    read_fd, write_fd = os.pipe()
    with warnings.catch_warnings():
        # A fork of a process with threads warns on Python 3.12 and later.
        warnings.simplefilter("ignore", DeprecationWarning)
        pid = os.fork()
    if pid == 0:  # the child
        code = 1
        try:
            os.close(read_fd)
            result = handler(_event(), None)
            closed = plugin_module._wait_for_pending(10)
            runner = plugin_module._LOOP_RUNNER
            plugins = list(plugin_module._PLUGIN_CACHE.values())
            report = {
                "result": result,
                "ran": ran,
                "new_runner": runner is not None and runner is not parent_runner,
                "runner_pid": runner.pid if runner else None,
                "pid": os.getpid(),
                "new_loop": runner is not None and runner.loop is not parent_runner.loop,
                "new_plugin": len(plugins) == 1 and plugins[0] is not parent_plugin,
                "closed": closed,
            }
            os.write(write_fd, json.dumps(report).encode())
            code = 0
        finally:
            os._exit(code)

    os.close(write_fd)
    chunks = []
    deadline = time.monotonic() + 30
    try:
        while True:
            left = deadline - time.monotonic()
            ready, _, _ = select.select([read_fd], [], [], max(0.0, left))
            if not ready:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                pytest.fail("the forked child did not report within 30 s")
            chunk = os.read(read_fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(read_fd)
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
    report = json.loads(b"".join(chunks))

    assert report["result"] == {"ok": "/allowed"}
    assert report["ran"] == ["/allowed", "/allowed"]  # the parent's call, then the child's
    assert report["new_runner"] and report["new_loop"] and report["new_plugin"]
    assert report["runner_pid"] == report["pid"] == pid
    assert report["closed"]
    assert len(server.paths("/authorize")) == before + 1
    # The parent's loop and plugin are unchanged and still work.
    assert plugin_module._loop_runner() is parent_runner
    assert handler(_event(), None) == {"ok": "/allowed"}


class _Pool:
    pass


class _Transport:
    def __init__(self, pool):
        self._pool = pool


class _Client:
    def __init__(self, pool):
        self._transport = _Transport(pool)


def test_keepalive_expiry_is_not_set_on_a_pool_without_the_attribute(caplog):
    pool = _Pool()

    plugin_module._apply_keepalive_expiry(_Client(pool))

    assert not hasattr(pool, "_keepalive_expiry")
    assert "keep-alive expiry" in caplog.text


def test_keepalive_expiry_is_set_on_the_expected_pool():
    pool = _Pool()
    pool._keepalive_expiry = 5.0

    plugin_module._apply_keepalive_expiry(_Client(pool))

    assert pool._keepalive_expiry == 30.0


def test_a_normal_call_has_closed_its_run_when_it_returns(server):
    """With time left, the decorator waits for the close: the session
    close and ``execution_completed`` reached the server before the
    handler returned (on Lambda, before the environment freezes)."""
    ran: list = []
    handler = _handler(server.url, ran)

    for n, context in enumerate((_LambdaContext(60_000), None), start=1):
        result = handler(_event(), context)

        assert result == {"ok": "/allowed"}
        # Checked at once, without waiting for background closes.
        with server._lock:
            assert len(server.closed_sessions()) == n
            assert server.event_types.count("execution_completed") == n
        assert plugin_module._pending() == []


def _proxy_mode(plugin, monkeypatch) -> None:
    """Turn on Watchlight proxy mode for ``plugin`` without a real proxy:
    the session's egress binding and the sidecar install are stand-ins."""
    import types

    import watchlight_core

    plugin.connect_proxy_url = "http://proxy.test:3128"
    monkeypatch.setattr(
        plugin_module,
        "egress_binding_for",
        lambda apdp, run: types.SimpleNamespace(proxy_authorization=lambda: "Bearer t"),
    )
    monkeypatch.setattr(watchlight_core, "install_connect_proxy", lambda *a, **k: None)


def test_proxy_mode_waits_for_the_previous_close_then_refuses(server, monkeypatch):
    ran: list = []
    handler = _handler(server.url, ran)
    assert handler(_event(), None) == {"ok": "/allowed"}  # warm plugin
    (plugin,) = plugin_module._PLUGIN_CACHE.values()
    _proxy_mode(plugin, monkeypatch)
    server.stall_complete = True

    # Its close stalls past the wait (1.5 s left less the margin), so it
    # stays in flight; the call itself was allowed and stands.
    assert handler(_event(), _Context(1_500)) == {"ok": "/allowed"}
    assert len(plugin_module._pending(plugin)) == 1
    sessions_before = len(server.paths("/sessions"))

    started = time.monotonic()
    refused = handler(_event(), _Context(1_500))
    elapsed = time.monotonic() - started

    assert _status(refused) == 403
    assert "previous invocation" in json.dumps(refused)
    assert "still closing" in json.dumps(refused)
    assert ran == ["/allowed", "/allowed"]
    assert len(server.paths("/sessions")) == sessions_before  # no run opened
    assert 0.8 < elapsed < 2.0, elapsed  # it waited within its step bound

    # When the close finishes within the bound, the next run opens.
    server.stall_complete = False
    threading.Timer(0.3, server.release_complete.set).start()
    assert handler(_event(), _Context(5_000)) == {"ok": "/allowed"}
    assert ran == ["/allowed", "/allowed", "/allowed"]
    assert len(server.paths("/sessions")) == sessions_before + 1


def test_background_closes_are_capped(server, monkeypatch, caplog):
    monkeypatch.setattr(plugin_module, "_MAX_PENDING", 1)
    ran: list = []
    handler = _handler(server.url, ran)
    assert handler(_event(), None) == {"ok": "/allowed"}  # warm plugin
    server.stall_complete = True

    assert handler(_event(), _Context(1_500)) == {"ok": "/allowed"}
    assert len(plugin_module._pending()) == 1
    sessions_before = len(server.paths("/sessions"))

    refused = handler(_event(), _Context(1_500))

    assert _status(refused) == 403
    assert "still closing" in json.dumps(refused)
    assert "still in flight" in caplog.text
    assert len(server.paths("/sessions")) == sessions_before

    # The oldest close finishes within the bound: the next call goes on.
    server.stall_complete = False
    threading.Timer(0.3, server.release_complete.set).start()
    assert handler(_event(), _Context(5_000)) == {"ok": "/allowed"}
    assert ran == ["/allowed", "/allowed", "/allowed"]
