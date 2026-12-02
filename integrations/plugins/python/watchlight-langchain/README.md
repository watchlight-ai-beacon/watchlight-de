# watchlight-langchain

Watchlight authorization for LangChain `create_agent` tool calls and model calls, fail-closed.

`watchlight-langchain` puts a Watchlight authorization decision in front of every tool call your LangChain v1 agent makes, so each one is allowed or denied *before* it runs, and checks every model call before its provider request is sent. It is a drop-in `create_governed_agent(...)` factory built on the LangChain `AgentMiddleware` protocol, with no changes to your tool code. The decisions are made by the Developer Edition engine inside your process, or by Watchlight Beacon (Enterprise).

> **Independent third-party plugin.** This is an independent integration built by Watchlight AI. It is **not affiliated with, endorsed by, or sponsored by** LangChain. `LangChain`, `LangGraph`, and related names are trademarks of LangChain, used here nominatively only to describe compatibility.

**Two limits to know first.**

- **One governed root run at a time in a process**, unless each is declared with `root_run()`. A second governed agent invoked while a run is live, for example from a tool body, is refused with `NestedRunEscapedError` before its first model call. A server that handles one request per run wraps each request:

  ```python
  from watchlight_langchain import root_run

  async with root_run():
      result = await agent.ainvoke(request)
  ```

- **One run per process can send its egress through the Watchlight proxy.** With `WATCHLIGHT_PROXY_URL` set, a second run that would use the proxy while one is open is refused with `SidecarRunActive`. Run one agent process per concurrent proxied run.

## Install

```bash
pip install watchlight-langchain "watchlight-engine>=0.2.5,<0.3"
```

`watchlight-engine` is the compiled Developer Edition engine that `InProcessClient` uses. The plugin needs Python 3.10 or later, `langchain` 1.4.5 or later (below 2) and `watchlight-agent-sdk` 0.12; `pip` installs both with it. The quickstart model needs `langchain-anthropic` and `ANTHROPIC_API_KEY`.

## Quickstart

Swap `create_agent` for `create_governed_agent`, name the agent with `agent_slug`, and give the plugin a backend. Your tool code and the model loop do not change.

```python
import asyncio
from watchlight_core import InProcessClient
from watchlight_langchain import WatchlightLangChainPlugin, create_governed_agent

# A tool call is decided as Action::"execute" on Resource::"<tool name>". This policy lets the agent search and nothing else.
POLICIES = [{"name": "search-only", "code": 'permit(principal is Agent, action == Action::"execute", resource == Resource::"search_web") when { principal.name == "research-agent" };'}]
plugin = WatchlightLangChainPlugin(governance=InProcessClient(POLICIES))  # decisions are made in-process, with no network
agent = create_governed_agent("anthropic:claude-sonnet-5-5", [search_web, send_email], agent_slug="research-agent", plugin=plugin)
result = asyncio.run(agent.ainvoke({"messages": [{"role": "user", "content": "Find the Q3 filings and email them."}]}))
for message in result["messages"]:
    if message.type == "tool": print(message.name, message.status, message.content)
```

Here `search_web` and `send_email` are your own tools. When the model calls both, the output is:

```text
search_web success <what your search_web returned>
send_email error Watchlight refused this action. The tool did not run.
```

The `send_email` call is refused: the model gets that error in place of the tool's result, and the tool never runs. The quickstart also writes the run's events to `.watchlight/audit.jsonl` in the current directory: the run's start and completion, one event per model call (it names the model; its `method` and `path` are empty, and a refused model call carries `response_status` 403), and one event per tool call with its decision. No argument value and no prompt text is written or sent: a decision sees the argument names, count and types only.

## Which Watchlight package for my agent

| Your agent | Package |
|---|---|
| LangChain v1 `create_agent` | `watchlight-langchain` (this package) |
| A LangGraph graph you build yourself (`StateGraph`, `ToolNode`) | `watchlight-langgraph` |
| DeepAgents `create_deep_agent` | `watchlight-deepagents` |

