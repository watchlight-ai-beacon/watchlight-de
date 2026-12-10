# Add Watchlight to an agent you already have

You do not have to rebuild your agent around Watchlight. This page shows how to
add it to an agent built on a framework, or to an MCP server, and what you see
when a call is denied.

There are two ways in:

- **A framework plugin.** If the agent is built on a supported framework, a
  plugin governs it from inside the agent process. It decides each tool call
  by your policy before the call runs.
- **The MCP policy enforcement point.** If the agent calls an MCP server, a
  [PEP](glossary.md#terms) sits in front of that server and decides every call
  that reaches it.

Neither changes how the agent is built. Every program on this page runs as
written, offline, on the Developer Edition engine inside your process: no
server, no account and no API key. Where a program needs a model, it uses a
small scripted stand-in, and the text says what to use in your application.

If you have not made a first `DENY` yet, start with the
[quickstart](quickstart.md).

## Choose your framework

| Your agent | Package | Python | What a denied call looks like | Section |
|---|---|---|---|---|
| LangChain v1 `create_agent` | `watchlight-langchain` | 3.10+ | The model gets a refusal as the tool's result | [LangChain](#langchain) |
| LangGraph graph (`StateGraph`, `ToolNode`) | `watchlight-langgraph` | 3.10+ | `ToolDenied` is raised | [LangGraph](#langgraph) |
| DeepAgents `create_deep_agent` | `watchlight-deepagents` | 3.11+ | The model gets a refusal as the tool's result | [DeepAgents](#deepagents) |
| Pydantic AI | `watchlight-pydantic-ai` | 3.11+ | `authorize_action` returns `False` | [Pydantic AI and the Claude Agent SDK](#pydantic-ai-and-the-claude-agent-sdk) |
| Claude Agent SDK | `watchlight-claude-agent` | 3.10+ | `authorize_action` returns `False` | [Pydantic AI and the Claude Agent SDK](#pydantic-ai-and-the-claude-agent-sdk) |
| Google ADK | `watchlight-adk` | 3.11+ | The model gets a refusal as the tool's result | [Google ADK](#google-adk) |
| Strands Agents | `watchlight-strands` | 3.10+ | The model gets a refusal as the tool's result | [Strands Agents](#strands-agents) |
| AWS Bedrock runtime (`converse`) | `watchlight-bedrock` | 3.10+ | `BedrockToolUseRefused` is raised | [AWS Bedrock](#aws-bedrock) |
| Microsoft Agent Framework | `watchlight-msaf` | 3.10+ | Lineage only: your own gate raises | [Microsoft Agent Framework](#microsoft-agent-framework) |
| CrewAI, AutoGen, OpenAI Agents SDK, plain Python | `watchlight` | 3.9+ | `Denied` is raised | [No plugin for your framework](#no-plugin-for-your-framework) |
| An MCP server | `watchlight[mcp]` | 3.10+ | The call never reaches the server | [An MCP server](#an-mcp-server) |

On Node, `@watchlight/sdk` provides `governedHooks()` for the Claude Agent SDK
and `governTool()` for LangChain and LangGraph.js; see
[the TypeScript / Node lane](typescript.md).

## A framework agent

Each enforcing plugin decides a call before it runs and refuses anything
unclear: an unreachable engine, a timeout, or an answer it cannot read is a
denial. Its decisions and the run's lifecycle are recorded in
`.watchlight/audit.jsonl`, the [audit trail](glossary.md#terms), with names
and verdicts but never argument values. The Microsoft Agent Framework plugin is
the exception: it records lineage only and decides nothing, so its section
adds a gate of your own.

Two words come up in every section:

- A **run** is one governed execution of an agent, from its first call to its
  end. The plugin opens it and closes it, and records its start and end.
- A **run handle** is the object a run gives your code. You ask it to
  authorize an action, and you spawn sub-agents from it. See
  [the glossary](glossary.md#terms).

A plugin authorizes as `Agent::"<agent id>"`, an id the engine derives from the
agent's name, so a policy matches the agent with `principal.name == "<name>"`.
See [write a policy that matches a plugin's agent](#write-a-policy-that-matches-a-plugins-agent).

### LangChain

`watchlight-langchain` replaces `create_agent` with `create_governed_agent`. It
decides every tool call before it runs, as `Action::"execute"` on
`Resource::"<tool name>"`, and checks every model call before its request is
sent.

```bash
pip install watchlight-langchain "watchlight-engine>=0.2.5,<0.3"
```

Save as `langchain_agent.py` and run `python langchain_agent.py`:

```python
import asyncio

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from watchlight_core import InProcessClient
from watchlight_langchain import WatchlightLangChainPlugin, create_governed_agent

# A tool call is Action::"execute" on Resource::"<tool name>".
POLICIES = [
    {
        "name": "search-only",
        "code": 'permit(principal is Agent, action == Action::"execute", resource == Resource::"search_web") '
                'when { principal.name == "research-agent" };',
    },
]


@tool
def search_web(query: str) -> str:
    """Search the web."""
    return f"results for {query}"


@tool
def send_email(to: str) -> str:
    """Send an email."""
    return f"sent to {to}"


class ScriptedChatModel(GenericFakeChatModel):
    """Stands in for ChatAnthropic or ChatOpenAI: replays two tool calls, binds no tools."""

    def bind_tools(self, tools, **kwargs):
        return self


model = ScriptedChatModel(messages=iter([
    AIMessage(content="", tool_calls=[{"name": "search_web", "args": {"query": "Q3 filings"}, "id": "c1"}]),
    AIMessage(content="", tool_calls=[{"name": "send_email", "args": {"to": "cfo@example.com"}, "id": "c2"}]),
    AIMessage(content="done"),
]))

plugin = WatchlightLangChainPlugin(
    governance=InProcessClient(POLICIES),                       # the in-process engine
    allowed_model_classes=[f"{__name__}:ScriptedChatModel"],    # only for the stand-in model
)
agent = create_governed_agent(model, [search_web, send_email], agent_slug="research-agent", plugin=plugin)


async def main() -> None:
    result = await agent.ainvoke({"messages": [{"role": "user", "content": "Find the Q3 filings and email them."}]})
    for message in result["messages"]:
        if message.type == "tool":
            print(message.name, message.status, message.content)


asyncio.run(main())
```

It prints:

```text
search_web success results for Q3 filings
send_email error Watchlight refused this action. The tool did not run.
```

It also prints three lines on stderr that name `ScriptedChatModel` as an
allowed model class. In your application, pass a real model, such as
`"anthropic:claude-sonnet-5-5"` with `langchain-anthropic` installed and
`ANTHROPIC_API_KEY` set, and leave out `allowed_model_classes`.

**What a deny looks like.** The denied tool's body never runs. The model gets
the tool message `Watchlight refused this action. The tool did not run.`, with
status `error`, in place of the result.

**What to catch.** Nothing, for a denied tool: a refusal is a tool message, not
an exception. The plugin raises `GovernanceUnavailable` when a run cannot be
opened, for example on a synchronous `agent.invoke(...)`; use
`await agent.ainvoke(...)`. It also raises `GovernanceUnavailable` when it is
built with no backend: pass `governance=InProcessClient(...)` for the Developer
Edition, or `apdp_url=` or `WATCHLIGHT_APDP_URL` for Enterprise. An
`intent_enforcement_mode` other than `brownfield` or `greenfield` raises
`ValueError` when it is built. The
[plugin README](../integrations/plugins/python/watchlight-langchain/README.md#errors)
lists every error, sub-agents and the settings.

### LangGraph

`watchlight-langgraph` decides every tool a LangGraph `ToolNode` runs inside a
governed run, before it runs, with no check written by hand. It asks for
`Action::"execute"` on `Resource::"<tool name>"`, so a policy that permits only
`read` denies every `ToolNode` tool:

```cedar
permit(principal is Agent, action == Action::"execute", resource == Resource::"web_search")
when { principal.name == "research-agent" };
```

```bash
pip install 'watchlight[langgraph]>=0.15.1'
```

The framework extras of `watchlight` hold each plugin to one release line:

| Extra | Plugin | `watchlight-agent-sdk` |
|---|---|---|
| `[langgraph]` | `watchlight-langgraph>=0.7.0,<0.8` (0.6 with `watchlight` 0.15.1) | `>=0.12.6,<0.13` |
| `[pydantic-ai]` | `watchlight-pydantic-ai>=0.5.1,<0.6` | `>=0.12.5,<0.13` |
| `[claude-agent]` | `watchlight-claude-agent>=0.3.2,<0.4` | `>=0.12.5,<0.13` |

The extras need Python 3.10 or later, and `[pydantic-ai]`, `[deepagents]` and
`[all]` need 3.11 or later. With `>=0.15.1`, as every install line here gives
it, pip refuses the install on an older Python. Without a version, pip may pick
an older `watchlight` whose extras install older plugins; always pin
`>=0.15.1`.

#### LangGraph: declare the run's objective first

This section describes `watchlight` 0.16.0, which installs
`watchlight-langgraph` 0.7. The install line above, `>=0.15.1`, installs
`watchlight-langgraph` 0.6 until 0.16.0 is published. What changes from 0.6
to 0.7 is in [breaking changes, 0.16.0](breaking-changes.md#0160). With 0.7,
declare the run's [objective](glossary.md#terms) before the run's first call. The objective is
one sentence that says what the run is for, such as "Collect the Q3 filings".
You, the operator, set it. The agent does not.

Do it on the first line of the `async with` block. With `watchlight` 0.16.0,
this program runs as it is. It has one tool the policy allows and one it does not:

```python
import asyncio

from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from watchlight.langgraph import governed_plugin
from watchlight_langgraph.governance import ToolDenied

# The ToolNode gate asks for `execute` on `Resource::"<tool name>"`.
POLICIES = [
    {
        "name": "allow-web-search",
        "code": 'permit(principal is Agent, action == Action::"execute", resource == Resource::"web_search") '
                'when { principal.name == "research-agent" };',
    },
]


@tool
def web_search(q: str) -> str:
    """Search the web."""
    return f"results for: {q}"


@tool
def wipe_disk(q: str) -> str:
    """Delete everything."""
    return "wiped"


builder = StateGraph(MessagesState)
builder.add_node("tools", ToolNode([web_search, wipe_disk]))
builder.add_edge(START, "tools")
builder.add_edge("tools", END)
graph = builder.compile()


def ask_for(tool_name: str) -> dict:
    # Stands in for a model message that asks for one tool call.
    call = {"name": tool_name, "args": {"q": "Q3 filings"}, "id": f"call-{tool_name}"}
    return {"messages": [AIMessage(content="", tool_calls=[call])]}


plugin = governed_plugin(POLICIES)


async def main() -> None:
    async with await plugin.start_run("research-agent") as handle:
        # First: declare the objective.
        cb = handle.callback_handler(declared_intent_objective="Collect the Q3 filings")
        # Then: run the graph.
        result = await graph.ainvoke(ask_for("web_search"), config={"callbacks": [cb]})
        print("ALLOW web_search:", result["messages"][-1].content)
        try:
            await graph.ainvoke(ask_for("wipe_disk"), config={"callbacks": [cb]})
        except ToolDenied:
            # Report the denial. The tool did not run; never retry it another way.
            print("DENY  wipe_disk: refused before it ran")


asyncio.run(main())
```

It prints:

```text
ALLOW web_search: results for: Q3 filings
DENY  wipe_disk: refused before it ran
```

**What a deny looks like.** The denied tool's body never runs, and
`graph.ainvoke` raises.

**What to catch.** `ToolDenied`, from `watchlight_langgraph.governance`.

With `watchlight-langgraph` 0.7, the run's first call writes the run's start
record, `execution_started`: the record that says the run began. That record
carries the objective. Each run writes one.

If you declare the objective after the first call, `callback_handler` raises
this error, and nothing is recorded:

```text
watchlight_core.errors.WatchlightContractError: the run's execution_started was already written; declare the run's objective before the run's first call
```

If you declare a second, different objective in the same run, it raises:

```text
watchlight_core.errors.WatchlightContractError: the run already holds a different declared objective; a run declares one objective
```

From `watchlight-langgraph` 0.7.1, the objective must be a non-empty string
(see
[breaking changes, 0.16.0](breaking-changes.md#langgraph-a-declared-objective-must-be-a-non-empty-string)
for the upgrade command). Whitespace is collapsed first, so a
string of spaces counts as empty. An empty string, a whitespace-only string,
or a value that is not a string (a dict, a number) raises this error, and
nothing is recorded:

```text
watchlight_core.errors.WatchlightContractError: declared_intent_objective must be a non-empty string (got a blank string); pass None to declare no objective
```

The handle still accepts a valid objective after that error.

The same objective twice is accepted. If you declare no objective (leave the
argument out, or pass `None`), the run has none. Watchlight never guesses one
from the graph's input. To move code
written for `watchlight-langgraph` 0.6, see
[breaking changes, 0.16.0](breaking-changes.md#0160).

Enter the run with `async with`: a graph that runs outside an open run is
refused. The
[plugin README](../integrations/plugins/python/watchlight-langgraph/README.md)
covers sub-agents, model calls and OpenTelemetry export.

### DeepAgents

`watchlight-deepagents` replaces `create_deep_agent` with
`create_governed_deep_agent`. It decides every tool call, filesystem call and
sub-agent spawn before it runs. A tool is decided on
`Resource::"deepagents://tool/<tool name>"`, with the action taken from the
tool's name (`search_*` is `read`).

```bash
pip install watchlight-deepagents "watchlight-engine>=0.2.5,<0.3"
```

Save as `deep_agent.py` and run `python deep_agent.py`:

```python
import asyncio

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from watchlight_core import InProcessClient
from watchlight_deepagents import WatchlightDeepAgentsPlugin, create_governed_deep_agent

# A tool call is decided on Resource::"deepagents://tool/<tool name>";
# search_* is the action read.
POLICIES = [
    {"name": "search-only",
     "code": 'permit(principal is Agent, action == Action::"read", resource == Resource::"deepagents://tool/search_docs") '
             'when { principal.name == "research-agent" };'},
]


@tool
def search_docs(query: str) -> str:
    """Search the internal documentation."""
    return "3 matching documents"


@tool
def delete_records(table: str) -> str:
    """Delete every record in a table."""
    return "deleted"


class ScriptedChatModel(GenericFakeChatModel):
    """Stands in for ChatAnthropic or ChatOpenAI: replays two tool calls, binds no tools."""

    def bind_tools(self, tools, **kwargs):
        return self


model = ScriptedChatModel(messages=iter([
    AIMessage(content="", tool_calls=[{"name": "search_docs", "args": {"query": "Q3"}, "id": "c1"}]),
    AIMessage(content="", tool_calls=[{"name": "delete_records", "args": {"table": "customers"}, "id": "c2"}]),
    AIMessage(content="done"),
]))

plugin = WatchlightDeepAgentsPlugin(
    governance=InProcessClient(POLICIES),                       # the in-process engine
    allowed_model_classes=[f"{__name__}:ScriptedChatModel"],    # only for the stand-in model
)
agent = create_governed_deep_agent(model=model, tools=[search_docs, delete_records],
                                   agent_slug="research-agent", plugin=plugin)


async def main() -> None:
    result = await agent.ainvoke({"messages": [{"role": "user", "content": "Find the Q3 docs, then clean up."}]})
    for message in result["messages"]:
        if message.type == "tool":
            print(message.name, message.status, message.content)


asyncio.run(main())
```

It prints:

```text
search_docs success 3 matching documents
delete_records error Denied by Watchlight policy.
```

In your application, use a supported chat model class (`ChatAnthropic`,
`ChatOpenAI`, `AzureChatOpenAI`, `ChatXAI` or `ChatGoogleGenerativeAI`) with its
API key, and leave out `allowed_model_classes`.

**What a deny looks like.** The body never runs, and the model gets the tool
message `Denied by Watchlight policy.` with status `error`.

**What to catch.** Nothing, for a denied tool. A model class the plugin cannot
see raises `UnknownModelClassRefused` before the request is sent. The
[plugin README](../integrations/plugins/python/watchlight-deepagents/README.md)
covers sub-agent scopes and the filesystem tools.

### Pydantic AI and the Claude Agent SDK

For Pydantic AI and the Claude Agent SDK, `watchlight.<framework>.governed_plugin`
gives you a plugin whose run handle decides each action your code asks about.
The same program works for LangGraph too.

```bash
pip install 'watchlight[pydantic-ai]>=0.15.1'    # Pydantic AI (Python 3.11+)
pip install 'watchlight[claude-agent]>=0.15.1'   # the Claude Agent SDK
```

The versions each extra installs are in the [LangGraph](#langgraph) section.

Save as `handle_agent.py` and run `python handle_agent.py`:

```python
import asyncio

from watchlight.pydantic_ai import governed_plugin   # or watchlight.claude_agent / watchlight.langgraph

# A plugin authorizes as Agent::"<agent id>"; principal.name is the agent name.
POLICIES = [
    {
        "name": "research-agent-reads",
        "code": 'permit(principal is Agent, action == Action::"read", resource) '
                'when { principal.name == "research-agent" };',
    },
]

plugin = governed_plugin(POLICIES)   # the in-process engine: no server, no network


async def main() -> None:
    async with await plugin.start_run("research-agent") as handle:
        if await handle.authorize_action("read", "tool/web_search"):
            print("ALLOW read   tool/web_search")
        if not await handle.authorize_action("delete", "tool/records"):
            print("DENY  delete tool/records: refused before it ran")


asyncio.run(main())
```

It prints:

```text
ALLOW read   tool/web_search
DENY  delete tool/records: refused before it ran
```

`governed_plugin` also takes the path of a [policy file](policy-files.md), such
as `governed_plugin("watchlight.policy.json")`.

**What a deny looks like.** `handle.authorize_action` returns `False`, and the
decision is recorded as a `Deny`. Your code must not run the action.

**What to catch.** Nothing: the answer is the return value. Pydantic AI's
`@guarded_tool()` and the Claude Agent SDK's `PreToolUse` hooks make the same
check for you before each tool runs; see the
[Pydantic AI README](../integrations/plugins/python/watchlight-pydantic-ai/README.md)
and the
[Claude Agent SDK README](../integrations/plugins/python/watchlight-claude-agent/README.md).

`watchlight-pydantic-ai` instruments `pydantic_ai.Agent` for one plugin per
process: a second `governed_plugin()` in the same process raises
`GovernanceUnavailable` until you call
`watchlight_pydantic_ai.uninstall_instrumentation()`.

### Google ADK

`watchlight-adk` is an ADK plugin you register on the runner. It decides every
model turn, tool call, built-in tool and sub-agent spawn before it runs. A
model turn is `Action::"chat"` on `Model::"gemini-chat"`. A tool call is a verb
taken from the tool's name (`read_*` is `read`, `delete_*` is `delete`, no match
is `execute`) on `Tool::"<tool name>"`.

```bash
pip install watchlight-adk "watchlight-engine>=0.2.5,<0.3"
```

Save as `adk_agent.py` and run `python adk_agent.py`:

```python
import asyncio
from typing import AsyncGenerator, List

from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.adk.runners import InMemoryRunner
from pydantic import PrivateAttr
from watchlight_adk import WatchlightPlugin
from watchlight_core import InProcessClient

# A model turn is Action::"chat" on Model::"gemini-chat". A tool call is
# Action::"<verb>" on Tool::"<tool name>"; read_* is read, delete_* is delete.
POLICIES = [
    {"name": "model-turns",
     "code": 'permit(principal is Agent, action == Action::"chat", resource == Model::"gemini-chat") '
             'when { principal.name == "agent-research-agent" };'},
    {"name": "read-reports",
     "code": 'permit(principal is Agent, action == Action::"read", resource == Tool::"read_report") '
             'when { principal.name == "agent-research-agent" };'},
]


def read_report(name: str) -> dict:
    """Read a report."""
    return {"result": f"contents of {name}"}


def delete_report(name: str) -> dict:
    """Delete a report."""
    return {"result": "deleted"}


def call(tool: str, **args) -> LlmResponse:
    return LlmResponse.model_validate(
        {"content": {"role": "model", "parts": [{"function_call": {"name": tool, "args": args}}]}})


class ScriptedLlm(BaseLlm):
    """Stands in for a Gemini model: asks for one tool call per turn."""

    _turns: List[LlmResponse] = PrivateAttr(default_factory=lambda: [
        call("read_report", name="q3"), call("delete_report", name="q3")])

    async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False) -> AsyncGenerator[LlmResponse, None]:
        yield self._turns.pop(0) if self._turns else LlmResponse.model_validate(
            {"content": {"role": "model", "parts": [{"text": "done"}]}})


my_agent = LlmAgent(name="research_agent", model=ScriptedLlm(model="scripted"), tools=[read_report, delete_report])

plugin = WatchlightPlugin(agent_slug="agent-research-agent", root_agent_name="research_agent")
plugin.apdp = InProcessClient(POLICIES)   # the in-process engine


async def main() -> None:
    runner = InMemoryRunner(agent=my_agent, app_name="research", plugins=[plugin])   # Watchlight first
    for event in await runner.run_debug("Read the Q3 report, then delete it", quiet=True):
        for part in (event.content.parts if event.content else None) or []:
            if part.function_response is not None:
                print(part.function_response.name, "->", part.function_response.response["result"])


asyncio.run(main())
```

It prints (the agent id is the same on every run):

```text
read_report -> contents of q3
delete_report -> ACTION BLOCKED: Watchlight AI Agent Runtime Governance denied this request. Agent '0429b337-3627-5c19-b820-83ce0cae8579' does not have permission to delete 'delete_report'. This is a permanent policy restriction. Do not attempt this action again. Tell the user: 'This action was denied by Watchlight AI Agent Runtime Governance. The 0429b337-3627-5c19-b820-83ce0cae8579 role is not authorized to delete delete_report.'
```

On stderr it also prints a `[DENY]` line for the refused call, and ADK's own
notes about token usage. In your application, give the agent a Gemini model,
such as `model="gemini-2.5-flash"`, with `GOOGLE_API_KEY` set. Without the
`model-turns` policy, the agent's first model turn is refused.

**What a deny looks like.** The tool body never runs. The model gets a result
that starts with `ACTION BLOCKED:` in place of the tool's result.

**What to catch.** Nothing, for a denied tool or turn: the refusal is what the
model reads. Building the plugin raises `ValueError` when `agent_slug` or
`root_agent_name` is missing, and `CredentialNotFound` when a credential is
configured but incomplete, such as `WATCHLIGHT_PLUGIN_TOKEN` without
`WATCHLIGHT_TENANT_ID`. The
[plugin README](../integrations/plugins/python/watchlight-adk/README.md)
covers sub-agents, built-in tools and live sessions.

### Strands Agents

`watchlight-strands` is a Strands plugin you add to the root agent. It decides
every tool call before it runs, as `Action::"execute"` on
`Resource::"<tool name>"`, and governs the agents the root reaches as
sub-agents.

```bash
pip install watchlight-strands "watchlight-engine>=0.2.5,<0.3"
```

Save as `strands_agent.py` and run `python strands_agent.py`:

```python
import json

from strands import Agent, tool
from strands.models import Model
from watchlight_core import InProcessClient
from watchlight_strands import WatchlightStrandsPlugin

# A tool call is Action::"execute" on Resource::"<tool name>".
POLICIES = [
    {"name": "search-only",
     "code": 'permit(principal is Agent, action == Action::"execute", resource == Resource::"search_docs") '
             'when { principal.name == "agent-research-agent" };'},
]


@tool
def search_docs(query: str) -> str:
    """Search the internal documentation."""
    return "3 matching documents"


@tool
def delete_records(table: str) -> str:
    """Delete every record in a table."""
    return "deleted"


class ScriptedModel(Model):
    """Stands in for BedrockModel or AnthropicModel: asks for one tool call per turn."""

    def __init__(self, *calls):
        self.calls = list(calls)

    def update_config(self, **model_config):
        return None

    def get_config(self):
        return {}

    async def structured_output(self, output_model, prompt, system_prompt=None, **kwargs):
        raise NotImplementedError
        yield

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        yield {"messageStart": {"role": "assistant"}}
        if self.calls:
            name, args = self.calls.pop(0)
            yield {"contentBlockStart": {"start": {"toolUse": {"toolUseId": name, "name": name}}}}
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(args)}}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "tool_use"}}
        else:
            yield {"contentBlockDelta": {"delta": {"text": "done"}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "end_turn"}}


plugin = WatchlightStrandsPlugin(
    agent_slug="agent-research-agent",
    governance=InProcessClient(POLICIES),   # the in-process engine
)
agent = Agent(
    name="research_agent",
    model=ScriptedModel(("search_docs", {"query": "Q3"}), ("delete_records", {"table": "customers"})),
    tools=[search_docs, delete_records],
    plugins=[plugin],                       # on the root agent only
    callback_handler=None,
)

agent("Find the Q3 docs, then clean up the customers table")
for message in agent.messages:
    for block in message["content"]:
        if "toolResult" in block:
            result = block["toolResult"]
            print(result["toolUseId"], result["status"], result["content"][0]["text"])
```

It prints:

```text
search_docs success 3 matching documents
delete_records error Denied by Watchlight policy. The tool was not run.
```

On stderr it also prints `[DENY] delete_records`. In your application, use any
Strands model class, such as `BedrockModel` with AWS credentials or
`AnthropicModel` with an API key.

**What a deny looks like.** The plugin cancels the call, the body never runs,
and the model gets the tool result `Denied by Watchlight policy. The tool was
not run.` with status `error`.

**What to catch.** Nothing, for a denied tool. An invocation raises before the
first model turn when its run cannot be opened. With no `agent_slug` and no
`agent_map` entry for the root, it raises `AgentNotIdentified` (a
`GovernanceUnavailable`, from `watchlight_strands`). The
[plugin README](../integrations/plugins/python/watchlight-strands/README.md)
covers sub-agents, MCP tools and human approval.

### AWS Bedrock

`watchlight-bedrock` governs a workload that calls the Bedrock runtime itself
(`converse`, `converse_stream`, `invoke_model`) and runs the tools the model
asks for. It decides every `toolUse` in a model response before your code sees
it, as `Action::"execute"` on `Resource::"<tool name>"`. It also covers Bedrock
Agents; see the README.

```bash
pip install watchlight-bedrock boto3 "watchlight-engine>=0.2.5,<0.3"
```

Save as `bedrock_agent.py` and run `python bedrock_agent.py`. botocore's
`Stubber` answers the model calls, so nothing is sent to AWS and no credentials
are needed:

```python
import asyncio

import boto3
from botocore import UNSIGNED
from botocore.config import Config
from botocore.stub import Stubber
from watchlight_bedrock import BedrockToolUseRefused, WatchlightBedrockPlugin
from watchlight_core import InProcessClient

# Each toolUse is Action::"execute" on Resource::"<tool name>".
POLICIES = [
    {"name": "balance-only",
     "code": 'permit(principal is Agent, action == Action::"execute", resource == Resource::"lookup_balance") '
             'when { principal.name == "payments-agent" };'},
]

MODEL_ID = "anthropic.claude-sonnet-4-5-20250929-v1:0"
ARGS = {"json": {"type": "object", "properties": {"account": {"type": "string"}}}}
TOOL_CONFIG = {"tools": [{"toolSpec": {"name": n, "description": n, "inputSchema": ARGS}}
                         for n in ("lookup_balance", "send_payment")]}


def model_asks_for(tool: str) -> dict:
    """A Converse response in which the model asks for one tool call."""
    use = {"toolUse": {"toolUseId": f"tu_{tool}", "name": tool, "input": {"account": "acct-1"}}}
    return {"output": {"message": {"role": "assistant", "content": [use]}}, "stopReason": "tool_use",
            "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2}, "metrics": {"latencyMs": 1}}


# Stands in for Bedrock: botocore's Stubber answers the two converse calls, so
# nothing is sent to AWS and no credentials are needed.
client = boto3.client("bedrock-runtime", region_name="us-east-1", config=Config(signature_version=UNSIGNED))
stub = Stubber(client)
stub.add_response("converse", model_asks_for("lookup_balance"))
stub.add_response("converse", model_asks_for("send_payment"))
stub.activate()

plugin = WatchlightBedrockPlugin()
plugin.apdp = InProcessClient(POLICIES)   # the in-process engine


async def main() -> None:
    async with await plugin.start_run("payments-agent") as run:
        runtime = run.bedrock_runtime(client)   # every model call on it is governed
        messages = [{"role": "user", "content": [{"text": "Check my balance, then pay"}]}]
        for _ in range(2):
            try:
                response = await runtime.converse(modelId=MODEL_ID, messages=messages, toolConfig=TOOL_CONFIG)
                for block in response["output"]["message"]["content"]:
                    print("ALLOW", block["toolUse"]["name"])   # your code runs the tool here
            except BedrockToolUseRefused as refused:
                print("DENY ", refused)
                # Tell the model none of this turn's tools ran; never retry them another way.
                messages.append(refused.assistant_message)
                messages.append({"role": "user", "content": refused.tool_results()})
                break


asyncio.run(main())
```

It prints:

```text
ALLOW lookup_balance
DENY  Watchlight refused the tool call 'send_payment' (denied); no tool call of this turn may run
```

In your application, create the client with `boto3.client("bedrock-runtime")`
and let boto3 find AWS credentials from its normal chain, and leave out the
`Stubber`. Never put AWS keys in code. The wrapped clients need boto3 and
botocore 1.35.74 or later.

**What a deny looks like.** The model's response is withheld, so none of that
turn's tool calls run. `refused.tool_results()` builds the error results to send
back to the model.

**What to catch.** `BedrockToolUseRefused`. Its `reason` is `denied`,
`approval_required`, `unavailable`, `undeclared_tool`, `undeclared_argument` or
`malformed`. A provider-hosted tool the policy refuses raises
`HostedToolRefused` before the request is sent. The
[plugin README](../integrations/plugins/python/watchlight-bedrock/README.md)
covers Bedrock Agents, action-group Lambdas and which workloads are covered.

### Microsoft Agent Framework

`watchlight-msaf` records value-free lineage for a Microsoft Agent Framework
agent. **It does not enforce anything**: it never blocks, changes or denies a
call. To block a tool, your own middleware asks the engine before each call and
refuses it unless the answer is `Allow`. This program does both.

```bash
pip install watchlight watchlight-msaf "agent-framework-core>=1.19,<1.20"
```

Save as `msaf_agent.py` and run `python msaf_agent.py`:

```python
import asyncio
import json

from agent_framework import (
    Agent, BaseChatClient, ChatMiddlewareLayer, ChatResponse, Content, FunctionInvocationLayer,
    FunctionMiddleware, Message, MiddlewareFailure, tool,
)
from watchlight.inprocess import in_process_backend
from watchlight_msaf import translate_msaf_events

# Your gate asks for Action::"execute" on Resource::"<tool name>".
POLICIES = [
    {"name": "search-only",
     "code": 'permit(principal is Agent, action == Action::"execute", resource == Resource::"search_docs") '
             'when { principal.name == "research-agent" };'},
]


@tool
def search_docs(query: str) -> str:
    """Search the internal documentation."""
    return "3 matching documents"


@tool
def delete_records(table: str) -> str:
    """Delete every record in a table."""
    return "deleted"


class ScriptedChatClient(FunctionInvocationLayer, ChatMiddlewareLayer, BaseChatClient):
    """Stands in for your chat client: asks for one tool call, then answers."""

    def __init__(self, tool_name: str) -> None:
        super().__init__()
        self.tool_name, self.turn = tool_name, 0

    async def _answer(self) -> ChatResponse:
        self.turn += 1
        if self.turn == 1:
            call = Content.from_function_call(call_id="c1", name=self.tool_name, arguments={"query": "x"})
            return ChatResponse(messages=[Message(role="assistant", contents=[call])])
        return ChatResponse(messages=[Message(role="assistant", contents=["done"])])

    def _inner_get_response(self, *, messages, stream, options, **kwargs):
        return self._answer()


class ToolDenied(MiddlewareFailure):
    """The policy did not allow the tool. A MiddlewareFailure ends the run."""


class WatchlightGate(FunctionMiddleware):
    """Your code, not the plugin: decide each tool call before it runs."""

    def __init__(self, client, agent, session):
        self.client, self.agent, self.session = client, agent, session
        self.captures = []   # what translate_msaf_events turns into lineage

    async def process(self, context, call_next):
        name = context.function.name
        self.captures.append({"hook": "tool_invocation_start", "tool_name": name,
                              "tool_args": dict(context.arguments or {})})
        try:
            decision = await self.client.authorize(
                principal=f'Agent::"{self.agent["id"]}"', action="execute", resource=name,
                session_id=self.session.session_id, run=self.session.run)
        except Exception as exc:   # no decision is a refusal
            raise ToolDenied(f"{name}: no decision") from exc
        if decision.get("decision") != "Allow":
            raise ToolDenied(f"{name}: denied by policy")
        await call_next()


async def main() -> None:
    client = in_process_backend(POLICIES)   # the in-process engine; it records every decision
    agent = await client.resolve_agent("research-agent")
    session = await client.create_session(agent_id=agent["id"])
    gate = WatchlightGate(client, agent, session)

    def build(tool_name: str) -> Agent:
        return Agent(client=ScriptedChatClient(tool_name), tools=[search_docs, delete_records], middleware=[gate])

    print("ALLOW search_docs ->", (await build("search_docs").run("Find the docs")).text)
    try:
        await build("delete_records").run("Clean up")
    except ToolDenied as denied:
        # Report the denial. The tool did not run; never retry it another way.
        print("DENY ", denied)

    # Lineage: value-free events (tool names and argument types, never values).
    events = translate_msaf_events(captures=gate.captures, execution_id=session.execution_id,
                                   agent_id=agent["id"], session_id=session.session_id)
    await client.publish_events(session.run, events)
    await client.complete_session(session.run)


asyncio.run(main())

# The audit trail holds one decision record per tool call, and the lineage.
with open(".watchlight/audit.jsonl", encoding="utf-8") as trail:
    for line in trail:
        record = json.loads(line)
        if record.get("event") == "decision":
            print("AUDIT", record["intent"], record["resource"], record["decision"])
```

Run in an empty directory, it prints:

```text
ALLOW search_docs -> done
DENY  delete_records: denied by policy
AUDIT execute search_docs Allow
AUDIT execute delete_records Deny
```

`in_process_backend` from the `watchlight` package writes one decision record
for every `authorize` it answers. A bare `watchlight_core.InProcessClient`
decides the same way but writes no decision record, so use
`in_process_backend` for your gate. The lineage events go to the same file. In
your application, use your real Agent Framework chat client; the middleware is
the same.

**What a deny looks like.** Your gate raises before the tool body runs, the
agent run ends, and the trail holds a `Deny` record. Without such a gate,
nothing is denied.

**What to catch.** Your own `MiddlewareFailure` subclass, here `ToolDenied`,
raised from `agent.run(...)`. The
[plugin README](../integrations/plugins/python/watchlight-msaf/README.md#wiring-in-authorization)
says what each hook records.

### No plugin for your framework

CrewAI, AutoGen, the OpenAI Agents SDK and plain Python have no plugin.
Decorate each tool function with `@govern.tool`, as in the
[quickstart](quickstart.md#2-govern-a-tool). A denied call raises `Denied`, and
its body never runs. The recipe
[`examples/recipes/core/govern_tool.py`](../examples/recipes/core/govern_tool.py)
adds a sub-agent and the audit trail.

### Moving to Enterprise: `WATCHLIGHT_APDP_URL`

`WATCHLIGHT_APDP_URL` is the address of a Watchlight Enterprise
[policy service](glossary.md#terms), such as `https://watchlight.example.com`.
You need it only when you run against Enterprise.

- **When it is not set**, `watchlight.<framework>.governed_plugin` decides with
  the Developer Edition engine inside your process. It uses the policies you
  passed, and writes the audit trail to `.watchlight/audit.jsonl`. Every
  program on this page runs this way.
- **When it is set**, the same code sends every decision to that service. The
  policies you passed to `governed_plugin` are not used: the service holds the
  policies and records the decisions. The service needs a credential, such as
  `WATCHLIGHT_PLUGIN_TOKEN` with `WATCHLIGHT_TENANT_ID`. A plain `http://`
  address to a host that is not `localhost`, `127.0.0.1` or `::1` raises
  `InsecureChannelError` when the plugin is built. It does not raise when
  `WATCHLIGHT_APDP_ALLOW_PLAINTEXT=true` is set; set that only for a server
  reachable on a private bridge that never leaves the host or node.

```python
plugin = governed_plugin("watchlight.policy.json")   # WATCHLIGHT_APDP_URL set → networked; unset → in-process
```

`governed_plugin` chooses the backend itself, and a call site cannot replace
that choice: from `watchlight` 0.13.0 on, passing `governance=` or `apdp_url=`
raises `TypeError` naming the keyword, before anything is built. To run a plugin against a backend object of
your own, construct the framework plugin directly. A plugin built this way uses
the `governance=` object you pass and ignores `WATCHLIGHT_APDP_URL`:

| Module | Construct instead |
|---|---|
| `watchlight.langgraph` | `watchlight_langgraph.WatchlightLangGraphPlugin(governance=...)` |
| `watchlight.pydantic_ai` | `watchlight_pydantic_ai.WatchlightPydanticAIPlugin(governance=...)` |
| `watchlight.claude_agent` | `watchlight_claude_agent.WatchlightClaudeAgentSDKPlugin(governance=...)` |

If the plugin package is not installed, `governed_plugin` raises an
`ImportError` that says so. Any other error raised while the plugin imports
surfaces as itself.

The plugins you build yourself (LangChain, DeepAgents, ADK, Strands, Bedrock)
take their backend from the `governance=` argument or the `apdp` attribute, as
in the programs above. Each plugin README has a "Two backends, same code" or
"Moving to Watchlight Beacon (Enterprise)" section.

Runnable agents for every framework, with a sub-agent and the audit trail, are
in [`examples/recipes/`](../examples/recipes/README.md), and CI runs every one.

## What a plugin run records and refuses

Most readers can skip this section. It says exactly which records a plugin run
writes, and when the run handle refuses a call on its own.

This section applies to the plugins built through
`watchlight.<framework>.governed_plugin` (LangGraph, Pydantic AI and the Claude
Agent SDK) and to the run handles they return.

### What the plugin records

Every decision the plugin makes writes one decision record to the audit trail.
It is the same record that `Watchlight.authorize` writes: the agent, the
principal, the action (in the `intent` field), the resource, the verdict, and
`"event": "decision"`. It never contains the values the call carried. The Cedar
`context` and the declared intent are not recorded.

A record written by a plugin has two differences from one written by the
[governor](glossary.md#the-four-that-carry-the-model):

- It carries `execution_id`, the id of the [execution](glossary.md#terms) the
  decision was made under. That is normally the run's id, which the run's
  `execution_started` and `execution_completed` lines also carry. If you pass
  your own `execution_id` to `authorize_action`, the record carries yours, and
  no lifecycle line has it.
- It has no `decision_id`, because the plugin does not return one to join on.

A decision made by a sub-agent names the sub-agent as `agent`, and carries the
delegation chain, root first, in `actor_chain`, the same field a governor made
with `delegate()` writes.

The plugin's run handle refuses some calls itself, without a decision from the
policy engine:

- Once a run is
  [quarantined, severed, terminated or revoked](enforcement-effects.md#what-containment-does-and-does-not-do-here),
  it refuses every later call.
- It refuses a call whose intent is not a typed intent (see
  [declaring an intent](#declaring-an-intent)) before anything is sent.
- When the engine refuses one of the call's terms before deciding (see the name
  limits below), the handle turns that into a refusal.
- A call that is cancelled before the engine answers, for example by a
  framework hook's timeout, does not let the action run.

What is guaranteed is this: every `authorize_action` or
`authorize_action_detailed` call on the handle, and every call of a tool
decorated with the handle's `guarded_tool`, that ends without a record from
the engine is recorded by the handle, exactly once. It is recorded as a `Deny`
unless the action went ahead (for a decorated tool, unless the tool's body
started). That covers the handle `start_run` returns, every sub-agent handle
`spawn_subagent` returns, the Claude Agent SDK's native Task sub-agents, and
the handles Pydantic AI's automatic instrumentation opens.

Some refusals are not decision records, because no authorize call is made:

- A refused spawn. `spawn_subagent` raises and the child never runs, but a
  spawn is not an authorize call. The in-process engine writes an
  `attenuation` line for a spawn it refuses itself; a spawn the handle refuses
  before asking (on a quarantined handle, say) writes nothing.
- A refusal a framework integration makes before it reaches a handle, such as
  a nested Pydantic AI agent whose parent run has already ended, or a Claude
  Agent SDK hook call with no live run.
- A refusal made by a handle you read from
  `watchlight_core.current_subagent_handle()`. That is the SDK's own handle,
  so a refusal it makes on its own is not recorded. Use the handle that
  `spawn_subagent` returned instead.

The principal, action, resource, `execution_id` and agent names are recorded
exactly as the call gave them, never shortened or rewritten, so `counters()`
can match them exactly. Agent names, including a sub-agent name chosen by the
framework, are recorded as given, and the JSON encoding keeps every record on
one line; a plugin agent named `<unconfigured>` is recorded under that name.
With `watchlight-agent-sdk` 0.11 or later, the engine also holds each agent's
name, and refuses one that is empty, longer than 256 bytes, holds a control
character, or starts or ends with whitespace: `start_run` (or
`spawn_subagent`) raises `ValueError` before the run opens, and nothing is
recorded. The principal, action, resource and `execution_id` must also follow
the name rules below, so they never hold a control character.

The plugin applies the same name limits as `Watchlight.authorize` (see
[using the governor](using-the-governor.md#names-have-a-length-limit)), at the
decision. A principal, action, resource or `execution_id` that is not a string,
holds a control character or is longer than 4096 bytes is refused before the
engine sees it. Through the run handle, that refusal is a denial:
`handle.authorize_action` returns `False`, and the call is recorded as a `Deny`.
The term itself is never written. The record carries a value-free marker in
its place (the term's length, and a digest when it is longer than 256 bytes).
How `counters()` counts the record depends on which term was refused:

- When the action, resource or `execution_id` was refused, the principal is
  intact, and the record is marked `"refused_term": true`. `counters()` counts
  it as a denied decision of that principal, inside its window like any other
  decision. It never counts as allowed, and never for another principal. Its
  marker matches any `intent` or `resource` filter, because the refused term
  might have been the one the query names.
- When the principal itself was refused, whose decision it was cannot be read
  from the record. It is marked `"refused_principal": true`, and `counters()`
  counts it as a denied decision of every principal. It still counts only
  inside its window, and never as allowed. A marker in its action or resource
  matches any filter on that field; an intact action or resource is matched
  as usual.

If you call the backend's `authorize` directly instead of through a handle,
the same term raises a `TypeError` and nothing is recorded, as on
`Watchlight.authorize`. An agent name the engine refuses (see above) opens no
run. A refusal the handle makes on its own after a quarantine, a sever, a
Terminate or a Revoke is recorded the same way when one of the call's terms
breaks a limit. If a decision's record cannot be built at all, a placeholder
that holds no name is written in its place, marked `"oversized": true`, and the
failure is reported once on stderr.

The run handle a governed plugin returns is a wrapper around the SDK's handle.
It behaves the same, but `isinstance(handle, BaseRunHandle)` is `False` for it.

The gate is `handle.authorize_action`. A `handle.preflight_step` call is
advisory: it tells you what `authorize_action` would decide, but it does not
stop anything, does not count toward the run's budget, and writes no record.

The run itself writes two lifecycle lines to the same file:
`execution_started` when the run begins and `execution_completed` when it ends.
These lines name their kind in an `event_type` field and have neither an
`event` nor a `decision` field. Together with the decision records they are the
run's [lineage](glossary.md#terms).

`counters()` and the forensics queries count the plugin's decision records. If
a quota of yours counts decisions, see [breaking changes](breaking-changes.md).

To send the decision records to your own store as well, pass the same sink
options that `Watchlight` takes. They have the same meaning there:

```python
plugin = governed_plugin(
    "watchlight.policy.json",
    audit_sink=insert_many,      # receives a list, because batching is on
    audit_sink_batch=100,        # hand the sink lists from a background worker
    audit_sink_interval=2.0,     # and hand over a partial list after 2 seconds
)
```

The sink receives the decision records only. The lifecycle and attenuation
lines go to the file. A sink failure never changes a decision, and it is
reported once on stderr. A plain (synchronous) sink without batching runs
inside the decision and adds its own time to it. On the plugin path the
decision is made on your event loop, so a slow synchronous sink also holds up
every other task on that loop. Use batching, as above, or an `async` sink,
which is scheduled on the loop instead of awaited.

When `WATCHLIGHT_APDP_URL` is set, the policy service records the decisions,
and the sink options are not used. The plugin prints a warning once to say so.
If you build a plugin yourself around `in_process_backend()` instead of using
`governed_plugin()`, every decision the engine makes is recorded, but the
refusals the plugin's handle makes on its own (after a quarantine, a sever, a
Terminate or a Revoke, for an intent that is not typed, for a term the engine
refused, or for a cancelled call) are not.

### A sub-agent is confined to the scope its spawn granted

When a plugin spawns a sub-agent, the spawn names the tools, resources and
intents the sub-agent may use, and a time budget. Every call the sub-agent
makes is checked against that grant before your policies are read. A call
outside it is denied with the reason `scope_attenuation_violation`, even when a
policy would permit it. The first such denial also invalidates the sub-agent's
run handle. After that, every call on that handle is denied
(`run_handle_invalidated`), every call on a sub-agent spawned under it is
denied, and the handle cannot spawn another sub-agent. A `preflight_step`
answers the same way but never invalidates the handle. The parent run is not
affected, and a root run has no grant to check.

This needs `watchlight-agent-sdk` 0.10.1 and `watchlight-engine` 0.2.4 or
later, which the framework extras install. With `watchlight-agent-sdk` 0.12 or
later, every spawn also declares the child's intent,
`child_intent={"category": "research", "objective": "..."}`, and the child is
granted exactly that category. A spawn without one is refused and the child
never runs. The spawn's `child_intent` is never written to the audit trail. A sub-agent
spawned by its label alone (`child_label=`, no agent id) runs as its parent's
agent in-process, and its records name that agent. Each of these denials is
recorded as a `Deny` under the sub-agent, like any other decision. The SDK
also writes a value-free `scope_violation_observed` line to the same file when
it invalidates a handle. That line names the sub-agent's handle, the tool it
tried and why the handle was invalidated. It is not a decision, and
`counters()` never counts it.

So grant each sub-agent every tool it will call. A sub-agent spawned with no
tools is granted none: for example, the nested agent that Pydantic AI's
automatic instrumentation opens is spawned with no tools, so every call it
authorizes is denied. See [scope attenuation](scope-attenuation.md) for the
same rule on a governor you delegate yourself.

### Declaring an intent

The `watchlight.declare_intent` tool that the framework plugins give an agent
takes an `objective` and a `category`, and an optional `justification`. The
category is one of `customer_support`, `data_analysis`, `content_generation`,
`system_administration`, `financial_operation`, `external_integration`,
`research`, `code_generation` and `security_compliance`, or `custom:<name>` for
anything else. A declaration without a valid category is rejected, and once a
run has declared a category, declaring a different one is rejected too.

The plugins give the agent this tool in greenfield mode
(`intent_enforcement_mode="greenfield"` or
`WATCHLIGHT_INTENT_ENFORCEMENT_MODE=greenfield`). Any value other than
`brownfield` or `greenfield` raises `ValueError` when the plugin is built.
`watchlight-langchain` names the tool `watchlight_declare_intent` in the
model's tool list, because the Anthropic and OpenAI tool lists accept only
letters, digits, `_` and `-` in a tool name. With the Developer Edition engine,
your policies, and for a sub-agent the scope its spawn granted, decide each
tool call; the declaration adds the objective and category to the later calls.
A policy that reads the declaration can require it: see
[Require a declared intent (greenfield)](#require-a-declared-intent-greenfield).

An intent you pass to `authorize_action` yourself must be typed in the same
way, with both an objective and a category:

```python
await handle.authorize_action(
    "read", "tool/web_search",
    intent={"objective": "summarise the quarterly report", "category": "research"},
)
```

An intent that is not typed is never dropped, because sending no intent would
skip the intent checks. The handle refuses the call instead, before anything is
sent, and the refusal is recorded as a `Deny`. Neither the objective nor the
category of a call's `intent` is ever written to the audit trail. (A LangGraph
run's declared objective is different: from `watchlight` 0.16.0, the run's
`execution_started` record carries it. See
[breaking changes, 0.16.0](breaking-changes.md#0160).)

### Require a declared intent (greenfield)

In greenfield mode (`intent_enforcement_mode="greenfield"` or
`WATCHLIGHT_INTENT_ENFORCEMENT_MODE=greenfield`), a plugin gives the agent the
`watchlight.declare_intent` tool. Whether a tool call needs a declaration
first is up to your policies. Every decision carries two values you can test
in a policy:

| Key | Values |
|---|---|
| `context.execution.intent_provenance` | `declared` once the run has declared its intent, else `absent`. The Developer Edition produces only `declared` or `absent`; on Enterprise it can also be `plugin_derived` or `proxy_inferred`. |
| `context.execution.intent_declared` | `true` when the call carries the run's declared intent, else `false`. |

Key a policy on `intent_provenance == "declared"`. Both keys are on every
decision, and the samples below still test each one with `has` before they
read it, so a decision without the key keeps the call refused. The values come
only from the run's own record of a declaration: the
`watchlight.declare_intent` tool, `handle.record_declared_intent(...)`, or an
`intent=` your code passes to `authorize_action`. A tool argument never sets
them, and a context value named `execution` is replaced.

**Sub-agents.** A sub-agent's provenance is never `declared`. On the
Developer Edition every sub-agent is `absent`, never `plugin_derived`, whether
or not its parent or the sub-agent itself declared. On Enterprise, a
sub-agent's provenance is derived from its parent's when it is spawned, and is
at most `plugin_derived`. Admitting governed sub-agents by their provenance is
an Enterprise capability for now. A sub-agent's own typed intent is still
validated on both backends: on the Developer Edition its call is decided once
with the intent (the justification and approval rules and any policy keyed on
the intent apply) and once without it (`absent`, the decision that authorizes
the call), and it is allowed only when both allow.

To refuse every action until the run has declared its intent, load this
policy next to your permits. It is the one greenfield sample for every
plugin; `watchlight_core.greenfield_require_declared_policy()` returns the
same text.

```cedar
@id("greenfield-require-declared-intent")
forbid(principal, action, resource)
when {
    !(action in [Action::"chat", Action::"invoke_agent_version", Action::"open_declared_root", Action::"spawn_subagent"])
}
unless {
    context has execution &&
    context.execution has intent_provenance &&
    context.execution.intent_provenance == "declared"
};
```

The `unless` clause allows an action only when the run has declared. The
policy covers every action a plugin sends for a tool call, whatever its name:
`execute`, the verbs a plugin derives from a tool name (`read`, `write`,
`create`, `update`, `delete`, `search` and the others), an AWS Bedrock
action-group call (`<action group>/<API path>`) and a custom `action=`. It
leaves alone only the governance actions in
`watchlight_core.GOVERNANCE_ACTIONS`, the decisions a run needs before it can
declare:

| Action | Decision |
|---|---|
| `spawn_subagent` | Starting a sub-agent. |
| `open_declared_root` | Opening a declared root run (decided by a networked policy service when the run opens). |
| `chat` | A model turn, where a plugin authorizes one (Google ADK, before each model call). |
| `invoke_agent_version` | The run-setup decision before a numbered AWS Bedrock agent version is invoked. |

These four names are reserved: a tool is never decided under one, so the
policy covers every tool call. A reserved name is refused wherever a tool's
action is set, in any form (`chat` or `Action::"chat"`), and is never
replaced by another name:

- Google ADK: an `action_map` value raises `watchlight_core.ReservedActionError`
  when the plugin is built.
- Pydantic AI: `guarded_tool(action=...)` raises `ReservedActionError` when
  the tool is decorated.
- LangChain: a tool resolver given to `WatchlightGateMiddleware(resolve_tool=...)`
  that returns one is refused at call time. The tool does not run.
- Your own code: `authorize_action` and `authorize_action_detailed` on a run
  handle refuse one before any policy is evaluated. The answer is a deny
  with `refusal` `invalid_request` (`authorize_action` returns `False`).

Only the plugins and the SDK make the governance decisions themselves.
`watchlight_core.ensure_tool_action(action)` applies the same check to an
action your own code configures.

The plugins never send the declare-intent call for a decision, so the policy
never refuses it.

This policy refuses every governed sub-agent's tool calls, on both backends,
because a sub-agent's provenance is never `declared`. The sub-agent is still
started: `spawn_subagent` is a governance action. If your agents delegate to
governed sub-agents, use the next policy, which requires a declaration only
for the resources you name.

To require a declaration only for the tools that matter, name their
resources. This policy is for LangChain, where a tool call is decided on
`Resource::"<tool name>"`:

```cedar
forbid(principal, action, resource)
when {
    [Resource::"send_email", Resource::"transfer_funds"].contains(resource)
}
unless {
    context has execution &&
    context.execution has intent_provenance &&
    context.execution.intent_provenance == "declared"
};
```

The resource a tool call is decided on is different for each plugin. Write
the list in your plugin's form:

| Plugin | Resource of a tool call | The list for `send_email` and `transfer_funds` |
|---|---|---|
| LangChain, LangGraph, Pydantic AI, Strands, Claude Agent SDK | `Resource::"<tool name>"` | `[Resource::"send_email", Resource::"transfer_funds"]` |
| Google ADK | `Tool::"<tool name>"` | `[Tool::"send_email", Tool::"transfer_funds"]` |
| DeepAgents | `Resource::"deepagents://tool/<tool name>"` (a filesystem tool: `deepagents://fs/<path>`) | `[Resource::"deepagents://tool/send_email", Resource::"deepagents://tool/transfer_funds"]` |
| AWS Bedrock runtime (Converse) | `Resource::"<tool name>"` | `[Resource::"send_email", Resource::"transfer_funds"]` |
| AWS Bedrock Agents | `Resource::"bedrock://agent/<agent id>/action/<action group><API path>"` | One entry per action-group call, for example `Resource::"bedrock://agent/AGENT12345/action/payments/transfer"` |

A list in another plugin's form matches nothing, and the tool is then allowed
without a declaration. Test the policy against one call of each tool before
you rely on it.

**What a deny looks like.** The call is refused like any other policy denial:
a LangChain agent gets `Watchlight refused this action. The tool did not run.`,
and `AuthorizeResult.refusal` is `policy`. After the agent calls
`watchlight.declare_intent`, the same call is allowed.

**Developer Edition and Enterprise.** Enterprise grades intent enforcement by
the agent's authority tier, on the server. The Developer Edition has no
authority tiers: you grade by action, with policies like the two above. The
same policy text decides a root run's calls the same way on both backends. The
recipe
[`examples/recipes/langchain/greenfield_declared_intent.py`](../examples/recipes/langchain/greenfield_declared_intent.py)
runs the first policy end to end.

### Framework-created subagents inherit framework tools

Some frameworks automatically create a general-purpose subagent and give it
the parent's full tool list. Watchlight can only narrow a scope when the
framework asks it to authorize something, so it cannot narrow a subagent that
the framework sets up on its own. You have to configure the framework instead.
In deepagents, for example, pass your own subagent spec with the same name,
`general-purpose`, in the `subagents` argument to `create_deep_agent(...)`.
That replaces the automatic one, so it does not inherit the parent's custom
tools:

```python
subagents=[{
    "name": "general-purpose",
    "description": "General-purpose agent without parent custom tools.",
    "system_prompt": "Complete the delegated task.",
    "tools": [],
}]
```

An empty `tools` list does not remove tools that the framework's middleware
adds, such as deepagents' filesystem tools. If the subagent needs to be
confined more tightly, configure those separately.

### Per-call governance goes on the run handle

`governed_plugin()` sets the plugin up once, so it only takes settings that
apply to every call. Anything that belongs to a single call, such as who the
call is for, goes on the run handle when you authorize that call:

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

If you leave out `principal`, it defaults to the agent that is running, so
calls you have already written keep working unchanged. These arguments need
`watchlight-agent-sdk` 0.7.0 or later, which the extras already require. Write
`has` before the comparison: a rule that reads a key nothing supplied falls
through to `Deny`.

If you pass `principal=`, `context=` or `resource=` to `governed_plugin()`
instead, it raises an error that names the argument. It does not silently
ignore it: a term you believe is reaching the decision, and is not, is a denial
that explains nothing.

### Write a policy that matches a plugin's agent

On the plugin path the agent that is running is named by its **id**, not by
the name you passed to `start_run`. The in-process backend resolves the name to
an id (its `resolve_agent` method returns it as `"id"`), and the principal is
`Agent::"<agent id>"`. A policy that names the agent by its name,
`principal == Agent::"research-agent"`, never matches a plugin call: a `permit`
written that way allows nothing, and a `forbid` written that way forbids
nothing. Match the name with `principal.name == "research-agent"`, as the
programs on this page do. This differs from the `tool()` decorator and
`authorize`, where a call that names no principal is `Agent::"<agent name>"`.

`User::"u-1"` is not matched by a policy naming `Agent::"u-1"`. A bare `u-1` is
read as the user `User::"u-1"`, so it never matches a policy written for an
agent, a group or a role with that id. Build the reference with
`principals.user` or `principals.agent`, which escape a quote, an apostrophe or
a backslash in the id and refuse an id with a character that is not printable;
a reference with an unescaped quote is refused as an invalid request. The
action is always of type `Action`, and a policy that gives it another type is
rejected.

### Worth knowing

- The plugin's own `tenant_id` is authoritative and overrides one passed on a
  call.
- Run `watchlight dev` beside the agent to watch the decisions and the
  attenuation tree.
- The three `governed_plugin` integrations are built on one contract inside the
  package, so they govern identically. That contract, `watchlight.integrations`,
  is internal and may change in any release; import
  `watchlight.<framework>.governed_plugin`, which is stable. To add a
  framework, see [Adding a framework
  integration](../CONTRIBUTING.md#adding-a-framework-integration) in the
  contributing guide.
- For a policy that must name the person a call is made **for**, you can also
  govern that call with `govern.tool(..., principal=...)` or
  `govern.authorize(principal=...)` alongside the plugin. See
  [using the governor](using-the-governor.md).

## An MCP server

```bash
pip install 'watchlight[mcp]'   # watchlight-mcp 0.4.4 or later
```

```python
import watchlight_mcp

watchlight_mcp.serve(
    listen_addr="127.0.0.1:9700",
    upstream_url="http://localhost:3000/mcp",   # the MCP server you're governing
    upstream_server="github",
    policy_files=["examples/mcp.policy.json"],
    audit_path=".watchlight/audit.jsonl",       # ← the file `watchlight dev` tails
)
```

`watchlight-mcp` reads one policy object per file. `govern.load()` reads the
same shape, so one policy file can govern both an in-process agent and the
PEP.

Point your MCP client at `http://127.0.0.1:9700/mcp` instead of at the server.
Four MCP methods are governed, because they make the server do something:
`tools/call`, `resources/read`, `resources/subscribe` and `prompts/get`. The
PEP authorizes each of these calls in its own process before passing it on, so
a denied call never reaches the server. The PEP implements version
`2026-07-28` of the MCP specification.

The client must send a `Watchlight-Agent-Id: <agent>` header on every request.
The PEP turns it into the principal, `Agent::"<agent>"`, that your policies
match on. With `watchlight-mcp` 0.4.4 or later, the PEP refuses a governed call
that has no such header. It answers with HTTP status 400 (bad request) and
JSON-RPC error code `-32002`, the code it uses for a missing or refused
identity. The PEP does not verify the header, so anyone who can reach the
listener can claim any identity. Keep the PEP on loopback, or put it behind a
gateway. That gateway must strip every `Watchlight-*` header the caller sent
and then set `Watchlight-Agent-Id` from the identity it authenticated. Adding
the header only when it is missing is not enough, because a caller could then
choose its own identity. See
[Using Watchlight with an MCP gateway you already run](existing-mcp-gateway.md).

[`examples/governed_mcp_server.py`](../examples/governed_mcp_server.py) makes
one allowed call and one denied call, and shows that the denied one never
ran.

If your MCP traffic already goes through a gateway, you can keep it. Put the
PEP between the gateway and the server, as described in
[Using Watchlight with an MCP gateway you already run](existing-mcp-gateway.md).

`serve()` is not the only way to start the PEP. Use `serve_stdio(...)` for an
MCP server that is launched as a local process and talks over standard input
and output. Use `serve_background(...)` when you do not want the call to block;
it also lets you reload policies while the PEP is running. To serve HTTPS on
the PEP's own listener, pass `tls_cert=` and `tls_key=`. If the MCP server uses
`https://` with a certificate from a private certificate authority, pass that
authority's certificate as `upstream_ca=` so the PEP can verify it.

### Watch the decisions

`watchlight dev` is a local console that follows `.watchlight/audit.jsonl` as
decisions are written to it. Give the PEP that same `audit_path`, and run the
console from the same directory:

```bash
python examples/governed_mcp_server.py   # terminal 1
watchlight dev                           # terminal 2 → http://127.0.0.1:7000
```

## See also

- [`examples/recipes/`](../examples/recipes/README.md): one tested program per
  framework, with a sub-agent and the audit trail.
- [The TypeScript / Node lane](typescript.md): `governedHooks()` and
  `governTool()` for the Node frameworks.
- [The identity model](identity-model.md): what `principal`, the actor and the
  actor chain mean on a run handle.
- [Sub-agent scope attenuation](scope-attenuation.md): hand each child a strict
  subset of its parent's authority.
- [Using Watchlight with an MCP gateway you already run](existing-mcp-gateway.md):
  the PEP behind a gateway, the headers the gateway sets, and the failures you
  will see.
- [The MCP server guide](mcp-server.md).
