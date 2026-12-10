# watchlight-claude-agent

Governed Claude Agent SDK agents with Watchlight: every tool call and every sub-agent launch is authorized by your Cedar policies before it runs, and refused on any doubt. The same code runs against the Developer Edition engine inside your process and against Watchlight Beacon (Enterprise).

The plugin is open source (Apache-2.0). It is an independent integration; see [Trademarks](#trademarks).

## Install

```bash
pip install "watchlight-claude-agent[claude]" "watchlight-engine>=0.2.5,<0.3"
```

`watchlight-engine` is the compiled Developer Edition engine that `InProcessClient` uses. The `claude` extra installs `claude-agent-sdk` 0.2.140 or later; the plugin itself needs Python 3.10 or later and `watchlight-agent-sdk` 0.12.1 or later, below 0.13, which `pip` installs with it. CI tests it on Python 3.12 and 3.13, with the `claude-agent-sdk` version in the lock.

## Quickstart

```python
import asyncio
from watchlight_core import InProcessClient
from watchlight_claude_agent import WatchlightClaudeAgentSDKPlugin

POLICIES = [{"name": "tools", "code": 'permit(principal is Agent, action == Action::"execute", resource) when { principal.name == "research-agent" };'}]

async def decide(agent_slug):
    plugin = WatchlightClaudeAgentSDKPlugin(governance=InProcessClient(POLICIES))  # decisions are made in-process
    async with await plugin.start_run(agent_slug) as handle:
        print(await handle.authorize_action("execute", "Read"))  # what the gate asks for a `Read` tool call

asyncio.run(decide("research-agent"))
asyncio.run(decide("another-agent"))
```

```text
True
False
```

The policy lets the research agent execute tools, so its `Read` call is allowed; no policy permits the other agent, so the same call is denied. The principal is the agent's id, `Agent::"<agent uuid>"`; `principal.name` is its registered name (under `InProcessClient`, the slug it was started with). The quickstart also writes each run's start and completion events to `.watchlight/audit.jsonl` in the current directory; the completion event carries the counts of allowed and denied actions.

To govern a Claude Agent SDK session, pass the handle to `governed_query`. Here `plugin` is a `WatchlightClaudeAgentSDKPlugin` built as in the quickstart, kept where this function can reach it. It runs the SDK's `query()` with Watchlight's hooks, so every tool call and sub-agent launch of the session gets that decision before it runs:

```python
from claude_agent_sdk import ClaudeAgentOptions

async def run_agent(question: str):
    async with await plugin.start_run("research-agent") as handle:
        async for message in plugin.governed_query(handle, prompt=question, options=ClaudeAgentOptions()):
            print(message)
```

Each tool call is authorized as action `execute` on a resource named after the tool (for example `Read`, `Bash`, `mcp__server__tool`).

## What is and is not enforced

The Python Claude Agent SDK has no plugin loader, so the plugin ships its enforcement as a hook map. `plugin.governed_options(handle, options)` (or `plugin.governance_hooks(handle)`) adds these hooks to your `ClaudeAgentOptions`.

Enforced:

- **Every tool call** goes through a `PreToolUse` gate. The call is authorized on the handle of the agent that made it: a sub-agent's own handle for a sub-agent's call, the root handle otherwise. A deny, a needs-approval decision, an unreachable backend or any other error returns a `deny` decision, so the tool does not run. Only argument names and value types are sent for authorization, never argument values.
- **Sub-agent launches** (the `Task` / `Agent` tool) perform the governed spawn in the same `PreToolUse` gate, before the tool runs. The child gets its own credential with a scope that the server narrows to a subset of the parent's. When the spawn is refused, the sub-agent type is not a registered agent, or anything else goes wrong, the tool call is denied: the sub-agent never starts and never gets a model turn.
- A sub-agent that starts without a governed spawn, or a tool call from an agent the plugin cannot identify while a sub-agent is running, is denied.
- **Tools that start work elsewhere, and unclassified tools**. Every Claude Code tool is classified against Claude Code 2.1.310 (the CLI the locked `claude-agent-sdk` bundles), from the same list the TypeScript plugin uses. `RemoteTrigger` creates, runs and schedules Claude Code sessions on Anthropic's cloud, whose tool calls never reach these hooks: it is never offered to the model (`disallowed_tools`), and a call that still reaches the gate is refused before any decision and recorded as a `Deny` (`remote_dispatch_refused`). A `Task` / `Agent` call with `isolation: "remote"` is refused the same way. A tool the plugin has not classified is refused (`unclassified_tool`), so a tool added by a later Claude Code release runs only once this plugin classifies it. **Breaking:** a host tool that is not served through MCP is refused the same way (`unclassified_tool`). Serve your own tools through an MCP server: their calls (`mcp__<server>__<tool>`) go to the policy decision (see [Your own tools](#your-own-tools)).
- A starting sub-agent binds to its governed spawn by tool-use id when the SDK provides one, otherwise by sub-agent type. The SDK's `SubagentStart` input carries no tool-use id, so a second launch of a type that is still starting is denied (the two could not be told apart), including when both launches are gated at the same moment: the first one reserves its slot before the gate does any work. A launch that never starts (a later hook or a permission prompt refused it) is closed on `PostToolUse` / `PostToolUseFailure`, at `Stop`, or after 120 seconds.
- **The gate must be live in every session.** Claude Code has modes and settings that switch SDK hooks off or move the settings Watchlight checks, for example its minimal ("bare") mode. So `governed_options` refuses, with `UngovernableSession`, a session that carries any Claude Code environment variable (names starting `CLAUDE_`, `ANTHROPIC_`, `DISABLE_`, `ENABLE_`, `CCR_` or `SELF_HOSTED_RUNNER_`), or runtime variable (names starting `BUN_` or `NODE_`), that is not on Watchlight's allowlist, wherever it is set: `options.env`, this process's environment, or the `env` of any settings source. The allowlist (`watchlight_claude_agent.cli_surface`) holds only what a session needs: the API key or token, model endpoints, model and provider choice, the output-token limit, `CLAUDE_CONFIG_DIR`, the switches that turn background traffic off, `NODE_ENV`, and `NODE_EXTRA_CA_CERTS`. The runtime variables matter because the compiled CLI runs `BUN_OPTIONS="--preload <file>"` as code in its own process, and `NODE_OPTIONS`, `NODE_PATH` and `NODE_REPL_EXTERNAL_MODULE` load code in any Node process it starts. `extra_args` flags are allowlisted the same way; only `debug-to-stderr` passes. `cli_path` is refused: a program in place of the Claude Code the SDK bundles could drop Watchlight's hooks from what reaches the CLI. A session started from inside Claude Code inherits its variables and is refused; start it from a clean environment.
- **Every settings source is read.** Managed settings (the managed settings file and its `managed-settings.d` drop-ins, an MDM profile on macOS, the policy registry key on Windows or from WSL, and the cached server-managed settings), your user settings, the project and local settings of the working directory and its parents, and `options.settings`. Any of them setting `disableAllHooks`, `allowManagedHooksOnly` or `allowManagedPermissionRulesOnly`, or an environment variable not on the allowlist, is refused, and so is a source that exists but cannot be read. `permission_prompt_tool_name` is refused too: it replaces the permission callback.
- **Every tool call proves the gate ran.** The session's settings get a `permissions.ask` rule for every tool, and `governed_options` installs a `can_use_tool` callback. It allows a tool call only after Watchlight's `PreToolUse` gate allowed that same call: the same tool-use id, the same tool and the same input. If the hooks do not run, or a later hook changed the input, the call is refused and the session ends.
- **A Watchlight allow never widens your configuration.** The callback allows only what the session would have run without a prompt: everything in `bypassPermissions`; in-workspace file edits and reads in `acceptEdits`; in-workspace reads only in `plan`; and in `default`, a tool your `allowed_tools` or settings allow rules name as a whole, or an in-workspace read. Any other call goes to your own `can_use_tool` if you passed one, or is denied, as Claude Code denies a prompt in the SDK. Your callback cannot change permissions or the input: such an answer is refused. An unknown mode or a rule list that cannot be read counts as "would prompt". In `dontAsk` mode Claude Code denies the forced `ask` rule itself, so no tool runs.
- **The session is watched (detection).** `plugin.governed_query(handle, prompt=..., options=...)` runs the SDK's `query()` with these options and watches its messages; `plugin.watch_messages(handle, client.receive_response())` does the same for a `ClaudeSDKClient`. Watchlight's `UserPromptSubmit` hook must have run for a session before Claude Code reports that session started, and every tool result must belong to a call the gate decided. Otherwise the session is ended, the run is terminated, and `GovernanceBypassDetected` is raised. This catches managed settings Watchlight cannot read before the session, such as settings the server delivers at startup. It **detects, it does not prevent**: Claude Code runs the model turn and its tools whether or not your code has read the messages, so by the time the watcher sees the message, tools may already have run. The guarantee comes from the checks above; the watcher only limits how long a session that lost them goes on. It runs only through `governed_query` or `watch_messages`, not when you pass `governed_options` to `query()` yourself.
- **`PermissionRequest` hooks cannot answer for Watchlight.** Claude Code still asks the permission callback when a `PermissionRequest` hook answers allow, and it ignores the hook's rewritten input. Tests run this against the real CLI.
- **Only the SDK's own transport.** `governed_query` refuses a `transport` with `UngovernableSession` before anything starts. A custom transport receives the initialize request that carries Watchlight's hooks and answers the permission callback's messages, so it could drop either.
- Use `governed_query` (or `governed_options` with `watch_messages`); `governance_hooks` alone installs only the hooks.
- **What a session you start yourself does not get.** When you pass `governed_options` to `query()` or a `ClaudeSDKClient` yourself, your code chooses how Claude Code is reached, and Watchlight cannot check that choice. A custom transport there (`query(..., transport=...)`, `ClaudeSDKClient(options, transport=...)`) can drop the hooks and the permission rule, and then only the watcher (`watch_messages`) is left, which detects after tools may have run. Use `governed_query` when you can; if you start the session yourself, use the SDK's own transport and read its messages through `watch_messages`.
- Each `PreToolUse` decision has a 45-second deadline, inside the 60-second timeout the plugin sets on its hook matchers; a decision that is not made in time is a deny.
- **Run start fails closed.** `start_run` raises `AgentNotRegistered` for an unknown agent and `GovernanceUnavailable` when the backend does not open the session. It also refuses the run, and closes the session it opened, when the backend issues no constraint manifest, unless the operator explicitly set `WATCHLIGHT_PLAN_GOVERNANCE_MODE=degrade`.
- **Egress.** When a Watchlight proxy URL is configured (`connect_proxy_url=` or `WATCHLIGHT_PROXY_URL`), `start_run` installs a local CONNECT proxy and sets `HTTPS_PROXY` / `HTTP_PROXY` for this process, so Python HTTP clients that honour those variables go through the Watchlight proxy. If the backend issued no proxy token, or the proxy cannot be installed, `start_run` raises `GovernanceUnavailable` instead of running with direct egress. Clients that ignore `HTTPS_PROXY` are not covered. **One governed run per process.** While a run owns the egress proxy, starting another run in the same process raises `SidecarRunActive` (a `GovernanceUnavailable`) and leaves the running one as it is. The owning run releases it when it ends, or when its session expires (`ttl_seconds`, 3600 by default) if it is never completed. Once the owner has ended, its proxy answers every new CONNECT with 403, so traffic fails rather than going direct. Run concurrent governed runs in separate processes.

Not enforced:

- Model turns themselves are not authorized, only the tools they call.
- Plan validation (`handle.submit_plan`) runs only when you call it.
- Your own hooks are kept, but they run alongside Watchlight's: a deny from any hook stops the call, so they cannot turn a Watchlight deny into an allow.

**A query opened inside a tool is not governed.** The hooks govern only the `query()` or `ClaudeSDKClient` whose options you passed through `governed_options(...)`. If one of your tools opens another `query()` or builds another `ClaudeSDKClient` inside its body with plain options, that inner agent loop runs its tools with no authorization, and its activity is not recorded under your run. The plugin does not see it and does not refuse it. The SDK has no process-wide hook the plugin could use to reach it.

- To delegate work to another agent, use the SDK's own sub-agents (the `Task` / `Agent` tool). Those are governed: the spawn is authorized, the child gets a narrowed scope, and a refused spawn never starts.
- Do not open a nested `query()` or `ClaudeSDKClient` in a tool body. If you must, open it on its own governed run (`plugin.start_run(...)` and `plugin.governed_options(...)`). That run is a separate root run under its own agent identity, not a narrowed child of the outer run, so register and scope that agent explicitly.

## Settings

Arguments of `WatchlightClaudeAgentSDKPlugin(...)`, and the environment variables the plugin reads. Where both exist, the argument wins.

| Argument | Variable | What it sets |
|---|---|---|
| `governance` | | The backend that decides: `InProcessClient(...)` for the Developer Edition. When it is given, `apdp_url` and `apdp_api_key` are not used. |
| `apdp_url` | | Enterprise: the server's URL. The default is `http://localhost:8081`. |
| `apdp_api_key` | | Enterprise: a key for the server. When it is not given, the default credential is loaded (see below). Never put a key in source. |
| `connect_proxy_url` | `WATCHLIGHT_PROXY_URL` | Enterprise: the Watchlight proxy for governed egress. When it is set, a run starts only if governed egress is set up. |
| `application_id` | `WATCHLIGHT_APPLICATION_ID` | Enterprise: the AI application every run belongs to. `start_run(application_id=...)` sets it for one run. See [Attributing runs to an AI application](#attributing-runs-to-an-ai-application). |
| `default_subagent_scope` | `WATCHLIGHT_DEFAULT_SUBAGENT_SCOPE` | The scope requested for a sub-agent whose `Task` / `Agent` call names no tools. The variable holds a JSON object. Empty by default. See [Sub-agents](#sub-agents). |
| `child_intent_category` | | The intent category declared for a sub-agent. When it is not set, a sub-agent spawned by a sub-agent gets its spawner's derived category, and any other sub-agent gets `custom:delegated_task`. A requested scope with exactly one `allowed_intents` entry names the category instead. |
| `intent_enforcement_mode` | `WATCHLIGHT_INTENT_ENFORCEMENT_MODE` | `brownfield` (the default) or `greenfield`. In `greenfield`, `plugin.synthetic_tools()` returns the `watchlight.declare_intent` tool definition, and the gate handles a call of that tool as an intent declaration by the acting run instead of authorizing it. To refuse every action until the run declares, load the greenfield sample policy, `watchlight_core.greenfield_require_declared_policy()`; see [Require a declared intent (greenfield)](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/integrations.md#require-a-declared-intent-greenfield). |
| `tenant_id` | | A tenant id the plugin puts in the session metadata and on the events it translates. |
| `log_decisions` | | `True` (the default) logs the governance mode of each run that opens. |
| | `WATCHLIGHT_PLAN_GOVERNANCE_MODE` | `degrade` lets a run start without a constraint manifest. For development only. |

`start_run(agent_slug, goal_id=None, max_actions=None, ttl_seconds=3600, application_id=None)` opens a run.

With no `apdp_api_key=` and no `governance=` backend, the plugin loads the default Watchlight credential (`Credential.from_default()`): AWS Secrets Manager when `WATCHLIGHT_CREDENTIAL_AWS_SECRET_ID` is set, then `WATCHLIGHT_PLUGIN_TOKEN` with `WATCHLIGHT_TENANT_ID`, then the credential file (`WATCHLIGHT_CREDENTIAL_FILE`, else `/etc/watchlight/plugin.cred`). A credential that is present but cannot be loaded (a malformed token, or a corrupt or unreadable credential file, including one at the default path) raises `CredentialNotFound` when the plugin is built, before any request; it never falls back to no credential. Only when no credential source exists at all does the plugin send no credential, and the server refuses the run. Never put a key in source.

The other settings of the SDK, such as the credential file and the log format, are listed in the [SDK README](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-core/README.md#settings).

## Errors

Branch on the error class, not on the message text.

| Error | Meaning |
|---|---|
| `AgentNotRegistered` | `start_run` could not resolve the agent slug to a registered agent. |
| `GovernanceUnavailable` | The backend did not open the run or could not be reached, it issued no constraint manifest, or governed egress could not be set up. Do not proceed. A licence refusal, a server error and no answer raise this error, not `AgentNotRegistered`. So does a credential the server does not accept (401) when the agent is looked up; a lookup the server forbids (403) raises `AgentNotRegistered`. |
| `SidecarRunActive` | Another run in this process owns the egress proxy. A kind of `GovernanceUnavailable`. |
| `UngovernableSession` | `governed_options` or `governed_query` refused a session before it started: its options or settings would run Claude Code without the Watchlight gate. `watch_messages` raises it for a run whose session was not built with `governed_options`. A kind of `GovernanceUnavailable`. |
| `GovernanceBypassDetected` | The session watcher saw a session that started without Watchlight's hooks, or a tool result for a call the gate did not decide. The session was ended and the run terminated. A kind of `GovernanceUnavailable`. |
| `CredentialNotFound` | A configured credential could not be loaded when the plugin was built. |
| `ValueError` | An `application_id` that is not a UUID. |
| `TypeError` | `governed_options` was given options that are neither a `ClaudeAgentOptions` nor a dict. |

All of these except `CredentialNotFound`, `ValueError` and `TypeError` are `WatchlightError`s from `watchlight_core`.

A tool call the gate refuses does not raise in your code. The hook answers `deny` with a short reason, for example `Denied by Watchlight policy.` The policy's own reason is not in that answer.

## Moving to Watchlight Beacon (Enterprise)

The Developer Edition decides with the engine inside your process. Watchlight Beacon is the Enterprise server. Your agent and your plugin calls stay the same. You change the backend:

```python
plugin = WatchlightClaudeAgentSDKPlugin(apdp_url="https://watchlight.your-company.example")
```

The plugin credential comes from your secret store or the environment, never from source code. What changes when you move (configuration, identity, agent ids, lineage and the features the Developer Edition refuses) is described once, in the SDK README: [Moving to Watchlight Beacon (Enterprise)](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-core/README.md#moving-to-watchlight-beacon-enterprise).

## Running a session

### Your own tools

Give the agent your own tools through an MCP server. The SDK's in-process server needs no separate process:

```python
from claude_agent_sdk import ClaudeAgentOptions, create_sdk_mcp_server, tool

@tool("lookup_order", "Look up an order by id", {"order_id": str})
async def lookup_order(args):
    return {"content": [{"type": "text", "text": f"order {args['order_id']}: shipped"}]}

orders = create_sdk_mcp_server(name="orders", tools=[lookup_order])

options = ClaudeAgentOptions(
    mcp_servers={"orders": orders},
    # In the default permission mode a Watchlight allow never widens your
    # configuration, so allow the tool here too.
    allowed_tools=["mcp__orders__lookup_order"],
)
```

Pass these options to `plugin.governed_query(handle, prompt=..., options=options)`. Each call is authorized as action `execute` on resource `mcp__orders__lookup_order`, so a policy names that resource. The same holds for a stdio or HTTP MCP server. A host tool that is not served through MCP is not classified and is refused (`unclassified_tool`).

### Sub-agents

Sub-agents must be registered Watchlight agents (the `subagent_type` of the `Task` call is resolved to a registered agent). Their requested scope comes from `default_subagent_scope=` (or `WATCHLIGHT_DEFAULT_SUBAGENT_SCOPE`); when that is empty the sub-agent starts with no tools and its first tool call is denied.

### Attributing runs to an AI application

Every governed run can be attributed to the AI application the agent belongs to. Pass `application_id="<application UUID>"` to `WatchlightClaudeAgentSDKPlugin(...)`, or per run to `start_run(...)`, or set `WATCHLIGHT_APPLICATION_ID` in the environment — an explicit argument wins over the env var. The id is sent on session create and bound to the run credential and to every sub-agent the run spawns; the server refuses the session if the agent is not a member of that application. An agent in exactly one application needs nothing here. The id is explicit configuration, never inferred from prompts or names, and it is an Enterprise feature: the in-process Developer Edition engine refuses it.

## Learn more

- **Documentation:** https://docs.watchlight.ai/de
- **Developer Edition** and **Enterprise:** https://watchlight.ai

## License

Apache-2.0.

## Trademarks

This is an independent integration built by Watchlight AI. It is not affiliated with, endorsed by or sponsored by Anthropic. Claude, Claude Code, the Claude Agent SDK and other product names in this README belong to their respective owners. They are used only to describe compatibility.
