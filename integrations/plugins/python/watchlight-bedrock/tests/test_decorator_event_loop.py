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
import json
import os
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
        self.stall_authorize = False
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
                self.release.wait(30)
            action = json.loads(body or b"{}").get("action", "")
            return {"decision": "Deny" if '/denied"' in action else "Allow"}
        return {}

    def paths(self, path: str) -> list:
        with self._lock:
            return [r for r in self.requests if r[2] == path]

    def connections(self) -> set:
        with self._lock:
            return {r[0] for r in self.requests}

    def close(self) -> None:
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    for name in _CRED_ENV:
        monkeypatch.delenv(name, raising=False)
    plugin_module._PLUGIN_CACHE.clear()
    yield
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
    second = handler(_event(), None)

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

    assert _status(result) in (403, 500)
    assert "StepTimeout" in json.dumps(result)
    assert ran == ["/allowed"]  # only the warm-up call ran its body
    assert elapsed < 2.9, elapsed  # one bounded decision plus the close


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
            }
            os.write(write_fd, json.dumps(report).encode())
            code = 0
        finally:
            os._exit(code)

    os.close(write_fd)
    chunks = []
    while True:
        chunk = os.read(read_fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    os.close(read_fd)
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
    report = json.loads(b"".join(chunks))

    assert report["result"] == {"ok": "/allowed"}
    assert report["ran"] == ["/allowed", "/allowed"]  # the parent's call, then the child's
    assert report["new_runner"] and report["new_loop"] and report["new_plugin"]
    assert report["runner_pid"] == report["pid"] == pid
    assert len(server.paths("/authorize")) == before + 1
    # The parent's loop and plugin are unchanged and still work.
    assert plugin_module._loop_runner() is parent_runner
    assert handler(_event(), None) == {"ok": "/allowed"}
