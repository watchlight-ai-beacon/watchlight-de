# Running Watchlight in CI

`watchlight test --ci` is one CI step that answers three questions about a
project:

- Do the policies still decide the way the policy suites say they should?
- Does every governed tool have a test case that proves the policies deny it?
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
| `--out DIR` | Where the reports go. Default: `.watchlight/ci` under the project root. |
| `--min-coverage N` | Fail when fewer than `N` percent of the tools found are governed. `N` is 0 to 100. |
| `--strict` | Fail when an item was not run (see [Basis](#basis-what-each-item-rests-on)), and when no detector found a tool. `--no-strict` turns a `strict = true` from the config off. |
| `--config PATH` | The config file. Default: `./watchlight.toml`. Its directory is the project root. |

Flags override `watchlight.toml`. Without a config file the command scans the
working directory and runs no suites.

The Node package has the same command for the policy suites:

```bash
npx --package @watchlight/sdk watchlight test --ci
```

It reads the same `watchlight.toml` and writes the same evidence format. The
static scan reads Python source and runs in the Python package only, so a Node
run reports that no detector found a tool.

## `watchlight.toml`

Put `watchlight.toml` at the root of the repository:

```toml
[test]
suites = ["policies/suite.json"]   # policy suites, in the `watchlight policy test` format
scan = ["src"]                     # what the static scan reads (default ".")
exclude = ["src/generated"]        # directory names, or paths from the root, to skip
out = ".watchlight/ci"             # where the reports go
min_coverage = 80                  # percent of found tools that must be governed
strict = false                     # fail on items that were not run
```

Every key is optional. Paths are relative to the root and must stay inside it.
A key or table the command does not know is an error (exit 2), so a misspelt
setting never passes as a default. The file is read with a small TOML reader for
the forms shown above: strings, numbers, booleans and arrays, one value per
key.

Settings in a `[tool.watchlight]` table of `pyproject.toml` are refused with exit
2. Keep them in `watchlight.toml`, so the Python and Node commands read one file.

A suite is the file `watchlight policy test` runs: `{ "policyFile": ..., "tests":
[...] }`. See [Testing your policies](testing-policies.md).

## What it checks

Each check produces items in the evidence file. Every item has a category:

| Category | Where it comes from |
|---|---|
| `policy_regression` | One item per fixture in each suite, run by the engine. |
| `approval_requirement` | One item per fixture that expects `NeedsApproval`. |
| `unauthorized_tool` | One item per governed tool the scan finds. When some fixture expects `Deny` for that tool's action, the item is the result of running those fixtures. When none does, the item says `no_deny_case`. |
| `governance_coverage` | One item per tool the scan finds: governed, not governed, or not resolvable. Also one item per file that imports a supported framework the scan has no detector for, and one per file it cannot parse. |
| `enforcement_point` | One item per place governance is wired or missing: an agent or `ToolNode` built with or without the Watchlight middleware or handler, a Watchlight MCP PEP, an MCP server in a config file. |
| `delegation_boundary` | Reserved. This release writes no items in this category. |

Coverage is the number of governed tools divided by the number of tools found.
A tool whose name or wiring the scan cannot resolve counts as found and not
governed. A file reported with `no_detector` never counts.

### The static scan

The scan parses Python source with `ast.parse` and nothing else. It never
imports or runs your code, so a module that does work at import time is safe to
scan. It does not follow symlinks, and it skips `.git`, virtual environments,
`node_modules`, build output and `.watchlight`.

It recognises:

- **Watchlight decorators:** `@gov.tool("intent")`, where `gov` is assigned from
  `Watchlight(...)`, `.as_(...)` or `.delegate(...)`, or is imported by name
  (`from watchlight import govern`, or a governor another module defines).
- **LangChain and LangGraph:** `@tool`, `StructuredTool.from_function`, and
  `create_agent`, `create_react_agent` and `ToolNode`. A tool counts as governed
  when it is given to an agent or `ToolNode` that is built with the Watchlight
  middleware, or whose handler is passed where the agent is invoked.
- **MCP:** FastMCP `@mcp.tool()`, `watchlight_mcp.serve(...)`, and the servers in
  `.mcp.json`, `mcp.json`, `claude_desktop_config.json` and `mcp_config.json`.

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

## Exit codes

| Code | When |
|---|---|
| 0 | Every `tested` item passed, and coverage is at least `--min-coverage`. |
| 1 | An item failed, or coverage is below `--min-coverage`. With `--strict`, also when an item was not run or no detector found a tool. |
| 2 | A usage, config or schema error: an unknown key, a suite that cannot be run as written, a `[tool.watchlight]` table, or evidence that fails its own schema. Nothing is written. |

Items that were not run are counted in the summary and do not fail a run unless
you pass `--strict`. When no detector found a tool, `--min-coverage` is not
applied, and the summary says so.

## Outputs

- `<out>/watchlight-evidence.json`: the evidence file. Its schema is
  [`schemas/evidence-v1.json`](../schemas/evidence-v1.json), and the command
  validates the file against it before writing.
- `<out>/watchlight-junit.xml`: one test case per item. A `fail` is a failure,
  and a `not_run` is skipped with its basis in the message.
- The log summary: counts per category, the coverage, and every failure.

The evidence records the tool and engine versions, the git commit and whether
the tree is dirty, the SHA-256 of every policy, suite and config file it read,
a `policy_set_sha256` over the policy files, and the items. Items carry names,
counts and file positions only. No fixture value, principal, context, policy
text or environment value is ever written: `source` is a file and line, or a
fixture id such as `policies/suite.json#3`.

### Hashed, not signed

The evidence file's `digest` is the SHA-256 of its canonical JSON (keys sorted,
no whitespace) without the `digest` field. It shows that the file is the one the
run wrote, as long as you trust where the file came from. It is hashed, not
signed: it does not prove who produced it. Signed evidence is part of Watchlight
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
