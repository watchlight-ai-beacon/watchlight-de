"""``watchlight_core.provider_sdk_gate``: the OpenAI socket APIs (Realtime,
Responses WebSocket, Live and its sideband and forks), whose tools are set
over the socket, are refused in a governed context before any connection is
attempted, and each refusal is recorded on the run.

A local listener counts TCP connections, so "refused" means no socket was
opened.
"""

from __future__ import annotations

import asyncio
import contextvars
import importlib
import pkgutil
import socket
import threading
from typing import Any, Callable, Dict, Iterator, List, Optional

import pytest

from watchlight_core import provider_sdk_gate as gate
from watchlight_core.events_schema import ToolCallObservedPayload
from watchlight_core.provider_sdk_gate import ProviderApiRefused
from watchlight_core.results import AuthorizeResult

openai = pytest.importorskip("openai")


class _Handle:
    def __init__(self) -> None:
        self.decisions: List[tuple] = []
        self.published: List[tuple] = []

    async def authorize_action_detailed(self, action: str, resource: str, **_kw: Any) -> Any:
        self.decisions.append((action, resource))
        return AuthorizeResult("allow")

    async def publish_observation(
        self, event_type: str, payload: Dict[str, Any], *, extra_metadata: Optional[dict] = None
    ) -> None:
        self.published.append((event_type, payload, extra_metadata))


