"""Each LangGraph run writes one ``execution_started``.

The run handle writes the run's one start (``metadata.source``
``langgraph.workload``), deferred from ``async with`` entry to the first of
the run's first request, its first publish, its graph's top-level chain
start, or its close. The objective passed as
``callback_handler(declared_intent_objective=X)`` is recorded on the handle
when the handler is built, so the start carries it with provenance
``declared``. The handler never writes a start for the handle's own
execution. A declaration after the start was written, or one that differs
from the run's declared objective, raises ``WatchlightContractError``.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Tuple, TypedDict

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.graph import END, StateGraph
from langgraph.prebuilt import ToolNode
from watchlight_core import WatchlightContractError
from watchlight_core_testing import MockApdpClient
from watchlight_core_testing.conformance import (
    ConformanceFailure,
    assert_one_start_per_execution,
    check_execution_started_precedes_non_lifecycle_events,
)

from watchlight_langgraph import (
    WatchlightAsyncCallbackHandler,
    WatchlightCallbackHandler,
    WatchlightLangGraphPlugin,
)

from .scripted_anthropic import ScriptedChat

AGENT_UUID = "11111111-1111-4111-8111-cccccccccc01"
CHILD_UUID = "11111111-1111-4111-8111-cccccccccc02"
OBJECTIVE = "Collect the Q3 filings"


@tool
def lookup(q: str) -> str:
    """Look something up."""
    return "found"


class _State(TypedDict, total=False):
    messages: List[BaseMessage]


def _graph() -> Any:
    model = ScriptedChat(
        answers=[
            AIMessage(content="", tool_calls=[{"name": "lookup", "args": {"q": "x"}, "id": "c1"}]),
            AIMessage(content="done"),
        ]
    ).bind_tools([lookup])
    node = ToolNode([lookup])

    async def call_model(state: _State) -> _State:
        return {"messages": state["messages"] + [await model.ainvoke(state["messages"])]}

    async def run_tools(state: _State) -> _State:
        out = await node.ainvoke({"messages": state["messages"]})
        return {"messages": state["messages"] + out["messages"]}

    graph = StateGraph(_State)
    graph.add_node("model", call_model)
    graph.add_node("tools", run_tools)
    graph.set_entry_point("model")
    graph.add_conditional_edges("model", lambda s: "tools" if s["messages"][-1].tool_calls else END)
    graph.add_edge("tools", "model")
    return graph.compile()


def _inputs() -> Dict[str, Any]:
    return {"messages": [HumanMessage("go")]}


class _OrderedBackend(MockApdpClient):
    """Records requests and published events in one ordered log."""

    def __init__(self) -> None:
        super().__init__(default_decision="Allow")
        self.known_agents["research-analyst"] = AGENT_UUID
        self.known_agents["child-agent"] = CHILD_UUID
        self.log: List[Tuple[str, str, Optional[str]]] = []

    async def publish_events(self, run: Any, events: List[Dict[str, Any]]) -> bool:
        for e in events:
            self.log.append(("event", e["event_type"], e.get("execution_id")))
        return await super().publish_events(run, events)

    async def authorize(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        self.log.append(("request", "authorize", kwargs.get("execution_id")))
        return await super().authorize(*args, **kwargs)


def _plugin() -> Tuple[WatchlightLangGraphPlugin, _OrderedBackend]:
    backend = _OrderedBackend()
    plugin = WatchlightLangGraphPlugin(apdp_url="https://server.test")
    plugin.apdp = backend  # type: ignore[assignment]
    return plugin, backend


def _starts(backend: MockApdpClient, execution_id: str) -> List[Dict[str, Any]]:
    return [
        e
        for e in backend.published_events
        if e["event_type"] == "execution_started" and e["execution_id"] == execution_id
    ]


def _terminals(backend: MockApdpClient, execution_id: str) -> List[Dict[str, Any]]:
    return [
        e
        for e in backend.published_events
        if e["event_type"] in ("execution_completed", "execution_failed")
        and e["execution_id"] == execution_id
    ]


# 1 ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("async_handler", [True, False])
async def test_declared_objective_rides_on_the_one_start(async_handler: bool) -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=async_handler, declared_intent_objective=OBJECTIVE)
        await _graph().ainvoke(_inputs())
        own = handle.execution_id
    (start,) = _starts(backend, own)
    assert start["metadata"]["source"] == "langgraph.workload"
    assert start["payload"]["intent_objective"] == OBJECTIVE
    assert start["payload"]["intent_provenance"] == "declared"
    assert_one_start_per_execution(backend.published_events)
    check_execution_started_precedes_non_lifecycle_events(backend.published_events)
    # The start is the first thing the run wrote.
    assert backend.log[0] == ("event", "execution_started", own)


# 2 ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_no_declared_objective_one_start_without_intent() -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True)
        await _graph().ainvoke(_inputs())
        own = handle.execution_id
    (start,) = _starts(backend, own)
    assert "intent_objective" not in start["payload"]
    assert "intent_provenance" not in start["payload"]
    assert_one_start_per_execution(backend.published_events)


# 3 ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_authorize_before_any_chain_start_is_preceded_by_the_start() -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True, declared_intent_objective=OBJECTIVE)
        assert backend.published_events == []
        assert await handle.authorize_action("read", "doc") is True
        own = handle.execution_id
        assert backend.log[0] == ("event", "execution_started", own)
        assert backend.log[1][:2] == ("request", "authorize")
        await _graph().ainvoke(_inputs())
    (start,) = _starts(backend, own)
    assert start["payload"]["intent_objective"] == OBJECTIVE
    assert start["payload"]["intent_provenance"] == "declared"
    assert_one_start_per_execution(backend.published_events)


# 4 ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_handler_after_the_start_raises_and_writes_no_second_start() -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        await handle.authorize_action("read", "doc")
        own = handle.execution_id
        with pytest.raises(WatchlightContractError, match="before the run's first call"):
            handle.callback_handler(async_handler=True, declared_intent_objective=OBJECTIVE)
        # Nothing was built or attached.
        assert not handle._callback_handlers
        published = len(backend.published_events)
        await asyncio.sleep(0)
        assert len(backend.published_events) == published
    (start,) = _starts(backend, own)
    assert "intent_objective" not in start["payload"]
    assert_one_start_per_execution(backend.published_events)


@pytest.mark.asyncio
async def test_handler_without_objective_after_the_start_is_allowed() -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        await handle.authorize_action("read", "doc")
        handle.callback_handler(async_handler=True)
        await _graph().ainvoke(_inputs())
        own = handle.execution_id
    assert len(_starts(backend, own)) == 1


# 5 ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_declare_intent_then_a_different_objective_raises() -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handle.record_declared_intent("Objective Y", category="research")
        with pytest.raises(WatchlightContractError, match="different declared objective"):
            handle.callback_handler(async_handler=True, declared_intent_objective="Objective X")
        assert backend.published_events == []
        own = handle.execution_id
    (start,) = _starts(backend, own)
    assert start["payload"]["intent_objective"] == "Objective Y"


@pytest.mark.asyncio
async def test_declare_intent_then_the_same_objective_writes_one_start() -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handle.record_declared_intent("Objective Y", category="research")
        handle.callback_handler(async_handler=True, declared_intent_objective="Objective Y")
        await _graph().ainvoke(_inputs())
        own = handle.execution_id
    (start,) = _starts(backend, own)
    assert start["payload"]["intent_objective"] == "Objective Y"
    assert start["payload"]["intent_provenance"] == "declared"
    assert_one_start_per_execution(backend.published_events)


@pytest.mark.asyncio
async def test_two_handlers_with_different_objectives_raise() -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True, declared_intent_objective="Objective X")
        handle.callback_handler(async_handler=True, declared_intent_objective="Objective X")
        with pytest.raises(WatchlightContractError):
            handle.callback_handler(async_handler=True, declared_intent_objective="Objective Z")
        own = handle.execution_id
    (start,) = _starts(backend, own)
    assert start["payload"]["intent_objective"] == "Objective X"


# 5b ────────────────────────────────────────────────────────────────────
# A declared objective that is not a non-empty string is refused.

_UNRECORDABLE = [
    pytest.param("", id="empty"),
    pytest.param("  \n\t ", id="whitespace"),
    pytest.param({"objective": "Collect"}, id="dict"),
    pytest.param(42, id="int"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("async_handler", [True, False])
@pytest.mark.parametrize("objective", _UNRECORDABLE)
async def test_unrecordable_objective_is_refused_and_writes_no_start(
    objective: Any, async_handler: bool
) -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        with pytest.raises(WatchlightContractError, match="declared_intent_objective must be a non-empty string"):
            handle.callback_handler(async_handler=async_handler, declared_intent_objective=objective)
        # Nothing is recorded or written for the refused declaration.
        assert handle._start_objective is None
        assert backend.published_events == []
        # No handler was built or tracked.
        assert not handle._callback_handlers
        own = handle.execution_id
    # The run's one start (written at its close) carries no objective.
    (start,) = _starts(backend, own)
    assert "intent_objective" not in start["payload"]
    assert "intent_provenance" not in start["payload"]


@pytest.mark.asyncio
@pytest.mark.parametrize("objective", _UNRECORDABLE)
async def test_refused_objective_leaves_the_handle_usable(objective: Any) -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        with pytest.raises(WatchlightContractError):
            handle.callback_handler(async_handler=True, declared_intent_objective=objective)
        handle.callback_handler(async_handler=True, declared_intent_objective=OBJECTIVE)
        await _graph().ainvoke(_inputs())
        own = handle.execution_id
    (start,) = _starts(backend, own)
    assert start["payload"]["intent_objective"] == OBJECTIVE
    assert start["payload"]["intent_provenance"] == "declared"
    assert_one_start_per_execution(backend.published_events)


@pytest.mark.asyncio
async def test_none_objective_declares_none() -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True, declared_intent_objective=None)
        await _graph().ainvoke(_inputs())
        own = handle.execution_id
    (start,) = _starts(backend, own)
    assert "intent_objective" not in start["payload"]


@pytest.mark.asyncio
@pytest.mark.parametrize("objective", _UNRECORDABLE)
async def test_unrecordable_objective_for_another_execution_is_refused(objective: Any) -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        with pytest.raises(
            WatchlightContractError, match="declared_intent_objective must be a non-empty string"
        ):
            handle.callback_handler(
                async_handler=True, execution_id="exec_other", declared_intent_objective=objective
            )
        assert backend.published_events == []


@pytest.mark.parametrize(
    "handler_cls", [WatchlightCallbackHandler, WatchlightAsyncCallbackHandler]
)
@pytest.mark.parametrize("objective", _UNRECORDABLE)
def test_handler_built_by_hand_refuses_an_unrecordable_objective(
    handler_cls: Any, objective: Any
) -> None:
    backend = MockApdpClient(default_decision="Allow")
    with pytest.raises(WatchlightContractError, match="declared_intent_objective"):
        handler_cls(
            apdp_client=backend,
            execution_id="exec_by_hand",
            agent_id=AGENT_UUID,
            declared_intent_objective=objective,
        )
    assert backend.published_events == []


# 5c ────────────────────────────────────────────────────────────────────
# A handler built by hand with ``run_handle=`` declares on the handle.


def _by_hand(handler_cls: Any, handle: Any, **kwargs: Any) -> Any:
    return handler_cls(
        apdp_client=handle._plugin.apdp,
        execution_id=kwargs.pop("execution_id", handle.execution_id),
        agent_id=handle.agent_uuid,
        session_id=handle.session_id,
        run_handle=handle,
        **kwargs,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler_cls", [WatchlightCallbackHandler, WatchlightAsyncCallbackHandler]
)
async def test_hand_built_handler_objective_rides_on_the_run_start(handler_cls: Any) -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        cb = _by_hand(handler_cls, handle, declared_intent_objective=OBJECTIVE)
        await _graph().ainvoke(_inputs(), config={"callbacks": [cb]})
        own = handle.execution_id
    (start,) = _starts(backend, own)
    assert start["payload"]["intent_objective"] == OBJECTIVE
    assert start["payload"]["intent_provenance"] == "declared"
    assert_one_start_per_execution(backend.published_events)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler_cls", [WatchlightCallbackHandler, WatchlightAsyncCallbackHandler]
)
async def test_hand_built_handler_objective_for_another_execution_is_refused(
    handler_cls: Any,
) -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        with pytest.raises(WatchlightContractError, match="spawn"):
            _by_hand(
                handler_cls, handle, execution_id="exec_other", declared_intent_objective=OBJECTIVE
            )
        assert handle._start_objective is None
        assert not handle._callback_handlers
        own = handle.execution_id
    assert _starts(backend, "exec_other") == []
    (start,) = _starts(backend, own)
    assert "intent_objective" not in start["payload"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler_cls", [WatchlightCallbackHandler, WatchlightAsyncCallbackHandler]
)
async def test_hand_built_handler_objective_after_the_start_is_refused(handler_cls: Any) -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        await handle.authorize_action("read", "doc")
        with pytest.raises(WatchlightContractError, match="before the run's first call"):
            _by_hand(handler_cls, handle, declared_intent_objective=OBJECTIVE)
        assert not handle._callback_handlers
        own = handle.execution_id
    (start,) = _starts(backend, own)
    assert "intent_objective" not in start["payload"]


# 6 ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_empty_run_writes_one_start_before_its_end() -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        own = handle.execution_id
    assert [(kind, name) for kind, name, _ in backend.log] == [
        ("event", "execution_started"),
        ("event", "execution_completed"),
    ]
    assert len(_starts(backend, own)) == 1
    assert len(_terminals(backend, own)) == 1


@pytest.mark.asyncio
async def test_empty_run_with_a_declared_handler_writes_the_objective() -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True, declared_intent_objective=OBJECTIVE)
        own = handle.execution_id
    (start,) = _starts(backend, own)
    assert start["payload"]["intent_objective"] == OBJECTIVE
    assert backend.log[-1][:2] == ("event", "execution_completed")


# 7 ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_duration_counts_from_entry() -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True)
        await asyncio.sleep(0.06)
        await _graph().ainvoke(_inputs())
        own = handle.execution_id
    (end,) = _terminals(backend, own)
    assert end["payload"]["duration_ms"] >= 60


# 8 ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_one_start_per_child_execution() -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True, declared_intent_objective=OBJECTIVE)
        own = handle.execution_id
        children = []
        for _ in range(2):

            async def _child_run() -> str:
                child = await handle.spawn_subagent(
                    "child-agent",
                    child_intent={"category": "research", "objective": "Delegated sub-task"},
                    allowed_tools=["lookup"],
                    allowed_intents=["research"],
                )
                child.callback_handler(async_handler=True)
                await _graph().ainvoke(_inputs())
                await child.complete()
                return child.execution_id

            children.append(await asyncio.create_task(_child_run()))
    assert len(set(children)) == 2
    assert len(_starts(backend, own)) == 1
    for child_id in children:
        assert len(_starts(backend, child_id)) == 1
    assert_one_start_per_execution(backend.published_events)
    check_execution_started_precedes_non_lifecycle_events(backend.published_events)
    # The parent's start was written before its first spawn.
    assert backend.log[0] == ("event", "execution_started", own)


# 9 ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_graph_end_is_not_the_runs_terminal_event() -> None:
    """The terminal filter of ``take_translated_events`` still applies: the
    graph's end writes no terminal event for the run; the run handle's
    close writes the run's one terminal event."""
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handler = handle.callback_handler(async_handler=True)
        await _graph().ainvoke(_inputs())
        await handler.flush()
        own = handle.execution_id
        assert _terminals(backend, own) == []
    (end,) = _terminals(backend, own)
    assert end["event_type"] == "execution_completed"
    assert end["metadata"]["source"] == "langgraph.run_handle_close"
    assert len(_starts(backend, own)) == 1


