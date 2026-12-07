# Scan rules for `watchlight test --ci`

This page is the reference for the code scan that
[`watchlight test --ci`](ci.md) runs. Read [Running Watchlight in CI](ci.md)
first; come here when an item surprises you, or to see how to govern a tool so
that the scan counts it.

## Governing your code

The scan counts a tool as governed only when Watchlight decides each call to
it before it runs. These are the forms it recognises. Each example is a
complete module, with the policy file it loads.

### Watchlight decorators

The decorated function is the tool, and the decorator decides every call. It
loads `policies/policy.json` from the [quickstart](ci.md#quickstart-five-minutes):

```python
from watchlight import Watchlight

gov = Watchlight(agent="billing")
gov.load("policies/policy.json")


@gov.tool("refund", context=lambda amount: {"amount": amount})
def refund(amount):
    return {"refunded": amount}
```

### LangChain

Build the agent with `create_governed_agent` from `watchlight-langchain`. It
adds the Watchlight gate, which decides every tool call:

```python
import asyncio

from langchain_core.tools import tool
from watchlight_core import InProcessClient
from watchlight_langchain import WatchlightLangChainPlugin, create_governed_agent

# A tool call is decided as Action::"execute" on Resource::"<tool name>".
POLICIES = [{"name": "search-only", "code": 'permit(principal, action == Action::"execute", resource == Resource::"search_web");'}]


@tool
def search_web(query: str) -> str:
    """Search the web."""
    return f"results for {query}"


plugin = WatchlightLangChainPlugin(governance=InProcessClient(POLICIES))
agent = create_governed_agent("anthropic:claude-sonnet-5-5", [search_web],
                              agent_slug="research-agent", plugin=plugin)

if __name__ == "__main__":
    print(asyncio.run(agent.ainvoke({"messages": [{"role": "user", "content": "Find the Q3 filings."}]})))
```

`create_agent(..., middleware=[WatchlightGateMiddleware(...)])` is recognised
too.

### LangGraph

Run the graph only inside a governed run. While the run is open, the plugin
decides every `ToolNode` tool call. It asks for `execute` on the tool's name,
so `policies/langgraph.policy.json` is:

```json
{"policies": [
  {"name": "refund-tool",
   "code": "permit(principal, action == Action::\"execute\", resource == Resource::\"refund\");"}
]}
```

The module:

```python
import asyncio

from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from watchlight.langgraph import governed_plugin


@tool
def refund(amount: int) -> str:
    """Refund an amount."""
    return f"refunded {amount}"


plugin = governed_plugin("policies/langgraph.policy.json")
tool_node = ToolNode([refund])
builder = StateGraph(MessagesState)
builder.add_node("tools", tool_node)
builder.add_edge(START, "tools")
graph = builder.compile()


async def handle(amount: int):
    call = AIMessage(content="", tool_calls=[{"name": "refund", "args": {"amount": amount}, "id": "1"}])
    async with await plugin.start_run("billing-agent"):
        return await graph.ainvoke({"messages": [call]})


if __name__ == "__main__":
    print(asyncio.run(handle(100)))
```

If `graph` were returned from a function or handed to a server instead of run
here, the scan could not see where it runs, and the `ToolNode` would be
`agent_unresolved`.

### MCP

Put the Watchlight MCP PEP in front of the server. It decides each
`tools/call` before the server sees it. `mcp.policy.json` lets the research
agent call one GitHub tool:

```json
{"policies": [
  {"name": "github-search",
   "code": "permit(principal == Agent::\"research-agent\", action, resource) when { context.mcp.server == \"github\" && context.mcp.tool == \"search_repositories\" };"}
]}
```

The PEP:

```python
# pep.py
import watchlight_mcp

watchlight_mcp.serve(
    listen_addr="127.0.0.1:9700",
    upstream_url="http://localhost:3000/mcp",
    upstream_server="github",
    policy_files=["mcp.policy.json"],
)
```

Then point the MCP client at the PEP, in `.mcp.json`:

```json
{"mcpServers": {"github": {"url": "http://127.0.0.1:9700/mcp"}}}
```

The scan reports the PEP (`pep_configured`) and the client entry that reaches
it (`mcp_server_governed`). A FastMCP `@mcp.tool()` in the server's own code is
counted as a tool, but the scan cannot tie a FastMCP server to the PEP in front
of it: with a PEP in the scanned code that tool is `tool_dynamic`, and without
one it is `tool_ungoverned`.

## How the scan decides

This section is the full rule set. You need it when an item surprises you.

### What it reads

The scan parses Python source with `ast.parse` and nothing else. It never
imports or runs your code, so a module that does work at import time is safe
to scan. It does not follow symlinks. It reads files up to 2 MiB; a larger file
is a `file_too_large` item.

It finds:

- **Watchlight decorators:** `@gov.tool("intent")`, where `gov` is assigned
  from `Watchlight(...)`, `.as_(...)` or `.delegate(...)`, or is imported by
  name (`from watchlight import govern`, or a governor another module
  defines).
- **LangChain and LangGraph:** `@tool`, `StructuredTool.from_function`, and
  `create_agent`, `create_react_agent` and `ToolNode`.
- **MCP:** FastMCP `@mcp.tool()`, `watchlight_mcp.serve(...)`,
  `serve_stdio(...)` and `serve_background(...)`, and the servers in
  `.mcp.json`, `mcp.json`, `claude_desktop_config.json` and
  `mcp_config.json`.

A file that imports an agent framework this release has no detector for gets
one `no_detector` item: `agent_framework`, `agents` (openai-agents),
`autogen`, `autogen_agentchat`, `claude_agent_sdk`, `crewai`, `deepagents`,
`google.adk`, `llama_index`, `pydantic_ai`, `semantic_kernel` and `strands`.
When a top-level project module has the same name (`<name>.py` or
`<name>/__init__.py` directly under the project root, `src/` or a scan path),
the import may be the project's own, and the item is `no_detector_ambiguous`
instead.

### Skipped directories

Skipped paths are reported, so nothing is left out without a trace. Each
skipped directory that holds Python files is one `excluded_dir` item, and its
rule says why:

| Rule | What is skipped | Basis |
|---|---|---|
| `scan.third_party` | Third-party code, at any depth: a directory named `site-packages` or `node_modules`, and a confirmed virtual environment, one that holds `pyvenv.cfg` and `lib/python*/site-packages` (or `Lib/site-packages`). A `pyvenv.cfg` alone proves nothing, and that directory is scanned. | `configured` |
| `scan.config_exclude` | An `exclude` entry. A bare name matches a directory directly under the project root or directly under a scan path, not deeper. A path matches only that path from the root. | `configured` |
| `scan.virtualenv_extra` | A Python file inside a confirmed virtual environment but outside its installation (`lib*/python*/site-packages`, `Lib/site-packages`, `bin`, `Scripts` and `include`). Code placed there is the project's, so each file is reported. | `unverified` |
| `scan.out_dir` | The report directory, at its path from the root only. | `configured` |
| `scan.default_exclude` | Directly under the project root or a scan path, not deeper: `.git`, `.hg`, `.svn`, `.venv`, `venv`, `env`, `__pycache__`, `.tox`, `.nox`, tool caches, `build`, `dist`, `.eggs` and `.watchlight`. Python files inside third-party code there are not counted. | `unverified` |

A `configured` skip never fails `--strict` and never counts against
`--min-coverage`. A `scan.default_exclude` or `scan.virtualenv_extra` item is
`unverified`: it fails `--strict`, and with `--min-coverage` it fails the run,
as a file too large to read does.

An `exclude` entry that matches nothing in this checkout is one `configured`
item with `detail_code` `exclude_unmatched` (rule
`scan.config_exclude_unmatched`, source the entry), and the summary has one
line that names each such entry. Both commands report it. An entry that removes
a scan path is a config error (exit 2) that names it.

### Which symbols count

Governance is decided only by Watchlight symbols that decide tool calls before
they run, imported from the package that defines them. A name, string or
argument that contains "watchlight" proves nothing. A symbol resolves only
through a real import (`from mod import Name`, or `mod.Name` after
`import mod`). A name the module imports and then binds again (a class, a
function, an assignment or another import of the same name) resolves to
nothing.

`WatchlightLifecycleMiddleware`, `WatchlightChildLifecycleMiddleware` and the
LangGraph callback handlers record a run and do not decide tool calls, so they
never make an agent governed.

### When an agent or `ToolNode` is governed

An agent or `ToolNode` is governed when:

- **it is built with the gate middleware:** `WatchlightGateMiddleware` from
  `watchlight_langchain` in `middleware=[...]`; or
- **it is built by a governed factory:** `create_governed_agent` or
  `create_governed_subagent` from `watchlight_langchain`, which add the gate
  themselves; or
- **every call that runs it runs, and is consumed, inside a governed run:**
  every `invoke`, `ainvoke`, `stream`, `astream`, `batch`, `abatch` or
  event-stream call on the variable it is assigned to runs in the body of
  `with`/`async with <plugin>.start_run(...)` (or `adopt_run`), in the same
  function, where the plugin is a `WatchlightLangGraphPlugin` from
  `watchlight_langgraph` or `governed_plugin(...)` from `watchlight.langgraph`.

The run gates every `ToolNode` tool call while it is open, so the call must run
while the run is open:

- Only the `with` body counts, never its items.
- A call in the body is `unverified` once the run may have ended before it.
  The scan checks this in two cases:
  - When the `as` target is a plain name (`as run`), it checks every direct
    use of that name inside the body before the call. A call of one of its
    methods other than `__aexit__`, `__exit__`, `complete()` and
    `terminate()`, such as `run.authorize_action(...)`, keeps the run open.
    Any other use counts as a possible end: a closer call, or the name
    assigned, passed as an argument, put in a container, read with `getattr`,
    unpacked or bound again.
  - When there is no `as` name, it checks for `__aexit__` or `__exit__` called
    on any object in the body before the call.

  The scan cannot follow the handle when the `as` target is an attribute
  (`as self.run`), when a closure or lambda uses it, when a later item of the
  same `with` uses it, or when it is reached through `locals()` or `vars()`.
  In those cases it treats the run as open until the end of the block.
- A call inside a nested function, lambda, class or generator expression runs
  later, so it does not count.
- `ainvoke` and `abatch` must be awaited in place, directly or as the first
  argument of an awaited `asyncio.wait_for(...)`. Shielded with
  `asyncio.shield`, or wrapped in `ensure_future`, `create_task`, `gather`, a
  task group or an executor, the call can outlive the run and is `unverified`.
- `stream`, `astream` and the event streams must be consumed in place: as the
  iterator of a `for` or `async for` loop or of a list, set or dict
  comprehension, or held by `async with contextlib.aclosing(<stream>) as s`
  (or `with contextlib.closing(<stream>) as s`) where every read of `s` in
  that block is the iterator of a `for` or `async for` loop. A stream that is
  assigned, returned or passed on is `unverified`. `asyncio` and `contextlib`
  count only through a real import of those modules.

A `ToolNode` added to a `StateGraph` builder (`builder.add_node(...)`) is
followed to every graph compiled from that builder (`graph =
builder.compile()`), and the same rules apply to the calls that run the graph.
A graph that is added back into its own builder is `unverified`; the same
`ToolNode` added under several node names is followed once per name.

An agent built without the gate is ungoverned (`agent_ungoverned`) when any
call that runs it is outside a governed run, or when nothing in the module runs
it. It is `agent_unresolved` (`unverified`) when it is built with middleware
the scan cannot resolve, or when its value leaves the scan's view: it is
returned, passed as an argument, stored on an attribute or in a container, or
not assigned to a plain name. An agent, builder or compiled graph bound in a
class body, or to an attribute (`self.agent = ...`), is `agent_unresolved` too.
Uses are matched by scope, as Python resolves them: a parameter or local of the
same name in another function is a different variable, and a class-body name is
never the module-level name of the same spelling.

### Tools and MCP servers

A tool is linked to an agent or `ToolNode` only when it is defined in the same
module or imported by name from a scanned module. A tool is governed only when
every site that uses it is governed: one ungoverned site makes it ungoverned,
and otherwise one unresolvable site makes it unverified.

An MCP server in a config file counts as governed only when its entry starts
the Watchlight MCP PEP in one of two forms:

- **stdio:** `"command"` is a Python interpreter (`python`, `python3` or
  `python3.N`) and the first of `"args"` is a scanned `.py` file that calls
  `watchlight_mcp.serve_stdio(...)`;
- **HTTP:** `"url"` is `http(s)://<host>:<port>/mcp`, and a scanned file calls
  `watchlight_mcp.serve(...)` or `serve_background(...)` with
  `listen_addr="<host>:<port>"`.

Every other server entry is `mcp_server_unlinked` (`unverified`).

### Deny cases

A governed tool's `unauthorized_tool` item is the result of the suite cases
that expect `Deny` for that tool's action. A passing deny case proves that the
suite's policies deny the call. When the suite does not load a
policy file that the project's own code loads (a literal path given to
`gov.load(...)`, `governed_plugin(policies=...)` or the PEP's
`policy_files=[...]`), a passing item is `suite_policy_not_project`; it is
still `tested`.

### How the reports are written

Each report is written to a new temporary file in the report directory and then
renamed into place. A report path that is a symlink, or a report directory that
is or passes through a symlink under the project root, is refused with exit 2.
A basis is set once and never promoted: a governed decorator does not make a
tool `tested`, and a deny case does not make the wiring `tested`.

