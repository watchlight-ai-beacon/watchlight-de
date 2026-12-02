"""Cross-plugin conformance: the SDK conformance runner passes against this
plugin, and every event a governed agent emits is canonical and
``langchain``-namespaced."""

from __future__ import annotations

from typing import Any

from langchain_core.tools import tool

from watchlight_core_testing import assert_canonical_event
from watchlight_core_testing.conformance import (
    discover_plugin_class,
    discover_translator,
    load_plugin_module,
    run_conformance,
)
from watchlight_langchain import SOURCE_TAG, create_governed_agent
from watchlight_langchain.traces import translate_langchain_event

from _scripted import PROMPT, call, scripted
from conftest import ROOT_SLUG


def test_module_is_discoverable() -> None:
    module = load_plugin_module("watchlight_langchain")
    assert discover_plugin_class(module).__name__ == "WatchlightLangChainPlugin"
    assert discover_translator(module) is not None


async def test_the_conformance_runner_passes() -> None:
    passed, report = await run_conformance("watchlight_langchain")
    assert passed, "\n".join(report)


@tool
def lookup(q: str) -> str:
    """Look something up."""
    return "found"


async def test_every_emitted_event_is_canonical_and_namespaced(plugin, mock_apdp):
    mock_apdp.decisions[("execute", "lookup")] = "Allow"
    agent = create_governed_agent(
        scripted(call("lookup"), call("send_email", call_id="c2")),
        [lookup],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
    )
    await agent.ainvoke(PROMPT)
    seen = set()
    for event in mock_apdp.published_events:
        seen.add(event["event_type"])
        assert_canonical_event(event, expected_uri_prefix="langchain://")
        assert event["metadata"]["source"].startswith(SOURCE_TAG)
    assert {"execution_started", "api_request_observed", "tool_call_observed", "execution_completed"} <= seen


def test_the_translator_maps_a_tool_call_without_values() -> None:
    event: Any = translate_langchain_event(
        {"hook": "tool_call", "tool_name": "lookup", "args": {"q": "secret-value"}, "decision": "Allow"},
        execution_id="exec_1",
        agent_id="11111111-1111-4111-8111-111111111111",
    )
    assert event is not None
    assert "secret-value" not in repr(event)
    assert_canonical_event(event, expected_uri_prefix="langchain://")