class _Listener:
    """A local TCP endpoint that counts connections and closes them."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.connections = 0
        threading.Thread(target=self._serve, daemon=True).start()

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.sock.getsockname()[1]}"

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            conn.close()

    def close(self) -> None:
        self.sock.close()


@pytest.fixture
def listener() -> Iterator[_Listener]:
    lst = _Listener()
    yield lst
    lst.close()


@pytest.fixture(autouse=True)
def _installed() -> Iterator[None]:
    gate.install()
    assert not gate.live() and gate.current_run() is None
    yield
    assert not gate.live(), "a run leaked its live count"


def _realtime(c: Any) -> Any:
    return c.realtime.connect(model="gpt-realtime")


def _translations(c: Any) -> Any:
    return c.realtime.translations.connect(model="gpt-realtime")


def _beta_realtime(c: Any) -> Any:
    return c.beta.realtime.connect(model="gpt-realtime")


def _responses(c: Any) -> Any:
    return c.responses.connect()


def _beta_responses(c: Any) -> Any:
    return c.beta.responses.connect()


def _live(c: Any) -> Any:
    return c.live.connect()


def _sideband(c: Any) -> Any:
    return c.live.sideband.connect(session_id="s1")


def _forks(c: Any) -> Any:
    return c.live.forks.connect(session_id="s1")


#: (name, family, connect) for every OpenAI socket API this SDK has.
SOCKETS: List[tuple] = [
    ("realtime", "realtime", _realtime),
    ("beta.realtime", "realtime", _beta_realtime),
    ("realtime.translations", "realtime_translations", _translations),
    ("responses", "responses_websocket", _responses),
    ("beta.responses", "responses_websocket", _beta_responses),
    ("live", "live", _live),
    ("live.sideband", "live_sideband", _sideband),
    ("live.forks", "live_forks", _forks),
]


def _client(listener: _Listener, asynchronous: bool) -> Any:
    cls = openai.AsyncOpenAI if asynchronous else openai.OpenAI
    return cls(api_key="k", websocket_base_url=listener.url, max_retries=0)


def _present(connect: Callable[[Any], Any], client: Any) -> bool:
    try:
        connect(client)
    except AttributeError:
        return False
    return True


@pytest.mark.parametrize("name, family, connect", SOCKETS, ids=[s[0] for s in SOCKETS])
@pytest.mark.asyncio
async def test_a_socket_api_is_refused_and_recorded_before_it_connects(
    listener: _Listener, name: str, family: str, connect: Callable[[Any], Any]
) -> None:
    aclient, sclient = _client(listener, True), _client(listener, False)
    if not _present(connect, aclient):
        pytest.skip(f"this openai release has no {name}")
    handle = _Handle()
    run = gate.attach_run(handle, run_loop=asyncio.get_running_loop())
    try:
        with pytest.raises(ProviderApiRefused):
            async with connect(aclient):
                pytest.fail("the socket must not open")

        def sync_connect() -> None:
            with connect(sclient):
                pytest.fail("the socket must not open")

        with pytest.raises(ProviderApiRefused):
            await asyncio.to_thread(contextvars.copy_context().run, sync_connect)
    finally:
        gate.detach_run(run)
    assert listener.connections == 0
    assert handle.decisions == []
    expected = gate.provider_api_refusal_observation("openai", family)
    assert expected == {
        "tool": {"resource_type": "provider_api", "identifier": f"openai/{family}"},
        "action": {"action": "connect"},
        "decision": "Deny",
    }
    ToolCallObservedPayload.model_validate(expected)
    assert handle.published == [
        ("tool_call_observed", expected, gate.PROVIDER_API_REFUSED_METADATA)
    ] * 2


@pytest.mark.parametrize("name, family, connect", SOCKETS, ids=[s[0] for s in SOCKETS])
@pytest.mark.asyncio
async def test_a_socket_api_opened_with_enter_is_refused_before_it_connects(
    listener: _Listener, name: str, family: str, connect: Callable[[Any], Any]
) -> None:
    # The managers bind `enter` to `__enter__` / `__aenter__` in their class
    # body; it must not reach the original.
    aclient, sclient = _client(listener, True), _client(listener, False)
    if not _present(connect, aclient):
        pytest.skip(f"this openai release has no {name}")
    handle = _Handle()
    run = gate.attach_run(handle, run_loop=asyncio.get_running_loop())
    try:
        with pytest.raises(ProviderApiRefused):
            await connect(aclient).enter()

        def sync_enter() -> None:
            connect(sclient).enter()

        with pytest.raises(ProviderApiRefused):
            await asyncio.to_thread(contextvars.copy_context().run, sync_enter)
    finally:
        gate.detach_run(run)
    assert listener.connections == 0
    assert len(handle.published) == 2


@pytest.mark.parametrize("name, family, connect", SOCKETS, ids=[s[0] for s in SOCKETS])
@pytest.mark.asyncio
async def test_a_socket_api_outside_the_run_is_refused_while_a_run_is_live(
    listener: _Listener, name: str, family: str, connect: Callable[[Any], Any]
) -> None:
    client = _client(listener, True)
    if not _present(connect, client):
        pytest.skip(f"this openai release has no {name}")
    entered, leave = asyncio.Event(), asyncio.Event()

    async def governed() -> None:
        run = gate.attach_run(_Handle(), run_loop=None)
        entered.set()
        await leave.wait()
        gate.detach_run(run)

    task = asyncio.create_task(governed(), context=contextvars.Context())
    await entered.wait()
    try:
        with pytest.raises(ProviderApiRefused):
            async with connect(client):
                pytest.fail("the socket must not open")
    finally:
        leave.set()
        await task
    assert listener.connections == 0


@pytest.mark.asyncio
async def test_with_no_governed_run_the_socket_is_attempted(listener: _Listener) -> None:
    # Control: the listener sees a connection when the gate lets one through.
    client = _client(listener, True)
    with pytest.raises(Exception) as err:
        async with client.responses.connect():
            pass
    assert not isinstance(err.value, ProviderApiRefused)
    assert listener.connections >= 1


def _connection_managers() -> Dict[str, type]:
    """Every ``*ConnectionManager`` class (or any class with its own
    ``__enter__`` / ``__aenter__`` that opens a socket) of ``openai``."""
    import openai.resources as resources

    found: Dict[str, type] = {}
    for info in pkgutil.walk_packages(resources.__path__, resources.__name__ + "."):
        # nosemgrep: community.python.lang.security.audit.non-literal-import test-only: imports the installed SDK's own submodules to enumerate them
        module = importlib.import_module(info.name)
        for attr, cls in vars(module).items():
            if isinstance(cls, type) and cls.__module__ == info.name and attr.endswith("ConnectionManager"):
                found[f"{info.name}.{attr}"] = cls
    return found


def _is_wrapped_with_aliases(qualname: str, cls: type) -> None:
    methods = [m for m in ("__enter__", "__aenter__") if m in vars(cls)]
    assert methods, qualname
    for method in methods:
        assert getattr(vars(cls)[method], gate._MARK, False) is True, f"{qualname}.{method}"
        # the wrapper does not hand out the original
        assert not hasattr(vars(cls)[method], "__wrapped__"), f"{qualname}.{method}"
    # Every other name bound to the same function (`enter`) is wrapped.
    assert "enter" in vars(cls), f"{qualname} has no enter alias: review this test"
    assert getattr(vars(cls)["enter"], gate._MARK, False) is True, f"{qualname}.enter"
    bases = {gate._base_id(vars(cls)[m]) for m in methods}
    for attr, value in vars(cls).items():
        if callable(value) and gate._base_id(value) in bases:
            assert getattr(value, gate._MARK, False) is True, f"{qualname}.{attr}"


def test_every_openai_connection_manager_is_refused() -> None:
    # Found by walking the installed SDK, whatever its release: a manager
    # in a module OPENAI_SOCKET_MODULES does not name is refused too.
    managers = _connection_managers()
    assert managers, "no connection managers found: the discovery is broken"
    for qualname, cls in managers.items():
        _is_wrapped_with_aliases(qualname, cls)
    assert gate.intact()


def test_the_sdk_websocket_helpers_refuse_a_socket_no_manager_check_saw(listener: _Listener) -> None:
    import openai.lib._websocket as helpers

    present = [n for _m, n in gate.OPENAI_SOCKET_HELPERS if n in vars(helpers)]
    assert "_WebSocketConnect" in present
    for name in present:
        assert getattr(vars(helpers)[name], gate._MARK, False) is True, name
    handle = _Handle()
    run = gate.attach_run(handle, run_loop=None)
    try:
        with pytest.raises(ProviderApiRefused):
            helpers._WebSocketConnect(listener.url)
        if "_connect_sync" in present:
            with pytest.raises(ProviderApiRefused):
                helpers._connect_sync(listener.url)
    finally:
        gate.detach_run(run)
    assert listener.connections == 0
    # A subclass made after install (the SDK's Azure helper is one) inherits it.
    sub = type("Sub", (helpers._WebSocketConnect,), {})
    run = gate.attach_run(_Handle(), run_loop=None)
    try:
        with pytest.raises(ProviderApiRefused):
            sub(listener.url)
    finally:
        gate.detach_run(run)


_FAKE_MODULE = """
import socket


