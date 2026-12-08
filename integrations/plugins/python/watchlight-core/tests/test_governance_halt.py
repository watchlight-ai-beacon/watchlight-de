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
    # Every existing subclass keeps its place, and a code of its own.
    for cls in (GovernanceRefused, RunUncredentialed, ParentRunUncredentialed, SidecarRunActive):
        assert issubclass(cls, GovernanceUnavailable)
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
async def test_a_term_the_backend_refused_is_an_invalid_request_and_never_halts() -> None:
    # An in-process backend raises TypeError for a term that breaks a naming
    # rule: governance answered, so the run goes on.
    apdp = _Backend()

    async def refuse_term(*_a: Any, **_k: Any) -> Any:
        raise TypeError("resource is longer than the maximum")

    apdp.authorize = refuse_term  # type: ignore[method-assign]
    root = _root(apdp)
    for _ in range(3):
        result = await root.authorize_action_detailed("read", "x" * 64)
        assert (result.decision, result.refusal) == ("deny", "invalid_request")
    assert not root.is_halted()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("boom"), ValueError("unreadable"), ConnectionError("down")])
async def test_any_other_backend_exception_is_unreachable_and_halts(error: Exception) -> None:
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
    assert terminal["payload"]["error_type"] == "governance_unavailable"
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
    while in_flight["n"] < 3:
        await asyncio.sleep(0)
    gate.set()
    results = await asyncio.gather(first, second, third)
    assert all(r.refusal == "unreachable" for r in results)
    assert root.is_halted()

    await asyncio.gather(root.complete(), root.terminate("x"), root.complete())
    await asyncio.gather(child.complete(), child.terminate("x"))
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
