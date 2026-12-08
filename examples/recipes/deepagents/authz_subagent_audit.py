"""Deterministic authorization, a scoped task sub-agent and a value-free
audit trail for a DeepAgents agent.

    pip install watchlight-deepagents "watchlight-engine>=0.2.5,<0.3"
    python examples/recipes/deepagents/authz_subagent_audit.py

What it shows, with the Developer Edition engine running in this process (no
server, no network, no API key):

1. A Cedar policy that permits named tools for named agents. Nothing else is
   permitted, so every other tool call is denied (deny by default).
2. ``create_governed_deep_agent`` in place of ``create_deep_agent``: every
   tool call is decided before it runs. An allowed tool runs; a denied tool
   never runs and the model gets ``Denied by Watchlight policy.`` in place of
   its result (a refusal is a tool message, not an exception).
3. A ``task`` sub-agent whose spawn grants one tool: its call to a second
   tool is refused, even where the policy would permit it.
4. The audit trail: value-free records, with no tool argument values.

The model is a scripted subclass of LangChain's deterministic
``GenericFakeChatModel``: it replays scripted tool calls and binds no tools, so
the recipe gives the same result on every run. In your application, use a
supported chat model class (``ChatAnthropic``, ``ChatOpenAI``,
``AzureChatOpenAI``, ``ChatXAI`` or ``ChatGoogleGenerativeAI``); the gate is
the same.
"""

from __future__ import annotations

# [start:imports]
import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any, List

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from watchlight_core import InProcessClient
from watchlight_deepagents import WatchlightDeepAgentsPlugin, create_governed_deep_agent
# [end:imports]

# [start:policy]
# The action comes from the tool name: search_*/read_*/get_*/list_*/find_*
# are "read", write_*/edit_*/create_*/update_*/delete_*/put_* are "write",
# anything else is "execute". The resource is
# Resource::"deepagents://tool/<tool name>". principal.name is the agent's
# slug (a task sub-agent's is its name). Only these permits exist, so every
# other call, and every other agent, is denied: delete_records ("write") has
# no permit.
POLICIES = [
    {
        "name": "search",
        "code": (
            'permit(principal is Agent, action == Action::"read", '
            'resource == Resource::"deepagents://tool/search_docs") '
            'when { ["research-agent", "summarizer"].contains(principal.name) };'
        ),
    },
    {
        "name": "report",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"deepagents://tool/send_report") '
            'when { ["research-agent", "summarizer"].contains(principal.name) };'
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


class ScriptedChatModel(GenericFakeChatModel):
    """Replays scripted turns. It binds no tools, so it is plain chat."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ScriptedChatModel":
        return self


def scripted(*calls: tuple, final: str) -> ScriptedChatModel:
    """One turn per (tool name, args) call, then a final answer."""
    turns = [AIMessage(content="", tool_calls=[{"name": n, "args": a, "id": f"call-{i}"}]) for i, (n, a) in enumerate(calls)]
    return ScriptedChatModel(messages=iter(turns + [AIMessage(content=final)]))


async def main() -> None:
    audit_path = Path(tempfile.mkdtemp()) / "audit.jsonl"

    # [start:plugin]
    plugin = WatchlightDeepAgentsPlugin(
        # The Developer Edition engine, in this process. Without a policy that
        # permits a call, the call is denied.
        governance=InProcessClient(POLICIES, audit_path=str(audit_path)),
        # Only for this recipe: the scripted model is not a supported provider
        # class, so it is listed as plain chat. It binds no tools.
        allowed_model_classes=[f"{__name__}:ScriptedChatModel"],
    )
    # [end:plugin]

    # [start:subagent]
    # The summarizer sub-agent has two tools, but its spawn grants only
    # search_docs. Its send_report call is refused although the policy
    # permits it for summarizer.
    summarizer = {
        "name": "summarizer",
        "description": "Summarise the matching documents.",
        "system_prompt": "Summarise the documents you find.",
        "tools": [search_docs, send_report],
        "model": scripted(("search_docs", {"query": "revenue"}), ("send_report", {"recipient": "finance"}), final="summary"),
    }
    scopes = {"summarizer": {"allowed_tools": ["deepagents://tool/search_docs"], "max_depth": 0}}
    # [end:subagent]

    # [start:run]
    agent = create_governed_deep_agent(
        model=scripted(
            ("search_docs", {"query": "quarterly revenue"}),  # allowed
            ("delete_records", {"table": "customers"}),  # no permit: denied
            ("task", {"description": "Summarise the revenue docs", "subagent_type": "summarizer"}),
            final="done",
        ),
        tools=[search_docs, delete_records],
        subagents=[summarizer],
        subagent_scopes=scopes,
        agent_slug="research-agent",
        plugin=plugin,
    )
    result = await agent.ainvoke({"messages": [{"role": "user", "content": "Research the revenue docs"}]})
    replies = {m.name: m for m in result["messages"] if m.type == "tool"}

    print("ALLOW search_docs ->", replies["search_docs"].content)
    print("DENY  delete_records ->", replies["delete_records"].content)
    assert replies["delete_records"].status == "error", "delete_records must be denied"
    assert "delete_records" not in RAN, "a denied tool body must never run"
    # [end:run]

    # [start:subagent_run]
    # The sub-agent ran search_docs; its send_report was refused and never
    # ran. The parent gets the sub-agent's last answer.
    print("ALLOW summarizer search_docs; its answer ->", replies["task"].content)
    assert RAN == ["search_docs", "search_docs"], "the sub-agent's denied send_report must never run"
    # [end:subagent_run]

    # [start:audit]
    # The audit trail: one JSON object per line, for the run, the sub-agent,
    # each model call and each tool call. Records carry event types, ids,
    # resources and decisions, never argument values.
    records = [json.loads(line) for line in audit_path.read_text().splitlines() if line.strip()]
    for record in records:
        payload = record.get("payload") or {}
        print(
            "AUDIT",
            record.get("event_type") or record.get("event"),
            (payload.get("action") or {}).get("action") or "",
            (payload.get("tool") or {}).get("endpoint") or record.get("resource") or "-",
            payload.get("decision") or record.get("decision") or "-",
        )
    assert "quarterly revenue" not in audit_path.read_text(), "no argument value is recorded"
    # [end:audit]

    # Both denials are in the trail: the root's delete_records and the
    # sub-agent's out-of-scope send_report.
    denied = [
        (r.get("payload") or {}).get("tool", {}).get("identifier")
        for r in records
        if (r.get("payload") or {}).get("decision") == "Deny"
    ]
    assert denied == ["delete_records", "send_report"], denied
    print("DENY  summarizer send_report -> Deny in the audit trail; its body never ran")


if __name__ == "__main__":
    asyncio.run(main())
