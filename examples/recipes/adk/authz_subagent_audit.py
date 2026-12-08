"""Deterministic authorization, sub-agent limits and a value-free audit trail
for a Google ADK agent.

    pip install watchlight-adk "watchlight-engine>=0.2.5,<0.3"
    python examples/recipes/adk/authz_subagent_audit.py

What it shows, with the Developer Edition engine running in this process (no
server, no network, no API key):

1. Cedar policies that permit model turns and three tools for two named
   agents. Nothing else is permitted, so every other call is denied (deny by
   default).
2. A real ADK ``InMemoryRunner`` run with the plugin registered. The plugin
   decides every model turn and tool call before it runs: an allowed tool
   runs, a denied tool's body never runs and the model gets a refusal as the
   tool's result.
3. A sub-agent reached through ``transfer_to_agent``: a governed spawn with
   its own identity, denied a tool the policy grants only to its parent.
4. The audit trail: value-free lineage records, with no tool argument values.

The model is a scripted ``BaseLlm`` that returns scripted tool calls, so the
recipe gives the same result on every run. In your application, use a Gemini
model; the plugin decides its turns and tool calls the same way.
"""

from __future__ import annotations

# [start:imports]
import asyncio
import json
import tempfile
from pathlib import Path
from typing import AsyncGenerator, List

from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.adk.runners import InMemoryRunner
from pydantic import PrivateAttr
from watchlight_adk import WatchlightPlugin
from watchlight_core import InProcessClient
# [end:imports]

# [start:policy]
# A tool call is Action::"<verb>" on Tool::"<tool name>"; the verb comes from
# the tool name (search_* -> search, delete_* -> delete, no match -> execute).
# A model turn is Action::"chat" on Model::"gemini-chat", and a hand-over to a
# sub-agent is the tool transfer_to_agent. The agent is
# Agent::"<uuid>"; principal.name is its configured slug. Only these permits
# exist, so every other call, and every other agent, is denied.
POLICIES = [
    {
        "name": "model-turns",
        "code": (
            'permit(principal is Agent, action == Action::"chat", resource == Model::"gemini-chat") '
            'when { ["agent-research-agent", "agent-summarizer"].contains(principal.name) };'
        ),
    },
    {
        "name": "search-docs",
        "code": (
            'permit(principal is Agent, action == Action::"search", resource == Tool::"search_docs") '
            'when { ["agent-research-agent", "agent-summarizer"].contains(principal.name) };'
        ),
    },
    {
        "name": "transfer",
        "code": (
            'permit(principal is Agent, action == Action::"execute", resource == Tool::"transfer_to_agent") '
            'when { principal.name == "agent-research-agent" };'
        ),
    },
    {
        "name": "send-report",
        "code": (
            'permit(principal is Agent, action == Action::"execute", resource == Tool::"send_report") '
            'when { principal.name == "agent-research-agent" };'
        ),
    },
]
# [end:policy]

#: The tool bodies that actually ran, to prove a denied body never runs.
RAN: List[str] = []


def search_docs(query: str) -> dict:
    """Search the internal documentation."""
    RAN.append("search_docs")
    return {"result": "3 matching documents"}


def send_report(recipient: str) -> dict:
    """Send the research report."""
    RAN.append("send_report")
    return {"result": "report sent"}


def delete_records(table: str) -> dict:
    """Delete every record in a table."""
    RAN.append("delete_records")
    return {"result": "deleted"}


def call(name: str, **args) -> LlmResponse:
    return LlmResponse.model_validate(
        {"content": {"role": "model", "parts": [{"function_call": {"name": name, "args": args}}]}}
    )


def say(text: str) -> LlmResponse:
    return LlmResponse.model_validate({"content": {"role": "model", "parts": [{"text": text}]}})