# The conformance helper itself ──────────────────────────────────────────


def test_assert_one_start_per_execution_flags_a_second_start() -> None:
    events = [
        {"event_type": "execution_started", "execution_id": "e1", "event_id": "evt_a"},
        {"event_type": "execution_started", "execution_id": "e1", "event_id": "evt_a"},
        {"event_type": "execution_started", "execution_id": "e2", "event_id": "evt_c"},
    ]
    assert_one_start_per_execution(events)
    events.append({"event_type": "execution_started", "execution_id": "e1", "event_id": "evt_b"})
    with pytest.raises(ConformanceFailure) as failure:
        assert_one_start_per_execution(events)
    assert failure.value.args[0] == 20
    assert "e1" in failure.value.args[1]


# A handler for a spawned child's execution ──────────────────────────────


@pytest.mark.asyncio
async def test_handler_for_a_spawned_child_writes_no_second_start() -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:

        async def _child_run() -> str:
            child = await handle.spawn_subagent(
                "child-agent",
                child_intent={"category": "research", "objective": "Delegated sub-task"},
                allowed_tools=["lookup"],
                allowed_intents=["research"],
            )
            handler = handle.callback_handler(
                async_handler=True, execution_id=child.execution_id, attach=False
            )
            await _graph().ainvoke(_inputs(), config={"callbacks": [handler]})
            await handler.flush()
            await child.complete()
            return child.execution_id

        child_id = await asyncio.create_task(_child_run())
    (child_start,) = _starts(backend, child_id)
    assert child_start["payload"].get("intent_provenance") != "declared"
    assert_one_start_per_execution(backend.published_events)


