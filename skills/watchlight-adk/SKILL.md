---
name: watchlight-adk
description: Add deterministic, fail-closed authorization, sub-agent limits and a value-free audit trail to a Google ADK agent with the watchlight-adk plugin. Use when a Google Agent Development Kit project (LlmAgent, Runner, InMemoryRunner, sub_agents, transfer_to_agent, AgentTool, Gemini built-in tools) needs every tool call and model turn decided by Cedar policy before it runs, sub-agents confined to their own tools and identity, or an audit log of agent actions.
license: Apache-2.0
metadata:
  watchlight_package: watchlight-adk
  watchlight_version: ">=0.4.4,<0.5"
---

# Govern a Google ADK agent with Watchlight

`watchlight-adk` is an ADK plugin you register on the `Runner`. It decides
every model turn, tool call, built-in tool and sub-agent spawn before it runs,
with no change to your agents. The Developer Edition engine runs in the
process: no server, no account.

## Install

<!-- not-run: shell-install -->
```bash
pip install watchlight-adk "watchlight-engine>=0.2.5,<0.3"
```

Python 3.11 or later, google-adk 2.5.0 or later (below 3). Install the plugin
by name.

## Steps

1. Write the policy: one `permit` per action an agent may take.

<!-- snippet: examples/recipes/adk/authz_subagent_audit.py#policy -->
```python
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
```
<!-- /snippet -->

2. Create the plugin and map each ADK agent to its slug.

<!-- snippet: examples/recipes/adk/authz_subagent_audit.py#plugin -->
```python
plugin = WatchlightPlugin(
    agent_slug="agent-research-agent",  # the root agent's slug
    root_agent_name="research_agent",  # the ADK agent.name it belongs to
    subagent_slugs={"summarizer": "agent-summarizer"},  # every other agent
)
# The Developer Edition engine, in this process. Without a policy that
# permits a call, the call is denied.
plugin.apdp = InProcessClient(POLICIES, audit_path=str(audit_path))
```
<!-- /snippet -->

3. Declare the sub-agent. Its requested scope is the tools it declares, and
   its own slug decides what the policy grants it.

<!-- snippet: examples/recipes/adk/authz_subagent_audit.py#subagent -->
```python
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
```
<!-- /snippet -->

4. Run with the plugin on the runner. An allowed tool runs; a denied tool's
   body never runs and the model gets a refusal as the tool's result. The
   recipe uses a scripted `BaseLlm`, so it runs offline; in your application
   use a Gemini model.

<!-- snippet: examples/recipes/adk/authz_subagent_audit.py#run -->
```python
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
```
<!-- /snippet -->

5. Read the audit trail. It is value-free: no tool arguments, no prompt text.

<!-- snippet: examples/recipes/adk/authz_subagent_audit.py#audit -->
```python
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
```
<!-- /snippet -->

## What a deny looks like

No exception is raised. The tool never runs, and the model receives the
plugin's refusal as the tool's result. It starts:

<!-- not-run: output -->
```text
ACTION BLOCKED: Watchlight AI Agent Runtime Governance denied this request. Agent '<uuid>' does not have permission to delete 'delete_records'. This is a permanent policy restriction. Do not attempt this action again.
```

Report it and stop; do not retry.

## Rules

- Deny by default. Write only `permit` policies for what the agent may do;
  everything else is denied. Never write `permit(principal, action, resource);`.
- A tool call is `Action::"<verb>"` on `Tool::"<tool name>"`. The verb comes
  from the tool name: `get_`/`read_` → `read`, `list_` → `list`, `search_` →
  `search`, `create_` → `create`, `delete_` → `delete`, anything else →
  `execute`. Override it per tool with `action_map`, using generic verbs only.
- A model turn is `Action::"chat"` on `Model::"gemini-chat"`. Permit it, or
  the agent's first turn is refused.
- `transfer_to_agent` is a tool like any other: permit it for the parent, or
  the sub-agent never starts. Gemini built-in tools (`google_search`,
  `code_execution`...) are authorized as `Tool::"<name>"` too.
- Match the agent with `principal.name == "<slug>"`. Never `principal is
  Agent` alone: it permits every agent.
- Configure identity explicitly: `agent_slug` and `root_agent_name` for the
  root, `subagent_slugs` for every other agent. An agent with no slug is
  refused before it acts.
- Register the Watchlight plugin first in `plugins=[...]`, and run with
  `run_async`. Live sessions (`run_live`) are refused.
- Give sub-agents to the root as `sub_agents`, or wrap them in `AgentTool`
  with `include_plugins` left at `True`. Never build a `Runner` or an agent
  inside a tool body: the call is refused.
- Never put credentials in code. The Enterprise plugin token comes from the
  environment or a secret store.

## Verify

Run the complete recipe; it exits non-zero if any allow or deny is wrong:
[examples/recipes/adk/authz_subagent_audit.py](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/adk/authz_subagent_audit.py).

## Not enforced

- Code a tool runs after it is allowed is not inspected. In the Developer
  Edition, decide each outbound call your tool makes with its own governed
  tool or `govern.authorize`. A network egress proxy that enforces policy
  outside the process is an Enterprise capability
  ([editions](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/editions.md)).
- A tool body that starts a separate process to run an agent is not seen.
- A `RemoteA2aAgent` a tool calls runs on its own server.
- A model turn without a plan is not refused; each tool call is still
  authorized.

## Errors

Most refusals do not raise: the model gets a refusal message instead.

| Error or result | Meaning |
|---|---|
| Tool result `ACTION BLOCKED: ...` | The policy denied the tool; its body did not run. |
| Refusal message, no agent output | The run could not open a governance session, or the agent is not configured. Nothing ran. |
| `ValueError` at construction | No identity configured, or a bad `subagent_slugs` mapping. |
| `CredentialNotFound` | A configured credential is present but incomplete. |
| `SidecarRunActive` | Another run in this process owns the egress proxy. Run concurrent governed runs in separate processes. |
| `UnmarkedToolBindingRefused` | A provider request bound a tool from outside a model turn. |

Full reference: [watchlight-adk README](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-adk/README.md).
