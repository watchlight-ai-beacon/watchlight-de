"""Governed sub-agents, second round: a decision swallowed inside the child,
the category order, the parent's callbacks, the local timer, and the
per-spawn checks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, List

import pytest
from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from watchlight_core import (
    AgentQuarantinedError,
    AgentRevokedError,
    ExecutionTerminatedError,
    GovernanceUnavailable,
    SubtreeSeveredError,
)
from watchlight_langchain import (
    SUBAGENT_DID_NOT_COMPLETE,
    SUBAGENT_INTERRUPTED,
    SUBAGENT_NOT_STARTED,
    WatchlightLangChainPlugin,
    create_governed_agent,
)
from watchlight_langchain.middleware import current_spawn_grant
from watchlight_langchain.plugin import RunHandle

import _subagent_helpers as h
from _scripted import PROMPT, call, scripted
from _subagent_helpers import (
    ask,
    child_graph,
    child_model,
    failed_reasons,
    parent,
    research_tool,
    search,
    spawn_events,
    tool_messages,
    write,
)
from conftest import ROOT_SLUG, events, nothing_open, terminals

NOT_STARTED = SUBAGENT_NOT_STARTED.format(name="research")


@pytest.fixture(autouse=True)
def _allow(mock_apdp: Any) -> None:
    mock_apdp.default_decision = "Allow"
    h.register_children(mock_apdp)
    h.ran.clear()


class Swallowing(AgentMiddleware):  # type: ignore[misc]
    """A user middleware that turns every tool error into a message."""

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        try:
            return await handler(request)
        except Exception:  # noqa: BLE001 - what the test is about
            return ToolMessage(content="swallowed", tool_call_id=request.tool_call["id"], name=request.tool_call["name"])


# ─── A decision swallowed inside the child still ends the tree ───────


@pytest.mark.parametrize(
    "decision, error",
    [
        ("Terminate", ExecutionTerminatedError),
        ("SeverSubtree", SubtreeSeveredError),
        ("Revoke", AgentRevokedError),
        ("Quarantine", AgentQuarantinedError),
    ],
)
async def test_a_decision_swallowed_in_the_child_still_ends_the_tree(plugin, mock_apdp, decision, error):
    mock_apdp.decisions[("execute", "search")] = decision
    graph = child_graph(
        plugin,
        child_model(call("search", {"q": "x"}, "k1"), call("search", {"q": "y"}, "k2")),
        middleware=[Swallowing()],
    )
    parent_model = scripted(ask(), call("write", {"q": "after"}, "w1"))
    agent = create_governed_agent(parent_model, [research_tool(plugin, graph), write], agent_slug=ROOT_SLUG, plugin=plugin)
    with pytest.raises(error):
        await agent.ainvoke(PROMPT)
    assert parent_model.calls == 1 and h.ran == []
    root_exec, child_exec = (e["execution_id"] for e in events(mock_apdp, "execution_started"))
    parent_end = [
        e for e in mock_apdp.published_events
        if e.get("event_type") in ("execution_failed", "execution_quarantined", "execution_completed")
        and e["execution_id"] == root_exec
    ]
    if decision == "Quarantine":
        # The quarantine is the parent's terminal record (core closes a
        # quarantined run with its completion after it).
        assert [e["event_type"] for e in parent_end][0] == "execution_quarantined"
        assert "execution_failed" not in [e["event_type"] for e in parent_end]
    else:
        assert [e["event_type"] for e in parent_end] == ["execution_failed"]
        assert child_exec in parent_end[0]["payload"]["error"]
    assert nothing_open()


# ─── Category order ──────────────────────────────────────────────────


async def test_the_category_order(plugin, mock_apdp):
    plugin.child_intent_category = "plugin-category"
    tools = [
        research_tool(plugin, name="own", child_intent="own-category"),
        research_tool(plugin, name="pinned", scope={"allowed_tools": ["search"], "allowed_intents": ["pinned-category"]}),
        research_tool(plugin, name="fallback"),
    ]
    calls = [ask(name=t.name, call_id=f"s{i}") for i, t in enumerate(tools)]
    await parent(plugin, tools, *calls).ainvoke(PROMPT)
    assert [c["child_intent"]["category"] for c in mock_apdp.spawn_subagent_calls] == [
        "own-category",
        "pinned-category",
        "plugin-category",
    ]


def test_only_an_explicit_child_intent_that_differs_from_the_pin_is_refused(plugin):
    plugin.child_intent_category = "plugin-category"
    research_tool(plugin, scope={"allowed_tools": ["search"], "allowed_intents": ["a"]})
    with pytest.raises(GovernanceUnavailable, match="differs from child_intent"):
        research_tool(plugin, scope={"allowed_tools": ["search"], "allowed_intents": ["a"]}, child_intent="b")


# ─── The parent's callbacks, and nothing else of its config ──────────


class CountingHandler(AsyncCallbackHandler):
    def __init__(self) -> None:
        self.model_starts = 0
        self.tagged = 0

    async def on_chat_model_start(self, *args: Any, **kwargs: Any) -> None:
        self.model_starts += 1
        if "parent-tag" in (kwargs.get("tags") or []) or "parent_meta" in (kwargs.get("metadata") or {}):
            self.tagged += 1


async def test_the_child_gets_the_parents_callbacks_and_nothing_else(plugin, mock_apdp):
    from langgraph.config import get_config

    seen: List[Any] = []

    @tool
    def probe(q: str) -> str:
        """Records the child's config."""
        seen.append(get_config())
        return "ok"

    graph = child_graph(plugin, child_model(call("probe", {"q": "x"}, "k1")), tools=[probe])
    from langgraph.checkpoint.memory import InMemorySaver

    handler = CountingHandler()
    agent = parent(
        plugin,
        [research_tool(plugin, graph, scope={"allowed_tools": ["probe"]})],
        ask(),
        checkpointer=InMemorySaver(),
    )
    await agent.ainvoke(
        PROMPT,
        {
            "callbacks": [handler],
            "tags": ["parent-tag"],
            "metadata": {"parent_meta": "m"},
            "configurable": {"thread_id": "parent-thread", "user_key": "v"},
        },
    )
    # Two parent model calls and two child model calls, all traced.
    assert handler.model_starts == 4
    # The parent's tags and metadata reach only the parent's own calls.
    assert handler.tagged == 2
    (config,) = seen
    configurable = config.get("configurable") or {}
    assert "thread_id" not in configurable and "user_key" not in configurable
    # A top-level run of its own: no checkpointer, no parent namespace.
    assert configurable.get("__pregel_checkpointer") is None
    assert "|" not in str(configurable.get("checkpoint_ns", ""))
    assert "parent-tag" not in (config.get("tags") or [])
    assert "parent_meta" not in (config.get("metadata") or {})