@pytest.mark.asyncio
async def test_objective_for_another_execution_raises() -> None:
    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        with pytest.raises(WatchlightContractError, match="own execution only"):
            handle.callback_handler(
                async_handler=True,
                execution_id="exec_someone_else",
                declared_intent_objective=OBJECTIVE,
            )
        assert not handle._callback_handlers
        own = handle.execution_id
    (start,) = _starts(backend, own)
    assert "intent_objective" not in start["payload"]


@pytest.mark.asyncio
async def test_agent_declare_intent_cannot_replace_the_handler_objective() -> None:
    from watchlight_core import handle_declare_intent_call

    plugin, backend = _plugin()
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True, declared_intent_objective=OBJECTIVE)
        await handle.authorize_action("read", "doc")
        result = handle_declare_intent_call(
            handle, {"objective": "Something else", "category": "research"}
        )
        assert result["status"] == "rejected"
        same = handle_declare_intent_call(handle, {"objective": OBJECTIVE, "category": "research"})
        assert same["status"] == "intent_declared"
        own = handle.execution_id
    (start,) = _starts(backend, own)
    assert start["payload"]["intent_objective"] == OBJECTIVE


# A start refused during a flush loses no events ─────────────────────────


@pytest.mark.asyncio
async def test_a_refused_start_during_flush_keeps_the_events() -> None:
    plugin, backend = _plugin()
    real = backend.publish_events
    refused = {"n": 0}

    async def refuse_first_start(run: Any, events: List[Dict[str, Any]]) -> bool:
        if refused["n"] == 0 and any(e["event_type"] == "execution_started" for e in events):
            refused["n"] += 1
            return False
        return await real(run, events)

    backend.publish_events = refuse_first_start  # type: ignore[method-assign]
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handler = handle.callback_handler(async_handler=True, attach=False)
        await handler.on_tool_start(
            serialized={"name": "lookup"}, input_str="x", run_id="t1", parent_run_id="root"
        )
        await handler.on_tool_end(output="ok", run_id="t1", parent_run_id="root", name="lookup")
        held = handler.buffered_count()
        assert held
        assert await handler.flush() == 0
        assert handler.buffered_count() == held
        assert backend.published_events == []
        own = handle.execution_id
    assert len(_starts(backend, own)) == 1
    tool_events = [e for e in backend.published_events if e["event_type"] == "tool_call_observed"]
    assert tool_events
    check_execution_started_precedes_non_lifecycle_events(backend.published_events)


