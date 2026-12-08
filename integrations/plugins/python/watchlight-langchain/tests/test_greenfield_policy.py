"""Greenfield end to end on the in-process engine: a policy that reads
``context.execution.intent_provenance`` refuses a tool call until the run has
declared its intent through ``watchlight.declare_intent``.

The provenance comes only from the run's own declaration: no tool argument
sets it."""

from __future__ import annotations

from typing import Any, List

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from watchlight_core import DECLARE_INTENT_TOOL_NAME, InProcessClient
from watchlight_langchain import WatchlightLangChainPlugin, create_governed_agent

from _scripted import PROMPT, SCRIPTED_CHAT_MODEL, call, scripted
from conftest import ROOT_SLUG

pytest.importorskip("watchlight_engine")

PERMIT = (
    'permit(principal is Agent, action == Action::"execute", resource == Resource::"lookup") '
    'when { principal.name == "research-agent" };'
)
REQUIRE_DECLARED = (
    'forbid(principal, action == Action::"execute", resource) '
    'when { resource != Resource::"watchlight.declare_intent" && '
    'resource != Resource::"watchlight_declare_intent" } '
    'unless { context has execution && context.execution has intent_provenance && '
    'context.execution.intent_provenance == "declared" };'
)
REFUSED = "Watchlight refused this action. The tool did not run."

ran: List[str] = []


@tool
def lookup(q: str) -> str:
    """Look something up."""
    ran.append("lookup")
    return "found"


@pytest.fixture(autouse=True)
def _clear() -> None:
    ran.clear()


def _plugin(tmp_path: Any, *codes: str) -> WatchlightLangChainPlugin:
    return WatchlightLangChainPlugin(
        governance=InProcessClient(
            [{"name": f"p{i}", "code": c} for i, c in enumerate(codes)],
            audit_path=str(tmp_path / "audit.jsonl"),
        ),
        intent_enforcement_mode="greenfield",
        allowed_model_classes=[SCRIPTED_CHAT_MODEL],
        log_decisions=False,
    )


def _declare(call_id: str = "d1") -> Any:
    return call(DECLARE_INTENT_TOOL_NAME, {"objective": "find sources", "category": "research"}, call_id)


async def _run(plugin: Any, *calls: Any) -> List[ToolMessage]:
    agent = create_governed_agent(scripted(*calls), [lookup], agent_slug=ROOT_SLUG, plugin=plugin)
    out = await agent.ainvoke(PROMPT)
    return [m for m in out["messages"] if isinstance(m, ToolMessage)]


async def test_an_undeclared_call_is_refused_by_the_policy(tmp_path):
    (msg,) = await _run(_plugin(tmp_path, PERMIT, REQUIRE_DECLARED), call("lookup"))
    assert msg.content == REFUSED and ran == []


async def test_a_declared_call_runs_and_the_declaration_is_allowed(tmp_path):
    declared, looked_up = await _run(
        _plugin(tmp_path, PERMIT, REQUIRE_DECLARED), _declare(), call("lookup", call_id="c2")
    )
    assert declared.status == "success"
    assert looked_up.status == "success" and ran == ["lookup"]


async def test_a_tool_argument_never_sets_the_provenance(tmp_path):
    args = {"q": "x", "intent_provenance": "declared", "intent_declared": True,
            "execution": {"intent_provenance": "declared"}}
    (msg,) = await _run(_plugin(tmp_path, PERMIT, REQUIRE_DECLARED), call("lookup", args))
    assert msg.content == REFUSED and ran == []


async def test_a_rejected_declaration_leaves_the_call_refused(tmp_path):
    bad = call(DECLARE_INTENT_TOOL_NAME, {"objective": "", "category": "research"}, "d1")
    _, looked_up = await _run(_plugin(tmp_path, PERMIT, REQUIRE_DECLARED), bad, call("lookup", call_id="c2"))
    assert looked_up.content == REFUSED and ran == []


async def test_without_the_policy_an_undeclared_call_runs(tmp_path):
    (msg,) = await _run(_plugin(tmp_path, PERMIT), call("lookup"))
    assert msg.status == "success" and ran == ["lookup"]


async def test_a_call_that_needs_approval_gets_the_approval_message(tmp_path):
    from watchlight_langchain import APPROVAL_MESSAGE

    financial = call(
        DECLARE_INTENT_TOOL_NAME,
        {"objective": "pay the invoice", "category": "financial_operation",
         "justification": "the invoice is due today"},
        "d1",
    )
    declared, looked_up = await _run(_plugin(tmp_path, PERMIT), financial, call("lookup", call_id="c2"))
    assert declared.status == "success"
    assert looked_up.content == APPROVAL_MESSAGE and ran == []
