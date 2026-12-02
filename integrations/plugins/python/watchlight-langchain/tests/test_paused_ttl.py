"""A run paused at an interrupt waits for its resume for at most its TTL.
Never resumed, it is closed as failed; a resume after the TTL, or in a
process that does not hold the run, is refused before any model call or
tool runs."""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from watchlight_core import provider_sdk_gate
from watchlight_langchain import RunNotOpen, create_governed_agent
from watchlight_langchain import _lifecycle as lc

from _scripted import PROMPT, ScriptedChatModel, call, turns
from conftest import ROOT_SLUG, forget_live_runs, nothing_open, terminals

APPROVE = {"decisions": [{"type": "approve"}]}
ran: List[str] = []


@tool
def ping(q: str) -> str:
    """Ping."""
    ran.append("ping")
    return "pong"


@pytest.fixture(autouse=True)
def _allow(mock_apdp: Any) -> None:
    mock_apdp.default_decision = "Allow"
    ran.clear()


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(lc, "_clock", c)
    return c


def _paused_agent(plugin: Any, saver: Any, ttl: int = 60) -> Any:
    model = ScriptedChatModel(messages=turns(call("ping")))
    return model, create_governed_agent(
        model,
        [ping],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
        middleware=[HumanInTheLoopMiddleware(interrupt_on={"ping": True})],
        checkpointer=saver,
        ttl_seconds=ttl,
    )


async def _pause(agent: Any, thread: str) -> dict:
    config = {"configurable": {"thread_id": thread}}
    await agent.ainvoke(PROMPT, config)
    (entry,) = lc._REGISTRY.values()
    assert entry.paused_until is not None and provider_sdk_gate.live()
    return config


async def test_a_paused_run_never_resumed_is_closed_when_its_ttl_passes(plugin, mock_apdp):
    _, agent = _paused_agent(plugin, InMemorySaver(), ttl=1)
    await _pause(agent, "never-resumed")
    await asyncio.sleep(1.3)
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()
    (failed,) = [e for e in mock_apdp.published_events if e["event_type"] == "execution_failed"]
    assert "PausedRunExpired" in repr(failed)


async def test_a_resume_after_the_ttl_is_refused_before_anything_runs(plugin, mock_apdp, clock):
    model, agent = _paused_agent(plugin, InMemorySaver())
    config = await _pause(agent, "late")
    (entry,) = lc._REGISTRY.values()
    entry.timer.cancel()  # the loop's timer has not fired yet; the clock says expired
    clock.now += 61
    calls = model.calls
    with pytest.raises(RunNotOpen):
        await agent.ainvoke(Command(resume=APPROVE), config)
    assert ran == [] and model.calls == calls
    await asyncio.sleep(0)
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()


async def test_an_expired_paused_run_is_not_live(plugin, mock_apdp, clock):
    _, agent = _paused_agent(plugin, InMemorySaver())
    await _pause(agent, "not-live")
    (entry,) = lc._REGISTRY.values()
    entry.timer.cancel()
    clock.now += 61
    assert lc.live_handles() == []


async def test_a_new_root_sweeps_expired_paused_runs_first(plugin, mock_apdp, clock):
    """A paused run whose timer never fired (its loop ended) is closed
    before the next root is admitted, so it does not block it."""
    _, agent = _paused_agent(plugin, InMemorySaver())
    await _pause(agent, "swept")
    (entry,) = lc._REGISTRY.values()
    entry.timer.cancel()
    clock.now += 61
    other_model = ScriptedChatModel(messages=turns())
    fresh = create_governed_agent(other_model, [ping], agent_slug=ROOT_SLUG, plugin=plugin)
    await fresh.ainvoke(PROMPT)
    assert terminals(mock_apdp) == ["execution_failed", "execution_completed"]
    assert nothing_open()


async def test_a_resume_within_the_ttl_stops_the_clock(plugin, mock_apdp, clock):
    _, agent = _paused_agent(plugin, InMemorySaver())
    config = await _pause(agent, "in-time")
    clock.now += 30
    await agent.ainvoke(Command(resume=APPROVE), config)
    assert ran == ["ping"]
    assert terminals(mock_apdp) == ["execution_completed"] and nothing_open()


async def test_a_resume_in_another_process_is_refused(plugin, mock_apdp):
    """The checkpoint survives; the run does not. A process that does not
    hold the run (simulated by forgetting every live run) refuses the
    resume before the tool runs or the model is called."""
    saver = InMemorySaver()
    model, agent = _paused_agent(plugin, saver)
    config = await _pause(agent, "moved")
    forget_live_runs()
    calls = model.calls
    with pytest.raises(RunNotOpen):
        await agent.ainvoke(Command(resume=APPROVE), config)
    assert ran == [] and model.calls == calls


async def test_a_token_carried_to_another_thread_does_not_resolve(plugin, mock_apdp):
    """A run is bound to the thread it opened on: its token copied into
    another thread's state names no run there."""
    from langchain_core.runnables.config import var_child_runnable_config

    _, agent = _paused_agent(plugin, InMemorySaver())
    config = await _pause(agent, "owner")
    token = (await agent.aget_state(config)).values[lc.STATE_TOKEN_KEY]
    state = {lc.STATE_TOKEN_KEY: token}
    for thread, resolves in (("intruder", False), ("owner", True)):
        reset = var_child_runnable_config.set({"configurable": {"thread_id": thread}})
        try:
            assert (lc.resolve(state) is not None) is resolves
        finally:
            var_child_runnable_config.reset(reset)


async def test_a_run_that_expires_with_no_loop_stops_counting_everywhere(plugin, mock_apdp, clock):
    """Expired from a thread with no running loop (the backstop's live-run
    check): out of the registry, the live count and root admission at once;
    its failed close is published by the next sweep."""
    from watchlight_core import root_admission

    _, agent = _paused_agent(plugin, InMemorySaver())
    await _pause(agent, "loopless")
    (entry,) = lc._REGISTRY.values()
    entry.timer.cancel()
    clock.now += 61
    assert await asyncio.to_thread(lc.live_handles) == []
    assert nothing_open()
    assert entry.handle not in list(root_admission._runs)
    assert terminals(mock_apdp) == []
    await lc.sweep_expired()
    assert terminals(mock_apdp) == ["execution_failed"]
