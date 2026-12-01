"""A governed run delivers its callback handlers' events when it closes.

The handler buffers model, tool and chain events and publishes them on
``flush()``. The run flushes every handler it made when its ``async with``
block exits (the body returned, raised or was cancelled), so a caller
that never calls ``flush()`` still gets the model-call and tool events
into lineage. These tests drive a real ``create_agent`` graph with a
scripted model against a recording backend; nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from watchlight_core_testing import MockApdpClient

from watchlight_langgraph import WatchlightLangGraphPlugin
from watchlight_langgraph import callbacks as wl_callbacks
from watchlight_langgraph.governance import ToolDenied

from .scripted_anthropic import ScriptedChat

AGENT_UUID = "11111111-1111-4111-8111-111111111111"
SOURCE = "langgraph.callback"

agents = pytest.importorskip("langchain.agents")


@tool
def read_dataset() -> str:
    """Read the dataset."""
    return "rows=3"


@tool
def delete_dataset() -> str:
    """Delete the dataset."""
    return "deleted"


_tool_started: Optional[asyncio.Event] = None


@tool
async def wait_forever() -> str:
    """Wait until cancelled."""
    assert _tool_started is not None
    _tool_started.set()
    await asyncio.Event().wait()
    return "unreachable"


def _call(name: str, call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": call_id}])


class _Backend(MockApdpClient):
    """Allows every action unless told otherwise; records every batch."""

    def __init__(self, decisions: Optional[Dict[str, str]] = None) -> None:
        super().__init__(default_decision="Allow")
        self.known_agents["research-analyst"] = AGENT_UUID
        for name, decision in (decisions or {}).items():
            self.decisions[("execute", name)] = decision


class _SilentBackend(_Backend):
    """Never answers a publish of callback events. Every other publish (the
    run's own lifecycle events) is recorded as usual."""

    def __init__(self) -> None:
        super().__init__()
        self.callback_publishes = 0

    async def publish_events(self, run: Any, events: List[Dict[str, Any]]) -> bool:
        if any((e.get("metadata") or {}).get("source") == SOURCE for e in events):
            self.callback_publishes += 1
            await asyncio.Event().wait()
        return await super().publish_events(run, events)


def _plugin(backend: MockApdpClient) -> WatchlightLangGraphPlugin:
    plugin = WatchlightLangGraphPlugin(apdp_url="https://server.test")
    plugin.apdp = backend  # type: ignore[assignment]
    return plugin


def _callback_events(backend: MockApdpClient) -> List[Dict[str, Any]]:
    return [
        e
        for e in backend.published_events
        if (e.get("metadata") or {}).get("source") == SOURCE
    ]


def _model_calls(backend: MockApdpClient) -> List[Dict[str, Any]]:
    return [e for e in _callback_events(backend) if e["event_type"] == "api_request_observed"]


def _tool_events(backend: MockApdpClient, name: str) -> List[Dict[str, Any]]:
    return [
        e
        for e in _callback_events(backend)
        if e["event_type"] == "tool_call_observed"
        and e["payload"]["tool"]["identifier"] == name
    ]


async def _invoke(agent: Any, handler: Any, attach: str) -> Any:
    config = {"callbacks": [handler]} if attach == "config" else {}
    return await agent.ainvoke({"messages": [HumanMessage("read the dataset")]}, config=config)


@pytest.mark.asyncio
@pytest.mark.parametrize("attach", ["config", "ambient"])
async def test_model_and_tool_events_reach_lineage_without_flush(attach: str) -> None:
    backend = _Backend()
    model = ScriptedChat([_call("read_dataset", "call_1"), AIMessage(content="done")])
    agent = agents.create_agent(model, [read_dataset])

    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handler = handle.callback_handler(async_handler=True)
        await _invoke(agent, handler, attach)
        assert handler.buffered_count() > 0

    assert len(_model_calls(backend)) == 2, "both model calls must be in lineage"
    assert _tool_events(backend, "read_dataset"), "the tool call must be in lineage"
    assert handler.buffered_count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("attach", ["config", "ambient"])
async def test_events_reach_lineage_when_a_tool_is_denied(attach: str) -> None:
    backend = _Backend(decisions={"delete_dataset": "Deny"})
    model = ScriptedChat(
        [
            _call("read_dataset", "call_1"),
            _call("delete_dataset", "call_2"),
            AIMessage(content="done"),
        ]
    )
    agent = agents.create_agent(model, [read_dataset, delete_dataset])

    with pytest.raises(ToolDenied):
        async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
            handler = handle.callback_handler(async_handler=True)
            await _invoke(agent, handler, attach)

    assert len(_model_calls(backend)) == 2, "both model calls must be in lineage"
    assert _tool_events(backend, "read_dataset"), "the allowed tool call must be in lineage"
    assert handler.buffered_count() == 0


@pytest.mark.asyncio
async def test_events_reach_lineage_when_the_run_is_cancelled() -> None:
    global _tool_started
    _tool_started = asyncio.Event()
    backend = _Backend()
    model = ScriptedChat([_call("wait_forever", "call_1"), AIMessage(content="done")])
    agent = agents.create_agent(model, [wait_forever])
    handlers: List[Any] = []

    async def run() -> None:
        async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
            handlers.append(handle.callback_handler(async_handler=True))
            await agent.ainvoke({"messages": [HumanMessage("wait")]})

    task = asyncio.ensure_future(run())
    await asyncio.wait_for(_tool_started.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(_model_calls(backend)) == 1, "the model call must be in lineage"
    assert _tool_events(backend, "wait_forever"), "the tool start must be in lineage"
    assert handlers[0].buffered_count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("attach", ["config", "ambient"])
async def test_an_explicit_flush_and_the_close_send_each_event_once(attach: str) -> None:
    backend = _Backend()
    model = ScriptedChat(
        [
            _call("read_dataset", "call_1"),
            AIMessage(content="first"),
            _call("read_dataset", "call_2"),
            AIMessage(content="second"),
        ]
    )
    agent = agents.create_agent(model, [read_dataset])

    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handler = handle.callback_handler(async_handler=True)
        await _invoke(agent, handler, attach)
        flushed = await handler.flush()
        assert flushed > 0
        assert len(_callback_events(backend)) == flushed
        assert await handler.flush() == 0, "a second flush sends nothing"
        # Captured after the flush: only the close delivers these.
        await _invoke(agent, handler, attach)

    events = _callback_events(backend)
    ids = [e["event_id"] for e in events]
    assert len(ids) == len(set(ids)), "no event may be sent twice"
    assert len(events) > flushed, "events captured after the flush must be delivered"
    assert len(_model_calls(backend)) == 4
    assert len(_tool_events(backend, "read_dataset")) >= 2


@pytest.mark.asyncio
async def test_a_backend_that_never_answers_does_not_hang_the_close(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("WATCHLIGHT_LINEAGE_RETRY_MAX_WAIT_SECONDS", "0")
    monkeypatch.setattr(wl_callbacks, "CLOSE_FLUSH_MARGIN_SECONDS", 0.5, raising=False)
    backend = _SilentBackend()
    model = ScriptedChat([_call("read_dataset", "call_1"), AIMessage(content="done")])
    agent = agents.create_agent(model, [read_dataset])

    async def run() -> int:
        async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
            handler = handle.callback_handler(async_handler=True)
            await agent.ainvoke({"messages": [HumanMessage("read the dataset")]})
            return handler.buffered_count()

    with caplog.at_level(logging.WARNING):
        captured = await asyncio.wait_for(run(), timeout=10)

    assert captured > 0
    assert backend.callback_publishes == 1, "the close must have tried to deliver"
    assert not _callback_events(backend)
    lost = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING and "callback event(s)" in r.getMessage()
    ]
    assert any(f"{captured} captured callback event(s)" in m for m in lost), lost
    # The run still closed: its session close reached the backend.
    assert backend._closed_sessions, "the run's close must still be sent"


@pytest.mark.asyncio
async def test_a_refused_publish_is_logged_with_its_count(
    caplog: pytest.LogCaptureFixture,
) -> None:
    backend = _Backend()

    async def refuse(run: Any, events: List[Dict[str, Any]]) -> bool:
        if any((e.get("metadata") or {}).get("source") == SOURCE for e in events):
            return False
        return await MockApdpClient.publish_events(backend, run, events)

    backend.publish_events = refuse  # type: ignore[method-assign]
    model = ScriptedChat([_call("read_dataset", "call_1"), AIMessage(content="done")])
    agent = agents.create_agent(model, [read_dataset])

    with caplog.at_level(logging.WARNING):
        async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
            handle.callback_handler(async_handler=True)
            await agent.ainvoke({"messages": [HumanMessage("read the dataset")]})

    assert not _callback_events(backend)
    assert any(
        r.levelno >= logging.WARNING
        and "not delivered" in r.getMessage()
        and "callback event(s)" in r.getMessage()
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


def _terminal_events(backend: MockApdpClient, execution_id: str) -> List[Dict[str, Any]]:
    return [
        e
        for e in backend.published_events
        if e.get("event_type") in ("execution_completed", "execution_failed")
        and e.get("execution_id") == execution_id
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["accepted", "refused", "raises", "never_answers"])
async def test_the_run_ends_with_exactly_one_terminal_event(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A close-time flush whose publish fails must not mark the run's
    # execution_completed as sent: the run's own close sends it instead,
    # so the run never stays "started". An accepted flush sends it once.
    monkeypatch.setenv("WATCHLIGHT_LINEAGE_RETRY_MAX_WAIT_SECONDS", "0")
    monkeypatch.setattr(wl_callbacks, "CLOSE_FLUSH_MARGIN_SECONDS", 0.5, raising=False)
    backend: MockApdpClient = _SilentBackend() if mode == "never_answers" else _Backend()
    if mode in ("refused", "raises"):

        async def failing(run: Any, events: List[Dict[str, Any]]) -> bool:
            if any((e.get("metadata") or {}).get("source") == SOURCE for e in events):
                if mode == "raises":
                    raise RuntimeError("publish failed")
                return False
            return await MockApdpClient.publish_events(backend, run, events)

        backend.publish_events = failing  # type: ignore[method-assign]
    model = ScriptedChat([_call("read_dataset", "call_1"), AIMessage(content="done")])
    agent = agents.create_agent(model, [read_dataset])

    async def run() -> str:
        async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
            handle.callback_handler(async_handler=True)
            await agent.ainvoke({"messages": [HumanMessage("read the dataset")]})
            return handle.execution_id

    execution_id = await asyncio.wait_for(run(), timeout=10)

    terminal = _terminal_events(backend, execution_id)
    assert [e["event_type"] for e in terminal] == ["execution_completed"], terminal


@pytest.mark.asyncio
async def test_a_cancel_during_the_close_flush_still_closes_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The body returned; the task is cancelled while the close is
    # delivering callback events. The rest of the close still runs (the
    # session is closed, the terminal event is sent, the handler is
    # detached) and the cancel is raised after it.
    monkeypatch.setenv("WATCHLIGHT_LINEAGE_RETRY_MAX_WAIT_SECONDS", "30")
    backend = _SilentBackend()
    model = ScriptedChat([_call("read_dataset", "call_1"), AIMessage(content="done")])
    agent = agents.create_agent(model, [read_dataset])
    handles: List[Any] = []

    async def run() -> None:
        async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
            handles.append(handle)
            handle.callback_handler(async_handler=True)
            await agent.ainvoke({"messages": [HumanMessage("read the dataset")]})

    task = asyncio.ensure_future(run())
    for _ in range(500):
        if backend.callback_publishes:
            break
        await asyncio.sleep(0.01)
    assert backend.callback_publishes == 1, "the close must be delivering"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=10)

    handle = handles[0]
    assert backend._closed_sessions, "the run's close must still be sent"
    assert handle._completed  # noqa: SLF001
    terminal = _terminal_events(backend, handle.execution_id)
    assert [e["event_type"] for e in terminal] == ["execution_completed"], terminal
    assert getattr(handle, "_callback_attach_token", None) is None, "the handler must be detached"


@pytest.mark.asyncio
async def test_events_held_when_the_session_is_already_closed_are_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A run closed normally, then an event captured late: it is not sent
    # (nor by a later flush()) and is logged at WARNING. (A run that a
    # decision ended logs these at INFO; see
    # test_events_at_run_ending_decision.py.)
    backend = _Backend()
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handler = handle.callback_handler(async_handler=True)
    published = len(backend.published_events)
    handler._buffer.append({"event": "on_chain_start"})  # noqa: SLF001

    with caplog.at_level(logging.WARNING):
        await handle.complete()

    assert len(backend.published_events) == published, "nothing is sent after the close"
    assert handler.buffered_count() == 0
    assert any(
        "while 1 callback event(s) were still held" in r.getMessage()
        and r.levelno == logging.WARNING
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]
