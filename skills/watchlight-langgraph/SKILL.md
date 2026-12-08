---
name: watchlight-langgraph
description: Add deterministic, fail-closed authorization, sub-agent delegation limits and a value-free audit trail to a LangGraph agent with the watchlight-langgraph plugin. Use when a LangGraph or create_agent / create_react_agent / ToolNode project needs tool calls decided by Cedar policy before they run, sub-agents confined to a subset of tools, or an audit log of agent actions.
license: Apache-2.0
metadata:
  watchlight_package: watchlight-langgraph
  watchlight_version: ">=0.7.0,<0.8"
---

# Govern a LangGraph agent with Watchlight

While a governed run is open, `watchlight-langgraph` decides every tool that
LangGraph's `ToolNode` runs before it runs: `create_agent`,
`create_react_agent` and hand-built `StateGraph`s alike, with no change to the
graph. The Developer Edition engine runs in the process: no server, no
account.

## Install

<!-- not-run: shell-install -->
```bash
pip install watchlight-langgraph "watchlight-engine>=0.2.5,<0.3"
```

Python 3.10 or later. This installs `watchlight-agent-sdk` (imported as
`watchlight_core`) with it. Install the plugin by name; do not use the
`watchlight[langgraph]` extra for this plugin version.

## Steps

1. Write the policy: one `permit` per tool the agent may run.

<!-- snippet: examples/recipes/langgraph/authz_delegation_audit.py#policy -->
```python
# The plugin asks for Action::"execute" on Resource::"<tool name>". The agent
# is Agent::"<uuid>"; principal.name is the slug the run was started with.
# Only these two permits exist, so every other tool, and every other agent,
# is denied.
POLICIES = [
    {
        "name": "research-tools",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"search_docs") '
            'when { ["research-agent", "summarizer"].contains(principal.name) };'
        ),
    },
    {
        "name": "report-tool",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"send_report") '
            'when { ["research-agent", "summarizer"].contains(principal.name) };'
        ),
    },
]
```
<!-- /snippet -->

2. Create the plugin with the in-process engine.

<!-- snippet: examples/recipes/langgraph/authz_delegation_audit.py#plugin -->
```python
plugin = WatchlightLangGraphPlugin(
    # The Developer Edition engine, in this process. Without a policy that
    # permits a call, the call is denied.
    governance=InProcessClient(POLICIES, audit_path=str(audit_path)),
    # Only for this recipe: the deterministic fake model is not a supported
    # provider class, so it is listed as plain chat. It binds no tools.
    allowed_model_classes=[
        "langchain_core.language_models.fake_chat_models:GenericFakeChatModel"
    ],
)
```
<!-- /snippet -->

3. Run the graph inside a governed run. An allowed tool runs; a denied tool
   raises `ToolDenied` and its body never runs.

<!-- snippet: examples/recipes/langgraph/authz_delegation_audit.py#run -->
```python
async with await plugin.start_run(agent_slug="research-agent") as run:
    # Value-free tool and model events. Declare the operator's objective
    # here, before the run's first call: a later or conflicting
    # declaration raises WatchlightContractError.
    run.callback_handler(
        async_handler=True,
        declared_intent_objective="Find and summarise the revenue docs",
    )

    # Allowed: the policy permits search_docs for research-agent.
    result = await build_graph("search_docs", {"query": "quarterly revenue"}).ainvoke(
        {"messages": [HumanMessage("Find the revenue docs")]}
    )
    print("ALLOW search_docs ->", result["messages"][-1].content)

    # Denied: no policy permits delete_records. ToolDenied is raised and
    # the tool body never runs.
    try:
        await build_graph("delete_records", {"table": "customers"}).ainvoke(
            {"messages": [HumanMessage("Clean up the customers table")]}
        )
        raise SystemExit("delete_records must be denied")
    except ToolDenied as denied:
        print("DENY  delete_records ->", denied)
    assert "delete_records" not in RAN, "a denied tool body must never run"
```
<!-- /snippet -->

4. Confine a sub-agent to a subset of tools. `child_intent` is required.

<!-- snippet: examples/recipes/langgraph/authz_delegation_audit.py#subagent -->
```python
# The sub-agent may run only search_docs, although the policy would
# also permit send_report for it.
child = await run.spawn_subagent(
    "summarizer",
    child_intent=ChildIntent(category="research", objective="Summarise the revenue docs"),
    allowed_tools=["search_docs"],
    max_depth=0,  # the sub-agent may not spawn further sub-agents
)
async with child:
    result = await build_graph("search_docs", {"query": "revenue summary"}).ainvoke(
        {"messages": [HumanMessage("Summarise")]}
    )
    print("ALLOW summarizer search_docs ->", result["messages"][-1].content)

    # Outside the sub-agent's grant: denied, and the body never runs.
    try:
        await build_graph("send_report", {"recipient": "finance"}).ainvoke(
            {"messages": [HumanMessage("Send the summary")]}
        )
        raise SystemExit("send_report must be denied for the sub-agent")
    except ToolDenied as denied:
        print("DENY  summarizer send_report ->", denied)
assert "send_report" not in RAN, "a tool outside the sub-agent's grant must never run"
```
<!-- /snippet -->

