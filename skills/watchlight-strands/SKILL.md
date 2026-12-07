---
name: watchlight-strands
description: Add deterministic, fail-closed authorization, sub-agent limits and a value-free audit trail to a Strands Agents agent with the watchlight-strands plugin. Use when a Strands project (strands.Agent, @tool, agents as tools, Swarm, Graph, MCPClient) needs every tool call decided by Cedar policy before it runs, sub-agents confined to a narrower scope, or an audit log of agent actions.
license: Apache-2.0
metadata:
  watchlight_package: watchlight-strands
  watchlight_version: ">=0.1.3,<0.2"
---

# Govern a Strands agent with Watchlight

Install `watchlight-strands` once, on the root agent, Swarm or Graph. It
attaches itself to every agent the root reaches and decides every tool call
before it runs. Agents used as tools, and Swarm and Graph nodes, run as
governed sub-agents with a narrower scope. The Developer Edition engine runs
in the process: no server, no account.

## Install

<!-- not-run: shell-install -->
```bash
pip install watchlight-strands "watchlight-engine>=0.2.5,<0.3"
```

`strands-agents` 1.55 to 1.62. Install the plugin by name.

## Steps

1. Write the policy: one `permit` per tool the agent may run.

<!-- snippet: examples/recipes/strands/authz_subagent_audit.py#policy -->
```python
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
```
<!-- /snippet -->

2. Define the sub-agent you hand to the root as a tool.

<!-- snippet: examples/recipes/strands/authz_subagent_audit.py#subagent -->
```python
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
```
<!-- /snippet -->

3. Create the plugin with the in-process engine and install it on the root.

<!-- snippet: examples/recipes/strands/authz_subagent_audit.py#plugin -->
```python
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
```
<!-- /snippet -->

4. Invoke the root. An allowed tool runs; a denied tool is cancelled and its
   body never runs. The recipe uses a scripted `Model`, so it runs offline.

<!-- snippet: examples/recipes/strands/authz_subagent_audit.py#run -->
```python
research_agent("Find and summarise the revenue docs")
report(research_agent)
report(summarizer)

# Allowed: search_docs ran for both agents. Denied: delete_records (no
# policy) and the summarizer's send_report (outside its scope). Their
# bodies never ran.
assert RAN == ["search_docs", "search_docs"], RAN
assert "delete_records" not in RAN, "delete_records must be denied"
assert "send_report" not in RAN, "send_report must be denied for the summarizer"
```
<!-- /snippet -->

5. Read the audit trail. It is value-free: no tool arguments, no prompt text.

<!-- snippet: examples/recipes/strands/authz_subagent_audit.py#audit -->
```python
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
```
<!-- /snippet -->

## What a deny looks like

No exception is raised. The tool call is cancelled before its body runs, and
the tool result has `status` `error` with this text:

<!-- not-run: output -->
```text
Denied by Watchlight policy. The tool was not run.
```

Report it and stop; do not retry.

## Rules

- Deny by default. Write only `permit` policies for what the agent may do;
  everything else is denied. Never write `permit(principal, action, resource);`.
- The plugin asks for `Action::"execute"` on `Resource::"<tool name>"`. An
  agent used as a tool is authorized under its name, and in a Swarm the
  hand-over tool `handoff_to_agent` needs a permit too.
- The principal is `Agent::"<uuid>"`; match the agent with
  `principal.name == "<slug>"`. Never `principal is Agent` alone: it permits
  every agent. A sub-agent with no `agent_map` entry runs under its parent's
  agent, inside its narrower scope.
- Put the plugin on the root only. A second Watchlight plugin on the same
  agent, or one plugin on two roots, is refused.
- Narrow a sub-agent with `subagent_scopes`; by default it asks for its own
  tool names.
- Build sub-agents outside tool functions and pass them as tools. A tool
  whose code builds an `Agent`, `Swarm` or `Graph` is cancelled before it
  runs.
- Use a Strands `Model` class. A model call outside a governed run, while one
  is live in the process, is refused unless it is inside `direct_model_use()`.
- Never put credentials in code. The Enterprise plugin token comes from the
  environment or a secret store.

## Verify

Run the complete recipe; it exits non-zero if any allow or deny is wrong:
[examples/recipes/strands/authz_subagent_audit.py](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/strands/authz_subagent_audit.py).

## Not enforced

- Model turns are not authorized one by one; a turn is refused only when it
  belongs to no governed run, or its run is quarantined or severed.
- An agent a tool builds through a name computed at run time is not seen
  before the tool body runs; it is refused at its first model turn.
- An agent invoked from a thread your own code starts has no parent run, so it
  is refused unless `agent_map` names it.
- A model object called directly outside any governed run, while no governed
  run is live, is not checked.

## Errors

| Error or result | Meaning |
|---|---|
| Tool cancelled (error tool result) | The policy or the sub-agent's scope denied the tool; its body did not run. Nothing is raised. |
| Interrupt `watchlight-approval` | The call needs human approval. The tool has not run. |
| `AgentNotIdentified` | The agent has no `agent_slug` or `agent_map` entry. It did not run. |
| `UngovernableChild` | A child the plugin cannot attach to. It did not run. |
| `GovernanceUnavailable` | The run could not be opened or no decision could be made. Do not proceed. |
| `SidecarRunActive` | Another run in this process owns the egress proxy. Run concurrent governed runs in separate processes. |
| `CredentialNotFound` | A configured credential is present but incomplete. |

Full reference: [watchlight-strands README](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-strands/README.md).
