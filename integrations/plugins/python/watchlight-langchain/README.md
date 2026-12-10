# watchlight-langchain

Watchlight authorization for LangChain `create_agent` tool calls and model calls, fail-closed.

`watchlight-langchain` puts a Watchlight authorization decision in front of every tool call your LangChain v1 agent makes, so each one is allowed or denied *before* it runs, and checks every model call before its provider request is sent. It is a drop-in `create_governed_agent(...)` factory built on the LangChain `AgentMiddleware` protocol, with no changes to your tool code. The decisions are made by the Developer Edition engine inside your process, or by Watchlight Beacon (Enterprise).

> **Independent third-party plugin.** This is an independent integration built by Watchlight AI. It is **not affiliated with, endorsed by, or sponsored by** LangChain. `LangChain`, `LangGraph`, and related names are trademarks of LangChain, used here nominatively only to describe compatibility.

**Two limits to know first.**

- **One governed root run at a time in a process**, unless each is declared with `root_run()`. A second governed agent invoked while a run is live, for example from a tool body, is refused with `NestedRunEscapedError` before its first model call. To run an agent from your agent, make it a governed [sub-agent](#sub-agents). With Watchlight Beacon (Enterprise), a server that handles one request per run wraps each request:

  ```python
  from watchlight_langchain import root_run

  async with root_run():
      result = await agent.ainvoke(request)
  ```

  `root_run()` needs Watchlight Beacon (Enterprise). The Developer Edition engine refuses a declared root with `DeclaredRootRefused` before anything runs. With the Developer Edition, run one governed root run per process.

- **One run per process can send its egress through the Watchlight proxy.** With `WATCHLIGHT_PROXY_URL` set, a second run that would use the proxy while one is open is refused with `SidecarRunActive`. Run one agent process per concurrent proxied run.

## Install

```bash
pip install watchlight-langchain "watchlight-engine>=0.2.5,<0.3"
```

`watchlight-engine` is the compiled Developer Edition engine that `InProcessClient` uses. The plugin needs Python 3.10 or later, `langchain` 1.4.5 or later (below 2) and `watchlight-agent-sdk` 0.12.7 or later (below 0.13); `pip` installs both with it. The quickstart model needs `langchain-anthropic` and `ANTHROPIC_API_KEY`.

## Quickstart

Swap `create_agent` for `create_governed_agent`, name the agent with `agent_slug`, and give the plugin a backend. Your tool code and the model loop do not change.

First, the two tools. These stand in for your own; any LangChain tool works:

```python
from langchain_core.tools import tool

@tool
def search_web(query: str) -> str:
    """Search the web."""
    return f"results for {query}"

@tool
def send_email(to: str, body: str) -> str:
    """Send an email."""
    return f"sent to {to}"
```

Then the governed agent, in the same file:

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

When the model calls both tools, searching for `Q3 filings`, the output is:

```text
search_web success results for Q3 filings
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
- **An action that needs human approval is refused.** This agent cannot pause for an approval yet, so the model gets `Watchlight: this action needs human approval, which this agent does not support yet. The tool did not run. Do not retry it.` The event records the decision as `needs_approval`, not as a denial. With `InProcessClient`, which has no approver, such a call is a Deny with `refusal` `approval_unavailable`: the model gets the same approval message, the tool does not run, the run continues, and the event records the decision as `Deny` with `metadata.refused` `approval_unavailable`.
- **A run opens before the first model call and closes on every exit**: completion, an exception, a cancel, a recursion limit, a stream you stop reading, on the agent or a copy of it (`with_config`, `with_retry`). A run paused at an interrupt stays open for its resume for at most its TTL (`ttl_seconds`, one hour by default). Never resumed, it is closed as failed; a resume after the TTL, from another thread, or in another process is refused with `RunNotOpen` before anything runs. If you read the agent with `astream` and stop at the interrupt, close the stream (`await stream.aclose()`) before you resume: while the old stream is still open, its invocation still holds the run, and the resume is refused with `RunNotOpen`.
- **Only the async runtime is governed.** `invoke`, `stream`, `batch` and a synchronous resume are refused with `GovernanceUnavailable` before any model call. Use `await agent.ainvoke(...)` or `agent.astream(...)`, or `asyncio.run(...)` from synchronous code.
- **While a run is live, a tool start or a tool-binding provider request that no governed call authorized is refused** (`UngovernedToolCall`, `UnmarkedToolBindingRefused`), and a quarantined run stops before its next model call.

Not enforced:

- Code inside a tool body runs as written once the call is allowed. Egress from it is governed only through the Watchlight proxy.
- The goal (`goal_id=`) is checked by the server: the Developer Edition engine does not model goals.
- A governed agent started from inside a governed run is refused (see the first section) unless it is a governed [sub-agent](#sub-agents).
- **Handoffs** are governed only as the tool call that returns the `Command` (for example `Command(goto=..., graph=Command.PARENT)`): that call is decided like any other, and the run closes, as completed, when the handoff leaves the agent. Whatever runs after the handoff is not governed by this run. To govern a delegated agent, use a [sub-agent](#sub-agents) or build the multi-agent graph with `watchlight-langgraph`.
- A model call that your own middleware makes directly (calling `request.model` itself instead of passing the request on) does not go through the gate. A plain-chat call made that way is not recorded; one that binds a tool or a provider-hosted tool is refused with `UngovernedModelCall` before it is sent.

## Sub-agents

A sub-agent is an agent your agent calls as a tool. Build it with `create_governed_subagent`, turn it into a tool with `plugin.subagent`, and give the tool to the parent:

```python
from watchlight_core import RequestedScope
from watchlight_langchain import create_governed_subagent

researcher = create_governed_subagent("anthropic:claude-sonnet-5-5", [search_web], plugin=plugin)
research = plugin.subagent(
    researcher,
    name="research",
    description="Research one question on the web and answer in one paragraph.",
    agent_slug="research-subagent",
    scope=RequestedScope(allowed_tools=["search_web"]),
)
agent = create_governed_agent("anthropic:claude-sonnet-5-5", [send_email], subagents=[research], agent_slug="research-agent", plugin=plugin)
```

**A quarantine, terminate, revoke or sever decision in a sub-agent ends the whole tree, the parent included,** even when a middleware inside the sub-agent catches the error. The sub-agent's run closes, the decision's exception (`AgentQuarantinedError`, `ExecutionTerminatedError`, `AgentRevokedError` or `SubtreeSeveredError`) is raised from the parent's `ainvoke` instead of being returned to the parent model, the parent's run closes, and any sub-agent still running beside it is stopped. The record names the sub-agent the decision came from. A tree that one of these decisions reached is no longer trusted, so the parent does not go on with the sub-agent's output or try another route to the same goal.

How a sub-agent is governed:

- **Built governed.** `plugin.subagent` accepts only a graph from `create_governed_subagent` built for the same plugin. A plain `create_agent` graph, a `create_governed_agent` agent, a runnable or a factory is refused with `GovernanceUnavailable`, and so is a sub-agent with a `checkpointer`, `interrupt_before`, `interrupt_after` or a `HumanInTheLoopMiddleware`. Invoked directly, a sub-agent graph is refused before its first model call: it runs only from its tool.
- **Each call is a spawn the server decides.** The sub-agent runs as `agent_slug` with `scope`, which the server accepts only when it is within the parent's own; it is never widened or shortened. A refused spawn never runs the sub-agent: no model call, no tool call. There is no separate `Action::"execute"` decision on the sub-agent tool. The sub-agent then calls only the tools its scope names, each decided as the sub-agent.
- **`scope` is required.** `RequestedScope()` grants nothing. `allowed_tools` may name only tools the sub-agent has. A sub-agent that holds a sub-agent tool of its own must name that tool in `allowed_tools` and give it a scope within its own, with a smaller `max_depth`. A named `time_budget_seconds` above what the parent or the tenant allows is refused, never shortened.
- **Always timed.** Every sub-agent runs under a timer in your process, set to the nearer of its granted budget and its granted deadline. When the grant names neither, the timer is the plugin's `subagent_timeout_seconds` (600 by default). That setting is a ceiling in your process only, never sent as a named budget. A sub-agent still running when its timer ends is stopped. A grant whose deadline has already passed, or whose budget or deadline cannot be read, refuses the spawn before the sub-agent runs.
- **Isolated.** The tool takes one string, `request` (at most 32 KiB), which is the sub-agent's only message. The sub-agent starts from empty state and sees nothing of the parent's conversation. It runs as a graph of its own: it gets the parent's callbacks, so your tracing shows it under the parent, and nothing else of the parent's config (no `configurable` keys, thread, checkpoint, store, tags or metadata). The tool returns the text of the sub-agent's last answer, or `Watchlight: the sub-agent finished without a text answer.`; the sub-agent's state never reaches the parent's.
- **Intent from configuration.** The sub-agent's objective is the tool's `description`, never the request text. Its intent category is `child_intent=`, else the one category the scope's `allowed_intents` pins, else the plugin's `child_intent_category=`, else the parent's. A `child_intent=` that differs from the pinned category is refused when the tool is built.
- **Fixed messages.** The parent model gets one of these, with `<name>` the tool name, and never a reason from the server or the sub-agent:

  | Case | Message |
  |---|---|
  | The spawn was refused | `Watchlight: the sub-agent '<name>' was not started. Do not retry it.` |
  | The spawn needs approval | `Watchlight: starting this sub-agent needs human approval, which this agent does not support yet. The sub-agent did not run. Do not retry it.` |
  | The sub-agent stopped for human input | `Watchlight: the sub-agent '<name>' asked for human input, which a sub-agent does not support yet. It was stopped. Do not retry it.` |
  | The sub-agent failed or ran out of time | `Watchlight: the sub-agent '<name>' did not complete. Its result is not available.` |

  At a spawn, the server cannot yet signal that an approval is needed in a way this plugin can read for certain, so a spawn that needs approval may be recorded as a Deny with the first message. Either way the sub-agent does not run.

  A sub-agent that stops for human input (an `interrupt`) is closed as failed, and the parent goes on. A handoff, a drain or a cancel in a sub-agent closes it and reaches the parent as it would from a tool.
- Parallel tool calls each spawn their own sub-agent. Two tools with one name in one agent are refused when the agent is built.

## Using your own middleware

Pass your middleware with `middleware=[...]`. The factory places the Watchlight lifecycle middleware first and the Watchlight gate last, around yours:

```text
[watchlight_lifecycle, *your_middleware, watchlight_gate]
```

The gate holds the innermost tool and model wraps, so it decides on the call your middleware pass on, and nothing can change the call after its decision. A retry middleware of yours gets one decision per attempt. The Watchlight middleware cannot be built or passed by hand in this version.

## Two Watchlight plugins in one process

`watchlight-langchain`, `watchlight-langgraph` and `watchlight-deepagents` each govern LangChain tool calls process-wide while a run is live. While a run of one is live, a root run of another is refused with `OtherPluginGoverns` before it opens. A run that has ended does not block.

## Intent (greenfield)

With `intent_enforcement_mode="greenfield"` (or `WATCHLIGHT_INTENT_ENFORCEMENT_MODE=greenfield`) the agent is given the `watchlight.declare_intent` tool. The model sees it as `watchlight_declare_intent`, because the Anthropic and OpenAI tool lists accept only letters, digits, `_` and `-` in a tool name. A tool of your own with that name is refused when the agent is built, as two tools with one name are.

A declaration sets the run's objective and intent category, and the plugin sends them with every later decision of the run. It can only narrow: the goal is set in code with `goal_id=` when the run opens, no tool argument changes it, and the server refuses an action whose declared category the goal does not allow.

What greenfield changes is the tool the agent is given. Each tool call is still decided by the backend:

- **Developer Edition (`InProcessClient`).** Your Cedar policies, and for a sub-agent the scope its spawn granted, decide each tool call. Unless a policy reads the declaration, a call that a policy permits runs with no declaration, and a call that no policy permits is refused with one. To require a declaration, add the greenfield sample policy below.
- **Enterprise.** The policy service decides whether a call made without a declared intent is refused. That is set on the server, not by this argument.

The mode must be `brownfield` or `greenfield`, in any case. Any other value, such as `greenfeild`, raises `ValueError` when the plugin is built, naming the accepted values. The same holds for `WATCHLIGHT_INTENT_ENFORCEMENT_MODE`; an unset or empty variable means `brownfield`.

Greenfield gives the agent the tool; your policies decide whether a call needs a declaration first. Every decision carries `context.execution.intent_provenance` (`declared` once the run has declared, else `absent`; the Developer Edition produces only these two) and `context.execution.intent_declared`. To refuse every action until the run has declared its intent, add the greenfield sample policy next to your permits. `greenfield_require_declared_policy()` returns its text:

```python
from watchlight_core import greenfield_require_declared_policy

GREENFIELD = {"name": "greenfield-require-declared-intent", "code": greenfield_require_declared_policy()}
plugin = WatchlightLangChainPlugin(governance=InProcessClient([*POLICIES, GREENFIELD]), intent_enforcement_mode="greenfield")
```

The sample, what it leaves alone and what each backend sets are in [Require a declared intent (greenfield)](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/integrations.md#require-a-declared-intent-greenfield). It refuses every governed sub-agent's tool calls, on both backends, because a sub-agent's provenance is never `declared`. A call made before the declaration gets `Watchlight refused this action. The tool did not run.`; after the agent calls `watchlight.declare_intent`, the same call runs. The recipe [`greenfield_declared_intent.py`](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/langchain/greenfield_declared_intent.py) runs it end to end.

## Provider-hosted tools

A provider can run a tool on its own servers inside a model call (web search, code execution, a remote MCP server). Every hosted tool on a governed model call is decided on the request the provider SDK sends, and a refused one is never sent; the refusal is written to the run's events. A chat model class the plugin does not know is refused unless you list it in `allowed_model_classes=` (as plain chat only). The SDK README describes [provider-hosted tools](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-core/README.md) in full.

**Conformance.** To run the conformance suite against this plugin (`watchlight-conformance watchlight_langchain`), the hosted-tool check sends its probe through whichever supported provider SDK is installed (`anthropic`, `openai` or `google-genai`, tried in that order), so install any one of them with the plugin and `watchlight-agent-sdk-testing`. With none installed the check fails, never skips.

## Settings

`create_governed_agent(model, tools, ...)` takes the arguments of `create_agent` and these:

| Argument | What it sets |
|---|---|
| `agent_slug` | Required. The registered slug of the agent. Configuration only, never taken from a prompt. |
| `plugin` | The `WatchlightLangChainPlugin` to use. Without it, the factory calls `WatchlightLangChainPlugin.from_env()`. |
| `middleware` | Your own middleware, placed between the Watchlight middleware. |
| `subagents` | Governed sub-agents: tools from `plugin.subagent`, or mappings of its keyword arguments. |
| `goal_id` | The run's goal, set in code. |
| `ttl_seconds` | The session TTL, and how long a paused run waits for its resume. Default 3600. |

`WatchlightLangChainPlugin(...)` needs a backend, and takes it from the first of these that is set:

1. `governance=`: a backend object, such as `InProcessClient(policies)` for the Developer Edition engine in your process.
2. `apdp_url=`: the Enterprise server URL.
3. `WATCHLIGHT_APDP_URL`: the Enterprise server URL, from the environment.

With none of them, building the plugin raises `BackendNotConfigured`, a configuration error (a `WatchlightContractError` and a `ValueError`), and nothing is contacted:

```python
from watchlight_langchain import WatchlightLangChainPlugin

WatchlightLangChainPlugin()
# watchlight_langchain.plugin.BackendNotConfigured: WatchlightLangChainPlugin needs a governance backend, and none is configured. ...
```

The message names `InProcessClient` for the Developer Edition and the variables for Enterprise. A credential such as `WATCHLIGHT_PLUGIN_TOKEN` without a server URL is not a backend. It also takes:

| Argument | What it sets |
|---|---|
| `registered_mcp_servers` | Remote MCP servers a model call may enable: `{"<server URL>": "<name>"}`. Policy sees a server as `Resource::"mcp://<name>/"`. |
| `allowed_model_classes` | Chat model classes a governed run may use beyond the supported ones: `["package.module:ClassName"]`. A malformed entry raises `ValueError` when the plugin is built. |
| `intent_enforcement_mode` | `brownfield` (the default) or `greenfield`. Any other value raises `ValueError`. See [Intent (greenfield)](#intent-greenfield). |
| `application_id` | The AI application the runs belong to (Enterprise). |
| `child_intent_category` | The intent category of a sub-agent whose `plugin.subagent` names none and whose scope pins none. |
| `subagent_timeout_seconds` | The timer of a sub-agent whose grant names no budget and no deadline. Default 600; below 1 raises `ValueError`. Never sent to the server. |
| `otlp_exporter` | A `WatchlightOtlpExporter` that exports the runs' events to OpenTelemetry. Default `None`: the exporter built from the `WL_OTLP_*` variables, off unless they are set. Anything else raises `TypeError`. See [OpenTelemetry export](#opentelemetry-export). |

`plugin.subagent(agent, ...)` takes `name` (the tool name), `description` (what the model reads and the sub-agent's objective), `agent_slug` (the registered agent it runs as), `scope` (required) and `child_intent` (its intent category).

It reads these variables:

| Variable | What it sets |
|---|---|
| `WATCHLIGHT_APDP_URL` | Enterprise: the server URL. The constructor uses it when neither `governance=` nor `apdp_url=` is passed. `from_env()` requires it and raises `BackendNotConfigured` without it. Either raises `GovernanceUnavailable` when no backend is set. |
| `WATCHLIGHT_TENANT_ID` | Enterprise: the tenant, read by `from_env()`. Required with `WATCHLIGHT_PLUGIN_TOKEN`. |
| `WATCHLIGHT_PLUGIN_TOKEN` | Enterprise: the plugin credential. |
| `WATCHLIGHT_PROXY_URL` | The Watchlight proxy that egress goes through. The same as `connect_proxy_url=`. |
| `WATCHLIGHT_APPLICATION_ID` | The AI application the runs belong to. An explicit argument wins. |
| `WATCHLIGHT_INTENT_ENFORCEMENT_MODE` | `brownfield` or `greenfield`. Any other value raises `ValueError` when the plugin is built. |
| `WL_OTLP_*` | OpenTelemetry export. See [OpenTelemetry export](#opentelemetry-export). |

## OpenTelemetry export

The plugin can export what its governed runs record to any OTLP/HTTP receiver:
an OpenTelemetry Collector, an observability backend, or a SIEM that accepts
OTLP. Export is off by default; while it is off, OpenTelemetry is never
imported. It is telemetry the agent's process reports about itself. With
Watchlight Enterprise, the server's lineage is the authoritative record. In
the Developer Edition the record is `.watchlight/audit.jsonl`, which is not
signed.

```bash
pip install "watchlight-langchain[otlp]"
```

### Turn it on from the environment

```bash
export WL_OTLP_PROFILE=standard
export WL_OTLP_ENDPOINT=https://otel-collector.example.com:4318
export WL_OTLP_HEADERS="x-api-key=<your receiver key>"   # if the receiver needs one
```

Nothing changes in your code. These two variables are enough: every event the
plugin publishes for a run (the run's start and end, each tool call, each model
call, each sub-agent's start and end, a quarantine) is exported once the
backend accepted it.

- `WL_OTLP_PROFILE`: `off` (the default), `metrics`, `standard` or `governance`.
- `WL_OTLP_ENDPOINT`: the receiver's base URL, `http://` or `https://`, with no
  credentials, query or fragment. Each signal goes to its standard path under
  it (`/v1/traces`, `/v1/metrics`, `/v1/logs`).
- `WL_OTLP_HEADERS`: headers sent with every export, as `key=value,key2=value2`.
  Put the receiver's key or token here, never in the URL: OpenTelemetry's own
  warnings log the URL when an export fails. Header values are never logged.

A profile other than `off` with no endpoint or a malformed one raises
`OtlpConfigurationError`, and one without the `[otlp]` extra raises
`ImportError`, when the plugin is built, before any run. This applies to the
built-in backends (`ApdpClient`, `InProcessClient`, `SidecarBackend`). With a
custom `governance=` backend that does not check the variables when it is
built, the misconfiguration is logged at run time instead: the first run logs
an error, and the process exports nothing. The other variables
(`WL_OTLP_SAMPLE_RATE`, `WL_OTLP_RESOURCE_ATTRIBUTES`,
`WL_OTLP_GOVERNANCE_ANOMALY_FLOOR`, `WL_OTLP_EXPORT_TIMEOUT_SECONDS`) are
described in the [SDK README](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-core/README.md#opentelemetry-export).

### Turn it on from code

```python
from watchlight_core import OtlpConfig, OtlpProfile, WatchlightOtlpExporter
from watchlight_langchain import WatchlightLangChainPlugin

exporter = WatchlightOtlpExporter(
    OtlpConfig(
        profile=OtlpProfile.STANDARD,
        endpoint="https://otel-collector.example.com:4318",
        headers={"x-api-key": receiver_key},
    )
)
plugin = WatchlightLangChainPlugin(governance=backend, otlp_exporter=exporter)
```

An exporter passed this way is used instead of the environment. One exporter
remembers the last 4,096 events it exported, so no event is exported twice.

### What each profile exports

Each profile includes everything in the one before it.

| Profile | Exports |
|---|---|
| `metrics` | Counters `wl.tool.calls`, `wl.lineage.events_published` and, for a quarantined run, `wl.quarantine.events` (labelled with `trigger`), labelled with `tenant_id`, `source` and `authority_class`. |
| `standard` | Metrics, plus spans: `agent.started` and `agent.completed` or `agent.failed` for each run and each sub-agent run; `tool.execute` for each tool call, with `wl.tool.resource` (`langchain://tool/<name>`) and `wl.tool.decision` (`Allow` or `Deny`, a denied call included); `tool.spawn_subagent` for each sub-agent call; `api.request` for each model call (the model name, no prompt); and `agent.quarantine` for a quarantined run. Every span carries `wl.execution_id`, `wl.agent_id`, `wl.session_id` and `wl.tenant_id`; join a run's spans, and its sub-agents', on `wl.execution_id`. |
| `governance` | Standard, plus a log record for a quarantined run (body `execution_quarantined`, severity `high`). |

`agent.started` carries `wl.goal_id` when the run has a `goal_id` set in code
and it is an identifier matching `^[A-Za-z0-9_.:-]{1,128}$`; any other goal id
is left out.
watchlight-langchain 0.2.0 does not yet put the run's intent on its start
event, so `wl.intent.category` and `wl.intent.provenance` read `unknown`, and
it does not emit plan events, so no `wl.plan` data is exported. A later
release adds both.

### What is never exported

Every event is redacted before a signal is built from it. These never leave
the process by OTLP: prompts, messages and model output; tool argument values
(the plugin does not record them at all); a sub-agent's request text; an
intent's objective; a quarantine's reason, policy, score and contributing
features; and policy internals. The full list is in the
[SDK README](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-core/README.md#what-is-never-exported).

### When the receiver is down

Export never changes a decision, a tool result or lineage, and a receiver that
is down never fails a run. Each export is bounded by
`WL_OTLP_EXPORT_TIMEOUT_SECONDS` (default 5, retries included). When a run
closes, the plugin flushes the exporter for at most two seconds, with at most
one flush in flight. While the receiver is down, the first close may wait up
to two seconds; later closes skip the flush for a cool-down of 30 seconds that
doubles up to 5 minutes, and flushing resumes once the receiver answers. Spans
the receiver did not get are dropped, not sent later.

### A minimal collector

```yaml
# otel-collector.yaml: receive OTLP over HTTP and print what arrives.
receivers:
  otlp:
    protocols:
      http:
        endpoint: 0.0.0.0:4318
exporters:
  debug:
    verbosity: detailed
service:
  pipelines:
    traces:  { receivers: [otlp], exporters: [debug] }
    metrics: { receivers: [otlp], exporters: [debug] }
    logs:    { receivers: [otlp], exporters: [debug] }
```

```bash
docker run --rm -p 4318:4318 -v "$PWD/otel-collector.yaml:/etc/otelcol/config.yaml" \
  otel/opentelemetry-collector:0.116.0
export WL_OTLP_PROFILE=standard WL_OTLP_ENDPOINT=http://localhost:4318
```

Use `https://` for any receiver that is not on the same host.

OpenTelemetry's own `OTEL_SDK_DISABLED=true` turns every OpenTelemetry
provider in the process into a no-op, so nothing is exported, whatever
`WL_OTLP_PROFILE` says. Leave it unset when you want export.

## Errors

A refused tool call is not an exception: the model gets an error tool message and the tool never runs. The errors below are raised to your code. Branch on the error class, not on the message text.

| Error | Meaning |
|---|---|
| `BackendNotConfigured` | When the plugin is built with no backend: no `governance=`, `apdp_url=` or `WATCHLIGHT_APDP_URL` (a blank URL, or a credential without a URL, counts as none), and `from_env()` (or `create_governed_agent` without `plugin=`) with no `WATCHLIGHT_APDP_URL`. A configuration error: a `WatchlightContractError` and a `ValueError`. |
| `GovernanceUnavailable` | A governed run could not be opened or kept: a backend that did not open the run, a synchronous `invoke`, `stream` or `batch`, Watchlight middleware used outside `create_governed_agent`, or a sub-agent that is refused when it is built or called without its spawn. |
| `ValueError` | When the plugin is built: an `intent_enforcement_mode` or `WATCHLIGHT_INTENT_ENFORCEMENT_MODE` other than `brownfield` or `greenfield`, a malformed `allowed_model_classes` entry, or a `subagent_timeout_seconds` below 1. |
| `RunNotOpen` | A hook found no open run: the run was closed, its pause expired, or it was opened on another thread or in another process. A kind of `GovernanceUnavailable`. |
| `AgentNotRegistered` | The agent's slug is not registered. |
| `SidecarRunActive` | Another run in this process owns the egress proxy. A kind of `GovernanceUnavailable`. |
| `NestedRunEscapedError` | A governed agent tried to open a root while a governed run was live, without `root_run()`. |
| `DeclaredRootRefused` | From `watchlight_core`. A root declared with `root_run()` was not opened, for example on the Developer Edition engine, which does not support declared roots. A kind of `GovernanceRefused` (not of `GovernanceUnavailable` from `watchlight-agent-sdk` 0.12.7). |
| `OtherPluginGoverns` | Another LangChain-governing Watchlight plugin has a run live in this process. A kind of `GovernanceUnavailable`. |
| `UngovernedModelCall`, `UngovernedToolCall` | A model or tool call that no governed agent authorized was refused. |
| `HostedToolRefused`, `UnknownModelClassRefused`, `UnmarkedToolBindingRefused` | A model call or provider request was refused before it was sent. |
| `AgentQuarantinedError` | The backend quarantined the run, and the agent stops. Raised by a sub-agent, it ends the whole tree. |
| `ExecutionTerminatedError`, `AgentRevokedError`, `SubtreeSeveredError` | From `watchlight_core`. The backend ended the run; raised by a sub-agent, they end the whole tree. |

**When a sub-agent's decision ends the run.** A quarantine, terminate, revoke or sever decision in one sub-agent ends the whole tree. Watchlight stops the other sub-agent calls that are still running. On Python 3.11 and later, a call Watchlight stops while it is running raises that same decision: `AgentQuarantinedError`, `ExecutionTerminatedError`, `AgentRevokedError` or `SubtreeSeveredError`. So `ainvoke` raises the decision, not LangGraph's `NodeCancelledError`. On Python 3.10, the stopped call ends with a cancel instead. The run is closed. A retry of a tool call is refused with `RunNotOpen`. Do not retry the run: start a new one only after you know why the backend ended it.

**When you cancel the run.** If your code cancels the task that runs the agent, you get `asyncio.CancelledError`, as with any task. Watchlight closes the run and its sub-agents, and changes nothing about the cancel. Any cancel Watchlight did not send, or one that reaches a call after Watchlight's tool gate has returned, stays a plain `asyncio.CancelledError`.

## Moving to Watchlight Beacon (Enterprise)

The Developer Edition decides with the engine inside your process. Watchlight Beacon is the Enterprise server. Your agent code stays the same: set `WATCHLIGHT_APDP_URL`, a credential (`WATCHLIGHT_PLUGIN_TOKEN`) and its tenant (`WATCHLIGHT_TENANT_ID`, required with a plugin token), and leave out `plugin=`, so the factory builds the plugin with `WatchlightLangChainPlugin.from_env()`. What changes when you move is described in the SDK README: [Moving to Watchlight Beacon (Enterprise)](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-core/README.md#moving-to-watchlight-beacon-enterprise).

## Links

- Documentation: https://docs.watchlight.ai/de
- Source and issues: https://github.com/watchlight-ai-beacon/watchlight-de
- Website: https://watchlight.ai

## License

Apache-2.0

## Trademarks

LangChain, LangGraph and other product names in this README belong to their respective owners. They are used only to describe compatibility. This plugin is not affiliated with, endorsed by or sponsored by them.
