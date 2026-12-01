"""A model call is recorded as what the middleware hook saw.

The hook sees the model turn, never an HTTP request: the model may be any
provider's, or a local one that makes no request. So the event names the
model and carries an empty ``method`` and ``path`` (the event schema
requires both as strings). An allowed call carries no ``response_status``;
only a refused one does (``tests/test_ungoverned_inner_agent_refused.py``).
Driven with a
scripted model that is no provider's, through the stub middleware and
through a real ``create_governed_deep_agent`` graph.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from watchlight_core_testing import assert_canonical_event, assert_payload_matches_schema

from conftest import (
    ROOT_SLUG,
    RecordingHandler,
    StubModelRequest,
    make_root_middleware,
    start_root,
)

MODEL_NAME = "scripted-local-model"


def _model_events(mock_apdp: Any) -> List[Dict[str, Any]]:
    return [e for e in mock_apdp.published_events if e["event_type"] == "api_request_observed"]


def _assert_no_http_request_recorded(event: Dict[str, Any]) -> None:
    payload = event["payload"]
    assert payload["method"] == ""
    assert payload["path"] == ""
    assert "response_status" not in payload
    assert payload["resource"] == {
        "resource_type": "model",
        "identifier": MODEL_NAME,
        "endpoint": f"deepagents://model/{MODEL_NAME}",
    }
    assert_payload_matches_schema(event)
    assert_canonical_event(event, expected_uri_prefix="deepagents://")


async def test_a_model_call_records_the_model_and_no_http_request(plugin, mock_apdp):
    mw = make_root_middleware(plugin)
    state = await start_root(mw)

    await mw.awrap_model_call(StubModelRequest(state=state, model=MODEL_NAME), RecordingHandler())

    (event,) = _model_events(mock_apdp)
    _assert_no_http_request_recorded(event)


async def test_a_scripted_model_on_a_real_graph_records_no_http_request(plugin, mock_apdp):
    pytest.importorskip("deepagents", reason="deepagents not installed")
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.tools import tool

    from watchlight_deepagents import create_governed_deep_agent
    from watchlight_deepagents.middleware import _HANDLE_REGISTRY

    # In-process stand-in for a chat model (tests only): makes no request.
    class _ScriptedModel(GenericFakeChatModel):
        model_name: str = MODEL_NAME

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            return self

    @tool
    def search(query: str) -> str:
        """Search."""
        return "results"

    turns = [
        AIMessage(content="", tool_calls=[{"name": "search", "args": {"query": "q"}, "id": "c1"}]),
        AIMessage(content="done"),
    ]
    mock_apdp.default_decision = "Allow"
    # Runs other test modules drive by hand and leave open are not live here.
    left_open = dict(_HANDLE_REGISTRY)
    _HANDLE_REGISTRY.clear()
    try:
        agent = create_governed_deep_agent(
            model=_ScriptedModel(messages=iter(turns)),
            tools=[search],
            agent_slug=ROOT_SLUG,
            plugin=plugin,
        )
        await agent.ainvoke({"messages": [{"role": "user", "content": "go"}]})
    finally:
        _HANDLE_REGISTRY.update(left_open)

    events = _model_events(mock_apdp)
    # One event per model call.
    assert len(events) == len(turns)
    for event in events:
        _assert_no_http_request_recorded(event)
