"""A LangGraph ``ToolNode`` tool is decided before it runs, through
``watchlight.langgraph.governed_plugin``, with no check written by hand.

``pip install "watchlight[langgraph]"`` installs ``watchlight-langgraph``
0.7.0 or later, whose run wraps ``ToolNode`` so every tool it executes inside
a governed run is authorized first. A tool the policy denies raises
``ToolDenied`` and its body never runs; the decision is in the audit trail.
Each run writes one ``execution_started``, which carries the objective the
operator declares on the callback handler before the run's first call.
"""

from __future__ import annotations

import asyncio
import json

import pytest

pytest.importorskip("watchlight_engine")
pytest.importorskip("watchlight_core")
pytest.importorskip("watchlight_langgraph")
pytest.importorskip("langgraph.prebuilt")

from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402
from langgraph.graph import END, START, MessagesState, StateGraph  # noqa: E402
from langgraph.prebuilt import ToolNode  # noqa: E402
from watchlight_langgraph.governance import ToolDenied  # noqa: E402

from watchlight.langgraph import governed_plugin  # noqa: E402

# The ToolNode gate asks for `execute` on the tool's bare name, which the
# engine reads as `Resource::"<tool name>"`.
POLICIES = [
    {"name": "search", "code": 'permit(principal, action == Action::"execute", resource == Resource::"web_search");'},
]


def _decisions(path):
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    return [r for r in lines if r.get("event") == "decision"]


def _graph(tools):
    """The smallest graph that runs tools the way ``create_agent`` does:
    through a ``ToolNode``."""
    graph = StateGraph(MessagesState)
    graph.add_node("tools", ToolNode(tools))
    graph.add_edge(START, "tools")
    graph.add_edge("tools", END)
    return graph.compile()


def _call(name):
    return {"messages": [AIMessage(content="", tool_calls=[{"name": name, "args": {"q": "x"}, "id": f"call-{name}"}])]}


def test_the_extra_installs_the_plugin_with_the_tool_gate():
    from importlib.metadata import version

    from packaging.version import Version

    assert Version("0.7.0") <= Version(version("watchlight-langgraph")) < Version("0.8")
    assert Version("0.12.6") <= Version(version("watchlight-agent-sdk")) < Version("0.13")


def test_a_denied_tool_node_tool_raises_tool_denied_and_never_runs(tmp_path):
    ran = []

    @tool
    def wipe_disk(q: str) -> str:
        """Delete everything."""
        ran.append(("wipe_disk", q))
        return "wiped"

    @tool
    def web_search(q: str) -> str:
        """Search the web."""
        ran.append(("web_search", q))
        return "results"

    audit = tmp_path / "audit.jsonl"
    plugin = governed_plugin(POLICIES, audit_path=str(audit))
    graph = _graph([wipe_disk, web_search])

    async def run():
        async with await plugin.start_run("tool-agent"):
            allowed = await graph.ainvoke(_call("web_search"))
            with pytest.raises(ToolDenied):
                await graph.ainvoke(_call("wipe_disk"))
            return allowed

    allowed = asyncio.run(run())
    assert ran == [("web_search", "x")]
    assert allowed["messages"][-1].content == "results"
    decisions = _decisions(audit)
    assert [(r["agent"], r["intent"], r["resource"], r["decision"]) for r in decisions] == [
        ("tool-agent", "execute", "web_search", "Allow"),
        ("tool-agent", "execute", "wipe_disk", "Deny"),
    ]
    # The call's argument values never reach the trail.
    assert '"x"' not in audit.read_text(encoding="utf-8")



def test_a_refusal_by_the_plugin_handle_after_a_quarantine_is_enforced(tmp_path):
    # A Quarantine ends what the run may do: a later ToolNode tool is refused
    # by the plugin's run handle and its body never runs. The Quarantine
    # itself is recorded.
    from watchlight_core import AgentQuarantinedError, GovernanceUnavailable

    ran = []

    @tool
    def web_search(q: str) -> str:
        """Search the web."""
        ran.append(q)
        return "results"

    policies = [
        {"name": "everything", "code": "permit(principal, action, resource);"},
        {
            "name": "quarantine-on-exfiltrate",
            "code": '@enforcement_effect("quarantine")\n'
            'forbid(principal, action == Action::"exfiltrate", resource);',
        },
    ]
    audit = tmp_path / "audit.jsonl"
    plugin = governed_plugin(policies, audit_path=str(audit))
    graph = _graph([web_search])

    async def run():
        async with await plugin.start_run("tool-agent") as handle:
            with pytest.raises(AgentQuarantinedError):
                await handle.authorize_action('Action::"exfiltrate"', 'Tool::"x"')
            # Refused by the plugin's tool checks: the quarantined run cannot
            # act, and no other run may stand in for it.
            with pytest.raises((AgentQuarantinedError, GovernanceUnavailable)):
                await graph.ainvoke(_call("web_search"))

    asyncio.run(run())
    assert ran == []
    assert [(r["intent"], r["decision"]) for r in _decisions(audit)][0] == ('Action::"exfiltrate"', "Deny")


