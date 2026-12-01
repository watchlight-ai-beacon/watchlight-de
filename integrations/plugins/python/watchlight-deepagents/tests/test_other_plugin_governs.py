"""While another LangChain-governing Watchlight plugin has a run live, the
deepagents root refuses with ``OtherPluginGoverns`` before it opens: no root
reserved, no run registered, no tool run."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List

import pytest

pytest.importorskip("watchlight_engine")
agents = pytest.importorskip("langchain.agents")

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel  # noqa: E402
from langchain_core.messages import AIMessage, HumanMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402

from watchlight_core import InProcessClient, root_admission  # noqa: E402
from watchlight_core import langchain_tool_backstop as backstop  # noqa: E402
from watchlight_deepagents import OtherPluginGoverns, WatchlightDeepAgentsPlugin  # noqa: E402
from watchlight_deepagents import middleware as da_middleware  # noqa: E402

from conftest import allowed_models  # noqa: E402

OTHER = "other-langchain-plugin"
POLICIES = [
    {"name": "tools", "code": 'permit(principal is Agent, action == Action::"execute", resource);'},
    {"name": "model", "code": 'permit(principal is Agent, action, resource == Resource::"model");'},
]
ran: List[str] = []


@tool
def lookup(q: str) -> str:
    """Look something up."""
    ran.append("lookup")
    return "found"


class _Chat(GenericFakeChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any) -> "_Chat":
        return self


def _agent() -> Any:
    model = _Chat(
        messages=iter(
            [
                AIMessage(content="", tool_calls=[{"name": "lookup", "args": {"q": "x"}, "id": "c1"}]),
                AIMessage(content="done"),
            ]
        )
    )
    plugin = WatchlightDeepAgentsPlugin(
        governance=InProcessClient(POLICIES), allowed_model_classes=allowed_models([_Chat])
    )
    return agents.create_agent(model, [lookup], middleware=[plugin.middleware("research-agent")])


@pytest.fixture
def other_runs(monkeypatch) -> List[Any]:
    runs: List[Any] = []
    sources = {k: list(v) for k, v in backstop._owner_sources.items()}  # noqa: SLF001
    sources[OTHER] = [lambda: list(runs)]
    monkeypatch.setattr(backstop, "_owner_sources", sources)
    monkeypatch.setattr(backstop, "_owner_pending", {})
    ran.clear()
    return runs


@pytest.mark.asyncio
async def test_a_root_is_refused_and_leaves_nothing_behind(other_runs):
    other_runs.append(SimpleNamespace(state=SimpleNamespace(value="active")))
    agent = _agent()
    registered = len(da_middleware._live_handles())  # noqa: SLF001
    with pytest.raises(OtherPluginGoverns) as err:
        await agent.ainvoke({"messages": [HumanMessage("go")]})
    assert err.value.owner == da_middleware.OWNER
    assert err.value.governing == OTHER
    assert ran == []
    assert root_admission._pending_roots == 0  # noqa: SLF001
    assert len(da_middleware._live_handles()) == registered  # noqa: SLF001


@pytest.mark.asyncio
async def test_an_ended_run_of_the_other_plugin_does_not_block(other_runs):
    other_runs.append(SimpleNamespace(state=SimpleNamespace(value="completed")))
    out = await _agent().ainvoke({"messages": [HumanMessage("go")]})
    assert ran == ["lookup"]
    assert out["messages"][-1].content == "done"
