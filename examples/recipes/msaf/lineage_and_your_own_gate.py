"""Value-free lineage for a Microsoft Agent Framework agent, plus the
fail-closed tool gate you add yourself.

    pip install watchlight-msaf "agent-framework-core>=1.19,<1.20" "watchlight-engine>=0.2.5,<0.3"
    python examples/recipes/msaf/lineage_and_your_own_gate.py

watchlight-msaf does not enforce anything. It translates lifecycle captures
into value-free Watchlight lineage events; it never blocks, changes or denies
a tool call. To block a tool, your code must ask a governance backend before
the tool runs and refuse it unless the answer is Allow. This recipe does both,
with the Developer Edition engine running in this process (no server, no
network, no API key):

1. A Cedar policy that permits one tool for one named agent. Nothing else is
   permitted (deny by default).
2. Your own Agent Framework ``FunctionMiddleware`` that asks the engine before
   every tool call. An allowed tool runs; a denied tool raises a
   ``MiddlewareFailure`` subclass, which aborts the run, and its body never
   runs. Without this middleware, nothing is blocked.
3. The middleware also collects captures, which ``translate_msaf_events``
   turns into lineage events, written to the audit file with no argument values.

The chat client is a scripted stand-in that asks for one tool call, so the
recipe gives the same result on every run. In your application, use your
real Agent Framework chat client; the middleware is the same.
"""

from __future__ import annotations

# [start:imports]
import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any, Dict, List

from agent_framework import (
    Agent, BaseChatClient, ChatMiddlewareLayer, ChatResponse, Content, FunctionInvocationContext,
    FunctionInvocationLayer, FunctionMiddleware, Message, MiddlewareFailure, tool,
)
from watchlight_core import InProcessClient
from watchlight_msaf import translate_msaf_events
# [end:imports]

# [start:policy]
# Your gate asks for Action::"execute" on Resource::"<tool name>". The agent is
# Agent::"<uuid>"; principal.name is the slug it was resolved with. Only this
# permit exists, so every other tool, and every other agent, is denied.
POLICIES = [
    {
        "name": "research-search",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"search_docs") '
            'when { principal.name == "research-agent" };'
        ),
    },
]
# [end:policy]

#: The tool bodies that actually ran, to prove a denied body never runs.
RAN: List[str] = []


@tool
def search_docs(query: str) -> str:
    """Search the internal documentation."""
    RAN.append("search_docs")
    return "3 matching documents"


@tool
def delete_records(table: str) -> str:
    """Delete every record in a table."""
    RAN.append("delete_records")
    return "deleted"


class ScriptedChatClient(FunctionInvocationLayer, ChatMiddlewareLayer, BaseChatClient):
    """Asks for one tool call, then answers with text. Offline stand-in only."""

    def __init__(self, tool_name: str, args: Dict[str, Any]) -> None:
        super().__init__()
        self._call, self._turn = (tool_name, args), 0

    async def _answer(self) -> ChatResponse:
        self._turn += 1
        if self._turn == 1:
            call = Content.from_function_call(call_id="call-1", name=self._call[0], arguments=self._call[1])
            return ChatResponse(messages=[Message(role="assistant", contents=[call])])
        return ChatResponse(messages=[Message(role="assistant", contents=["done"])])

    def _inner_get_response(self, *, messages, stream, options, **kwargs):
        return self._answer()


# [start:gate]
class ToolDenied(MiddlewareFailure):
    """The policy did not allow the tool. MiddlewareFailure aborts the run."""


class WatchlightGate(FunctionMiddleware):
    """Your code, not the plugin: decide each tool call before it runs."""

    def __init__(self, client: InProcessClient, agent: Dict[str, Any], session: Any) -> None:
        self.client, self.agent, self.session = client, agent, session
        self.captures: List[Dict[str, Any]] = []

    async def process(self, context: FunctionInvocationContext, call_next) -> None:
        name, args = context.function.name, dict(context.arguments or {})
        self.captures.append({"hook": "tool_invocation_start", "tool_name": name, "tool_args": args})
        try:
            decision = await self.client.authorize(
                principal=f'Agent::"{self.agent["id"]}"', action="execute", resource=name,
                session_id=self.session.session_id, run=self.session.run,
            )
        except Exception as exc:  # no decision is a refusal: fail closed
            raise ToolDenied(f"{name}: no decision ({type(exc).__name__})") from exc
        if decision.get("decision") != "Allow":
            raise ToolDenied(f"{name}: denied by policy")
        await call_next()
        self.captures.append({"hook": "tool_invocation_complete", "tool_name": name,
                              "tool_args": args, "decision": "Allow"})
# [end:gate]


async def main() -> None:
    audit_path = Path(tempfile.mkdtemp()) / "audit.jsonl"

    # [start:plugin]
    # The Developer Edition engine, in this process. Without a permit, Deny.
    client = InProcessClient(POLICIES, audit_path=str(audit_path))
    agent = await client.resolve_agent("research-agent")
    session = await client.create_session(agent_id=agent["id"])
    if session is None:
        raise RuntimeError("the backend did not open a session")
    gate = WatchlightGate(client, agent, session)
    # [end:plugin]

    # [start:run]
    def build_agent(tool_name: str, args: Dict[str, Any]) -> Agent:
        return Agent(client=ScriptedChatClient(tool_name, args),
                     tools=[search_docs, delete_records], middleware=[gate])

    gate.captures.append({"hook": "workflow_run_start", "intent_objective": "Find the revenue docs",
                          "intent_provenance": "declared"})
    result = await build_agent("search_docs", {"query": "quarterly revenue"}).run("Find the revenue docs")
    print("ALLOW search_docs ->", result.text)

    try:
        await build_agent("delete_records", {"table": "customers"}).run("Clean up the customers table")
        raise SystemExit("delete_records must be denied")
    except ToolDenied as denied:
        print("DENY  delete_records ->", denied)
        gate.captures.append({"hook": "workflow_run_error", "error_type": "ToolDenied",
                              "policy_denied": True})
    assert "delete_records" not in RAN, "a denied tool body must never run"
    # [end:run]

    # [start:audit]
    # Translate the captures into value-free lineage and write it to the audit
    # file. Events carry tool names, argument names and types, decisions and
    # counts, never argument values.
    events = translate_msaf_events(captures=gate.captures, execution_id=session.execution_id,
                                   agent_id=agent["id"], session_id=session.session_id)
    await client.publish_events(session.run, events)
    await client.complete_session(session.run)

    records = [json.loads(line) for line in audit_path.read_text().splitlines() if line.strip()]
    for record in records:
        payload = record.get("payload") or {}
        print(
            "AUDIT", record.get("event_type"),
            (payload.get("tool") or {}).get("identifier") or ",".join(payload.get("intended_tools") or []) or "-",
            payload.get("decision") or ("policy_denied" if payload.get("policy_denied") else "-"),
        )
    assert "quarterly revenue" not in audit_path.read_text(), "no argument value is recorded"
    # [end:audit]

    assert any(r["event_type"] == "execution_failed" and r["payload"]["policy_denied"] for r in records), \
        "the denial is in the lineage"
    assert RAN == ["search_docs"], RAN


if __name__ == "__main__":
    asyncio.run(main())