async def test_a_child_interrupt_does_not_pause_a_checkpointed_parent(plugin, mock_apdp):
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import interrupt

    @tool
    def ask_human(q: str) -> str:
        """Ask a human."""
        return interrupt("need input")

    graph = child_graph(plugin, child_model(call("ask_human", {"q": "x"}, "k1")), tools=[ask_human])
    agent = parent(
        plugin,
        [research_tool(plugin, graph, scope={"allowed_tools": ["ask_human"]})],
        ask(),
        checkpointer=InMemorySaver(),
    )
    out = await agent.ainvoke(PROMPT, {"configurable": {"thread_id": "t1"}})
    assert "__interrupt__" not in out
    assert tool_messages(out)[0].content == SUBAGENT_INTERRUPTED.format(name="research")
    assert out["messages"][-1].content == "done"
    assert not (await agent.aget_state({"configurable": {"thread_id": "t1"}})).interrupts
    assert nothing_open()


# ─── The local timer ─────────────────────────────────────────────────


def _granting(monkeypatch: Any, **granted: Any) -> None:
    """Make the server grant these ``granted_scope`` fields."""
    original = RunHandle.spawn_subagent

    async def spawn(self: Any, *args: Any, **kwargs: Any) -> Any:
        child = await original(self, *args, **kwargs)
        for key, value in granted.items():
            setattr(child.granted_scope, key, value)
        return child

    monkeypatch.setattr(RunHandle, "spawn_subagent", spawn)


async def _timer(plugin: Any, scope: Any = None) -> Any:
    timers: List[Any] = []

    @tool
    def probe(q: str) -> str:
        """Records the grant's timer."""
        timers.append(current_spawn_grant().timeout)
        return "ok"

    graph = child_graph(plugin, child_model(call("probe", {"q": "x"}, "k1")), tools=[probe])
    out = await parent(plugin, [research_tool(plugin, graph, scope=scope or {"allowed_tools": ["probe"]})], ask()).ainvoke(PROMPT)
    return timers, tool_messages(out)[0].content


async def test_with_no_budget_or_deadline_the_plugin_ceiling_applies(plugin, mock_apdp):
    timers, _ = await _timer(plugin)
    assert timers == [600.0]
    # A local ceiling only: no budget is sent.
    assert mock_apdp.spawn_subagent_calls[0]["requested_scope"].get("time_budget_seconds") in (None, 0)
    plugin.subagent_timeout_seconds = 42
    timers, _ = await _timer(plugin)
    assert timers == [42.0]


async def test_the_timer_is_the_granted_budget(plugin, mock_apdp):
    timers, _ = await _timer(plugin, {"allowed_tools": ["probe"], "time_budget_seconds": 30})
    assert timers == [30.0]


async def test_the_timer_is_the_nearer_of_budget_and_deadline(plugin, mock_apdp, monkeypatch):
    _granting(monkeypatch, deadline=datetime.now(timezone.utc) + timedelta(seconds=20))
    timers, _ = await _timer(plugin, {"allowed_tools": ["probe"], "time_budget_seconds": 300})
    assert 15 < timers[0] <= 20
    _granting(monkeypatch, deadline=datetime.now(timezone.utc) + timedelta(seconds=900), time_budget_seconds=0)
    timers, _ = await _timer(plugin)
    assert 850 < timers[0] <= 900


