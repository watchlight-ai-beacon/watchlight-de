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
exclude = ["src/generated"]        # directory names, or paths from the root, to skip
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
| `governance_coverage` | One item per tool the scan finds: governed, not governed, or not resolvable. Also one item per file that imports a supported framework the scan has no detector for (`no_detector`), per file it cannot parse or whose path the evidence cannot hold (`parse_error`), per file larger than 2 MiB (`file_too_large`), and per skipped directory that holds Python files (`excluded_dir`). |
| `enforcement_point` | One item per place governance is wired or missing: an agent or `ToolNode` built with the Watchlight middleware or handler (`agent_governed`), without it (`agent_ungoverned`), or with middleware or callbacks the scan cannot resolve (`agent_unresolved`); a Watchlight MCP PEP; an MCP server in a config file. |
| `delegation_boundary` | Reserved. This release writes no items in this category. |

Coverage is the number of governed tools divided by the number of tools found.
A tool whose name or wiring the scan cannot resolve counts as found and not
governed. A file reported with `no_detector` never counts. With
`--min-coverage`, a run in which the scan found no tool fails with the cause
`no tools found in scan paths`, and a run in which any file was too large to scan
fails too, because coverage would rest on less than the scan paths.

### The static scan

The scan parses Python source with `ast.parse` and nothing else. It never
imports or runs your code, so a module that does work at import time is safe to
scan. It does not follow symlinks. It reads files up to 2 MiB; a larger file is
an `unverified` item with `detail_code` `file_too_large`.

The default excludes (`.git`, virtual environments, `node_modules`, build
output, caches and `.watchlight`) apply to directories directly under the
project root or directly under a scan path, not deeper. A virtual environment
(any directory that holds a `pyvenv.cfg` file) and any directory named
`site-packages` are skipped at any depth. A directory named in `exclude` is
skipped at any depth; a path in `exclude` is skipped from the root.
Every skipped directory that holds Python files is one `unverified` item with
`detail_code` `excluded_dir`, so nothing is left out without a trace.

It recognises:

- **Watchlight decorators:** `@gov.tool("intent")`, where `gov` is assigned from
  `Watchlight(...)`, `.as_(...)` or `.delegate(...)`, or is imported by name
  (`from watchlight import govern`, or a governor another module defines).
- **LangChain and LangGraph:** `@tool`, `StructuredTool.from_function`, and
  `create_agent`, `create_react_agent` and `ToolNode`.
- **MCP:** FastMCP `@mcp.tool()`, `watchlight_mcp.serve(...)`,
  `serve_stdio(...)` and `serve_background(...)`, and the servers in `.mcp.json`,
  `mcp.json`, `claude_desktop_config.json` and `mcp_config.json`.

Governance is decided only by known Watchlight symbols, imported from the
package that defines them. A name, string or argument that contains
"watchlight" proves nothing.

- **Middleware** in `middleware=[...]`: `WatchlightGateMiddleware`,
  `WatchlightLifecycleMiddleware` and `WatchlightChildLifecycleMiddleware` from
  `watchlight_langchain`.
- **Handlers** in `callbacks=[...]` or `config={"callbacks": [...]}`, where the
  agent is built or invoked: `WatchlightCallbackHandler` and
  `WatchlightAsyncCallbackHandler` from `watchlight_langgraph`, or the
  `callback_handler()` of a `WatchlightLangGraphPlugin` or of
  `watchlight.langgraph.governed_plugin(...)`.
- **Factories:** `create_governed_agent` and `create_governed_subagent` from
  `watchlight_langchain`.

Any other middleware or callback leaves the agent `agent_unresolved`
(`unverified`). A tool is linked to an agent or `ToolNode` only when it is
defined in the same module or imported by name from a scanned module. A tool is
governed only when every site that uses it is governed: one ungoverned site
makes it ungoverned, and otherwise one unresolvable site makes it unverified.

An MCP server in a config file counts as governed only when its entry starts
the Watchlight MCP PEP in one of two forms:

- **stdio:** `"command"` is a Python interpreter (`python`, `python3` or
  `python3.N`) and the first of `"args"` is a scanned `.py` file that calls
  `watchlight_mcp.serve_stdio(...)`;
- **HTTP:** `"url"` is `http(s)://<host>:<port>/mcp`, and a scanned file calls
  `watchlight_mcp.serve(...)` or `serve_background(...)` with
  `listen_addr="<host>:<port>"`.

Every other server entry is `mcp_server_unlinked` (`unverified`).

A file that imports `pydantic_ai`, `claude_agent_sdk`, `deepagents`,
`google.adk`, `agent_framework` or `strands` gets one `unverified` item with
`detail_code` `no_detector`.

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
`unverified` item. `configured` items, governance found in code or config,
never fail it. The `unverified` detail codes are:

| `detail_code` | Cause |
|---|---|
| `parse_error` | A file the scan cannot parse, or whose path the evidence cannot hold. |
| `file_too_large` | A file larger than 2 MiB, which the scan does not read. |
| `excluded_dir` | A skipped directory that holds Python files. |
| `no_detector` | A file that imports a framework this release has no detector for. |
| `tool_dynamic` | A tool whose name or wiring the scan cannot resolve. |
| `agent_unresolved` | An agent built with middleware or callbacks the scan cannot resolve. |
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
