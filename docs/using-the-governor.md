# Using the governor

The **governor** is the `Watchlight` object that decides every governed call
against your policies. This page shows where it goes in an application: a
script, a web handler, a background worker and a test. What to *pass* a
governed call is the [identity model](identity-model.md). Words used here are
in the [glossary](glossary.md).

## A complete example

Save this policy file as `watchlight.policy.json`. It lets user `db:4412` read
the statement of account `acct-100`, and lets the reports worker summarize for
that user. Nothing else is allowed:

```json
{
  "policies": [
    { "name": "the account owner may read her statement",
      "code": "permit(principal == User::\"db:4412\", action == Action::\"read_statement\", resource == Resource::\"account/acct-100\");" },
    { "name": "the reports worker may summarize for that owner",
      "code": "permit(principal == User::\"db:4412\", action == Action::\"summarize\", resource) when { context.actor == \"reports-worker\" };" }
  ]
}
```

Save this next to it as `app.py`, and run `python app.py`:

```python
# app.py: one governor, one governed function, one allowed call and one denied call.
from pathlib import Path

from watchlight import Denied, Watchlight, principals

POLICIES = Path(__file__).parent / "watchlight.policy.json"

govern = Watchlight(agent="statements-api")
govern.load(POLICIES)
assert govern.has_policies, "no policies loaded: every call would be denied"

STATEMENTS = {"acct-100": "closing balance 42.00"}


@govern.tool(
    "read_statement",
    principal=lambda user_id, account: principals.user(f"db:{user_id}"),  # who the call is for
    resource=lambda user_id, account: f"account/{account}",               # what it touches
)
def read_statement(user_id, account):
    return STATEMENTS[account]  # runs only after the policy allowed the call


print(read_statement(4412, "acct-100"))  # the account owner: allowed
try:
    read_statement(9001, "acct-100")     # another user: denied
except Denied as denied:
    print("denied:", denied)
```

Or save this as `app.mjs`, and run `node app.mjs`:

```ts
// app.mjs: one governor, one governed function, one allowed call and one denied call.
import { fileURLToPath } from "node:url";

import { Denied, Watchlight, principals } from "@watchlight/sdk";

const POLICIES = fileURLToPath(new URL("watchlight.policy.json", import.meta.url));

const govern = new Watchlight({ agent: "statements-api" });
await govern.load(POLICIES).ready();
if (!govern.hasPolicies) throw new Error("no policies loaded: every call would be denied");

const STATEMENTS = { "acct-100": "closing balance 42.00" };

function read_statement(userId, account) {
  return STATEMENTS[account]; // runs only after the policy allowed the call
}

const readStatement = govern.tool(read_statement, {
  intent: "read_statement",
  principal: (userId) => principals.user(`db:${userId}`),       // who the call is for
  resource: (userId, account) => `account/${account}`,          // what it touches
});

console.log(await readStatement(4412, "acct-100")); // the account owner: allowed
try {
  await readStatement(9001, "acct-100");            // another user: denied
} catch (e) {
  if (!(e instanceof Denied)) throw e;
  console.log("denied:", e.message);
}
```

Both print the same lines. The `watchlight:` lines are the governor's own log;
the other lines are what the program printed:

```text
watchlight: governing 'statements-api' (dev mode, in-process engine)
watchlight: ALLOW  read_statement account/acct-100
closing balance 42.00
watchlight: DENY   read_statement account/acct-100     not authorized
denied: watchlight denied intent 'read_statement' on tool/read_statement: not authorized
```

What happened:

- `govern.tool` wraps `read_statement`. Each call is decided before the
  function body runs.
- The first call is for `User::"db:4412"`, the account owner. The policy
  allows it, so the body runs.
- The second call is for `User::"db:9001"`. No policy allows it, so the
  governor denies it, the body does not run, and the call raises `Denied`.
  The reason is always the same `not authorized` (`DENY_REASON`), so a caller
  learns nothing about which rule stopped it. The message adds the intent and
  the tool.
- Both decisions are written to `.watchlight/audit.jsonl`. See
  [the audit trail](audit-trail.md).

Every example below loads the same `watchlight.policy.json`.

