"""A run handle that defers its own ``execution_started``.

``BaseRunHandle._defer_execution_started`` (internal, opt-in per plugin)
moves the mint of the run's own ``execution_started`` from ``async with``
entry to the first of: the run's first request (authorize, preflight,
plan, spawn), its first ``publish_observation``, the plugin's trigger
(``_mint_deferred_start`` / ``_schedule_deferred_start``), or its close.
Each trigger mints exactly once, before the request or event it guards.
A handle without deferral mints at entry.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional, Tuple

import pytest

from watchlight_core import BaseRunHandle, WatchlightContractError, handle_declare_intent_call
from watchlight_core.telemetry import GovernanceTelemetry
from watchlight_core_testing import MockApdpClient, bind_test_run

AGENT = "00000000-0000-4000-8000-000000000001"
CHILD = "22222222-2222-4222-8222-222222222222"


class _OrderedBackend(MockApdpClient):
    """Records the order of requests and published events."""

    def __init__(self, publish_delay: float = 0.0) -> None:
        super().__init__(default_decision="Allow")
        self.log: List[Tuple[str, str]] = []
        self.publish_delay = publish_delay

    async def publish_events(self, run: Any, events: List[Dict[str, Any]]) -> bool:
        if self.publish_delay:
            await asyncio.sleep(self.publish_delay)
        for e in events:
            self.log.append(("event", e["event_type"]))
        return await super().publish_events(run, events)

    async def authorize(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        self.log.append(("request", "authorize"))
        return await super().authorize(*args, **kwargs)

    async def preflight_step(self, *args: Any, **kwargs: Any) -> Any:
        self.log.append(("request", "preflight"))
        return await super().preflight_step(*args, **kwargs)

    async def submit_plan(self, *args: Any, **kwargs: Any) -> Any:
        self.log.append(("request", "submit_plan"))
        return await super().submit_plan(*args, **kwargs)

    async def spawn_subagent(self, *args: Any, **kwargs: Any) -> Any:
        self.log.append(("request", "spawn"))
        return await super().spawn_subagent(*args, **kwargs)


class _Plugin(GovernanceTelemetry):
    def __init__(self, backend: MockApdpClient) -> None:
        super().__init__()
        self.apdp = backend
        self.tenant_id = "tenant-a"
        self.log_decisions = False
        self.kill_signal_registry = None


class _EagerHandle(BaseRunHandle):
    _observation_source = "testfw.workload"


class _DeferredHandle(BaseRunHandle):
    _observation_source = "testfw.workload"
    _defer_execution_started = True


def _handle(cls: type, backend: MockApdpClient) -> BaseRunHandle:
    return bind_test_run(
        cls(
            plugin=_Plugin(backend),
            agent_uuid=AGENT,
            session_id="ses_deferred_001",
            execution_id="exec_deferred_root",
        ),
        "sst_deferred.sig",
    )


def _starts(backend: MockApdpClient, execution_id: str = "exec_deferred_root") -> List[Dict[str, Any]]:
    return [
        e
        for e in backend.published_events
        if e["event_type"] == "execution_started" and e["execution_id"] == execution_id
    ]


def _first_index(log: List[Tuple[str, str]], item: Tuple[str, str]) -> int:
    return log.index(item)


# ─── Entry ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_deferred_handle_writes_no_start_at_entry() -> None:
    backend = _OrderedBackend()
    handle = _handle(_DeferredHandle, backend)
    await handle.__aenter__()
    try:
        assert _starts(backend) == []
        assert handle._run_started_monotonic is not None
    finally:
        await handle.__aexit__(None, None, None)
    assert len(_starts(backend)) == 1


@pytest.mark.asyncio
async def test_handle_without_deferral_writes_its_start_at_entry() -> None:
    backend = _OrderedBackend()
    handle = _handle(_EagerHandle, backend)
    async with handle:
        assert len(_starts(backend)) == 1
        assert backend.log == [("event", "execution_started")]
        await handle.authorize_action("read", "doc")
        await handle.publish_observation("plan_observed", payload={"intended_tools": ["a"], "plan_kind": "upfront"})
    assert len(_starts(backend)) == 1
    assert backend.log[0] == ("event", "execution_started")
    assert backend.log[-1] == ("event", "execution_completed")


# ─── Each trigger mints once, before what it guards ────────────────────


@pytest.mark.asyncio
async def test_authorize_mints_before_the_request() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        await handle.authorize_action("read", "doc")
        await handle.authorize_action("read", "doc2")
    assert len(_starts(backend)) == 1
    assert _first_index(backend.log, ("event", "execution_started")) < _first_index(
        backend.log, ("request", "authorize")
    )


@pytest.mark.asyncio
async def test_preflight_mints_before_the_request() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        await handle.preflight_step("read", "doc")
        await handle.authorize_action("read", "doc")
    assert len(_starts(backend)) == 1
    assert backend.log[0] == ("event", "execution_started")
    assert backend.log[1] == ("request", "preflight")


@pytest.mark.asyncio
async def test_submit_plan_mints_before_the_request() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        await handle.submit_plan(["search"])
    assert len(_starts(backend)) == 1
    assert backend.log[0] == ("event", "execution_started")
    assert backend.log[1] == ("request", "submit_plan")


@pytest.mark.asyncio
async def test_spawn_mints_the_parent_start_before_the_request() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        child = await handle.spawn_subagent(
            CHILD, child_intent={"category": "research", "objective": "Sub-task"}
        )
        await child.complete()
    assert len(_starts(backend)) == 1
    assert backend.log[0] == ("event", "execution_started")
    assert backend.log[1] == ("request", "spawn")


@pytest.mark.asyncio
async def test_publish_observation_mints_before_the_event() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        await handle.publish_observation(
            "plan_observed", payload={"intended_tools": ["a"], "plan_kind": "upfront"}
        )
        await handle.publish_observation(
            "plan_observed", payload={"intended_tools": ["b"], "plan_kind": "upfront"}
        )
    assert len(_starts(backend)) == 1
    assert backend.log[0] == ("event", "execution_started")
    assert backend.log[1] == ("event", "plan_observed")


@pytest.mark.asyncio
async def test_plugin_trigger_mints_once() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        await handle._mint_deferred_start()
        await handle._mint_deferred_start()
        assert len(_starts(backend)) == 1
        await handle.authorize_action("read", "doc")
    assert len(_starts(backend)) == 1


@pytest.mark.asyncio
async def test_scheduled_trigger_from_sync_code_mints_once() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        handle._schedule_deferred_start()
        handle._schedule_deferred_start()
        await asyncio.sleep(0.01)
        assert len(_starts(backend)) == 1
    assert len(_starts(backend)) == 1


@pytest.mark.asyncio
async def test_scheduled_trigger_from_another_thread_mints_once() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        await asyncio.to_thread(handle._schedule_deferred_start)
        for _ in range(50):
            if _starts(backend):
                break
            await asyncio.sleep(0.01)
        assert len(_starts(backend)) == 1
    assert len(_starts(backend)) == 1


@pytest.mark.asyncio
async def test_empty_run_writes_its_start_then_its_end() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend):
        pass
    assert backend.log == [("event", "execution_started"), ("event", "execution_completed")]


@pytest.mark.asyncio
async def test_empty_failed_run_writes_its_start_then_its_end() -> None:
    backend = _OrderedBackend()
    with pytest.raises(RuntimeError):
        async with _handle(_DeferredHandle, backend):
            raise RuntimeError("boom")
    assert backend.log == [("event", "execution_started"), ("event", "execution_failed")]


@pytest.mark.asyncio
async def test_duration_counts_from_entry() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        await asyncio.sleep(0.05)
        await handle.authorize_action("read", "doc")
    (end,) = [e for e in backend.published_events if e["event_type"] == "execution_completed"]
    assert end["payload"]["duration_ms"] >= 50


@pytest.mark.asyncio
async def test_never_entered_handle_writes_no_start() -> None:
    backend = _OrderedBackend()
    handle = _handle(_DeferredHandle, backend)
    await handle.preflight_step("read", "doc")
    assert _starts(backend) == []


# ─── Concurrency ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_two_racing_authorizes_write_one_start() -> None:
    backend = _OrderedBackend(publish_delay=0.02)
    async with _handle(_DeferredHandle, backend) as handle:
        await asyncio.gather(
            handle.authorize_action("read", "a"), handle.authorize_action("read", "b")
        )
        assert len(_starts(backend)) == 1
        start_at = _first_index(backend.log, ("event", "execution_started"))
        assert all(
            start_at < i for i, item in enumerate(backend.log) if item == ("request", "authorize")
        )
    assert len(_starts(backend)) == 1


@pytest.mark.asyncio
async def test_racing_authorize_and_publish_write_one_start() -> None:
    backend = _OrderedBackend(publish_delay=0.02)
    async with _handle(_DeferredHandle, backend) as handle:
        await asyncio.gather(
            handle.authorize_action("read", "a"),
            handle.publish_observation(
                "plan_observed", payload={"intended_tools": ["a"], "plan_kind": "upfront"}
            ),
            handle._mint_deferred_start_best_effort(direct=False),
        )
    assert len(_starts(backend)) == 1


@pytest.mark.asyncio
async def test_a_failed_start_refuses_the_authorize_and_halts_the_run() -> None:
    from watchlight_core import GovernanceUnavailable

    backend = _OrderedBackend()
    real = backend.publish_events
    calls = {"n": 0}

    async def flaky(run: Any, events: List[Dict[str, Any]]) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            return False
        return await real(run, events)

    backend.publish_events = flaky  # type: ignore[method-assign]
    async with _handle(_DeferredHandle, backend) as handle:
        with pytest.raises(GovernanceUnavailable):
            await handle.authorize_action("read", "doc")
        assert ("request", "authorize") not in backend.log
        # A start that was not accepted halts the run tree: the next call
        # is refused before anything is sent, even once the server is back.
        assert handle.is_halted()
        with pytest.raises(GovernanceUnavailable):
            await handle.authorize_action("read", "doc")
    assert ("request", "authorize") not in backend.log
    # The halted run's end writes the start once, then its terminal event.
    assert await handle.flush_lineage(5) is True
    assert len(_starts(backend)) == 1


# ─── Declared objective for the start ──────────────────────────────────


@pytest.mark.asyncio
async def test_declared_start_objective_is_carried_declared() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        assert handle._declare_start_objective("  Collect   filings ") == "Collect filings"
        await handle.authorize_action("read", "doc")
    (start,) = _starts(backend)
    assert start["payload"]["intent_objective"] == "Collect filings"
    assert start["payload"]["intent_provenance"] == "declared"
    # The start-only objective is never sent on authorize.
    assert backend.authorize_calls[0]["intent"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "objective, got",
    [("", "a blank string"), ("  \n\t ", "a blank string"), ({"o": "x"}, "dict"), (42, "int")],
)
async def test_unrecordable_declared_start_objective_is_refused(objective: Any, got: str) -> None:
    """A declared objective that is not a non-empty string once normalised
    raises, records nothing, and leaves the handle usable."""
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        with pytest.raises(WatchlightContractError, match=f"objective must be a non-empty string \\(got {got}\\)"):
            handle._declare_start_objective(objective)
        assert handle._start_objective is None
        assert backend.published_events == []
        # The refusal records nothing: a valid declaration is accepted after it.
        assert handle._declare_start_objective("Collect filings") == "Collect filings"
        await handle.authorize_action("read", "doc")
    (start,) = _starts(backend)
    assert start["payload"]["intent_objective"] == "Collect filings"
    assert start["payload"]["intent_provenance"] == "declared"


@pytest.mark.asyncio
async def test_unrecordable_declared_start_objective_alone_writes_a_start_without_intent() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        with pytest.raises(WatchlightContractError):
            handle._declare_start_objective("   ")
        await handle.authorize_action("read", "doc")
    (start,) = _starts(backend)
    assert "intent_objective" not in start["payload"]
    assert "intent_provenance" not in start["payload"]


@pytest.mark.asyncio
async def test_none_declared_start_objective_declares_none() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        assert handle._declare_start_objective(None) is None
        assert handle._start_objective is None
        await handle.authorize_action("read", "doc")
    (start,) = _starts(backend)
    assert "intent_objective" not in start["payload"]


@pytest.mark.asyncio
async def test_declared_start_objective_after_the_start_raises() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        await handle.authorize_action("read", "doc")
        with pytest.raises(WatchlightContractError, match="before the run's first call"):
            handle._declare_start_objective("Late")
    assert len(_starts(backend)) == 1
    assert "intent_objective" not in _starts(backend)[0]["payload"]


@pytest.mark.asyncio
async def test_conflicting_declared_objective_raises_and_same_is_a_no_op() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        handle.record_declared_intent("Objective Y", category="research")
        with pytest.raises(WatchlightContractError, match="different declared objective"):
            handle._declare_start_objective("Objective X")
        assert handle._declare_start_objective("Objective Y") == "Objective Y"
        assert backend.published_events == []
    (start,) = _starts(backend)
    assert start["payload"]["intent_objective"] == "Objective Y"


# ─── The agent's declaration against the operator's ───────────────────


@pytest.mark.asyncio
async def test_agent_cannot_replace_the_operator_objective() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        handle._declare_start_objective("Operator X")
        result = handle_declare_intent_call(
            handle, {"objective": "Agent Y", "category": "research"}
        )
        assert result["status"] == "rejected"
        assert handle.declared_intent_objective is None
        await handle.authorize_action("read", "doc")
        assert backend.authorize_calls[0]["intent"] is None
    (start,) = _starts(backend)
    assert start["payload"]["intent_objective"] == "Operator X"
    assert start["payload"]["intent_provenance"] == "declared"


@pytest.mark.asyncio
async def test_agent_declaring_the_operator_objective_is_accepted() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        handle._declare_start_objective("Operator X")
        result = handle_declare_intent_call(
            handle, {"objective": "Operator X", "category": "research"}
        )
        assert result["status"] == "intent_declared"
        await handle.authorize_action("read", "doc")
        assert backend.authorize_calls[0]["intent"]["objective"] == "Operator X"
    (start,) = _starts(backend)
    assert start["payload"]["intent_objective"] == "Operator X"


@pytest.mark.asyncio
async def test_agent_declaration_without_an_operator_objective_is_accepted_after_the_start() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        await handle.authorize_action("read", "doc")
        result = handle_declare_intent_call(
            handle, {"objective": "Agent Y", "category": "research"}
        )
        assert result["status"] == "intent_declared"
        await handle.authorize_action("read", "doc2")
        assert backend.authorize_calls[1]["intent"]["objective"] == "Agent Y"
    assert len(_starts(backend)) == 1


# ─── Calls that name another execution ─────────────────────────────────


@pytest.mark.asyncio
async def test_authorize_for_another_execution_writes_the_own_start_first() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        handle._declare_start_objective("Operator X")
        await handle.authorize_action_detailed("read", "doc", execution_id="exec_other")
        assert backend.log[:3] == [
            ("event", "execution_started"),
            ("event", "execution_started"),
            ("request", "authorize"),
        ]
        assert backend.published_events[0]["execution_id"] == "exec_deferred_root"
    (own,) = _starts(backend)
    assert own["payload"]["intent_objective"] == "Operator X"
    (other,) = _starts(backend, "exec_other")
    assert "intent_objective" not in other["payload"]


@pytest.mark.asyncio
async def test_publish_for_another_execution_writes_the_own_start_first() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        await handle.publish_observation_for_execution(
            "plan_observed",
            execution_id="exec_other",
            payload={"intended_tools": ["a"], "plan_kind": "upfront"},
        )
        assert backend.log[:2] == [("event", "execution_started"), ("event", "plan_observed")]
    assert len(_starts(backend)) == 1


# ─── Deferral is read once, at entry ───────────────────────────────────


@pytest.mark.asyncio
async def test_instance_flag_changed_after_entry_keeps_one_start() -> None:
    backend = _OrderedBackend()
    async with _handle(_DeferredHandle, backend) as handle:
        handle._defer_execution_started = False  # type: ignore[misc]
        await handle.preflight_step("read", "doc")
        assert backend.log[:2] == [("event", "execution_started"), ("request", "preflight")]
    assert len(_starts(backend)) == 1


@pytest.mark.asyncio
async def test_class_flag_changed_after_entry_keeps_one_start() -> None:
    class _Flippable(BaseRunHandle):
        _observation_source = "testfw.workload"
        _defer_execution_started = True

    backend = _OrderedBackend()
    async with _handle(_Flippable, backend) as handle:
        _Flippable._defer_execution_started = False
        await handle.preflight_step("read", "doc")
        assert backend.log[:2] == [("event", "execution_started"), ("request", "preflight")]
    assert len(_starts(backend)) == 1

    backend = _OrderedBackend()
    async with _handle(_Flippable, backend) as handle:
        assert len(_starts(backend)) == 1
        _Flippable._defer_execution_started = True
        await handle.preflight_step("read", "doc")
    assert len(_starts(backend)) == 1


def test_deferral_is_off_by_default() -> None:
    assert BaseRunHandle._defer_execution_started is False
