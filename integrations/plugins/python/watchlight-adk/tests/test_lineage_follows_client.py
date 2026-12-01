"""Lineage is published through the plugin's current client.

The README quickstart constructs the plugin and then assigns an
``InProcessClient``. These tests run that shape through ADK's real
``InMemoryRunner`` with a scripted model and the Developer Edition engine,
and read the audit file the client writes:

* a client assigned after construction receives the run's lineage;
* a client assigned between two runs receives the second run's lineage, and
  the first run's stays where it was written;
* a client assigned while a run is open does not receive that run's
  lineage: the run keeps publishing through the client that opened it.

The last tests need no engine: removing the client and assigning it again
(what ``mock.patch.object`` does on exit), an emitter that was given a client
of its own, and the bound on how many open run trees keep a client.

Without the engine the tests that run a policy skip; with
``WATCHLIGHT_REQUIRE_ENGINE`` set (CI) a missing engine fails here.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, AsyncGenerator, Callable, Dict, List
from unittest import mock

import pytest

try:
    import watchlight_engine  # noqa: F401
except ImportError:
    if os.environ.get("WATCHLIGHT_REQUIRE_ENGINE", "").strip() not in ("", "0"):
        raise  # required: a missing engine fails
    _ENGINE = False
else:
    _ENGINE = True

needs_engine = pytest.mark.skipif(not _ENGINE, reason="the Developer Edition engine is not installed")

from google.adk.agents import LlmAgent
from google.adk.models import LlmRequest, LlmResponse
from google.adk.runners import InMemoryRunner
from google.genai import types
from pydantic import PrivateAttr

from watchlight_core import InProcessClient
from watchlight_adk import WatchlightPlugin
from watchlight_adk import lineage as lineage_module

from .test_subagent_time_budget import _call, _final, _RecordingScriptedLlm

ROOT_NAME = "research_agent"
ROOT_SLUG = "agent-research-agent"
APP_NAME = "research"
USER_ID = "user-1"
# The plugin attribute that holds the client.
CLIENT_ATTR = "apdp"

# The quickstart's policies: model turns and reads, nothing else.
POLICIES = [
    {
        "name": "model",
        "code": 'permit(principal is Agent, action == Action::"chat", resource) '
        f'when {{ principal.name == "{ROOT_SLUG}" }};',
    },
    {
        "name": "reader",
        "code": 'permit(principal is Agent, action == Action::"read", resource) '
        f'when {{ principal.name == "{ROOT_SLUG}" }};',
    },
]

RAN: List[str] = []


def read_report(name: str) -> dict:
    """Read a report."""
    RAN.append("read_report")
    return {"text": f"report {name}"}


def delete_report(name: str) -> dict:
    """Delete a report."""
    RAN.append("delete_report")
    return {"ok": True}


class _SteppingLlm(_RecordingScriptedLlm):
    """The scripted model, running a step the test names before a turn."""

    _before_turn: Dict[int, Callable[[], None]] = PrivateAttr(default_factory=dict)

    def before_turn(self, index: int, step: Callable[[], None]) -> "_SteppingLlm":
        self._before_turn[index] = step
        return self

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        step = self._before_turn.get(self._cursor)
        if step is not None:
            step()
        async for response in super().generate_content_async(llm_request, stream):
            yield response


def _plugin() -> WatchlightPlugin:
    return WatchlightPlugin(
        agent_slug=ROOT_SLUG, root_agent_name=ROOT_NAME, log_decisions=False
    )


def _use(plugin: WatchlightPlugin, client: Any) -> None:
    """The quickstart's assignment."""
    plugin.apdp = client


def _agent(turns: List[Any], tools: List[Callable[..., Any]], model: Any = None) -> LlmAgent:
    model = model or _SteppingLlm(model="scripted")
    return LlmAgent(
        name=ROOT_NAME,
        model=model.script(ROOT_NAME, [], turns),
        instruction="Do the work.",
        tools=tools,
    )


