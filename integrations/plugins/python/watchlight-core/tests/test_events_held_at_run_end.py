"""A decision that ends the run delivers what the plugin still holds first.

Terminate, Revoke and SeverSubtree end the run in the decision path: the
handle turns terminal, the kill signal fires, the run's terminal event is
sent and its session is closed. A plugin that buffers lineage events (the
LangGraph callback handlers) overrides ``_deliver_held_events``; the
decision calls it after the run is ended locally and before the terminal
event and the session close, so the calls that led to the decision reach
lineage. These tests pin the order, that the decision holds whatever the
delivery does, and that the run ends with exactly one terminal event.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Tuple, Type

import pytest

from watchlight_core import (
    AgentRevokedError,
    BaseRunHandle,
    ExecutionTerminatedError,
    RunHandleState,
    SubtreeSeveredError,
)
from watchlight_core.telemetry import GovernanceTelemetry
from watchlight_core_testing import MockApdpClient

HELD = {"event_type": "tool_call_observed", "metadata": {"source": "held"}}

DECISIONS: List[Tuple[str, Type[BaseException]]] = [
    ("Terminate", ExecutionTerminatedError),
    ("Revoke", AgentRevokedError),
    ("SeverSubtree", SubtreeSeveredError),
]


class _Recording(MockApdpClient):
    """Records publishes and session closes in one ordered log."""

    def __init__(self) -> None:
        super().__init__()
        self.known_agents["agent-x"] = "uuid-x"
        self.log: List[Tuple[str, Any]] = []

    async def publish_events(self, run: Any, events: List[Dict[str, Any]]) -> bool:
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
        self.delivery_calls = 0
        self.behaviour = "deliver"
        self.state_at_delivery: Optional[RunHandleState] = None

    async def _deliver_held_events(self) -> None:
        self.delivery_calls += 1
        self.state_at_delivery = self._state
        if self.behaviour == "raise":
            raise RuntimeError("delivery failed")
        if self.behaviour == "cancel":
            raise asyncio.CancelledError()
        events = [dict(e, execution_id=self.execution_id) for e in self.held]
        self.held = []
        if not events:
            return
        await self._plugin.apdp.publish_events(self.run, events)
        for e in events:
            if e["event_type"] == "execution_completed":
                self.mark_execution_completed_emitted()
            elif e["event_type"] == "execution_failed":
                self.mark_execution_failed_emitted()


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

    log = _order(plugin)
    assert log == [
        ("event", "tool_call_observed"),
        ("event", "tool_call_observed"),
        ("event", "execution_failed"),
        ("close", h.run),
    ], log
    assert h.delivery_calls == 1
    # The run was already ended locally when its events were delivered.
    assert h.state_at_delivery in (RunHandleState.COMPLETED, RunHandleState.SEVERED)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision,error", DECISIONS)
async def test_a_delivered_terminal_event_is_the_only_one(
    decision: str, error: Type[BaseException]
) -> None:
    plugin = _Plugin()
    plugin.apdp.default_decision = decision
    h = _handle(plugin)
    h.held = [dict(HELD), {"event_type": "execution_completed"}]

    with pytest.raises(error):
        await h.authorize_action("execute", "Tool::scanner")

    assert _terminal(plugin, h.execution_id) == ["execution_completed"]
    assert plugin.apdp.log[-1][0] == "close"


@pytest.mark.asyncio
@pytest.mark.parametrize("decision,error", DECISIONS)
async def test_a_failing_delivery_does_not_weaken_the_decision(
    decision: str, error: Type[BaseException], caplog: pytest.LogCaptureFixture
) -> None:
    plugin = _Plugin()
    plugin.apdp.default_decision = decision
    h = _handle(plugin)
    h.behaviour = "raise"

    with pytest.raises(error):
        await h.authorize_action("execute", "Tool::scanner")

    assert _terminal(plugin, h.execution_id) == ["execution_failed"]
    assert plugin.apdp.log[-1][0] == "close"
    assert any("failed" in r.getMessage() and "RuntimeError" in r.getMessage() for r in caplog.records)
    # Every later call is still refused with the decision's error.
    with pytest.raises(error):
        await h.authorize_action("execute", "Tool::scanner")


@pytest.mark.asyncio
@pytest.mark.parametrize("decision,error", DECISIONS)
async def test_a_cancel_during_delivery_still_ends_the_run(
    decision: str, error: Type[BaseException]
) -> None:
    plugin = _Plugin()
    plugin.apdp.default_decision = decision
    h = _handle(plugin)
    h.behaviour = "cancel"

    with pytest.raises(asyncio.CancelledError):
        await h.authorize_action("execute", "Tool::scanner")

    assert _terminal(plugin, h.execution_id) == ["execution_failed"]
    assert plugin.apdp.log[-1][0] == "close"
    with pytest.raises(error):
        await h.authorize_action("execute", "Tool::scanner")


@pytest.mark.asyncio
async def test_a_severed_descendant_delivers_before_its_end() -> None:
    root_plugin, child_plugin = _Plugin(), _Plugin()
    root_plugin.apdp.default_decision = "SeverSubtree"
    root = _handle(root_plugin, "ses_root")
    child = _handle(child_plugin, "ses_child", parent=root)
    child.held = [dict(HELD)]

    with pytest.raises(SubtreeSeveredError):
        await root.authorize_action("execute", "Tool::scanner")
    for _ in range(100):
        if child_plugin.apdp.log and child_plugin.apdp.log[-1][0] == "close":
            break
        await asyncio.sleep(0.01)

    assert child._state == RunHandleState.SEVERED
    log = _order(child_plugin)
    assert log == [
        ("event", "tool_call_observed"),
        ("event", "execution_failed"),
        ("close", child.run),
    ], log


@pytest.mark.asyncio
async def test_the_default_handle_holds_nothing() -> None:
    plugin = _Plugin()
    plugin.apdp.default_decision = "Terminate"
    h = BaseRunHandle(plugin=plugin, agent_uuid="uuid-x", session_id="ses_x")
    h._aentered = True

    with pytest.raises(ExecutionTerminatedError):
        await h.authorize_action("execute", "Tool::scanner")

    log = _order(plugin)
    assert log == [("event", "execution_failed"), ("close", h.run)], log