# A start refused for the whole run ──────────────────────────────────────


class _RefuseStarts(_OrderedBackend):
    """Refuses every execution_started; records each attempt in ``log``."""

    async def publish_events(self, run: Any, events: List[Dict[str, Any]]) -> bool:
        if any(e["event_type"] == "execution_started" for e in events):
            for e in events:
                self.log.append(("refused", e["event_type"], e.get("execution_id")))
            return False
        return await super().publish_events(run, events)


@pytest.mark.asyncio
async def test_start_refused_all_run_drops_events_at_close(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from langchain_core.runnables import RunnableLambda

    backend = _RefuseStarts()
    plugin = WatchlightLangGraphPlugin(apdp_url="https://server.test")
    plugin.apdp = backend  # type: ignore[assignment]
    chain = RunnableLambda(lambda x: x)
    caplog.set_level("WARNING")
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handler = handle.callback_handler(async_handler=True, attach=False)
        await chain.ainvoke({"q": 1}, config={"callbacks": [handler]})
        assert handler.buffered_count() == 2
    assert any(
        "callback events not delivered" in r.getMessage()
        and "2 captured callback event(s)" in r.getMessage()
        for r in caplog.records
    )
    assert handler.buffered_count() == 0
    # A start the server does not accept halts the run (watchlight-agent-sdk
    # 0.12.7): the run ends failed, and its terminal event is held until its
    # start is accepted, which this server never does. Nothing is completed.
    assert handle.is_halted()
    assert all(item[1] != "execution_completed" for item in backend.log)
    assert await handle.flush_lineage(timeout_s=0.05) is False
    written = len(backend.log)
    # An explicit flush after the close writes nothing more for the run.
    await chain.ainvoke({"q": 2}, config={"callbacks": [handler]})
    assert await handler.flush() == 0
    assert handler.buffered_count() == 0
    assert all(item[0] == "refused" for item in backend.log[written:])
    handle._halt_delivery.cancel()


# A refused child start is not marked as written ─────────────────────────


@pytest.mark.asyncio
async def test_refused_child_start_is_written_by_the_child_handler() -> None:
    from langchain_core.runnables import RunnableLambda

    plugin, backend = _plugin()
    real = backend.publish_events
    refused = {"n": 0}

    async def refuse_child_start(run: Any, events: List[Dict[str, Any]]) -> bool:
        if refused["n"] == 0 and any(
            e["event_type"] == "execution_started" and e.get("parent_execution_id")
            for e in events
        ):
            refused["n"] += 1
            return False
        return await real(run, events)

    backend.publish_events = refuse_child_start  # type: ignore[method-assign]
    async with await plugin.start_run(agent_slug="research-analyst") as handle:

        async def _child_run() -> str:
            child = await handle.spawn_subagent(
                "child-agent",
                child_intent={"category": "research", "objective": "Delegated sub-task"},
                allowed_tools=["lookup"],
                allowed_intents=["research"],
            )
            assert refused["n"] == 1
            handler = handle.callback_handler(
                async_handler=True, execution_id=child.execution_id, attach=False
            )
            # No call of the child's own: the handler writes its start.
            await RunnableLambda(lambda x: x).ainvoke(
                {"q": 1}, config={"callbacks": [handler]}
            )
            await handler.flush()
            await child.complete()
            return child.execution_id

        child_id = await asyncio.create_task(_child_run())
    (child_start,) = _starts(backend, child_id)
    assert child_start["metadata"]["source"] == "langgraph.callback"
    assert_one_start_per_execution(backend.published_events)
