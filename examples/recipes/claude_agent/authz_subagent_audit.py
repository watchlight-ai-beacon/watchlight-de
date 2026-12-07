"""Deterministic tool authorization, sub-agent limits and a value-free audit
trail for a Claude Agent SDK agent.

    pip install "watchlight-claude-agent[claude]" "watchlight-engine>=0.2.5,<0.3"
    python examples/recipes/claude_agent/authz_subagent_audit.py

What it shows, with the Developer Edition engine running in this process (no
server, no network, no API key):

1. A Cedar policy that permits two MCP tools. Nothing else is permitted, so
   every other tool call is denied (deny by default).
2. The plugin's ``PreToolUse`` gate deciding each tool call before it runs:
   an allowed tool runs, a denied tool gets the SDK's ``deny`` answer and its
   body never runs.
3. A sub-agent launched through the ``Task`` tool: the gate performs the
   governed spawn, and the sub-agent may run only the tools the ``Task`` call
   names, even where the policy would permit more.
4. The audit trail: value-free lineage records, with no tool argument values.

A Claude Agent SDK session runs the Claude Code CLI, which needs a model, so
this recipe does not open one. It calls the hook map that
``plugin.governance_hooks(handle)`` returns with the same inputs Claude Code
sends, and runs a tool body only when the gate allowed it, as Claude Code
does. In your application, run the session with
``plugin.governed_query(handle, prompt=..., options=...)``: the SDK calls the
same hooks, and the plugin also adds a permission check and a session watcher.
"""

from __future__ import annotations

# [start:imports]
import asyncio
import json
import tempfile
from pathlib import Path
from typing import List

from claude_agent_sdk import tool
from watchlight_claude_agent import WatchlightClaudeAgentSDKPlugin
from watchlight_claude_agent.hooks import is_deny_output
from watchlight_core import InProcessClient
# [end:imports]

# [start:policy]
# The plugin asks for Action::"execute" on Resource::"<tool name>". Your own
# tools are served through an MCP server, so the name is
# mcp__<server>__<tool>. The agent is Agent::"<uuid>"; principal.name is the
# slug the run was started with (or the sub-agent's type). Only these two
# permits exist, so every other tool, and every other agent, is denied.
POLICIES = [
    {
        "name": "search-docs",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"mcp__docs__search_docs") '
            'when { ["research-agent", "summarizer"].contains(principal.name) };'
        ),
    },
    {
        "name": "send-report",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"mcp__docs__send_report") '
            'when { ["research-agent", "summarizer"].contains(principal.name) };'
        ),
    },
]
# [end:policy]

#: The tool bodies that actually ran, to prove a denied body never runs.
RAN: List[str] = []


@tool("search_docs", "Search the internal documentation", {"query": str})
async def search_docs(args):
    RAN.append("search_docs")
    return {"content": [{"type": "text", "text": "3 matching documents"}]}


@tool("send_report", "Send the research report", {"recipient": str})
async def send_report(args):
    RAN.append("send_report")
    return {"content": [{"type": "text", "text": "report sent"}]}


@tool("delete_records", "Delete every record in a table", {"table": str})
async def delete_records(args):
    RAN.append("delete_records")
    return {"content": [{"type": "text", "text": "deleted"}]}


TOOLS = {f"mcp__docs__{t.name}": t for t in (search_docs, send_report, delete_records)}


async def call(hooks, name, args, tool_use_id, agent_id=None):
    """Do what Claude Code does for one tool call: run the PreToolUse hooks,
    then the tool body only when no hook denied it. True when it ran."""
    data = {"hook_event_name": "PreToolUse", "tool_name": name, "tool_input": args}
    if agent_id:
        data["agent_id"] = agent_id  # set by Claude Code for a sub-agent's call
    outputs = [await cb(data, tool_use_id, None) for m in hooks["PreToolUse"] for cb in m.hooks]
    if any(is_deny_output(o) for o in outputs):
        return False
    if name in TOOLS:
        await TOOLS[name].handler(args)
    return True