async def _run(plugin: WatchlightPlugin, agent: LlmAgent) -> None:
    runner = InMemoryRunner(agent=agent, app_name=APP_NAME, plugins=[plugin])
    session = await runner.session_service.create_session(app_name=APP_NAME, user_id=USER_ID)
    message = types.Content(role="user", parts=[types.Part.from_text(text="Go.")])
    async for _ in runner.run_async(
        user_id=USER_ID, session_id=session.id, new_message=message
    ):
        pass


def _events(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _types(events: List[Dict[str, Any]]) -> List[str]:
    return [event["event_type"] for event in events]


def _lost_warnings(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING
        and ("lost" in record.getMessage() or "publish" in record.getMessage())
    ]


@pytest.fixture(autouse=True)
def _clean() -> None:
    RAN.clear()


@needs_engine
@pytest.mark.asyncio
async def test_a_client_assigned_after_construction_receives_the_lineage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    monkeypatch.chdir(tmp_path)  # the client writes .watchlight/audit.jsonl
    caplog.set_level(logging.WARNING)
    plugin = _plugin()
    _use(plugin, InProcessClient(POLICIES))
    agent = _agent(
        [_call("read_report", {"name": "q3"}), _call("delete_report", {"name": "q3"}), _final("Done.")],
        [read_report, delete_report],
    )
    try:
        await _run(plugin, agent)
    finally:
        await plugin.close()

    # The read ran; the delete was refused before its body.
    assert RAN == ["read_report"]

    events = _events(tmp_path / ".watchlight" / "audit.jsonl")
    assert _types(events) == [
        "execution_started",
        "api_request_observed",
        "tool_call_observed",
        "api_request_observed",
        "tool_call_observed",
        "api_request_observed",
        "execution_completed",
    ]
    # One run: every event carries the execution the run started.
    assert len({event["execution_id"] for event in events}) == 1
    tools = [e["metadata"]["tool_name"] for e in events if e["event_type"] == "tool_call_observed"]
    assert tools == ["read_report", "delete_report"]
    decisions = [e["payload"]["decision"] for e in events if e["event_type"] == "tool_call_observed"]
    assert decisions == ["Allow", "Deny"]
    assert plugin.lineage.lost_event_count == 0
    assert _lost_warnings(caplog) == []


@needs_engine
@pytest.mark.asyncio
async def test_a_client_assigned_between_runs_receives_the_next_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    caplog.set_level(logging.WARNING)
    first_file, second_file = tmp_path / "first.jsonl", tmp_path / "second.jsonl"
    plugin = _plugin()
    try:
        _use(plugin, InProcessClient(POLICIES, audit_path=str(first_file)))
        await _run(plugin, _agent([_call("read_report", {"name": "a"}), _final("Done.")], [read_report]))
        first_run = _events(first_file)

        _use(plugin, InProcessClient(POLICIES, audit_path=str(second_file)))
        await _run(plugin, _agent([_call("read_report", {"name": "b"}), _final("Done.")], [read_report]))
    finally:
        await plugin.close()

    assert RAN == ["read_report", "read_report"]
    expected = [
        "execution_started",
        "api_request_observed",
        "tool_call_observed",
        "api_request_observed",
        "execution_completed",
    ]
    assert _types(first_run) == expected
    # The second run wrote nothing more to the first client's file.
    assert _events(first_file) == first_run
    second_run = _events(second_file)
    assert _types(second_run) == expected
    assert {e["execution_id"] for e in first_run}.isdisjoint(
        {e["execution_id"] for e in second_run}
    )
    assert plugin.lineage.lost_event_count == 0
    assert _lost_warnings(caplog) == []


@needs_engine
@pytest.mark.asyncio
async def test_a_client_assigned_during_a_run_does_not_receive_that_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """The client is replaced while the model's second turn is being made.
    The open run keeps publishing through the client that opened it, so
    its lineage stays complete there. The new client never opened the run:
    it refuses the run's later decisions (the second read does not run) and
    gets none of its lineage."""
    caplog.set_level(logging.WARNING)
    first_file, second_file = tmp_path / "first.jsonl", tmp_path / "second.jsonl"
    plugin = _plugin()
    _use(plugin, InProcessClient(POLICIES, audit_path=str(first_file)))
    later = InProcessClient(POLICIES, audit_path=str(second_file))

    model = _SteppingLlm(model="scripted").before_turn(1, lambda: _use(plugin, later))
    agent = _agent(
        [_call("read_report", {"name": "a"}), _call("read_report", {"name": "b"}), _final("Done.")],
        [read_report],
        model,
    )
    try:
        await _run(plugin, agent)
    finally:
        await plugin.close()

    # Decisions fail closed on the client that never opened the run.
    assert RAN == ["read_report"]

    first = _events(first_file)
    assert _types(first)[0] == "execution_started"
    assert _types(first)[-1] == "execution_completed"
    assert len({event["execution_id"] for event in first}) == 1
    tools = [e["metadata"]["tool_name"] for e in first if e["event_type"] == "tool_call_observed"]
    assert tools == ["read_report", "read_report"]
    decisions = [e["payload"]["decision"] for e in first if e["event_type"] == "tool_call_observed"]
    assert decisions == ["Allow", "Deny"]
    assert _events(second_file) == []
    assert plugin.lineage.lost_event_count == 0
    assert _lost_warnings(caplog) == []

    # The next run opens on the new client and publishes through it.
    RAN.clear()
    try:
        await _run(plugin, _agent([_call("read_report", {"name": "c"}), _final("Done.")], [read_report]))
    finally:
        await plugin.close()
    assert RAN == ["read_report"]
    assert _types(_events(second_file))[0] == "execution_started"
    assert _types(_events(second_file))[-1] == "execution_completed"
    assert _events(first_file) == first


def test_removing_the_client_and_assigning_it_again_restores_plugin_and_emitter():
    """``mock.patch.object`` removes a patched attribute on exit and assigns
    the original again. After it, the plugin and its emitter are both back
    on the original client."""
    plugin = _plugin()
    original = getattr(plugin, CLIENT_ATTR)
    assert plugin.lineage._apdp is original
    stand_in = object()

    with mock.patch.object(plugin, CLIENT_ATTR, stand_in):
        assert getattr(plugin, CLIENT_ATTR) is stand_in
        assert plugin.lineage._apdp is stand_in

    assert getattr(plugin, CLIENT_ATTR) is original
    assert plugin.lineage._apdp is original


def test_a_removed_client_reads_as_a_missing_attribute():
    plugin = _plugin()
    original = getattr(plugin, CLIENT_ATTR)

    delattr(plugin, CLIENT_ATTR)

    assert not hasattr(plugin, CLIENT_ATTR)
    with pytest.raises(AttributeError, match=CLIENT_ATTR):
        getattr(plugin, CLIENT_ATTR)
    _use(plugin, original)
    assert getattr(plugin, CLIENT_ATTR) is original
    assert plugin.lineage._apdp is original


def test_an_emitter_with_a_client_of_its_own_keeps_it():
    plugin = _plugin()
    own = object()
    plugin.lineage = lineage_module.LineageEmitter(own)

    _use(plugin, object())

    assert plugin.lineage._apdp is own


def test_the_number_of_run_trees_that_keep_a_client_is_bounded():
    first, second = object(), object()
    emitter = lineage_module.LineageEmitter(first)
    bound = lineage_module._MAX_PINNED_TREES

    for index in range(bound + 50):
        assert emitter._client_for(f"exec_{index}") is first
    assert len(emitter._tree_clients) == bound

    emitter._client_replaced(first, second)
    # A tree still in the table keeps its client; the oldest was forgotten
    # and publishes through the current one.
    assert emitter._client_for(f"exec_{bound + 49}") is first
    assert emitter._client_for("exec_0") is second
    assert len(emitter._tree_clients) == bound
