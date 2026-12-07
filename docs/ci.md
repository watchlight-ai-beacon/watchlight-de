# Running Watchlight in CI

`watchlight test --ci` is one CI step that answers three questions about a
project:

- Do the policies still decide the way the policy suites say they should?
- Does every governed tool have a test case that proves the suite's policies
  deny the call? A deny case proves that the suite's policies deny the call; when
  the suite does not load a policy file the project's own code loads, the item
  says so (`suite_policy_not_project`).
- How much of the code's tool surface is governed at all?

It runs your policy suites through the real in-process engine, scans the source
statically for tools and for the places governance is wired, and writes three
outputs: an evidence file (`watchlight.evidence/v1` JSON), a JUnit XML report,
and a short summary in the log.

```bash
pip install watchlight
watchlight test --ci
```

## Usage

```text
watchlight test --ci [--out DIR] [--min-coverage N] [--strict | --no-strict] [--config PATH]
```

| Flag | Meaning |
|---|---|
| `--ci` | Required. CI mode is the only mode in this release. |
| `--out DIR` | Where the reports go. Default: `.watchlight/ci` under the project root. The flag may name a directory outside the root; the reports are never written through a symlink. |
| `--min-coverage N` | Fail when fewer than `N` percent of the tools found are governed, when no tool is found, or when a file is too large to scan. `N` is 0 to 100. |
| `--strict` | Also fail on any `unverified` item (see [Strict mode](#strict-mode)). `--no-strict` turns a `strict = true` from the config off. |
| `--config PATH` | The config file. Default: `./watchlight.toml`. Its directory is the project root. |

Flags override `watchlight.toml`. Without a config file the command scans the
working directory and runs no suites.

The Node package has the same command for the policy suites:

```bash
npx --package @watchlight/sdk watchlight test --ci
```

It reads the same `watchlight.toml` and writes the same evidence format. The
static scan reads Python source and runs in the Python package only, so the Node
command has no scanner: it refuses `--min-coverage`, `min_coverage`, `--strict`
and `strict = true` with exit 2 and a message that says so. Run the Python CLI
for coverage and strict mode.

## `watchlight.toml`

Put `watchlight.toml` at the root of the repository:

```toml
[test]
suites = ["policies/suite.json"]   # policy suites, in the `watchlight policy test` format
scan = ["src"]                     # what the static scan reads (default ".")
exclude = ["src/generated"]        # paths from the root, or names directly under the root or a scan path
out = ".watchlight/ci"             # where the reports go
min_coverage = 80                  # percent of found tools that must be governed
strict = false                     # also fail on unverified items
```

Every key is optional. Paths are relative to the root and must stay inside it,
`out` included. Every `scan` entry must exist and must not be, or pass through,
a symlink; a missing or symlinked entry is a config error (exit 2), so a
mistyped path never reads as a project with no tools.
A key or table the command does not know is an error (exit 2), so a misspelt
setting never passes as a default. The file is read with a small TOML reader for
the forms shown above: strings, numbers, booleans and arrays, one value per
key.

Settings for `tool.watchlight` in `pyproject.toml` are refused with exit 2,
in any TOML form: a `[tool.watchlight]` table with bare or quoted keys, a dotted
key, or an inline table. A `pyproject.toml` that is not UTF-8 text, or (on Python
3.11 and later) not valid TOML, is also exit 2. Keep them in `watchlight.toml`, so the Python and Node commands read one file.

A suite is the file `watchlight policy test` runs: `{ "policyFile": ..., "tests":
[...] }`. See [Testing your policies](testing-policies.md).

## What it checks

Each check produces items in the evidence file. Every item has a category:

| Category | Where it comes from |
|---|---|
| `policy_regression` | One item per fixture in each suite, run by the engine. |
| `approval_requirement` | One item per fixture that expects `NeedsApproval`. |
| `unauthorized_tool` | One item per governed tool the scan finds. When some fixture expects `Deny` for that tool's action, the item is the result of running those fixtures (`deny_case_passed` or `deny_case_failed`). A deny case proves that the suite's policies deny the call. When the suite does not load a policy file that the project's own code loads (a literal path given to `gov.load(...)`, `governed_plugin(policies=...)` or the PEP's `policy_files=[...]`), a passing item has `detail_code` `suite_policy_not_project`; it is still `tested`. When no fixture denies the tool, the item says `no_deny_case`. |
| `governance_coverage` | One item per tool the scan finds: governed, not governed, or not resolvable. Also one item per file that imports a supported framework the scan has no detector for (`no_detector`, or `no_detector_ambiguous` when a top-level project module has the same name), per file it cannot parse or whose path the evidence cannot hold (`parse_error`), per file larger than 2 MiB (`file_too_large`), per skipped directory that holds Python files, and per Python file placed inside a virtual environment outside its installation (`excluded_dir`), and per `exclude` entry that matches nothing in this checkout (`exclude_unmatched`, `configured`). When the scan finds no tool at all, one `unverified` item with `detail_code` `no_tools`. |
| `enforcement_point` | One item per place governance is wired or missing: an agent or `ToolNode` that is governed (`agent_governed`), ungoverned (`agent_ungoverned`), or that the scan cannot resolve (`agent_unresolved`); a Watchlight MCP PEP; an MCP server in a config file. |
| `delegation_boundary` | Reserved. This release writes no items in this category. |

Coverage is the number of governed tools divided by the number of tools found.
A tool whose name or wiring the scan cannot resolve counts as found and not
governed. A file reported with `no_detector` never counts. With
`--min-coverage`, a run in which the scan found no tool fails with the cause
`no tools found in scan paths`, and a run in which any file was too large to scan,
or an `unverified` `excluded_dir` item exists, fails too, because coverage
would rest on less than the scan paths.

### The static scan

The scan parses Python source with `ast.parse` and nothing else. It never
imports or runs your code, so a module that does work at import time is safe to
scan. It does not follow symlinks. It reads files up to 2 MiB; a larger file is
an `unverified` item with `detail_code` `file_too_large`.

Skipped directories are reported, so nothing is left out without a trace. Each
skipped directory that holds Python files is one item with `detail_code`
`excluded_dir`, and its rule says why:

| Rule | What is skipped | Basis |
|---|---|---|
| `scan.third_party` | Third-party code, at any depth: a directory named `site-packages` or `node_modules`, and a confirmed virtual environment, one that holds `pyvenv.cfg` and `lib/python*/site-packages` (or `Lib/site-packages`). A `pyvenv.cfg` alone proves nothing, and that directory is scanned. | `configured` |
| `scan.config_exclude` | An `exclude` entry. A bare name matches a directory directly under the project root or directly under a scan path, as the default excludes do, not deeper. A path matches only that path from the root. | `configured` |
| `scan.virtualenv_extra` | A Python file inside a confirmed virtual environment but outside its installation (`lib*/python*/site-packages`, `Lib/site-packages`, `bin`, `Scripts` and `include`). Code placed there is the project's, so each file is reported. | `unverified` |
| `scan.out_dir` | The report directory, at its path from the root only. | `configured` |
| `scan.default_exclude` | Directly under the project root or a scan path, not deeper: `.git`, `.hg`, `.svn`, `.venv`, `venv`, `env`, `__pycache__`, `.tox`, `.nox`, tool caches, `build`, `dist`, `.eggs` and `.watchlight`. Python files inside third-party code there are not counted. | `unverified` |

A `configured` exclude never fails `--strict` and never counts against
`--min-coverage`. A `scan.default_exclude` or `scan.virtualenv_extra` item is
`unverified`: it fails `--strict`, and with `--min-coverage` it fails the run,
as a file too large to scan does.

An `exclude` entry that matches nothing in this checkout is reported, not
refused: it is one `configured` item with `detail_code` `exclude_unmatched`
(rule `scan.config_exclude_unmatched`, source the entry), and the summary has
one line that names each such entry. Both lanes report it. An entry that
removes a scan path is a config error (exit 2) that names it.

It recognises:

- **Watchlight decorators:** `@gov.tool("intent")`, where `gov` is assigned from
  `Watchlight(...)`, `.as_(...)` or `.delegate(...)`, or is imported by name
  (`from watchlight import govern`, or a governor another module defines).
- **LangChain and LangGraph:** `@tool`, `StructuredTool.from_function`, and
  `create_agent`, `create_react_agent` and `ToolNode`.
- **MCP:** FastMCP `@mcp.tool()`, `watchlight_mcp.serve(...)`,
  `serve_stdio(...)` and `serve_background(...)`, and the servers in `.mcp.json`,
  `mcp.json`, `claude_desktop_config.json` and `mcp_config.json`.

Governance is decided only by Watchlight symbols that decide tool calls before
they run, imported from the package that defines them. A name, string or
argument that contains "watchlight" proves nothing. A symbol resolves only
through a real import (`from mod import Name`, or `mod.Name` after
`import mod`). A name the module imports and then binds again (a class, a
function, an assignment or another import of the same name) resolves to
nothing.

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
  The run gates every `ToolNode` tool call while it is open, so the call must
  run while the run is open:
  - only the `with` body counts, never its items, and a call in the body is
    `unverified` once the run may have ended before it: after `__aexit__`,
    `__exit__`, `complete()` or `terminate()` is called on the run's own `as`
    name, or, when the `with` item has no `as` name, after `__aexit__` or
    `__exit__` is called on any object;
  - a call inside a nested function, lambda, class or generator expression
    runs later, so it does not count;
  - `ainvoke` and `abatch` must be awaited in place, directly or as the
    first argument of an awaited `asyncio.wait_for(...)`; shielded with
    `asyncio.shield`, or wrapped in `ensure_future`, `create_task`, `gather`,
    a task group or an executor, the call can outlive the run and is
    `unverified`;
  - `stream`, `astream` and the event streams must be consumed in place, as
    the iterator of a `for` or `async for` loop or of a list, set or dict
    comprehension, or held by `async with contextlib.aclosing(<stream>) as s`
    (or `with contextlib.closing(<stream>) as s`) where every read of `s` in
    that block is the iterator of a `for` or `async for` loop; a stream that
    is assigned, returned or passed on is `unverified`. `asyncio` and
    `contextlib` count only through a real import of those modules.

  A `ToolNode` added to a `StateGraph` builder (`builder.add_node(...)`) is
  followed to every graph compiled from that builder (`graph =
  builder.compile()`), and the same rules apply to the calls that run the
  graph. A graph that is added back into its own builder is `unverified`; the
  same `ToolNode` added under several node names is followed once per name.

`WatchlightLifecycleMiddleware`, `WatchlightChildLifecycleMiddleware` and the
LangGraph callback handlers record a run and do not decide tool calls, so they
never make an agent governed. An agent built without the gate is ungoverned
(`agent_ungoverned`) when any call that runs it is outside a governed run, or
when nothing in the module runs it. It is `agent_unresolved` (`unverified`) when
it is built with middleware the scan cannot resolve, or when its value leaves
the scan's view: it is returned, passed as an argument, stored on an attribute
or in a container, or not assigned to a plain name. An agent, builder or
compiled graph bound in a class body, or to an attribute (`self.agent = ...`),
is `agent_unresolved` too. Uses are matched by scope, as Python resolves them:
a parameter or local of the same name in another function is a different
variable, and a class-body name is never the module-level name of the same
spelling.

The common LangGraph layout is recognised as governed:

```python
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from watchlight.langgraph import governed_plugin

plugin = governed_plugin("watchlight.policy.json")
tool_node = ToolNode([refund])
builder = StateGraph(MessagesState)
builder.add_node("tools", tool_node)
builder.add_edge(START, "tools")
graph = builder.compile()


async def handle(question):
    async with await plugin.start_run("billing-agent"):
        return await graph.ainvoke({"messages": [question]})
```

If `graph` were returned from a function or handed to a server instead of
invoked here, the scan could not see where it runs, and the `ToolNode` would be
`agent_unresolved`.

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

A file that imports an agent framework this release has no detector for gets
one `unverified` item with `detail_code` `no_detector`: `agent_framework`,
`agents` (openai-agents), `autogen`, `autogen_agentchat`, `claude_agent_sdk`,
`crewai`, `deepagents`, `google.adk`, `llama_index`, `pydantic_ai`,
`semantic_kernel` and `strands`. The item is always written, whatever other
modules the project has. When a top-level project module has the same name
(`<name>.py` or `<name>/__init__.py` directly under the project root, `src/`
or a scan path), the import may be the project's own, and the item is
`no_detector_ambiguous` instead, also `unverified`.

## Basis: what each item rests on

Every item has a `basis`, and the basis decides which statuses it can have:

| Basis | Meaning | Status |
|---|---|---|
| `tested` | Executed in this run by the real in-process engine and governor. | `pass` or `fail` |
| `configured` | Present in policy, code or config, and not executed. | `not_run` |
| `unverified` | Neither executed nor resolvable as configured. | `not_run` |

Only a `tested` item can pass or fail; the schema refuses any other pairing.
Every `tested` item carries the caveat *"decided by the Watchlight engine with
this project's policies; wiring found by static scan"*. The engine decided the
case; whether the tool in your code is wired to that engine is what the static
scan found, which is a reading of the source, not an execution of it.

A basis is set once and never promoted: a governed decorator does not make a
tool `tested`, and a deny fixture does not make the wiring `tested`.

## Strict mode

In the Python CLI, `--strict` (or `strict = true`) fails the run on any failed item and on any
`unverified` item. `configured` items (governance found in code or config,
third-party code, excludes listed in `watchlight.toml`) never fail it. The
`unverified` detail codes are:

| `detail_code` | Cause |
|---|---|
| `parse_error` | A file the scan cannot parse, or whose path the evidence cannot hold. |
| `file_too_large` | A file larger than 2 MiB, which the scan does not read. |
| `excluded_dir` | A default-excluded directory that holds Python files (rule `scan.default_exclude`), or a Python file inside a virtual environment outside its installation (rule `scan.virtualenv_extra`). |
| `no_detector` | A file that imports a framework this release has no detector for. |
| `no_detector_ambiguous` | The same, where a top-level project module has the framework's name. |
| `no_tools` | The scan found no tool in the scan paths. |
| `tool_dynamic` | A tool whose name or wiring the scan cannot resolve. |
| `agent_unresolved` | An agent built with middleware the scan cannot resolve, or whose value leaves the scan's view. |
| `mcp_server_unlinked` | An MCP server entry that is not a recognised Watchlight PEP launch. |
| `no_deny_case` | A governed tool that no fixture expects to be denied. |

Without `--strict`, these items are counted in the summary and do not fail the
run. The Node command has no scanner, so it refuses `--strict` and
`strict = true` with exit 2.

## Exit codes

| Code | When |
|---|---|
| 0 | Every `tested` item passed, and every `--min-coverage` condition holds. |
| 1 | An item failed. With `--min-coverage`: coverage is below it, no tool was found (`no tools found in scan paths`), or a file was too large to scan. With `--strict`: an item is `unverified`. |
| 2 | A usage, config or schema error: an unknown key, a missing or symlinked scan path, a suite that cannot be run as written, a `tool.watchlight` setting in `pyproject.toml`, a report path that is a symlink, or evidence that fails its own schema; nothing is written. An unexpected error is also exit 2, reported in one line. |

## Outputs

- `<out>/watchlight-evidence.json`: the evidence file. Its schema is
  [`schemas/evidence-v1.json`](../schemas/evidence-v1.json), and the command
  validates the file against it before writing.
- `<out>/watchlight-junit.xml`: one test case per item. A `fail` is a failure,
  and a `not_run` is skipped with its basis in the message.
- The log summary: counts per category, the coverage, the counts of
  `configured` and `unverified` items, and every failure.

Each report is written to a new temporary file in the report directory and then
renamed into place. A report path that is a symlink, or a report directory that
is or passes through a symlink under the project root, is refused with exit 2.

The evidence records the tool and engine versions, the git commit and whether
the tree is dirty, the SHA-256 of every policy, suite and config file it read,
a `policy_set_sha256` over the policy files, and the items. Items carry names,
counts and file positions only. No fixture value, principal, context, policy
text or environment value is ever written: `source` is a file and line, or a
fixture id such as `policies/suite.json#3`.

### Hashed, not signed

The evidence file's `digest` is the SHA-256 of its canonical JSON (keys sorted,
no whitespace) without the `digest` field. The digest detects accidental
changes; anyone who edits the file can recompute it, so it is not
tamper-evident. It is hashed, not signed: it does not prove who produced it. Signed evidence is part of Watchlight
Enterprise.

## GitHub Actions

There is no published action yet. Run the command in a step, and pin every
action by its commit SHA:

```yaml
name: watchlight
on: [pull_request]

permissions:
  contents: read

jobs:
  watchlight:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
      - uses: actions/setup-python@5fda3b95a4ea91299a34e894583c3862153e4b97 # v7.0.0
        with:
          python-version: "3.13"
      - run: pip install 'watchlight>=0.16.0'
      - run: watchlight test --ci --min-coverage 80
      - if: always()
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: watchlight-evidence
          path: .watchlight/ci/
```

## GitLab CI

```yaml
watchlight:
  image: python:3.13
  script:
    - pip install 'watchlight>=0.16.0'
    - watchlight test --ci --min-coverage 80
  artifacts:
    when: always
    paths:
      - .watchlight/ci/
    reports:
      junit: .watchlight/ci/watchlight-junit.xml
```

## Any other CI

```bash
#!/usr/bin/env sh
set -eu
python -m pip install 'watchlight>=0.16.0'
status=0
watchlight test --ci --min-coverage 80 --out reports/watchlight || status=$?
# 0 = passed, 1 = a check failed, 2 = the run could not be done as configured.
echo "watchlight exit status: $status"
exit "$status"
```
