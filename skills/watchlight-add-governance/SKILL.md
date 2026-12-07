---
name: watchlight-add-governance
description: Add deterministic, fail-closed authorization, delegation limits and a value-free audit trail to an AI agent with Watchlight. Picks the right Watchlight package for the agent's framework (LangGraph, LangChain, Deep Agents, Pydantic AI, Claude Agent SDK, Google ADK, Strands, Amazon Bedrock Agents, Microsoft Agent Framework) and, for a framework with no plugin (CrewAI, AutoGen, OpenAI Agents SDK, plain Python), governs each tool with the @govern.tool decorator. Use when asked to add authorization, policy enforcement, guardrails on tool calls, sub-agent or delegation restrictions, or audit logging to an agent.
license: Apache-2.0
metadata:
  watchlight_package: watchlight
  watchlight_version: ">=0.15.1,<0.16"
---

# Add Watchlight governance to an agent

Watchlight decides every action an agent takes against Cedar policies before
the action runs, confines sub-agents to a subset of their parent's authority,
and records a value-free audit trail. The Developer Edition engine runs inside
the process: no server, no account, no network.

## Pick the package

Find the agent's framework in its imports, then follow that skill:

| The agent uses | Skill | Install |
|---|---|---|
| LangGraph (`StateGraph`, `create_agent`, `ToolNode`) | `watchlight-langgraph` | `watchlight-langgraph` |
| LangChain agents | `watchlight-langchain` | `watchlight-langchain` |
| Deep Agents (`deepagents`) | `watchlight-deepagents` | `watchlight-deepagents` |
| Pydantic AI | `watchlight-pydantic-ai` | `watchlight-pydantic-ai` |
| Claude Agent SDK | `watchlight-claude-agent` | `watchlight-claude-agent` |
| Google ADK | `watchlight-adk` | `watchlight-adk` |
| Strands Agents | `watchlight-strands` | `watchlight-strands` |
| Amazon Bedrock Agents (boto3) | `watchlight-bedrock` | `watchlight-bedrock` |
| Microsoft Agent Framework | `watchlight-msaf` (lineage only, does not enforce) | `watchlight-msaf` |
| CrewAI, AutoGen, OpenAI Agents SDK, plain Python | this skill | `watchlight` |

CrewAI, AutoGen and the OpenAI Agents SDK have no Watchlight plugin. Decorate
each tool function with `@govern.tool`, then register the decorated function
with the framework as usual.

## Install

<!-- not-run: shell-install -->
```bash
pip install watchlight
```

Python 3.9 or later. For a framework plugin, install the plugin by its own
name (see its skill), not a `watchlight[...]` extra.

## Steps

1. Create one governor per policy set.

<!-- snippet: examples/recipes/core/govern_tool.py#governor -->
```python
# One governor per policy set. `agent` names the agent on every record.
# A governor with no policies denies every call.
govern = Watchlight(agent="research-agent", audit_dir=str(audit_dir))
```
<!-- /snippet -->

2. Permit exactly what the agent may do.

<!-- snippet: examples/recipes/core/govern_tool.py#policy -->
```python
# @govern.tool asks for Action::"<intent>" on Resource::"tool/<function name>".
# The SDK sets context.actor (the agent making the call) and
# context.actor_chain (the delegation chain, root first); a caller cannot
# set or change either.
govern.allow(
    'permit(principal, action == Action::"search", resource == Resource::"tool/search_docs") '
    'when { context.actor_chain.contains("research-agent") };',
    name="search-docs",
)
govern.allow(
    'permit(principal, action == Action::"report", resource == Resource::"tool/send_report") '
    'when { context.actor == "research-agent" };',
    name="send-report-root-only",
)
assert govern.has_policies
```
<!-- /snippet -->

3. Decorate each tool.

<!-- snippet: examples/recipes/core/govern_tool.py#tools -->
```python
@govern.tool(intent="search")
def search_docs(query: str) -> str:
    RAN.append("search_docs")
    return "3 matching documents"

@govern.tool(intent="report")
def send_report(recipient: str) -> str:
    RAN.append("send_report")
    return "report sent"

@govern.tool(intent="delete")  # governed, but no policy permits it
def delete_records(table: str) -> str:
    RAN.append("delete_records")
    return "deleted"
```
<!-- /snippet -->

4. Call the tools. A denied call raises `Denied` before its body runs.

<!-- snippet: examples/recipes/core/govern_tool.py#run -->
```python
print("ALLOW", search_docs("quarterly revenue"))
print("ALLOW", send_report("finance"))
try:
    delete_records("customers")
    raise SystemExit("delete_records must be denied")
except Denied as denied:
    print("DENY ", denied)
assert "delete_records" not in RAN, "a denied tool body must never run"
```
<!-- /snippet -->

