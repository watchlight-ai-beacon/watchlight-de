<!-- Generated from docs/agents/integrate.md by scripts/gen_llms.py. Edit that file, not this one. -->

# Integrate Watchlight into an AI agent

This guide is written for coding assistants and the developers who use them.
It covers one task: add deterministic authorization, delegation limits and
audit logging to an existing agent, with code that works the first time.

Watchlight decides every action an agent takes against
[Cedar](https://www.cedarpolicy.com/) policies **before the action runs**. A
denied tool raises an error and its body never runs. A sub-agent can be held
to a strict subset of its parent's tools. Every decision leaves a value-free
audit record: who acted, on what, and the outcome, never the arguments. The
Developer Edition runs the policy engine inside your process: no server, no
database, no account and no network. Every code block below is quoted from a
recipe that CI runs on every change.

From `watchlight` release 0.16.0 on, `watchlight agents-guide` prints this
guide from an installed package.
Ready-made skills for coding assistants are in
[`skills/`](https://github.com/watchlight-ai-beacon/watchlight-de/tree/main/skills).

## Choose the package

Install the package for the agent's framework by its own name. Each plugin
installs `watchlight-agent-sdk` (imported as `watchlight_core`); add
`watchlight-engine` to decide in-process.

| Framework | Install | Python | Framework versions | Enforces |
|---|---|---|---|---|
| LangGraph | `watchlight-langgraph` 0.7.0 | 3.10+ | `langgraph` 1.0.10+, `langchain-core` 1.3.3 to 1.x | Yes: every tool `ToolNode` runs |
| LangChain | `watchlight-langchain` 0.2.0 | 3.10+ | `langchain` 1.4.5 to 1.x | Yes |
| Deep Agents | `watchlight-deepagents` 0.2.1 | 3.11+ | `deepagents` 0.7.x | Yes |
| Pydantic AI | `watchlight-pydantic-ai` 0.5.1 | 3.11+ | `pydantic-ai` 2.61 to 2.x | Yes |
| Claude Agent SDK | `watchlight-claude-agent` 0.3.2 (with the `[claude]` extra) | 3.10+ | `claude-agent-sdk` 0.2.140+ | Yes |
| Google ADK | `watchlight-adk` 0.4.5 | 3.11+ | `google-adk` 2.5 to 2.x | Yes |
| Strands Agents | `watchlight-strands` 0.1.3 | 3.10+ | `strands-agents` 1.55 to 1.62 | Yes |
| Amazon Bedrock Agents | `watchlight-bedrock` 0.4.0 | 3.10+ | `boto3` and `botocore` 1.35.74+ | Yes |
| Microsoft Agent Framework | `watchlight-msaf` 0.1.2 | 3.10+ | `agent-framework-core` 1.19 | **No: lineage only** |
| CrewAI, AutoGen, OpenAI Agents SDK, plain Python | `watchlight` 0.15.1 | 3.9+ | any | Yes: each decorated tool |
| An MCP server | `watchlight-mcp` 0.4.4 | 3.9+ | any MCP server | Yes: every `tools/call` |
| Node or TypeScript | `@watchlight/sdk` 0.15.1 (npm) | Node 22+ | any | Yes: each governed tool |

<!-- not-run: shell-install -->
```bash
pip install watchlight-langgraph "watchlight-engine>=0.2.5,<0.3"
```

- Install a plugin by its own name. The `watchlight[...]` extras hold each
  plugin to the release line that `watchlight` release names:
  `watchlight[langgraph]` installs `watchlight-langgraph` 0.6, not the 0.7
  these recipes use. If you use an extra, pin `watchlight>=0.15.1`, as in
  `pip install "watchlight[langgraph]>=0.15.1"`: without a version, pip may
  pick an older `watchlight` whose extras install older plugins. The extras
  need Python 3.10 or later (3.11 for `[pydantic-ai]`, `[deepagents]` and
  `[all]`), and `watchlight[all]` has no LangChain, ADK, Strands, Bedrock or
  Microsoft Agent Framework plugin.
- CrewAI, AutoGen and the OpenAI Agents SDK have no Watchlight plugin.
  Decorate each tool function with `@govern.tool` from `watchlight` and
  register the decorated function with the framework
  ([recipe](#any-other-framework-govern-each-tool)).
- `watchlight-msaf` records value-free lineage of a Microsoft Agent Framework
  run and blocks nothing. Add your own gate, as its recipe shows.

## Fail-closed rules

Follow every rule. Each one is something the code enforces or something a
reviewer will check.

1. **Deny by default.** Write only `permit` policies for what the agent may
   do. Everything else is denied. Never write
   `permit(principal, action, resource);`.
2. **Name the agent.** A plugin authorizes as `Agent::"<uuid>"`. Match the
   agent with `principal.name == "<agent slug>"`. `principal is Agent` on its
   own permits every agent.
3. **Match the plugin's request.** Each plugin maps a tool call to its own
   Cedar request; copy the policy from its recipe. LangGraph, LangChain,
   Pydantic AI, Strands and Bedrock ask for `Action::"execute"` on
   `Resource::"<tool name>"`. Deep Agents asks for `read`, `write` or
   `execute` (from the tool name) on `Resource::"deepagents://tool/<name>"`.
   Google ADK asks for a verb from the tool name on `Tool::"<name>"`. The
   Claude Agent SDK plugin decides MCP tools named `mcp__<server>__<tool>`.
   `@govern.tool(intent="x")` asks for `Action::"x"` on
   `Resource::"tool/<function name>"`. A policy written against another
   shape matches nothing and denies.
4. **A denial is final.** Catch the denial error only to report it. Never
   retry the action another way, and never call the tool's underlying
   function to get around the decision.
5. **No decision means no action.** A missing engine, a policy that does not
   compile, an unreachable backend or an unreadable answer refuses the action.
   Do not wrap governance in a `try` that carries on.
6. **Delegate the minimum.** A sub-agent gets only the tools listed for it. An
   empty list grants nothing, and a child can never be given more than its
   parent has.
7. **Keep the audit value-free.** Records carry names, ids, decisions and
   counts, never argument values or prompt text. To keep records in your own
   store as well, add an audit sink or OpenTelemetry export.
8. **No secrets in code or policy.** A token or signing secret comes from the
   environment or a secret store.
9. **One LangChain-governing plugin per process.** `watchlight-langgraph`,
   `watchlight-langchain` and `watchlight-deepagents` govern the same
   LangChain surfaces; use one of them per process.
10. **Test the policy.** Run `watchlight policy test suite.json` in CI so a
    policy change that widens access fails the build.

## LangGraph: authorization, delegation and audit

The complete recipe:
[`examples/recipes/langgraph/authz_delegation_audit.py`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/langgraph/authz_delegation_audit.py).
The model is LangChain's deterministic fake chat model; in your application
use a supported chat model class (`ChatAnthropic`, `ChatOpenAI`,
`AzureChatOpenAI`, `ChatXAI` or `ChatGoogleGenerativeAI`) and the gate is the
same.

The policy permits two tools for two named agents, and nothing else:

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

The plugin decides in-process:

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

Inside a governed run, an allowed tool runs and a denied tool raises
`ToolDenied` before its body runs. Build the callback handler first, at the
top of the `async with` block, with the operator's objective:
`watchlight-langgraph` 0.7 raises `WatchlightContractError` for an objective
declared after the run's first call, or one that conflicts with the run's
declared objective ([breaking changes](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/breaking-changes.md)).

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

A sub-agent is confined to the tools its parent grants (inside the same
`async with` block):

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

The audit trail:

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

Optional OpenTelemetry export:

<!-- snippet: examples/recipes/langgraph/authz_delegation_audit.py#otlp -->
```python
# Optional: export the run's value-free lineage to your own OpenTelemetry
# collector as well. Not run here (it needs a collector, and
# `pip install "watchlight-agent-sdk[otlp]"`). Set the variables before the
# process starts; a bad value fails at InProcessClient(...) construction:
#
#   export WL_OTLP_PROFILE=standard           # off (default) | metrics | standard | governance
#   export WL_OTLP_ENDPOINT=http://otel-collector:4318
#   export WL_OTLP_HEADERS="x-api-key=<read it from your secret store>"
```
<!-- /snippet -->

## LangChain

Recipe: [`examples/recipes/langchain/authz_subagent_audit.py`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/langchain/authz_subagent_audit.py).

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

## Deep Agents

Recipe: [`examples/recipes/deepagents/authz_subagent_audit.py`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/deepagents/authz_subagent_audit.py).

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

## Pydantic AI

Recipe: [`examples/recipes/pydantic_ai/authz_subagent_audit.py`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/pydantic_ai/authz_subagent_audit.py).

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

## Claude Agent SDK

Recipe: [`examples/recipes/claude_agent/authz_subagent_audit.py`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/claude_agent/authz_subagent_audit.py).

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

<!-- snippet: examples/recipes/claude_agent/authz_subagent_audit.py#plugin -->
```python
plugin = WatchlightClaudeAgentSDKPlugin(
    # The Developer Edition engine, in this process. Without a policy that
    # permits a call, the call is denied.
    governance=InProcessClient(POLICIES, audit_path=str(audit_path)),
)
```
<!-- /snippet -->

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

## Google ADK

Recipe: [`examples/recipes/adk/authz_subagent_audit.py`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/adk/authz_subagent_audit.py).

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

## Strands Agents

Recipe: [`examples/recipes/strands/authz_subagent_audit.py`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/strands/authz_subagent_audit.py).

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

## Amazon Bedrock Agents

Recipe: [`examples/recipes/bedrock/converse_tool_use_authz.py`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/bedrock/converse_tool_use_authz.py).
It decides the tool calls a Converse response asks for; a stubbed boto3
client keeps it offline.

<!-- snippet: examples/recipes/bedrock/converse_tool_use_authz.py#policy -->
```python
# The plugin asks for Action::"execute" on Resource::"<tool name>" for every
# toolUse. The agent is Agent::"<uuid>"; principal.name is the slug the run
# was started with. Only this permit exists, so every other tool, and every
# other agent, is denied.
POLICIES = [
    {
        "name": "payments-lookup",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"lookup_balance") '
            'when { principal.name == "payments-agent" };'
        ),
    },
]
```
<!-- /snippet -->

<!-- snippet: examples/recipes/bedrock/converse_tool_use_authz.py#plugin -->
```python
plugin = WatchlightBedrockPlugin()
# The Developer Edition engine, in this process. Without a policy that
# permits a call, the call is denied.
plugin.apdp = InProcessClient(POLICIES, audit_path=str(audit_path))
```
<!-- /snippet -->

<!-- snippet: examples/recipes/bedrock/converse_tool_use_authz.py#run -->
```python
async with await plugin.start_run("payments-agent") as run:
    runtime = run.bedrock_runtime(client)  # every model call on it is governed
    messages = [{"role": "user", "content": [{"text": "Check my balance"}]}]

    # Allowed: every toolUse in the turn was decided Allow, so run them.
    response = await runtime.converse(modelId=MODEL_ID, messages=messages, toolConfig=TOOL_CONFIG)
    for block in response["output"]["message"]["content"]:
        use = block["toolUse"]
        print("ALLOW", use["name"], "->", TOOLS[use["name"]](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/agents/**use["input"]))

    # Denied: no policy permits send_payment. The turn is withheld, so no
    # tool of it runs. Tell the model, never retry the call another way.
    try:
        await runtime.converse(modelId=MODEL_ID, messages=messages, toolConfig=TOOL_CONFIG)
        raise SystemExit("send_payment must be denied")
    except BedrockToolUseRefused as refused:
        print("DENY ", refused.tool_name, "->", refused.reason)
        messages.append(refused.assistant_message)
        messages.append({"role": "user", "content": refused.tool_results()})
    assert "send_payment" not in RAN, "a denied tool body must never run"
```
<!-- /snippet -->

## Microsoft Agent Framework (lineage only)

`watchlight-msaf` translates Agent Framework events into value-free lineage.
It does not decide or block anything. The recipe adds the gate itself, as
function middleware that asks the engine before each tool call:
[`examples/recipes/msaf/lineage_and_your_own_gate.py`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/msaf/lineage_and_your_own_gate.py).

<!-- snippet: examples/recipes/msaf/lineage_and_your_own_gate.py#policy -->
```python
# Your gate asks for Action::"execute" on Resource::"<tool name>". The agent is
# Agent::"<uuid>"; principal.name is the slug it was resolved with. Only this
# permit exists, so every other tool, and every other agent, is denied.
POLICIES = [
    {
        "name": "research-search",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"search_docs") '
            'when { principal.name == "research-agent" };'
        ),
    },
]
```
<!-- /snippet -->

<!-- snippet: examples/recipes/msaf/lineage_and_your_own_gate.py#gate -->
```python
class ToolDenied(MiddlewareFailure):
    """The policy did not allow the tool. MiddlewareFailure aborts the run."""


class WatchlightGate(FunctionMiddleware):
    """Your code, not the plugin: decide each tool call before it runs."""

    def __init__(self, client: InProcessClient, agent: Dict[str, Any], session: Any) -> None:
        self.client, self.agent, self.session = client, agent, session
        self.captures: List[Dict[str, Any]] = []

    async def process(self, context: FunctionInvocationContext, call_next) -> None:
        name, args = context.function.name, dict(context.arguments or {})
        self.captures.append({"hook": "tool_invocation_start", "tool_name": name, "tool_args": args})
        try:
            decision = await self.client.authorize(
                principal=f'Agent::"{self.agent["id"]}"', action="execute", resource=name,
                session_id=self.session.session_id, run=self.session.run,
            )
        except Exception as exc:  # no decision is a refusal: fail closed
            raise ToolDenied(f"{name}: no decision ({type(exc).__name__})") from exc
        if decision.get("decision") != "Allow":
            raise ToolDenied(f"{name}: denied by policy")
        await call_next()
        self.captures.append({"hook": "tool_invocation_complete", "tool_name": name,
                              "tool_args": args, "decision": "Allow"})
```
<!-- /snippet -->

## Any other framework: govern each tool

For CrewAI, AutoGen, the OpenAI Agents SDK or plain Python, use the
`watchlight` package. Recipe:
[`examples/recipes/core/govern_tool.py`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/core/govern_tool.py).

<!-- snippet: examples/recipes/core/govern_tool.py#governor -->
```python
# One governor per policy set. `agent` names the agent on every record.
# A governor with no policies denies every call.
govern = Watchlight(agent="research-agent", audit_dir=str(audit_dir))
```
<!-- /snippet -->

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

A sub-agent created with `delegate` may call only the tools its scope grants,
and carries the delegation chain into every decision for policies to read. A
call outside its scope is denied before the policy and invalidates the
sub-agent:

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

## Verify the integration

- Run the recipe for your framework. It exits non-zero if any allow or deny
  is wrong.
- Write golden policy tests and run them in CI with
  `watchlight policy test suite.json`
  ([testing policies](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/testing-policies.md)).
- Watch decisions as they happen with `watchlight dev`
  ([the audit trail](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/audit-trail.md)).

## Read more

- [API reference for coding agents](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/agents/reference.md): every option, record field
  and error of the `watchlight` and `@watchlight/sdk` packages.
- [How policy works](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/policies.md) and [the identity model](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/identity-model.md).
- [Governing an agent you already have](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/integrations.md), including the MCP
  policy enforcement point.
- Each plugin's README under
  [`integrations/plugins/python/`](https://github.com/watchlight-ai-beacon/watchlight-de/tree/main/integrations/plugins/python).
