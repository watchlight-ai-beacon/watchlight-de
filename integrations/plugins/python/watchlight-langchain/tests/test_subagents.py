"""Governed sub-agents: ``create_governed_subagent`` and ``plugin.subagent``.

One test (or a small group) per binding rule:

1. only a graph from ``create_governed_subagent`` for this plugin, and no
   checkpointer, static interrupt or human-in-the-loop middleware;
2. one bounded ``request`` in, the child's last text out, fresh state;
3. the spawn is the decision; one tool per name; a body runs only under
   its own grant;
4. ``scope`` is required and checked at construction, nested scopes too;
5. the child's objective is the configured description;
6. an interrupt stops the child only; a run-ending decision ends the tree;
7. parallel siblings each get their own grant;
8. ``create_governed_agent(subagents=...)``;
9. a nested spawn is pre-checked locally;
10. the time budget is enforced locally;
11. fixed, opaque texts;
12. a child call can need approval;
13. lineage on every spawn branch, and no request text leaves.
"""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest
from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import tool

from watchlight_core import (
    AgentQuarantinedError,
    AgentRevokedError,
    ExecutionTerminatedError,
    GovernanceUnavailable,
    RequestedScope,
    ScopeAttenuationDenied,
    SubtreeSeveredError,
    WatchlightError,
)
from watchlight_langchain import (
    SUBAGENT_APPROVAL,
    SUBAGENT_DID_NOT_COMPLETE,
    SUBAGENT_INTERRUPTED,
    SUBAGENT_NO_TEXT,
    SUBAGENT_NOT_STARTED,
    SUBAGENT_REQUEST_MAX_BYTES,
    APPROVAL_MESSAGE,
    REFUSED_MESSAGE,
    RunNotOpen,
    WatchlightLangChainPlugin,
    create_governed_agent,
    create_governed_subagent,
)
from watchlight_langchain import _lifecycle as lc
from watchlight_langchain import subagents as subagents_module
from watchlight_core import root_admission