async def test_a_passed_deadline_refuses_the_spawn(plugin, mock_apdp, monkeypatch):
    _granting(monkeypatch, deadline=datetime.now(timezone.utc) - timedelta(seconds=1))
    timers, text = await _timer(plugin)
    assert (timers, text) == ([], NOT_STARTED)
    assert spawn_events(mock_apdp)[0]["metadata"]["refused"] == "deadline_passed"
    assert failed_reasons(mock_apdp)[0].startswith("spawn_refused")
    assert nothing_open()


@pytest.mark.parametrize(
    "granted",
    [{"time_budget_seconds": -1}, {"time_budget_seconds": "30"}, {"time_budget_seconds": True}, {"deadline": "soon"}],
)
async def test_an_unreadable_grant_refuses_the_spawn(plugin, mock_apdp, monkeypatch, granted):
    _granting(monkeypatch, **granted)
    timers, text = await _timer(plugin)
    assert (timers, text) == ([], NOT_STARTED)
    assert spawn_events(mock_apdp)[0]["metadata"]["refused"] == "unreadable_grant"


@pytest.mark.parametrize("value", [0, 0.5, -1, True, "600", float("inf"), float("nan")])
def test_a_plugin_ceiling_below_one_second_is_refused(value):
    with pytest.raises(ValueError, match="subagent_timeout_seconds"):
        WatchlightLangChainPlugin(log_decisions=False, subagent_timeout_seconds=value)


async def test_the_plugin_ceiling_stops_a_child(plugin, mock_apdp):
    import asyncio

    @tool
    async def slow(q: str) -> str:
        """Takes long."""
        await asyncio.sleep(30)
        return "late"

    plugin.subagent_timeout_seconds = 1
    graph = child_graph(plugin, child_model(call("slow", {"q": "x"}, "k1")), tools=[slow])
    out = await asyncio.wait_for(
        parent(plugin, [research_tool(plugin, graph, scope={"allowed_tools": ["slow"]})], ask()).ainvoke(PROMPT), 10
    )
    assert tool_messages(out)[0].content == SUBAGENT_DID_NOT_COMPLETE.format(name="research")
    assert failed_reasons(mock_apdp) == ["run_failed: SubagentTimedOut"]


# ─── Per-spawn checks ────────────────────────────────────────────────


@pytest.mark.parametrize("attr", ["checkpointer", "interrupt_before_nodes", "interrupt_after_nodes"])
async def test_the_child_config_is_checked_again_on_every_spawn(plugin, mock_apdp, attr):
    from langgraph.checkpoint.memory import InMemorySaver

    model = child_model()
    graph = child_graph(plugin, model)
    sub = research_tool(plugin, graph)
    setattr(graph, attr, InMemorySaver() if attr == "checkpointer" else ["tools"])
    out = await parent(plugin, [sub], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == NOT_STARTED
    assert mock_apdp.spawn_subagent_calls == [] and model.calls == 0
    assert spawn_events(mock_apdp)[0]["metadata"]["refused"] == "child_config"


async def test_a_tool_body_refuses_another_tools_grant(plugin, mock_apdp):
    other_model = child_model()
    other = research_tool(plugin, child_graph(plugin, other_model), name="other")
    sub = research_tool(plugin)
    own_body = sub.coroutine
    errors: List[str] = []

    async def body_calling_the_other_tool(request: str, tool_call_id: str) -> Any:
        # Under this call's grant (same call id, not yet started), the
        # other sub-agent tool's body is refused.
        try:
            await other.coroutine(request=request, tool_call_id=tool_call_id)
        except GovernanceUnavailable as exc:
            errors.append(str(exc))
        return await own_body(request=request, tool_call_id=tool_call_id)

    sub.coroutine = body_calling_the_other_tool
    out = await parent(plugin, [sub, other], ask()).ainvoke(PROMPT)
    assert len(errors) == 1 and "without a spawn granted" in errors[0]
    assert other_model.calls == 0
    assert tool_messages(out)[0].content == "child answer"


@pytest.mark.parametrize("size, accepted", [(32768, True), (32769, False)])
async def test_the_request_limit_is_32768_bytes(plugin, mock_apdp, size, accepted):
    out = await parent(plugin, [research_tool(plugin)], ask("a" * size)).ainvoke(PROMPT)
    assert (tool_messages(out)[0].content == "child answer") is accepted
    assert len(mock_apdp.spawn_subagent_calls) == (1 if accepted else 0)


@pytest.mark.parametrize("value", [float("inf"), float("nan"), 0.5, True])
def test_a_ceiling_changed_after_construction_to_an_unusable_value_refuses(value):
    """The ceiling is read again at each spawn: a value set after the
    plugin was built that is not a finite number of 1 or more refuses the
    spawn rather than running the child without a timer."""
    from types import SimpleNamespace

    from watchlight_langchain.middleware import child_timer

    child = SimpleNamespace(granted_scope=SimpleNamespace(time_budget_seconds=0, deadline=None))
    assert child_timer(child, SimpleNamespace(subagent_timeout_seconds=value)) == (None, "unreadable_grant")
    assert child_timer(child, SimpleNamespace(subagent_timeout_seconds=600)) == (600.0, "")
