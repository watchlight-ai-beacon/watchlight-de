---
name: watchlight-pydantic-ai
description: Add deterministic, fail-closed authorization, governed nested agents and a value-free audit trail to a Pydantic AI agent with the watchlight-pydantic-ai plugin. Use when a pydantic-ai Agent project needs tool calls decided by Cedar policy before they run, @agent.tool functions guarded, agents called from tools run as governed sub-agents, or an audit log of agent actions.
license: Apache-2.0
metadata:
  watchlight_package: watchlight-pydantic-ai
  watchlight_version: ">=0.5.1,<0.6"
---

# Govern a Pydantic AI agent with Watchlight

`watchlight-pydantic-ai` decides each tool you wrap with `@guarded_tool()`
before it runs. Constructing the plugin instruments `Agent.run`, so every
run opens a governed run, and an agent called from inside a tool runs as a
governed sub-agent. The Developer Edition engine runs in the process: no
server, no account.

## Install

<!-- not-run: shell-install -->
```bash
pip install watchlight-pydantic-ai "watchlight-engine>=0.2.5,<0.3"
```

Python 3.11 or later and `pydantic-ai` 2.61 or later. This installs
`watchlight-agent-sdk` (imported as `watchlight_core`) with it. Install the
plugin by name.

## Steps

1. Write the policy: one `permit` per tool the agent may run.

<!-- snippet: examples/recipes/pydantic_ai/authz_subagent_audit.py#policy -->
```python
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
```
<!-- /snippet -->

2. Decorate every tool with `@guarded_tool()`.

<!-- snippet: examples/recipes/pydantic_ai/authz_subagent_audit.py#tools -->
```python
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
```
<!-- /snippet -->

3. Create the plugin with the in-process engine.

<!-- snippet: examples/recipes/pydantic_ai/authz_subagent_audit.py#plugin -->
```python
plugin = WatchlightPydanticAIPlugin(
    # The Developer Edition engine, in this process. Without a policy that
    # permits a call, the call is denied.
    governance=InProcessClient(POLICIES, audit_path=str(audit_path)),
    # Only for this recipe: the scripted FunctionModel is not a supported
    # provider class, so it is listed as plain chat.
    allowed_model_classes=["pydantic_ai.models.function:FunctionModel"],
)
```
<!-- /snippet -->

4. Run the agent. An allowed tool runs; a denied tool raises
   `PermissionError` and its body never runs.

<!-- snippet: examples/recipes/pydantic_ai/authz_subagent_audit.py#run -->
```python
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
```
<!-- /snippet -->

5. An agent called from a tool is a sub-agent with no tools granted.

<!-- snippet: examples/recipes/pydantic_ai/authz_subagent_audit.py#subagent -->
```python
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
```
<!-- /snippet -->

6. Read the audit trail. It holds no tool argument values. A sub-agent's
   start record carries an intent objective taken from its prompt.

<!-- snippet: examples/recipes/pydantic_ai/authz_subagent_audit.py#audit -->
```python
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
```
<!-- /snippet -->

## What a deny looks like

The agent run raises `PermissionError` and the tool body never runs. The
message is:

<!-- not-run: output -->
```text
watchlight-pydantic-ai: Watchlight denied 'execute' on 'delete_records'
```

Report it and stop; do not retry.

## Rules

- Deny by default. Write only `permit` policies for what the agent may do;
  everything else is denied. Never write `permit(principal, action, resource);`.
- `@guarded_tool()` asks for `Action::"execute"` on
  `Resource::"<function name>"` (`guarded_tool(action=...)` changes the
  action). Match the agent with `principal.name == "<Agent name>"`. Do not
  use `principal is Agent` alone: it permits every agent.
- Only decorated tools are decided. Put `@guarded_tool()` on every tool; a
  tool without it runs with no decision.
- A denied call raises `PermissionError` and the tool body never runs. Catch
  it only to report the denial; never call the function another way.
- An agent called from inside a tool runs as a sub-agent with no tools
  granted, so each of its guarded tool calls is denied. Call it with
  `await`; a call from a thread pool, a `threading.Thread` or a fresh
  `contextvars.Context` is refused.
- Build one plugin per process. Call `uninstall_instrumentation()` before
  building another.
- A model must be `OpenAIChatModel`, `OpenAIResponsesModel`, `AnthropicModel`
  or `GoogleModel`. Other classes are refused unless listed in
  `allowed_model_classes`, and then only as plain chat.
- Never put credentials in code. The Enterprise plugin token comes from the
  environment or a secret store.

## Verify

Run the complete recipe; it exits non-zero if any allow or deny is wrong:
[examples/recipes/pydantic_ai/authz_subagent_audit.py](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/pydantic_ai/authz_subagent_audit.py).

## Not enforced

- A tool you do not decorate runs without a Watchlight decision.
- Model turns are not authorized; only the provider-hosted tools a model
  request enables are decided.
- In-process code that deliberately goes around the wraps, for example by
  calling a wrapped function's `__wrapped__`.
- With `auto_instrument=False`, `Agent.run` opens no governed run, and a
  guarded tool called then raises `GovernanceUnavailable`.

## Errors

| Error | Meaning |
|---|---|
| `PermissionError` | A guarded tool call was not allowed; its body did not run. |
| `GovernanceUnavailable` | A governed run could not be opened, a guarded tool was called with no live run, or a second plugin was built. Do not proceed. |
| `ScopeAttenuationDenied` | A sub-agent asked for more than its parent has. |
| `NestedRunEscapedError` | A nested agent lost its run's context and was refused before its first model turn. |
| `UnknownModelClassRefused` | The model class is not supported and not in `allowed_model_classes`. |
| `NativeToolModelRefused` | A request to a listed class carried native tools or a setting that is not plain chat. |
| `AgentNotRegistered` | The agent's name is not registered. |

Full reference: [watchlight-pydantic-ai README](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-pydantic-ai/README.md).