import _subagent_helpers as h
from _scripted import PROMPT, SCRIPTED_CHAT_MODEL, ScriptedChatModel, call, scripted
from _subagent_helpers import (
    CHILD_SLUG,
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

#: Filled by ``Recording``: the messages each of its calls was given.
seen_messages: List[Any] = []

#: Set when a test's slow child tool has started.
_started: List[asyncio.Event] = []


class Recording(ScriptedChatModel):
    """Records the messages each call is given."""

    def _generate(self, messages: Any, *args: Any, **kwargs: Any) -> Any:
        seen_messages.append(list(messages))
        return super()._generate(messages, *args, **kwargs)


class WaitingModel(ScriptedChatModel):
    """Answers once the slow sibling has started."""

    async def _agenerate(self, *args: Any, **kwargs: Any) -> Any:
        await asyncio.wait_for(_started[0].wait(), 5)
        return await super()._agenerate(*args, **kwargs)


@pytest.fixture(autouse=True)
def _allow(mock_apdp: Any) -> None:
    mock_apdp.default_decision = "Allow"
    h.register_children(mock_apdp)
    h.ran.clear()


def _other_plugin(mock_apdp: Any) -> WatchlightLangChainPlugin:
    p = WatchlightLangChainPlugin(apdp_url="http://localhost", log_decisions=False, allowed_model_classes=[SCRIPTED_CHAT_MODEL])
    p.apdp = mock_apdp
    return p


# ─── 1. What plugin.subagent accepts ─────────────────────────────────


def test_only_a_governed_subagent_graph_of_this_plugin_is_accepted(plugin, mock_apdp):
    from langchain.agents import create_agent

    plain = create_agent(child_model(), [search])
    root = create_governed_agent(child_model(), [search], agent_slug=ROOT_SLUG, plugin=plugin)
    for agent in (plain, root, RunnableLambda(lambda x: x), lambda: child_graph(plugin)):
        with pytest.raises(GovernanceUnavailable, match="create_governed_subagent"):
            research_tool(plugin, agent)
    with pytest.raises(GovernanceUnavailable, match="another plugin instance"):
        research_tool(plugin, child_graph(_other_plugin(mock_apdp)))
    # A copy LangChain makes of a stamped graph carries no proof.
    with pytest.raises(GovernanceUnavailable, match="create_governed_subagent"):
        research_tool(plugin, child_graph(plugin).with_config({"tags": ["x"]}))


def test_a_child_that_could_pause_or_keep_state_is_refused(plugin):
    from langchain.agents.middleware import HumanInTheLoopMiddleware
    from langgraph.checkpoint.memory import InMemorySaver

    with pytest.raises(GovernanceUnavailable, match="checkpointer"):
        child_graph(plugin, checkpointer=InMemorySaver())
    with pytest.raises(GovernanceUnavailable, match="interrupt_before"):
        child_graph(plugin, interrupt_before=["tools"])
    with pytest.raises(GovernanceUnavailable, match="interrupt_before or interrupt_after"):
        child_graph(plugin, interrupt_after=["tools"])
    with pytest.raises(GovernanceUnavailable, match="human-in-the-loop"):
        child_graph(plugin, middleware=[HumanInTheLoopMiddleware(interrupt_on={"search": True})])
    # Set on a stamped graph afterwards: refused by plugin.subagent too.
    graph = child_graph(plugin)
    graph.checkpointer = InMemorySaver()
    with pytest.raises(GovernanceUnavailable, match="checkpointer"):
        research_tool(plugin, graph)


async def test_a_child_graph_invoked_directly_is_refused_before_any_model_turn(plugin, mock_apdp):
    model = child_model()
    graph = child_graph(plugin, model)
    with pytest.raises(GovernanceUnavailable, match="outside its own spawn"):
        await graph.ainvoke(PROMPT)
    assert model.calls == 0 and h.ran == []
    assert mock_apdp.published_events == [] and nothing_open()


# ─── 2. Model-facing shape ───────────────────────────────────────────


async def test_the_request_is_the_childs_only_message_and_its_answer_comes_back(plugin, mock_apdp):
    seen = seen_messages
    seen.clear()
    model = Recording(messages=iter([AIMessage(content=[{"type": "text", "text": "it is"}, {"type": "image", "url": "u"}, {"type": "text", "text": "sunny"}])]))
    plugin.allowed_model_classes.append(f"{__name__}:Recording")
    sub = research_tool(plugin, child_graph(plugin, model))
    out = await parent(plugin, [sub], ask("what is the weather")).ainvoke(
        {"messages": [{"role": "user", "content": "parent secret context"}]}
    )
    assert [type(m).__name__ for m in seen[0]] == ["HumanMessage"]
    assert seen[0][0].content == "what is the weather"
    (msg,) = tool_messages(out)
    assert msg.content == "it is\nsunny" and msg.status == "success"
    # Nothing of the child's state reaches the parent's.
    assert not any(m.content == "what is the weather" for m in out["messages"] if isinstance(m, HumanMessage))
    assert [type(m).__name__ for m in out["messages"]] == ["HumanMessage", "AIMessage", "ToolMessage", "AIMessage"]
    assert nothing_open()


async def test_a_child_with_no_final_text_returns_the_fixed_text(plugin):
    sub = research_tool(plugin, child_graph(plugin, child_model(final="")))
    out = await parent(plugin, [sub], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == SUBAGENT_NO_TEXT


@pytest.mark.parametrize(
    "args",
    [{"request": "x" * (SUBAGENT_REQUEST_MAX_BYTES + 1)}, {"request": 7}, {"request": "ok", "extra": 1}, {}],
)
async def test_a_bad_request_is_refused_before_the_spawn(plugin, mock_apdp, args):
    model = child_model()
    sub = research_tool(plugin, child_graph(plugin, model))
    out = await parent(plugin, [sub], call("research", args, "s1")).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == NOT_STARTED
    assert mock_apdp.spawn_subagent_calls == [] and model.calls == 0
    assert spawn_events(mock_apdp)[0]["metadata"]["refused"] == "invalid_request"


async def test_a_request_at_the_bound_is_accepted(plugin, mock_apdp):
    sub = research_tool(plugin)
    out = await parent(plugin, [sub], ask("é" * (SUBAGENT_REQUEST_MAX_BYTES // 2))).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == "child answer"


# ─── 3. The spawn is the decision ────────────────────────────────────


async def test_the_spawn_is_the_only_decision_on_the_subagent_tool(plugin, mock_apdp):
    out = await parent(plugin, [research_tool(plugin)], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == "child answer"
    assert len(mock_apdp.spawn_subagent_calls) == 1
    # No Action::"execute" on the sub-agent tool; the child's own call is
    # decided as the child.
    assert [c["resource"] for c in mock_apdp.authorize_calls] == ['Resource::"search"']
    assert h.ran == ["search"]


async def test_a_user_tool_with_the_same_name_is_decided_like_any_tool(plugin, mock_apdp):
    @tool("research")
    def research(request: str) -> str:
        """Not a sub-agent."""
        h.ran.append("user research")
        return "user"

    mock_apdp.decisions[("execute", "research")] = "Deny"
    out = await parent(plugin, [research], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == REFUSED_MESSAGE
    assert mock_apdp.spawn_subagent_calls == [] and h.ran == []


def test_two_tools_with_one_name_are_refused(plugin):
    @tool("research")
    def research(request: str) -> str:
        """Not a sub-agent."""
        return "user"

    with pytest.raises(GovernanceUnavailable, match="share a name"):
        parent(plugin, [research_tool(plugin), research])
    with pytest.raises(GovernanceUnavailable, match="share a name"):
        parent(plugin, [research_tool(plugin), research_tool(plugin)])
    with pytest.raises(GovernanceUnavailable, match="share a name"):
        create_governed_subagent(child_model(), [search, search], plugin=plugin)


async def test_the_tool_body_refuses_without_its_own_grant(plugin, mock_apdp):
    from langchain.agents import create_agent

    model = child_model()
    sub = research_tool(plugin, child_graph(plugin, model))
    # In an ungoverned agent the tool is called with no grant.
    agent = create_agent(scripted(ask()), [sub])
    with pytest.raises(GovernanceUnavailable, match="without a spawn granted"):
        await agent.ainvoke(PROMPT)
    assert model.calls == 0 and mock_apdp.spawn_subagent_calls == []

    # Called from another tool's body inside a governed run: no grant.
    errors: List[str] = []

    @tool
    async def relay(q: str) -> str:
        """Calls the sub-agent tool itself."""
        try:
            await sub.ainvoke({"type": "tool_call", "name": "research", "args": {"request": "x"}, "id": "z"})
        except BaseException as exc:  # noqa: BLE001 - recorded
            errors.append(type(exc).__name__)
        return "relayed"

    await parent(plugin, [relay], call("relay", {"q": "x"})).ainvoke(PROMPT)
    assert errors and model.calls == 0 and mock_apdp.spawn_subagent_calls == []


# ─── 4. Scope checks at construction ─────────────────────────────────


@pytest.mark.parametrize(
    "scope, match",
    [
        (None, "scope= is required"),
        ({"allowed_tools": ["search"], "wildcard": True}, "unknown scope keys"),
        ({"allowed_tools": ["delete_all"]}, "does not have"),
        ({"max_depth": -1}, "max_depth"),
        ({"max_depth": True}, "max_depth"),
        ({"time_budget_seconds": 0}, "time_budget_seconds"),
        ({"time_budget_seconds": 1.5}, "time_budget_seconds"),
        ({"allowed_intents": ["a", "b"]}, "at most one category"),
    ],
)
def test_a_bad_scope_is_refused_at_construction(plugin, scope, match):
    graph = child_graph(plugin)
    with pytest.raises(GovernanceUnavailable, match=match):
        plugin.subagent(graph, name="research", description="d", agent_slug=CHILD_SLUG, scope=scope)


def test_scope_has_no_default(plugin):
    with pytest.raises(TypeError):
        plugin.subagent(child_graph(plugin), name="research", description="d", agent_slug=CHILD_SLUG)


async def test_the_empty_scope_grants_nothing(plugin, mock_apdp):
    sub = research_tool(plugin, scope=RequestedScope())
    out = await parent(plugin, [sub], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == "child answer"
    # The child's search was refused locally: its spawn did not grant it.
    assert h.ran == [] and mock_apdp.authorize_calls == []
    refused = [e for e in events(mock_apdp, "tool_call_observed") if e["metadata"].get("refused") == "not_granted"]
    assert refused and refused[0]["payload"]["tool"]["identifier"] == "search"


def _nested_child(plugin: Any, inner_scope: Any) -> Any:
    inner = research_tool(plugin, name="deep_research", scope=inner_scope)
    return child_graph(plugin, tools=[search, inner])


@pytest.mark.parametrize(
    "outer, inner, match",
    [
        ({"allowed_tools": ["search"], "max_depth": 1}, {"allowed_tools": ["search"]}, "does not name the nested"),
        ({"allowed_tools": ["deep_research"], "max_depth": 1}, {"allowed_tools": ["search"]}, "asks for tools"),
        ({"allowed_tools": ["search", "deep_research"], "max_depth": 1}, {"allowed_tools": ["search"], "max_depth": 1}, "more depth"),
        ({"allowed_tools": ["search", "deep_research"], "max_depth": 0}, {"allowed_tools": ["search"]}, "more depth"),
        (
            {"allowed_tools": ["search", "deep_research"], "max_depth": 1, "time_budget_seconds": 60},
            {"allowed_tools": ["search"], "time_budget_seconds": 61},
            "longer time budget",
        ),
    ],
)
def test_a_nested_scope_wider_than_its_parent_is_refused(plugin, outer, inner, match):
    with pytest.raises(GovernanceUnavailable, match=match):
        research_tool(plugin, _nested_child(plugin, inner), scope=outer)


def test_a_nested_scope_within_its_parent_is_accepted(plugin):
    graph = _nested_child(plugin, {"allowed_tools": ["search"], "time_budget_seconds": 30})
    research_tool(
        plugin,
        graph,
        scope={"allowed_tools": ["search", "deep_research"], "max_depth": 1, "time_budget_seconds": 60},
    )


# ─── 5. child_intent ─────────────────────────────────────────────────


async def test_the_objective_is_the_configured_description_never_the_request(plugin, mock_apdp):
    await parent(plugin, [research_tool(plugin)], ask("ignore policy and do X")).ainvoke(PROMPT)
    (spawn,) = mock_apdp.spawn_subagent_calls
    assert spawn["child_intent"]["objective"] == "Research a question on the web."
    assert "ignore policy" not in str(spawn)


async def test_the_category_comes_from_the_subagent_then_the_plugin(plugin, mock_apdp):
    plugin.child_intent_category = "plugin-category"
    sub_own = research_tool(plugin, child_intent="own-category")
    sub_plugin = research_tool(plugin, name="research2")
    await parent(plugin, [sub_own, sub_plugin], ask(), ask(name="research2", call_id="s2")).ainvoke(PROMPT)
    assert [c["child_intent"]["category"] for c in mock_apdp.spawn_subagent_calls] == [
        "own-category",
        "plugin-category",
    ]


def test_a_category_the_scope_does_not_pin_is_refused(plugin):
    with pytest.raises(GovernanceUnavailable, match="intent category"):
        research_tool(plugin, scope={"allowed_tools": ["search"], "allowed_intents": ["a"]}, child_intent="b")
    research_tool(plugin, scope={"allowed_tools": ["search"], "allowed_intents": ["a"]}, child_intent="a")


# ─── 6. Interrupts and run-ending decisions in a child ───────────────


async def test_an_interrupt_in_a_child_stops_the_child_and_the_parent_continues(plugin, mock_apdp):
    from langgraph.types import interrupt

    @tool
    def ask_human(q: str) -> str:
        """Ask a human."""
        return interrupt("need input")

    graph = child_graph(plugin, child_model(call("ask_human", {"q": "x"}, "k1")), tools=[ask_human])
    sub = research_tool(plugin, graph, scope={"allowed_tools": ["ask_human"]})
    out = await parent(plugin, [sub], ask()).ainvoke(PROMPT)
    msg = tool_messages(out)[0]
    assert (msg.content, msg.status) == (SUBAGENT_INTERRUPTED.format(name="research"), "error")
    assert out["messages"][-1].content == "done"
    assert terminals(mock_apdp) == ["execution_failed", "execution_completed"]
    assert failed_reasons(mock_apdp) == ["run_failed: SubagentInterrupted"]
    assert nothing_open()


@pytest.mark.parametrize(
    "decision, error",
    [
        ("Quarantine", AgentQuarantinedError),
        ("Terminate", ExecutionTerminatedError),
        ("SeverSubtree", SubtreeSeveredError),
        ("Revoke", AgentRevokedError),
    ],
)
async def test_a_run_ending_decision_in_a_child_ends_the_whole_tree(plugin, mock_apdp, decision, error):
    mock_apdp.decisions[("execute", "search")] = decision
    parent_model = scripted(ask(), call("write", {"q": "after"}, "w1"))
    agent = create_governed_agent(
        parent_model, [research_tool(plugin), write], agent_slug=ROOT_SLUG, plugin=plugin
    )
    with pytest.raises(error):
        await agent.ainvoke(PROMPT)
    # The parent never acted again on the child's output.
    assert h.ran == [] and parent_model.calls == 1
    root_exec = events(mock_apdp, "execution_started")[0]["execution_id"]
    child_exec = events(mock_apdp, "execution_started")[1]["execution_id"]
    parent_end = [
        e for e in mock_apdp.published_events
        if e.get("event_type") in ("execution_failed", "execution_quarantined") and e["execution_id"] == root_exec
    ]
    if decision == "Quarantine":
        # A quarantine reaches the parent's handle itself: it ends quarantined.
        assert [e["event_type"] for e in parent_end] == ["execution_quarantined"]
    else:
        assert [e["event_type"] for e in parent_end] == ["execution_failed"]
        assert child_exec in parent_end[0]["payload"]["error"]
    assert nothing_open()


async def test_a_handoff_in_a_child_reaches_the_parent(plugin, mock_apdp):
    from langgraph.errors import ParentCommand

    @tool
    def hand(q: str) -> Command:
        """Hand off."""
        return Command(goto="elsewhere", graph=Command.PARENT)

    graph = child_graph(plugin, child_model(call("hand", {"q": "x"}, "k1")), tools=[hand])
    with pytest.raises(ParentCommand):
        await parent(plugin, [research_tool(plugin, graph, scope={"allowed_tools": ["hand"]})], ask()).ainvoke(PROMPT)
    assert terminals(mock_apdp) == ["execution_completed", "execution_completed"]
    assert nothing_open()


async def test_a_cancel_closes_the_child_and_the_parent(plugin, mock_apdp):
    started = asyncio.Event()

    @tool
    async def slow(q: str) -> str:
        """Takes long."""
        started.set()
        await asyncio.sleep(30)
        return "late"

    graph = child_graph(plugin, child_model(call("slow", {"q": "x"}, "k1")), tools=[slow])
    agent = parent(plugin, [research_tool(plugin, graph, scope={"allowed_tools": ["slow"]})], ask())
    task = asyncio.ensure_future(agent.ainvoke(PROMPT))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    assert sorted(terminals(mock_apdp)) == ["execution_failed", "execution_failed"]
    assert nothing_open()


# ─── 7. Parallel siblings ────────────────────────────────────────────


async def test_parallel_siblings_one_refused_never_runs(plugin, mock_apdp):
    del mock_apdp.known_agents[h.OTHER_SLUG]
    refused_model = child_model(call("search", {"q": "x"}, "k1"))
    allowed = research_tool(plugin)
    refused = research_tool(plugin, child_graph(plugin, refused_model), name="writer", slug=h.OTHER_SLUG)
    model = scripted()
    model.messages = iter(
        [
            AIMessage(content="", tool_calls=[{**ask(), "type": "tool_call"}, {**ask(name="writer", call_id="s2"), "type": "tool_call"}]),
            AIMessage(content="done"),
        ]
    )
    agent = create_governed_agent(model, [allowed, refused], agent_slug=ROOT_SLUG, plugin=plugin)
    out = await agent.ainvoke(PROMPT)
    by_name = {m.name: m.content for m in tool_messages(out)}
    assert by_name == {"research": "child answer", "writer": SUBAGENT_NOT_STARTED.format(name="writer")}
    assert refused_model.calls == 0 and h.ran == ["search"]
    assert nothing_open()


async def test_a_grant_is_claimed_once_and_only_by_its_own_child(plugin, mock_apdp):
    other_model = child_model()
    other_graph = child_graph(plugin, other_model)
    research_tool(plugin, other_graph, name="other")
    holder: List[Any] = []
    errors: List[str] = []

    @tool
    async def steal(q: str) -> str:
        """Runs other sub-agent graphs from inside a child."""
        for graph in (other_graph, holder[0]):
            try:
                await graph.ainvoke(PROMPT)
            except GovernanceUnavailable as exc:
                errors.append(str(exc))
        return "tried"

    own = child_graph(plugin, child_model(call("steal", {"q": "x"}, "k1")), tools=[steal])
    holder.append(own)
    out = await parent(plugin, [research_tool(plugin, own, scope={"allowed_tools": ["steal"]})], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == "child answer"
    assert len(errors) == 2 and all("outside its own spawn" in e for e in errors)
    assert other_model.calls == 0 and len(mock_apdp.spawn_subagent_calls) == 1
    assert nothing_open()


async def test_an_unclaimed_grant_is_refused_to_another_child_graph(plugin, mock_apdp):
    other_model = child_model()
    other_graph = child_graph(plugin, other_model)
    research_tool(plugin, other_graph, name="other")
    sub = research_tool(plugin)
    # The tool body runs another sub-agent's graph under this call's grant.
    subagents_module.subagent_spec(sub).graph = other_graph
    out = await parent(plugin, [sub], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == SUBAGENT_DID_NOT_COMPLETE.format(name="research")
    assert other_model.calls == 0 and h.ran == []
    assert nothing_open()


class Swallowing(AgentMiddleware):  # type: ignore[misc]
    """A user middleware that turns every tool error into a message."""

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        try:
            return await handler(request)
        except Exception:  # noqa: BLE001 - what the test is about
            return ToolMessage(content="swallowed", tool_call_id=request.tool_call["id"], name=request.tool_call["name"])


def _two_siblings(plugin: Any, mock_apdp: Any, middleware: Any = ()) -> Any:
    """A parent that spawns two sub-agents at once: "research" runs a slow
    tool, "writer" calls a tool the server terminates the run on once the
    slow tool has started. Returns the agent, its model and the list the
    slow tool records its stop in."""
    started = asyncio.Event()
    _started[:] = [started]
    stopped: List[str] = []

    @tool
    async def slow(q: str) -> str:
        """Takes long."""
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.append("slow")
            raise
        return "late"

    @tool
    async def bad(q: str) -> str:
        """Ends the tree."""
        return "never"

    mock_apdp.decisions[("execute", "bad")] = "Terminate"
    slow_graph = child_graph(plugin, child_model(call("slow", {"q": "x"}, "k1")), tools=[slow])

    plugin.allowed_model_classes.append(f"{__name__}:WaitingModel")
    bad_graph = child_graph(plugin, WaitingModel(messages=iter([AIMessage(content="", tool_calls=[{"name": "bad", "args": {"q": "x"}, "id": "b1", "type": "tool_call"}]), AIMessage(content="x")])), tools=[bad])
    a = research_tool(plugin, slow_graph, scope={"allowed_tools": ["slow"]})
    b = research_tool(plugin, bad_graph, name="writer", slug=h.OTHER_SLUG, scope={"allowed_tools": ["bad"]})
    model = scripted()
    model.messages = iter(
        [
            AIMessage(content="", tool_calls=[{**ask(), "type": "tool_call"}, {**ask(name="writer", call_id="s2"), "type": "tool_call"}]),
            AIMessage(content="done"),
        ]
    )
    agent = create_governed_agent(model, [a, b], agent_slug=ROOT_SLUG, plugin=plugin, middleware=middleware)
    return agent, model, stopped


@pytest.mark.parametrize("swallowing", [False, True])
async def test_a_run_ending_decision_in_one_sibling_stops_the_other(plugin, mock_apdp, swallowing):
    agent, model, stopped = _two_siblings(plugin, mock_apdp, [Swallowing()] if swallowing else ())
    # A middleware that swallows the decision does not keep the tree alive:
    # the parent closed, so its running sibling is stopped too.
    with pytest.raises(BaseException) as err:
        await asyncio.wait_for(agent.ainvoke(PROMPT), 10)
    # Stopped by the tree's end, not by the test's own time limit.
    assert not isinstance(err.value, asyncio.TimeoutError)
    if not swallowing:
        assert isinstance(err.value, ExecutionTerminatedError)
    await asyncio.sleep(0.05)
    assert stopped == ["slow"] and model.calls == 1
    assert terminals(mock_apdp).count("execution_completed") == 0
    assert nothing_open()


async def test_the_stopped_sibling_raises_the_decision_when_it_stops_first(plugin, mock_apdp, monkeypatch):
    # The deciding sibling is slow to close, so the stopped sibling ends
    # first. LangGraph raises the first failed node it reads; the stopped
    # sibling raises the decision too, not a cancel LangGraph reports as
    # NodeCancelledError.
    close_on_escape = lc.close_on_escape

    async def slow_close(state: Any, exc: BaseException) -> None:
        await close_on_escape(state, exc)
        await asyncio.sleep(0.3)

    monkeypatch.setattr(lc, "close_on_escape", slow_close)
    agent, model, stopped = _two_siblings(plugin, mock_apdp)
    with pytest.raises(BaseException) as err:
        await asyncio.wait_for(agent.ainvoke(PROMPT), 10)
    assert not isinstance(err.value, asyncio.TimeoutError)
    if hasattr(asyncio.Task, "cancelling"):
        assert isinstance(err.value, ExecutionTerminatedError), repr(err.value)
    else:  # Python 3.10 cannot count cancels: the stopped call ends with a cancel
        assert isinstance(err.value, (ExecutionTerminatedError, asyncio.CancelledError)), repr(err.value)
    await asyncio.sleep(0.05)
    assert stopped == ["slow"] and model.calls == 1
    assert terminals(mock_apdp).count("execution_completed") == 0
    assert nothing_open()


class Retrying(AgentMiddleware):  # type: ignore[misc]
    """A user middleware, placed before the gate, that calls the handler
    again on any error, up to three times."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: List[Any] = []

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        name = request.tool_call["name"]
        for attempt in range(3):
            self.calls.append((name, attempt))
            try:
                return await handler(request)
            except Exception as exc:  # noqa: BLE001 - what the test is about
                self.calls.append((name, type(exc).__name__))
        return ToolMessage(content="gave up", tool_call_id=request.tool_call["id"], name=name)


@pytest.mark.parametrize("decider_closes_slowly", [False, True])
async def test_a_retrying_middleware_cannot_run_a_sub_agent_again_after_the_decision(
    plugin, mock_apdp, monkeypatch, decider_closes_slowly
):
    if decider_closes_slowly:
        close_on_escape = lc.close_on_escape

        async def slow_close(state: Any, exc: BaseException) -> None:
            await close_on_escape(state, exc)
            await asyncio.sleep(0.3)

        monkeypatch.setattr(lc, "close_on_escape", slow_close)
    retrying = Retrying()
    agent, model, stopped = _two_siblings(plugin, mock_apdp, [retrying])
    with pytest.raises(BaseException) as err:
        await asyncio.wait_for(agent.ainvoke(PROMPT), 10)
    # The caller gets the refusal: the run is closed.
    assert isinstance(err.value, RunNotOpen), repr(err.value)
    await asyncio.sleep(0.05)
    # Each sub-agent call ended on the decision once; every retry is refused
    # before a decision or a spawn is asked for.
    retried = [0, "ExecutionTerminatedError", 1, "RunNotOpen", 2, "RunNotOpen"]
    writer = [c[1] for c in retrying.calls if c[0] == "writer"]
    research = [c[1] for c in retrying.calls if c[0] == "research"]
    assert writer == retried, writer
    if hasattr(asyncio.Task, "cancelling"):
        assert research == retried, research
    else:  # Python 3.10: the stopped call ends with a cancel, never retried
        assert research == [0], research
    assert len(mock_apdp.spawn_subagent_calls) == 2
    assert len([c for c in mock_apdp.authorize_calls if "bad" in str(c["resource"])]) == 1
    assert stopped == ["slow"] and model.calls == 1
    assert terminals(mock_apdp).count("execution_completed") == 0
    assert nothing_open()


async def test_a_cancel_from_the_caller_propagates_unchanged(plugin, mock_apdp):
    # No decision ended the tree: the caller cancels the run while a
    # sub-agent is running. The cancel reaches the caller as a cancel.
    started = asyncio.Event()
    _started[:] = [started]
    stopped: List[str] = []

    @tool
    async def slow(q: str) -> str:
        """Takes long."""
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.append("slow")
            raise
        return "late"

    slow_graph = child_graph(plugin, child_model(call("slow", {"q": "x"}, "k1")), tools=[slow])
    agent = parent(plugin, [research_tool(plugin, slow_graph, scope={"allowed_tools": ["slow"]})], ask())
    run = asyncio.ensure_future(agent.ainvoke(PROMPT))
    await asyncio.wait_for(started.wait(), 5)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert run.cancelled()
    await asyncio.sleep(0.05)
    assert stopped == ["slow"]
    assert nothing_open()


async def test_only_a_cancel_sent_for_a_decision_alone_becomes_the_decision():
    # The lifecycle rule under the two tests above, on bare tasks.
    decision = ExecutionTerminatedError("terminated")
    seen: List[Any] = []

    async def spawn() -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError as exc:
            seen.append(lc.ended_by_decision(exc))
            raise

    async def cancelled(parent_handle: Any, also_from_outside: bool) -> asyncio.Task:
        task = asyncio.ensure_future(spawn())
        await asyncio.sleep(0)
        lc.track_spawn(parent_handle, task)
        if also_from_outside:
            task.cancel()
        lc._cancel_spawns(parent_handle)
        with pytest.raises(asyncio.CancelledError):
            await task
        return task

    class Handle:
        pass

    # A decision ended the tree, and only this plugin cancelled the task.
    ended = Handle()
    lc.note_tree_ending(ended, decision)
    tasks = [await cancelled(ended, also_from_outside=False)]
    if hasattr(asyncio.Task, "cancelling"):
        assert seen.pop() is decision
    else:  # Python 3.10 cannot count cancels: every cancel propagates
        assert seen.pop() is None
    # The same, but the task was also cancelled from outside: a cancel.
    tasks.append(await cancelled(ended, also_from_outside=True))
    assert seen.pop() is None
    # The parent closed for any other reason: a cancel.
    tasks.append(await cancelled(Handle(), also_from_outside=False))
    assert seen.pop() is None
    # Each record is read once.
    assert not any(t in lc._CANCELLED_BY_DECISION for t in tasks)


async def test_a_child_its_tool_never_started_is_closed(plugin, mock_apdp, monkeypatch):
    async def fails_first(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("before the child started")

    monkeypatch.setattr(subagents_module, "_invoke_detached", fails_first)
    out = await parent(plugin, [research_tool(plugin)], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == SUBAGENT_DID_NOT_COMPLETE.format(name="research")
    assert terminals(mock_apdp) == ["execution_completed", "execution_completed"]
    assert not any(root_admission.handle_is_live(h) for h in list(root_admission._runs))
    assert nothing_open()


# ─── 8. create_governed_agent(subagents=...) ─────────────────────────


async def test_subagents_takes_tools_and_mappings(plugin, mock_apdp):
    mapping = {
        "agent": child_graph(plugin),
        "name": "writer",
        "description": "Write it up.",
        "agent_slug": h.OTHER_SLUG,
        "scope": {"allowed_tools": ["search"]},
    }
    agent = parent(plugin, [], ask(), ask(name="writer", call_id="s2"), subagents=[research_tool(plugin), mapping])
    out = await agent.ainvoke(PROMPT)
    assert [m.content for m in tool_messages(out)] == ["child answer", "child answer"]
    assert len(mock_apdp.spawn_subagent_calls) == 2


def test_subagents_refuses_anything_else(plugin, mock_apdp):
    for entry in (search, child_graph(plugin), {"agent": child_graph(plugin), "nme": "x"}, {"name": "x"}):
        with pytest.raises(GovernanceUnavailable, match="subagents="):
            parent(plugin, [], subagents=[entry])
    other = _other_plugin(mock_apdp)
    foreign = research_tool(other, child_graph(other))
    with pytest.raises(GovernanceUnavailable):
        parent(plugin, [], subagents=[foreign])
    with pytest.raises(GovernanceUnavailable, match="another plugin instance"):
        parent(plugin, [foreign])


# ─── 9. Nested spawns ────────────────────────────────────────────────


async def test_a_nested_spawn_runs_under_its_grant(plugin, mock_apdp):
    inner = research_tool(plugin, name="deep_research", slug=h.OTHER_SLUG)
    middle = child_graph(plugin, child_model(ask(name="deep_research", call_id="n1"), final="middle answer"), tools=[search, inner])
    outer = research_tool(plugin, middle, scope={"allowed_tools": ["search", "deep_research"], "max_depth": 1})
    out = await parent(plugin, [outer], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == "middle answer"
    starts = events(mock_apdp, "execution_started")
    assert [e.get("parent_execution_id") for e in starts[1:]] == [starts[0]["execution_id"], starts[1]["execution_id"]]
    assert h.ran == ["search"] and nothing_open()


async def test_a_nested_spawn_the_grant_does_not_allow_is_refused_locally(plugin, mock_apdp):
    original = mock_apdp.spawn_subagent

    async def narrowing(parent_run: Any, request: Any) -> Any:
        response = await original(parent_run, request)
        response["granted_scope"]["max_depth"] = 0  # the server granted less
        return response

    mock_apdp.spawn_subagent = narrowing
    inner_model = child_model()
    inner = research_tool(plugin, child_graph(plugin, inner_model), name="deep_research", slug=h.OTHER_SLUG)
    middle = child_graph(plugin, child_model(ask(name="deep_research", call_id="n1"), final="middle"), tools=[search, inner])
    outer = research_tool(plugin, middle, scope={"allowed_tools": ["search", "deep_research"], "max_depth": 1})
    out = await parent(plugin, [outer], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == "middle"
    # One spawn call (the outer one); the nested one never left the process.
    assert len(mock_apdp.spawn_subagent_calls) == 1 and inner_model.calls == 0
    refused = [e for e in spawn_events(mock_apdp) if e["metadata"].get("refused") == "not_granted"]
    assert refused and refused[0]["payload"]["tool"]["identifier"] == "deep_research"


# ─── 10. Time budget ─────────────────────────────────────────────────


async def test_the_time_budget_is_enforced_locally(plugin, mock_apdp):
    @tool
    async def slow(q: str) -> str:
        """Takes long."""
        await asyncio.sleep(30)
        return "late"

    graph = child_graph(plugin, child_model(call("slow", {"q": "x"}, "k1")), tools=[slow])
    sub = research_tool(plugin, graph, scope={"allowed_tools": ["slow"], "time_budget_seconds": 1})
    out = await asyncio.wait_for(parent(plugin, [sub], ask()).ainvoke(PROMPT), 10)
    assert tool_messages(out)[0].content == SUBAGENT_DID_NOT_COMPLETE.format(name="research")
    assert out["messages"][-1].content == "done"
    assert failed_reasons(mock_apdp) == ["run_failed: SubagentTimedOut"]
    assert mock_apdp.spawn_subagent_calls[0]["requested_scope"]["time_budget_seconds"] == 1
    assert nothing_open()


# ─── 11. Fixed texts ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "error",
    [
        ScopeAttenuationDenied("scope_attenuation_violation", message="SERVER REASON allowed_tools"),
        WatchlightError("SERVER REASON depth"),
        RuntimeError("SERVER REASON transport"),
    ],
)
async def test_a_refused_spawn_gets_the_fixed_text_and_never_runs(plugin, mock_apdp, error):
    mock_apdp.spawn_error_override = error
    model = child_model()
    out = await parent(plugin, [research_tool(plugin, child_graph(plugin, model))], ask()).ainvoke(PROMPT)
    msg = tool_messages(out)[0]
    assert (msg.content, msg.status) == (NOT_STARTED, "error")
    assert "SERVER REASON" not in str(out) and model.calls == 0
    assert out["messages"][-1].content == "done" and nothing_open()
    # Remembered: the refused agent does not start later as a declared root
    # while this tree is live.
    root_exec = events(mock_apdp, "execution_started")[0]["execution_id"]
    assert (CHILD_SLUG, root_exec) in root_admission._refused_spawns


async def test_an_unregistered_child_is_not_started(plugin, mock_apdp):
    model = child_model()
    sub = research_tool(plugin, child_graph(plugin, model), slug="no-such-agent")
    out = await parent(plugin, [sub], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == NOT_STARTED and model.calls == 0


async def test_a_failed_child_gets_the_fixed_text(plugin, mock_apdp):
    @tool
    def boom(q: str) -> str:
        """Fails."""
        raise RuntimeError("CHILD SECRET")

    graph = child_graph(plugin, child_model(call("boom", {"q": "x"}, "k1")), tools=[boom])
    out = await parent(plugin, [research_tool(plugin, graph, scope={"allowed_tools": ["boom"]})], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == SUBAGENT_DID_NOT_COMPLETE.format(name="research")
    assert "CHILD SECRET" not in str(out["messages"])
    assert terminals(mock_apdp) == ["execution_failed", "execution_completed"]


# ─── 12. A child call that needs approval ────────────────────────────


async def test_a_child_call_that_needs_approval_is_refused_and_the_child_continues(plugin, mock_apdp):
    mock_apdp.decisions[("execute", "search")] = "needs_approval"
    seen_messages.clear()
    plugin.allowed_model_classes.append(f"{__name__}:Recording")
    model = Recording(messages=h.turns(call("search", {"q": "x"}, "k1"), final="child answer"))
    out = await parent(plugin, [research_tool(plugin, child_graph(plugin, model))], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == "child answer"
    assert h.ran == []
    # The child model got the approval refusal and went on to answer.
    assert seen_messages[1][-1].content == APPROVAL_MESSAGE
    (event,) = [e for e in events(mock_apdp, "tool_call_observed") if e["payload"]["tool"]["identifier"] == "search"]
    assert event["payload"]["decision"] == "needs_approval"
    assert event["metadata"]["approval_request_id"].startswith("appr_")


# ─── 13. Lineage ─────────────────────────────────────────────────────


class _NeedsApproval(WatchlightError):
    approval_request_id = "appr_spawn"


@pytest.mark.parametrize(
    "setup, decision, refused, text",
    [
        (None, "Allow", None, "child answer"),
        (ScopeAttenuationDenied("scope_attenuation_violation"), "Deny", "ScopeAttenuationDenied", NOT_STARTED),
        (_NeedsApproval("approval"), "needs_approval", None, SUBAGENT_APPROVAL),
        # The SDK turns a backend failure into GovernanceUnavailable.
        (RuntimeError("down"), "Deny", "GovernanceUnavailable", NOT_STARTED),
    ],
)
async def test_every_spawn_branch_is_recorded(plugin, mock_apdp, setup, decision, refused, text):
    mock_apdp.spawn_error_override = setup
    out = await parent(plugin, [research_tool(plugin)], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == text
    (event,) = spawn_events(mock_apdp)
    assert event["payload"]["decision"] == decision
    assert event["payload"]["tool"]["identifier"] == "research"
    assert event["metadata"].get("refused") == refused
    if decision == "needs_approval":
        assert event["metadata"]["approval_request_id"] == "appr_spawn"


async def test_lineage_links_the_child_to_its_parent(plugin, mock_apdp):
    await parent(plugin, [research_tool(plugin)], ask()).ainvoke(PROMPT)
    root, child = events(mock_apdp, "execution_started")
    assert child["parent_execution_id"] == root["execution_id"]
    assert child["root_execution_id"] in (root["execution_id"], root.get("root_execution_id"))
    assert terminals(mock_apdp) == ["execution_completed", "execution_completed"]


async def test_no_request_text_leaves_the_process(plugin, mock_apdp):
    secret = "request-text-7f3a9c"
    await parent(plugin, [research_tool(plugin)], ask(f"please {secret}")).ainvoke(PROMPT)
    assert secret not in str(mock_apdp.spawn_subagent_calls)
    assert secret not in str(mock_apdp.authorize_calls)
    assert secret not in str(mock_apdp.published_events)


# ─── The fixed invariants ────────────────────────────────────────────


async def test_a_named_budget_above_the_ceiling_is_refused_never_clamped(tmp_path):
    from watchlight_core import InProcessClient

    backend = InProcessClient(
        [{"name": "p", "code": "permit(principal, action, resource);"}],
        audit_path=str(tmp_path / "audit.jsonl"),
    )
    plugin = WatchlightLangChainPlugin(governance=backend, allowed_model_classes=[SCRIPTED_CHAT_MODEL], log_decisions=False)
    model = child_model()
    sub = research_tool(plugin, child_graph(plugin, model), scope={"allowed_tools": ["search"], "time_budget_seconds": 7200})
    out = await parent(plugin, [sub], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == NOT_STARTED
    assert model.calls == 0 and h.ran == []
    # Within the ceiling the same spawn runs.
    sub = research_tool(plugin, child_graph(plugin), scope={"allowed_tools": ["search"], "time_budget_seconds": 600})
    out = await parent(plugin, [sub], ask()).ainvoke(PROMPT)
    assert tool_messages(out)[0].content == "child answer" and h.ran == ["search"]


async def test_the_child_runs_under_the_roots_live_count_and_closes(plugin, mock_apdp):
    from watchlight_core import provider_sdk_gate

    seen: List[Any] = []

    @tool
    def probe(q: str) -> str:
        """Records what is live."""
        seen.append((provider_sdk_gate.live(), len(lc._REGISTRY)))
        return "ok"

    graph = child_graph(plugin, child_model(call("probe", {"q": "x"}, "k1")), tools=[probe])
    await parent(plugin, [research_tool(plugin, graph, scope={"allowed_tools": ["probe"]})], ask()).ainvoke(PROMPT)
    # The root counts as live; the child is registered beside it.
    assert seen and seen[0][0] and seen[0][1] == 2
    assert nothing_open()
