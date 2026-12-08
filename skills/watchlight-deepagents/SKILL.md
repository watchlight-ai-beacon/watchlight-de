---
name: watchlight-deepagents
description: Add deterministic, fail-closed authorization, task sub-agent tool grants and a value-free audit trail to a DeepAgents agent with the watchlight-deepagents plugin. Use when a create_deep_agent project needs tool and virtual-filesystem calls decided by Cedar policy before they run, task sub-agents confined to a subset of tools, or an audit log of agent actions.
license: Apache-2.0
metadata:
  watchlight_package: watchlight-deepagents
  watchlight_version: ">=0.2.1,<0.3"
---

# Govern a DeepAgents agent with Watchlight

`watchlight-deepagents` replaces `create_deep_agent` with
`create_governed_deep_agent`. Every tool call, virtual-filesystem call and
`task` sub-agent spawn is decided before it runs. The Developer Edition
engine runs in the process: no server, no account.

## Install

<!-- not-run: shell-install -->
```bash
pip install watchlight-deepagents "watchlight-engine>=0.2.5,<0.3"
```

Python 3.11 or later. This installs `watchlight-agent-sdk` (imported as
`watchlight_core`) and `deepagents` with it. Install the plugin by name.

## Steps

1. Write the policy: one `permit` per tool, with the action its name maps to.

<!-- snippet: examples/recipes/deepagents/authz_subagent_audit.py#policy -->
```python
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
```
<!-- /snippet -->

2. Create the plugin with the in-process engine.

<!-- snippet: examples/recipes/deepagents/authz_subagent_audit.py#plugin -->
```python
plugin = WatchlightDeepAgentsPlugin(
    # The Developer Edition engine, in this process. Without a policy that
    # permits a call, the call is denied.
    governance=InProcessClient(POLICIES, audit_path=str(audit_path)),
    # Only for this recipe: the scripted model is not a supported provider
    # class, so it is listed as plain chat. It binds no tools.
    allowed_model_classes=[f"{__name__}:ScriptedChatModel"],
)
```
<!-- /snippet -->

3. Declare the sub-agent and the scope its spawn asks for.

<!-- snippet: examples/recipes/deepagents/authz_subagent_audit.py#subagent -->
```python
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
```
<!-- /snippet -->

4. Build the agent with `create_governed_deep_agent` and run it. An allowed
   tool runs; a denied tool never runs and the model gets an error message.

<!-- snippet: examples/recipes/deepagents/authz_subagent_audit.py#run -->
```python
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
```
<!-- /snippet -->

5. The sub-agent runs only the tools its spawn granted.

<!-- snippet: examples/recipes/deepagents/authz_subagent_audit.py#subagent_run -->
```python
# The sub-agent ran search_docs; its send_report was refused and never
# ran. The parent gets the sub-agent's last answer.
print("ALLOW summarizer search_docs; its answer ->", replies["task"].content)
assert RAN == ["search_docs", "search_docs"], "the sub-agent's denied send_report must never run"
```
<!-- /snippet -->

6. Read the audit trail. It is value-free: argument names and types, never
   their values.

<!-- snippet: examples/recipes/deepagents/authz_subagent_audit.py#audit -->
```python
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
```
<!-- /snippet -->

## What a deny looks like

No exception is raised. The tool never runs, and the model receives a tool
message with `status="error"` and this content:

<!-- not-run: output -->
```text
Denied by Watchlight policy.
```

Report it and stop; do not retry.

## Rules

- Deny by default. Write only `permit` policies for what the agent may do;
  everything else is denied. Never write `permit(principal, action, resource);`.
- The action comes from the tool name: `read*`, `get*`, `list*`, `search*`,
  `find*`, `ls`, `glob` and `grep` are `Action::"read"`; `write*`, `edit*`,
  `create*`, `update*`, `delete*` and `put*` are `Action::"write"`; every
  other tool is `Action::"execute"`. Check each tool's name before you write
  its permit.
- The resource is `Resource::"deepagents://tool/<tool name>"`, and
  `Resource::"deepagents://fs/<path>"` for a filesystem tool. Constrain the
  resource in every permit.
- Match the agent with `principal.name == "<agent_slug>"`. A `task`
  sub-agent's name is its `subagent_slugs` entry, else its sub-agent name. Do
  not use `principal is Agent` alone: it permits every agent.
- A refused call is not an exception. The model gets an error tool message
  (`Denied by Watchlight policy.`) and the tool body never runs.
- Give each sub-agent a `subagent_scopes` entry. Name its tools as
  `deepagents://tool/<name>`; a bare name matches nothing. A sub-agent with
  no entry is spawned with no tools.
- Invoke with `await agent.ainvoke(...)`. The synchronous path is refused.
- A chat model must be `ChatAnthropic`, `ChatOpenAI`, `AzureChatOpenAI`,
  `ChatXAI` or `ChatGoogleGenerativeAI`. Other classes are refused unless
  listed in `allowed_model_classes`, and a listed class may not bind tools.
- Never put credentials in code. The Enterprise plugin token comes from the
  environment or a secret store.

## Verify

Run the complete recipe; it exits non-zero if any allow or deny is wrong:
[examples/recipes/deepagents/authz_subagent_audit.py](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/deepagents/authz_subagent_audit.py).

## Not enforced

- Model turns are not authorized one by one; only the provider-hosted tools
  a turn enables are decided.
- A policy does not see argument values. A filesystem call's path is in its
  resource name.
- The check on agents built inside a tool has limits, listed in the README.
  Run sub-agents through `task`.

## Errors

| Error | Meaning |
|---|---|
| Tool message `Denied by Watchlight policy.` | The policy denied the call. The tool did not run. |
| Tool message `Denied by Watchlight: this sub-agent was not granted this tool.` | The sub-agent's spawn did not grant the tool. |
| `GovernanceUnavailable` | A governed run could not be opened or kept, or a synchronous `invoke` was used. Do not proceed. |
| `NestedRunEscapedError` | A governed agent tried to open a root of its own while a run was live. Use `task`. |
| `UnknownModelClassRefused` | The chat model class is not supported and not in `allowed_model_classes`, or a listed class bound tools. |
| `UngovernedModelCall`, `UngovernedToolCall` | A model or tool call that no governed agent authorized was refused. |
| `OtherPluginGoverns` | `watchlight-langgraph` already has a run live in this process. |

Full reference: [watchlight-deepagents README](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-deepagents/README.md).
