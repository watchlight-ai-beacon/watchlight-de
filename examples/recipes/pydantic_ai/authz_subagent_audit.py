"""Deterministic authorization, a fail-closed nested agent and a value-free
audit trail for a Pydantic AI agent.

    pip install watchlight-pydantic-ai "watchlight-engine>=0.2.5,<0.3"
    python examples/recipes/pydantic_ai/authz_subagent_audit.py

What it shows, with the Developer Edition engine running in this process (no
server, no network, no API key):

1. A Cedar policy that permits named tools for named agents. Nothing else is
   permitted, so every other tool call is denied (deny by default).
2. Tools wrapped with ``@guarded_tool()``: each call is decided before it
   runs. An allowed tool runs; a denied tool raises ``PermissionError`` and
   its body never runs.
3. An agent called from inside another agent's tool: the plugin spawns it as
   a governed sub-agent with no tools granted, so its tool calls are denied
   even where the policy would permit them for its name.
4. The audit trail: run events and decisions, with no tool argument values.

The model is Pydantic AI's deterministic ``FunctionModel``, scripted to ask
for one tool call, so the recipe gives the same result on every run. In your
application, use a supported model class (``OpenAIChatModel``,
``OpenAIResponsesModel``, ``AnthropicModel`` or ``GoogleModel``); the gate is
the same.
"""

from __future__ import annotations

# [start:imports]
import json
import tempfile
from pathlib import Path
from typing import List

from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from watchlight_core import InProcessClient
from watchlight_pydantic_ai import WatchlightPydanticAIPlugin, guarded_tool
# [end:imports]

# [start:policy]
# @guarded_tool() asks for Action::"execute" on Resource::"<function name>".
# The principal is Agent::"<uuid>"; principal.name is the name you gave the
# Agent. Only these permits exist, so every other tool, and every other
# agent, is denied.
POLICIES = [
    {
        "name": "research-search",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"search_docs") '
            'when { ["research-agent", "summarizer"].contains(principal.name) };'
        ),
    },
    {
        "name": "research-summarize",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"summarize") '
            'when { principal.name == "research-agent" };'
        ),
    },
]
# [end:policy]

#: The tool bodies that actually ran, to prove a denied body never runs.
RAN: List[str] = []


def scripted(tool_name: str, args: dict) -> FunctionModel:
    """A model that asks for one tool call, then answers with its result."""

    def respond(messages, info) -> ModelResponse:
        returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
        if returns:
            return ModelResponse(parts=[TextPart(str(returns[-1].content))])
        return ModelResponse(parts=[ToolCallPart(tool_name, args, tool_call_id="call-1")])

    return FunctionModel(respond)


# [start:tools]
@guarded_tool()
async def search_docs(query: str) -> str:
    """Search the internal documentation."""
    RAN.append("search_docs")
    return "3 matching documents"


@guarded_tool()
async def delete_records(table: str) -> str:
    """Delete every record in a table."""
    RAN.append("delete_records")
    return "deleted"


@guarded_tool()
async def summarize(topic: str) -> str:
    """Ask the summarizer agent for a summary."""
    RAN.append("summarize")
    summarizer = Agent(scripted("search_docs", {"query": topic}), name="summarizer", tools=[search_docs])
    return (await summarizer.run("Summarise the matching documents")).output


def research_agent(tool_name: str, args: dict) -> Agent:
    return Agent(scripted(tool_name, args), name="research-agent", tools=[search_docs, delete_records, summarize])
# [end:tools]


def main() -> None:
    audit_path = Path(tempfile.mkdtemp()) / "audit.jsonl"

    # [start:plugin]
    plugin = WatchlightPydanticAIPlugin(
        # The Developer Edition engine, in this process. Without a policy that
        # permits a call, the call is denied.
        governance=InProcessClient(POLICIES, audit_path=str(audit_path)),
        # Only for this recipe: the scripted FunctionModel is not a supported
        # provider class, so it is listed as plain chat.
        allowed_model_classes=["pydantic_ai.models.function:FunctionModel"],
    )
    # [end:plugin]

    # [start:run]
    # Allowed: the policy permits search_docs for research-agent.
    result = research_agent("search_docs", {"query": "quarterly revenue"}).run_sync("Find the docs")
    print("ALLOW search_docs ->", result.output)

    # Denied: no policy permits delete_records. PermissionError is raised and
    # the tool body never runs.
    try:
        research_agent("delete_records", {"table": "customers"}).run_sync("Clean up")
        raise SystemExit("delete_records must be denied")
    except PermissionError as denied:
        print("DENY  delete_records ->", denied)
    assert "delete_records" not in RAN, "a denied tool body must never run"
    # [end:run]

    # [start:subagent]
    # summarize runs (the policy permits it) and calls the summarizer agent,
    # which the plugin spawns as a sub-agent of research-agent. The spawn
    # grants it no tools, so its search_docs call is denied although the
    # policy permits search_docs for its name.
    try:
        research_agent("summarize", {"topic": "revenue"}).run_sync("Summarise")
        raise SystemExit("the sub-agent's search_docs must be denied")
    except PermissionError as denied:
        print("DENY  summarizer search_docs ->", denied)
    assert RAN == ["search_docs", "summarize"], "the sub-agent's denied tool must never run"
    # [end:subagent]

    # [start:audit]
    # The audit trail: one JSON object per line, for each run, the sub-agent
    # spawn and its out-of-scope call. Records carry event types, ids, tool
    # names, decisions and counts, never tool argument values. A sub-agent's
    # start record carries an intent objective taken from its prompt, so keep
    # secrets out of prompts.
    records = [json.loads(line) for line in audit_path.read_text().splitlines() if line.strip()]
    for record in records:
        payload = record.get("payload") or {}
        print(
            "AUDIT",
            record.get("event_type") or record.get("event"),
            record.get("resource") or "-",
            record.get("decision") or payload.get("error") or payload.get("outcome") or "-",
        )
    assert "quarterly revenue" not in audit_path.read_text(), "no argument value is recorded"
    # [end:audit]

    # The denials are in the trail: the root run that failed on the denied
    # tool, and the sub-agent's out-of-scope call as a Deny.
    assert any("PermissionError" in str((r.get("payload") or {}).get("error")) for r in records), "denied run recorded"
    assert any(r.get("event") == "scope_violation_observed" and r.get("decision") == "Deny" for r in records)


if __name__ == "__main__":
    main()
