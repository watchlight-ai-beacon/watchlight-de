"""The run's objective is only ever the one the operator declared.

Nothing is derived from the graph's input: with no declared objective the
run's ``execution_started`` carries neither ``intent_objective`` nor
``intent_provenance``, and prompt text reaches no event. A declared
objective is recorded with provenance ``declared``.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, TypedDict

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.graph import END, StateGraph
from langgraph.prebuilt import ToolNode
from watchlight_core_testing import MockApdpClient

from watchlight_langgraph import WatchlightLangGraphPlugin
from watchlight_langgraph.callbacks import _EventBuffer, _capture_chain_start
from watchlight_langgraph.traces import translate_langgraph_event

from .scripted_anthropic import ScriptedChat

AGENT_UUID = "11111111-1111-4111-8111-cccccccccccc"
CANARY = "wl-canary-intent-3f9a-prompt-text"


@tool
def lookup(q: str) -> str:
    """Look something up."""
    return "found"


class _State(TypedDict, total=False):
    messages: List[BaseMessage]
    input: str
    question: str
    query: str
    prompt: str


def _graph() -> Any:
    model = ScriptedChat(
        answers=[
            AIMessage(content="", tool_calls=[{"name": "lookup", "args": {"q": "x"}, "id": "c1"}]),
            AIMessage(content="done"),
        ]
    ).bind_tools([lookup])
    node = ToolNode([lookup])

    async def call_model(state: _State) -> _State:
        return {"messages": state["messages"] + [await model.ainvoke(state["messages"])]}

    async def run_tools(state: _State) -> _State:
        out = await node.ainvoke({"messages": state["messages"]})
        return {"messages": state["messages"] + out["messages"]}

    graph = StateGraph(_State)
    graph.add_node("model", call_model)
    graph.add_node("tools", run_tools)
    graph.set_entry_point("model")
    graph.add_conditional_edges("model", lambda s: "tools" if s["messages"][-1].tool_calls else END)
    graph.add_edge("tools", "model")
    return graph.compile()


def _inputs() -> Dict[str, Any]:
    """The canary in every place the removed derivation read: the last
    human message and the input, question, query and prompt keys."""
    return {
        "messages": [HumanMessage("earlier turn"), HumanMessage(CANARY)],
        "input": CANARY,
        "question": CANARY,
        "query": CANARY,
        "prompt": CANARY,
    }


def _backend() -> MockApdpClient:
    backend = MockApdpClient(default_decision="Allow")
    backend.known_agents["research-analyst"] = AGENT_UUID
    return backend


async def _run(declared: Optional[str]) -> MockApdpClient:
    backend = _backend()
    plugin = WatchlightLangGraphPlugin(apdp_url="https://server.test")
    plugin.apdp = backend  # type: ignore[assignment]
    async with await plugin.start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True, declared_intent_objective=declared)
        await _graph().ainvoke(_inputs())
    return backend


def _started(backend: MockApdpClient) -> List[Dict[str, Any]]:
    return [e for e in backend.published_events if e["event_type"] == "execution_started"]


@pytest.mark.asyncio
async def test_no_intent_objective_from_prompt_text() -> None:
    backend = await _run(declared=None)
    started = _started(backend)
    # The handler's own start (from the graph's top-level chain) is there.
    assert any((e.get("metadata") or {}).get("source") == "langgraph.callback" for e in started)
    for event in started:
        assert "intent_objective" not in event["payload"]
        assert "intent_provenance" not in event["payload"]
    assert backend.published_events
    for event in backend.published_events:
        assert CANARY not in json.dumps(event, default=str)
        assert (event.get("payload") or {}).get("intent_provenance") != "plugin_derived"


@pytest.mark.asyncio
async def test_declared_objective_is_recorded() -> None:
    backend = await _run(declared="Collect the Q3 filings")
    handler_started = [
        e for e in _started(backend)
        if (e.get("metadata") or {}).get("source") == "langgraph.callback"
    ]
    assert handler_started
    for event in handler_started:
        assert event["payload"]["intent_objective"] == "Collect the Q3 filings"
        assert event["payload"]["intent_provenance"] == "declared"
    for event in backend.published_events:
        assert CANARY not in json.dumps(event, default=str)


def test_the_translator_ignores_a_derived_objective() -> None:
    """A captured start with an objective under any key but the declared one
    records no intent: the translator has no derived lane."""
    buffer = _EventBuffer()
    _capture_chain_start(buffer, {"name": "agent"}, {"input": CANARY}, run_id="r1")
    captured = buffer.drain()[0]
    captured["_intent_extracted"] = CANARY
    event = translate_langgraph_event(event=captured, execution_id="exec", agent_id="agent-1")
    assert event is not None
    assert "intent_objective" not in event["payload"]
    assert "intent_provenance" not in event["payload"]
    assert CANARY not in json.dumps(event, default=str)
    captured.pop("_intent_extracted")
    # The capture itself keeps nothing of the graph's input.
    assert CANARY not in json.dumps(captured, default=str)


from .test_otlp_export import _clean_otlp_env, in_memory_otel  # noqa: E402,F401 - fixtures


@pytest.mark.asyncio
async def test_declared_objective_without_category(monkeypatch, in_memory_otel) -> None:
    """An objective declared with no category is recorded as it is: no
    category is derived or guessed, and OTLP reads ``unknown``."""
    monkeypatch.setenv("WL_OTLP_PROFILE", "standard")
    monkeypatch.setenv("WL_OTLP_ENDPOINT", "http://collector.invalid:4318")
    backend = await _run(declared="Collect the Q3 filings")
    started = _started(backend)
    assert started
    for event in started:
        assert "intent_category" not in event["payload"]
    handler_started = [
        e for e in started if (e.get("metadata") or {}).get("source") == "langgraph.callback"
    ]
    assert [e["payload"]["intent_objective"] for e in handler_started] == ["Collect the Q3 filings"]
    assert [e["payload"]["intent_provenance"] for e in handler_started] == ["declared"]
    for event in backend.published_events:
        assert CANARY not in json.dumps(event, default=str)
    spans = [s for s in in_memory_otel.spans.get_finished_spans() if s.name == "agent.started"]
    assert spans
    assert {(s.attributes or {}).get("wl.intent.category") for s in spans} == {"unknown"}
    assert "declared" in {(s.attributes or {}).get("wl.intent.provenance") for s in spans}
    assert CANARY not in json.dumps(
        [dict(s.attributes or {}) for s in in_memory_otel.spans.get_finished_spans()], default=str
    )


def test_a_long_declared_objective_is_bounded() -> None:
    from watchlight_core import INTENT_OBJECTIVE_MAX_BYTES

    objective = "é" * 500  # 1,000 bytes in UTF-8
    assert len(objective.encode("utf-8")) == 1000
    buffer = _EventBuffer()
    _capture_chain_start(
        buffer, {"name": "agent"}, {}, run_id="r1", declared_intent_objective=objective
    )
    event = translate_langgraph_event(event=buffer.drain()[0], execution_id="e", agent_id="a")
    recorded = event["payload"]["intent_objective"]
    assert 0 < len(recorded.encode("utf-8")) <= INTENT_OBJECTIVE_MAX_BYTES
    assert objective.startswith(recorded)
    assert event["payload"]["intent_provenance"] == "declared"
