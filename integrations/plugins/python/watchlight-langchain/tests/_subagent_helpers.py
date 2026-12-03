"""Builders shared by the sub-agent tests (tests only)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from langchain_core.tools import tool

from watchlight_core import RequestedScope
from watchlight_langchain import create_governed_agent, create_governed_subagent

from _scripted import ScriptedChatModel, call, scripted, turns
from conftest import ROOT_SLUG

CHILD_SLUG = "research-subagent"
CHILD_UUID = "22222222-2222-4222-8222-222222222222"
OTHER_SLUG = "writer-subagent"
OTHER_UUID = "33333333-3333-4333-8333-333333333333"

ran: List[str] = []


@tool
def search(q: str) -> str:
    """Search the web."""
    ran.append("search")
    return "results"


@tool
def write(q: str) -> str:
    """Write a note."""
    ran.append("write")
    return "written"


def register_children(mock_apdp: Any) -> None:
    mock_apdp.known_agents[CHILD_SLUG] = CHILD_UUID
    mock_apdp.known_agents[OTHER_SLUG] = OTHER_UUID


def child_model(*calls: Dict[str, Any], final: str = "child answer") -> ScriptedChatModel:
    return scripted(*calls, final=final)


def child_graph(plugin: Any, model: Optional[Any] = None, tools: Sequence[Any] = (search,), **kw: Any) -> Any:
    return create_governed_subagent(
        model if model is not None else child_model(call("search", {"q": "x"}, "k1")),
        list(tools),
        plugin=plugin,
        **kw,
    )


def research_tool(
    plugin: Any,
    graph: Optional[Any] = None,
    *,
    name: str = "research",
    slug: str = CHILD_SLUG,
    scope: Any = None,
    **kw: Any,
) -> Any:
    return plugin.subagent(
        graph if graph is not None else child_graph(plugin),
        name=name,
        description="Research a question on the web.",
        agent_slug=slug,
        scope=scope if scope is not None else RequestedScope(allowed_tools=["search"]),
        **kw,
    )


def ask(request: str = "find the weather", call_id: str = "s1", name: str = "research") -> Dict[str, Any]:
    return call(name, {"request": request}, call_id)


def parent(plugin: Any, tools: Sequence[Any], *calls: Dict[str, Any], final: str = "done", **kw: Any) -> Any:
    return create_governed_agent(
        scripted(*calls, final=final), list(tools), agent_slug=ROOT_SLUG, plugin=plugin, **kw
    )


def tool_messages(out: Any) -> List[Any]:
    from langchain_core.messages import ToolMessage

    return [m for m in out["messages"] if isinstance(m, ToolMessage)]


def spawn_events(mock_apdp: Any) -> List[Dict[str, Any]]:
    return [
        e
        for e in mock_apdp.published_events
        if e.get("event_type") == "tool_call_observed"
        and (e.get("payload") or {}).get("action", {}).get("action") == "spawn_subagent"
    ]


def failed_reasons(mock_apdp: Any) -> List[str]:
    return [
        (e.get("payload") or {}).get("error", "")
        for e in mock_apdp.published_events
        if e.get("event_type") == "execution_failed"
    ]
