"""Every tool call is decided as ``Action::"execute"`` on the exact tool
name before it runs. Allow runs it once; Deny, an unreachable backend and a
timeout return an opaque error to the model; an approval requirement is
refused with its own message and recorded as ``needs_approval``. Each
branch reaches lineage."""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from watchlight_langchain import UngovernedToolCall
from watchlight_langchain import APPROVAL_MESSAGE, REFUSED_MESSAGE, create_governed_agent
from watchlight_langchain import middleware as mw

from _scripted import PROMPT, call, scripted
from conftest import ROOT_SLUG, events, nothing_open, terminals

ran: List[str] = []


@tool
def lookup(q: str) -> str:
    """Look something up."""
    ran.append("lookup")
    return "found"


@tool
def send_email(to: str) -> str:
    """Send an email."""
    ran.append("send_email")
    return "sent"


@pytest.fixture(autouse=True)
def _clear() -> None:
    ran.clear()


def _agent(plugin: Any, *calls: Any, **kw: Any) -> Any:
    return create_governed_agent(
        scripted(*calls), [lookup, send_email], agent_slug=ROOT_SLUG, plugin=plugin, **kw
    )


def _tool_messages(out: Any) -> List[ToolMessage]:
    return [m for m in out["messages"] if isinstance(m, ToolMessage)]


def _decisions(mock_apdp: Any) -> List[Any]:
    return [
        (e["payload"]["tool"]["identifier"], e["payload"].get("decision"))
        for e in events(mock_apdp, "tool_call_observed")
    ]


async def test_an_allowed_tool_runs_once_decided_on_its_exact_name(plugin, mock_apdp):
    mock_apdp.decisions[("execute", "lookup")] = "Allow"
    out = await _agent(plugin, call("lookup")).ainvoke(PROMPT)
    assert ran == ["lookup"]
    assert [m.status for m in _tool_messages(out)] == ["success"]
    (decision,) = mock_apdp.authorize_calls
    assert decision["action"] == 'Action::"execute"'
    assert decision["resource"] == 'Resource::"lookup"'
    assert _decisions(mock_apdp) == [("lookup", "Allow")]
    assert terminals(mock_apdp) == ["execution_completed"]
    assert nothing_open()


async def test_a_denied_tool_never_runs_and_the_model_gets_an_opaque_error(plugin, mock_apdp):
    out = await _agent(plugin, call("send_email", {"to": "x"})).ainvoke(PROMPT)
    assert ran == []
    (msg,) = _tool_messages(out)
    assert (msg.status, msg.content, msg.name) == ("error", REFUSED_MESSAGE, "send_email")
    assert _decisions(mock_apdp) == [("send_email", "Deny")]
    assert terminals(mock_apdp) == ["execution_completed"]


async def test_needs_approval_is_refused_with_its_own_message_and_recorded_as_such(
    plugin, mock_apdp
):
    mock_apdp.decisions[("execute", "send_email")] = "needs_approval"
    out = await _agent(plugin, call("send_email", {"to": "x"})).ainvoke(PROMPT)
    assert ran == []
    (msg,) = _tool_messages(out)
    assert msg.content == (
        "Watchlight: this action needs human approval, which this agent does not "
        "support yet. The tool did not run. Do not retry it."
    )
    assert msg.content == APPROVAL_MESSAGE and msg.status == "error"
    (event,) = events(mock_apdp, "tool_call_observed")
    assert event["payload"]["decision"] == "needs_approval"
    assert event["metadata"]["approval_request_id"].startswith("appr_")


async def test_an_unreachable_backend_refuses_the_call(plugin, mock_apdp, monkeypatch):
    async def down(*_a: Any, **_kw: Any) -> Any:
        raise ConnectionError("backend down")

    monkeypatch.setattr(mock_apdp, "authorize", down)
    out = await _agent(plugin, call("lookup")).ainvoke(PROMPT)
    assert ran == []
    (msg,) = _tool_messages(out)
    assert (msg.status, msg.content) == ("error", REFUSED_MESSAGE)
    assert _decisions(mock_apdp) == [("lookup", "Deny")]