5. Delegate to a sub-agent. Its calls carry the delegation chain, and a child
   scope can never be wider than its parent's.

<!-- snippet: examples/recipes/core/govern_tool.py#delegate -->
```python
# A sub-agent under a root scope. Its records carry
# actor_chain = ["research-agent", "summarizer"].
root = govern.scope(tools=["search_docs", "send_report"])
summarizer = govern.delegate(root, "summarizer", tools=["search_docs"])

# A delegated governor checks each tool's function name against its scope
# before the policy, so the sub-agent's tools keep the names it grants.
def summarizer_tools():
    @summarizer.tool(intent="search")
    def search_docs(query: str) -> str:
        RAN.append("summarizer_search")
        return "2 matching documents"

    @summarizer.tool(intent="report")
    def send_report(recipient: str) -> str:
        RAN.append("summarizer_report")
        return "report sent"

    return search_docs, send_report

summarizer_search, summarizer_report = summarizer_tools()
print("ALLOW summarizer", summarizer_search("revenue summary"))

# A child can never hold more than its parent: widening is refused.
try:
    govern.delegate(summarizer, "mailer", tools=["send_report"])
    raise SystemExit("a wider child scope must be refused")
except AttenuationDenied as refused:
    print("DENY  mailer scope", refused.violations)

# Outside the sub-agent's scope: denied before the policy is asked, and the
# sub-agent is invalidated, so every later call through it is denied too.
try:
    summarizer_report("finance")
    raise SystemExit("send_report must be denied for the sub-agent")
except Denied as denied:
    print("DENY  summarizer", denied)
assert "summarizer_report" not in RAN, "the sub-agent's denied call must never run"
```
<!-- /snippet -->

6. Read the audit trail.

<!-- snippet: examples/recipes/core/govern_tool.py#audit -->
```python
# One JSON object per decision and per scope, never an argument value.
# Pass audit_sink= to also send every record to your own store.
audit_file = audit_dir / "audit.jsonl"
for line in audit_file.read_text().splitlines():
    record = json.loads(line)
    print("AUDIT", record["event"], record.get("agent"), record["resource"], record["decision"])
assert "quarterly revenue" not in audit_file.read_text(), "no argument value is recorded"
```
<!-- /snippet -->

## What a deny looks like

A denied call raises `watchlight.Denied` and the tool body never runs. The
message is:

<!-- not-run: output -->
```text
watchlight denied intent 'delete' on tool/delete_records: not authorized
```

Report it and stop; do not retry.

## Rules

- Deny by default. Write only `permit` policies for what the agent may do;
  everything else is denied. Never write `permit(principal, action, resource);`.
- A governor with no policies denies every call. Assert `govern.has_policies`
  at start-up.
- `@govern.tool(intent="x")` asks for `Action::"x"` on
  `Resource::"tool/<function name>"`. The agent is `Agent::"<agent name>"`.
- Catch `Denied` only to report it. Never retry the action another way, and
  never call the undecorated function.
- A policy that does not compile raises `PolicyCompileError` and loads
  nothing. Do not catch it and continue.
- Give a sub-agent its own governor with `govern.delegate(scope, name,
  tools=[...])`, listing only the tools it needs. A delegated governor checks
  each call against its scope before the policy, by the decorated function's
  name, so a sub-agent's tool functions carry the tool names its scope grants.
  A call outside the scope is denied and invalidates that governor.
- Restrict sub-agents in policy with `context.actor` (the agent making the
  call) and `context.actor_chain` (the delegation chain). The SDK sets both;
  a caller cannot.
- The audit trail never holds argument values. Pass `audit_sink=` to send
  every record to your own store as well.
- Never put secrets in code or policies. A signing secret comes from
  `WATCHLIGHT_SIGNING_SECRET` or your secret store.

## Verify

- Run the complete recipe; it exits non-zero if any decision is wrong:
  [examples/recipes/core/govern_tool.py](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/core/govern_tool.py).
- Test policies before they gate real actions with `watchlight policy test suite.json`
  ([guide](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/testing-policies.md)).
- Watch decisions live with `watchlight dev`.

## Not enforced

- Only decorated functions are decided. A function the agent can reach
  without the decorator is not governed.

## Errors

| Error | Meaning |
|---|---|
| `Denied` | The policy denied the call; the body did not run. |
| `NeedsApproval` | A permit annotated `@enforcement_effect("require_approval")` needs a person's approval first. |
| `AttenuationDenied` | A child scope asked for more than its parent has. |
| `PolicyCompileError` | A policy does not compile; nothing from it was loaded. |
| `ReservedContextError` | The caller tried to set `context.actor` or `context.actor_chain`. |

Full guide: [docs/agents/integrate.md](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/agents/integrate.md).