## Construct it once, at start-up

Give the governor a module of its own. Construct it there, load the policy set
there, and import it everywhere else.

```python
# governance.py — the one module that holds the governor.
from pathlib import Path

from watchlight import Watchlight

POLICIES = Path(__file__).parent / "watchlight.policy.json"  # not relative to the working directory

govern = Watchlight(agent="statements-api")
govern.load(POLICIES)

# No policies means every call is denied. Fail at start-up, not in a request.
assert govern.has_policies, "no policies loaded — every call would be denied"
```

```ts
// governance.mjs — the one module that holds the governor.
import { fileURLToPath } from "node:url";

import { Watchlight } from "@watchlight/sdk";

const POLICIES = fileURLToPath(new URL("watchlight.policy.json", import.meta.url)); // not relative to the working directory

export const govern = new Watchlight({ agent: "statements-api" });
await govern.load(POLICIES).ready();   // compile now: a Cedar error throws here, not in a request

// No policies means every call is denied. Fail at start-up, not in a request.
if (!govern.hasPolicies) throw new Error("no policies loaded — every call would be denied");
```

Two details in that block matter:

- **The policy path does not depend on the working directory.** Since 0.13.0 a
  `load` that misses its file raises `FileNotFoundError` (TypeScript: an `Error`
  with `code: "ENOENT"`), naming the file, so a path resolved against the wrong
  directory stops start-up instead of serving requests. The
  [policy files](policy-files.md) page lists every refusal.
- **It asserts that policies arrived.** The failure lands at start-up rather
  than in a request nobody can explain.

With a dependency container, register the governor as a long-lived singleton
built at start-up. A governor constructed inside a handler holds no policies
until that handler loads them.

## How many governors

**One per policy set.** Naming an agent is free, so several agents are not
several governors:

```python
from governance import govern

billing = govern.as_("billing-agent")
research = govern.as_("research-agent")
```

```ts
import { govern } from "./governance.mjs";

const billing = govern.as("billing-agent");
const research = govern.as("research-agent");
```

The table below shows what the named agents created from one governor have in
common, and what each keeps for itself:

| Shared by every name off one governor | Not shared |
|---|---|
| the policy set — a policy added through any name applies to all of them | the agent name, stamped on every record as `agent` |
| the audit trail: the local file and the sink you configured | the delegation chain, which only `delegate` builds |
| the signing secret, the approval store and the counter source | |

Records from every name land in one trail, told apart by `agent`:

```text
{"agent":"statements-api","principal":"User::\"db:4412\"","intent":"invoice","decision":"Allow", …}
{"agent":"billing-agent","principal":"User::\"db:4412\"","intent":"invoice","decision":"Allow", …}
```

Construct a **second** governor when the policy set is genuinely different — a
strict set for real traffic, a permissive one for a sandbox. Wanting a separate
trail is the other reason; give it its own `audit_dir` / `auditDir`, because two
governors pointed at one directory append to the same `audit.jsonl`. Wanting a
different name is not a reason.

## A delegated governor checks its scope

Give a sub-agent a governor that can do only part of what you can. A call
outside its scope is denied before any policy runs.

`govern.scope(...)` makes a **scope**: the tools, resources, intents and time a
governor may use (see [scope attenuation](scope-attenuation.md)).
`govern.delegate(scope, name, ...)` gives the sub-agent named `name` its own
governor, limited to a part of that scope. Here the policy allows both
`search` and `book`, but the seat picker's scope holds only `search`:

```python
from watchlight import Watchlight

govern = Watchlight(agent="travel-agent")
# Short for the example: this policy admits any principal and any resource.
govern.allow('permit(principal, action in [Action::"search", Action::"book"], resource);')  # the policy allows both

root = govern.scope(tools=["search", "book"])

picker = govern.delegate(root, "seat-picker", tools=["search"])
print(picker.authorize(action="search")["decision"])  # Allow: in scope, so the policy decides
print(picker.authorize(action="book")["decision"])    # Deny, reason_code "scope_violation"
print(picker.authorize(action="search")["decision"])  # Deny, reason_code "delegation_invalidated"

fresh = govern.delegate(root, "seat-picker-2", tools=["search"])
print(fresh.authorize(action="book", resource="tool/search")["decision"])  # Deny, "scope_violation": the action is a tool too
```