5. Read the audit trail. It is value-free: no tool arguments, no prompt text.

<!-- snippet: examples/recipes/langgraph/authz_delegation_audit.py#audit -->
```python
# The audit trail: one JSON object per line, for the run, the sub-agent and
# each model and tool call. Records carry event types, ids, tool names,
# decisions and counts, never argument values or prompt text.
records = [json.loads(line) for line in audit_path.read_text().splitlines() if line.strip()]
for record in records:
    payload = record.get("payload") or {}
    print(
        "AUDIT",
        record.get("event_type") or record.get("event"),
        (payload.get("tool") or {}).get("identifier") or record.get("resource") or "-",
        record.get("decision") or payload.get("decision") or payload.get("error_type") or "-",
        {k: payload[k] for k in ("actions_taken", "actions_denied") if k in payload} or "",
    )
assert "quarterly revenue" not in audit_path.read_text(), "no argument value is recorded"
```
<!-- /snippet -->

Optional OpenTelemetry export of the same lineage:

<!-- snippet: examples/recipes/langgraph/authz_delegation_audit.py#otlp -->
```python
# Optional: export the run's value-free lineage to your own OpenTelemetry
# collector as well. Not run here (it needs a collector, and
# `pip install "watchlight-agent-sdk[otlp]"`). Set the variables before the
# process starts:
#
#   # off (default) | metrics | standard | governance. Any other value logs a
#   # warning and turns export off, so check the spelling.
#   export WL_OTLP_PROFILE=standard
#   # Your collector's OTLP/HTTP base URL. With a profile other than off, a
#   # missing or malformed URL raises OtlpConfigurationError when
#   # InProcessClient(...) is built.
#   export WL_OTLP_ENDPOINT=http://otel-collector:4318
#   # Comma-separated key=value pairs sent with each export. An entry without
#   # "=" is dropped. Read the value from your secret store.
#   export WL_OTLP_HEADERS="x-api-key=<read it from your secret store>"
```
<!-- /snippet -->

## What a deny looks like

The graph run raises `ToolDenied` (from `watchlight_langgraph.governance`) and
the tool body never runs. The message is:

<!-- not-run: output -->
```text
delete_records: denied by Watchlight policy
```

Report it and stop; do not retry.

## Rules

- Deny by default. Write only `permit` policies for what the agent may do;
  everything else is denied. Never write `permit(principal, action, resource);`.
- The plugin asks for `Action::"execute"` on `Resource::"<tool name>"`. The
  principal is `Agent::"<uuid>"`; match the agent with
  `principal.name == "<agent slug>"`. Do not use `principal is Agent` alone:
  it permits every agent.
- Enter the run with `async with await plugin.start_run(...) as run:`. A graph
  run outside it is refused while a governed run is open.
- Build the callback handler first, at the top of the `async with` block, and
  declare the operator's objective there:
  `run.callback_handler(async_handler=True, declared_intent_objective="...")`.
  An objective declared after the run's first call, or one that conflicts
  with the run's declared objective, raises `WatchlightContractError`.
- Catch `ToolDenied` (from `watchlight_langgraph.governance`) only to report
  the denial. Never retry the call another way, and never call a tool's
  function directly to get around the gate.
- A sub-agent gets only the tools you list in `allowed_tools`. An empty list
  grants no tools.
- In a governed run a LangChain chat model must be `ChatAnthropic`,
  `ChatOpenAI`, `AzureChatOpenAI`, `ChatXAI` or `ChatGoogleGenerativeAI`.
  Other classes are refused unless listed in `allowed_model_classes`, and a
  listed class may not bind tools.
- Never put credentials in code. The Enterprise plugin token comes from the
  environment or a secret store.

## Verify

Run the complete recipe; it exits non-zero if any allow or deny is wrong:
[examples/recipes/langgraph/authz_delegation_audit.py](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/langgraph/authz_delegation_audit.py).

## Not enforced

- The callback handlers only observe; they never block a call.
- A plain Python function your node calls directly is not a tool, so the gate
  does not see it. Put actions behind a tool that `ToolNode` runs, or call
  them through `governed_tool_call` (in `watchlight_langgraph.governance`).
- With the in-process engine, `submit_plan` raises `NotImplementedError`;
  check each step with `preflight_step` or authorize each action.

## Errors

| Error | Meaning |
|---|---|
| `ToolDenied` | The policy denied the tool; its body did not run. |
| `ScopeAttenuationDenied` | A sub-agent asked for more than its parent has. |
| `GovernanceUnavailable` | No decision could be made, or the gate could not be installed. Do not proceed. |
| `UngovernedToolCall`, `UngovernedModelCall` | A tool or a tool-binding model call started outside the run's `ToolNode` while a governed run is open. |
| `OtherPluginGoverns` | `watchlight-deepagents` already has a run live in this process. Use one LangChain-governing plugin per process. |

Full reference: [watchlight-langgraph README](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-langgraph/README.md).
