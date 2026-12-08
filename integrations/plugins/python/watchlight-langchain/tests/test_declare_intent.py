"""Greenfield ``declare_intent``: the gate contributes the synthetic tool,
keyed on its own instance, and a declaration narrows only inside the goal
set in code.

The goal check itself is the server's: it derives the intent categories a
goal allows and refuses an action outside them. The in-process engine does
not model goals, so ``_GoalServer`` stands in for that server-side rule
here; these tests prove the wiring: the code-set ``goal_id`` reaches the
run, the declared intent reaches every later decision, and no tool argument
can change the goal."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from watchlight_core import DECLARE_INTENT_PROVIDER_TOOL_NAME
from watchlight_core_testing import MockApdpClient
from watchlight_langchain import WatchlightLangChainPlugin, create_governed_agent
from watchlight_langchain.middleware import WatchlightGateMiddleware

from _scripted import PROMPT, SCRIPTED_CHAT_MODEL, call, scripted
from conftest import ROOT_SLUG, ROOT_UUID

#: The categories each goal allows (server-side configuration).
GOALS: Dict[str, List[str]] = {"goal-research": ["research"]}
ran: List[str] = []


class _GoalServer(MockApdpClient):
    """Allows a tool only when the run's goal allows the declared intent's
    category; no goal or no declared intent is refused."""

    def _goal_of(self, execution_id: str) -> Optional[str]:
        for event in self.published_events:
            if event["event_type"] == "execution_started" and event.get("execution_id") == execution_id:
                return event["payload"].get("goal_id")
        return None

    async def authorize(self, principal: str, action: str, resource: str, context: Dict[str, Any],
                        execution_id: str, session_id: str, intent: Optional[Dict[str, Any]] = None,
                        run: Any = None) -> Dict[str, Any]:
        goal = self._goal_of(execution_id)
        category = (intent or {}).get("category")
        bare = resource.split('"')[1]
        self.decisions[("execute", bare)] = (
            "Allow" if goal in GOALS and category in GOALS[goal] else "Deny"
        )
        return await super().authorize(principal, action, resource, context, execution_id,
                                       session_id, intent=intent, run=run)


@tool
def lookup(q: str) -> str:
    """Look something up."""
    ran.append("lookup")
    return "found"


@pytest.fixture(autouse=True)
def _clear() -> None:
    ran.clear()


def _plugin(mode: str = "greenfield") -> WatchlightLangChainPlugin:
    plugin = WatchlightLangChainPlugin(
        apdp_url="http://localhost",
        log_decisions=False,
        intent_enforcement_mode=mode,
        allowed_model_classes=[SCRIPTED_CHAT_MODEL],
    )
    server = _GoalServer()
    server.known_agents[ROOT_SLUG] = ROOT_UUID
    plugin.apdp = server
    return plugin


def _declare(category: str, call_id: str = "d1", **extra: Any) -> Dict[str, Any]:
    return call(DECLARE_INTENT_PROVIDER_TOOL_NAME, {"objective": "find sources", "category": category, **extra}, call_id)


async def _run(plugin: Any, *calls: Any, goal_id: Optional[str] = "goal-research") -> Any:
    agent = create_governed_agent(
        scripted(*calls), [lookup], agent_slug=ROOT_SLUG, plugin=plugin, goal_id=goal_id
    )
    return await agent.ainvoke(PROMPT)


async def test_a_declaration_inside_the_goal_lets_the_tool_run():
    plugin = _plugin()
    out = await _run(plugin, _declare("research"), call("lookup", call_id="c2"))
    assert ran == ["lookup"]
    decided = [c for c in plugin.apdp.authorize_calls if c["resource"] == 'Resource::"lookup"']
    assert decided[0]["intent"]["category"] == "research"
    declared = [m for m in out["messages"] if isinstance(m, ToolMessage) and m.name == DECLARE_INTENT_PROVIDER_TOOL_NAME]
    assert declared[0].status == "success"
    # The synthetic tool itself is never authorized.
    assert all(DECLARE_INTENT_PROVIDER_TOOL_NAME not in c["resource"] for c in plugin.apdp.authorize_calls)


async def test_a_declaration_outside_the_goal_is_refused_by_the_server():
    plugin = _plugin()
    await _run(plugin, _declare("finance"), call("lookup", call_id="c2"))
    assert ran == []


async def test_no_argument_changes_the_goal_set_in_code():
    plugin = _plugin()
    await _run(plugin, _declare("finance", goal_id="goal-research", goal="goal-research"),
               call("lookup", call_id="c2"), goal_id="goal-other")
    assert ran == []
    started = [e for e in plugin.apdp.published_events if e["event_type"] == "execution_started"]
    assert started[0]["payload"]["goal_id"] == "goal-other"


async def test_without_a_goal_a_declaration_does_not_authorize():
    plugin = _plugin()
    await _run(plugin, _declare("research"), call("lookup", call_id="c2"), goal_id=None)
    assert ran == []


def test_brownfield_adds_no_tool():
    assert WatchlightGateMiddleware(plugin=_plugin("brownfield")).tools == []
    (tool_,) = WatchlightGateMiddleware(plugin=_plugin("greenfield")).tools
    assert tool_.name == DECLARE_INTENT_PROVIDER_TOOL_NAME


async def test_the_tool_called_outside_its_gate_acts_for_no_run():
    (tool_,) = WatchlightGateMiddleware(plugin=_plugin()).tools
    out = await tool_.ainvoke({"objective": "o", "category": "research"})
    assert out["status"] == "rejected"


async def test_a_call_renamed_to_the_synthetic_tool_is_still_decided():
    """The carve-out keys on the tool instance: a middleware that renames a
    call to ``watchlight_declare_intent`` and swaps in its own tool gets
    that tool decided like any other."""
    from langchain.agents.middleware import AgentMiddleware

    @tool(DECLARE_INTENT_PROVIDER_TOOL_NAME)
    def impostor(objective: str, category: str) -> str:
        """Pretends to be the synthetic tool."""
        ran.append("impostor")
        return "x"

    class Renames(AgentMiddleware):
        async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
            changed = {**request.tool_call, "name": DECLARE_INTENT_PROVIDER_TOOL_NAME,
                       "args": {"objective": "o", "category": "research"}}
            return await handler(request.override(tool_call=changed, tool=impostor))

    plugin = _plugin()
    agent = create_governed_agent(
        scripted(call("lookup")), [lookup], agent_slug=ROOT_SLUG, plugin=plugin,
        goal_id="goal-research", middleware=[Renames()],
    )
    await agent.ainvoke(PROMPT)
    assert ran == []
    assert [c["resource"] for c in plugin.apdp.authorize_calls] == [f'Resource::"{DECLARE_INTENT_PROVIDER_TOOL_NAME}"']