Use one of them per process: see [Two Watchlight plugins in one process](#two-watchlight-plugins-in-one-process).

## What is and is not enforced

Enforced:

- **Every tool call is decided before it runs**, as `Action::"execute"` on `Resource::"<exact tool name>"`. An Allow runs the call once. A Deny, a backend that cannot be reached and a decision that takes longer than 30 seconds each give the model the error `Watchlight refused this action. The tool did not run.`, and the tool never runs.
- **An action that needs human approval is refused.** This agent cannot pause for an approval yet, so the model gets `Watchlight: this action needs human approval, which this agent does not support yet. The tool did not run. Do not retry it.` The event records the decision as `needs_approval`, not as a denial.
- **A run opens before the first model call and closes on every exit**: completion, an exception, a cancel, a recursion limit, a stream you stop reading, on the agent or a copy of it (`with_config`, `with_retry`). A run paused at an interrupt stays open for its resume for at most its TTL (`ttl_seconds`, one hour by default). Never resumed, it is closed as failed; a resume after the TTL, from another thread, or in another process is refused with `RunNotOpen` before anything runs. If you read the agent with `astream` and stop at the interrupt, close the stream (`await stream.aclose()`) before you resume: while the old stream is still open, its invocation still holds the run, and the resume is refused with `RunNotOpen`.
- **Only the async runtime is governed.** `invoke`, `stream`, `batch` and a synchronous resume are refused with `GovernanceUnavailable` before any model call. Use `await agent.ainvoke(...)` or `agent.astream(...)`, or `asyncio.run(...)` from synchronous code.
- **While a run is live, a tool start or a tool-binding provider request that no governed call authorized is refused** (`UngovernedToolCall`, `UnmarkedToolBindingRefused`), and a quarantined run stops before its next model call.

Not enforced:

- Code inside a tool body runs as written once the call is allowed. Egress from it is governed only through the Watchlight proxy.
- The goal (`goal_id=`) is checked by the server: the Developer Edition engine does not model goals.
- Sub-agents are not supported in this version. A governed agent started from inside a governed run is refused (see the first section).
- **Handoffs** are governed only as the tool call that returns the `Command` (for example `Command(goto=..., graph=Command.PARENT)`): that call is decided like any other, and the run closes, as completed, when the handoff leaves the agent. Whatever runs after the handoff is not governed by this run. To govern a delegated agent, use `plugin.subagent` (planned for the next version) or build the multi-agent graph with `watchlight-langgraph`.
- A model call that your own middleware makes directly (calling `request.model` itself instead of passing the request on) does not go through the gate. A plain-chat call made that way is not recorded; one that binds a tool or a provider-hosted tool is refused with `UngovernedModelCall` before it is sent.

## Using your own middleware

Pass your middleware with `middleware=[...]`. The factory places the Watchlight lifecycle middleware first and the Watchlight gate last, around yours:

```text
[watchlight_lifecycle, *your_middleware, watchlight_gate]
```

The gate holds the innermost tool and model wraps, so it decides on the call your middleware pass on, and nothing can change the call after its decision. A retry middleware of yours gets one decision per attempt. The Watchlight middleware cannot be built or passed by hand in this version.

## Two Watchlight plugins in one process

`watchlight-langchain`, `watchlight-langgraph` and `watchlight-deepagents` each govern LangChain tool calls process-wide while a run is live. While a run of one is live, a root run of another is refused with `OtherPluginGoverns` before it opens. A run that has ended does not block.

## Intent (greenfield)

With `intent_enforcement_mode="greenfield"` (or `WATCHLIGHT_INTENT_ENFORCEMENT_MODE=greenfield`) the agent is given a `watchlight.declare_intent` tool. A declaration sets the run's objective and intent category for every later decision. It can only narrow: the goal is set in code with `goal_id=` when the run opens, no tool argument changes it, and the server refuses an action whose declared category the goal does not allow.

## Provider-hosted tools

A provider can run a tool on its own servers inside a model call (web search, code execution, a remote MCP server). Every hosted tool on a governed model call is decided on the request the provider SDK sends, and a refused one is never sent; the refusal is written to the run's events. A chat model class the plugin does not know is refused unless you list it in `allowed_model_classes=` (as plain chat only). The SDK README describes [provider-hosted tools](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-core/README.md) in full.

## Settings

`create_governed_agent(model, tools, ...)` takes the arguments of `create_agent` and these:

| Argument | What it sets |
|---|---|
| `agent_slug` | Required. The registered slug of the agent. Configuration only, never taken from a prompt. |
| `plugin` | The `WatchlightLangChainPlugin` to use. Without it, the factory calls `WatchlightLangChainPlugin.from_env()`. |
| `middleware` | Your own middleware, placed between the Watchlight middleware. |
| `goal_id` | The run's goal, set in code. |
| `ttl_seconds` | The session TTL, and how long a paused run waits for its resume. Default 3600. |

`WatchlightLangChainPlugin(...)` takes `governance=` (a backend such as `InProcessClient`), or `apdp_url=` for the Enterprise server, and:

| Argument | What it sets |
|---|---|
| `registered_mcp_servers` | Remote MCP servers a model call may enable: `{"<server URL>": "<name>"}`. Policy sees a server as `Resource::"mcp://<name>/"`. |
| `allowed_model_classes` | Chat model classes a governed run may use beyond the supported ones: `["package.module:ClassName"]`. A malformed entry raises `ValueError` when the plugin is built. |
| `intent_enforcement_mode` | `brownfield` (the default) or `greenfield`. |
| `application_id` | The AI application the runs belong to (Enterprise). |

It reads these variables:

| Variable | What it sets |
|---|---|
| `WATCHLIGHT_APDP_URL` | Enterprise: the server URL. `from_env()` requires it and raises `GovernanceUnavailable` when it is not set. |
| `WATCHLIGHT_TENANT_ID` | Enterprise: the tenant, read by `from_env()`. |
| `WATCHLIGHT_PLUGIN_TOKEN` | Enterprise: the plugin credential. |
| `WATCHLIGHT_PROXY_URL` | The Watchlight proxy that egress goes through. The same as `connect_proxy_url=`. |
| `WATCHLIGHT_APPLICATION_ID` | The AI application the runs belong to. An explicit argument wins. |
| `WATCHLIGHT_INTENT_ENFORCEMENT_MODE` | `brownfield` or `greenfield`. |

## Errors

A refused tool call is not an exception: the model gets an error tool message and the tool never runs. The errors below are raised to your code. Branch on the error class, not on the message text.

| Error | Meaning |
|---|---|
| `GovernanceUnavailable` | A governed run could not be opened or kept: `from_env()` without `WATCHLIGHT_APDP_URL`, a backend that did not open the run, a synchronous `invoke`, `stream` or `batch`, or Watchlight middleware used outside `create_governed_agent`. |
| `RunNotOpen` | A hook found no open run: the run was closed, its pause expired, or it was opened on another thread or in another process. A kind of `GovernanceUnavailable`. |
| `AgentNotRegistered` | The agent's slug is not registered. |
| `SidecarRunActive` | Another run in this process owns the egress proxy. A kind of `GovernanceUnavailable`. |
| `NestedRunEscapedError` | A governed agent tried to open a root while a governed run was live, without `root_run()`. |
| `OtherPluginGoverns` | Another LangChain-governing Watchlight plugin has a run live in this process. A kind of `GovernanceUnavailable`. |
| `UngovernedModelCall`, `UngovernedToolCall` | A model or tool call that no governed agent authorized was refused. |
| `HostedToolRefused`, `UnknownModelClassRefused`, `UnmarkedToolBindingRefused` | A model call or provider request was refused before it was sent. |
| `AgentQuarantinedError` | The backend quarantined the run, and the agent stops. |

## Moving to Watchlight Beacon (Enterprise)

The Developer Edition decides with the engine inside your process. Watchlight Beacon is the Enterprise server. Your agent code stays the same: set `WATCHLIGHT_APDP_URL`, a credential (`WATCHLIGHT_PLUGIN_TOKEN`) and, in a multi-tenant deployment, `WATCHLIGHT_TENANT_ID`, and leave out `plugin=`, so the factory builds the plugin with `WatchlightLangChainPlugin.from_env()`. What changes when you move is described in the SDK README: [Moving to Watchlight Beacon (Enterprise)](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-core/README.md#moving-to-watchlight-beacon-enterprise).

## Links

- Documentation: https://docs.watchlight.ai/de
- Source and issues: https://github.com/watchlight-ai-beacon/watchlight-de
- Website: https://watchlight.ai

## License

Apache-2.0

## Trademarks

LangChain, LangGraph and other product names in this README belong to their respective owners. They are used only to describe compatibility. This plugin is not affiliated with, endorsed by or sponsored by them.
