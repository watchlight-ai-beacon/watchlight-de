<!-- Generated from docs/agents/integrate.md by scripts/gen_llms.py. Edit that file, not this one. -->

# Integrate Watchlight into an AI agent

This guide is for coding assistants and the developers who use them. It covers
one task: add authorization, delegation limits and an audit trail to an
existing agent, with code that works the first time.

Watchlight decides every action an agent takes against
[Cedar](https://www.cedarpolicy.com/) policies before the action runs. A denied
tool never runs. A sub-agent can be held to a subset of its parent's tools.
Every decision leaves an audit record that names who acted, on what, and the
outcome, but never the arguments. The Developer Edition runs the policy engine
inside your process: no server, no database, no account and no network.

Every code block in this guide is quoted from a recipe that CI runs on every
change. The [recipes index](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/README.md) lists them all.

- From `watchlight` release 0.16.0 on, the Python command
  `watchlight agents-guide` prints this guide from an installed package. The
  Node CLI has no such command; `@watchlight/sdk` ships this guide as
  `AGENTS-GUIDE.md` in the package.
- Ready-made skills for coding assistants are in [`skills/`](https://github.com/watchlight-ai-beacon/watchlight-de/tree/main/skills).
- Words such as principal, intent, scope, objective and PEP are defined in
  the [glossary](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/glossary.md#terms).

## Start here: a complete example

This example governs plain Python functions with the `watchlight` package. It
works for any framework, and the framework sections below follow the same
pattern.

Install the package:

<!-- not-run: shell-install -->
```bash
pip install watchlight
```

Create one governor. A governor with no policies denies every call:

<!-- snippet: examples/recipes/core/govern_tool.py#governor -->
```python
# One governor per policy set. `agent` names the agent on every record.
# A governor with no policies denies every call.
govern = Watchlight(agent="research-agent", audit_dir=str(audit_dir))
```
<!-- /snippet -->

Permit exactly what the agent may do. Each permit names an
[intent](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/glossary.md#terms) (the action) and a tool (the resource):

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

Decorate each tool. The decorator decides every call before the body runs:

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

Call the tools. An allowed tool runs; a denied tool raises `Denied`:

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

### What a deny looks like

`delete_records("customers")` raises `watchlight.Denied`, and the tool body
never runs. The message is:

<!-- not-run: output -->
```text
watchlight denied intent 'delete' on tool/delete_records: not authorized
```

The reason is always `not authorized`. The audit trail holds the full record.
Report the denial and stop; do not retry the action another way.

The complete program, with a sub-agent and the audit trail, is
[`examples/recipes/core/govern_tool.py`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/core/govern_tool.py).
For Node, see [Node and TypeScript](#node-and-typescript).

## Choose the package

Install the package for the agent's framework by its own name.

| Framework | Install | Python | Framework versions | Enforces |
|---|---|---|---|---|
| LangGraph | `watchlight-langgraph` 0.7.1 | 3.10+ | `langgraph` 1.0.10+, `langchain-core` 1.3.3 to 1.x | Yes: every tool `ToolNode` runs |
| LangChain | `watchlight-langchain` 0.2.2 | 3.10+ | `langchain` 1.4.5 to 1.x | Yes |
| Deep Agents | `watchlight-deepagents` 0.2.1 | 3.11+ | `deepagents` 0.7.x | Yes |
| Pydantic AI | `watchlight-pydantic-ai` 0.5.1 | 3.11+ | `pydantic-ai` 2.61 to 2.x | Yes |
| Claude Agent SDK | `watchlight-claude-agent` 0.3.2 (with the `[claude]` extra) | 3.10+ | `claude-agent-sdk` 0.2.140+ | Yes |
| Google ADK | `watchlight-adk` 0.4.5 | 3.11+ | `google-adk` 2.5 to 2.x | Yes |
| Strands Agents | `watchlight-strands` 0.1.3 | 3.10+ | `strands-agents` 1.55 to 1.62 | Yes |
| Amazon Bedrock Agents | `watchlight-bedrock` 0.4.1 | 3.10+ | `boto3` and `botocore` 1.35.74+ | Yes |
| Microsoft Agent Framework | `watchlight-msaf` 0.1.2 | 3.10+ | `agent-framework-core` 1.19 | **No: lineage only** |
| CrewAI, AutoGen, OpenAI Agents SDK, plain Python | `watchlight` 0.15.1 | 3.9+ | any | Yes: each decorated tool |
| An MCP server | `watchlight-mcp` 0.4.4 | 3.9+ | any MCP server | Yes: every `tools/call` |
| Node or TypeScript | `@watchlight/sdk` 0.15.1 (npm) | Node 22+ | any | Yes: each governed tool |

A framework plugin installs `watchlight-agent-sdk`, which imports as
`watchlight_core`. Add the engine to decide in-process:

<!-- not-run: shell-install -->
```bash
pip install watchlight-langgraph "watchlight-engine>=0.2.5,<0.3"
```

- The plugins need `watchlight-engine` 0.2.5 or later. It is the first engine
  that takes the agent's name from the plugin, so a policy on
  `principal.name` decides as it does on the server. With 0.2.6 or later, a
  request that does not conform to the engine's schema (a tool named
  `Foo::"bar"`, for one) is an invalid request and the run goes on, as on
  the server; with 0.2.5 such a request halts the run. The `watchlight` package
  on its own needs 0.2.4 or later and installs it for you.
- Install a plugin by its own name. The `watchlight[...]` extras hold each
  plugin to the release line that `watchlight` release names. With
  `watchlight` 0.15.1, `watchlight[langgraph]` installs `watchlight-langgraph`
  0.6, not the 0.7 these recipes use; from `watchlight` release 0.16.0 on, it
  installs 0.7 ([breaking changes](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/breaking-changes.md#0160)).
- If you use an extra, pin `watchlight>=0.15.1`, as in
  `pip install "watchlight[langgraph]>=0.15.1"`. Without a version, pip may
  pick an older `watchlight` whose extras install older plugins.
- The extras need Python 3.10 or later (3.11 for `[pydantic-ai]`,
  `[deepagents]` and `[all]`). `watchlight[all]` has no LangChain, ADK,
  Strands, Bedrock or Microsoft Agent Framework plugin.
- CrewAI, AutoGen and the OpenAI Agents SDK have no Watchlight plugin. Use the
  pattern in [Start here](#start-here-a-complete-example): decorate each tool
  function with `@govern.tool` and register the decorated function with the
  framework.
- `watchlight-msaf` records value-free lineage of a Microsoft Agent Framework
  run and blocks nothing. Add your own gate, as its recipe shows.
- To put a policy enforcement point ([PEP](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/glossary.md#terms)) in front of
  an MCP server, see [Govern an MCP server](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/mcp-server.md).

## Fail-closed rules

Follow every rule. Each one is something the code enforces or something a
reviewer will check.

1. **Deny by default.** Write only `permit` policies for what the agent may
   do. Everything else is denied. Never write
   `permit(principal, action, resource);`.
2. **Name the agent.** A plugin authorizes as `Agent::"<uuid>"`. Match the
   agent with `principal.name == "<agent slug>"`. `principal is Agent` on its
   own permits every agent.
3. **Match the plugin's request.** Each plugin asks for its own Cedar request.
   A policy written against another shape matches nothing and denies. The
   shapes are listed [below](#the-request-each-plugin-sends).
4. **A denial is final.** Catch the denial error only to report it. Never
   retry the action another way, and never call the tool's underlying
   function to get around the decision.
5. **No decision means no action.** A missing engine, a policy that does not
   compile, an unreachable backend or an unreadable answer refuses the action.
   Do not wrap governance in a `try` that carries on. With
   `watchlight-agent-sdk` 0.12.7, governance giving no answer also halts the
   run tree: every later governed call on the run or its sub-agents raises
   `GovernanceUnavailable`, and the run ends with one `execution_failed`
   whose `reason_code` is `governance_unavailable`. `handle.is_halted()` is
   the test for "the run halted". Report a policy deny to the model and go
   on; end the run when `handle.is_halted()` is `True`. To bound how long a
   governed call waits, pass `timeout_s=` to it (`authorize_action_detailed`,
   `spawn_subagent`, `submit_plan`, `preflight_step`) rather than wrapping
   it in `asyncio.wait_for`: when `timeout_s` runs out the handle halts the
   tree and raises `GovernanceUnavailable`, while your own timeout only
   cancels the call, and a cancellation never halts the tree. If you bound
   a call some other way, call `handle.halt("<what timed out>")` from your
   own timeout handler.
6. **Delegate the minimum.** A sub-agent gets only the tools listed for it. An
   empty list grants nothing, and a child can never be given more than its
   parent has. The grant is the sub-agent's [scope](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/glossary.md#terms).
7. **Keep the audit value-free.** Records carry names, ids, decisions and
   counts, never argument values or prompt text. To keep records in your own
   store as well, add an audit sink or OpenTelemetry export.
8. **No secrets in code or policy.** A token or signing secret comes from the
   environment or a secret store.
9. **One LangChain-governing plugin per process.** `watchlight-langgraph`,
   `watchlight-langchain` and `watchlight-deepagents` govern the same
   LangChain surfaces; use one of them per process.
10. **Test the policy.** Run `watchlight policy test suite.json` in CI so a
    policy change that widens access fails the build. From `watchlight`
    release 0.16.0 on, `watchlight test --ci` runs the suites and also reports
    which tools are governed ([Running Watchlight in CI](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/ci.md)).

## The request each plugin sends

Copy the policy shape from the framework's recipe. In every plugin the
principal is `Agent::"<uuid>"`, and `principal.name` is the agent's slug.

### LangGraph, LangChain, Strands and Bedrock

- The action is `Action::"execute"` and the resource is
  `Resource::"<tool name>"`.
- Strands authorizes an agent used as a tool under its name.
- Bedrock asks once for each `toolUse` in a model response.

### Pydantic AI

- `@guarded_tool()` asks for `Action::"execute"` on
  `Resource::"<function name>"`.
- `principal.name` is the name you gave the `Agent`.

### Deep Agents

- The action comes from the tool name. `search_*`, `read_*`, `get_*`,
  `list_*` and `find_*` are `read`. `write_*`, `edit_*`, `create_*`,
  `update_*`, `delete_*` and `put_*` are `write`. Anything else is `execute`.
- The resource is `Resource::"deepagents://tool/<tool name>"`.
- A task sub-agent's `principal.name` is its name.

### Google ADK

- A tool call is `Action::"<verb>"` on `Tool::"<tool name>"`. The verb comes
  from the tool name: `search_*` is `search`, `delete_*` is `delete`, and a
  name with no match is `execute`.
- A model turn is `Action::"chat"` on `Model::"gemini-chat"`. Permit it for
  each agent that may call the model.
- A hand-over to a sub-agent is `Action::"execute"` on
  `Tool::"transfer_to_agent"`. Permit it only for the agents that may hand
  over.
- `principal.name` is the slug you configure for each agent, such as
  `agent-research-agent` in the recipe.

### Claude Agent SDK

- The action is `Action::"execute"` and the resource is
  `Resource::"<tool name>"`.
- Your own tools are served through an MCP server, so the tool name is
  `mcp__<server>__<tool>`.
- `principal.name` is the slug the run was started with, or the sub-agent's
  type.

### The `watchlight` package and `@watchlight/sdk`

- `@govern.tool(intent="x")` (TypeScript `govern.tool(fn, { intent: "x" })`)
  asks for `Action::"x"` on `Resource::"tool/<function name>"`.
- With no `principal`, the principal is `Agent::"<agent name>"`, the name the
  governor was built with.

### Microsoft Agent Framework

- `watchlight-msaf` sends no request. The gate you add decides; the recipe's
  gate asks for `Action::"execute"` on `Resource::"<tool name>"`.

## LangGraph

The complete recipe:
[`examples/recipes/langgraph/authz_delegation_audit.py`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/langgraph/authz_delegation_audit.py).
The model is LangChain's deterministic fake chat model. In your application,
use a supported chat model class (`ChatAnthropic`, `ChatOpenAI`,
`AzureChatOpenAI`, `ChatXAI` or `ChatGoogleGenerativeAI`); the gate is the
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
`ToolDenied` before its body runs.

Build the callback handler first, at the top of the `async with` block, and
declare the operator's [objective](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/glossary.md#terms) there.
`watchlight-langgraph` 0.7 raises `WatchlightContractError` for an objective
declared after the run's first call, or one that conflicts with the run's
declared objective ([breaking changes](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/breaking-changes.md)). From 0.7.1 it
also raises `WatchlightContractError` for an objective that is not a non-empty
string (`""`, whitespace only, a dict, a number). Pass `None` to declare none.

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

### What a deny looks like

The graph run raises `watchlight_langgraph.governance.ToolDenied`, and the tool
body never runs:

<!-- not-run: output -->
```text
delete_records: denied by Watchlight policy
```

Report it and stop; do not retry.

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

### What a deny looks like

No exception is raised. The tool never runs, and the model receives this tool
message in place of its result:

<!-- not-run: output -->
```text
Watchlight refused this action. The tool did not run.
```

Report it and stop; do not retry.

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

### What a deny looks like

No exception is raised. The tool never runs, and the model receives a tool
message with `status="error"` and this content:

<!-- not-run: output -->
```text
Denied by Watchlight policy.
```

Report it and stop; do not retry.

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

### What a deny looks like

The agent run raises `PermissionError`, and the tool body never runs:

<!-- not-run: output -->
```text
watchlight-pydantic-ai: Watchlight denied 'execute' on 'delete_records'
```

Report it and stop; do not retry.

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

### What a deny looks like

No exception is raised. The `PreToolUse` hook answers `deny`, so Claude Code
never runs the tool. The hook output is:

<!-- not-run: output -->
```json
{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "Denied by Watchlight policy."}}
```

Report it and stop; do not retry.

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

### What a deny looks like

No exception is raised. The tool never runs, and the model receives the
plugin's refusal as the tool's result. It starts:

<!-- not-run: output -->
```text
ACTION BLOCKED: Watchlight AI Agent Runtime Governance denied this request. Agent '<uuid>' does not have permission to delete 'delete_records'. This is a permanent policy restriction. Do not attempt this action again.
```

Report it and stop; do not retry.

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

### What a deny looks like

No exception is raised. The tool call is cancelled before its body runs, and
the tool result has `status` `error` with this text:

<!-- not-run: output -->
```text
Denied by Watchlight policy. The tool was not run.
```

Report it and stop; do not retry.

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

### What a deny looks like

`converse` raises `watchlight_bedrock.BedrockToolUseRefused`, and no tool call
of that turn may run. `refused.reason` is `denied`, and the message is:

<!-- not-run: output -->
```text
Watchlight refused the tool call 'send_payment' (denied); no tool call of this turn may run
```

Send `refused.tool_results()` back to the model so it learns none of them
ran. Report it and stop; do not retry.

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

### What a deny looks like

The recipe's gate raises its own `ToolDenied`, and the tool body never runs:

<!-- not-run: output -->
```text
delete_records: denied by policy
```

Report it and stop; do not retry.

## Any other framework: sub-agents and the audit trail

For CrewAI, AutoGen, the OpenAI Agents SDK or plain Python, use the
`watchlight` package as in [Start here](#start-here-a-complete-example).
Recipe: [`examples/recipes/core/govern_tool.py`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/core/govern_tool.py).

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

The audit trail:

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

### What a deny looks like

A sub-agent's call outside its scope raises `watchlight.Denied` with the same
message as any other denial:

<!-- not-run: output -->
```text
watchlight denied intent 'report' on tool/send_report: not authorized
```

A wider child scope raises `watchlight.AttenuationDenied`, and
`refused.violations` names what was too wide, such as `['AllowedTools']`.
Report it and stop; do not retry.

## Node and TypeScript

Install the package (Node 22 or later), then import from it:
`import { Watchlight, Denied, AttenuationDenied } from "@watchlight/sdk";`.
Recipe: [`examples/recipes/typescript/govern_tool.mjs`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/typescript/govern_tool.mjs).

<!-- not-run: shell-install -->
```bash
npm install @watchlight/sdk
```

Create one governor and permit what the agent may do. `await govern.ready()`
compiles the policies, so one that does not compile throws there:

<!-- snippet: examples/recipes/typescript/govern_tool.mjs#governor -->
```js
// One governor per policy set. `agent` names the agent on every record.
// A governor with no policies denies every call.
const govern = new Watchlight({ agent: "research-agent", auditDir });
```
<!-- /snippet -->

<!-- snippet: examples/recipes/typescript/govern_tool.mjs#policy -->
```js
// govern.tool asks for Action::"<intent>" on Resource::"tool/<function name>".
// The SDK sets context.actor (the agent making the call) and
// context.actor_chain (the delegation chain, root first); a caller cannot
// set or change either.
govern.allow(
  'permit(principal, action == Action::"search", resource == Resource::"tool/search_docs") ' +
    'when { context.actor_chain.contains("research-agent") };',
  "search-docs",
);
govern.allow(
  'permit(principal, action == Action::"report", resource == Resource::"tool/send_report") ' +
    'when { context.actor == "research-agent" };',
  "send-report-root-only",
);
await govern.ready(); // compile now: a policy that does not compile throws here
assert.ok(govern.hasPolicies);
```
<!-- /snippet -->

`govern.tool` wraps a named function and returns an async function:

<!-- snippet: examples/recipes/typescript/govern_tool.mjs#tools -->
```js
// govern.tool wraps a function and returns an async function. Name the
// function: its name is the tool in the resource (tool/<name>).
const searchDocs = govern.tool(function search_docs(query) {
  RAN.push("search_docs");
  return "3 matching documents";
}, { intent: "search" });

const sendReport = govern.tool(function send_report(recipient) {
  RAN.push("send_report");
  return "report sent";
}, { intent: "report" });

// Governed, but no policy permits it.
const deleteRecords = govern.tool(function delete_records(table) {
  RAN.push("delete_records");
  return "deleted";
}, { intent: "delete" });
```
<!-- /snippet -->

<!-- snippet: examples/recipes/typescript/govern_tool.mjs#run -->
```js
console.log("ALLOW", await searchDocs("quarterly revenue"));
console.log("ALLOW", await sendReport("finance"));
try {
  await deleteRecords("customers");
  throw new Error("delete_records must be denied");
} catch (denied) {
  if (!(denied instanceof Denied)) throw denied;
  // denied.message: watchlight denied intent 'delete' on tool/delete_records: not authorized
  console.log("DENY ", denied.message);
}
assert.ok(!RAN.includes("delete_records"), "a denied tool body must never run");
```
<!-- /snippet -->

A sub-agent made with `govern.delegate` is held to its scope:

<!-- snippet: examples/recipes/typescript/govern_tool.mjs#delegate -->
```js
// A sub-agent under a root scope. Its records carry
// actor_chain = ["research-agent", "summarizer"].
const root = await govern.scope({ tools: ["search_docs", "send_report"] });
const summarizer = govern.delegate(root, "summarizer", { tools: ["search_docs"] });

// A delegated governor checks each tool's function name against its scope
// before the policy, so the sub-agent's tools keep the names it grants.
const summarizerSearch = summarizer.tool(function search_docs(query) {
  RAN.push("summarizer_search");
  return "2 matching documents";
}, { intent: "search" });
const summarizerReport = summarizer.tool(function send_report(recipient) {
  RAN.push("summarizer_report");
  return "report sent";
}, { intent: "report" });

console.log("ALLOW summarizer", await summarizerSearch("revenue summary"));

// A child can never hold more than its parent: widening is refused.
try {
  govern.delegate(summarizer, "mailer", { tools: ["send_report"] });
  throw new Error("a wider child scope must be refused");
} catch (refused) {
  if (!(refused instanceof AttenuationDenied)) throw refused;
  console.log("DENY  mailer scope", refused.violations);
}

// Outside the sub-agent's scope: denied before the policy is asked, and the
// sub-agent is invalidated, so every later call through it is denied too.
try {
  await summarizerReport("finance");
  throw new Error("send_report must be denied for the sub-agent");
} catch (denied) {
  if (!(denied instanceof Denied)) throw denied;
  console.log("DENY  summarizer", denied.message);
}
assert.ok(!RAN.includes("summarizer_report"), "the sub-agent's denied call must never run");
```
<!-- /snippet -->

### What a deny looks like

The wrapped function rejects with `Denied`, and the tool body never runs.
`denied.message` is:

<!-- not-run: output -->
```text
watchlight denied intent 'delete' on tool/delete_records: not authorized
```

`denied.tool`, `denied.intent` and `denied.reason` hold the parts. A wider
child scope throws `AttenuationDenied`, with `violations` such as
`['AllowedTools']`. Report it and stop; do not retry.

The LangChain and LangGraph.js adapter (`governTool`) and the Claude Agent SDK
hooks (`governedHooks`) are described in the
[TypeScript guide](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/typescript.md).

## Verify the integration

- Run the recipe for your framework. It exits non-zero if any allow or deny
  is wrong.
- Write golden policy tests and run them in CI with
  `watchlight policy test suite.json`
  ([testing policies](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/testing-policies.md)).
- From `watchlight` release 0.16.0 on, run `watchlight test --ci` as one CI
  step instead. It runs the policy suites listed in `watchlight.toml`, scans
  your source for the tools your agents can call, and reports which of them
  are governed. `--min-coverage 100` fails the run on any ungoverned tool;
  `--strict` fails it on unverified items, not on ungoverned ones. It writes
  an evidence file and a JUnit report
  ([Running Watchlight in CI](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/ci.md)).
- The Node command, `npx --package @watchlight/sdk watchlight test --ci`,
  runs the same suites but does not scan source code, so it has no coverage
  and no strict mode.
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
