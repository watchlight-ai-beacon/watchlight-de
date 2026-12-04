"""Tool call records in a governed run.

* A tool the plugin lets run has two records, ``started`` and
  ``completed``, both with the decision it ran under. The ``completed``
  one carries the tool body's ``duration_ms`` and ``metadata.completion``:
  ``returned`` or ``raised``, never the exception's text. A cancelled call
  has only its ``started`` record, and its mark never reaches the next
  call.
* A tool the ``ToolNode`` gate refuses never starts and has one record:
  unphased, ``Deny``, the argument names and types only.
  ``metadata.refused`` is set only for a cause the plugin saw itself
  (``timeout``, ``invalid_request``, ``unreachable``); a Deny answer from
  the SDK, whatever its cause, carries none. The refusal is raised
  whatever happens to that record.
* ``metadata.phase`` is set on every call the plugin lets run; a
  cancelled call keeps only its ``started`` record, and every ``completed``
  follows a ``started``.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections import Counter
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.prebuilt import ToolNode, create_react_agent
from watchlight_core import GovernanceUnavailable
from watchlight_core_testing import MockApdpClient

from watchlight_langgraph import WatchlightLangGraphPlugin, tool_gate
from watchlight_langgraph.governance import ToolDenied, governed_tool_call

from .scripted_anthropic import ScriptedChat

AGENT_UUID = "11111111-1111-4111-8111-dddddddddddd"
CANARY = "wl-canary-tool-phase-51e0"
BODY_SECONDS = 0.05


@tool
def slow_lookup(q: str) -> str:
    """Look something up, slowly."""
    # A body that takes a measurable time.
    threading.Event().wait(BODY_SECONDS)
    return "found"


@tool
def send_email(to: str) -> str:
    """Send an email."""
    raise AssertionError("a denied tool body must never run")


@tool
def flaky(q: str) -> str:
    """A tool that fails."""
    raise ValueError(CANARY)


def _backend(decisions: Optional[Dict[str, str]] = None) -> MockApdpClient:
    backend = MockApdpClient(default_decision="Allow")
    backend.known_agents["research-analyst"] = AGENT_UUID
    for name, decision in (decisions or {}).items():
        backend.decisions[("execute", name)] = decision
    return backend


class _Unreachable(MockApdpClient):
    """A backend whose authorize raises, as a transport failure does: the
    SDK answers Deny (it fails closed)."""

    async def authorize(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        raise ConnectionError("policy service unreachable")


def _plugin(backend: MockApdpClient) -> WatchlightLangGraphPlugin:
    plugin = WatchlightLangGraphPlugin(apdp_url="https://server.test")
    plugin.apdp = backend  # type: ignore[assignment]
    return plugin


def _agent(name: str, args: Dict[str, Any], tools: List[Any], call_id: Optional[str] = None) -> Any:
    model = ScriptedChat(
        answers=[
            AIMessage(
                content="",
                tool_calls=[{"name": name, "args": args, "id": call_id or f"call_{name}"}],
            ),
            AIMessage(content="done"),
        ]
    )
    return create_react_agent(model, tools)


def _tool_events(backend: MockApdpClient, name: str) -> List[Dict[str, Any]]:
    return [
        e for e in backend.published_events
        if e["event_type"] == "tool_call_observed"
        and e["payload"]["tool"]["identifier"] == name
    ]


def _phase(event: Dict[str, Any]) -> Optional[str]:
    return (event.get("metadata") or {}).get("phase")


def assert_completed_follows_started(events: List[Dict[str, Any]]) -> None:
    """Every ``completed`` tool record has an earlier ``started`` one of the
    same call: the same execution and tool, each ``started`` paired once."""
    open_calls: Counter = Counter()
    for event in events:
        if event.get("event_type") != "tool_call_observed":
            continue
        key = (event.get("execution_id"), event["payload"]["tool"]["identifier"])
        phase = _phase(event)
        if phase == "started":
            open_calls[key] += 1
        elif phase == "completed":
            assert open_calls[key] > 0, f"completed with no earlier started: {key}"
            open_calls[key] -= 1


def _no_canary(backend: MockApdpClient) -> None:
    for event in backend.published_events:
        assert CANARY not in json.dumps(event, default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize("async_handler", [True, False])
async def test_tool_return_publishes_completed_returned(async_handler: bool) -> None:
    backend = _backend()
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=async_handler)
        await _agent("slow_lookup", {"q": CANARY}, [slow_lookup]).ainvoke(
            {"messages": [HumanMessage("go")]}
        )
    started, completed = _tool_events(backend, "slow_lookup")
    assert _phase(started) == "started" and _phase(completed) == "completed"
    assert started["payload"]["decision"] == completed["payload"]["decision"] == "Allow"
    assert completed["metadata"]["completion"] == "returned"
    assert "completion" not in started["metadata"]
    assert "duration_ms" not in started["payload"]
    # The tool body's time: at least the body's wait, well under a second.
    assert BODY_SECONDS * 1000 <= completed["payload"]["duration_ms"] < 5000
    assert started["payload"]["input_summary"]
    assert_completed_follows_started(backend.published_events)
    _no_canary(backend)


@pytest.mark.asyncio
async def test_tool_raise_publishes_completed_raised() -> None:
    backend = _backend()
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True)
        with pytest.raises(ValueError):
            await _agent("flaky", {"q": "x"}, [flaky]).ainvoke({"messages": [HumanMessage("go")]})
    started, completed = _tool_events(backend, "flaky")
    assert (_phase(started), _phase(completed)) == ("started", "completed")
    assert started["payload"]["decision"] == completed["payload"]["decision"] == "Allow"
    assert completed["metadata"]["completion"] == "raised"
    assert completed["payload"]["duration_ms"] >= 0
    assert_completed_follows_started(backend.published_events)
    _no_canary(backend)


@pytest.mark.asyncio
async def test_tool_cancel_publishes_no_completed() -> None:
    entered = asyncio.Event()
    calls: List[str] = []

    @tool
    async def hang(q: str) -> str:
        """Waits, unless it is the second call."""
        calls.append(q)
        if q == "first":
            entered.set()
            await asyncio.sleep(30)
        return "done"

    backend = _backend()
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True)
        task = asyncio.ensure_future(
            _agent("hang", {"q": "first"}, [hang], call_id="c_first").ainvoke(
                {"messages": [HumanMessage("go")]}
            )
        )
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # A second call in the same context: its own pair, no leaked mark.
        await _agent("hang", {"q": "second"}, [hang], call_id="c_second").ainvoke(
            {"messages": [HumanMessage("go")]}
        )
    assert calls == ["first", "second"]
    records = [(_phase(e), (e.get("metadata") or {}).get("completion")) for e in _tool_events(backend, "hang")]
    # The cancelled call: one started, no completed. The second: a pair.
    assert records == [("started", None), ("started", None), ("completed", "returned")]
    assert all(e["payload"]["decision"] == "Allow" for e in _tool_events(backend, "hang"))
    assert_completed_follows_started(backend.published_events)


@pytest.mark.asyncio
async def test_a_tool_the_gate_denies_has_one_unphased_deny_record() -> None:
    backend = _backend({"send_email": "Deny"})
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True)
        with pytest.raises(ToolDenied):
            await _agent("send_email", {"to": CANARY}, [send_email]).ainvoke(
                {"messages": [HumanMessage("go")]}
            )
    (denied,) = _tool_events(backend, "send_email")
    assert denied["payload"]["decision"] == "Deny"
    assert _phase(denied) is None
    assert "refused" not in (denied.get("metadata") or {})
    assert denied["payload"]["arg_key_summary"] == "to"
    assert "to" in denied["payload"]["input_summary"]
    assert_completed_follows_started(backend.published_events)
    _no_canary(backend)


async def _denied_record(backend: MockApdpClient, run: Any) -> Dict[str, Any]:
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        await run(handle)
    (record,) = [e for e in backend.published_events if e["event_type"] == "tool_call_observed"]
    assert record["payload"]["decision"] == "Deny" and _phase(record) is None
    return record


@pytest.mark.asyncio
async def test_core_deny_carries_no_refused_label(monkeypatch) -> None:
    from watchlight_core.results import AuthorizeResult

    async def via_graph(handle: Any) -> None:
        with pytest.raises((ToolDenied, GovernanceUnavailable)):
            await _agent("send_email", {"to": "a@b"}, [send_email]).ainvoke(
                {"messages": [HumanMessage("go")]}
            )

    # A Deny answer from the server.
    record = await _denied_record(_backend({"send_email": "Deny"}), via_graph)
    assert "refused" not in record.get("metadata", {})

    # An unreachable backend: the SDK fails closed with a Deny answer.
    unreachable = _Unreachable(default_decision="Allow")
    unreachable.known_agents["research-analyst"] = AGENT_UUID
    record = await _denied_record(unreachable, via_graph)
    assert "refused" not in record.get("metadata", {})

    # The SDK's transport-failure Deny itself.
    async def transport_failure(handle: Any) -> None:
        async def deny(**_kw: Any) -> Any:
            return AuthorizeResult.deny_transport_failure()

        monkeypatch.setattr(handle, "authorize_action_detailed", deny)
        await via_graph(handle)

    record = await _denied_record(_backend(), transport_failure)
    assert "refused" not in record.get("metadata", {})

    # A client that raises an exception that is not Watchlight's: the
    # plugin saw it, so it is labelled.
    async def raising(handle: Any) -> None:
        async def boom(**_kw: Any) -> Any:
            raise RuntimeError("client bug")

        monkeypatch.setattr(handle, "authorize_action_detailed", boom)
        await via_graph(handle)

    record = await _denied_record(_backend(), raising)
    assert record["metadata"]["refused"] == "unreachable"

    # A call the gate cannot read.
    async def unreadable(handle: Any) -> None:
        node = ToolNode([send_email])
        request = SimpleNamespace(tool_call={"args": {"to": "a@b"}, "id": "c_bad"}, tool=None)
        with pytest.raises(GovernanceUnavailable):
            await ToolNode.__dict__["_execute_tool_async"](node, request)

    record = await _denied_record(_backend(), unreadable)
    assert record["metadata"]["refused"] == "invalid_request"


@pytest.mark.asyncio
async def test_a_deny_is_raised_when_its_record_cannot_be_published(monkeypatch) -> None:
    backend = _backend({"send_email": "Deny"})
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        original = handle.publish_observation

        async def broken(*args: Any, **kwargs: Any) -> Any:
            if kwargs.get("event_type") == "tool_call_observed":
                raise RuntimeError("lineage down")
            return await original(*args, **kwargs)

        monkeypatch.setattr(handle, "publish_observation", broken)
        with pytest.raises(ToolDenied):
            await _agent("send_email", {"to": "a@b"}, [send_email]).ainvoke(
                {"messages": [HumanMessage("go")]}
            )
    assert _tool_events(backend, "send_email") == []


@pytest.mark.asyncio
async def test_a_decision_that_times_out_is_recorded_as_a_timeout(monkeypatch) -> None:
    """A synchronous graph blocks the run's loop, so the decision cannot be
    made; the call is refused at the decision timeout and recorded once."""
    monkeypatch.setattr(tool_gate, "DECISION_TIMEOUT_SECONDS", 0.3)
    backend = _backend()
    async with await _plugin(backend).start_run(agent_slug="research-analyst"):
        with pytest.raises(GovernanceUnavailable):
            _agent("slow_lookup", {"q": "x"}, [slow_lookup]).invoke(
                {"messages": [HumanMessage("go")]}
            )
    (refused,) = _tool_events(backend, "slow_lookup")
    assert refused["payload"]["decision"] == "Deny"
    assert refused["metadata"]["refused"] == "timeout"
    assert _phase(refused) is None


@pytest.mark.asyncio
async def test_governed_tool_call_records_both_halves_with_allow() -> None:
    backend = _backend()
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True)
        out = await governed_tool_call(
            handle, "slow_lookup", intent={}, context={}, impl=slow_lookup.ainvoke, input={"q": "x"}
        )
    assert out == "found"
    started, completed = _tool_events(backend, "slow_lookup")
    assert (_phase(started), _phase(completed)) == ("started", "completed")
    assert started["payload"]["decision"] == completed["payload"]["decision"] == "Allow"
    assert completed["metadata"]["completion"] == "returned"
    assert_completed_follows_started(backend.published_events)


@pytest.mark.asyncio
async def test_watchlights_declare_intent_tool_records_two_halves_with_no_decision() -> None:
    from watchlight_langgraph.synthetic_tools import build_synthetic_langchain_tools

    backend = _backend()
    async with await _plugin(backend).start_run(agent_slug="research-analyst") as handle:
        handle.callback_handler(async_handler=True)
        synthetic = build_synthetic_langchain_tools(handle, mode="greenfield")
        call = {
            "name": synthetic[0].name,
            "args": {"objective": "audit invoices", "category": "data_analysis"},
            "id": "c_declare",
        }
        model = ScriptedChat(answers=[AIMessage(content="", tool_calls=[call]), AIMessage(content="done")])
        await create_react_agent(model, synthetic).ainvoke({"messages": [HumanMessage("go")]})
    started, completed = _tool_events(backend, synthetic[0].name)
    assert (_phase(started), _phase(completed)) == ("started", "completed")
    assert "decision" not in started["payload"] and "decision" not in completed["payload"]
    assert_completed_follows_started(backend.published_events)


def test_phase_appears_only_on_calls_with_both_records() -> None:
    """Handler level: an end with no recorded start is unphased, and a start
    already sent unphased keeps its end unphased."""
    from watchlight_langgraph.callbacks import (
        _EventBuffer,
        _capture_tool_end,
        _capture_tool_start,
    )
    from watchlight_langgraph.traces import translate_langgraph_events

    buffer = _EventBuffer()
    _capture_tool_end(buffer, "out", run_id="orphan", name="t")
    _capture_tool_start(buffer, {"name": "t"}, "x", run_id="r1", inputs={"q": "x"})
    sent = buffer.drain()  # the start leaves unphased before its end
    _capture_tool_end(buffer, "out", run_id="r1", name="t")
    _capture_tool_start(buffer, {"name": "t"}, "x", run_id="r2", inputs={"q": "x"})
    _capture_tool_end(buffer, "out", run_id="r2", name="t")
    events = translate_langgraph_events(
        events=sent + buffer.drain(), execution_id="e", agent_id="a"
    )
    phases = [_phase(e) for e in events]
    # orphan end, r1 start, r1 end, r2 start, r2 end
    assert phases == [None, None, None, "started", "completed"]
    assert all("decision" not in e["payload"] for e in events)


class _Recorder:
    """A run handle stand-in that records what is published on it."""

    def __init__(self) -> None:
        self.published: List[Dict[str, Any]] = []

    async def publish_observation(self, **kwargs: Any) -> None:
        self.published.append(kwargs)


def test_a_queued_refusal_holds_no_raw_argument_value() -> None:
    secret = f"{CANARY}-queued-value"

    class _Sentinel:
        def __repr__(self) -> str:
            return secret

    sentinel = _Sentinel()
    handle = _Recorder()
    request = SimpleNamespace(
        tool_call={"name": "send_email", "args": {"to": secret, "attachment": sentinel}, "id": "c1"}
    )
    assert tool_gate._queue_refusal(handle, request, ToolDenied("send_email", "denied"))
    try:
        (entry,) = [e for e in tool_gate._gate_refusals if e[0] is handle]
        for part in entry[1:]:
            assert part is not sentinel
            assert not isinstance(part, (dict, list, tuple))
            assert secret not in repr(part)
        assert entry[3] == "attachment,to"
    finally:
        asyncio.run(tool_gate.publish_tool_gate_refusals(handle))
    (published,) = handle.published
    assert secret not in json.dumps(published, default=str)


def test_a_refusal_record_bounds_the_tool_name() -> None:
    long_name = "t" * 10_000
    handle = _Recorder()
    request = SimpleNamespace(tool_call={"name": long_name, "args": {}, "id": "c1"})
    assert tool_gate._queue_refusal(handle, request, ToolDenied(long_name, "denied"))
    asyncio.run(tool_gate.publish_tool_gate_refusals(handle))
    (published,) = handle.published
    tool_ref = published["payload"]["tool"]
    assert tool_ref["identifier"] == "t" * tool_gate.MAX_TOOL_NAME_LEN
    assert tool_ref["endpoint"] == "langgraph://tool/" + "t" * tool_gate.MAX_TOOL_NAME_LEN


def test_a_nested_start_cannot_claim_the_outer_calls_allow() -> None:
    """A second start with the same tool name and call id, inside the
    tool's body, gets no decision: the mark is claimed once."""
    from watchlight_langgraph import tool_phase
    from watchlight_langgraph.callbacks import _EventBuffer, _capture_tool_start

    buffer = _EventBuffer()
    with tool_phase.marked_tool_call("lookup", "c1", tool_phase.ALLOW):
        _capture_tool_start(buffer, {"name": "lookup"}, "x", run_id="outer", tool_call_id="c1")
        _capture_tool_start(buffer, {"name": "lookup"}, "x", run_id="nested", tool_call_id="c1")
    outer, nested = buffer.drain()
    assert (outer["_phase"], outer["_decision"]) == ("started", "Allow")
    assert (nested["_phase"], nested["_decision"]) == (None, None)


def test_a_cancel_reported_through_on_tool_error_publishes_no_completed() -> None:
    """Newer langchain-core reports a cancelled tool through ``on_tool_error``
    with :class:`asyncio.CancelledError`. That is a cancel, not a raise: the
    open call is discarded and no ``completed`` record is written."""
    import asyncio as _asyncio

    from watchlight_langgraph.callbacks import (
        _capture_tool_error,
        _capture_tool_start,
        _EventBuffer,
    )

    buffer = _EventBuffer()
    _capture_tool_start(buffer, {"name": "hang"}, "x", run_id="r1", inputs={"q": "x"})
    _capture_tool_error(buffer, _asyncio.CancelledError(), run_id="r1")
    ends = [e for e in buffer.drain() if e.get("hook") == "on_tool_end" or e.get("_completion")]
    assert ends == []
    assert buffer.close_tool("r1") is None  # nothing left open
