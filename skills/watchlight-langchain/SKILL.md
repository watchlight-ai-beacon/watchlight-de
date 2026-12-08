---
name: watchlight-langchain
description: Add deterministic, fail-closed authorization, scoped sub-agents and a value-free audit trail to a LangChain v1 create_agent agent with the watchlight-langchain plugin. Use when a LangChain create_agent project needs each tool call decided by Cedar policy before it runs, a sub-agent called as a tool confined to a subset of tools, or an audit log of agent actions.
license: Apache-2.0
metadata:
  watchlight_package: watchlight-langchain
  watchlight_version: ">=0.2.0,<0.3"
---

# Govern a LangChain agent with Watchlight

`watchlight-langchain` replaces `create_agent` with `create_governed_agent`.
Every tool call the agent makes is decided before it runs, and every model
call is checked before its provider request is sent. The Developer Edition
engine runs in the process: no server, no account.

## Install

<!-- not-run: shell-install -->
```bash
pip install watchlight-langchain "watchlight-engine>=0.2.5,<0.3"
```

Python 3.10 or later. This installs `watchlight-agent-sdk` (imported as
`watchlight_core`) and `langchain` with it. Install the plugin by name.

## Steps

1. Write the policy: one `permit` per tool the agent may run.

<!-- snippet: examples/recipes/langchain/authz_subagent_audit.py#policy -->
```python
# The plugin asks for Action::"execute" on Resource::"<tool name>". The agent
# is Agent::"<uuid>"; principal.name is its agent_slug. Only these permits
# exist, so every other tool, and every other agent, is denied.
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
        "name": "summarizer-report",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"send_report") '
            'when { principal.name == "summarizer" };'
        ),
    },
]
```
<!-- /snippet -->

2. Create the plugin with the in-process engine.

<!-- snippet: examples/recipes/langchain/authz_subagent_audit.py#plugin -->
```python
plugin = WatchlightLangChainPlugin(
    # The Developer Edition engine, in this process. Without a policy that
    # permits a call, the call is denied.
    governance=InProcessClient(POLICIES, audit_path=str(audit_path)),
    # Only for this recipe: the scripted model is not a supported provider
    # class, so it is listed as plain chat. It binds no tools.
    allowed_model_classes=[f"{__name__}:ScriptedChatModel"],
)
```
<!-- /snippet -->

3. Build a sub-agent and give it a scope smaller than its tools.

<!-- snippet: examples/recipes/langchain/authz_subagent_audit.py#subagent -->
```python
# The sub-agent has two tools, but its scope grants only search_docs. Its
# send_report call is refused although the policy permits it for
# summarizer.
summarizer = create_governed_subagent(
    scripted(("search_docs", {"query": "revenue"}), ("send_report", {"recipient": "finance"}), final="summary"),
    [search_docs, send_report],
    plugin=plugin,
)
summarize = plugin.subagent(
    summarizer,
    name="summarize",
    description="Summarise the matching documents.",
    agent_slug="summarizer",
    scope=RequestedScope(allowed_tools=["search_docs"]),
)
```
<!-- /snippet -->

4. Build the agent with `create_governed_agent` and run it. An allowed tool
   runs; a denied tool never runs and the model gets the refusal message.

<!-- snippet: examples/recipes/langchain/authz_subagent_audit.py#run -->
```python
agent = create_governed_agent(
    scripted(
        ("search_docs", {"query": "quarterly revenue"}),  # allowed
        ("delete_records", {"table": "customers"}),  # no permit: denied
        ("summarize", {"request": "Summarise the revenue docs"}),  # the sub-agent
        final="done",
    ),
    [search_docs, delete_records],
    subagents=[summarize],
    agent_slug="research-agent",
    plugin=plugin,
)
result = await agent.ainvoke({"messages": [{"role": "user", "content": "Research the revenue docs"}]})
replies = {m.name: m for m in result["messages"] if m.type == "tool"}

print("ALLOW search_docs ->", replies["search_docs"].content)
print("DENY  delete_records ->", replies["delete_records"].content)
assert replies["delete_records"].content == REFUSED, "delete_records must be denied"
assert "delete_records" not in RAN, "a denied tool body must never run"
```
<!-- /snippet -->