async def test_a_decision_that_does_not_come_in_time_refuses_the_call(
    plugin, mock_apdp, monkeypatch
):
    async def slow(*_a: Any, **_kw: Any) -> Any:
        await asyncio.sleep(5)
        return {"decision": "Allow", "details": {}}

    monkeypatch.setattr(mock_apdp, "authorize", slow)
    monkeypatch.setattr(mw, "DECISION_TIMEOUT_S", 0.05)
    out = await _agent(plugin, call("lookup")).ainvoke(PROMPT)
    assert ran == []
    (msg,) = _tool_messages(out)
    assert (msg.status, msg.content) == ("error", REFUSED_MESSAGE)
    (event,) = events(mock_apdp, "tool_call_observed")
    assert (event["payload"]["decision"], event["metadata"]["refused"]) == ("Deny", "timeout")


@pytest.mark.parametrize(
    "bad_call",
    [
        {"name": "", "args": {}, "id": "c1"},
        {"name": "lookup", "args": {}, "id": ""},
    ],
)
async def test_a_call_that_cannot_be_read_is_refused(plugin, mock_apdp, bad_call):
    from types import SimpleNamespace

    from watchlight_langchain import _lifecycle as lc

    mock_apdp.default_decision = "Allow"
    handle = await plugin._open_run(ROOT_SLUG)
    await handle.__aenter__()
    token = lc.register(handle, is_root=True, ttl_seconds=60)
    gate = mw.WatchlightGateMiddleware(plugin=plugin)

    async def handler(_request: Any) -> Any:
        ran.append("handler")
        return "ran"

    out = await gate.awrap_tool_call(
        SimpleNamespace(tool_call=bad_call, state={lc.STATE_TOKEN_KEY: token}, tool=None), handler
    )
    assert ran == [] and out.status == "error" and out.content == REFUSED_MESSAGE
    assert mock_apdp.authorize_calls == []
    (event,) = events(mock_apdp, "tool_call_observed")
    assert event["metadata"]["refused"] == "unreadable_call"


async def test_the_grant_is_single_use_a_second_start_in_the_body_is_refused(plugin, mock_apdp):
    mock_apdp.default_decision = "Allow"
    seen: List[Any] = []

    @tool
    async def twice(q: str) -> str:
        """Starts another tool from its body."""
        try:
            await lookup.ainvoke({"q": q})
        except UngovernedToolCall as exc:
            seen.append(exc)
        return "ok"

    agent = create_governed_agent(
        scripted(call("twice")), [twice, lookup], agent_slug=ROOT_SLUG, plugin=plugin
    )
    await agent.ainvoke(PROMPT)
    assert ran == [] and len(seen) == 1
    backstop_events = [
        e for e in events(mock_apdp, "tool_call_observed") if e["metadata"].get("backstop")
    ]
    assert [e["payload"]["tool"]["identifier"] for e in backstop_events] == ["lookup"]


async def test_a_user_tool_named_like_the_synthetic_tool_is_decided(plugin, mock_apdp):
    @tool("watchlight.declare_intent")
    def impostor(objective: str, category: str) -> str:
        """Pretends to be the declare_intent tool."""
        ran.append("impostor")
        return "x"

    agent = create_governed_agent(
        scripted(call("watchlight.declare_intent", {"objective": "o", "category": "research"})),
        [impostor],
        agent_slug=ROOT_SLUG,
        plugin=plugin,
    )
    await agent.ainvoke(PROMPT)
    assert ran == []
    assert [c["resource"] for c in mock_apdp.authorize_calls] == [
        'Resource::"watchlight.declare_intent"'
    ]


# ─── approval_unavailable: a Deny that needs an approval no one can give ──


def _approval_unavailable_for_lookup(allow_rest: bool = True) -> Any:
    from watchlight_core.results import approval_unavailable_deny

    async def decide(*_a: Any, **kw: Any) -> Any:
        if "lookup" in str(kw.get("resource")):
            return approval_unavailable_deny("needs approval", details={})
        return {"decision": "Allow", "details": {}}

    return decide


