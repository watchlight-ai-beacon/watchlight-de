# Running Watchlight in CI

`watchlight test --ci` checks your Watchlight set-up in one CI step. It runs
your policy tests, reads your source code to find the tools your agents can
call, and reports which of those tools Watchlight decides before they run.
Add it to CI so that a policy change that lets something through, or a new
tool that nothing guards, fails the pull request instead of reaching
production.

## Words used on this page

| Word | Meaning |
|---|---|
| **Governed** | A tool call that Watchlight decides (allows or denies) before the tool runs. A [governed tool](glossary.md) is the usual case. |
| [**Policy suite**](glossary.md) | A JSON file of test cases for your policies: each case is a request and the verdict you expect. See [Testing your policies](testing-policies.md). |
| [**Deny case**](glossary.md) | A test case that expects `Deny` for a tool's action. It proves the policies refuse that tool when they should. |
| [**Coverage**](glossary.md) | The share of the tools the scan found that are governed. |
| [**Evidence file**](glossary.md) | The JSON report the command writes. It lists every result as an *item*. |
| [**Detail code**](glossary.md) | The name of what happened to one item, such as `case_failed`. Each code is explained in [Detail codes](#detail-codes). |
| [**Basis**](glossary.md) | What an item rests on. Every item has exactly one of the three below. |
| **Tested** | The item was run in this CI job, by the real policy engine. Only a tested item can pass or fail. |
| **Configured** | The item was found in your code or config, and was not run. For example: "this tool has Watchlight governance wired in". |
| **Unverified** | The command could neither run the item nor read a clear answer from the code. For example: an agent whose middleware is built at run time. |
| [**Strict mode**](glossary.md) | `--strict` makes every unverified item fail the run. Without it, unverified items are only counted. It does not fail on ungoverned tools; `--min-coverage 100` does. |

These terms, and the other Watchlight terms, are in the [glossary](glossary.md).

## Quickstart (five minutes)

You need Python 3.9 or later. Create four files.

`watchlight.toml` at the repository root tells the command where things are:

```toml
[test]
suites = ["policies/suite.json"]
scan = ["src"]
```

`policies/policy.json` is the policy your code loads. It allows refunds up to
500:

```json
{"policies": [
  {"name": "refund-small",
   "code": "permit(principal, action == Action::\"refund\", resource) when { context.amount <= 500 };"}
]}
```

`policies/suite.json` holds the test cases for that policy. The second case is
the deny case for the `refund` tool:

```json
{
  "policyFile": "policy.json",
  "tests": [
    {"name": "small refund allows", "action": "refund", "context": {"amount": 100}, "expect": "Allow"},
    {"name": "large refund denies", "action": "refund", "context": {"amount": 900}, "expect": "Deny"}
  ]
}
```

`src/billing.py` is a tool that Watchlight governs:

```python
from watchlight import Watchlight

gov = Watchlight(agent="billing")
gov.load("policies/policy.json")


@gov.tool("refund", context=lambda amount: {"amount": amount})
def refund(amount):
    return {"refunded": amount}
```

Run it from the repository root:

```console
$ pip install watchlight
$ watchlight test --ci --min-coverage 100
watchlight test --ci
  governance_coverage    0 pass, 0 fail, 1 not run
  policy_regression      2 pass, 0 fail, 0 not run
  unauthorized_tool      1 pass, 0 fail, 0 not run
  coverage: 1 of 1 tool(s) governed (100.0%), minimum 100%
  configured: 1 item(s) found in code or config, not run
  evidence: .../.watchlight/ci/watchlight-evidence.json (hashed, not signed; digest 397e69be9b8d)
  junit:    .../.watchlight/ci/watchlight-junit.xml
PASS
```

What the lines say:

- `policy_regression`: both test cases got the verdict they expect.
- `unauthorized_tool`: the governed `refund` tool has a deny case, and it
  passed.
- `governance_coverage` and `coverage`: the command found one tool, and it is
  governed. `--min-coverage 100` makes the run fail if any tool it finds is
  not governed.

Next steps: [see what a failure looks like](#when-a-check-fails),
[add the job to CI](#add-it-to-ci), then
[read the results](#reading-the-results). When an item is not what you
expect, look its code up in [Detail codes](#detail-codes).

## When a check fails

Two failures you will meet first, on the quickstart project.

### A deny case is allowed

Change the deny case in `policies/suite.json` so the policy allows it: set its
`"amount"` from `900` to `300`. Run again:

```console
$ watchlight test --ci --min-coverage 100
watchlight test --ci
  governance_coverage    0 pass, 0 fail, 1 not run
  policy_regression      1 pass, 1 fail, 0 not run
  unauthorized_tool      0 pass, 1 fail, 0 not run
  FAIL policy_regression: fixture large refund denies expected Deny and returned Allow [policies/suite.json#1]
  FAIL unauthorized_tool: tool refund was not denied in 1 of 1 deny case(s) [src/billing.py:8]
  coverage: 1 of 1 tool(s) governed (100.0%), minimum 100%
  configured: 1 item(s) found in code or config, not run
  evidence: ...
  junit:    ...
FAIL: 2 failed item(s)
$ echo $?
1
```

The policy allows refunds up to 500, so a refund of 300 is allowed, and the
test case that expects `Deny` fails. The same case is the only deny case for
the `refund` tool, so `unauthorized_tool` fails too. To fix it, decide which
side is wrong. Here the test case is: set `"amount"` back to `900`. If the
policy were wrong, you would change the policy instead, for example lower the
limit in `policies/policy.json`.

### Coverage is below the minimum

Add a second tool that nothing governs, `src/support.py`:

```python
from langchain_core.tools import tool


@tool
def close_account(account_id: str) -> str:
    """Close a customer account."""
    return f"closed {account_id}"
```

Run again:

```console
$ watchlight test --ci --min-coverage 100
watchlight test --ci
  governance_coverage    0 pass, 0 fail, 2 not run
  policy_regression      2 pass, 0 fail, 0 not run
  unauthorized_tool      1 pass, 0 fail, 0 not run
  coverage: 1 of 2 tool(s) governed (50.0%), minimum 100%
  configured: 2 item(s) found in code or config, not run
  evidence: ...
  junit:    ...
FAIL: coverage 50.0% is below 100%
$ echo $?
1
```

The evidence file names the tool:

```console
$ jq -r '.items[] | select(.detail_code == "tool_ungoverned") | "\(.subject) \(.source)"' .watchlight/ci/watchlight-evidence.json
close_account src/support.py:5
```

To fix it, govern the tool and give it a deny case. Replace `src/support.py`
with a governed tool:

```python
from billing import gov


@gov.tool("close_account")
def close_account(account_id):
    return {"closed": account_id}
```

and add a deny case to the `"tests"` list in `policies/suite.json`. The policy
has no `permit` for `close_account`, so Watchlight denies it:

```json
{"name": "closing an account denies", "action": "close_account", "expect": "Deny"}
```

The next run passes with `coverage: 2 of 2 tool(s) governed (100.0%)`.

## Add it to CI

### GitHub Actions

There is no published action yet. Run the command in a step. The job needs no
secrets, and every action is pinned by its commit SHA:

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
      - run: watchlight test --ci --min-coverage 100
      - if: always()
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: watchlight-evidence
          path: .watchlight/ci/
```

The last step keeps the reports as a build artifact, also when the run
fails.

`--min-coverage 100` fails the job when any tool the scan finds is not
governed. To adopt the check in a project that is not there yet, lower it, for
example to `--min-coverage 80`, which lets up to 20% of the tools stay
ungoverned, and raise it as you govern the rest. `--strict` alone does not
catch an ungoverned tool (see [Strict mode](#strict-mode)).

### GitLab CI

```yaml
watchlight:
  image: python:3.13
  script:
    - pip install 'watchlight>=0.16.0'
    - watchlight test --ci --min-coverage 100
  artifacts:
    when: always
    paths:
      - .watchlight/ci/
    reports:
      junit: .watchlight/ci/watchlight-junit.xml
```

### Any other CI

```bash
#!/usr/bin/env sh
set -eu
python -m pip install 'watchlight>=0.16.0'
status=0
watchlight test --ci --min-coverage 100 --out reports/watchlight || status=$?
# 0 = passed, 1 = a check failed, 2 = the run could not be done as configured.
echo "watchlight exit status: $status"
exit "$status"
```

### Node projects

The Node package runs the same policy suites and writes the same evidence
format:

```bash
npx --package @watchlight/sdk watchlight test --ci
```

It does not read source code, so it has no coverage and no strict mode. Its
evidence file holds the suite items only: `policy_regression` and
`approval_requirement`, plus one `exclude_unmatched` item per `exclude` entry
that matches nothing. Its `tested` items carry the caveat "decided by the
Watchlight engine with this project's policies", with nothing about wiring. It
refuses `--min-coverage`, `min_coverage` and `--strict` with exit 2 and a
message that says so, and refuses `strict = true` from the config the same way
unless `--no-strict` is given. Use the Python command for coverage and
strict mode; it reads the same `watchlight.toml`.

## Reading the results

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Every test case passed, and every `--min-coverage` condition holds. |
| 1 | A check failed. A test case got the wrong verdict; or, with `--min-coverage`, coverage is below it, no tool was found, a file was too large to read, or an `unverified` skipped directory holds Python files; or, with `--strict`, an item is `unverified`. |
| 2 | The run could not be done as configured: a usage or config error (for example an unknown key, or a missing scan path), a suite that cannot be run as written, a report path that is a symlink, or evidence that fails its own schema. Nothing is written. An unexpected error is also exit 2, reported in one line. |

### The log summary

The log has one line per [category](#categories) with its pass, fail and
not-run counts. Then come the coverage, any file too large to read, any
`unverified` skipped paths, the `exclude` entries that match nothing, and the
counts of `configured` and `unverified` items. Up to 20 failures are listed by
name. The last line is `PASS`, or `FAIL:` followed by every reason.

### The evidence file

`.watchlight/ci/watchlight-evidence.json` (or `<out>/...`) is the full record
of the run. Its schema is
[`schemas/evidence-v1.json`](../schemas/evidence-v1.json), and the command
checks the file against it before writing. Its top-level fields:

| Field | What it holds |
|---|---|
| `schema` | `watchlight.evidence/v1`. |
| `edition` | `de` for the Developer Edition. |
| `generated_at` | When the file was written, in UTC. |
| `tool` | The `watchlight` version and the engine version. |
| `source` | The git commit (`unknown` outside a repository) and whether the working tree had uncommitted changes. |
| `inputs` | The path, role (`policy`, `suite` or `config`) and SHA-256 of every file the run read. |
| `policy_set_sha256` | One hash over the policy files. |
| `items` | One item per result, described below. |
| `digest` | The SHA-256 of the rest of the file. See [Hashed, not signed](#hashed-not-signed). |

One item looks like this:

```json
{
  "category": "unauthorized_tool",
  "subject": "refund",
  "status": "pass",
  "basis": "tested",
  "detail_code": "deny_case_passed",
  "detail_args": {"count": 1, "tool": "refund"},
  "source": "src/billing.py:8",
  "basis_refs": {"policy_ids": ["refund-small"], "rule": "deny_case", "test_ids": ["policies/suite.json#1"]},
  "caveat": "decided by the Watchlight engine with this project's policies; wiring found by static scan",
  "id": "05fa7de30e0ac9c492291a4c87a69c16"
}
```

- `category` is the kind of check (see [Categories](#categories)).
- `status` is `pass`, `fail` or `not_run`. `basis` is `tested`, `configured` or
  `unverified`. Only a `tested` item can pass or fail.
- `detail_code` names what happened; [Detail codes](#detail-codes) says what
  each one means and what to do. `detail_args` fills in names and counts.
- `source` is a file and line, or a test case as `<suite>#<index>`, counted
  from 0.
- `basis_refs` names the test cases and policies a `tested` item rests on, and
  for other items the rule that produced it.
- `caveat` is on every `tested` item. The engine decided the test case; that
  the tool in your code reaches the same engine is what the code scan found.
  The Node command writes the caveat without the scan clause, since it does not
  scan.

Items hold names, counts and file positions only. No test-case value,
principal, context, policy text or environment value is ever written.

To list what needs attention:

```bash
jq -r '.items[] | select(.status == "fail" or .basis == "unverified")
  | "\(.status) \(.basis) \(.detail_code) \(.source)"' .watchlight/ci/watchlight-evidence.json
```

To check that the file has not changed since it was written:

```bash
python -c "from watchlight.evidence import verify_digest; print(verify_digest(open('.watchlight/ci/watchlight-evidence.json').read()))"
```

### The JUnit report

`.watchlight/ci/watchlight-junit.xml` is for CI systems that show test
results. It has one test suite per category, named `watchlight.<category>`,
and one test case per item, named `<subject> [<source>]`.

- A `fail` item is a failure. Its message is the item's sentence, and its type
  is the `detail_code`.
- A `not_run` item is skipped, with the message `<basis>: <sentence>`. These
  are the `configured` and `unverified` items.

### Hashed, not signed

The evidence file's `digest` is the SHA-256 of its canonical JSON (keys
sorted, no whitespace) without the `digest` field. The digest detects
accidental changes. Anyone who edits the file can recompute it, so it is not
tamper-evident, and it does not prove who produced the file. Signed evidence is
part of Watchlight Enterprise.

## Reference

### Command-line flags

```text
watchlight test --ci [--out DIR] [--min-coverage N] [--strict | --no-strict] [--config PATH]
```

| Flag | Meaning |
|---|---|
| `--ci` | Required. CI mode is the only mode in this release. |
| `--out DIR` | Where the reports go. Default: `.watchlight/ci` under the project root. The flag may name a directory outside the root; the reports are never written through a symlink. |
| `--min-coverage N` | Fail when fewer than `N` percent of the tools found are governed, when no tool is found, when a file is too large to read, or when an `unverified` `excluded_dir` item exists. `N` is 0 to 100. |
| `--strict` | Also fail on any `unverified` item (see [Strict mode](#strict-mode)). `--no-strict` turns a `strict = true` from the config off. |
| `--config PATH` | The config file. Default: `./watchlight.toml`. Its directory is the project root. |

Flags override `watchlight.toml`. Without a config file the command scans the
working directory and runs no suites.

### `watchlight.toml`

Put `watchlight.toml` at the root of the repository. Every key is optional:

```toml
[test]
suites = ["policies/suite.json"]   # policy suites, in the `watchlight policy test` format
scan = ["src"]                     # what the code scan reads (default ".")
exclude = ["src/generated"]        # paths from the root, or names directly under the root or a scan path
out = ".watchlight/ci"             # where the reports go
min_coverage = 80                  # percent of found tools that must be governed
strict = false                     # also fail on unverified items
```

- Paths are relative to the root and must stay inside it, `out` included.
- Every `scan` entry must exist and must not be, or pass through, a symlink.
  A missing or symlinked entry is exit 2, so a mistyped path never reads as a
  project with no tools.
- An `exclude` entry that matches nothing in this checkout is reported as an
  `exclude_unmatched` item and named in the summary; the run goes on. An entry
  that would remove a scan path is exit 2.
- A key or table the command does not know is exit 2, so a misspelt setting
  never passes as a default.
- The file is read with a small TOML reader for the forms shown above:
  strings, numbers, booleans and arrays, one value per key.

Settings for `tool.watchlight` in `pyproject.toml` are refused with exit 2, in
any TOML form (a table, a dotted key or an inline table). A `pyproject.toml`
that is not UTF-8 text, or on Python 3.11 and later not valid TOML, is also
exit 2. Keep the settings in `watchlight.toml`, so the Python and Node commands
read one file.

A suite is the file `watchlight policy test` runs: `{ "policyFile": ...,
"tests": [...] }`. See [Testing your policies](testing-policies.md).

### Categories

Each item has one category:

| Category | What it holds |
|---|---|
| `policy_regression` | One item per test case in each suite. |
| `approval_requirement` | One item per test case that expects `NeedsApproval`. |
| `unauthorized_tool` | One item per governed tool: does a deny case cover it, and did it pass? |
| `governance_coverage` | One item per tool found (governed or not), plus items for whatever the scan could not read: files, skipped directories, frameworks it has no detector for. |
| `enforcement_point` | One item per place where governance is wired or missing: an agent or `ToolNode`, a Watchlight MCP PEP, an MCP server in a config file. |
| `delegation_boundary` | Reserved. This release writes no items in this category. |

Coverage is the number of governed tools divided by the number of tools found.
A tool the scan cannot resolve counts as found and not governed.

### Detail codes

Every item has one `detail_code`. For each code: what you see, why, and what to
do.

| `detail_code` | Basis | What you see, and why | What to do |
|---|---|---|---|
| `case_passed` | `tested` | A test case got the verdict it expects. | Nothing. |
| `case_failed` | `tested` | A test case got a different verdict. The item names both. | Fix the policy, or fix the test case if its `expect` is wrong. Run `watchlight policy test policies/suite.json` to repeat it locally. |
| `obligations_mismatch` | `tested` | A test case got its verdict, with other obligations than its `obligations` key states. | Make the policy's obligations and the test case's `obligations` match exactly. `{}` means "no obligations". |
| `approval_required` | `tested` | A test case that expects `NeedsApproval` got it. | Nothing. |
| `approval_not_required` | `tested` | A test case that expects `NeedsApproval` got another verdict. | Check that the policy has `@enforcement_effect("require_approval")` and that its `when` condition matches the test case's context. |
| `deny_case_passed` | `tested` | Every deny case for the tool's action was denied. | Nothing. |
| `suite_policy_not_project` | `tested` | The deny cases passed, but the suite's policy file is not one your code loads, so they may test other policies. | Set the suite's `policyFile` to the file your code loads, and load it in code with a literal path, for example `gov.load("policies/policy.json")`. |
| `deny_case_failed` | `tested` | A deny case for a governed tool's action was allowed. | Tighten the policy so that request is denied, or fix the test case. |
| `no_deny_case` | `unverified` | A governed tool has no test case that expects `Deny`, so nothing shows the policies refuse it. | Add a test case to a suite with the tool's action and `"expect": "Deny"`, for example `{"action": "refund", "context": {"amount": 900}, "expect": "Deny"}`. |
| `tool_governed` | `configured` | The tool is governed by Watchlight wiring the scan recognises. | Nothing. |
| `tool_ungoverned` | `configured` | The tool has no Watchlight governance, or some agent that uses it is not governed. | Govern it in one of the forms in [Governing your code](ci-scan-rules.md#governing-your-code), for example decorate it with `@gov.tool("refund")`. |
| `tool_dynamic` | `unverified` | The scan cannot tell which tool this is or how it is wired, for example a tool built in a loop. | Define the tool with a literal name at module level, import it by name, and pass tools to agents as a literal list such as `[refund, search]`. |
| `agent_governed` | `configured` | The agent or `ToolNode` is built with the Watchlight gate, or is run only inside a governed run. | Nothing. |
| `agent_ungoverned` | `configured` | The agent or `ToolNode` has no Watchlight gate, and it runs outside a governed run (or nothing in its module runs it). | Build it with `create_governed_agent(...)`, or wrap every call in `async with await plugin.start_run("agent-name"):` in the same function (see [Governing your code](ci-scan-rules.md#governing-your-code)). |
| `agent_unresolved` | `unverified` | The scan cannot follow the agent: its middleware is built at run time, or the agent is returned, passed on, stored on an attribute or in a class body. | Assign the agent to a plain module-level or function-level name, and call it in that module inside `async with await plugin.start_run(...)`; or build it with `create_governed_agent(...)`. |
| `pep_configured` | `configured` | The Watchlight MCP PEP is started here. | Nothing. |
| `mcp_server_governed` | `configured` | An MCP client config entry reaches a Watchlight MCP PEP that the scan found. | Nothing. |
| `mcp_server_unlinked` | `unverified` | An MCP client config entry that the scan cannot tie to a Watchlight MCP PEP. | Point the entry at the PEP: set its `url` to the PEP's `listen_addr` plus `/mcp`, for example `"url": "http://127.0.0.1:9700/mcp"`. |
| `no_detector` | `unverified` | A file imports an agent framework that this release cannot read, so its tools are not counted. | Govern those tool calls in a form the scan reads, such as `@gov.tool` or the MCP PEP. The item stays while the import is there; review it, or run without `--strict`. |
| `no_detector_ambiguous` | `unverified` | As `no_detector`, but one of your own modules has the framework's name, so the import may be yours. | If the import is your module, rename the module (for example `agents.py` to `my_agents.py`). Otherwise do as for `no_detector`. |
| `no_tools` | `unverified` | The scan found no tool in the scan paths. | Check that `scan` in `watchlight.toml` names the directory that defines your tools. If the project has no tools, remove `--min-coverage`. |
| `parse_error` | `unverified` | A file the scan cannot parse, or whose path cannot be written to the evidence. | Run `python -m py_compile <file>` with the same Python version and fix the error, or rename a file whose name holds control characters. |
| `file_too_large` | `unverified` | A file over 2 MiB, which the scan does not read. | Split the file, or add it to `exclude` if it is generated code. |
| `excluded_dir` | `configured` or `unverified` | A skipped path that holds Python files. The item's rule says why (see [Skipped directories](ci-scan-rules.md#skipped-directories)). | `configured`: nothing. `scan.default_exclude`: move your code out of that directory (for example out of `build/`), or add it to `exclude` to record that you skip it on purpose. `scan.virtualenv_extra`: move the file out of the virtual environment. |
| `exclude_unmatched` | `configured` | An `exclude` entry matches nothing in this checkout. | Fix the path, or remove the entry. A bare name matches only directly under the root or a scan path. |

### Strict mode

In the Python command, `--strict` (or `strict = true`) fails the run on any
failed item and on any `unverified` item. `configured` items never fail it.
The `unverified` detail codes are the rows marked `unverified` above:
`parse_error`, `file_too_large`, `excluded_dir` (default excludes and code
inside a virtual environment outside its installation), `no_detector`,
`no_detector_ambiguous`, `no_tools`, `tool_dynamic`, `agent_unresolved`,
`mcp_server_unlinked` and `no_deny_case`.

`--strict` does not fail on ungoverned tools or agents (`tool_ungoverned`,
`agent_ungoverned`), because they are `configured`: the scan found them and
found no governance. Use `--min-coverage 100` to fail on any ungoverned tool.

Without `--strict`, the `unverified` items are counted in the summary and do
not fail the run. The Node command has no scanner, so it refuses `--strict`
with exit 2, and `strict = true` too unless `--no-strict` is given.

## Scan rules

A tool counts as governed when Watchlight decides its calls: `@gov.tool`, the
LangChain gate, a LangGraph run inside `start_run`, or the MCP PEP. See
[Scan rules](ci-scan-rules.md) for a complete example of each, and for every
rule the scan applies.

## What static analysis cannot prove

The scan reads source text. It never imports or runs it, so some questions
have no answer from the text alone:

- **What runs.** The scan sees that a call is placed inside a governed run, not
  that this code path is the one your service takes, or that it runs at all.
- **Values decided at run time.** Middleware built from configuration, a policy
  path from an environment variable, a tool list assembled in a loop, an agent
  handed to another module, a method reached through `getattr`: the scan
  cannot follow them.
- **Frameworks and languages without a detector.** Imports of agent
  frameworks the scan cannot read are listed (`no_detector`), and their wiring
  is not read. TypeScript and JavaScript are not scanned.
- **The policies loaded at run time.** A deny case proves what the suite's
  policies decide. Whether the process loads those same policies is matched
  only for literal paths (`suite_policy_not_project`).

Whatever the scan cannot follow is `unverified`, never `configured` and never
governed. The scan does not guess: an `unverified` item says that the code does
not settle the question, so you, a reviewer or `--strict` decide what to do
with it. A `configured` item is wiring found in the source, not a run of it;
only a `tested` item was run.
