"""A run ended mid-run by a decision still delivers the events before it.

A Terminate, Revoke or SeverSubtree decision on a tool call ends the run in
the decision path: the SDK sends the run's terminal event and closes its
session before the ``async with`` block exits. The model and tool calls the
callback handler recorded before the decision are the ones that led to it,
so the plugin delivers them in the decision path, before that terminal
event and that close. These tests drive a real ``create_agent`` graph with
a scripted model against a recording backend; nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Tuple

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from watchlight_core_testing import MockApdpClient

from watchlight_core import run_handle as run_handle_mod

from watchlight_langgraph import WatchlightLangGraphPlugin

from .scripted_anthropic import ScriptedChat

AGENT_UUID = "11111111-1111-4111-8111-111111111111"
SOURCE = "langgraph.callback"
DECISIONS = ["Terminate", "Revoke", "SeverSubtree"]

agents = pytest.importorskip("langchain.agents")

_deleted: List[str] = []


@tool
def read_dataset() -> str:
    """Read the dataset."""
    return "rows=3"


@tool
def delete_dataset() -> str:
    """Delete the dataset."""
    _deleted.append("deleted")
    return "deleted"


def _call(name: str, call_id: str) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": call_id}])


class _Recording(MockApdpClient):
    """Allows every action but the one mapped; records publishes and
    session closes in one ordered log."""

    def __init__(self, decision: str) -> None:
        super().__init__(default_decision="Allow")
        self.known_agents["research-analyst"] = AGENT_UUID
        self.decisions[("execute", "delete_dataset")] = decision
        self.log: List[Tuple[str, Dict[str, Any]]] = []
        self.silent = False

    async def publish_events(self, run: Any, events: List[Dict[str, Any]]) -> bool:
        callback = any((e.get("metadata") or {}).get("source") == SOURCE for e in events)
        if callback and self.silent:
            await asyncio.Event().wait()
        for e in events:
            self.log.append(("event", e))
        return await super().publish_events(run, events)

    async def complete_session(self, run: Any) -> bool:
        self.log.append(("close", {}))
        return await super().complete_session(run)


def _plugin(backend: MockApdpClient) -> WatchlightLangGraphPlugin:
    plugin = WatchlightLangGraphPlugin(apdp_url="https://server.test")
    plugin.apdp = backend  # type: ignore[assignment]
    return plugin


def _is_callback(e: Dict[str, Any]) -> bool:
    return (e.get("metadata") or {}).get("source") == SOURCE


def _graph() -> Any:
    model = ScriptedChat(
        [
            _call("read_dataset", "call_1"),
            _call("delete_dataset", "call_2"),
            AIMessage(content="done"),
        ]
    )
    return agents.create_agent(model, [read_dataset, delete_dataset])


async def _run(backend: _Recording) -> Tuple[Any, BaseException]:
    handles: List[Any] = []
    graph = _graph()

    async def body() -> None:
        async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
            handles.append(handle)
            handle.callback_handler(async_handler=True)
            await graph.ainvoke({"messages": [HumanMessage("clean up the dataset")]})

    try:
        await asyncio.wait_for(body(), timeout=10)
    except BaseException as exc:  # noqa: BLE001 - the test inspects it
        return handles[0], exc
    raise AssertionError("the run-ending decision must stop the graph")


@pytest.fixture(autouse=True)
def _reset() -> None:
    _deleted.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", DECISIONS)
async def test_events_before_the_decision_reach_lineage_before_the_run_ends(
    decision: str,
) -> None:
    backend = _Recording(decision)

    handle, exc = await _run(backend)

    assert not _deleted, f"the refused tool must not run ({exc!r})"
    events = [e for (what, e) in backend.log if what == "event"]
    callback = [e for e in events if _is_callback(e)]
    kinds = [e["event_type"] for e in callback]
    assert kinds.count("api_request_observed") == 2, kinds
    assert any(
        e["event_type"] == "tool_call_observed"
        and e["payload"]["tool"]["identifier"] == "read_dataset"
        for e in callback
    ), kinds

    # Order: every callback event, then the run's one terminal event, then
    # the close of its session.
    order = [
        "callback" if what == "event" and _is_callback(e) else
        e.get("event_type") if what == "event" else "close"
        for (what, e) in backend.log
    ]
    order = [o for o in order if o != "execution_started"]
    last_callback = max(i for i, o in enumerate(order) if o == "callback")
    terminal = [i for i, o in enumerate(order) if o in ("execution_completed", "execution_failed")]
    close = order.index("close")
    assert len(terminal) == 1, order
    assert order[terminal[0]] == "execution_failed", order
    assert last_callback < terminal[0] < close, order
    assert order.count("close") == 1, order
    assert handle._completed  # noqa: SLF001


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", DECISIONS)
async def test_events_after_the_decision_are_not_sent(
    decision: str, caplog: pytest.LogCaptureFixture
) -> None:
    backend = _Recording(decision)

    with caplog.at_level(logging.INFO, logger="watchlight"):
        await _run(backend)

    closed_at = next(i for i, (what, _) in enumerate(backend.log) if what == "close")
    after = [e for (what, e) in backend.log[closed_at:] if what == "event"]
    assert after == [], "nothing is sent for the run after its session is closed"
    assert not any(
        r.levelno >= logging.WARNING and "missing from the run's lineage" in r.getMessage()
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


@pytest.mark.asyncio
async def test_a_backend_that_never_answers_does_not_hold_the_decision(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The send is on the decision path: a real client never waits on it,
    # and a backend without lanes (this one) is bounded. The decision still
    # ends the run, sends its terminal event and closes the session, and
    # the lost events are logged with their count.
    monkeypatch.setattr(run_handle_mod, "HELD_EVENTS_DECISION_PATH_TIMEOUT_SECONDS", 0.2)
    backend = _Recording("Terminate")
    backend.silent = True

    with caplog.at_level(logging.WARNING):
        handle, _ = await _run(backend)

    assert not _deleted
    order = [e.get("event_type") if what == "event" else "close" for (what, e) in backend.log]
    assert order.count("execution_failed") == 1, order
    assert order[-1] == "close", order
    assert any(
        "were not sent" in r.getMessage() and "missing from the run's lineage" in r.getMessage()
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]
