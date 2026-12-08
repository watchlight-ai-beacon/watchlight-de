# watchlight-langgraph

Governance for LangGraph agents with Watchlight. While a governed run is open,
every tool that LangGraph's `ToolNode` runs is decided by your Cedar policies
before it runs, with no change to your graph. The plugin also gives your nodes
explicit calls: authorize an action, check a plan, and spawn a sub-agent with a
narrower scope. The same code runs against the Developer Edition engine inside
your process and against Watchlight Beacon (Enterprise).

The plugin is open source (Apache-2.0). It is an independent integration; see
[Trademarks](#trademarks).

## Install

```bash
pip install watchlight-langgraph "watchlight-engine>=0.2.5,<0.3"
```

`watchlight-engine` is the compiled Developer Edition engine that
`InProcessClient` uses. The plugin needs Python 3.10 or later, `langgraph`
1.0.10 or later and `langchain-core` 1.3.3 or later (earlier releases of both
carry known advisories), and `watchlight-agent-sdk` 0.12.6 or later (below
0.13), which `pip` installs with it. CI tests it on Python 3.12 and 3.13.

## Quickstart

This program runs a LangGraph graph with two tools under a governed run. The
policy lets the agent run `search_web` and nothing else, so `send_email` is
denied before its body runs. It runs offline: a scripted stand-in plays the
model's turns, so you need no API key.

How it fits together:

- `InProcessClient(POLICIES)` is the Developer Edition engine. It decides in
  your process, with no server.
- `plugin.start_run("research-agent")` opens a governed run. A **run** is one
  execution of your agent that Watchlight decides and records. Enter it with
  `async with`.
- Inside the run, every tool that LangGraph's `ToolNode` runs is decided
  first. The plugin asks for the action `execute` on the tool's name, which
  the engine sees as `Action::"execute"` on `Resource::"<tool name>"`.
- `handle.callback_handler(...)` records what the graph does and declares the
  run's objective. Build it first, before the graph runs.

```python
import asyncio
from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from watchlight_core import InProcessClient
from watchlight_langgraph import WatchlightLangGraphPlugin
from watchlight_langgraph.governance import ToolDenied

# The agent may run search_web. No policy permits send_email, so it is denied.
POLICIES = [{
    "name": "search-only",
    "code": 'permit(principal is Agent, action == Action::"execute", resource == Resource::"search_web") when { principal.name == "research-agent" };',
}]


@tool
def search_web(query: str) -> str:
    """Search the web."""
    print(f"search_web ran: {query}")
    return f"3 results for {query}"


@tool
def send_email(to: str, body: str) -> str:
    """Send an email."""
    print("send_email ran")  # never printed: the call is denied first
    return f"sent to {to}"


class State(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]


def tool_call(name: str, **args) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"call_{name}"}])


# A scripted stand-in for a chat model, so the example runs offline.
# Each turn returns the next message. Use your real model here.
SCRIPT = iter([
    tool_call("search_web", query="Q3 filings"),
    tool_call("send_email", to="cfo@example.com", body="Q3 summary"),
    AIMessage(content="done"),
])


def model(state: State) -> State:
    return {"messages": [next(SCRIPT)]}


def next_step(state: State) -> str:
    return "tools" if state["messages"][-1].tool_calls else END


builder = StateGraph(State)
builder.add_node("model", model)
builder.add_node("tools", ToolNode([search_web, send_email]))
builder.add_edge(START, "model")
builder.add_conditional_edges("model", next_step)
builder.add_edge("tools", "model")
graph = builder.compile()


async def main():
    plugin = WatchlightLangGraphPlugin(governance=InProcessClient(POLICIES))
    async with await plugin.start_run("research-agent") as handle:
        cb = handle.callback_handler(declared_intent_objective="Collect the Q3 filings")
        try:
            result = await graph.ainvoke(
                {"messages": [HumanMessage("Find the Q3 filings and email the CFO")]},
                config={"callbacks": [cb]},
            )
            print(result["messages"][-1].content)
        except ToolDenied as e:
            print(f"denied: {e.tool_name}")


asyncio.run(main())
```

Run it:

```text
search_web ran: Q3 filings
denied: send_email
```

`search_web` ran because the policy permits it. `send_email` raised
`ToolDenied` before its body ran, so `send_email ran` is never printed. The
exception's message is a generic refusal, and `e.reason` carries the
engine's reason for your own code. Do not send the reason to the model.

A deny stops the graph. Handle it as a final answer for this step: do not
retry the same call, and do not call the tool another way. To allow the
tool, add a `permit` for it to your policies.

The principal is the agent's id, `Agent::"<agent uuid>"`. `principal.name` is
its registered name; under `InProcessClient` that is the slug the run was
started with. The run writes its events (its start with the declared
objective, the denied `send_email`, the `search_web` call and the run's end)
to `.watchlight/audit.jsonl` in the current directory. That file is the
Developer Edition's record of the run, and it is not signed.

To check a single action from your own code, without a tool, call
`await handle.authorize_action("read", "dataset")`. It returns `True` on
Allow and `False` on Deny.

## What is and is not enforced

No setting lets an action run undecided. A decision that cannot be made
refuses the action. That covers an unreachable backend, an unreadable answer and a missing
wrap the plugin relies on, and nothing in the plugin's configuration turns it
off. The one related setting, `WATCHLIGHT_PLAN_GOVERNANCE_MODE=degrade`, only
lets a run start without a pre-flight manifest; every action in that run is
still decided.

Enforced:

- `handle.authorize_action(...)` and `handle.authorize_action_detailed(...)` ask for a decision before an action. `authorize_action` returns `True` only for an Allow. A Deny returns `False` (or a Deny result). When no decision can be made, the call returns `False` or raises, so the action does not run as long as your code honours the answer and does not catch and ignore the exception.
- `governed_tool_call(handle, tool_name, ...)` (in `watchlight_langgraph.governance`) wraps a tool implementation: it runs the tool only on Allow, raises `ToolDenied` on Deny, and pauses the graph with LangGraph `interrupt` when a human approval is needed.
- `handle.submit_plan(...)` and `handle.preflight_step(...)` validate a plan or a step and return Allow, Modify or Deny. Your code must act on the result. With the Developer Edition engine (`InProcessClient`), `submit_plan` raises `NotImplementedError`: validate each step with `preflight_step`, or authorize each action.
- `handle.spawn_subagent(..., child_intent=ChildIntent(category, objective))` asks the backend for an attenuated child run. The child intent is required and must derive from the parent run's intent and goal. A refused spawn raises, and the child gets its own credential and scope, granted exactly the declared intent category.
- `plugin.start_run(...)` refuses to start (raises `AgentNotRegistered` or `GovernanceUnavailable`) when the agent is not registered, the backend does not accept the session, or a Watchlight proxy URL is configured but governed egress cannot be set up. **One governed run per process.** While a run owns the egress proxy, starting another run in the same process raises `SidecarRunActive` (a `GovernanceUnavailable`) and leaves the running one as it is. The owning run releases it when it ends, or when its session expires (`ttl_seconds`, 3600 by default) if it is never completed. Once the owner has ended, its sidecar is stopped and `HTTPS_PROXY` stays on the stopped port, so traffic fails rather than going direct. Run concurrent governed runs in separate processes.
- Every tool that LangGraph's `ToolNode` runs while a governed run is open is authorized before it runs, with no change to your graph. This covers `create_agent`, `create_react_agent` and graphs you build yourself with `ToolNode`. A run is open from the moment `start_run` (or `spawn_subagent`) returns it until it completes or is terminated. The call is decided for the run acting where the graph runs: the sub-agent that `spawn_subagent` bound there, its parent again once that sub-agent has completed, or else the run that `start_run` returned. An allowed tool runs, a denied tool raises `ToolDenied` and its body never runs, a tool that needs a human approval pauses the graph through `interrupt`, and a tool whose decision cannot be made is refused. These refusals are recorded once in the run's lineage: a Deny decision, the plugin's own decision timeout, an unreadable call or an unexpected error. Each record is a `tool_call_observed` with decision `Deny` and the argument names and types only, with `metadata.refused` only for a cause the plugin saw itself (`timeout` for its own decision timeout, `invalid_request` for a call it could not read, `unreachable` for an exception that is not Watchlight's; a Deny answer from the SDK, which is also how it fails closed when the backend cannot be reached, carries no `refused`); the refusal is raised whatever happens to that record. Decisions need the run entered with `async with handle:`. A graph that runs after a bare `start_run` is refused with an error that says so. If the installed LangGraph does not have the `ToolNode` methods the plugin wraps, `start_run` refuses the run.
- While a governed run is open, any other tool start in the process is refused with `UngovernedToolCall`: a tool called directly with `tool.invoke(...)`, a tool started with `callbacks=[]`, from a raw thread or from a fresh context, and a second tool started inside an allowed tool's body. A model call that binds tools is allowed as the acting run's own turn, and refused inside a tool body (an agent built inside a tool) or where no run acts, with `UngovernedModelCall`. A model call without tools inside a tool body is allowed. Each refusal is recorded in the run's lineage, when the run was entered with `async with`.
- Each provider-hosted tool on a model call is decided before the provider request is sent. See [Provider-hosted tools](#provider-hosted-tools).
- **One LangChain-governing plugin per process.** `watchlight-langgraph` and `watchlight-deepagents` govern the same LangChain surfaces. While one of them has a governed run live, or opening, in the process, the other refuses to open one with `OtherPluginGoverns` (a `GovernanceUnavailable`) that names both plugins, and it works again once that run has ended (completed or severed; a quarantined run still counts, and so does a run that was started and never completed, so complete or terminate every run). This covers a deepagents-governed agent invoked inside a `watchlight-langgraph` run, the reverse, and a run in another task. Two plugins on one agent would decide each tool call twice, under two resource names, in two root runs. Use one of them per process; runs of the same plugin are not affected.

- Sub-agents: a sub-agent's graph runs as that sub-agent, never with its parent's authority, whether or not you enter it with `async with child:`. While a live sub-agent is bound in a context, `spawn_subagent` there raises `SiblingSubagentLive` unless that sub-agent is the one spawning (nesting). This covers a sibling, a grandchild and any other live sub-agent. Finish a sub-agent before you spawn its sibling in the same context, or spawn each sub-agent in an asyncio task created before any sub-agent is bound (a task copies the context it was created in).
- Root runs: start one root run per execution context, and each concurrent root run in its own asyncio task. Use `handle.spawn_subagent(...)` for nested agents.
- A run that is never completed or terminated stays open for the life of the process, and every tool start outside it stays refused. Use `async with`, or call `complete()` or `terminate()`.

Not enforced:

- The callback handlers (`WatchlightCallbackHandler`, `WatchlightAsyncCallbackHandler`, `handle.callback_handler()`) only observe. They record tool, model and chain events for lineage and never block a call.
- Plain Python code is not a LangChain tool. A function that your graph calls directly, such as a tool's underlying `tool.func` or any helper in a node, runs in the run's context without a tool start, so neither the `ToolNode` gate nor the backstop sees it. Put actions behind a tool that `ToolNode` runs, or call them through `governed_tool_call`.
- A failed lineage report never stops the run.

## Declaring the run's objective

The run records an objective only when you declare one:
`handle.callback_handler(declared_intent_objective="Collect the Q3 filings")`,
or the agent's call to the `watchlight.declare_intent` tool (see
`intent_enforcement_mode` below). It is recorded with provenance `declared`.
No intent category is derived or guessed: an objective declared through the
handler is sent with no `intent_category`, and OTLP reads `unknown`.
Nothing is derived from the graph's input: with no declared objective, the
run's `execution_started` carries no intent fields, and prompt text never
becomes the objective.

Declare the objective before the run's first call. Each run writes one
`execution_started`, and the server reads the run's objective from it. The
run writes it at the first of: its first authorize, preflight, plan or
spawn (before that request is sent), its first published event, the
graph's top-level chain start, or the end of the `async with` block (a run
that did nothing still writes its start, then its end). Its `duration_ms`
still counts from the start of the `async with` block. Build the handler
with the objective before any of these:

