---
name: watchlight-claude-agent
description: Add deterministic, fail-closed authorization, sub-agent limits and a value-free audit trail to a Claude Agent SDK agent with the watchlight-claude-agent plugin. Use when a claude_agent_sdk project (query, ClaudeSDKClient, ClaudeAgentOptions, MCP tools, Task / Agent sub-agents) needs every tool call decided by Cedar policy before it runs, sub-agents confined to a subset of tools, or an audit log of agent actions.
license: Apache-2.0
metadata:
  watchlight_package: watchlight-claude-agent
  watchlight_version: ">=0.3.2,<0.4"
---

# Govern a Claude Agent SDK agent with Watchlight

`watchlight-claude-agent` adds a `PreToolUse` gate to a Claude Agent SDK
session. Every tool call, and every sub-agent launch through the `Task` /
`Agent` tool, is decided by your Cedar policies before it runs. The
Developer Edition engine runs in the process: no server, no account.

## Install

<!-- not-run: shell-install -->
```bash
pip install "watchlight-claude-agent[claude]" "watchlight-engine>=0.2.5,<0.3"
```

Python 3.10 or later. The `claude` extra installs `claude-agent-sdk`.
Install the plugin by name.

## Steps

1. Write the policy: one `permit` per tool the agent may run.

<!-- snippet: examples/recipes/claude_agent/authz_subagent_audit.py#policy -->
```python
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
```
<!-- /snippet -->

2. Create the plugin with the in-process engine.

<!-- snippet: examples/recipes/claude_agent/authz_subagent_audit.py#plugin -->
```python
plugin = WatchlightClaudeAgentSDKPlugin(
    # The Developer Edition engine, in this process. Without a policy that
    # permits a call, the call is denied.
    governance=InProcessClient(POLICIES, audit_path=str(audit_path)),
)
```
<!-- /snippet -->

3. Decide tool calls inside a governed run. The recipe calls the `PreToolUse`
   hooks with the inputs Claude Code sends, because a real session needs a
   model; `governed_query` makes the SDK call the same hooks. An allowed tool
   runs; a denied tool gets a `deny` answer and its body never runs.

<!-- snippet: examples/recipes/claude_agent/authz_subagent_audit.py#run -->
```python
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
```
<!-- /snippet -->

4. Confine a sub-agent. The `Task` call names the tools it may use.

<!-- snippet: examples/recipes/claude_agent/authz_subagent_audit.py#subagent -->
```python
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
```
<!-- /snippet -->

5. Read the audit trail. It is value-free: no tool arguments, no prompt text.

<!-- snippet: examples/recipes/claude_agent/authz_subagent_audit.py#audit -->
```python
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
```
<!-- /snippet -->

## What a deny looks like

No exception is raised. The `PreToolUse` hook answers `deny`, so Claude Code
never runs the tool. The hook output is:

<!-- not-run: output -->
```json
{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "Denied by Watchlight policy."}}
```

Report it and stop; do not retry.

## Rules

- Deny by default. Write only `permit` policies for what the agent may do;
  everything else is denied. Never write `permit(principal, action, resource);`.
- The plugin asks for `Action::"execute"` on `Resource::"<tool name>"`.
  Your own tools are MCP tools, so the name is `mcp__<server>__<tool>`. The
  principal is `Agent::"<uuid>"`; match the agent with
  `principal.name == "<agent slug>"`. Do not use `principal is Agent` alone:
  it permits every agent.
- Serve your own tools through an MCP server (`create_sdk_mcp_server`). A
  host tool that is not served through MCP, and any tool this plugin version
  has not classified, is refused before any decision.
- Run the session with `plugin.governed_query(handle, prompt=..., options=...)`
  inside `async with await plugin.start_run("<slug>") as handle:`.
  `governance_hooks` alone installs only the hooks, without the permission
  check and the session watcher.
- A Watchlight allow never widens your configuration. In the default
  permission mode, also list each allowed tool in `allowed_tools`.
- Start the session from a clean environment. A session with Claude Code
  variables that are not on the plugin's allowlist, a custom `transport`, a
  `cli_path`, or settings that turn hooks off is refused with
  `UngovernableSession`.
- A sub-agent's `subagent_type` must be a registered agent. Its tools come
  from the `Task` call's `allowed_tools`, else `default_subagent_scope`;
  when both are empty it gets no tools.
- Never open another `query()` or `ClaudeSDKClient` inside a tool body: it
  is not governed.
- Never put credentials in code. The Enterprise plugin token comes from the
  environment or a secret store.

## Verify

Run the complete recipe; it exits non-zero if any allow or deny is wrong:
[examples/recipes/claude_agent/authz_subagent_audit.py](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/claude_agent/authz_subagent_audit.py).

## Not enforced

- Model turns are not authorized, only the tools they call.
- Plan validation (`handle.submit_plan`) runs only when you call it.
- A `query()` or `ClaudeSDKClient` opened inside a tool body runs its tools
  with no authorization.
- The session watcher detects a session that lost the gate; it does not
  prevent tools that already ran. The checks before the session are the
  guarantee.
- If you pass `governed_options` to `query()` yourself, a custom transport
  there can drop the hooks. Use `governed_query`.

## Errors

| Error | Meaning |
|---|---|
| A `deny` hook answer | The policy denied the tool, or no decision could be made. The tool did not run; nothing is raised in your code. |
| `AgentNotRegistered` | `start_run` could not resolve the agent slug. |
| `GovernanceUnavailable` | The backend did not open the run or could not be reached. Do not proceed. |
| `UngovernableSession` | The options or settings would run Claude Code without the gate; the session was refused before it started. |
| `SidecarRunActive` | Another run in this process owns the egress proxy. Run concurrent governed runs in separate processes. |
| `CredentialNotFound` | A configured credential could not be loaded when the plugin was built. |

Full reference: [watchlight-claude-agent README](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-claude-agent/README.md).