class FakeFeedConnectionManager:
    def __init__(self, port):
        self.port = port

    async def __aenter__(self):
        return socket.create_connection(("127.0.0.1", self.port))

    enter = __aenter__

    async def __aexit__(self, *exc):
        return None

    def __enter__(self):
        return socket.create_connection(("127.0.0.1", self.port))

    def __exit__(self, *exc):
        return None


class FakeStream:
    # no ConnectionManager name, in a module that uses a websocket client
    def __enter__(self):
        return socket.create_connection(("127.0.0.1", self.port))


class PlainHelper:
    def __enter__(self):
        return self
"""


@pytest.fixture
def fake_socket_module(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """A new socket API in a submodule of the installed ``openai.resources``,
    and a fresh discovery."""
    import sys

    import openai.resources as resources

    pkg = tmp_path / "wl_fake_feed"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "feed.py").write_text("# websockets client stand-in\n" + _FAKE_MODULE)
    (pkg / "plain.py").write_text(
        _FAKE_MODULE.replace("FakeFeedConnectionManager", "PlainFeedConnectionManager").replace("websocket", "network")
    )
    monkeypatch.setattr(resources, "__path__", [*resources.__path__, str(tmp_path)])
    monkeypatch.setattr(gate, "_openai_socket_cache", None)
    gate.install()
    yield sys.modules["openai.resources.wl_fake_feed.feed"], sys.modules["openai.resources.wl_fake_feed.plain"]
    for name in [n for n in sys.modules if n.startswith("openai.resources.wl_fake_feed")]:
        del sys.modules[name]


@pytest.mark.asyncio
async def test_a_socket_api_the_table_does_not_name_is_found_and_refused(
    fake_socket_module: Any, listener: _Listener
) -> None:
    feed, plain = fake_socket_module
    port = listener.sock.getsockname()[1]
    _is_wrapped_with_aliases("FakeFeedConnectionManager", feed.FakeFeedConnectionManager)
    assert getattr(vars(feed.FakeStream)["__enter__"], gate._MARK, False) is True
    assert getattr(vars(feed.PlainHelper)["__enter__"], gate._MARK, False) is True
    # A module that never mentions a websocket client: only its
    # *ConnectionManager classes are refused.
    assert getattr(vars(plain.PlainFeedConnectionManager)["__enter__"], gate._MARK, False) is True
    assert not getattr(vars(plain.PlainHelper)["__enter__"], gate._MARK, False)
    handle = _Handle()
    run = gate.attach_run(handle, run_loop=asyncio.get_running_loop())
    try:
        with pytest.raises(ProviderApiRefused, match="unreviewed"):
            await feed.FakeFeedConnectionManager(port).enter()
        with pytest.raises(ProviderApiRefused):
            async with feed.FakeFeedConnectionManager(port):
                pytest.fail("the socket must not open")
        with pytest.raises(ProviderApiRefused):
            await asyncio.to_thread(
                contextvars.copy_context().run, feed.FakeFeedConnectionManager(port).__enter__
            )
    finally:
        gate.detach_run(run)
    assert listener.connections == 0
    expected = gate.provider_api_refusal_observation("openai", gate.OPENAI_UNREVIEWED_SOCKET_FAMILY)
    ToolCallObservedPayload.model_validate(expected)
    assert [p for _e, p, _m in handle.published] == [expected] * 3


def test_a_discovery_that_cannot_import_a_module_is_logged_and_run_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    real = importlib.import_module
    broken = gate.OPENAI_SOCKET_MODULES[0][0]

    def import_module(name: str, *args: Any) -> Any:
        if name == broken:
            raise ImportError("simulated")
        return real(name, *args)

    monkeypatch.setattr(gate, "_openai_socket_cache", None)
    monkeypatch.setattr(gate.importlib, "import_module", import_module)
    with caplog.at_level("ERROR", logger=gate.logger.name):
        targets = gate._openai_socket_targets()
    assert gate._openai_socket_cache is None, "an incomplete discovery must not be kept"
    assert any(broken in r.getMessage() for r in caplog.records)
    assert any("could not all be read" in r.getMessage() for r in caplog.records)
    # The helpers are still among the targets, so a socket the SDK opens
    # through them is refused.
    assert {(getattr(c, "__name__", ""), n) for c, n, _m in targets} >= {
        ("openai.lib._websocket", "_WebSocketConnect")
    }
    # Every other manager is still found.
    assert any(n == "__aenter__" for _c, n, _m in targets)
    monkeypatch.setattr(gate.importlib, "import_module", real)
    gate.install()
    assert gate._openai_socket_cache is not None
    assert gate.intact()


def test_only_known_helpers_outside_resources_import_a_websocket_client() -> None:
    """Outside ``openai.resources`` (walked at install), a module that
    imports a WebSocket client's connect is one of the SDK's helpers."""
    import pathlib
    import re

    root = pathlib.Path(openai.__file__).parent
    helpers = {"openai.lib._websocket", "openai.lib._azure_websocket", "openai._websocket_connection"}
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root.parent).with_suffix("")
        name = ".".join(rel.parts).removesuffix(".__init__")
        if name.startswith("openai.resources.") or ".types." in name:
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"from websockets[\w.]* import [^\n]*\bconnect\b", text):
            assert name in helpers, f"{name} opens a WebSocket outside the reviewed helpers: review it"