```ts
import { Watchlight } from "@watchlight/sdk";

const govern = new Watchlight({ agent: "travel-agent" });
// Short for the example: this policy admits any principal and any resource.
govern.allow('permit(principal, action in [Action::"search", Action::"book"], resource);');  // the policy allows both

const root = await govern.scope({ tools: ["search", "book"] });

const picker = govern.delegate(root, "seat-picker", { tools: ["search"] });
console.log((await picker.authorize({ action: "search" })).decision);  // Allow: in scope, so the policy decides
console.log((await picker.authorize({ action: "book" })).decision);    // Deny, reason_code "scope_violation"
console.log((await picker.authorize({ action: "search" })).decision);  // Deny, reason_code "delegation_invalidated"

const fresh = govern.delegate(root, "seat-picker-2", { tools: ["search"] });
console.log((await fresh.authorize({ action: "book", resource: "tool/search" })).decision);  // Deny, "scope_violation": the action is a tool too
```

Both lanes print the same lines. The `watchlight:` lines are the governor's
own log, and each plain `Allow` or `Deny` is what the program printed:

```text
watchlight: governing 'seat-picker' (dev mode, in-process engine)
watchlight: ALLOW  search    resource
Allow
watchlight: DENY   book      resource     not authorized
Deny
watchlight: DENY   search    resource     not authorized
Deny
watchlight: DENY   book      tool/search     not authorized
Deny
```

On `authorize`, the action is checked as a tool name: `action="book"` needs
`book` in the scope's tools. The second call asks for `book`, which is
outside the scope, so it is denied even though the policy allows it. That call also invalidates `picker`, so the
third call is denied too, although `search` is in scope. Each denied call's
record in `.watchlight/audit.jsonl` carries its `reason_code`:
`scope_violation`, then `delegation_invalidated`. The last call uses a fresh
delegate: an `authorize` call with a `tool/<name>` resource is checked as two
tools, the action and `<name>`, and `book` is not in scope.

A denied call does not run. Treat it as the answer: do not retry it through
another governor.