```python
async with await plugin.start_run("research-analyst") as handle:
    cb = handle.callback_handler(declared_intent_objective="Collect the Q3 filings")
    result = await graph.ainvoke({"messages": [...]}, config={"callbacks": [cb]})
```

`plugin` is your `WatchlightLangGraphPlugin`. The
[Quickstart](#quickstart) shows the whole program.

The objective must be a non-empty string. Whitespace is collapsed first, so
`"   "` counts as empty. Leave the argument out, or pass `None`, to declare
no objective.

`callback_handler(declared_intent_objective=...)` raises
`WatchlightContractError` when:

- the objective is not a non-empty string: `""`, a whitespace-only string, or
  a value that is not a string, such as a dict or a number;
- the run's `execution_started` was already written;
- the run already declared another objective (with `watchlight.declare_intent`
  or an earlier handler);
- the handler names another `execution_id` (a sub-agent's intent comes from
  its spawn).

Nothing is recorded or sent when it raises, and no handler is built. The
handle still accepts a valid objective afterwards. The same objective again
is accepted.

A `WatchlightCallbackHandler` or `WatchlightAsyncCallbackHandler` you build
yourself with `run_handle=handle` declares its objective on the handle in the
same way, with the same errors: the run's start carries it.

For example, `handle.callback_handler(declared_intent_objective="   ")` raises:

```text
watchlight_core.errors.WatchlightContractError: declared_intent_objective must be a non-empty string (got a blank string); pass None to declare no objective
```

Conflicting objectives are refused in either order. Once the handler declared
the objective, the agent's `watchlight.declare_intent` call with a different
objective returns `rejected` and is recorded as intent drift; with the same
objective it is accepted. An agent that declares an objective when you declared
none is accepted at any point of the run, and its intent rides on the run's
later authorize calls.

## Settings

Arguments of `WatchlightLangGraphPlugin(...)`, and the environment variables
the plugin reads. Where both exist, the argument wins.

| Argument | Variable | What it sets |
|---|---|---|
| `governance` | | The backend that decides: `InProcessClient(...)` for the Developer Edition. When it is given, `apdp_url` is not used. |
| `apdp_url` | | Enterprise: the server's URL. The default is `http://localhost:8081`. |
| | `WATCHLIGHT_PLUGIN_TOKEN` | Enterprise: the plugin credential, loaded with `Credential.from_default()`. If no credential is found, the client sends none and the server refuses. A credential that is present but incomplete, such as a token without `WATCHLIGHT_TENANT_ID`, stops construction with `CredentialNotFound` and names what is missing. |
| | `WATCHLIGHT_TENANT_ID` | Enterprise: the tenant the plugin credential belongs to. Required with `WATCHLIGHT_PLUGIN_TOKEN`. |
| `connect_proxy_url` | `WATCHLIGHT_PROXY_URL` | Enterprise: the Watchlight proxy for governed egress. When it is set, a run starts only if governed egress is set up. |
| | `WATCHLIGHT_PROXY_CA_CERT` | A PEM CA bundle used to verify an `https://` Watchlight proxy. |
| `application_id` | `WATCHLIGHT_APPLICATION_ID` | Enterprise: the AI application every run belongs to. `start_run(application_id=...)` sets it for one run. See [Attributing runs to an AI application](#attributing-runs-to-an-ai-application). |
| `intent_enforcement_mode` | `WATCHLIGHT_INTENT_ENFORCEMENT_MODE` | `brownfield` (the default) or `greenfield`. In `greenfield`, `handle.bind_tools(model, tools)` adds the `watchlight.declare_intent` tool to the tools it binds. `bind_tools(..., mode=...)` sets it for one call. To refuse every action until the run declares, load the greenfield sample policy, `watchlight_core.greenfield_require_declared_policy()`; see [Require a declared intent (greenfield)](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/integrations.md#require-a-declared-intent-greenfield). |
| `registered_mcp_servers` | | Remote MCP servers a model call may enable: `{"<server URL>": "<name>"}`. |
| `allowed_model_classes` | | Chat model classes a governed run may use beyond the supported ones: `["package.module:ClassName"]`. |
| `tenant_id` | | A tenant id stamped on the events the plugin reports. |
| `log_decisions` | | `True` (the default) logs the governance mode of each run that opens. |
| `otlp_exporter` | `WL_OTLP_*` | A `WatchlightOtlpExporter` that exports the runs' events to OpenTelemetry. Default `None`: the exporter built from the `WL_OTLP_*` variables, off unless they are set. Anything else raises `TypeError`. See [OpenTelemetry export](#opentelemetry-export). |
| | `WATCHLIGHT_PLAN_GOVERNANCE_MODE` | `degrade` lets a run start without a pre-flight manifest. For development only. |

`start_run(agent_slug, goal_id=None, max_actions=None, ttl_seconds=3600,
subject_token=None, application_id=None)` opens a run. The other settings of
the SDK, such as the credential file and the log format, are listed in the
[SDK README](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-core/README.md#settings).

## OpenTelemetry export

The plugin can export what its governed runs record to any OTLP/HTTP receiver:
an OpenTelemetry Collector, an observability backend, or a SIEM that accepts
OTLP. Export is off by default; while it is off, OpenTelemetry is never
imported. It is telemetry the agent's process reports about itself. With
Watchlight Enterprise, the server's lineage is the authoritative record. In
the Developer Edition the record is `.watchlight/audit.jsonl`, which is not
signed.

```bash
pip install "watchlight-langgraph[otlp]"
```

### Turn it on from the environment

```bash
export WL_OTLP_PROFILE=standard
export WL_OTLP_ENDPOINT=https://otel-collector.example.com:4318
export WL_OTLP_HEADERS="x-api-key=<your receiver key>"   # if the receiver needs one
```

Nothing changes in your code. These two variables are enough: every event the
plugin publishes for a run is exported once the backend accepted it. That is:

- the run's start and end, and a quarantine. The end is sent once, when the
  run ends: `execution_failed` when the `async with` block raises or the run
  is terminated, else `execution_completed`. Close the run with `async with`
  (or call `complete()` or `terminate()`); its end is recorded only then. An
  error inside the run (a tool, a model call or a graph that raises, or a
  cancelled call) does not end it: a tool or model call that raises keeps a
  `completed` record with `completion` `raised` (a model call's also names
  the exception's class, never its text), and a cancelled call keeps only
  its start;
- each sub-agent's start and end, sent the same way. Complete or terminate
  each sub-agent; its end is recorded only then;
- with `handle.callback_handler()`, the events its handler records: the
  graph's start, each model call, the start and end of each tool call,
  and a plan when your graph fires LangChain's agent-action callback;
- a tool call the `ToolNode` gate refused (one `Deny` record);
- a tool or a tool-binding model call the run refused because it started
  outside the run's `ToolNode` (`UngovernedToolCall`, `UngovernedModelCall`).

The variables:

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
from watchlight_langgraph import WatchlightLangGraphPlugin

exporter = WatchlightOtlpExporter(
    OtlpConfig(
        profile=OtlpProfile.STANDARD,
        endpoint="https://otel-collector.example.com:4318",
        headers={"x-api-key": receiver_key},
    )
)
plugin = WatchlightLangGraphPlugin(governance=backend, otlp_exporter=exporter)
```

An exporter passed this way is used instead of the environment, for every
event of the plugin's runs. `handle.callback_handler(otlp_exporter=...)` takes
an exporter for that one handler's events, which then go to it instead of the
run's exporter. One exporter remembers the last 4,096 events it exported, so
no event is exported twice.

### What each profile exports

Each profile includes everything in the one before it.

| Profile | Exports |
|---|---|
| `metrics` | Counters `wl.authz.requests` (the decision of each tool call, counted once from its `started` record or its single record, labelled `decision` `Allow` or `Deny`), `wl.tool.calls` (each tool call once, labelled with its decision, `none` when it has none), `wl.lineage.events_published` and, for a quarantined run, `wl.quarantine.events` (labelled with `trigger`), and the histogram `wl.tool.duration_ms` (the tool body's time, for a call that ran). Labels: `tenant_id`, `source` and `authority_class`. |
| `standard` | Metrics, plus spans. Each run is one trace whose root span is its end, `agent.completed` or `agent.failed`, spanning the run; everything else is a child of that root: `agent.started`, `tool.invoke` for each tool call (one span per call that returns, raises or is refused, from its `completed` record or its single record; a cancelled call has no span; with `wl.tool.resource` `langgraph://tool/<name>` and `wl.tool.decision` `Allow` or `Deny`; an allowed call's span lasts as long as the tool body), `api.request` for each model call (the model name, no prompt), `plan.observed` for a plan and `agent.quarantine` for a quarantined run. A sub-agent is its own trace, whose root and `agent.started` link to the parent run's root. Every span carries `wl.execution_id`, `wl.agent_id`, `wl.session_id` and `wl.tenant_id`. |
| `governance` | Standard, plus a log record for a quarantined run (body `execution_quarantined`, severity `high`). |

`agent.started` carries `wl.goal_id` when the run has a `goal_id` set in code
and it is an identifier matching `^[A-Za-z0-9_.:-]{1,128}$`; any other goal id
is left out.

A tool call the plugin let run has two records, `started` (with the
decision) and `completed` (the same decision, the body's `duration_ms` and
`metadata.completion`, `returned` or `raised`), marked with
`metadata.phase`; a call recorded once because it was refused has no phase. A
cancelled call has only its `started` record, so it adds to
`wl.authz.requests` and not to `wl.tool.calls`. The `started` record makes no span and is the one counted in
`wl.authz.requests`; the `completed` record is the call's span and is counted
in `wl.tool.calls`.

What watchlight-langgraph 0.7.0 does not export, or exports with limits:

- The intent category of a root run: its `agent.started` spans read
  `wl.intent.category` `unknown`. `wl.intent.provenance` reads `declared`
  when you declared an objective (the objective itself is never exported),
  else `absent`. A sub-agent's start carries the category the server derived
  for it at the spawn.
- Plans of a `create_agent` or `create_react_agent` graph. They do not fire
  LangChain's agent-action callback, so the handler records no plan for them.

### What is never exported

Every event is redacted before a signal is built from it. These never leave
the process by OTLP: prompts, messages and model output; tool argument values;
a plan's rationale; an intent's objective; a quarantine's reason, policy,
score and contributing features; and policy internals. The full list is in the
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

Branch on the error class, not on the message text.

| Error | Meaning |
|---|---|
| `AgentNotRegistered` | `start_run` or `spawn_subagent` named an agent that is not registered. |
| `GovernanceUnavailable` | The backend did not open the run or could not be reached, governed egress could not be set up, or the tool gate could not be put in place. Do not proceed. |
| `SidecarRunActive` | Another run in this process owns the egress proxy. A kind of `GovernanceUnavailable`. |
| `ToolDenied` (`watchlight_langgraph.governance`) | A tool was denied; its body did not run. The message is a generic refusal, and `reason` carries the backend's reason for your own code. |
| `OtherPluginGoverns` | Another LangChain-governing Watchlight plugin (`watchlight-deepagents`) has a run live in this process. A kind of `GovernanceUnavailable`. |
| `UngovernedToolCall`, `UngovernedModelCall` | A tool or a tool-binding model call started outside the acting run's `ToolNode` while a governed run is open. Kinds of `GovernanceUnavailable`. |
| `SiblingSubagentLive` | `spawn_subagent` was called where another live sub-agent is bound. A kind of `GovernanceUnavailable`. |
| `ScopeAttenuationDenied` | A sub-agent was refused because it asked for more than its parent has. |
| `RunHandleInvalidated` | A sub-agent was refused because its parent's run handle is no longer valid. |
| `AgentQuarantinedError` | The run was quarantined; it cannot act or spawn. |
| `HostedToolRefused`, `UnknownModelClassRefused`, `UnmarkedToolBindingRefused` | A model call was refused before its request was sent. See [Provider-hosted tools](#provider-hosted-tools). |
| `ValueError` | An `application_id` that is not a UUID, or `delegation_scope` mixed with the scope arguments of `spawn_subagent`. |
| `WatchlightContractError` | `callback_handler(declared_intent_objective=...)` was called with an objective that is not a non-empty string (`""`, whitespace only, a dict, a number), after the run's `execution_started` was written, with an objective other than the one the run already declared, or with an `execution_id` other than the run's own (a sub-agent's intent comes from its spawn). Declare a non-empty objective before the run's first call. |

All of these except `ToolDenied`, `AgentQuarantinedError` and `ValueError` are
`WatchlightError`s from `watchlight_core`.

`WatchlightContractError` means your code called the SDK in the wrong order.
It is a bug to fix, not a condition to retry. Nothing was recorded or sent:

```python
from watchlight_core import WatchlightContractError

try:
    cb = handle.callback_handler(declared_intent_objective="Collect the Q3 filings")
except WatchlightContractError:
    # A blank objective, declared too late, a different objective, or
    # another execution_id.
    # Stop the run and fix the order of the calls.
    raise
```

## Moving to Watchlight Beacon (Enterprise)

The Developer Edition decides with the engine inside your process. Watchlight
Beacon is the Enterprise server. Your graph and your plugin calls stay the
same. You change the backend:

```python
plugin = WatchlightLangGraphPlugin(apdp_url="https://watchlight.your-company.example")
```

The plugin credential comes from your secret store or the environment, never
from source code. What changes when you move (configuration, identity, agent
ids, lineage and the features the Developer Edition refuses) is described once,
in the SDK README:
[Moving to Watchlight Beacon (Enterprise)](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-core/README.md#moving-to-watchlight-beacon-enterprise).

## Provider-hosted tools

Some model providers run tools on their own servers, inside the model call: web search, code execution, file search, a remote MCP server or an Anthropic skill. No LangGraph tool node sees them, so the plugin decides them before the request is sent, with no change to your graph.

Inside `async with await plugin.start_run(...)`, the run's context is marked. Every request that a supported provider SDK (`anthropic`, `openai`, `google-genai`) sends from that context is read as it leaves, and each hosted tool in it gets one policy decision, on `Tool::"<kind>"` (a remote MCP server is `Resource::"mcp://<name>/"`). The decision is made on the request the SDK actually sends, so it also covers fields a model class adds on its own, such as `ChatAnthropic(mcp_servers=...)`. A deny, a required approval, an error or a timeout raises `HostedToolRefused`, and nothing is sent. Function tools are not decided here; your tool nodes govern them. The full list of provider APIs, and which are decided or refused, is in the SDK README under "Deciding on the request the provider SDK sends".

- **Chat model classes.** In a run, a LangChain chat model call must use a class whose requests go through one of those SDKs: `ChatAnthropic`, `ChatOpenAI`, `AzureChatOpenAI`, `ChatXAI` or `ChatGoogleGenerativeAI`. Any other class, including a subclass of one of these, is refused with `UnknownModelClassRefused` before it is called. To use another class, list it in `allowed_model_classes=["package.module:ClassName"]` on `WatchlightLangGraphPlugin(...)`. An allowed class is plain chat only: a call of it that binds any tool is refused with `UnknownModelClassRefused`, because its requests may not go through a supported SDK. Listing a class is your statement that it has no hosted capability, including one set on the model itself, such as an MCP server field. Each listed class is logged at WARNING when a run opens.
- **Remote MCP servers.** Pass `registered_mcp_servers={"<server URL>": "<name>"}` to `WatchlightLangGraphPlugin(...)`. A request that enables a server not in that map is refused before any decision.
- **Synchronous calls.** `model.invoke(...)` from a worker thread, the way LangGraph runs a sync node, is decided on the run's event loop while the thread waits. A synchronous call that enables a hosted tool on the run's own event-loop thread is refused, because waiting there would deadlock. Use `ainvoke` in async code.
- **Calls outside the run's context.** While a governed run is live in the process, a request that binds any tool but does not carry a run's context is refused with `UnmarkedToolBindingRefused`. Such a call might come from a raw thread that did not copy the context, or from code outside `async with`. A task that outlives its run is refused the same way. The refusal is logged at WARNING with the reason `unmarked_tool_binding`, and it does not end the live run. A call with no tools passes. With no governed run live, nothing changes, so run unrelated LangChain agents in a separate process.
- **Conformance.** To run the conformance suite against this plugin (`watchlight-conformance watchlight_langgraph`), the hosted-tool check sends its probe through whichever supported provider SDK is installed (`anthropic`, `openai` or `google-genai`, tried in that order), so install any one of them with the plugin and `watchlight-agent-sdk-testing`. With none installed the check fails, never skips.
- **Not covered.** A hosted capability that an allowed class turns on by itself, without binding a tool, is not seen; that is why the allow-list is your statement that the class has none. Governed egress covers its traffic. A direct call of a model's `_generate`, or of a provider client from a tool, reports no LangChain callback, so the class check does not run for it; the SDK gate still decides its request when it goes through a supported SDK.

The provider SDK gate supports `anthropic` from 0.69, `openai` from 1.109 and `google-genai` from 1.53.

## Attributing runs to an AI application

Every governed run can be attributed to the AI application the agent belongs to. Pass `application_id="<application UUID>"` to `WatchlightLangGraphPlugin(...)`, or per run to `start_run(...)`, or set `WATCHLIGHT_APPLICATION_ID` in the environment — an explicit argument wins over the env var. The id is sent on session create and bound to the run credential and to every sub-agent the run spawns; the server refuses the session if the agent is not a member of that application. An agent in exactly one application needs nothing here. The id is explicit configuration, never inferred from prompts or names, and it is an Enterprise feature: the in-process Developer Edition engine refuses it.

## Learn more

- **Documentation:** https://docs.watchlight.ai/de
- **Developer Edition** and **Enterprise:** https://watchlight.ai

## License

Apache-2.0.

## Trademarks

This is an independent integration built by Watchlight AI. It is not
affiliated with, endorsed by or sponsored by LangChain. LangGraph, LangChain,
Anthropic, OpenAI, Azure, Gemini, xAI and other product names in this README
belong to their respective owners. They are used only to describe
compatibility.
