"""A run halts when governance cannot be reached.

- An authorize answer with ``refusal == "unreachable"``, or a spawn refused
  because governance did not answer, halts the run tree: the root and every
  sub-agent, whichever handle the refusal happened on.
- ``ensure_not_halted()`` raises :class:`GovernanceUnavailable` from then on,
  and every governed call on the tree raises it before anything is sent.
- The halt is never cleared, even when governance answers again.
- A policy deny, an invalid request, a scope refusal or a missing intent never
  halts a run.
- A halted run ends with exactly one terminal ``execution_failed`` carrying
  ``reason_code`` ``governance_unavailable``, never ``execution_completed``.
  The event is held through a publish outage and sent once governance is back.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from typing import Any, Dict, List, Optional

import pytest

import watchlight_core.run_handle as run_handle_mod
from watchlight_core import (
    GOVERNANCE_UNAVAILABLE,
    BaseRunHandle,
    ExecutionFailedReasonCode,
    GovernanceHalt,
    GovernanceRefused,
    GovernanceUnavailable,
    InterceptorKillRegistry,
    ParentRunUncredentialed,
    RunHandleInvalidated,
    RunUncredentialed,
    ScopeAttenuationDenied,
    SidecarRunActive,
    WatchlightError,
)
from watchlight_core.events_schema import ExecutionFailedPayload
from watchlight_core.results import unreachable_deny
from watchlight_core_testing import MockApdpClient
from watchlight_core_testing.conformance import (
    assert_payload_schema_conformance,
    check_execution_started_precedes_non_lifecycle_events,
)

CHILD_INTENT = {"category": "audit q3 invoices", "objective": "Delegated sub-task"}


class _Plugin:
    def __init__(self, apdp: MockApdpClient) -> None:
        self.apdp = apdp
        self.tenant_id = "tenant-a"
        self.log_decisions = False
        self.last_governance_mode = "unmeasured"
        self.last_session_id: Optional[str] = None
        self.last_manifest: Optional[Dict[str, Any]] = None
        self.last_plan_validation: Optional[Dict[str, Any]] = None
        self.last_proposed_plan: Optional[Any] = None
        self.last_actions_allowed = 0
        self.last_actions_denied = 0
        self.kill_signal_registry: Optional[InterceptorKillRegistry] = None


class _Backend(MockApdpClient):
    """Counts every governed call, and can be made unreachable."""

    def __init__(self) -> None:
        super().__init__(default_decision="Allow")
        self.unreachable = False
        self.calls: Dict[str, int] = {"authorize": 0, "spawn": 0, "plan": 0, "preflight": 0}

    async def authorize(self, *args: Any, **kwargs: Any) -> Any:
        self.calls["authorize"] += 1
        if self.unreachable:
            return unreachable_deny("governance unreachable")
        return await super().authorize(*args, **kwargs)

    async def spawn_subagent(self, parent: Any, request: Dict[str, Any]) -> Dict[str, Any]:
        self.calls["spawn"] += 1
        return await super().spawn_subagent(parent, request)

    async def submit_plan(self, *args: Any, **kwargs: Any) -> Any:
        self.calls["plan"] += 1
        return await super().submit_plan(*args, **kwargs)

    async def preflight_step(self, *args: Any, **kwargs: Any) -> Any:
        self.calls["preflight"] += 1
        return await super().preflight_step(*args, **kwargs)

    def governed_calls(self) -> int:
        return sum(self.calls.values())


def _root(apdp: Optional[_Backend] = None) -> BaseRunHandle:
    apdp = apdp or _Backend()
    session_id = f"ses_{uuid.uuid4()}"
    handle = BaseRunHandle(
        plugin=_Plugin(apdp),
        agent_uuid="00000000-0000-0000-0000-000000000001",
        session_id=session_id,
        run_handle_id=str(uuid.uuid4()),
        run=apdp.open_run(session_id, "00000000-0000-0000-0000-000000000001"),
    )
    handle._aentered = True
    return handle


async def _child(parent: BaseRunHandle) -> BaseRunHandle:
    return await parent.spawn_subagent(child_label="research", child_intent=CHILD_INTENT)


def _terminals(apdp: MockApdpClient, execution_id: str) -> List[Dict[str, Any]]:
    return [
        e
        for e in apdp.published_events
        if e["execution_id"] == execution_id
        and e["event_type"] in ("execution_completed", "execution_failed")
    ]


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_handle_mod, "HALT_RESEND_FIRST_DELAY_SECONDS", 0.001)
    monkeypatch.setattr(run_handle_mod, "HALT_RESEND_MAX_DELAY_SECONDS", 0.005)
    monkeypatch.setattr(run_handle_mod, "HALT_END_WAIT_SECONDS", 0.05)


# ─── The error types ─────────────────────────────────────────────────


def test_governance_unavailable_is_a_governance_halt_and_still_a_watchlight_error() -> None:
    assert issubclass(GovernanceUnavailable, GovernanceHalt)
    assert issubclass(GovernanceUnavailable, WatchlightError)
    assert not issubclass(GovernanceHalt, WatchlightError)
    assert GovernanceHalt.code == "governance_halt"
    assert GovernanceUnavailable.code == GOVERNANCE_UNAVAILABLE == "governance_unavailable"
    # A refusal the server decided, and a run refused for its missing
    # credential, are not halts: the run tree goes on. They still refuse
    # (WatchlightError), with a code of their own.
    for cls in (GovernanceRefused, RunUncredentialed, ParentRunUncredentialed):
        assert issubclass(cls, WatchlightError)
        assert not issubclass(cls, GovernanceHalt)
    assert issubclass(ParentRunUncredentialed, RunUncredentialed)
    assert issubclass(SidecarRunActive, GovernanceUnavailable)
    assert RunUncredentialed.code == "run_uncredentialed"
    assert ParentRunUncredentialed.code == "parent_run_uncredentialed"
    assert SidecarRunActive.code == "sidecar_run_active"
    refused = GovernanceRefused("no", status_code=403, error="agent_trust_revoked")
    assert refused.code == "agent_trust_revoked"
    # Policy-class errors are not halts.
    for cls in (ScopeAttenuationDenied, RunHandleInvalidated):
        assert not issubclass(cls, GovernanceHalt)


def test_egress_connect_refused_keeps_both_bases() -> None:
    from watchlight_core.attribution import EgressConnectRefused, EgressRefused

    exc = EgressConnectRefused("unreachable")
    assert isinstance(exc, ConnectionRefusedError) and isinstance(exc, GovernanceHalt)
    assert EgressRefused.code == "egress_refused"


# ─── What halts, and where ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_unreachable_authorize_halts_the_root_and_its_children() -> None:
    apdp = _Backend()
    root = _root(apdp)
    child = await _child(root)
    grandchild = await _child(child)
    assert not root.is_halted()

    apdp.unreachable = True
    result = await root.authorize_action_detailed("execute", "Tool::search")
    assert result.is_deny() and result.refusal == "unreachable"
    assert root.is_halted() and child.is_halted() and grandchild.is_halted()


@pytest.mark.asyncio
async def test_unreachable_in_a_child_halts_the_root_and_its_siblings() -> None:
    apdp = _Backend()
    root = _root(apdp)
    child = await _child(root)
    sibling = await _child(root)

    apdp.unreachable = True
    result = await child.authorize_action_detailed("execute", "Tool::search")
    assert result.refusal == "unreachable"
    assert child.is_halted() and root.is_halted() and sibling.is_halted()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [GovernanceUnavailable("spawn: transport failed"), RuntimeError("backend bug")],
    ids=["governance_unavailable", "backend_raised"],
)
async def test_a_spawn_governance_did_not_answer_halts_the_tree(error: Exception) -> None:
    apdp = _Backend()
    root = _root(apdp)
    child = await _child(root)
    apdp.spawn_error_override = error
    with pytest.raises(GovernanceUnavailable):
        await _child(child)
    assert child.is_halted() and root.is_halted()


# ─── What never halts ────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["Deny", "needs_approval", "Allow"])
async def test_a_decision_never_halts(decision: str) -> None:
    apdp = _Backend()
    apdp.default_decision = decision
    root = _root(apdp)
    child = await _child(root)
    await child.authorize_action_detailed("execute", "Tool::search")
    await root.authorize_action_detailed("execute", "Tool::search")
    assert not root.is_halted() and not child.is_halted()
    root.ensure_not_halted()
    # And the run goes on.
    await root.authorize_action_detailed("execute", "Tool::search")


@pytest.mark.asyncio
async def test_an_invalid_request_never_halts() -> None:
    root = _root()
    # A category without an objective is refused locally (invalid_request).
    result = await root.authorize_action_detailed(
        "execute", "Tool::search", intent={"category": "audit q3 invoices"}
    )
    assert result.refusal == "invalid_request"
    assert not root.is_halted()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [RuntimeError("boom"), ValueError("unreadable"), ConnectionError("down"), TypeError("None[...]")],
)
async def test_any_backend_exception_is_unreachable_and_halts(error: Exception) -> None:
    apdp = _Backend()

    async def fail(*_a: Any, **_k: Any) -> Any:
        raise error

    apdp.authorize = fail  # type: ignore[method-assign]
    root = _root(apdp)
    result = await root.authorize_action_detailed("read", "dataset")
    assert (result.decision, result.refusal) == ("deny", "unreachable")
    assert root.is_halted()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ScopeAttenuationDenied("scope_attenuation_violation"),
        RunHandleInvalidated("run_handle_invalidated"),
        GovernanceRefused("refused", status_code=403, error="delegation_chain_not_trusted"),
        ParentRunUncredentialed("no parent credential"),
    ],
    ids=["scope", "handle_invalidated", "refused", "uncredentialed"],
)
async def test_a_spawn_refusal_that_is_a_decision_never_halts(error: Exception) -> None:
    apdp = _Backend()
    root = _root(apdp)
    apdp.spawn_error_override = error
    with pytest.raises(type(error)):
        await _child(root)
    assert not root.is_halted()


@pytest.mark.asyncio
async def test_a_spawn_without_an_intent_never_halts() -> None:
    root = _root()
    with pytest.raises(ValueError):
        await root.spawn_subagent(child_label="research", child_intent={})
    assert not root.is_halted()


# ─── After the halt ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_ensure_not_halted_raises_once_halted() -> None:
    apdp = _Backend()
    root = _root(apdp)
    child = await _child(root)
    root.ensure_not_halted()
    child.ensure_not_halted()
    apdp.unreachable = True
    await child.authorize_action_detailed("execute", "Tool::search")
    for handle in (root, child):
        with pytest.raises(GovernanceUnavailable) as info:
            handle.ensure_not_halted()
        assert isinstance(info.value, GovernanceHalt)
        assert info.value.code == "governance_unavailable"


@pytest.mark.asyncio
async def test_every_governed_call_refuses_before_anything_is_sent() -> None:
    apdp = _Backend()
    root = _root(apdp)
    child = await _child(root)
    apdp.unreachable = True
    await root.authorize_action_detailed("execute", "Tool::search")
    apdp.unreachable = False  # even an answering backend is never called
    sent = apdp.governed_calls()

    for handle in (root, child):
        denied = handle._plugin.last_actions_denied
        with pytest.raises(GovernanceUnavailable):
            await handle.authorize_action("execute", "Tool::search")
        with pytest.raises(GovernanceUnavailable):
            await handle.authorize_action_detailed("execute", "Tool::search")
        with pytest.raises(GovernanceUnavailable):
            await _child(handle)
        with pytest.raises(GovernanceUnavailable):
            await handle.submit_plan(["search"])
        with pytest.raises(GovernanceUnavailable):
            await handle.preflight_step("execute", "Tool::search")
        assert handle._plugin.last_actions_denied == denied + 2
    assert apdp.governed_calls() == sent


@pytest.mark.asyncio
async def test_a_halted_run_still_records_what_happened() -> None:
    apdp = _Backend()
    root = _root(apdp)
    apdp.unreachable = True
    await root.authorize_action_detailed("execute", "Tool::search")
    await root.publish_observation(
        "tool_call_observed",
        {
            "tool": {"resource_type": "tool", "identifier": "search"},
            "action": {"action": "execute"},
            "input_summary": "q=x",
        },
    )
    assert any(e["event_type"] == "tool_call_observed" for e in apdp.published_events)


@pytest.mark.asyncio
async def test_the_halt_is_never_cleared() -> None:
    apdp = _Backend()
    root = _root(apdp)
    apdp.unreachable = True
    await root.authorize_action_detailed("execute", "Tool::search")
    apdp.unreachable = False  # governance is reachable again
    with pytest.raises(GovernanceUnavailable):
        await root.authorize_action_detailed("execute", "Tool::search")
    assert root._halt_state.set("authorize") is False
    assert root.is_halted()
    # A sub-agent built under the halted tree is halted from the start.
    late = BaseRunHandle(
        plugin=root._plugin, agent_uuid=root.agent_uuid, session_id="ses_late", parent_handle=root
    )
    assert late.is_halted()


# ─── The terminal event ──────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["complete", "terminate", "async_with_error", "async_with_clean"])
async def test_a_halted_run_ends_with_one_governance_unavailable_failure(end: str) -> None:
    apdp = _Backend()
    session_id = f"ses_{uuid.uuid4()}"
    root = BaseRunHandle(
        plugin=_Plugin(apdp),
        agent_uuid="00000000-0000-0000-0000-000000000001",
        session_id=session_id,
        run=apdp.open_run(session_id, "00000000-0000-0000-0000-000000000001"),
    )
    if end.startswith("async_with"):
        with pytest.raises(GovernanceUnavailable) if end == "async_with_error" else _no_raise():
            async with root:
                apdp.unreachable = True
                await root.authorize_action_detailed("execute", "Tool::search")
                if end == "async_with_error":
                    root.ensure_not_halted()
    else:
        async with root:
            apdp.unreachable = True
            await root.authorize_action_detailed("execute", "Tool::search")
            if end == "complete":
                await root.complete()
            else:
                await root.terminate("run_failed: GovernanceUnavailable")

    (terminal,) = _terminals(apdp, root.execution_id)
    assert terminal["event_type"] == "execution_failed"
    assert terminal["payload"]["reason_code"] == "governance_unavailable"
    # What ended the run stays on the event, apart from the reason code.
    if end in ("terminate", "async_with_error"):
        assert terminal["payload"]["error_type"] == "GovernanceUnavailable"
        assert terminal["payload"]["error"].endswith("; run_failed: GovernanceUnavailable")
    else:
        assert "error_type" not in terminal["payload"]
    assert terminal["payload"]["error"].startswith("governance_unavailable: ")
    # The event schema and the conformance invariants accept it.
    payload = ExecutionFailedPayload.model_validate(terminal["payload"])
    assert payload.reason_code is ExecutionFailedReasonCode.GOVERNANCE_UNAVAILABLE
    assert_payload_schema_conformance(terminal)
    check_execution_started_precedes_non_lifecycle_events(apdp.published_events)
    # The session is closed once the event is accepted.
    assert await root.flush_lineage() is True
    assert session_id in apdp._closed_sessions


def test_the_reason_code_is_a_closed_set() -> None:
    with pytest.raises(Exception):
        ExecutionFailedPayload.model_validate({"error": "x", "reason_code": "something_else"})
    assert ExecutionFailedPayload.model_validate({"error": "x"}).reason_code is None


@pytest.mark.asyncio
async def test_each_halted_handle_writes_its_own_one_terminal_event() -> None:
    apdp = _Backend()
    root = _root(apdp)
    child = await _child(root)
    apdp.unreachable = True
    await child.authorize_action_detailed("execute", "Tool::search")
    await child.complete()
    await root.complete()
    await root.complete()
    await child.terminate("again")
    for handle in (root, child):
        (terminal,) = _terminals(apdp, handle.execution_id)
        assert terminal["payload"]["reason_code"] == "governance_unavailable"


@pytest.mark.asyncio
async def test_a_terminal_event_a_framework_already_wrote_is_not_doubled() -> None:
    apdp = _Backend()
    root = _root(apdp)
    apdp.unreachable = True
    await root.authorize_action_detailed("execute", "Tool::search")
    root.mark_execution_failed_emitted()
    await root.complete()
    assert _terminals(apdp, root.execution_id) == []


@pytest.mark.asyncio
async def test_the_terminal_event_survives_a_publish_outage() -> None:
    apdp = _Backend()
    root = _root(apdp)
    apdp.unreachable = True
    await root.authorize_action_detailed("execute", "Tool::search")

    attempts: List[str] = []
    service_back = asyncio.Event()
    accepted: List[Dict[str, Any]] = []

    async def publish(run: Any, events: List[Dict[str, Any]]) -> bool:
        for event in events:
            attempts.append(event["event_id"])
        if not service_back.is_set():
            return False
        accepted.extend(events)
        return True

    apdp.publish_events = publish  # type: ignore[method-assign]
    await root.complete()  # returns after its bounded wait; nothing accepted
    assert accepted == [] and len(attempts) >= 2
    assert root.session_id not in apdp._closed_sessions
    assert await root.flush_lineage(timeout_s=0.02) is False

    service_back.set()
    assert await root.flush_lineage(timeout_s=5) is True
    (terminal,) = accepted
    assert terminal["event_type"] == "execution_failed"
    assert terminal["payload"]["reason_code"] == "governance_unavailable"
    # Every attempt sent the same event, so a duplicate delivery dedupes.
    assert set(attempts) == {terminal["event_id"]}
    assert root.session_id in apdp._closed_sessions


@pytest.mark.asyncio
async def test_a_publish_that_raises_is_retried_too() -> None:
    apdp = _Backend()
    root = _root(apdp)
    apdp.unreachable = True
    await root.authorize_action_detailed("execute", "Tool::search")
    calls = {"n": 0}
    original = apdp.publish_events

    async def flaky(run: Any, events: List[Dict[str, Any]]) -> bool:
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("down")
        return await original(run, events)

    apdp.publish_events = flaky  # type: ignore[method-assign]
    await root.complete()
    assert await root.flush_lineage(timeout_s=5) is True
    assert len(_terminals(apdp, root.execution_id)) == 1


# ─── Concurrency ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_two_tasks_refused_at_once_produce_one_terminal_event() -> None:
    apdp = _Backend()
    root = _root(apdp)
    child = await _child(root)
    gate = asyncio.Event()
    in_flight = {"n": 0}

    async def slow_unreachable(*_a: Any, **_k: Any) -> Any:
        in_flight["n"] += 1
        await gate.wait()
        return unreachable_deny("governance unreachable")

    apdp.authorize = slow_unreachable  # type: ignore[method-assign]
    first = asyncio.ensure_future(root.authorize_action_detailed("execute", "Tool::a"))
    second = asyncio.ensure_future(root.authorize_action_detailed("execute", "Tool::b"))
    third = asyncio.ensure_future(child.authorize_action_detailed("execute", "Tool::c"))
    await _bounded(_until(lambda: in_flight["n"] >= 3))
    gate.set()
    results = await _bounded(asyncio.gather(first, second, third))
    assert all(r.refusal == "unreachable" for r in results)
    assert root.is_halted()

    await _bounded(asyncio.gather(root.complete(), root.terminate("x"), root.complete()))
    await _bounded(asyncio.gather(child.complete(), child.terminate("x")))
    assert len(_terminals(apdp, root.execution_id)) == 1
    assert len(_terminals(apdp, child.execution_id)) == 1


def test_the_halt_flag_is_set_once_across_threads() -> None:
    root = _root()
    barrier = threading.Barrier(16)
    firsts: List[bool] = []
    lock = threading.Lock()

    def halt() -> None:
        barrier.wait()
        first = root._halt_state.set("authorize")
        with lock:
            firsts.append(first)

    threads = [threading.Thread(target=halt) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert firsts.count(True) == 1 and root.is_halted()


class _no_raise:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_: Any) -> bool:
        return False


# ─── Every way a child is built shares the halt ──────────────────────


def _hand_built_child(root: BaseRunHandle, apdp: _Backend) -> BaseRunHandle:
    """A child built the way a plugin that cannot pass ``parent_handle``
    builds one (the Pydantic AI plugin): constructed alone, then linked to
    its parent and registered."""
    import weakref

    session_id = f"ses_{uuid.uuid4()}"
    child = BaseRunHandle(
        plugin=root._plugin,
        agent_uuid=root.agent_uuid,
        session_id=session_id,
        run=apdp.open_run(session_id, root.agent_uuid),
    )
    child._parent_handle_ref = weakref.ref(root)
    root._register_child_handle(child)
    child._aentered = True
    return child


@pytest.mark.asyncio
async def test_a_child_registered_by_hand_shares_the_halt() -> None:
    apdp = _Backend()
    root = _root(apdp)
    child = _hand_built_child(root, apdp)
    apdp.unreachable = True
    await root.authorize_action_detailed("execute", "Tool::search")
    apdp.unreachable = False
    assert child.is_halted()
    before = apdp.calls["authorize"]
    with pytest.raises(GovernanceUnavailable):
        await child.authorize_action_detailed("execute", "Tool::search")
    assert apdp.calls["authorize"] == before


@pytest.mark.asyncio
async def test_a_halt_in_a_child_registered_by_hand_halts_its_parent() -> None:
    apdp = _Backend()
    root = _root(apdp)
    child = _hand_built_child(root, apdp)
    apdp.unreachable = True
    await child.authorize_action_detailed("execute", "Tool::search")
    assert root.is_halted()


def test_a_child_that_only_names_its_parent_shares_the_halt() -> None:
    # Neither parent_handle nor registration: the parent reference alone
    # joins the flags on the first read.
    import weakref

    apdp = _Backend()
    root = _root(apdp)
    child = BaseRunHandle(plugin=root._plugin, agent_uuid=root.agent_uuid, session_id="ses_ref")
    child._parent_handle_ref = weakref.ref(root)
    root._halt_run("authorize")
    assert child.is_halted()


def test_a_halt_a_child_had_before_it_joined_moves_to_the_tree() -> None:
    apdp = _Backend()
    root = _root(apdp)
    child = BaseRunHandle(plugin=root._plugin, agent_uuid=root.agent_uuid, session_id="ses_early")
    child._halt_run("authorize")
    root._register_child_handle(child)
    assert root.is_halted()


# ─── An in-flight call on a tree that halted ─────────────────────────


@pytest.mark.asyncio
async def test_an_allow_that_lands_after_the_halt_is_refused() -> None:
    apdp = _Backend()
    root = _root(apdp)
    await root.authorize_action_detailed("execute", "Tool::warm")  # start written
    gate = asyncio.Event()
    original = MockApdpClient.authorize

    async def authorize(*args: Any, **kwargs: Any) -> Any:
        apdp.calls["authorize"] += 1
        if kwargs.get("resource", "").endswith('slow"'):
            await gate.wait()
            return await original(apdp, *args, **kwargs)
        return unreachable_deny("governance unreachable")

    apdp.authorize = authorize  # type: ignore[method-assign]
    slow = asyncio.ensure_future(root.authorize_action_detailed("execute", "slow"))
    await _bounded(_until(lambda: apdp.calls["authorize"] >= 2))
    fast = await _bounded(root.authorize_action_detailed("execute", "fast"))
    assert fast.refusal == "unreachable" and root.is_halted()
    allowed_before = root._plugin.last_actions_allowed
    gate.set()
    with pytest.raises(GovernanceUnavailable):
        await _bounded(slow)
    # The Allow is not counted: the action did not run.
    assert root._plugin.last_actions_allowed == allowed_before


@pytest.mark.asyncio
async def test_a_call_waiting_on_its_start_is_not_sent_after_the_halt() -> None:
    apdp = _Backend()
    root = _root(apdp)
    await root.authorize_action_detailed("execute", "Tool::warm")  # root started
    child = await _child(root)
    child._emitted_execution_started_for.discard(child.execution_id)
    gate = asyncio.Event()
    original = apdp.publish_events

    async def publish(run: Any, events: List[Dict[str, Any]]) -> bool:
        if any(e["event_type"] == "execution_started" for e in events):
            await gate.wait()
        return await original(run, events)

    apdp.publish_events = publish  # type: ignore[method-assign]
    waiting = asyncio.ensure_future(child.authorize_action_detailed("execute", "Tool::x"))
    await asyncio.sleep(0.01)
    apdp.unreachable = True
    await root.authorize_action_detailed("execute", "Tool::y")
    apdp.unreachable = False
    sent = apdp.calls["authorize"]
    gate.set()
    with pytest.raises(GovernanceUnavailable):
        await _bounded(waiting)
    assert apdp.calls["authorize"] == sent


# ─── Every other way governance gives no answer halts ────────────────


@pytest.mark.asyncio
async def test_a_start_that_is_not_accepted_halts_the_tree() -> None:
    apdp = _Backend()
    root = _root(apdp)
    await root.authorize_action_detailed("execute", "Tool::warm")
    child = await _child(root)
    child._emitted_execution_started_for.discard(child.execution_id)

    async def refuse(run: Any, events: List[Dict[str, Any]]) -> bool:
        return False

    apdp.publish_events = refuse  # type: ignore[method-assign]
    with pytest.raises(GovernanceUnavailable):
        await child.authorize_action_detailed("execute", "Tool::x")
    assert root.is_halted() and child.is_halted()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["unreadable", "no_child_run", "parent_run", "other_agent"])
async def test_a_spawn_answer_the_sdk_refuses_halts_the_tree(answer: str) -> None:
    apdp = _Backend()
    root = _root(apdp)
    original = apdp.spawn_subagent

    async def spawn(parent: Any, request: Dict[str, Any]) -> Dict[str, Any]:
        if answer == "unreadable":
            return {"nonsense": 1}
        response = await original(parent, request)
        if answer == "no_child_run":
            response["child_run"] = None
        elif answer == "parent_run":
            response["child_run"] = root.run
        else:
            response["child_agent_id"] = str(uuid.uuid4())
        return response

    apdp.spawn_subagent = spawn  # type: ignore[method-assign]
    with pytest.raises(GovernanceUnavailable):
        await _child(root)
    assert root.is_halted()


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["plan", "preflight"])
async def test_no_answer_to_a_plan_or_preflight_halts_the_tree(call: str) -> None:
    apdp = _Backend()
    root = _root(apdp)

    async def no_answer(*_a: Any, **_k: Any) -> Any:
        return None

    if call == "plan":
        apdp.submit_plan = no_answer  # type: ignore[method-assign]
        await root.submit_plan(["search"])
    else:
        apdp.preflight_step = no_answer  # type: ignore[method-assign]
        await root.preflight_step("execute", "Tool::search")
    assert root.is_halted()


@pytest.mark.asyncio
async def test_a_plugin_handle_that_overrides_a_governed_call_halts_on_a_governance_halt() -> None:
    class _PluginHandle(BaseRunHandle):
        async def spawn_subagent(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
            raise GovernanceUnavailable("the plugin's spawn got no answer")

    apdp = _Backend()
    session_id = f"ses_{uuid.uuid4()}"
    root = _PluginHandle(
        plugin=_Plugin(apdp),
        agent_uuid="00000000-0000-0000-0000-000000000001",
        session_id=session_id,
        run=apdp.open_run(session_id, "00000000-0000-0000-0000-000000000001"),
    )
    root._aentered = True
    with pytest.raises(GovernanceUnavailable):
        await root.spawn_subagent(child_label="x", child_intent=CHILD_INTENT)
    assert root.is_halted()


# ─── The provider-hosted tool gate ───────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "error", "not_a_result"])
async def test_the_hosted_tool_gate_halts_the_tree_when_it_gets_no_decision(failure: str) -> None:
    from watchlight_core.hosted_tools import HostedToolTurn, authorize_hosted_tools

    apdp = _Backend()
    root = _root(apdp)

    async def authorize(*_a: Any, **_k: Any) -> Any:
        if failure == "timeout":
            await asyncio.sleep(10)
        if failure == "error":
            raise ConnectionError("down")
        return {"decision": "Allow", "details": {}}

    calls = {"n": 0}
    original = root.authorize_action_detailed

    async def detailed(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if failure == "not_a_result":
            return "allow"
        if failure == "error":
            raise ConnectionError("down")
        return await original(*args, **kwargs)

    apdp.authorize = authorize  # type: ignore[method-assign]
    root.authorize_action_detailed = detailed  # type: ignore[method-assign]
    gate = await authorize_hosted_tools(
        root, [{"type": "web_search"}], HostedToolTurn(), provider="openai", timeout_seconds=0.05
    )
    assert not gate.allowed and gate.result.refusal == "unreachable"
    assert root.is_halted()


@pytest.mark.asyncio
async def test_the_hosted_tool_gate_raises_on_a_halted_tree() -> None:
    from watchlight_core.hosted_tools import HostedToolTurn, authorize_hosted_tools

    apdp = _Backend()
    root = _root(apdp)
    apdp.unreachable = True
    await root.authorize_action_detailed("execute", "Tool::search")
    with pytest.raises(GovernanceUnavailable):
        await authorize_hosted_tools(root, [{"type": "web_search"}], HostedToolTurn(), provider="openai")


# ─── An event that can never be accepted is not retried forever ──────


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["run_uncredentialed", "http_401"])
async def test_a_terminal_event_the_server_refuses_stops_and_logs_an_error(
    reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    from watchlight_core._lineage_retry import record_direct_refusal

    apdp = _Backend()
    root = _root(apdp)
    apdp.unreachable = True
    await root.authorize_action_detailed("execute", "Tool::search")
    attempts = {"n": 0}

    async def refuse(run: Any, events: List[Dict[str, Any]]) -> bool:
        attempts["n"] += 1
        record_direct_refusal(reason)
        return False

    apdp.publish_events = refuse  # type: ignore[method-assign]
    with caplog.at_level("ERROR", logger="watchlight_core.run_handle"):
        await root.complete()
        assert await root.flush_lineage(timeout_s=5) is False
    assert attempts["n"] == 1
    assert any(
        r.levelname == "ERROR" and "can never be accepted" in r.getMessage() and reason in r.getMessage()
        for r in caplog.records
    )
    assert root.session_id in apdp._closed_sessions


@pytest.mark.asyncio
async def test_a_terminal_event_still_held_at_exit_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    apdp = _Backend()
    root = _root(apdp)
    apdp.unreachable = True
    await root.authorize_action_detailed("execute", "Tool::search")

    async def down(run: Any, events: List[Dict[str, Any]]) -> bool:
        return False

    apdp.publish_events = down  # type: ignore[method-assign]
    await root.complete()
    assert run_handle_mod._HALT_ATEXIT_REGISTERED
    with caplog.at_level("ERROR", logger="watchlight_core.run_handle"):
        run_handle_mod._log_held_terminal_events_at_exit()
    assert any(
        r.levelname == "ERROR" and root.execution_id in r.getMessage() for r in caplog.records
    )
    root._halt_delivery.cancel()  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_a_plugin_refusal_with_its_own_code_does_not_halt_the_tree() -> None:
    class _SiblingLive(GovernanceUnavailable):
        code = "sibling_subagent_live"

    class _PluginHandle(BaseRunHandle):
        async def spawn_subagent(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
            raise _SiblingLive("a sibling sub-agent is still live")

    apdp = _Backend()
    session_id = f"ses_{uuid.uuid4()}"
    root = _PluginHandle(
        plugin=_Plugin(apdp),
        agent_uuid="00000000-0000-0000-0000-000000000001",
        session_id=session_id,
        run=apdp.open_run(session_id, "00000000-0000-0000-0000-000000000001"),
    )
    root._aentered = True
    with pytest.raises(_SiblingLive):
        await root.spawn_subagent(child_label="x", child_intent=CHILD_INTENT)
    assert not root.is_halted()


# ─── A bound on the wait: timeout_s and halt() ───────────────────────


class _Parked(_Backend):
    """A backend whose calls named in ``park`` never answer."""

    def __init__(self, park: str) -> None:
        super().__init__()
        self.park = park
        self.parked = asyncio.Event()

    async def _maybe_park(self, name: str) -> None:
        if self.park == name:
            self.parked.set()
            await asyncio.Event().wait()

    async def authorize(self, *args: Any, **kwargs: Any) -> Any:
        if self.park == "authorize":
            self.calls["authorize"] += 1
            await self._maybe_park("authorize")
        return await super().authorize(*args, **kwargs)

    async def spawn_subagent(self, parent: Any, request: Dict[str, Any]) -> Dict[str, Any]:
        if self.park == "spawn":
            self.calls["spawn"] += 1
            await self._maybe_park("spawn")
        return await super().spawn_subagent(parent, request)

    async def submit_plan(self, *args: Any, **kwargs: Any) -> Any:
        if self.park == "plan":
            self.calls["plan"] += 1
            await self._maybe_park("plan")
        return await super().submit_plan(*args, **kwargs)

    async def preflight_step(self, *args: Any, **kwargs: Any) -> Any:
        if self.park == "preflight":
            self.calls["preflight"] += 1
            await self._maybe_park("preflight")
        return await super().preflight_step(*args, **kwargs)


#: A test-side bound on every await that could hang, so a regression fails
#: instead of hanging the suite.
TEST_BOUND_SECONDS = 10


async def _bounded(awaitable: Any) -> Any:
    return await asyncio.wait_for(awaitable, TEST_BOUND_SECONDS)


async def _until(ready: Any) -> None:
    while not ready():
        await asyncio.sleep(0)


def _bounded_call(handle: BaseRunHandle, call: str, timeout_s: Any = 0.05) -> Any:
    if call == "authorize":
        return handle.authorize_action_detailed("execute", "Tool::search", timeout_s=timeout_s)
    if call == "authorize_bool":
        return handle.authorize_action("execute", "Tool::search", timeout_s=timeout_s)
    if call == "spawn":
        return handle.spawn_subagent(
            child_label="research", child_intent=CHILD_INTENT, timeout_s=timeout_s
        )
    if call == "plan":
        return handle.submit_plan(["search"], timeout_s=timeout_s)
    return handle.preflight_step("execute", "Tool::search", timeout_s=timeout_s)


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["authorize", "authorize_bool", "spawn", "plan", "preflight"])
async def test_a_call_parked_past_timeout_s_halts_the_tree_and_sends_nothing_more(call: str) -> None:
    apdp = _Parked("")
    root = _root(apdp)
    child = await root.spawn_subagent(child_label="first", child_intent=CHILD_INTENT)
    apdp.park = call.split("_")[0]
    before = apdp.governed_calls()

    with pytest.raises(GovernanceUnavailable, match="timeout_s"):
        await _bounded(_bounded_call(root, call))
    assert apdp.parked.is_set()
    assert root.is_halted() and child.is_halted()
    sent = apdp.governed_calls()
    assert sent == before + 1

    # Nothing more is sent on the tree.
    for handle in (root, child):
        for later in ("authorize", "spawn", "plan", "preflight"):
            with pytest.raises(GovernanceUnavailable):
                await _bounded(_bounded_call(handle, later, timeout_s=5))
    assert apdp.governed_calls() == sent


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["authorize", "spawn"])
async def test_an_outer_wait_for_shorter_than_timeout_s_does_not_halt(call: str) -> None:
    # The caller's own timeout cancels the call; a cancellation is not an
    # outage, so the tree goes on and the run ends normally.
    apdp = _Parked(call)
    root = _root(apdp)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(_bounded_call(root, call, timeout_s=30), timeout=0.05)
    assert not root.is_halted()
    apdp.park = ""
    assert (await _bounded(root.authorize_action("execute", "Tool::search"))) is True
    await _bounded(root.complete())
    assert [e["event_type"] for e in _terminals(apdp, root.execution_id)] == ["execution_completed"]


@pytest.mark.asyncio
async def test_a_sibling_that_finishes_first_cancels_the_call_without_a_halt() -> None:
    apdp = _Parked("authorize")
    root = _root(apdp)
    call = asyncio.ensure_future(_bounded_call(root, "authorize", timeout_s=30))
    sibling = asyncio.ensure_future(asyncio.sleep(0.01))
    done, pending = await _bounded(asyncio.wait({call, sibling}, return_when=asyncio.FIRST_COMPLETED))
    assert done == {sibling} and pending == {call}
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await _bounded(call)
    assert not root.is_halted()
    apdp.park = ""
    await _bounded(root.complete())
    assert [e["event_type"] for e in _terminals(apdp, root.execution_id)] == ["execution_completed"]


@pytest.mark.asyncio
async def test_a_cancel_of_a_call_with_timeout_s_does_not_halt() -> None:
    apdp = _Parked("authorize")
    root = _root(apdp)
    task = asyncio.ensure_future(_bounded_call(root, "authorize", timeout_s=30))
    await _bounded(apdp.parked.wait())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await _bounded(task)
    assert not root.is_halted()


@pytest.mark.asyncio
async def test_an_outer_wait_for_longer_than_timeout_s_sees_governance_unavailable() -> None:
    apdp = _Parked("authorize")
    root = _root(apdp)
    with pytest.raises(GovernanceUnavailable):
        await asyncio.wait_for(_bounded_call(root, "authorize", timeout_s=0.05), timeout=10)
    assert root.is_halted()


def _cancel_in_the_same_tick(task: "asyncio.Task[Any]", deadline_first: bool) -> None:
    """Cancel ``task`` in the same pass of the loop as its deadline: from
    the deadline's own timer callback, just after it (``deadline_first``)
    or just before it."""
    loop = asyncio.get_running_loop()
    real = loop.call_later

    def call_later(delay: float, callback: Any, *args: Any, **kwargs: Any) -> Any:
        if getattr(callback, "__name__", "") != "expire":
            return real(delay, callback, *args, **kwargs)
        loop.call_later = real  # type: ignore[method-assign]

        def both() -> None:
            if deadline_first:
                callback()
                task.cancel()
            else:
                task.cancel()
                callback()

        return real(delay, both)

    loop.call_later = call_later  # type: ignore[method-assign]


@pytest.mark.asyncio
@pytest.mark.parametrize("deadline_first", [True, False], ids=["deadline_then_cancel", "cancel_then_deadline"])
async def test_a_deadline_and_a_cancel_in_the_same_tick_leave_the_cancel(deadline_first: bool) -> None:
    # The deadline did run out, so the tree halts; the caller's cancel still
    # goes on as CancelledError, never turned into GovernanceUnavailable.
    apdp = _Parked("authorize")
    root = _root(apdp)
    task = asyncio.ensure_future(_bounded_call(root, "authorize", timeout_s=0.05))
    _cancel_in_the_same_tick(task, deadline_first)
    with pytest.raises(asyncio.CancelledError):
        await _bounded(task)
    assert root.is_halted()


@pytest.mark.asyncio
async def test_an_answer_that_comes_after_the_deadline_is_refused_and_halts() -> None:
    # A backend that holds its cancellation back and answers anyway: the
    # answer came too late and is not acted on.
    class _Late(_Backend):
        async def authorize(self, *args: Any, **kwargs: Any) -> Any:
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                pass
            return await super().authorize(*args, **kwargs)

    apdp = _Late()
    root = _root(apdp)
    with pytest.raises(GovernanceUnavailable):
        await _bounded(root.authorize_action_detailed("execute", "Tool::search", timeout_s=0.05))
    assert root.is_halted()
    # The caller's task carries no leftover cancellation.
    await asyncio.sleep(0.001)


@pytest.mark.asyncio
async def test_a_call_that_answers_within_timeout_s_does_not_halt() -> None:
    apdp = _Backend()
    root = _root(apdp)
    result = await root.authorize_action_detailed("execute", "Tool::search", timeout_s=5)
    assert result.is_allow()
    child = await root.spawn_subagent(child_label="r", child_intent=CHILD_INTENT, timeout_s=5)
    # The child's binding is the caller's: the call ran in the caller's task.
    from watchlight_core import current_subagent_handle

    assert current_subagent_handle() is child
    await root.submit_plan(["search"], timeout_s=5)
    await root.preflight_step("execute", "Tool::search", timeout_s=5)
    await asyncio.sleep(0.01)
    assert not root.is_halted()
    assert (await root.authorize_action("execute", "Tool::search")) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_s", [0, -1, float("inf"), float("nan"), "5", True])
async def test_a_timeout_s_that_is_not_a_positive_number_is_refused_before_sending(timeout_s: Any) -> None:
    apdp = _Backend()
    root = _root(apdp)
    with pytest.raises(ValueError, match="timeout_s"):
        await root.authorize_action_detailed("execute", "Tool::search", timeout_s=timeout_s)
    assert apdp.governed_calls() == 0 and not root.is_halted()


@pytest.mark.asyncio
async def test_a_plugin_override_takes_timeout_s_too() -> None:
    class _PluginHandle(BaseRunHandle):
        async def authorize_action_detailed(self, action: str, resource: str, **kwargs: Any) -> Any:  # type: ignore[override]
            assert "timeout_s" not in kwargs
            return await super().authorize_action_detailed(action, resource, **kwargs)

    apdp = _Parked("authorize")
    session_id = f"ses_{uuid.uuid4()}"
    root = _PluginHandle(
        plugin=_Plugin(apdp),
        agent_uuid="00000000-0000-0000-0000-000000000001",
        session_id=session_id,
        run=apdp.open_run(session_id, "00000000-0000-0000-0000-000000000001"),
    )
    root._aentered = True
    with pytest.raises(GovernanceUnavailable):
        await _bounded(root.authorize_action_detailed("execute", "Tool::search", timeout_s=0.05))
    assert root.is_halted()


@pytest.mark.asyncio
async def test_halt_halts_the_whole_tree_once() -> None:
    apdp = _Backend()
    root = _root(apdp)
    child = await _child(root)
    assert child.halt("authorize_timeout") is True
    assert root.is_halted() and child.is_halted()
    assert root.halt("again") is False and child.halt() is False
    with pytest.raises(GovernanceUnavailable):
        await root.authorize_action_detailed("execute", "Tool::search")
    await root.complete()
    terminals = _terminals(apdp, root.execution_id)
    assert [(e["event_type"], e["payload"].get("reason_code")) for e in terminals] == [
        ("execution_failed", "governance_unavailable")
    ]


@pytest.mark.parametrize("reason", ["has space", "x" * 65, "", None, 7, "a\nb"])
def test_halt_logs_a_reason_that_is_not_a_plain_name_as_plugin(
    reason: Any, caplog: pytest.LogCaptureFixture
) -> None:
    root = _root()
    with caplog.at_level("WARNING", logger="watchlight_core.run_handle"):
        assert root.halt(reason) is True
    assert root.is_halted()
    assert "(plugin)" in caplog.text
    if isinstance(reason, str) and reason:
        assert reason not in caplog.text


@pytest.mark.asyncio
async def test_a_late_answer_with_a_caller_cancel_halts_and_leaves_the_cancel() -> None:
    # The call holds the deadline's cancellation back, the caller's cancel
    # lands, and the call answers anyway: the answer is refused, the tree
    # halts (the deadline did run out) and the caller's cancel goes on.
    root = _root()

    async def call() -> str:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            pass
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        return "late answer"

    async def run() -> None:
        await run_handle_mod._await_with_deadline(root, "authorize", call(), 0.02)

    outcome = asyncio.ensure_future(run())
    with pytest.raises(asyncio.CancelledError):
        await _bounded(outcome)
    assert root.is_halted()
