"""The synchronous invoke, stream and batch, and a synchronous resume, are
refused with ``GovernanceUnavailable`` before any model call. The error
names ``ainvoke`` and ``astream``."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List

import pytest
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from watchlight_core import GovernanceUnavailable
from watchlight_langchain import create_governed_agent
from watchlight_langchain import _lifecycle as lc
from watchlight_langchain.middleware import WatchlightGateMiddleware, WatchlightLifecycleMiddleware

from _scripted import PROMPT, call, scripted
from conftest import ROOT_SLUG

ran: List[str] = []


@tool
def ping(q: str) -> str:
    """Ping."""
    ran.append("ping")
    return "pong"


@pytest.fixture(autouse=True)
def _clear() -> None:
    ran.clear()


def _refused(exc: BaseException) -> None:
    assert isinstance(exc, GovernanceUnavailable)
    assert "ainvoke" in str(exc) and "astream" in str(exc)


@pytest.mark.parametrize(
    "path",
    [
        lambda agent: agent.invoke(PROMPT),
        lambda agent: list(agent.stream(PROMPT)),
        lambda agent: agent.batch([PROMPT, PROMPT]),
        lambda agent: agent.with_config({"tags": ["x"]}).invoke(PROMPT),
        lambda agent: agent.with_retry(stop_after_attempt=1).invoke(PROMPT),
    ],
    ids=["invoke", "stream", "batch", "with_config", "with_retry"],
)
def test_the_sync_paths_are_refused_before_any_model_call(plugin, mock_apdp, path):
    model = scripted(call("ping"))
    agent = create_governed_agent(model, [ping], agent_slug=ROOT_SLUG, plugin=plugin)
    with pytest.raises(Exception) as err:
        path(agent)
    _refused(err.value)
    assert model.calls == 0 and ran == []
    assert mock_apdp.published_events == [] and mock_apdp.authorize_calls == []


async def test_a_sync_resume_is_refused_before_any_model_call(plugin, mock_apdp):
    mock_apdp.default_decision = "Allow"
    model = scripted(call("ping"))
    agent = create_governed_agent(
        model,
        [ping],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
        middleware=[HumanInTheLoopMiddleware(interrupt_on={"ping": True})],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "sync-resume"}}
    await agent.ainvoke(PROMPT, config)
    assert len(lc._REGISTRY) == 1  # paused at the interrupt
    calls = model.calls
    with pytest.raises(Exception) as err:
        agent.invoke(Command(resume={"decisions": [{"type": "approve"}]}), config)
    _refused(err.value)
    assert model.calls == calls and ran == []


def _sync_hook_calls(plugin: Any) -> List[Any]:
    life = WatchlightLifecycleMiddleware(plugin=plugin, agent_slug=ROOT_SLUG, goal_id=None, ttl_seconds=60)
    gate = WatchlightGateMiddleware(plugin=plugin)
    request = SimpleNamespace(state={}, tool_call={"name": "ping", "args": {}, "id": "c"})

    def never(_request: Any) -> Any:
        raise AssertionError("the handler ran")

    return [
        lambda: life.before_agent({}, None),
        lambda: life.before_model({}, None),
        lambda: life.after_agent({}, None),
        lambda: gate.before_agent({}, None),
        lambda: gate.wrap_model_call(request, never),
        lambda: gate.wrap_tool_call(request, never),
    ]


def test_every_sync_hook_refuses(plugin):
    """A sync resume skips before_agent, so every sync hook refuses."""
    for hook in _sync_hook_calls(plugin):
        with pytest.raises(GovernanceUnavailable) as err:
            hook()
        _refused(err.value)


@pytest.mark.parametrize("path", ["invoke", "stream"])
def test_the_graph_refuses_before_any_node_runs(plugin, monkeypatch, path):
    """The governed graph refuses the sync entry points itself; the sync
    hooks are a second line, never reached."""
    reached: List[str] = []

    def record(self: Any, state: Any, runtime: Any) -> Any:
        reached.append("before_agent")
        raise lc.sync_refused("before_agent")

    monkeypatch.setattr(WatchlightLifecycleMiddleware, "before_agent", record)
    agent = create_governed_agent(scripted(), [], agent_slug=ROOT_SLUG, plugin=plugin)
    with pytest.raises(GovernanceUnavailable):
        if path == "invoke":
            agent.invoke(PROMPT)
        else:
            next(iter(agent.stream(PROMPT)))
    assert reached == []
