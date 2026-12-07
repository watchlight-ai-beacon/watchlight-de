# Testing your policies

A policy is the only thing standing between an agent and a real action, so it
deserves unit tests like any other code. You describe a set of cases, each with
the verdict you expect, and the governor checks every one against your loaded
policies.

```python
from watchlight import govern

govern.load("watchlight.policy.json")
assert govern.has_policies, "no policies loaded — every call would be denied"

report = govern.test([
    {"name": "under limit allows", "action": "book",
     "context": {"amount": 200, "limit": 500, "refundable": True}, "expect": "Allow"},
    {"name": "over limit denies", "action": "book",
     "context": {"amount": 800, "limit": 500, "refundable": True}, "expect": "Deny"},
    {"name": "big wire needs a human", "action": "wire",
     "context": {"amount": 5000}, "expect": "NeedsApproval"},
])
assert report["failed"] == 0, report
```

Each test case (a fixture) states the verdict you expect for one combination
of principal, action, resource and context. If the engine reaches a different
verdict for any case, the suite fails. A fixture missing `action` or `expect`
raises an error instead of running.

In TypeScript, `govern.test` returns a promise:

```ts
const report = await govern.test([
  { name: "over limit denies", action: "book",
    context: { amount: 800, limit: 500, refundable: true }, expect: "Deny" },
]);
if (report.failed) throw new Error(`${report.failed} policy tests failed`);
```

Those fixtures exercise these policies, in `watchlight.policy.json`:

```json
[
  { "name": "funded-book",
    "code": "permit(principal, action == Action::\"book\", resource) when { context.amount <= context.limit && context.refundable };" },
  { "name": "big-wire-needs-human",
    "code": "@enforcement_effect(\"require_approval\") permit(principal, action == Action::\"wire\", resource) when { context.amount > 1000 };" }
]
```

`govern.test(...)` calls the engine's decision core directly. That means it
writes nothing to the audit trail, so a thousand fixtures in CI leave no residue
in `.watchlight/`, and it has no decision logic of its own that could drift from
what production does.

The report holds `total`, `passed`, `failed` and `results`. Each result is
`{ name, expected, actual, ok, reason }`, and `reason` carries the engine's
explanation, so an unexpected `Deny` tells you why.

## More fixture keys

Beyond `name`, `action`, `expect`, `principal`, `resource` and `context`, a
fixture accepts three more keys.

### Approving a hold

`"approved": true` mints a single-use approval token for the case and asserts
that a `NeedsApproval` verdict becomes `Allow` once it is approved, so you can
prove both halves of an approval gate:

```python
{"name": "the wire proceeds once approved", "action": "wire",
 "context": {"amount": 5000}, "approved": True, "expect": "Allow"}
```

### Asserting obligations

`"obligations"` asserts the [obligations](reference.md) that an `Allow`
carries:

```python
{"name": "readable with the SSN redacted", "action": "read",
 "context": {"record_type": "customer"},
 "expect": "Allow", "obligations": {"redact": ["ssn"]}}
```

The match is exact: a key you leave out must be absent, and `{}` asserts that
there are none. Obligations can only be expected on an `Allow`. Suite files
accept both spellings (`maxItems` / `max_items`, `logValues` / `log_values`),
so one JSON file runs under both CLIs.

### Testing a policy that names the actor

`"actor": "document-reader"` evaluates the case as that agent. You need this
for any policy that matches on `context.actor`:

```cedar
permit(principal, action == Action::"review", resource)
when { context.actor == "document-reader" };
```

```python
report = govern.test([
    {"action": "review", "actor": "document-reader", "expect": "Allow"},
    {"action": "review", "actor": "auditor", "expect": "Deny"},
])
```

The case runs against the same loaded policies, with `context.actor` set to the
name you gave. It is the same governor under a different name, not a second
engine, so the secrets and the approval store are shared. If you leave the
`actor` key out, the case runs as the governor's own agent, and a permit that
depends on the actor will come back as a denial.

### Unknown keys are refused

A fixture key the runner does not recognise raises an error rather than being
silently ignored. A misspelling such as `"actr"` therefore fails the suite,
instead of quietly passing a case that tests something other than you meant.

## Run it in CI