A delegated governor checks a call's tool, resource, intent and time budget
against its scope; the exact matching rules are in
[delegated governor matching](reference.md#delegated-governor-matching).

Three more rules hold for every delegated governor:

- **A tool, resource or intent outside the scope invalidates the governor.**
  Every later call through it, or through a governor delegated from it, is denied.
- **It cannot make new authority.** It cannot mint a root scope, a scope token
  or an approval, rename itself, or change policies, the audit sink or the
  backend.
- **A sub-agent never approves its own call.** The person approves through the
  root governor.

Each refusal is recorded with a `reason_code`. The full list is in
[what a delegated governor refuses](reference.md#what-a-delegated-governor-refuses).

## In a request handler

The handler imports the governor. It takes the subject from the session the
request authenticated.

```python
# handler.py — the governor is imported, never constructed here.
from watchlight import DENY_REASON, Denied, principals
from governance import govern

STATEMENTS = {"acct-100": "closing balance 42.00"}


@govern.tool(
    "read_statement",
    # The subject comes from the session your application authenticated — never
    # from a header, a query parameter or the request body.
    principal=lambda session, account: principals.user(f"db:{session['user_id']}"),
    resource=lambda session, account: f"account/{account}",
)
def read_statement(session, account):
    return STATEMENTS[account]  # only reachable once the principal was authorized


def handle(session, account):
    try:
        return 200, read_statement(session, account)
    except Denied:
        return 403, DENY_REASON  # uniform "not authorized" — a denial never says why


print(handle({"user_id": 4412}, "acct-100"))  # the owner
print(handle({"user_id": 9001}, "acct-100"))  # another signed-in user
```

```ts
// handler.mjs — the governor is imported, never constructed here.
import { DENY_REASON, Denied, principals } from "@watchlight/sdk";
import { govern } from "./governance.mjs";

const STATEMENTS = { "acct-100": "closing balance 42.00" };

const readStatement = govern.tool((session, account) => STATEMENTS[account], {
  intent: "read_statement",
  // The subject comes from the session your application authenticated — never
  // from a header, a query parameter or the request body.
  principal: (session) => principals.user(`db:${session.userId}`),
  resource: (session, account) => `account/${account}`,
});

async function handle(session, account) {
  try {
    return [200, await readStatement(session, account)];
  } catch (e) {
    if (e instanceof Denied) return [403, DENY_REASON]; // uniform "not authorized" — a denial never says why
    throw e;
  }
}

console.log(await handle({ userId: 4412 }, "acct-100")); // the owner
console.log(await handle({ userId: 9001 }, "acct-100")); // another signed-in user
```

```text
watchlight: ALLOW  read_statement account/acct-100
watchlight: DENY   read_statement account/acct-100     not authorized
```

200 for the owner, 403 and the uniform `DENY_REASON` for the other signed-in
user. A caller probing the boundary learns nothing about which rule stopped it.
[Where subjects come from →](identity-model.md#where-the-values-come-from)

## In a background worker

A worker is a different process, so it constructs its own governor over the same
policy file. Two things cross the boundary: the narrowed authority for one job,
as a scope token, and the subject the enqueuing request authenticated.

Both processes must hold the **same** signing secret.
→ [The signing secret](signing-secret.md)

```python
# enqueue.py — runs in the web process.
from governance import govern


def enqueue_summary(session, account, queue):
    scope = govern.as_("reports-worker").scope(tools=["summarize"])  # minted under the worker's name
    queue.append(
        {
            "scope_token": scope.to_token(ttl_seconds=900),
            "subject": f"db:{session['user_id']}",  # the subject THIS request authenticated
            "account": account,
        }
    )
```

```ts
// enqueue.mjs — runs in the web process.
import { govern } from "./governance.mjs";

export async function enqueueSummary(session, account, queue) {
  const scope = await govern.as("reports-worker").scope({ tools: ["summarize"] }); // minted under the worker's name
  queue.push({
    scope_token: scope.toToken({ ttlSeconds: 900 }),
    subject: `db:${session.userId}`, // the subject THIS request authenticated
    account,
  });
}
```

```python
# worker.py — a separate process: its own governor, the same policy set.
import os
from pathlib import Path

from watchlight import Watchlight, principals

govern = Watchlight(
    agent="reports-worker",  # the name the scope token was minted under
    signing_secret=os.environ["WATCHLIGHT_SIGNING_SECRET"],  # the same value the web process holds
)
govern.load(Path(__file__).parent / "watchlight.policy.json")


def run_job(job):
    scope = govern.scope_from_token(job["scope_token"])  # rebuilt here, and re-proved by the engine
    if "summarize" not in scope.allowed_tools:
        raise PermissionError("not authorized")
    return govern.authorize(
        action="summarize",
        resource=f"account/{job['account']}",
        principal=principals.user(job["subject"]),  # the subject the enqueuing request authenticated
    )
```

```ts
// worker.mjs — a separate process: its own governor, the same policy set.
import { fileURLToPath } from "node:url";

import { Watchlight, principals } from "@watchlight/sdk";

const govern = new Watchlight({
  agent: "reports-worker",                              // the name the scope token was minted under
  signingSecret: process.env.WATCHLIGHT_SIGNING_SECRET, // the same value the web process holds
});
govern.load(fileURLToPath(new URL("watchlight.policy.json", import.meta.url)));

export async function runJob(job) {
  const scope = await govern.scopeFromToken(job.scope_token); // rebuilt here, and re-proved by the engine
  if (!scope.allowedTools.includes("summarize")) throw new Error("not authorized");
  return govern.authorize({
    action: "summarize",
    resource: `account/${job.account}`,
    principal: principals.user(job.subject),                  // the subject the enqueuing request authenticated
  });
}
```

Three things to get right, all of them in that block:

- **The worker's agent name matches the name the token was minted under.** A
  token presented under another name is refused.
- **Check the rebuilt scope before running the job.** The worker's own
  governor is not a delegate, so its calls are not checked against the rebuilt
  scope. The `allowed_tools` / `allowedTools` check is what refuses a job asking
  for something outside it.
- **The subject travels in the job record**, put there by your web process —
  never in anything the agent produced.

## In a test

A throwaway governor with a temporary audit directory keeps the test's records
out of the `.watchlight/audit.jsonl` the suite happens to run next to.

```python
# test_statements.py
import tempfile
from pathlib import Path

from watchlight import Watchlight

POLICIES = Path(__file__).parent / "watchlight.policy.json"


def test_statement_policies():
    with tempfile.TemporaryDirectory() as audit_dir:
        govern = Watchlight(agent="test", audit_dir=audit_dir)
        govern.load(POLICIES)
        assert govern.has_policies

        report = govern.test(
            [
                {"name": "the owner may read her statement", "action": "read_statement",
                 "principal": 'User::"db:4412"', "resource": "account/acct-100", "expect": "Allow"},
                {"name": "another signed-in user may not", "action": "read_statement",
                 "principal": 'User::"db:9001"', "resource": "account/acct-100", "expect": "Deny"},
            ]
        )
        assert report["failed"] == 0, report
```

```ts
// statements.test.mjs — run with `node --test`
import * as assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import { Watchlight } from "@watchlight/sdk";

const POLICIES = fileURLToPath(new URL("watchlight.policy.json", import.meta.url));

test("statement policies", async () => {
  const auditDir = fs.mkdtempSync(join(os.tmpdir(), "statements-test-"));
  try {
    const govern = new Watchlight({ agent: "test", auditDir });
    govern.load(POLICIES);
    assert.ok(govern.hasPolicies);

    const report = await govern.test([
      { name: "the owner may read her statement", action: "read_statement",
        principal: 'User::"db:4412"', resource: "account/acct-100", expect: "Allow" },
      { name: "another signed-in user may not", action: "read_statement",
        principal: 'User::"db:9001"', resource: "account/acct-100", expect: "Deny" },
    ]);
    assert.equal(report.failed, 0, JSON.stringify(report.results));
  } finally {
    fs.rmSync(auditDir, { recursive: true, force: true });
  }
});
```

Test the *deployed* policy file, not a copy pasted into the test. The `Deny`
fixtures matter as much as the `Allow`: a policy that has been accidentally
widened still passes every `Allow` case. Every fixture key, the `suite.json`
form and the CI runner are on [testing your policies](testing-policies.md).

## Using the exported default governor

`from watchlight import govern` gives you a governor that is already
constructed — the right one for a single-process script, CLI, notebook or
example. Configure it before its first governed call:

```python
from watchlight import configure_default, govern

records = []
configure_default(agent="report-cli", audit_sink=records.append)  # before the first governed call
govern.load("watchlight.policy.json")

govern.authorize(action="read_statement", resource="account/acct-100", principal='User::"db:4412"')
```

```ts
import { configureDefault, govern } from "@watchlight/sdk";

const records = [];
configureDefault({ agent: "report-cli", auditSink: (r) => records.push(r) }); // before the first governed call
govern.load("watchlight.policy.json");

await govern.authorize({ action: "read_statement", resource: "account/acct-100", principal: 'User::"db:4412"' });
```

Anything with more than one policy set constructs its own, as at the top of this
page.

### Configuring it twice

This continues the example above.

```python
configure_default(agent="report-cli", audit_sink=records.append)   # again, same options → no-op
configure_default(agent="other")                                   # RuntimeError: agent would change …
```

Once the default governor has written its first record, its destination is
fixed. Re-applying the configuration already in force is a no-op. Changing an
option raises, and the error names the option, the old value and the new one.
Secret values are compared in constant time and never appear in it.

Two sinks match only if they are the same function on the same object.
`audit_sink=my_store.insert` passed twice is one sink. A rebuilt lambda, a new
closure or a fresh `fn.bind(obj)` is a different sink and conflicts. Bind once,
and pass the result around.

To ask before calling:

This continues the example above: `records` is the list from there.

```python
from watchlight import can_configure_default, configure_default

if can_configure_default():
    configure_default(audit_sink=records.append)
```

```ts
import { canConfigureDefault, configureDefault } from "@watchlight/sdk";

if (canConfigureDefault()) {
  configureDefault({ auditSink: (r) => records.push(r) });
}
```

It is `true` until the first record is written and `false` afterwards, and
asking mutates nothing. `false` does not mean every call fails: options identical
to the ones in force are still accepted.

### Configuring it from the environment

```bash
WATCHLIGHT_AUDIT_FILE=0 pytest                # this run writes no trail into the working directory
WATCHLIGHT_AUDIT_DIR=.watchlight-test pytest  # …or keeps its own, next to the application's
```

Three variables configure the governor without touching code, for a test run, a
container or a CI job:

| Variable | Effect |
|---|---|
| `WATCHLIGHT_AUDIT_DIR` | the directory `audit.jsonl` is written into (default `.watchlight`) |
| `WATCHLIGHT_AUDIT_FILE` | `0` / `false` / `no` / `off` writes no local file at all; `1` / `true` / `yes` / `on` keeps it |
| `WATCHLIGHT_AGENT` | the agent name, when the `agent` option does not give one; blank counts as unset |

That is the fix for a test suite sharing a working directory with a running
application. Policy tests (`govern.test()`, `watchlight policy test`) write
nothing already. A test that calls `authorize()` or a governed tool appends a
record like any other call.

Worth knowing:

- **Precedence is option, then environment, then default**, for the default
  governor and for one you construct alike. An argument you pass always wins; an
  argument you leave out falls through to the variable. Naming `audit_dir`
  counts as choosing a file destination, so `WATCHLIGHT_AUDIT_FILE` does not
  then silence it — pass `audit_file=False` to say that.
- **`WATCHLIGHT_AUDIT_FILE=0` is `audit_file=False` by another route.** No
  `.watchlight` directory is created, `govern.counters(...)` raises rather than
  counting zero, and `watchlight dev` has nothing to tail. Use
  `WATCHLIGHT_AUDIT_DIR` when you want the trail kept, just not here.
- An unrecognised `WATCHLIGHT_AUDIT_FILE` value is reported once and ignored, so
  a typo cannot quietly turn a trail off.

## Loading policies

A governor gets its policies from `load` (a policy file) and `allow` (one policy
written inline). Both only ever add policies; the counts below show what each
call does:

```python
from watchlight import Watchlight

govern = Watchlight(agent="statements-api")

govern.load("watchlight.policy.json")
print(govern.policy_count)          # 2
govern.load("watchlight.policy.json")
print(govern.policy_count)          # 2 — the same source loads once

govern.allow('permit(principal, action == Action::"ping", resource);')
govern.allow('permit(principal, action == Action::"ping", resource);')
print(govern.policy_count)          # 4 — allow() always adds

govern.load("watchlight.policy.json", force=True)
print(govern.policy_count)          # 6 — force adds another copy; nothing is ever removed
```

```ts
import { Watchlight } from "@watchlight/sdk";

const govern = new Watchlight({ agent: "statements-api" });

govern.load("watchlight.policy.json");
console.log(govern.policyCount);    // 2
govern.load("watchlight.policy.json");
console.log(govern.policyCount);    // 2 — the same source loads once

govern.allow('permit(principal, action == Action::"ping", resource);');
govern.allow('permit(principal, action == Action::"ping", resource);');
console.log(govern.policyCount);    // 4 — allow() always adds

govern.load("watchlight.policy.json", { force: true });
console.log(govern.policyCount);    // 6 — force adds another copy; nothing is ever removed
```

- **`load` and `allow` only ever add.** To take a policy away, use `reload`
  below.
- **`load` is idempotent per source.** Two paths to one file are one source.
  Give two files a shared `source_id` / `sourceId` to make them one too.
- **A policy file has one of three shapes**: a list of `{"name", "code"}`
  objects, `{"policies": [...]}`, or a single `{"name", "code"}` object (the
  shape `watchlight-mcp` reads, so one file serves both). Other keys (`id`,
  `description`) are ignored; `"active": false` is refused, because every
  policy a governor holds is enforced.
- **`load` never loads nothing quietly.** A missing path raises
  `FileNotFoundError` (TypeScript: an `Error` with `code: "ENOENT"`). A path
  that exists but cannot be read keeps its own error (`PermissionError`,
  `EACCES`, `ELOOP`, …), so it is never reported as missing. A directory,
  invalid UTF-8 or JSON, an unrecognised shape, an entry without a Cedar
  `code`, or a file that holds no policies raises `ValueError` /
  `IsADirectoryError` (TypeScript: `Error`), naming the file. A JSON error
  gives the line and column and never quotes the file. **It is whole file or
  nothing**: a shape, entry, annotation or compile error loads none of the
  file. (In TypeScript a compile error surfaces at `await govern.ready()` or
  the first decision, and every decision is refused until a reload succeeds;
  see [Replacing the set](#replacing-the-set-not-adding-to-it).) To load an
  empty set on purpose, pass
  `allow_empty=True` / `{ allowEmpty: true }`.
- **A file that fails to load is not remembered**, so it loads once you fix
  it, without `force`.
- **Editing a loaded file and calling `load` again changes nothing.** No error,
  no warning. `force` loads the file again, but `load` never removes anything,
  so you then hold both copies — `reload` is what applies an edit.

### Replacing the set, not adding to it

Because `load` and `allow` only add, a live reload built on them could add a
permit but never remove one — it could only ever widen authority. `reload`
replaces:

In these fragments, `govern` is your governor and `edited_bundle` is a policy set you hold.

```python
govern.reload("watchlight.policy.json")      # from a file
govern.reload(policies=edited_bundle)        # or a set you hold in memory
```

```ts
govern.reload("watchlight.policy.json");
govern.reload({ policies: editedBundle });
```

Everything the governor held goes, inline `allow` policies included. In Python
the new set is checked and compiled into a fresh engine before anything is
swapped, so a set that does not compile leaves the governor exactly as it was
and raises `PolicyCompileError`. There is no window holding half of either set.

In TypeScript the engine compiles asynchronously, so `reload` cannot throw for a
Cedar error. It swaps, and the error surfaces at `ready()` or the next decision
as `PolicyCompileError`. From then on every decision throws it until another
reload succeeds. The governor never decides on a set with a policy missing.
Await `ready()` to see the error at once:

```ts
await govern.reload("watchlight.policy.json").ready();
```

A missing file or an empty set raises rather than replacing the policies with
nothing. Cedar default-denies, so an accidental empty reload would be safe but
total — every governed call in the process refused — and that is worth refusing
loudly.

A decision already in flight finishes against the set it started with. Governors
made by `as_()` / `as()` share the state, so they share the reload.

## Enforcement effects are checked at load

A policy can carry an **enforcement effect** — what the engine does beyond
allowing or denying:

```cedar
@enforcement_effect("require_approval")
permit(principal, action == Action::"wire", resource)
when { context.amount > 1000 };
```

That one is the human-in-the-loop gate: the verdict is `NeedsApproval` rather
than `Allow`, and a person has to release it. The engine implements eight
effects: `attenuate`, `escalate`, `observe`, `quarantine`, `require_approval`,
`revoke`, `sever_subtree` and `terminate`. The engine refuses any other value,
and an annotation name that is a near miss for `enforcement_effect`, and the SDK
raises `PolicyError` (in TypeScript, at `ready()` or the next decision):

In this fragment, `govern` is your governor.

```python
govern.allow('@enforcement_effect("needs_approval")\npermit(principal, action, resource);')
# PolicyError: policy "policy-0": @enforcement_effect("needs_approval") is not an
# effect this engine implements (accepted: attenuate, escalate, observe,
# quarantine, require_approval, revoke, sever_subtree, terminate); on a permit an
# unimplemented effect would leave a plain allow, so the policy is refused
```

The Developer Edition acts on `require_approval`. The containment effects load
and are validated, but the Developer Edition does not carry them out, and the
verdict stays a plain `Deny`. Acting on `quarantine`,
`revoke`, `sever_subtree` or `terminate` is the Enterprise plane, so
[email sales@watchlight.ai](mailto:sales@watchlight.ai?subject=Watchlight%20Enterprise) if you need it.

[Enforcement effects](enforcement-effects.md) covers every verb, including the
`observe` annotation that runs a `forbid` without enforcing it.

Worth knowing:

- **A refusal is whole-file or nothing.** One bad policy loads none of the file,
  and the source is not remembered — fix it and load again.
- **A misspelled annotation NAME is refused too.** An annotation whose name is
  within two edits of `enforcement_effect` (case folded), such as
  `@enforcment_effect`, raises `PolicyError` with the code
  `ENFORCEMENT_EFFECT_NAME_NEAR_MISS`, and nothing from that call loads. A value
  the engine does not implement has the code `UNRECOGNISED_ENFORCEMENT_EFFECT`.
  A name further away is valid Cedar, and may be an annotation of your own, so
  it is accepted.

## Names have a length limit

Every name the governor records has a limit. All limits are measured in bytes
of UTF-8 rather than characters, so the Python and TypeScript packages refuse
exactly the same names. A character outside ASCII takes two to four bytes. Each
limit is exported under the same name in both lanes.

| What | Limit | Constant |
|---|---|---|
| A principal, an action, a resource | 4096 bytes | `MAX_NAME_BYTES` |
| An agent name | 4087 bytes, measured once escaped (a quote, an apostrophe or a backslash counts two), so that `Agent::"<name>"` is within 4096 | `MAX_AGENT_NAME_BYTES` |
| Each entry of a scope's `tools`, `resources` or `intents` | 4096 bytes | `MAX_NAME_BYTES` |
| The number of entries in one of those lists | 256 | `MAX_SCOPE_ENTRIES` |
| All the entries of one of those lists together | 65536 bytes | `MAX_SCOPE_LIST_BYTES` |
| All the agent names of one delegation chain together | 65536 bytes | `MAX_ACTOR_CHAIN_BYTES` |

An action, a resource and a scope entry must also be strings with no control
characters, the same rule a principal and an agent name already follow. A scope
list must be a list, not a single string.

A name that breaks a rule raises a `TypeError` before the engine sees it.
Nothing is decided and nothing is recorded, and a governed tool does not run.
The checks run in `authorize`, `tool`, `counters`, the constructor's agent name,
`as` / `as_`, `delegate`, `scope`, `preview_scope` / `previewScope`, `attenuate`
and its preview, and on the `WATCHLIGHT_AGENT` variable. `sanitize` and `screen`
check their `intent` and `resource` and raise `SanitizeError` and `ScreenError`.
The error names the field and the limit, and never contains the value.

The limits exist so that every audit record the governor writes can be read
back. `counters()` reads lines up to 1 MiB long. With every name at its limit,
the longest delegation chain and the characters that take the most space once
escaped, the largest record the governor can write is under 400,000 bytes in
Python, about 38% of that. The tests build that record in both lanes. A long
value is usually data rather than a name. Use a short, stable identifier
instead, such as a document id, a path without its query string, or a hash of
the long value.

`counters()` also fails closed on a line it cannot read. A trail written only
by the governor never holds one. Such a line counts toward the quota, never ages
out of a window, and is reported in `unreadable`. As a backstop behind these
limits, the audit trail writes no line longer than 512 KiB
(`MAX_AUDIT_RECORD_BYTES`). A record that would be longer is written with its
largest fields replaced by their length and a digest, and marked
`"oversized": true`. Such a record counts toward every quota in the same way.
To find either kind, run `watchlight audit check`. See
[what the counter counts](../examples/patterns/quotas.md#reading-the-local-file).

## See also

- [The identity model](identity-model.md) — the subject you pass, the actor a
  policy reads, and delegation
- [Breaking changes](breaking-changes.md) — read before you bump the version
- [The signing secret](signing-secret.md) — the value both processes need before
  a token crosses between them
- [Glossary](glossary.md) — governor, policy set, scope, trail, and every other
  term
- [`examples/showcase/web-backend/`](../examples/showcase/web-backend/README.md)
  — the request-handler shape as a running FastAPI and Express app
- [`examples/showcase/identity/`](../examples/showcase/identity/README.md) — one
  governor, several named agents, in one audit stream