# ── watchlight-langgraph 0.6 and later ──────────────────────────────────────


def _lifecycle(path, event_type):
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    return [r for r in lines if r.get("event_type") == event_type]


def test_an_otlp_exporter_that_is_not_one_is_refused_before_any_run(tmp_path):
    # watchlight-langgraph 0.6 and later type-check the otlp_exporter, on the plugin
    # and on a callback handler. governed_plugin passes the option through,
    # so a wrong object fails construction and no run opens.
    from watchlight_core import WatchlightOtlpExporter

    audit = tmp_path / "audit.jsonl"
    with pytest.raises(TypeError, match="otlp_exporter"):
        governed_plugin(POLICIES, audit_path=str(audit), otlp_exporter=object())
    assert not audit.exists() or audit.read_text(encoding="utf-8") == ""

    plugin = governed_plugin(POLICIES, audit_path=str(audit))
    assert plugin.otlp_exporter is None

    async def run():
        async with await plugin.start_run("tool-agent") as handle:
            with pytest.raises(TypeError, match="otlp_exporter"):
                handle.callback_handler(otlp_exporter=object())
            # The wrapper hands the plugin the run's own exporter.
            exporter = handle.otlp_exporter()
            assert exporter is None or isinstance(exporter, WatchlightOtlpExporter)

    asyncio.run(run())


@pytest.mark.parametrize("fails", [False, True], ids=["completes", "fails"])
def test_a_run_with_a_callback_handler_has_one_terminal_event(fails, tmp_path):
    # watchlight-langgraph 0.6 and later: the run handle sends the run's one
    # terminal event when the run ends; the callback handler sends none for
    # it. With 0.7 the run's start is one event too. The decisions of the run
    # are recorded as before.
    ran = []

    @tool
    def web_search(q: str) -> str:
        """Search the web."""
        ran.append(q)
        return "results"

    audit = tmp_path / "audit.jsonl"
    plugin = governed_plugin(POLICIES, audit_path=str(audit))
    graph = _graph([web_search])

    async def run():
        async with await plugin.start_run("tool-agent") as handle:
            await graph.ainvoke(_call("web_search"), config={"callbacks": [handle.callback_handler()]})
            if fails:
                raise RuntimeError("the agent failed")

    if fails:
        with pytest.raises(RuntimeError, match="the agent failed"):
            asyncio.run(run())
    else:
        asyncio.run(run())
    assert ran == ["x"]
    started = _lifecycle(audit, "execution_started")
    assert len(started) == 1, started
    execution_ids = {started[0]["execution_id"]}
    completed = _lifecycle(audit, "execution_completed")
    failed = _lifecycle(audit, "execution_failed")
    assert len(completed) + len(failed) == 1, (completed, failed)
    assert {r["execution_id"] for r in completed + failed} == execution_ids
    assert len(failed if fails else completed) == 1
    assert [(r["intent"], r["resource"], r["decision"]) for r in _decisions(audit)] == [
        ("execute", "web_search", "Allow"),
    ]


# ── watchlight-langgraph 0.7 ────────────────────────────────────────────────

OBJECTIVE = "Collect the Q3 filings"


def _started(path):
    started = _lifecycle(path, "execution_started")
    assert len(started) == 1, started
    return started[0]


def test_the_declared_objective_rides_on_the_runs_one_start(tmp_path):
    # watchlight-langgraph 0.7: the objective declared on the callback handler
    # at the top of the block is carried by the run's one execution_started,
    # the run handle's, with provenance `declared`.
    ran = []

    @tool
    def web_search(q: str) -> str:
        """Search the web."""
        ran.append(q)
        return "results"

    audit = tmp_path / "audit.jsonl"
    plugin = governed_plugin(POLICIES, audit_path=str(audit))
    graph = _graph([web_search])

    async def run():
        async with await plugin.start_run("tool-agent") as handle:
            handler = handle.callback_handler(declared_intent_objective=OBJECTIVE)
            await graph.ainvoke(_call("web_search"), config={"callbacks": [handler]})
            return handle.execution_id

    execution_id = asyncio.run(run())
    assert ran == ["x"]
    start = _started(audit)
    assert start["execution_id"] == execution_id
    assert start["metadata"]["source"] == "langgraph.workload"
    assert start["payload"]["intent_objective"] == OBJECTIVE
    assert start["payload"]["intent_provenance"] == "declared"
    assert [(r["intent"], r["resource"], r["decision"]) for r in _decisions(audit)] == [
        ("execute", "web_search", "Allow"),
    ]