5. The sub-agent runs only the tools its scope names.

<!-- snippet: examples/recipes/langchain/authz_subagent_audit.py#subagent_run -->
```python
# The sub-agent ran search_docs; its send_report was refused and never
# ran. The parent gets only the sub-agent's last answer.
print("ALLOW summarizer search_docs; its answer ->", replies["summarize"].content)
assert RAN == ["search_docs", "search_docs"], "the sub-agent's denied send_report must never run"
```
<!-- /snippet -->

6. Read the audit trail. It is value-free: no tool arguments, no prompt text.

<!-- snippet: examples/recipes/langchain/authz_subagent_audit.py#audit -->
```python
# The audit trail: one JSON object per line, for the run, the sub-agent,
# each model call and each tool call. Records carry event types, ids,
# tool names and decisions, never argument values or prompt text.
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
```
<!-- /snippet -->

## What a deny looks like

No exception is raised. The tool never runs, and the model receives this tool
message in place of its result:

<!-- not-run: output -->
```text
Watchlight refused this action. The tool did not run.
```

Report it and stop; do not retry.

## Rules

- Deny by default. Write only `permit` policies for what the agent may do;
  everything else is denied. Never write `permit(principal, action, resource);`.
- The plugin asks for `Action::"execute"` on `Resource::"<exact tool name>"`.
  The principal is `Agent::"<uuid>"`; match the agent with
  `principal.name == "<agent_slug>"`. Do not use `principal is Agent` alone:
  it permits every agent.
- A refused tool call is not an exception. The model gets
  `Watchlight refused this action. The tool did not run.` and the tool body
  never runs. Check the tool message, not a `try`/`except`.
- Only the async runtime is governed: use `await agent.ainvoke(...)` or
  `agent.astream(...)`. `invoke`, `stream` and `batch` raise
  `GovernanceUnavailable`.
- Run one governed root run per process with the Developer Edition. To run an
  agent from your agent, make it a sub-agent with `create_governed_subagent`
  and `plugin.subagent`; a governed agent started inside a run is refused.
- `plugin.subagent` needs a `scope`. `RequestedScope()` grants nothing, and
  `allowed_tools` may name only tools the sub-agent has.
- A chat model must be `ChatAnthropic`, `ChatOpenAI`, `AzureChatOpenAI`,
  `ChatXAI` or `ChatGoogleGenerativeAI`. Other classes are refused unless
  listed in `allowed_model_classes`, and a listed class may not bind tools.
- Never put credentials in code. The Enterprise plugin token comes from the
  environment or a secret store.

## Verify

Run the complete recipe; it exits non-zero if any allow or deny is wrong:
[examples/recipes/langchain/authz_subagent_audit.py](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/langchain/authz_subagent_audit.py).

## Not enforced

- Code inside a tool body runs as written once the call is allowed.
- The goal (`goal_id=`) is checked only by the Enterprise server; the
  Developer Edition engine does not model goals.
- A handoff is governed only as the tool call that returns the `Command`.
  Whatever runs after the handoff is not governed by this run.
- A model call your own middleware makes directly, instead of passing the
  request on, does not go through the gate; one that binds a tool is
  refused.

## Errors

| Error | Meaning |
|---|---|
| Tool message `Watchlight refused this action. The tool did not run.` | The policy denied the call, or no decision could be made. The tool did not run. |
| `GovernanceUnavailable` | A governed run could not be opened or kept, or a synchronous `invoke`, `stream` or `batch` was used. Do not proceed. |
| `NestedRunEscapedError` | A governed agent tried to open a root while a run was live. Use a sub-agent. |
| `UnknownModelClassRefused` | The chat model class is not supported and not in `allowed_model_classes`, or a listed class bound tools. |
| `UngovernedToolCall`, `UngovernedModelCall` | A tool or model call that no governed agent authorized was refused. |
| `OtherPluginGoverns` | Another LangChain-governing Watchlight plugin has a run live in this process. |

Full reference: [watchlight-langchain README](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-langchain/README.md).