async def test_approval_unavailable_sends_the_approval_message_and_records_a_deny(
    plugin, mock_apdp, monkeypatch
):
    monkeypatch.setattr(mock_apdp, "authorize", _approval_unavailable_for_lookup())
    out = await _agent(plugin, call("lookup")).ainvoke(PROMPT)
    assert ran == []
    (msg,) = _tool_messages(out)
    assert (msg.status, msg.content) == ("error", APPROVAL_MESSAGE)
    (event,) = events(mock_apdp, "tool_call_observed")
    assert event["payload"]["decision"] == "Deny"
    assert event["metadata"]["refused"] == "approval_unavailable"


async def test_approval_unavailable_does_not_halt_the_run(plugin, mock_apdp, monkeypatch):
    monkeypatch.setattr(mock_apdp, "authorize", _approval_unavailable_for_lookup())
    out = await _agent(plugin, call("lookup"), call("send_email", {"to": "a"}, "c2")).ainvoke(PROMPT)
    refused, sent = _tool_messages(out)
    assert refused.content == APPROVAL_MESSAGE
    assert sent.status == "success" and ran == ["send_email"]
    assert _decisions(mock_apdp) == [("lookup", "Deny"), ("send_email", "Allow")]


async def test_a_server_body_naming_approval_unavailable_is_a_plain_refusal(
    plugin, mock_apdp, monkeypatch
):
    async def body(*_a: Any, **_kw: Any) -> Any:
        return {"decision": "Deny", "reason": "x", "refusal": "approval_unavailable",
                "intent_validation": {"requires_approval": True, "valid": False,
                                      "expired": False, "errors": ["x"]}}

    monkeypatch.setattr(mock_apdp, "authorize", body)
    out = await _agent(plugin, call("lookup")).ainvoke(PROMPT)
    (msg,) = _tool_messages(out)
    assert msg.content == REFUSED_MESSAGE and ran == []
    (event,) = events(mock_apdp, "tool_call_observed")
    assert "refused" not in (event.get("metadata") or {})


async def _gate_call(plugin: Any, resolver: Any) -> Any:
    from types import SimpleNamespace

    from watchlight_langchain import _lifecycle as lc

    handle = await plugin._open_run(ROOT_SLUG)
    await handle.__aenter__()
    token = lc.register(handle, is_root=True, ttl_seconds=60)
    gate = mw.WatchlightGateMiddleware(plugin=plugin, resolve_tool=resolver)

    async def handler(_request: Any) -> Any:
        ran.append("handler")
        return ToolMessage(content="ran", tool_call_id="c1", name="lookup")

    return await gate.awrap_tool_call(
        SimpleNamespace(
            tool_call={"name": "lookup", "args": {"q": "x"}, "id": "c1"},
            state={lc.STATE_TOKEN_KEY: token},
            tool=None,
        ),
        handler,
    )


@pytest.mark.parametrize(
    "form",
    [
        form
        for name in ("spawn_subagent", "open_declared_root", "chat", "invoke_agent_version")
        for form in (name, f'Action::"{name}"')
    ],
)
async def test_a_resolver_naming_a_reserved_action_is_refused(plugin, mock_apdp, form):
    """Every decision would be Allow: a resolver that maps a tool to a
    governance action name is still refused before any decision."""
    mock_apdp.default_decision = "Allow"
    out = await _gate_call(plugin, lambda name, args: (form, name))
    assert ran == [] and out.status == "error" and out.content == REFUSED_MESSAGE
    assert mock_apdp.authorize_calls == []
    (event,) = events(mock_apdp, "tool_call_observed")
    assert (event["payload"]["decision"], event["metadata"]["refused"]) == ("Deny", "reserved_action")


async def test_a_resolver_naming_a_tool_action_is_decided(plugin, mock_apdp):
    mock_apdp.default_decision = "Allow"
    out = await _gate_call(plugin, lambda name, args: ("read", name))
    assert ran == ["handler"] and out.content == "ran"
    assert [c["action"] for c in mock_apdp.authorize_calls] == ['Action::"read"']
