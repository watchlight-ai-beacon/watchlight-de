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


def test_every_openai_connection_manager_is_refused() -> None:
    managers = _connection_managers()
    assert managers, "no connection managers found: the discovery is broken"
    covered = {name for name, _api, _family in gate.OPENAI_SOCKET_MODULES}
    for qualname, cls in managers.items():
        assert cls.__module__ in covered, (
            f"{qualname} is a socket API the gate does not know: review it and add its "
            "module to OPENAI_SOCKET_MODULES"
        )
        methods = [m for m in ("__enter__", "__aenter__") if m in vars(cls)]
        assert methods, qualname
        for method in methods:
            assert getattr(vars(cls)[method], gate._MARK, False) is True, f"{qualname}.{method}"
    assert gate.intact()


def test_only_connection_managers_open_sockets() -> None:
    """Every module of ``openai`` that imports a WebSocket client is either a
    reviewed socket module or the SDK's own WebSocket helpers, which only
    those modules use."""
    import pathlib

    root = pathlib.Path(openai.__file__).parent
    helpers = {"openai.lib._websocket", "openai.lib._azure_websocket", "openai._client",
               "openai.lib.azure", "openai.lib.bedrock", "openai._data_residency", "openai",
               "openai.lib.responses_websocket._session"}
    covered = {name for name, _api, _family in gate.OPENAI_SOCKET_MODULES}
    seen = 0
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root.parent).with_suffix("")
        name = ".".join(rel.parts).removesuffix(".__init__")
        if ".types." in name:
            continue
        text = path.read_text(encoding="utf-8")
        if "websockets" in text and "connect" in text:
            seen += 1
            assert name in covered | helpers, f"{name} may open a socket: review it"
    assert seen >= len(covered), "the scan found fewer socket modules than the gate covers"
