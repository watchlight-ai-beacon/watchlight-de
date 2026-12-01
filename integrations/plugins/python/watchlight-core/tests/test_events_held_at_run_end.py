"""A decision that ends the run sends what the plugin still holds first.

Terminate, Revoke and SeverSubtree end the run in the decision path: the
handle turns terminal, the kill signal fires, the run's terminal event is
sent and its session is closed. A plugin that buffers lineage events (the
LangGraph callback handlers) overrides ``_take_held_events``; the decision
takes them before it awaits anything and sends them on the decision path
(never waiting on lineage) ahead of the terminal event and the session
close, so the calls that led to the decision reach lineage. These tests pin
the order, that the decision holds whatever the send does, and that the
run ends with exactly one terminal event: the decision's.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional, Tuple, Type

import pytest

from watchlight_core import (
    AgentRevokedError,
    BaseRunHandle,
    ExecutionTerminatedError,
    RunHandleState,
    SubtreeSeveredError,
)
from watchlight_core import run_handle as run_handle_mod
from watchlight_core._lineage_retry import on_decision_path
from watchlight_core.telemetry import GovernanceTelemetry
from watchlight_core_testing import MockApdpClient

HELD = {"event_type": "tool_call_observed", "metadata": {"source": "held"}}

DECISIONS: List[Tuple[str, Type[BaseException]]] = [
    ("Terminate", ExecutionTerminatedError),
    ("Revoke", AgentRevokedError),
    ("SeverSubtree", SubtreeSeveredError),
]


class _Recording(MockApdpClient):
    """Records publishes and session closes in one ordered log. A publish
    of held events can be made to raise, be cancelled or never answer."""

    def __init__(self) -> None:
        super().__init__()
        self.known_agents["agent-x"] = "uuid-x"
        self.log: List[Tuple[str, Any, Any]] = []
        self.held_mode = "accept"
        self.held_on_decision_path: List[bool] = []

    async def publish_events(self, run: Any, events: List[Dict[str, Any]]) -> bool:
        if any((e.get("metadata") or {}).get("source") == "held" for e in events):
            self.held_on_decision_path.append(on_decision_path())
            if self.held_mode == "raise":
                raise RuntimeError("publish failed")
            if self.held_mode == "cancel":
                raise asyncio.CancelledError()
            if self.held_mode == "never":
                await asyncio.Event().wait()
        for e in events:
            self.log.append(("event", e.get("event_type"), e.get("execution_id")))
        return await super().publish_events(run, events)

    async def complete_session(self, run: Any) -> bool:
        self.log.append(("close", run, None))
        return await super().complete_session(run)


class _Plugin(GovernanceTelemetry):
    def __init__(self) -> None:
        super().__init__()
        self.apdp = _Recording()
        self.tenant_id = "tenant-acme"
        self.log_decisions = False
        self.kill_signal_registry = None


class _Holding(BaseRunHandle):
    """A plugin's handle that holds lineage events until the run ends."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.held: List[Dict[str, Any]] = []
        self.take_calls = 0
        self.take_raises = False
        self.state_at_take: Optional[RunHandleState] = None

    def _take_held_events(self) -> List[Dict[str, Any]]:
        self.take_calls += 1
        self.state_at_take = self._state
        if self.take_raises:
            raise RuntimeError("take failed")
        events = [dict(e, execution_id=self.execution_id) for e in self.held]
        self.held = []
        return events


def _handle(plugin: _Plugin, session: str = "ses_x", parent: Any = None) -> _Holding:
    h = _Holding(
        plugin=plugin, agent_uuid="uuid-x", session_id=session, parent_handle=parent
    )
    h._aentered = True
    return h


def _order(plugin: _Plugin) -> List[Tuple[str, Any]]:
    """The ordered log without the run's ``execution_started`` (sent at the
    first authorize, before anything these tests look at)."""
    return [
        (what, kind)
        for (what, kind, _) in plugin.apdp.log
        if kind != "execution_started"
    ]


def _terminal(plugin: _Plugin, execution_id: str) -> List[str]:
    return [
        kind
        for (what, kind, eid) in plugin.apdp.log
        if what == "event"
        and kind in ("execution_completed", "execution_failed")
        and eid == execution_id
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("decision,error", DECISIONS)
async def test_held_events_go_before_the_terminal_event_and_the_close(
    decision: str, error: Type[BaseException]
) -> None:
    plugin = _Plugin()
    plugin.apdp.default_decision = decision
    h = _handle(plugin)
    h.held = [dict(HELD), dict(HELD)]

    with pytest.raises(error):
        await h.authorize_action("execute", "Tool::scanner")

    assert _order(plugin) == [
        ("event", "tool_call_observed"),
        ("event", "tool_call_observed"),
        ("event", "execution_failed"),
        ("close", h.run),
    ], _order(plugin)
    assert h.take_calls == 1
    # Sent on the decision path: one attempt or queued, never waiting.
    assert plugin.apdp.held_on_decision_path == [True]
    # The run was already ended locally when its events were taken.
    assert h.state_at_take in (RunHandleState.COMPLETED, RunHandleState.SEVERED)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision,error", DECISIONS)
async def test_the_decision_is_the_only_terminal_event(
    decision: str, error: Type[BaseException]
) -> None:
    # A held execution_completed (the graph finished, then a later call got
    # the decision) is not sent: the run's terminal record is the decision.
    plugin = _Plugin()
    plugin.apdp.default_decision = decision
    h = _handle(plugin)
    h.held = [dict(HELD), {"event_type": "execution_completed", "metadata": {"source": "held"}}]

    with pytest.raises(error):
        await h.authorize_action("execute", "Tool::scanner")

    assert _terminal(plugin, h.execution_id) == ["execution_failed"]
    assert ("event", "tool_call_observed") in _order(plugin)
    assert plugin.apdp.log[-1][0] == "close"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["take_raises", "raise", "not_accepted"])