async def main() -> None:
    audit_path = Path(tempfile.mkdtemp()) / "audit.jsonl"

    # [start:plugin]
    plugin = WatchlightClaudeAgentSDKPlugin(
        # The Developer Edition engine, in this process. Without a policy that
        # permits a call, the call is denied.
        governance=InProcessClient(POLICIES, audit_path=str(audit_path)),
    )
    # [end:plugin]

    # [start:run]
    async with await plugin.start_run("research-agent") as run:
        # In an application: plugin.governed_query(run, prompt=..., options=...)
        hooks = plugin.governance_hooks(run)

        # Allowed: the policy permits search_docs for research-agent.
        assert await call(hooks, "mcp__docs__search_docs", {"query": "quarterly revenue"}, "toolu_1")
        print("ALLOW mcp__docs__search_docs")

        # Denied: no policy permits delete_records. The gate answers deny and
        # the tool body never runs.
        ran = await call(hooks, "mcp__docs__delete_records", {"table": "customers"}, "toolu_2")
        assert not ran and "delete_records" not in RAN, "delete_records must be denied"
        print("DENY  mcp__docs__delete_records")
        # [end:run]

        # [start:subagent]
        # A Task call launches the sub-agent "summarizer" (a registered agent;
        # in the Developer Edition its slug). The gate performs the governed
        # spawn before the Task tool runs; the child may run only the tools
        # the Task call names, although the policy also permits send_report.
        task = {
            "description": "Summarise the revenue docs",
            "prompt": "Summarise the documents you find.",
            "subagent_type": "summarizer",
            "allowed_tools": ["mcp__docs__search_docs"],
        }
        assert await call(hooks, "Task", task, "toolu_3"), "the governed spawn was refused"
        # Claude Code reports the sub-agent starting; the hook binds its id.
        start = {"hook_event_name": "SubagentStart", "agent_id": "sub-1", "agent_type": "summarizer"}
        for cb in hooks["SubagentStart"][0].hooks:
            await cb(start, None, None)

        assert await call(hooks, "mcp__docs__search_docs", {"query": "revenue summary"}, "toolu_4", "sub-1")
        print("ALLOW summarizer mcp__docs__search_docs")

        # Outside the sub-agent's grant: denied, and the body never runs.
        ran = await call(hooks, "mcp__docs__send_report", {"recipient": "finance"}, "toolu_5", "sub-1")
        assert not ran and "send_report" not in RAN, "send_report must be denied for the sub-agent"
        print("DENY  summarizer mcp__docs__send_report")

        for cb in hooks["SubagentStop"][0].hooks:
            await cb({"hook_event_name": "SubagentStop", "agent_id": "sub-1"}, None, None)
        # [end:subagent]

    # [start:audit]
    # The audit trail: one JSON object per line, for the run, the sub-agent
    # and the sub-agent's out-of-scope call; the completion events count the
    # allowed and denied actions. Records carry event types, ids, tool names,
    # decisions and counts, never argument values or prompt text.
    records = [json.loads(line) for line in audit_path.read_text().splitlines() if line.strip()]
    for record in records:
        payload = record.get("payload") or {}
        print(
            "AUDIT",
            record.get("event_type") or record.get("event"),
            (payload.get("tool") or {}).get("identifier") or record.get("resource") or "-",
            record.get("decision") or payload.get("decision") or "-",
            {k: payload[k] for k in ("actions_taken", "actions_denied") if k in payload} or "",
        )
    assert "quarterly revenue" not in audit_path.read_text(), "no argument value is recorded"
    # [end:audit]

    # The sub-agent's out-of-scope call is in the trail as a Deny.
    assert any(r.get("event") == "scope_violation_observed" and r.get("decision") == "Deny" for r in records)
    assert RAN == ["search_docs", "search_docs"], RAN


if __name__ == "__main__":
    asyncio.run(main())