class ScriptedLlm(BaseLlm):
    """A model that returns scripted turns, one per call. Not for production."""

    _turns: List[LlmResponse] = PrivateAttr(default_factory=list)

    def script(self, *turns: LlmResponse) -> "ScriptedLlm":
        self._turns = list(turns)
        return self

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        yield self._turns.pop(0) if self._turns else say("done")


def build_agents() -> LlmAgent:
    """The root agent searches, is refused delete_records, then hands over to
    the summarizer, which searches and is refused send_report."""
    # [start:subagent]
    # The summarizer runs as a governed child with its own identity
    # (agent-summarizer, mapped in the plugin). It declares send_report, but
    # the policy permits send_report only for the root agent, so its call is
    # denied and the body never runs.
    summarizer = LlmAgent(
        name="summarizer",
        description="Summarise the revenue documents.",
        model=ScriptedLlm(model="scripted").script(
            call("search_docs", query="revenue summary"),
            call("send_report", recipient="finance"),
            say("summary ready"),
        ),
        tools=[search_docs, send_report],
    )
    # [end:subagent]
    return LlmAgent(
        name="research_agent",
        model=ScriptedLlm(model="scripted").script(
            call("search_docs", query="quarterly revenue"),
            call("delete_records", table="customers"),
            call("transfer_to_agent", agent_name="summarizer"),
        ),
        tools=[search_docs, send_report, delete_records],
        sub_agents=[summarizer],
    )


async def main() -> None:
    audit_path = Path(tempfile.mkdtemp()) / "audit.jsonl"

    # [start:plugin]
    plugin = WatchlightPlugin(
        agent_slug="agent-research-agent",  # the root agent's slug
        root_agent_name="research_agent",  # the ADK agent.name it belongs to
        subagent_slugs={"summarizer": "agent-summarizer"},  # every other agent
    )
    # The Developer Edition engine, in this process. Without a policy that
    # permits a call, the call is denied.
    plugin.apdp = InProcessClient(POLICIES, audit_path=str(audit_path))
    # [end:plugin]

    # [start:run]
    runner = InMemoryRunner(agent=build_agents(), app_name="research", plugins=[plugin])  # Watchlight first
    events = await runner.run_debug("Find and summarise the revenue docs", quiet=True)

    # A denied tool's result is the plugin's refusal, which the model reads.
    for event in events:
        for part in (event.content.parts if event.content else None) or []:
            if part.function_response is not None:
                result = str((part.function_response.response or {}).get("result"))
                refused = result.startswith("ACTION BLOCKED")
                print("DENY " if refused else "ALLOW", event.author, part.function_response.name)

    # Allowed: search_docs ran for both agents. Denied: delete_records (no
    # policy) and the summarizer's send_report (permitted only for the root
    # agent). Their bodies never ran.
    assert RAN == ["search_docs", "search_docs"], RAN
    assert "delete_records" not in RAN, "delete_records must be denied"
    assert "send_report" not in RAN, "send_report must be denied for the summarizer"
    # [end:run]

    # [start:audit]
    # The audit trail: one JSON object per line, for the run, the sub-agent,
    # each model request and each tool call with its decision. Records carry
    # event types, ids, tool names, decisions and counts, never argument values
    # or prompt text.
    records = [json.loads(line) for line in audit_path.read_text().splitlines() if line.strip()]
    for record in records:
        payload = record.get("payload") or {}
        print(
            "AUDIT",
            record.get("event_type") or record.get("event"),
            (payload.get("tool") or {}).get("identifier") or "-",
            payload.get("decision") or record.get("decision") or "-",
        )
    assert "quarterly revenue" not in audit_path.read_text(), "no argument value is recorded"
    denied = {
        (r.get("payload") or {}).get("tool", {}).get("identifier")
        for r in records
        if (r.get("payload") or {}).get("decision") == "Deny"
    }
    assert {"delete_records", "send_report"} <= denied, "both denied calls are recorded as Deny"
    # [end:audit]


if __name__ == "__main__":
    asyncio.run(main())