To run the same checks in CI, put the policies and the fixtures together in one
`suite.json` file with the shape `{ policyFile?, policies?, tests: [...] }`.
`policyFile` (a path relative to the suite file) and `policies` (inline
policies) are optional, but the suite must declare at least one of them. `tests`
holds the fixtures. Then run it:

```bash
watchlight policy test suite.json                                 # Python
npx --package @watchlight/sdk watchlight policy test suite.json   # Node
```

```text
watchlight policy test — suite.json

  ✓ under limit allows → Allow
  ✓ over limit denies → Deny

2 passed, 0 failed (2 total)
```

The command exits with status **0** when every fixture passes, and **1** on a
verdict or obligations mismatch. It exits with status **2** when the suite
cannot be run as written: bad JSON, a fixture missing `action` or `expect` or
carrying an unknown key, an unimplemented `@enforcement_effect`, a `policyFile`
that is missing, malformed or empty, malformed inline `policies`, a policy that
does not compile, a suite that declares no policies at all, or a suite with no
tests. The `policyFile` is read by the same rules as `govern.load()`; see
[policy files](policy-files.md).

In a GitHub Actions workflow, for example `.github/workflows/policy.yml`:

```yaml
- run: pip install watchlight        # or: npm i @watchlight/sdk
- run: watchlight policy test policy/suite.json
```

Add a fixture for the behaviour you are changing *and* for the behaviour you are
not, so a fix cannot quietly widen something else.

## Worth knowing

- **An unrecognised `@enforcement_effect` value fails at load time.** Any value
  other than `attenuate`, `escalate`, `observe`, `quarantine`,
  `require_approval`, `revoke`, `sever_subtree` or `terminate` raises
  `PolicyError` (`code` `UNRECOGNISED_ENFORCEMENT_EFFECT`), and `load` adds
  nothing from that file. A typo in the annotation *name* itself, such as
  `@enforcment_effect`, is refused the same way
  (`ENFORCEMENT_EFFECT_NAME_NEAR_MISS`).
- `govern.load(path)` loads each source only once, so loading the same file
  twice cannot double the policy set. It remembers files by their resolved path,
  not by their content, so loading an edited file again does nothing. Passing
  `force=True` loads it again, but because loading only ever adds, the previous
  copy stays loaded alongside the new one, and a policy you removed from the
  file is still enforced.

  To replace policies instead, use `reload`. Be careful: `reload(path)`
  replaces the governor's **entire** policy set, not just that file. Every
  other loaded file and every inline `allow` is dropped, so a `forbid` that
  lived in another file can disappear without any warning, and agents can do
  more than before. Give `reload` the complete set you want to keep, either as
  one file that holds every policy or as an in-memory list:
  `govern.reload(policies=[...])` in Python, or
  `govern.reload({ policies: [...] })` in TypeScript (see
  [using the governor](using-the-governor.md#replacing-the-set-not-adding-to-it)).
- `govern.allow(code)` always adds. Passing the same code twice gives you two
  policies.
- `govern.load(path)` raises an error that names the file when the file is
  missing, contains invalid JSON, has an unrecognised shape, or holds no
  policies. It accepts a list of `{"name", "code"}` objects, an object of the
  form `{"policies": [...]}`, or a single policy object. To load an empty set on
  purpose, pass `allow_empty=True` (in TypeScript, `{ allowEmpty: true }`).
- `govern.policy_count` and `govern.has_policies` are worth asserting at
  start-up, because a governor with no policies denies every call.
- A test that calls `authorize()` or a governed tool is a governed call like
  any other and appends an audit record. Set `WATCHLIGHT_AUDIT_FILE=0` for the
  test run and the default governor writes no local `audit.jsonl`, which keeps
  those verdicts out of the application's trail. A governor you construct
  yourself reads the same variable unless you pass the option in code.

## See also

- [Running Watchlight in CI](ci.md) — `watchlight test --ci`: the suites from
  `watchlight.toml`, a static scan for governed tools, evidence JSON and JUnit XML.
- [`examples/showcase/policy-tests-ci/`](../examples/showcase/policy-tests-ci/README.md)
  — a suite, a GitHub Actions workflow that runs it in both lanes, and a widened
  policy that turns the run red.
- [Governance patterns](../examples/patterns/README.md) — every pattern ships
  the suite that proves its verdicts.
- [Enforcement effects](enforcement-effects.md) — where `NeedsApproval` comes
  from.
- [Using the governor](using-the-governor.md) — where policies are loaded.