@pytest.mark.parametrize("decision,error", DECISIONS)
async def test_a_failing_send_does_not_weaken_the_decision(
    decision: str,
    error: Type[BaseException],
    mode: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _Plugin()
    plugin.apdp.default_decision = decision
    h = _handle(plugin)
    h.held = [dict(HELD)]
    if mode == "take_raises":
        h.take_raises = True
    elif mode == "raise":
        plugin.apdp.held_mode = "raise"
    else:
        original = plugin.apdp.publish_events

        async def refuse(run: Any, events: List[Dict[str, Any]]) -> bool:
            if any((e.get("metadata") or {}).get("source") == "held" for e in events):
                return False
            return await original(run, events)

        monkeypatch.setattr(plugin.apdp, "publish_events", refuse)

    with pytest.raises(error):
        await h.authorize_action("execute", "Tool::scanner")

    assert _terminal(plugin, h.execution_id) == ["execution_failed"]
    assert plugin.apdp.log[-1][0] == "close"
    assert any("missing from the run's lineage" in r.getMessage() for r in caplog.records)
    # Every later call is still refused with the decision's error.
    with pytest.raises(error):
        await h.authorize_action("execute", "Tool::scanner")


@pytest.mark.asyncio
@pytest.mark.parametrize("decision,error", DECISIONS)
async def test_a_cancel_during_the_send_still_ends_the_run(
    decision: str, error: Type[BaseException]
) -> None:
    plugin = _Plugin()
    plugin.apdp.default_decision = decision
    plugin.apdp.held_mode = "cancel"
    h = _handle(plugin)
    h.held = [dict(HELD)]

    with pytest.raises(asyncio.CancelledError):
        await h.authorize_action("execute", "Tool::scanner")

    assert _terminal(plugin, h.execution_id) == ["execution_failed"]
    assert plugin.apdp.log[-1][0] == "close"
    with pytest.raises(error):
        await h.authorize_action("execute", "Tool::scanner")


@pytest.mark.asyncio
@pytest.mark.parametrize("decision,error", DECISIONS)
async def test_a_backend_that_never_answers_holds_the_decision_only_briefly(
    decision: str, error: Type[BaseException], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_handle_mod, "HELD_EVENTS_DECISION_PATH_TIMEOUT_SECONDS", 0.2)
    plugin = _Plugin()
    plugin.apdp.default_decision = decision
    plugin.apdp.held_mode = "never"
    h = _handle(plugin)
    h.held = [dict(HELD)]

    started = time.monotonic()
    with pytest.raises(error):
        await asyncio.wait_for(h.authorize_action("execute", "Tool::scanner"), timeout=5)

    assert time.monotonic() - started < 2
    assert _terminal(plugin, h.execution_id) == ["execution_failed"]
    assert plugin.apdp.log[-1][0] == "close"


@pytest.mark.asyncio
async def test_a_severed_descendant_sends_its_events_before_its_end() -> None:
    root_plugin, child_plugin = _Plugin(), _Plugin()
    root_plugin.apdp.default_decision = "SeverSubtree"
    root = _handle(root_plugin, "ses_root")
    child = _handle(child_plugin, "ses_child", parent=root)
    child.held = [dict(HELD)]

    with pytest.raises(SubtreeSeveredError):
        await root.authorize_action("execute", "Tool::scanner")
    # Taken in the walk, before anything awaited: the descendant's own
    # close, woken by the kill signal, cannot drop them first.
    assert child.take_calls == 1 and child.held == []
    for _ in range(100):
        if child_plugin.apdp.log and child_plugin.apdp.log[-1][0] == "close":
            break
        await asyncio.sleep(0.01)

    assert child._state == RunHandleState.SEVERED
    assert _order(child_plugin) == [
        ("event", "tool_call_observed"),
        ("event", "execution_failed"),
        ("close", child.run),
    ], _order(child_plugin)


@pytest.mark.asyncio
async def test_the_default_handle_holds_nothing() -> None:
    plugin = _Plugin()
    plugin.apdp.default_decision = "Terminate"
    h = BaseRunHandle(plugin=plugin, agent_uuid="uuid-x", session_id="ses_x")
    h._aentered = True

    with pytest.raises(ExecutionTerminatedError):
        await h.authorize_action("execute", "Tool::scanner")

    assert _order(plugin) == [("event", "execution_failed"), ("close", h.run)]
