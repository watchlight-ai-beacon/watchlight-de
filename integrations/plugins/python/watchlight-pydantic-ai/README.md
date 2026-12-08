# watchlight-pydantic-ai

Governance for Pydantic AI agents with Watchlight. The tools you wrap with
`guarded_tool()` are decided by your Cedar policies before they run, and every
`Agent.run` opens a governed run, with nested runs spawned as attenuated
sub-agents. Tools you do not wrap, and the model turns themselves, are not
authorized. The same code runs against the Developer Edition engine inside
your process and against Watchlight Beacon (Enterprise).

The plugin is open source (Apache-2.0). It is an independent integration; see
[Trademarks](#trademarks).

## Install

```bash
pip install watchlight-pydantic-ai "watchlight-engine>=0.2.5,<0.3"
```

`watchlight-engine` is the compiled Developer Edition engine that
`InProcessClient` uses. The plugin needs Python 3.11 or later (pip refuses to
install it on Python 3.10), `pydantic-ai` 2.61 or later, and
`watchlight-agent-sdk` 0.12.2 or later, below 0.13, which `pip` installs with
it. CI tests it on Python 3.12 and 3.13.

### Supported Pydantic AI releases

The plugin supports `pydantic-ai>=2.61,<3`, the range its package requires.
CI runs the plugin's tests on the locked release at the bottom of the range
and, every day, on the newest release the range allows, so a new Pydantic AI
release that changes what the plugin relies on fails a check before you
upgrade into it.

The model classes the plugin knows (see
[Provider-hosted tools](#provider-hosted-tools)) are matched by the class
object Pydantic AI exports, such as `pydantic_ai.models.openai.OpenAIChatModel`,
wherever a release defines it. A model class the plugin does not know is
refused with `UnknownModelClassRefused` in a governed run, before anything is
sent, unless you list it in `allowed_model_classes`.

## Quickstart

```python
from pydantic_ai import Agent
from watchlight_core import InProcessClient
from watchlight_pydantic_ai import WatchlightPydanticAIPlugin, guarded_tool

plugin = WatchlightPydanticAIPlugin(governance=InProcessClient([{"name": "search", "code": 'permit(principal is Agent, action == Action::"execute", resource == Resource::"web_search") when { principal.name == "research-agent" };'}]), allowed_model_classes=["pydantic_ai.models.test:TestModel"])  # decisions are made in-process; the offline test model is allowed as plain chat
agent = Agent("test", name="research-agent")  # "test" is Pydantic AI's offline test model; use your own model here

@agent.tool_plain
@guarded_tool()  # the governance line
async def web_search(query: str) -> str:
    return "3 results"

print(agent.run_sync("find the Q3 report").output)
```

```text
{"web_search":"3 results"}
```

Constructing the plugin instruments `Agent.run`, so `run_sync` opens the
governed run and the tool call is decided under it. The policy lets the
research agent execute `web_search` and nothing else. Pydantic AI's test
model calls each tool once and returns the results as its output. With a
policy that does not permit `web_search`, the run raises `PermissionError`
instead and the tool body does not run. The principal is the agent's id,
`Agent::"<agent uuid>"`; `principal.name` is its registered name (under
`InProcessClient`, the `name` you gave the `Agent`). The quickstart also
writes the run's events to `.watchlight/audit.jsonl` in the current
directory.

## What is and is not enforced

Enforced:

- **Tools you wrap.** `@guarded_tool()` runs `authorize_action("execute", "<function name>")` before every call of the tool, on the run that is driving the agent at that moment: the root run for a top-level `agent.run`, or the sub-agent's own run when the agent is called from inside another agent's tool. A sub-agent's tools are authorized on the sub-agent's own credential and scope, not on its parent's. When the call is not allowed, the decorator raises `PermissionError` and the tool body does not run. A call with no live governed run raises `GovernanceUnavailable`.
- **Run start.** `Agent.run`, `run_sync`, `run_stream`, `iter` and `run_stream_sync` are instrumented directly, and `run_stream_events` (and anything else pydantic-ai drives through `run`) is governed through `run`, which pydantic-ai drives it with. Each call opens a governed run first: a root session for a top-level call, a sub-agent spawn for a call made inside another agent's tool. If that fails, the call raises before the model is called, and the agent's tools do not run. See [Runs that cannot be governed do not run](#runs-that-cannot-be-governed-do-not-run).
- **Sub-agents.** A refused sub-agent does not run on its parent's run. A nested run that loses its run's context is refused; it is not opened as a root. See [Nested runs and declared roots](#nested-runs-and-declared-roots).
- **Egress.** When a Watchlight proxy URL is configured, a run starts only if governed egress is set up. See [Governed egress](#governed-egress).
- **Provider-hosted tools.** Every hosted tool a model request of a governed run enables (web search, code execution, file search, a remote MCP server, ...) is decided before the request is sent, on the body the provider SDK actually sends. A model class whose requests the gate cannot see is refused unless you allow it, and then only as plain chat. See [Provider-hosted tools](#provider-hosted-tools).

Not enforced:

- A tool you do not decorate runs without a Watchlight decision.
- Model turns are not authorized; only the provider-hosted tools a model request enables are decided.
- A failed lineage report does not stop the run.
- In-process code that deliberately goes around the wraps: calling a wrapped method's `__wrapped__`, replacing methods on a model instance and passing it to `pydantic_ai.direct`, defining a model class whose `__init_subclass__` skips `super()`, or patching an SDK resource method on its class (for example `Responses.create = ...`). Such code has the same power as raw HTTP in a tool body, which no plugin can see either.
- `auto_instrument=False` does not install the `Agent` instrumentation. If no other plugin in the process installed it, `Agent.run` opens no governed run, and a guarded tool called with no live governed run is refused with `GovernanceUnavailable`. If another plugin installed it, that plugin governs every `Agent` run and the guarded tools called in them; see [One instrumenting plugin per process](#one-instrumenting-plugin-per-process).

## Settings

Arguments of `WatchlightPydanticAIPlugin(...)`, and the environment variables
the plugin reads. Where both exist, the argument wins.

| Argument | Variable | What it sets |
|---|---|---|
| `governance` | | The backend that decides: `InProcessClient(...)` for the Developer Edition. When it is given, `apdp_url` is not used. |
| `apdp_url` | | Enterprise: the server's URL. The default is `http://localhost:8081`. |
| | `WATCHLIGHT_PLUGIN_TOKEN` | Enterprise: the plugin credential, loaded with `Credential.from_default()`. If no credential is found, the client sends none and the server refuses. A credential that is present but incomplete, such as a token without `WATCHLIGHT_TENANT_ID`, or a malformed token, stops construction with `CredentialNotFound` and names what is missing. |
| | `WATCHLIGHT_TENANT_ID` | Enterprise: the tenant the plugin credential belongs to. Required with `WATCHLIGHT_PLUGIN_TOKEN`. |
| | `WATCHLIGHT_CREDENTIAL_FILE`, `WATCHLIGHT_CREDENTIAL_AWS_SECRET_ID` | Enterprise: where `Credential.from_default()` reads the credential from. If one of these is set and the credential cannot be loaded, constructing the plugin raises `CredentialNotFound`. |
| `apdp_api_key` | | Enterprise: a bearer passed directly; the credential is then not loaded. Never put a key in source code. |
| `connect_proxy_url` | `WATCHLIGHT_PROXY_URL` | Enterprise: the Watchlight proxy for governed egress. When it is set, a run starts only if governed egress is set up. |
| | `WATCHLIGHT_PROXY_CA_CERT` | A PEM CA bundle used to verify an `https://` Watchlight proxy. |
| `application_id` | `WATCHLIGHT_APPLICATION_ID` | Enterprise: the AI application every run belongs to. `start_run(application_id=...)` sets it for one run. See [Attributing runs to an AI application](#attributing-runs-to-an-ai-application). |
| `nested_agent_time_budget_seconds` | | A time budget, in seconds, for the nested agents the plugin spawns. Unset: a nested agent inherits its parent's remaining time. See [Nested runs and declared roots](#nested-runs-and-declared-roots). |
| `child_intent_category` | | The intent category declared for the nested agents the plugin spawns. |
| `allowed_model_classes` | | Model classes, beyond `OpenAIChatModel`, `OpenAIResponsesModel`, `AnthropicModel` and `GoogleModel`, that a governed run may call, as plain chat only: `module:qualname` names or classes. Any other class is refused in a governed run. See [Provider-hosted tools](#provider-hosted-tools). |
| `registered_mcp_servers` | | The remote MCP servers a provider-hosted MCP tool may name: a mapping of server URL to the name policy sees. A hosted MCP server that is not listed is refused before the model request is sent. Unset: every hosted MCP server is refused. See [Provider-hosted tools](#provider-hosted-tools). |
| `auto_instrument` | | `True` (the default) instruments the `Agent` entry points when the plugin is constructed. Only one plugin per process can do so; see [One instrumenting plugin per process](#one-instrumenting-plugin-per-process). |
| `tenant_id` | | A tenant id stamped on the events the plugin reports. |
| `log_decisions` | | `True` (the default) logs the governance mode of each run that opens. |
| | `WATCHLIGHT_INTENT_ENFORCEMENT_MODE` | `brownfield` (the default) or `greenfield`. In `greenfield`, the plugin adds the `watchlight.declare_intent` tool to each agent it governs. To refuse every action until the run declares, load the greenfield sample policy, `watchlight_core.greenfield_require_declared_policy()`; see [Require a declared intent (greenfield)](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/integrations.md#require-a-declared-intent-greenfield). |
| | `WATCHLIGHT_PLAN_GOVERNANCE_MODE` | `degrade` lets a run start without a pre-flight manifest. For development only. |

`guarded_tool(action="execute")` takes the action the call is authorized as;
the resource is the function's name. The other settings of the SDK, such as
the log format, are listed in the
[SDK README](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-core/README.md#settings).

### One instrumenting plugin per process

The instrumentation is installed on the `Agent` class, so one plugin opens
every governed `Agent` run in the process, with its backend, credential,
tenant and application.

- Constructing a second `WatchlightPydanticAIPlugin` (or calling
  `install_instrumentation(plugin)` with a different plugin) while one is
  installed raises `GovernanceUnavailable`. Nothing is replaced.
- To switch plugins, call `uninstall_instrumentation()` first, then construct
  the new plugin. It governs the `Agent` runs that start after that. Do this
  between tests that each build a plugin, and before rebuilding a plugin on a
  reload or a configuration change.
- `install_instrumentation(plugin)` for the plugin that is already installed
  does nothing.
- A plugin built with `auto_instrument=False` does not take part: it opens
  runs only through `start_run`. If another plugin is installed when it is
  constructed, a warning is logged. A tool decorated with the deprecated
  `handle.guarded_tool()` of one plugin's run and called inside an `Agent`
  run that a different plugin opened is refused with `GovernanceUnavailable`,
  and the tool body does not run.
- To run agents under different policies, tenants or applications at the same
  time, use separate processes.

## Errors

Branch on the error class, not on the message text.

| Error | Meaning |
|---|---|
| `PermissionError` | A guarded tool call was not allowed; the tool body did not run. |
| `AgentNotRegistered` | An `Agent` run or `spawn_subagent` named an agent that is not registered. |
| `GovernanceUnavailable` | A governed run could not be opened, governed egress could not be set up, a guarded tool was called with no live governed run, or a terminated stream was read further. Also raised when a plugin is constructed (or installed) while a different plugin instruments `Agent`, and when a tool bound to one plugin's run is called inside an `Agent` run that a different plugin opened: call `uninstall_instrumentation()` first. Do not proceed. |
| `SidecarRunActive` | Another run in this process owns the egress proxy. A kind of `GovernanceUnavailable`. |
| `NestedRunEscapedError` | A run that would open a root outside the governed run it came from was refused before its first model turn. |
| `SpawnRefusedRootRunError` | `root_run()` was used for an agent whose sub-agent spawn was refused while that run tree is live. A kind of `NestedRunEscapedError`. |
| `DeclaredRootRefused` | A root declared with `root_run()` was not opened. `code` is `declared_root_forbidden`, `declared_root_invalid` or `declared_root_unsupported`. |
| `ScopeAttenuationDenied` | A sub-agent was refused because it asked for more than its parent has. |
| `RunHandleInvalidated` | A sub-agent was refused because its parent's run handle is no longer valid. |
| `AgentQuarantinedError` | The run was quarantined; it cannot act or spawn. |
| `CredentialNotFound` | A credential that is explicitly configured could not be loaded. |
| `HostedToolRefused` | A provider-hosted tool on a model request was denied, needs an approval, is a remote MCP server not in `registered_mcp_servers`, or could not be decided. The request was not sent. |
| `NativeToolModelRefused` | A model request to a class in `allowed_model_classes` (or, outside any run while one is live, to a class the gate cannot see) carried Pydantic AI native tools or a setting that is not plain chat. The request was not sent. |
| `UnknownModelClassRefused` | A governed run called a model class whose requests the gate cannot see and that is not in `allowed_model_classes`. The request was not sent. |
| `ProviderApiRefused` | A provider API whose tools live server-side (stored assistants, a Responses call that continues a stored response, realtime sessions) or an API the gate does not know was called in a governed run. The request was not sent. |
| `UnmarkedToolBindingRefused` | While a governed run is live, a provider request that binds tools was made outside any governed run's context (for example from a fresh `contextvars.Context` or a raw thread). The request was not sent. |
| `ValueError` | An `application_id` that is not a UUID, a `nested_agent_time_budget_seconds` that is not a positive integer, a `registered_mcp_servers` that is not a mapping of URL to name, an `allowed_model_classes` entry that is not a `module:qualname` name or a class, or `delegation_scope` mixed with the scope arguments of `spawn_subagent`. |

All of these except `PermissionError`, `AgentQuarantinedError`,
`CredentialNotFound` and `ValueError` are `WatchlightError`s from
`watchlight_core` (`ProviderApiRefused` and `UnmarkedToolBindingRefused` from
`watchlight_core.provider_sdk_gate`), except `NativeToolModelRefused` and
`UnknownModelClassRefused`, which are `WatchlightError`s from this package.

## Moving to Watchlight Beacon (Enterprise)

The Developer Edition decides with the engine inside your process. Watchlight
Beacon is the Enterprise server. Your agents and your plugin calls stay the
same. You change the backend:

```python
plugin = WatchlightPydanticAIPlugin(apdp_url="https://watchlight.your-company.example")
```

The plugin credential comes from your secret store or the environment, never
from source code. What changes when you move (configuration, identity, agent
ids, lineage and the features the Developer Edition refuses) is described once,
in the SDK README:
[Moving to Watchlight Beacon (Enterprise)](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-core/README.md#moving-to-watchlight-beacon-enterprise).

## Guarded tools

`functools.wraps` preserves the wrapped function's signature and docstring, so Pydantic AI's tool-schema introspection works unchanged and the decorator composes with `@agent.tool` and `@agent.tool_plain`.

If you pass `guarded_tool(action=…)`, write your policies for that action. The default is `execute`.

Use a generic verb (`execute`, `read`, `search`, `write`) or the tool's own name. A sub-agent's grant names tools, not verbs, so a custom verb (`action="lookup"` on `web_search`) is read as a different tool: the call is refused, and the sub-agent's run handle is invalidated, so every later call on it is refused too.

`RunHandle.guarded_tool()` (the decorator bound to a handle from `start_run`) is deprecated. It still authorizes each call on the run driving the agent at call time, and falls back to its own handle only when no instrumented run is active.

## Runs that cannot be governed do not run

Each instrumented entry point opens a governed run before the model is called. A refusal from Watchlight (for example `ScopeAttenuationDenied` when the delegation depth is exceeded, or `AgentNotRegistered`) is raised as is. Any other failure, such as an unreachable backend, is raised as `GovernanceUnavailable`. A call made from a run that has ended (for example from a task a tool started that outlives the run) is refused with `GovernanceUnavailable`.

When a run returns, its session is completed and `execution_completed` is emitted; a run that raises is terminated. For `run_stream_sync` the run closes with its result: it completes when the stream is fully consumed or `get_output()` returns, and it is terminated when consuming it raises, when the caller stops iterating before the run finished, or, as a last resort, when the result object is dropped unconsumed (reason `pydantic_ai_stream_abandoned`). Once the run is terminated, reading the result further (`get_output()`, the `stream_*` methods, `validate_response_output()`) raises `GovernanceUnavailable` instead of driving the run. The result is still a `StreamedRunResultSync`.

## Provider-hosted tools

A provider runs a hosted tool (web search, code execution, file search, a
remote MCP server, ...) on its own servers, inside the model call. Pydantic AI
calls these native tools (`WebSearchTool`, `CodeExecutionTool`,
`MCPServerTool`, `WebFetchTool`, ...), and the model class turns them into
fields of its provider request. No `@guarded_tool` sees them.

Every governed run (root or nested, from `run`, `run_sync`, `run_stream`,
`run_stream_events`, `iter` or `run_stream_sync`) marks its context for the provider SDK gate of
`watchlight-agent-sdk` until the run ends, however it ends. Each request the
`openai`, `anthropic` or `google-genai` SDK sends in that context is decided
on the body it is about to send, under the handle of the run that makes it (a
nested agent's request under the nested agent's handle): each hosted tool it
enables needs an allow (`execute` on the tool's name, for example
`web_search`). A deny, a required approval, an error, a timeout, or a remote
MCP server that is not in `registered_mcp_servers` raises `HostedToolRefused`
and the request is not sent. The gate never removes a tool to make a request
pass.

```python
wl = WatchlightPydanticAIPlugin(
    registered_mcp_servers={"https://mcp.example.com/mcp": "docs-mcp"},
)
```

The model rule. Every model request passes through its model class's
`request` or `request_stream` method, whoever makes it: an `Agent` run, the
`pydantic_ai.direct` functions, MCP sampling, or a fallback or wrapper model.
In a governed run each request is checked there, before the model is called:

- `OpenAIChatModel`, `OpenAIResponsesModel`, `AnthropicModel` and
  `GoogleModel` pass, and the SDK gate decides what they send. Each must use
  a client class the SDK itself exports (`AsyncOpenAI`, `AsyncAnthropic`,
  `genai.Client`, ...). Checked on that client: no method or descriptor of
  its class is replaced on the instance, and each resource it holds
  (`client.responses`, `client.chat`, a Vertex or Bedrock client's
  `messages`, ...) is the one the SDK itself builds, down to the methods it
  sends with. Plain configuration values (a Vertex `region` or `project_id`)
  are left as they are. For `google-genai`, every object the
  client holds is `google-genai`'s own and bound to the client's API client,
  and nothing is replaced on that API client. A model whose `request` or
  `request_stream` is replaced on the instance does not pass either.
- `FallbackModel`, `InstrumentedModel`, `ConcurrencyLimitedModel` and
  `WrapperModel` pass, and each model they call is checked in turn.
- A class listed in `allowed_model_classes` is plain chat only: a request
  that carries native tools, or any model setting other than `max_tokens`,
  `temperature`, `top_p`, `top_k`, `seed`, `presence_penalty`,
  `frequency_penalty`, `logit_bias`, `stop_sequences`, `timeout`,
  `request_timeout`, `max_retries`, `parallel_tool_calls`, `thinking`,
  `service_tier` and `cache` (for example `extra_body`, `extra_headers`,
  `tool_choice` or a provider-specific field), is refused with
  `NativeToolModelRefused`. `thinking`, `cache` and `service_tier` must
  have their documented scalar values (a `cache` configuration object is
  refused).
- Any other class is refused with `UnknownModelClassRefused`, even for
  plain chat: a subclass of one of the classes above, `FunctionModel`,
  `TestModel`, a custom model, a model on another provider SDK (Groq,
  Mistral, Bedrock, Hugging Face, ...) or a durable-execution wrapper.

The allow-list is per class, not per model name. Listing a class is your
statement that **no model name reachable through it has a hosted capability**:
nothing it can be asked for searches, browses, runs code or calls a remote
server on the provider's side. Watchlight cannot see what such a model does
on the provider, and a model that does it with no `tools` field in the
request passes the plain-chat check. Never list a class that can reach such a
model, for example `GroqModel` (its `compound` models search the web and run
code on their own) or `OpenRouterModel` (any model name with `:online` searches
the web). List only classes such as a model you run locally:

```python
wl = WatchlightPydanticAIPlugin(
    allowed_model_classes=["my_app.models:LocalChatModel"],  # a class, or its "module:qualname"
)
```

A class is known only as itself: a subclass of a listed class is not listed.

While a governed run is live in the process, a provider request that binds
tools outside any governed run's context is refused with
`UnmarkedToolBindingRefused`, and a request to a class the gate cannot see
that carries native tools or a setting that is not plain chat is refused with
`NativeToolModelRefused`. If a Watchlight wrap (of an SDK, of a model class's
request method, or of Pydantic AI's model request) was replaced, the run is
refused with `GovernanceUnavailable` before the model is called. A Pydantic AI
version whose model-request functions the plugin cannot find refuses
construction with `GovernanceUnavailable`.

**Conformance.** To run the conformance suite against this plugin (`watchlight-conformance watchlight_pydantic_ai`), the hosted-tool check sends its probe through whichever supported provider SDK is installed (`anthropic`, `openai` or `google-genai`, tried in that order), so install any one of them with the plugin and `watchlight-agent-sdk-testing`. With none installed the check fails, never skips. With Gemini the probe's hosted tools go on the request as Pydantic AI native tools, because `GoogleModel` takes no `extra_body`.

## Nested runs and declared roots

A tool body that calls another agent through `await`, `iter` or `asyncio.to_thread` keeps the run's context, and the agent is spawned as a governed sub-agent. A call through `loop.run_in_executor`, a `ThreadPoolExecutor`, a `threading.Thread` or a fresh `contextvars.Context` drops that context. Such a call is refused with `NestedRunEscapedError` (a `WatchlightError`) before its first model turn while any governed run is live in the process, including a deferred start that runs after the tool returned and a re-run of the same agent. It is not opened as an independent root. With no governed run live, a top-level call opens a root as before.

Runs that are meant to be independent roots at the same time, such as `asyncio.gather` of two agents or one agent per worker thread, are declared with `root_run()`, a context manager (sync or async) and a decorator:

```python
from watchlight_pydantic_ai import root_run

async def both():
    async def declared(agent, prompt):
        async with root_run():
            return await agent.run(prompt)

    return await asyncio.gather(declared(agent_a, "a"), declared(agent_b, "b"))

@root_run()
def worker(prompt):
    return agent.run_sync(prompt)
```

How a declared root is decided:
- It is decided by the server (`Action::"open_declared_root"`), which receives the root execution ids of the governed runs live in the process.
- A server refusal raises `DeclaredRootRefused` (`declared_root_forbidden`, `declared_root_invalid`), and the agent does not run.
- If the server does not confirm that it decided the declaration (an older server), the session is ended and the run is refused (`declared_root_unsupported`).
- The in-process Developer Edition engine refuses a declared root.
- `root_run()` entered inside a live governed run raises `NestedRunEscapedError`: an agent called there is a governed sub-agent.
- An agent whose sub-agent spawn was refused cannot start through `root_run()` while that run tree is live (`SpawnRefusedRootRunError`).
- There is no setting that turns this off.

A nested agent spawned this way names no time budget by default, so it inherits its parent's remaining time. To give nested agents a tighter budget, pass `nested_agent_time_budget_seconds=<seconds>` to `WatchlightPydanticAIPlugin(...)`. The plugin sends the value exactly as you set it and does not shorten it. If the parent cannot give that much, because it is more than the parent was granted, more than the parent has left, or more than the tenant's `subagent_time_budget_threshold_seconds` (default 3600), the spawn is refused and the nested agent does not run. A parent's remaining time shrinks as it works, so a budget that fits at the first level may be refused one level down; leave the setting unset to have each nested agent inherit what its parent has left.

## Governed egress

If the plugin is configured to route egress through the Watchlight proxy (`connect_proxy_url=` or `WATCHLIGHT_PROXY_URL`), a run is refused with `GovernanceUnavailable` when Watchlight issues no proxy token for it or the local CONNECT sidecar cannot be installed; it does not fall back to direct egress. When a run's setup fails after its session was opened, the plugin closes that session. **One governed run per process.** While a run owns the egress proxy, starting another run in the same process raises `SidecarRunActive` (a `GovernanceUnavailable`) and leaves the running one as it is. The owning run releases it when it ends, or when its session expires (3600 seconds) if it is never completed. Once the owner has ended, its proxy answers every new CONNECT with 403, so traffic fails rather than going direct. Run concurrent governed runs in separate processes.

## Attributing runs to an AI application

Every governed run can be attributed to the AI application the agent belongs to. Pass `application_id="<application UUID>"` to `WatchlightPydanticAIPlugin(...)`, or per run to `start_run(...)`, or set `WATCHLIGHT_APPLICATION_ID` in the environment — an explicit argument wins over the env var. The instrumentation opens runs with the plugin-level value, so a deployment attributes an agent without a code change. The id is sent on session create and bound to the run credential and to every sub-agent the run spawns; the server refuses the session if the agent is not a member of that application. An agent in exactly one application needs nothing here. The id is explicit configuration, never inferred from prompts or names, and it is an Enterprise feature: the in-process Developer Edition engine refuses it.

## Learn more

- **Documentation:** https://docs.watchlight.ai/de
- **Developer Edition** and **Enterprise:** https://watchlight.ai

## License

Apache-2.0.

## Trademarks

This is an independent integration built by Watchlight AI. It is not
affiliated with, endorsed by or sponsored by Pydantic. Pydantic AI and other
product names in this README belong to their respective owners. They are used
only to describe compatibility.
