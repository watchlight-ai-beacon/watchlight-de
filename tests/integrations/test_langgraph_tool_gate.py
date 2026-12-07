"""A LangGraph ``ToolNode`` tool is decided before it runs, through
``watchlight.langgraph.governed_plugin``, with no check written by hand.

``pip install "watchlight[langgraph]"`` installs ``watchlight-langgraph``
0.6.0 or later, whose run wraps ``ToolNode`` so every tool it executes inside
a governed run is authorized first. A tool the policy denies raises
``ToolDenied`` and its body never runs; the decision is in the audit trail.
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

    assert Version(version("watchlight-langgraph")) >= Version("0.6.0")
    assert Version(version("watchlight-agent-sdk")) >= Version("0.12.5")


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


# ── watchlight-langgraph 0.6 ────────────────────────────────────────────────


def _lifecycle(path, event_type):
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    return [r for r in lines if r.get("event_type") == event_type]


def test_an_otlp_exporter_that_is_not_one_is_refused_before_any_run(tmp_path):
    # watchlight-langgraph 0.6 type-checks its otlp_exporter, on the plugin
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
    # watchlight-langgraph 0.6: the run handle sends the run's one terminal
    # event when the run ends; the callback handler sends none for it. The
    # decisions of the run are recorded as before.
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
    execution_ids = {r["execution_id"] for r in _lifecycle(audit, "execution_started")}
    assert len(execution_ids) == 1
    completed = _lifecycle(audit, "execution_completed")
    failed = _lifecycle(audit, "execution_failed")
    assert len(completed) + len(failed) == 1, (completed, failed)
    assert {r["execution_id"] for r in completed + failed} == execution_ids
    assert len(failed if fails else completed) == 1
    assert [(r["intent"], r["resource"], r["decision"]) for r in _decisions(audit)] == [
        ("execute", "web_search", "Allow"),
    ]
