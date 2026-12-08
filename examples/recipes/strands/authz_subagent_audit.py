"""Deterministic tool authorization, sub-agent limits and a value-free audit
trail for a Strands agent.

    pip install watchlight-strands "watchlight-engine>=0.2.5,<0.3"
    python examples/recipes/strands/authz_subagent_audit.py

What it shows, with the Developer Edition engine running in this process (no
server, no network, no API key):

1. Cedar policies that permit three tools for one named agent. Nothing else
   is permitted, so every other tool call is denied (deny by default).
2. A real Strands ``Agent`` run with the plugin installed on the root. The
   plugin decides every tool call before it runs: an allowed tool runs, a
   denied tool is cancelled and its body never runs.
3. An agent used as a tool runs as a governed sub-agent with a narrower
   scope: it is denied a tool the policy permits its parent.
4. The audit trail: value-free lineage records, with no tool argument values.

The model is a scripted Strands ``Model`` that streams scripted tool calls, so
the recipe gives the same result on every run. In your application, use any
Strands model class (``BedrockModel``, ``AnthropicModel``, ``OpenAIModel``,
``GeminiModel``...); the gate is the same.
"""

from __future__ import annotations

# [start:imports]
import json
import tempfile
from pathlib import Path
from typing import Any, List

from strands import Agent, tool
from strands.models import Model
from watchlight_core import InProcessClient
from watchlight_strands import WatchlightStrandsPlugin
# [end:imports]

# [start:policy]
# The plugin asks for Action::"execute" on Resource::"<tool name>"; an agent
# used as a tool is authorized under its name. The agent is Agent::"<uuid>";
# principal.name is its registered slug. A sub-agent with no agent_map entry
# runs under its parent's agent, inside the narrower scope it was granted.
# Only these permits exist, so every other tool, and every other agent, is
# denied.
POLICIES = [
    {
        "name": "search-docs",
        "code": (
            'permit(principal is Agent, action == Action::"execute", resource == Resource::"search_docs") '
            'when { principal.name == "agent-research-agent" };'
        ),
    },
    {
        "name": "send-report",
        "code": (
            'permit(principal is Agent, action == Action::"execute", resource == Resource::"send_report") '
            'when { principal.name == "agent-research-agent" };'
        ),
    },
    {
        "name": "delegate-to-summarizer",
        "code": (
            'permit(principal is Agent, action == Action::"execute", resource == Resource::"summarizer") '
            'when { principal.name == "agent-research-agent" };'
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
def send_report(recipient: str) -> str:
    """Send the research report."""
    RAN.append("send_report")
    return "report sent"


@tool
def delete_records(table: str) -> str:
    """Delete every record in a table."""
    RAN.append("delete_records")
    return "deleted"


class ScriptedModel(Model):
    """A Strands model that streams scripted turns, one per call. Not for production."""

    def __init__(self, *turns: List[tuple]):
        self.turns = list(turns)

    def update_config(self, **model_config: Any) -> None:
        return None

    def get_config(self) -> Any:
        return {}

    async def structured_output(self, output_model, prompt, system_prompt=None, **kwargs):  # type: ignore[override]
        raise NotImplementedError
        yield

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):  # type: ignore[override]
        calls = self.turns.pop(0) if self.turns else []
        yield {"messageStart": {"role": "assistant"}}
        for n, (name, args) in enumerate(calls):
            yield {"contentBlockStart": {"start": {"toolUse": {"toolUseId": f"{name}-{n}", "name": name}}}}
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(args)}}}}
            yield {"contentBlockStop": {}}
        if not calls:
            yield {"contentBlockDelta": {"delta": {"text": "done"}}}
            yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "tool_use" if calls else "end_turn"}}


def report(agent: Agent) -> None:
    """Print ALLOW / DENY for each tool result in the agent's conversation."""
    for message in agent.messages:
        for block in message.get("content", []):
            result = block.get("toolResult") if isinstance(block, dict) else None
            if result:
                verdict = "ALLOW" if result.get("status") == "success" else "DENY "
                print(verdict, agent.name, result["toolUseId"].rsplit("-", 1)[0])


def main() -> None:
    audit_path = Path(tempfile.mkdtemp()) / "audit.jsonl"

    # [start:subagent]
    # An agent used as a tool runs as a governed sub-agent. Its scope is a
    # strict subset of its parent's: here only search_docs, although the
    # policy permits send_report for the parent.
    summarizer = Agent(
        name="summarizer",
        description="Summarise the revenue documents.",
        model=ScriptedModel(
            [("search_docs", {"query": "revenue summary"})],
            [("send_report", {"recipient": "finance"})],
        ),
        tools=[search_docs, send_report],
        callback_handler=None,
    )
    # [end:subagent]

    # [start:plugin]
    plugin = WatchlightStrandsPlugin(
        agent_slug="agent-research-agent",  # the root's registered slug
        # The Developer Edition engine, in this process. Without a policy that
        # permits a call, the call is denied.
        governance=InProcessClient(POLICIES, audit_path=str(audit_path)),
        subagent_scopes={"summarizer": {"allowed_tools": ["search_docs"]}},
    )
    research_agent = Agent(
        name="research_agent",
        model=ScriptedModel(
            [("search_docs", {"query": "quarterly revenue"})],
            [("delete_records", {"table": "customers"})],
            [("summarizer", {"input": "Summarise the revenue docs"})],
        ),
        tools=[search_docs, delete_records, summarizer.as_tool()],
        plugins=[plugin],  # on the root only; it governs the sub-agent too
        callback_handler=None,
    )
    # [end:plugin]

    # [start:run]
    research_agent("Find and summarise the revenue docs")
    report(research_agent)
    report(summarizer)

    # Allowed: search_docs ran for both agents. Denied: delete_records (no
    # policy) and the summarizer's send_report (outside its scope). Their
    # bodies never ran.
    assert RAN == ["search_docs", "search_docs"], RAN
    assert "delete_records" not in RAN, "delete_records must be denied"
    assert "send_report" not in RAN, "send_report must be denied for the summarizer"
    # [end:run]

    # [start:audit]
    # The audit trail: one JSON object per line, for the run, the sub-agent
    # and each tool call with its decision. Records carry event types, ids,
    # tool names, decisions and counts, never argument values or prompt text.
    records = [json.loads(line) for line in audit_path.read_text().splitlines() if line.strip()]
    for record in records:
        payload = record.get("payload") or {}
        print(
            "AUDIT",
            record.get("event_type") or record.get("event"),
            (payload.get("tool") or {}).get("identifier") or record.get("resource") or "-",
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
    main()
