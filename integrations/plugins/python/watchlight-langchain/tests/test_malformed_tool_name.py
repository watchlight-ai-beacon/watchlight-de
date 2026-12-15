"""A tool call whose name is a malformed entity reference (a model can send
any name) is refused as the request it is: the model gets
``REFUSED_MESSAGE``, the run is not halted, and the next call is decided.
The policy service answers such a name ``400 malformed_entity_reference``;
the in-process engine is given the same rule."""

from __future__ import annotations

from typing import Any, List

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from watchlight_core import GovernanceUnavailable, InProcessClient
from watchlight_langchain import REFUSED_MESSAGE, WatchlightLangChainPlugin, create_governed_agent

from _scripted import PROMPT, SCRIPTED_CHAT_MODEL, call, scripted
from conftest import ROOT_SLUG

pytest.importorskip("watchlight_engine")

PERMIT_ALL = "permit(principal, action, resource);"

ran: List[str] = []


@tool
def lookup(q: str) -> str:
    """Look something up."""
    ran.append("lookup")
    return "found"


@pytest.fixture(autouse=True)
def _clear() -> None:
    ran.clear()


def _plugin(tmp_path: Any) -> WatchlightLangChainPlugin:
    return WatchlightLangChainPlugin(
        governance=InProcessClient(
            [{"name": "all", "code": PERMIT_ALL}], audit_path=str(tmp_path / "audit.jsonl")
        ),
        allowed_model_classes=[SCRIPTED_CHAT_MODEL],
        log_decisions=False,
    )


async def _run(plugin: Any, name: str) -> List[ToolMessage]:
    model = scripted(call(name, {"q": "x"}, "c1"), call("lookup", {"q": "x"}, "c2"))
    agent = create_governed_agent(model, [lookup], agent_slug=ROOT_SLUG, plugin=plugin)
    out = await agent.ainvoke(PROMPT)
    return [m for m in out["messages"] if isinstance(m, ToolMessage)]


@pytest.mark.parametrize("name", ['evil"tool', 'Foo::"bar', "Foo::bar", "look\x01up"])
async def test_a_malformed_tool_name_is_refused_and_the_run_goes_on(tmp_path, name):
    refused, looked_up = await _run(_plugin(tmp_path), name)
    assert refused.content == REFUSED_MESSAGE
    assert looked_up.status == "success" and ran == ["lookup"]


async def test_without_the_reference_rule_the_run_halts(tmp_path, monkeypatch):
    # Positive control: the engine refuses the name by raising, which reads
    # as no answer and halts the run.
    import watchlight_core.in_process_client as ipc

    monkeypatch.setattr(ipc, "is_well_formed", lambda _term: True)
    with pytest.raises(GovernanceUnavailable):
        await _run(_plugin(tmp_path), 'evil"tool')
    assert ran == []
