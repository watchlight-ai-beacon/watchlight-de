# Govern an agent you already have

You do not have to write your agent around Watchlight. A **plugin** governs a
framework agent: it authorizes before the call executes, and it does not change
how the agent is built.

Install `watchlight` together with the plugin for your framework:

```bash
pip install watchlight watchlight-langgraph       # LangGraph
pip install watchlight watchlight-pydantic-ai     # Pydantic AI
pip install watchlight watchlight-claude-agent    # Claude Agent SDK
```

Each plugin pulls the SDK it needs (`watchlight-agent-sdk`, which imports as
`watchlight_core`). `watchlight-langgraph` 0.7.0 requires
`watchlight-agent-sdk>=0.12.6,<0.13`.

```python
from watchlight.langgraph import governed_plugin   # .pydantic_ai / .claude_agent

plugin = governed_plugin("watchlight.policy.json")   # in-process, zero infra

async with await plugin.start_run("research-agent") as handle:
    if not await handle.authorize_action("read", "tool/web_search"):
        raise PermissionError("denied before it executed")
    ...  # your tool runs, every action recorded to .watchlight/audit.jsonl
```

This is the same plugin you ship to production. Going there is one environment
variable: set `WATCHLIGHT_APDP_URL` and the identical code authorizes against a
running policy service.

With `watchlight-langgraph` 0.5.2 and later, every tool that LangGraph's
`ToolNode` runs inside the governed run is also decided before it runs, with
no change to your graph. The plugin asks for the action `execute` on the tool's
name, so a policy that permits only `read` denies those tools. Enter the run
with `async with`. See [breaking changes](breaking-changes.md).

With `watchlight-langgraph` 0.7, declare the run's objective before the run's
first call. The objective is one sentence that says what the run is for (see
[the glossary](glossary.md#terms)). Put
`handle.callback_handler(declared_intent_objective="Collect the Q3 filings")`
on the first line of the `async with` block. The run's first call writes
`execution_started`, the record that says the run began, and that record
carries the objective. Declared later, `callback_handler` raises
`WatchlightContractError`. So does an objective that is not a non-empty
string, such as `""` or a dict. See
[LangGraph: declare the run's objective first](integrations.md#langgraph-declare-the-runs-objective-first)
for a complete program and the exact error.

For the full reference (what the plugin records, how a sub-agent's grant is
enforced, how to declare an intent), see
[governing an agent you already have](integrations.md).

## The backend comes from the environment

`governed_plugin` chooses the backend itself: the networked policy service when
`WATCHLIGHT_APDP_URL` is set, the in-process engine when it is not. A call site
cannot replace that choice. Since 0.13.0, passing `governance=` or `apdp_url=`
raises `TypeError` naming the keyword, before anything is built:

```python
plugin = governed_plugin("watchlight.policy.json")   # WATCHLIGHT_APDP_URL set → networked; unset → in-process
```

To run a plugin against a backend object of your own, construct the framework
plugin directly rather than through `governed_plugin`. A plugin built this way
uses the `governance=` object you pass and ignores `WATCHLIGHT_APDP_URL`:

| Module | Construct instead |
|---|---|
| `watchlight.langgraph` | `watchlight_langgraph.WatchlightLangGraphPlugin(governance=...)` |
| `watchlight.pydantic_ai` | `watchlight_pydantic_ai.WatchlightPydanticAIPlugin(governance=...)` |
| `watchlight.claude_agent` | `watchlight_claude_agent.WatchlightClaudeAgentSDKPlugin(governance=...)` |

If the plugin package is not installed, `governed_plugin` raises an
`ImportError` that says so. Any other error raised while the plugin imports
surfaces as itself.

Runnable agents for all three frameworks are in
[`examples/`](../examples/README.md).

## Framework-created sub-agents inherit framework tools

Some frameworks auto-register a general-purpose sub-agent with the parent's tool
list. Watchlight cannot narrow a scope the framework never asks it to authorize.
In deepagents, pass an explicit same-named spec as `subagents` to
`create_deep_agent(...)` so the default is not added:

```python
subagents=[{
    "name": "general-purpose",
    "description": "General-purpose agent without parent custom tools.",
    "system_prompt": "Complete the delegated task.",
    "tools": [],
}]
```

An empty `tools` list does not remove tools added by the framework's middleware,
including deepagents' filesystem tools. Configure those separately when the
sub-agent needs tighter confinement.

## Per-call terms go on the run handle

`governed_plugin()` is constructor wiring. The terms of a single call belong to
the handle:

```python
from watchlight import principals

await handle.authorize_action(
    "read_ticket", "tool/read_ticket",
    principal=principals.user(user_id),                 # who the call is for
    context={"caller": caller, "owner": owner},         # what a policy reads
)
```

```cedar
permit(principal, action == Action::"read_ticket", resource)
when { context has owner && context has caller && context.caller == context.owner };
```

`principal` defaults to the agent that runs, so existing calls are unchanged.
Write `has` before the comparison: a rule that reads a key nothing supplied
falls through to `Deny`.

Pass `principal=`, `context=` or `resource=` to `governed_plugin()` and it
refuses them by name rather than dropping them silently: a term you believe is
reaching the decision, and is not, is a denial that explains nothing.

## Name the entity type

`User::"u-1"` is not matched by a policy naming `Agent::"u-1"`. A bare `u-1` is
read as the user `User::"u-1"`, so it never matches a policy written for an
agent, a group or a role with that id. Always write the type, or build the
reference with `principals.user` or `principals.agent`, which escape a quote,
an apostrophe or a backslash in the id. The action is always type `Action`; a
policy that gives it another type is rejected.

A plugin run that names no principal is attributed to the agent it runs as,
which is `Agent::"<agent id>"`: an id the backend derives from the agent name,
not the name itself. A policy naming `Agent::"research-agent"` never matches a
plugin call. Gate those policies on the action, the resource, or
`principal is Agent`, never on a principal id you cannot know in advance.

## Confine a sub-agent

When a governed agent spawns children, hand each one a strict subset of its own
authority. That is [scope attenuation](scope-attenuation.md), and the engine
enforces it in-process.

## Worth knowing

- The plugin's own `tenant_id` is authoritative and overrides one passed on a
  call.
- Every action lands in `.watchlight/audit.jsonl`. Run `watchlight dev` beside
  the agent to watch the decisions and the attenuation tree.
- All three integrations are built on one contract inside the package, so they
  govern identically. That contract, `watchlight.integrations`, is internal and
  may change in any release; import `watchlight.<framework>.governed_plugin`,
  which is stable. To add a framework, see [Adding a framework
  integration](../CONTRIBUTING.md#adding-a-framework-integration) in the
  contributing guide.
- For a policy that must name the person a call is made **for**, you can also
  govern that call with `govern.tool(..., principal=...)` or
  `govern.authorize(principal=...)` alongside the plugin. See
  [using the governor](using-the-governor.md).

## Next

- **[Govern an MCP server](mcp-server.md)**: when the server, not the agent, is
  the thing you cannot rewrite.
- **[TypeScript / Node](typescript.md)**: `governedHooks()` and `governTool()`
  for the Node frameworks.
- **[The identity model](identity-model.md)**: what `principal`, the actor and
  the actor chain mean on a run handle.
