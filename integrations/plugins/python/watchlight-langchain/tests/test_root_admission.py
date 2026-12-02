"""One governed root at a time in a process unless declared with
``root_run()``. A governed agent invoked from inside a live governed run
(a tool body) never opens a second root: it is refused before its first
model call. Independent concurrent roots are declared."""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest
from langchain_core.tools import tool

from watchlight_core import NestedRunEscapedError
from watchlight_langchain import create_governed_agent, root_run

from _scripted import PROMPT, call, scripted
from conftest import ROOT_SLUG, nothing_open, terminals


@pytest.fixture(autouse=True)
def _allow(mock_apdp: Any) -> None:
    mock_apdp.default_decision = "Allow"


def _sessions(mock_apdp: Any) -> int:
    return len([e for e in mock_apdp.published_events if e["event_type"] == "execution_started"])


async def test_a_governed_agent_inside_a_tool_body_is_refused(plugin, mock_apdp):
    inner_model = scripted()
    seen: List[BaseException] = []

    @tool
    async def outer(q: str) -> str:
        """Invokes another governed agent from its body."""
        inner = create_governed_agent(inner_model, [], agent_slug=ROOT_SLUG, plugin=plugin)
        try:
            await inner.ainvoke(PROMPT)
        except NestedRunEscapedError as exc:
            seen.append(exc)
        return "outer"

    await create_governed_agent(scripted(call("outer")), [outer], agent_slug=ROOT_SLUG, plugin=plugin).ainvoke(PROMPT)
    assert len(seen) == 1 and inner_model.calls == 0
    assert _sessions(mock_apdp) == 1
    assert terminals(mock_apdp) == ["execution_completed"] and nothing_open()


async def test_concurrent_undeclared_roots_are_refused(plugin, mock_apdp):
    entered, release = asyncio.Event(), asyncio.Event()

    @tool
    async def hold(q: str) -> str:
        """Holds the run."""
        entered.set()
        await release.wait()
        return "held"

    first = asyncio.ensure_future(
        create_governed_agent(scripted(call("hold")), [hold], agent_slug=ROOT_SLUG, plugin=plugin).ainvoke(PROMPT)
    )
    await asyncio.wait_for(entered.wait(), 10)
    second_model = scripted()
    with pytest.raises(NestedRunEscapedError):
        await create_governed_agent(second_model, [], agent_slug=ROOT_SLUG, plugin=plugin).ainvoke(PROMPT)
    assert second_model.calls == 0
    release.set()
    await asyncio.wait_for(first, 10)
    assert nothing_open()


async def test_concurrent_roots_declared_with_root_run_both_open(plugin, mock_apdp):
    async def declared() -> Any:
        async with root_run():
            agent = create_governed_agent(scripted(), [], agent_slug=ROOT_SLUG, plugin=plugin)
            return await agent.ainvoke(PROMPT)

    await asyncio.gather(declared(), declared())
    assert _sessions(mock_apdp) == 2
    assert len(mock_apdp.declared_root_calls) == 2
    assert terminals(mock_apdp) == ["execution_completed", "execution_completed"]
    assert nothing_open()


async def test_root_run_inside_a_live_run_is_refused(plugin, mock_apdp):
    seen: List[BaseException] = []

    @tool
    async def outer(q: str) -> str:
        """Declares a root inside the live run."""
        try:
            async with root_run():
                pass
        except NestedRunEscapedError as exc:
            seen.append(exc)
        return "outer"

    await create_governed_agent(scripted(call("outer")), [outer], agent_slug=ROOT_SLUG, plugin=plugin).ainvoke(PROMPT)
    assert len(seen) == 1 and seen[0].reason == "declared_root_inside_live_run"
    assert mock_apdp.declared_root_calls == []


async def test_an_explicit_run_closes_and_registers_nothing_after(plugin, mock_apdp):
    from watchlight_langchain import _lifecycle as lc

    async with await plugin.start_run(ROOT_SLUG) as handle:
        assert handle in lc.live_handles()
    assert handle not in lc.live_handles()
    assert terminals(mock_apdp) == ["execution_completed"]
