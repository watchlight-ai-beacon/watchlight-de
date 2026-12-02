"""A governed run closes, with its terminal event, on every exit, and stays
open only while it is paused at an interrupt.

LangGraph runs ``after_agent`` only when the graph finishes. The governed
graph class closes what an invocation leaves open when the graph exits any
other way: an exception outside the wraps, a recursion limit, a cancel, a
stream the caller stopped reading, on the graph or on a copy of it."""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest
from langchain.agents.middleware import AgentMiddleware, HumanInTheLoopMiddleware
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.errors import GraphRecursionError
from langgraph.types import Command

from watchlight_core import NestedRunEscapedError, provider_sdk_gate
from watchlight_langchain import STATE_TOKEN_KEY, create_governed_agent
from watchlight_langchain import _lifecycle as lc

from _scripted import PROMPT, ScriptedChatModel, call, scripted, turns
from conftest import ROOT_SLUG, nothing_open, terminals

APPROVE = {"decisions": [{"type": "approve"}]}


class _Boom(RuntimeError):
    pass


@tool
def ping(q: str) -> str:
    """Ping."""
    return "pong"


@tool
def flaky(q: str) -> str:
    """A tool whose backend is down."""
    raise _Boom("down")


class RaisingAfterModel(AgentMiddleware):
    async def aafter_model(self, state: Any, runtime: Any) -> Any:
        raise _Boom("after_model failed")


class BlockingBeforeModel(AgentMiddleware):
    def __init__(self, entered: asyncio.Event) -> None:
        super().__init__()
        self.entered = entered

    async def abefore_model(self, state: Any, runtime: Any) -> Any:
        self.entered.set()
        await asyncio.Event().wait()


class RaisingModel(ScriptedChatModel):
    async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
        raise _Boom("provider error")


def _agent(plugin: Any, model: Any = None, tools: Any = (ping,), **kw: Any) -> Any:
    return create_governed_agent(
        model or scripted(), list(tools), agent_slug=ROOT_SLUG, plugin=plugin, **kw
    )


def _hitl(plugin: Any, calls: int = 1, saver: Any = None, **kw: Any) -> Any:
    model = ScriptedChatModel(messages=turns(*[call("ping", call_id=f"c{i}") for i in range(calls)]))
    return _agent(
        plugin,
        model,
        middleware=[HumanInTheLoopMiddleware(interrupt_on={"ping": True})],
        checkpointer=saver or InMemorySaver(),
        **kw,
    )


@pytest.fixture(autouse=True)
def _allow(mock_apdp: Any) -> None:
    mock_apdp.default_decision = "Allow"


async def test_a_completed_run_closes_once(plugin, mock_apdp):
    out = await _agent(plugin, scripted(call("ping"))).ainvoke(PROMPT)
    assert STATE_TOKEN_KEY not in out  # the token never leaves
    assert terminals(mock_apdp) == ["execution_completed"] and nothing_open()


async def test_a_tool_that_raises_closes_the_run_as_failed(plugin, mock_apdp):
    with pytest.raises(_Boom):
        await _agent(plugin, scripted(call("flaky")), tools=[flaky]).ainvoke(PROMPT)
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()


async def test_a_model_call_that_raises_closes_the_run_as_failed(plugin, mock_apdp):
    plugin.allowed_model_classes = [*plugin.allowed_model_classes, f"{__name__}:RaisingModel"]
    with pytest.raises(_Boom):
        await _agent(plugin, RaisingModel(messages=iter([]))).ainvoke(PROMPT)
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()


async def test_an_exception_outside_the_wraps_closes_the_run(plugin, mock_apdp):
    agent = _agent(plugin, middleware=[RaisingAfterModel()])
    with pytest.raises(_Boom):
        await agent.ainvoke(PROMPT)
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()


async def test_a_recursion_limit_closes_the_run(plugin, mock_apdp):
    model = ScriptedChatModel(messages=turns(*[call("ping", call_id=f"c{i}") for i in range(30)]))
    with pytest.raises(GraphRecursionError):
        await _agent(plugin, model).ainvoke(PROMPT, {"recursion_limit": 6})
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()