def test_a_run_with_no_declared_objective_carries_none(tmp_path):
    # Nothing is derived from the graph's input or filled in: with no
    # declared objective the run's start carries no intent fields.
    @tool
    def web_search(q: str) -> str:
        """Search the web."""
        return "results"

    audit = tmp_path / "audit.jsonl"
    plugin = governed_plugin(POLICIES, audit_path=str(audit))
    graph = _graph([web_search])

    async def run():
        async with await plugin.start_run("tool-agent") as handle:
            await graph.ainvoke(_call("web_search"), config={"callbacks": [handle.callback_handler()]})

    asyncio.run(run())
    start = _started(audit)
    assert "intent_objective" not in start["payload"]
    assert "intent_provenance" not in start["payload"]


def test_an_objective_declared_after_the_runs_first_call_is_refused(tmp_path):
    # The run's start is written at its first call. A declaration after it
    # raises WatchlightContractError and records nothing: the start keeps no
    # objective and no second start is written.
    from watchlight_core import WatchlightContractError

    audit = tmp_path / "audit.jsonl"
    plugin = governed_plugin(POLICIES, audit_path=str(audit))

    async def run():
        async with await plugin.start_run("tool-agent") as handle:
            assert await handle.authorize_action("execute", "web_search")
            with pytest.raises(WatchlightContractError, match="before the run's first call"):
                handle.callback_handler(declared_intent_objective=OBJECTIVE)

    asyncio.run(run())
    start = _started(audit)
    assert "intent_objective" not in start["payload"]
    assert OBJECTIVE not in audit.read_text(encoding="utf-8")


def test_a_conflicting_objective_is_refused(tmp_path):
    # A second handler with a different objective raises before anything is
    # built or sent; the same objective again is accepted.
    from watchlight_core import WatchlightContractError

    audit = tmp_path / "audit.jsonl"
    plugin = governed_plugin(POLICIES, audit_path=str(audit))

    async def run():
        async with await plugin.start_run("tool-agent") as handle:
            handle.callback_handler(declared_intent_objective=OBJECTIVE)
            handle.callback_handler(declared_intent_objective=OBJECTIVE)
            with pytest.raises(WatchlightContractError):
                handle.callback_handler(declared_intent_objective="Wire the funds")
            assert await handle.authorize_action("execute", "web_search")

    asyncio.run(run())
    start = _started(audit)
    assert start["payload"]["intent_objective"] == OBJECTIVE
    assert "Wire the funds" not in audit.read_text(encoding="utf-8")


def _langgraph_release():
    from importlib.metadata import version

    return tuple(int(part) for part in version("watchlight-langgraph").split(".")[:3])


# The refusal ships in watchlight-langgraph 0.7.1. The job that runs this suite
# against the plugin releases on PyPI installs the newest published one, so the
# test runs there once 0.7.1 is published; every in-tree run has it.
@pytest.mark.skipif(_langgraph_release() < (0, 7, 1), reason="needs watchlight-langgraph 0.7.1")
def test_a_blank_objective_is_refused(tmp_path):
    # A declared objective must be a non-empty string: a blank one raises
    # before anything is recorded, and the handle accepts a valid one after.
    from watchlight_core import WatchlightContractError

    audit = tmp_path / "audit.jsonl"
    plugin = governed_plugin(POLICIES, audit_path=str(audit))

    async def run():
        async with await plugin.start_run("tool-agent") as handle:
            with pytest.raises(WatchlightContractError, match="declared_intent_objective"):
                handle.callback_handler(declared_intent_objective="   ")
            handle.callback_handler(declared_intent_objective=OBJECTIVE)
            assert await handle.authorize_action("execute", "web_search")

    asyncio.run(run())
    start = _started(audit)
    assert start["payload"]["intent_objective"] == OBJECTIVE
    assert start["payload"]["intent_provenance"] == "declared"


def test_an_objective_for_another_execution_is_refused(tmp_path):
    # A sub-agent's intent comes from its spawn: an objective on a handler
    # for another execution raises, and the run's start carries none.
    from watchlight_core import WatchlightContractError

    audit = tmp_path / "audit.jsonl"
    plugin = governed_plugin(POLICIES, audit_path=str(audit))

    async def run():
        async with await plugin.start_run("tool-agent") as handle:
            with pytest.raises(WatchlightContractError, match="spawn"):
                handle.callback_handler(execution_id="exec_other", declared_intent_objective=OBJECTIVE)

    asyncio.run(run())
    start = _started(audit)
    assert "intent_objective" not in start["payload"]
    assert OBJECTIVE not in audit.read_text(encoding="utf-8")


def test_a_run_that_makes_no_call_still_writes_one_start(tmp_path):
    # The start is deferred to the run's first call; a run that makes none
    # writes it at its close, before its terminal event.
    audit = tmp_path / "audit.jsonl"
    plugin = governed_plugin(POLICIES, audit_path=str(audit))

    async def run():
        async with await plugin.start_run("tool-agent") as handle:
            handle.callback_handler(declared_intent_objective=OBJECTIVE)

    asyncio.run(run())
    start = _started(audit)
    assert start["payload"]["intent_objective"] == OBJECTIVE
    lines = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines() if line]
    kinds = [r.get("event_type") for r in lines if r.get("event_type")]
    assert kinds == ["execution_started", "execution_completed"]