async def test_a_cancel_during_a_tool_closes_the_run(plugin, mock_apdp):
    entered = asyncio.Event()

    @tool
    async def wait(q: str) -> str:
        """Waits until cancelled."""
        entered.set()
        await asyncio.Event().wait()
        return "never"

    task = asyncio.ensure_future(_agent(plugin, scripted(call("wait")), tools=[wait]).ainvoke(PROMPT))
    await asyncio.wait_for(entered.wait(), 10)
    assert provider_sdk_gate.live()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()


async def test_a_cancel_in_another_middleware_closes_the_run(plugin, mock_apdp):
    entered = asyncio.Event()
    task = asyncio.ensure_future(
        _agent(plugin, middleware=[BlockingBeforeModel(entered)]).ainvoke(PROMPT)
    )
    await asyncio.wait_for(entered.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()


async def test_a_stream_the_caller_stops_reading_closes_the_run(plugin, mock_apdp):
    stream = _agent(plugin, scripted(call("ping"))).astream(PROMPT)
    while not lc._REGISTRY:
        await stream.__anext__()
    assert provider_sdk_gate.live()
    await stream.aclose()
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()


@pytest.mark.parametrize("derive", ["copy", "with_config", "with_retry", "bind"])
async def test_a_copy_of_the_graph_still_closes_the_run(plugin, mock_apdp, derive):
    agent = _agent(plugin, middleware=[RaisingAfterModel()])
    derived = {
        "copy": lambda: agent.copy(),
        "with_config": lambda: agent.with_config({"tags": ["derived"]}),
        "with_retry": lambda: agent.with_retry(stop_after_attempt=1),
        "bind": lambda: agent.bind(),
    }[derive]()
    with pytest.raises(_Boom):
        await derived.ainvoke(PROMPT)
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()


async def test_an_interrupted_run_stays_paused_and_its_resume_closes_it(plugin, mock_apdp):
    agent = _hitl(plugin)
    config = {"configurable": {"thread_id": "t"}}
    await agent.ainvoke(PROMPT, config)
    assert len(lc._REGISTRY) == 1 and provider_sdk_gate.live()
    assert terminals(mock_apdp) == []
    await agent.ainvoke(Command(resume=APPROVE), config)
    assert terminals(mock_apdp) == ["execution_completed"] and nothing_open()


async def test_a_stream_stopped_at_its_interrupt_keeps_the_paused_run(plugin, mock_apdp):
    agent = _hitl(plugin)
    config = {"configurable": {"thread_id": "stopped"}}
    stream = agent.astream(PROMPT, config, stream_mode="updates")
    async for chunk in stream:
        if "__interrupt__" in chunk:
            break
    await stream.aclose()
    assert len(lc._REGISTRY) == 1 and provider_sdk_gate.live()
    await agent.ainvoke(Command(resume=APPROVE), config)
    assert terminals(mock_apdp) == ["execution_completed"] and nothing_open()


async def test_a_cancel_after_an_interrupt_keeps_the_paused_run(plugin, mock_apdp):
    agent = _hitl(plugin)
    config = {"configurable": {"thread_id": "cancel-at-interrupt"}}
    seen = asyncio.Event()

    async def read() -> None:
        async for chunk in agent.astream(PROMPT, config, stream_mode="updates"):
            if "__interrupt__" in chunk:
                seen.set()
                await asyncio.Event().wait()

    task = asyncio.ensure_future(read())
    await asyncio.wait_for(seen.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(lc._REGISTRY) == 1 and terminals(mock_apdp) == []


async def test_a_resumed_run_that_fails_outside_the_wraps_is_closed(plugin, mock_apdp):
    agent = _hitl(plugin, calls=40)
    config = {"configurable": {"thread_id": "resumed-then-failed"}}
    await agent.ainvoke(PROMPT, config)
    assert len(lc._REGISTRY) == 1
    with pytest.raises(GraphRecursionError):
        await agent.ainvoke(Command(resume=APPROVE), {**config, "recursion_limit": 1})
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()


async def test_new_input_on_a_paused_thread_closes_the_run_it_replaced(plugin, mock_apdp):
    agent = _hitl(plugin)
    config = {"configurable": {"thread_id": "replaced"}}
    await agent.ainvoke(PROMPT, config)
    with pytest.raises(NestedRunEscapedError):  # the paused root was live
        await agent.ainvoke(PROMPT, config)
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()


async def test_a_refused_invocation_leaves_the_threads_running_run_alone(plugin, mock_apdp):
    entered, release = asyncio.Event(), asyncio.Event()

    @tool
    async def wait(q: str) -> str:
        """Waits."""
        entered.set()
        await release.wait()
        return "waited"

    agent = _agent(plugin, scripted(call("wait")), tools=[wait], checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "shared"}}
    first = asyncio.ensure_future(agent.ainvoke(PROMPT, config))
    await asyncio.wait_for(entered.wait(), 10)
    with pytest.raises(NestedRunEscapedError):
        await agent.ainvoke(PROMPT, config)
    assert len(lc._REGISTRY) == 1
    release.set()
    await asyncio.wait_for(first, 10)
    assert terminals(mock_apdp) == ["execution_completed"] and nothing_open()


def _slow_saver() -> Any:
    class _SlowSaver(InMemorySaver):
        delay = 0.0
        hang = False

        async def aget_tuple(self, config: Any) -> Any:
            if self.hang:
                await asyncio.Event().wait()
            if self.delay:
                await asyncio.sleep(self.delay)
            return await super().aget_tuple(config)

    return _SlowSaver()


async def test_a_hung_checkpointer_does_not_hold_the_run_open(plugin, mock_apdp):
    saver, entered = _slow_saver(), asyncio.Event()
    agent = _agent(plugin, checkpointer=saver, middleware=[BlockingBeforeModel(entered)])
    task = asyncio.ensure_future(agent.ainvoke(PROMPT, {"configurable": {"thread_id": "hung"}}))
    await asyncio.wait_for(entered.wait(), 10)
    saver.hang = True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(asyncio.shield(task), lc.STATE_READ_TIMEOUT_S + 2)
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()


async def test_a_second_cancel_while_the_checkpoint_is_read_still_closes_the_run(plugin, mock_apdp):
    saver, entered = _slow_saver(), asyncio.Event()
    agent = _agent(plugin, checkpointer=saver, middleware=[BlockingBeforeModel(entered)])
    task = asyncio.ensure_future(agent.ainvoke(PROMPT, {"configurable": {"thread_id": "c2"}}))
    await asyncio.wait_for(entered.wait(), 10)
    saver.delay = 0.5
    task.cancel()
    await asyncio.sleep(0.05)
    assert not provider_sdk_gate.live()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()


def test_the_governed_graph_class_names_itself() -> None:
    from langgraph.graph.state import CompiledStateGraph

    cls = lc.governed_graph_class(CompiledStateGraph)
    assert issubclass(cls, CompiledStateGraph)
    assert (cls.__module__, cls.__qualname__) == (
        "watchlight_langchain.factory",
        "GovernedCompiledStateGraph",
    )


async def test_a_quarantined_run_halts_before_the_model(plugin, mock_apdp):
    mock_apdp.decisions[("execute", "ping")] = "Quarantine"
    model = ScriptedChatModel(messages=turns(call("ping"), call("ping", call_id="c2")))
    from watchlight_core import AgentQuarantinedError

    with pytest.raises(AgentQuarantinedError):
        await _agent(plugin, model).ainvoke(PROMPT)
    assert model.calls == 1
    assert nothing_open()


async def test_an_unregistered_agent_never_reaches_the_model(plugin, mock_apdp):
    from watchlight_core import AgentNotRegistered

    model = scripted(call("ping"))
    agent = create_governed_agent(model, [ping], agent_slug="nobody", plugin=plugin)
    with pytest.raises(AgentNotRegistered):
        await agent.ainvoke(PROMPT)
    assert model.calls == 0 and nothing_open()


async def test_a_backend_that_opens_no_session_never_reaches_the_model(plugin, mock_apdp, monkeypatch):
    from watchlight_core import GovernanceUnavailable

    async def none(*_a: Any, **_kw: Any) -> Any:
        return None

    monkeypatch.setattr(mock_apdp, "create_session", none)
    model = scripted(call("ping"))
    with pytest.raises(GovernanceUnavailable):
        await _agent(plugin, model).ainvoke(PROMPT)
    assert model.calls == 0 and nothing_open()


async def test_a_run_that_returns_without_its_close_hook_is_closed(plugin, mock_apdp, monkeypatch):
    """Fail closed: a run still open when the graph returned with nothing
    pending is closed as failed."""
    from watchlight_langchain.middleware import WatchlightLifecycleMiddleware

    async def skip(self: Any, state: Any, runtime: Any) -> Any:
        return None

    monkeypatch.setattr(WatchlightLifecycleMiddleware, "aafter_agent", skip)
    await _agent(plugin, ScriptedChatModel(messages=iter([AIMessage(content="done")]))).ainvoke(PROMPT)
    assert terminals(mock_apdp) == ["execution_failed"] and nothing_open()


class SwallowsErrors(AgentMiddleware):
    """A user middleware before the gate that turns any tool error into an
    error message and carries on. ``open_after`` records whether the run
    was still open when the error reached it."""

    def __init__(self) -> None:
        super().__init__()
        self.open_after: List[bool] = []

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        from langchain_core.messages import ToolMessage

        try:
            return await handler(request)
        except Exception as exc:  # noqa: BLE001 - the point of the test
            self.open_after.append(bool(lc._REGISTRY))
            return ToolMessage(content=type(exc).__name__, tool_call_id=request.tool_call["id"], status="error")


@pytest.mark.parametrize("decision", ["Quarantine", "Terminate", "SeverSubtree", "Revoke"])
async def test_a_run_ending_decision_ends_the_run_even_if_a_middleware_swallows_it(
    plugin, mock_apdp, decision
):
    mock_apdp.decisions[("execute", "ping")] = decision
    model = ScriptedChatModel(messages=turns(call("ping"), call("ping", call_id="c2")))
    swallows = SwallowsErrors()
    agent = _agent(plugin, model, middleware=[swallows])
    with pytest.raises(Exception) as err:
        await agent.ainvoke(PROMPT)
    assert swallows.open_after == [False], "the gate closed the run before the error left it"
    assert type(err.value).__name__ in ("RunNotOpen", "AgentQuarantinedError", "GovernanceUnavailable")
    assert model.calls == 1, "nothing ran under the ended run"
    kinds = [e["event_type"] for e in mock_apdp.published_events]
    # Recorded by the run's own terminal event, never as an unreachable
    # backend's denial.
    assert "tool_call_observed" not in kinds
    expected = "execution_quarantined" if decision == "Quarantine" else "execution_failed"
    assert expected in kinds
    assert nothing_open()


async def test_a_tool_error_a_middleware_handles_does_not_end_the_run(plugin, mock_apdp):
    """A retry or error-handling middleware before the gate may handle an
    ordinary tool failure; the run carries on and completes."""
    agent = _agent(plugin, scripted(call("flaky")), tools=[flaky], middleware=[SwallowsErrors()])
    out = await agent.ainvoke(PROMPT)
    assert out["messages"][-1].content == "done"
    assert terminals(mock_apdp) == ["execution_completed"] and nothing_open()


@pytest.mark.parametrize(
    "decision, error",
    [
        ("Quarantine", "AgentQuarantinedError"),
        ("Terminate", "ExecutionTerminatedError"),
        ("SeverSubtree", "SubtreeSeveredError"),
        ("Revoke", "AgentRevokedError"),
    ],
)
async def test_a_run_ending_decision_raises_its_own_error(plugin, mock_apdp, decision, error):
    """Never mistaken for an unreachable backend's denial."""
    mock_apdp.decisions[("execute", "ping")] = decision
    model = ScriptedChatModel(messages=turns(call("ping"), call("ping", call_id="c2")))
    with pytest.raises(Exception) as err:
        await _agent(plugin, model).ainvoke(PROMPT)
    assert type(err.value).__name__ == error
    assert model.calls == 1 and nothing_open()


@pytest.mark.parametrize("state, refusal", [("COMPLETED", "has ended"), ("QUARANTINED", "is quarantined")])
async def test_before_model_refuses_a_run_that_has_ended(plugin, mock_apdp, state, refusal):
    from watchlight_core import GovernanceUnavailable, RunHandleState
    from watchlight_langchain.middleware import WatchlightLifecycleMiddleware

    handle = await plugin._open_run(ROOT_SLUG)
    await handle.__aenter__()
    token = lc.register(handle, is_root=True, ttl_seconds=60)
    handle._state = getattr(RunHandleState, state)
    life = WatchlightLifecycleMiddleware(plugin=plugin, agent_slug=ROOT_SLUG, goal_id=None, ttl_seconds=60)
    with pytest.raises(GovernanceUnavailable, match=refusal):
        await life.abefore_model({lc.STATE_TOKEN_KEY: token}, None)
    await asyncio.sleep(0)
    assert nothing_open()
