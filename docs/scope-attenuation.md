# Sub-agent scope attenuation

A **scope** is the authority an agent holds: the tools, resources and intents
it may use, and for how long. **Attenuation** means a sub-agent gets a scope
cut down from its parent's. A sub-agent can only ever do *less* than the agent
that started it, never more.

`govern.delegate(scope, name, ...)` gives a sub-agent named `name` its own
governor, holding a part of `scope`. Words used here are in the
[glossary](glossary.md).

## What happens when a sub-agent asks for more than its parent has

It is refused. No sub-agent is created, and the refusal is recorded. This
program asks for a tool the parent does not hold, then for more time than the
parent has left, then for a strict subset.

Save it as `delegate.py` and run `python delegate.py`:

```python
# delegate.py: a sub-agent asks for more than its parent has, and is refused.
from watchlight import AttenuationDenied, Watchlight

govern = Watchlight(agent="orchestrator")
# Short for the example: this policy admits any principal and any resource.
govern.allow('permit(principal, action in [Action::"read_file", Action::"web_search", Action::"send_email"], resource);')

# The orchestrator's own authority: two tools, for ten minutes.
root = govern.scope(tools=["read_file", "web_search"], time_budget_seconds=600)

# 1. A tool the parent does not hold: refused, and no sub-agent is created.
try:
    govern.delegate(root, "researcher", tools=["read_file", "send_email"])
except AttenuationDenied as denied:
    print("refused:", ", ".join(denied.violations), "-", denied.reason)

# 2. More time than the parent has left: refused, never shortened to fit.
try:
    govern.delegate(root, "researcher", tools=["read_file"], time_budget_seconds=3600)
except AttenuationDenied as denied:
    print("refused:", ", ".join(denied.violations), "-", denied.reason)

# 3. A strict subset: granted. Each call is checked against it before any policy runs.
researcher = govern.delegate(root, "researcher", tools=["read_file"])
print(researcher.authorize(action="read_file")["decision"])   # in scope: the policy decides
print(researcher.authorize(action="web_search")["decision"])  # outside the scope: denied
```

Or save this as `delegate.mjs` and run `node delegate.mjs`:

```ts
// delegate.mjs: a sub-agent asks for more than its parent has, and is refused.
import { AttenuationDenied, Watchlight } from "@watchlight/sdk";

const govern = new Watchlight({ agent: "orchestrator" });
// Short for the example: this policy admits any principal and any resource.
govern.allow('permit(principal, action in [Action::"read_file", Action::"web_search", Action::"send_email"], resource);');

// The orchestrator's own authority: two tools, for ten minutes.
const root = await govern.scope({ tools: ["read_file", "web_search"], timeBudgetSeconds: 600 });

function tryDelegate(options) {
  try {
    return govern.delegate(root, "researcher", options);
  } catch (e) {
    if (!(e instanceof AttenuationDenied)) throw e;
    console.log("refused:", e.violations.join(", "), "-", e.reason);
  }
}

// 1. A tool the parent does not hold: refused, and no sub-agent is created.
tryDelegate({ tools: ["read_file", "send_email"] });

// 2. More time than the parent has left: refused, never shortened to fit.
tryDelegate({ tools: ["read_file"], timeBudgetSeconds: 3600 });

// 3. A strict subset: granted. Each call is checked against it before any policy runs.
const researcher = tryDelegate({ tools: ["read_file"] });
console.log((await researcher.authorize({ action: "read_file" })).decision);   // in scope: the policy decides
console.log((await researcher.authorize({ action: "web_search" })).decision);  // outside the scope: denied
```

Both print the same lines:

```text
refused: AllowedTools - 1 tool(s) not in parent.allowed_tools (e.g. ["send_email"])
refused: TimeBudget - time_budget_seconds exceeds the parent's remaining time; at most 599 seconds are available
watchlight: governing 'researcher' (dev mode, in-process engine)
watchlight: ALLOW  read_file resource
Allow
watchlight: DENY   web_search resource     not authorized
Deny
```

What each step shows:

1. **A tool the parent lacks is refused.** `delegate` raises
   `AttenuationDenied`. Its `violations` names the part of the scope that
   asked for too much, here `AllowedTools`. The extra tool is never quietly
   dropped.
2. **A named time budget above the parent's is refused, never shortened.** The
   parent has 600 seconds, and the child asks for 3600, so the request is
   refused with a `TimeBudget` violation. The reason says how many whole
   seconds are left. A scope's start time is rounded down to the second, so a
   child asked for right away can have at most 599 here; the number can be
   lower when you run it. Leave `time_budget_seconds` out and the child gets
   all the time its parent has left.
3. **A strict subset is granted.** The researcher's governor checks every call
   against its scope before any policy runs. `read_file` is in scope, so the
   policy decides, and it allows. `web_search` is outside the scope, so it is
   denied even though the policy allows it. That denial also invalidates the
   researcher's governor: every later call through it is denied. See
   [a delegated governor checks its scope](using-the-governor.md#a-delegated-governor-checks-its-scope).

Each refused delegation is written to `.watchlight/audit.jsonl` as an
`attenuation` record with `"decision": "Deny"`. The first refusal above
writes:

```text
{"ts": "2026-12-08T02:45:18.840765+00:00", "agent": "orchestrator", "intent": "attenuate", "event": "attenuation", "node_id": "90f1a7d7", "resource": "scope for researcher", "decision": "Deny", "depth": 1, "tools": ["read_file", "send_email"], "parent_id": "e21950f8", "reason": "1 tool(s) not in parent.allowed_tools (e.g. [\"send_email\"])", "actor_chain": ["orchestrator", "researcher"]}
```

## Narrow a scope step by step

`govern.scope(...)` declares the root authority, the most that any agent in the
tree can hold. `.attenuate(...)` derives a child from it: every dimension you
pass (tools, intents, resources) is checked against the parent, and any
dimension you leave out is inherited unchanged.

```python
from watchlight import govern

# what the top-level agent starts with
root = govern.scope(tools=["read_file", "web_search", "send_email"], intents=["research"])

researcher = root.attenuate(tools=["read_file", "web_search"])   # no send_email
reader     = researcher.attenuate(tools=["read_file"])           # narrower still

print(researcher.allowed_tools)  # ['read_file', 'web_search']
print(reader.allowed_tools)      # ['read_file']
```

To see what the child actually received, read `.allowed_tools`,
`.allowed_intents`, `.allowed_resources` and `.depth`. These report the grant
the engine accepted, never the request you made.

## It refuses to widen

This continues the example above: `researcher` is the scope derived there.

```python
from watchlight import AttenuationDenied

try:
    researcher.attenuate(tools=["read_file", "delete_everything"])
except AttenuationDenied as denied:
    print(denied.violations)   # ['AllowedTools']
```

`violations` names the dimension that overreached — `AllowedTools`,
`AllowedIntents`, `MaxDepth`, `TimeBudget` — so you can surface a precise error
to whatever tried to over-provision the sub-agent. It never silently drops the
extra.

This is the same strict-subset validator the production control plane runs, not
a look-alike.

## Watch the tree

Every attenuation is written to the value-free trail, so `watchlight dev`
renders it as a tree:

```text
Attenuation tree — authority narrowing per sub-agent, bounded by max_delegation_depth
  depth 0  [read_file, web_search, send_email, transfer_funds]   ← root authority
    depth 1  [read_file, web_search]
      depth 2  [read_file]
      depth 2  [read_file, transfer_funds]   DENY   ← tried to widen — refused
```

## Govern a deepagents tree

[deepagents](https://github.com/langchain-ai/deepagents) spawns sub-agents
natively. Run each declared tool set through attenuation before the agent is
built — configuration only, no framework code changes:

In this fragment, `govern` is your governor.

```python
root = govern.scope(tools=["web_search", "read_file", "write_file"], intents=["research"])

subagents = []
for spec in [
    {"name": "researcher", "tools": ["web_search", "read_file"]},
    {"name": "reporter",   "tools": ["read_file", "write_file"]},
]:
    scope = root.attenuate(tools=spec["tools"])          # refused if it exceeds root
    subagents.append({**spec, "tools": scope.allowed_tools})
```

A sub-agent asking for a tool the orchestrator lacks is refused before the deep
agent is ever built. The runnable version is
[`governed_deepagents.py`](../examples/governed_deepagents.py),
and it runs without an API key.

## Crossing a process boundary

A `Scope` lives in one process. Work that runs elsewhere — a queue worker, a
scheduler — must not re-assert the child's limits from the job payload, which is
just a claim. Serialise the scope as a **scope token** and let the receiving
engine re-prove the subset:

In this fragment, `root` is a scope, `queue` is your job queue, and `job` and `msg` are the job and the message the worker received.

```python
# orchestrator
summarizer = root.attenuate(tools=["read_file"])
queue.push({"job": job, "scope": summarizer.to_token()})     # "wls1.<claims>.<hmac>"

# worker — same agent name, same signing secret
scope = govern.scope_from_token(msg["scope"])   # verifies, then replays the chain
scope.attenuate(tools=["send_email"])           # still raises AttenuationDenied
```

```ts
const token = summarizer.toToken();
const scope = await govern.scopeFromToken(token);
```

`scope_from_token` refuses a token that is oversized, malformed, of an unknown
version, tampered, bound to another agent, or expired — every one a
`ScopeTokenError` with a `.code`. Then it rebuilds the root and re-runs
`attenuate()` for each level, so the engine, not the token, is the authority on
subset-ness. Set a [signing secret](signing-secret.md) in both processes;
without one, minting and verifying both raise `ScopeTokenError("no_secret")`.

> [!CAUTION]
> **The honest bound**
>
> A shared secret gives **integrity** between your own processes: the token was
> minted by a holder of the secret and has not been altered. It is **not
> attestation** — anyone holding the secret can mint any scope, root included, so
> treat every process that holds it as inside the boundary. Independently
> attestable scopes, signed by a key the agent process does not hold, are an
> Enterprise capability.

## Depth limit: `max_delegation_depth`

A tree is bounded by `max_delegation_depth` — a governance control in the same
spirit as a privilege-escalation depth limit in traditional IAM. It caps how far
authority can be delegated, however narrow each hop is. It is set on the
governor, is available in every edition, and defaults to **8**. The root agent is
depth 0; each `attenuate()` adds one.

These fragments leave out the imports.

```python
govern = Watchlight(agent="orchestrator", max_delegation_depth=4)
root = govern.scope(tools=["read", "search"])           # limit 4
shallow = govern.scope(tools=["read"], max_depth=2)     # this tree only: limit 2
```

```ts
const govern = new Watchlight({ agent: "orchestrator", maxDelegationDepth: 4 });
const root = await govern.scope({ tools: ["read", "search"] });
```

A hop past the limit is a **deny**, never a pass-through: the child is not
created, and `attenuate()` raises `DelegationDepthExceeded` — a subclass of
`AttenuationDenied` whose `code` is `DELEGATION_DEPTH_EXCEEDED`, so it can be
told apart from a scope that is not a strict subset. The refusal is written to
the audit trail like any other decision, with the observed depth and the limit:

```json
{"event": "attenuation", "decision": "Deny", "depth": 5, "max_delegation_depth": 4,
 "reason_code": "DELEGATION_DEPTH_EXCEEDED",
 "reason": "delegation depth 5 exceeds max_delegation_depth 4"}
```

Strict-subset attenuation still applies at every hop up to the limit. `max_depth`
on `scope()` lowers the limit for one tree but never raises it, and a scope token
rebuilt in another process is held to the receiving governor's limit. The
setting accepts `0` (no sub-agents) to `64`.

Enterprise enforces the same control server-side: a per-tenant default
(`default_max_subagent_depth`, 8) with a per-agent override, and the same
`DELEGATION_DEPTH_EXCEEDED` code on the refused spawn and its lineage event.

## Preview a scope without granting it

`scope()` and `attenuate()` grant authority, and every grant is recorded. To
show what an agent or a sub-agent would hold — on an admin page, say — preview
it instead. A preview runs the same engine check and records nothing
(`watchlight` / `@watchlight/sdk` 0.13.0 and later):

In these fragments, `govern` is your governor.

```python
preview = govern.preview_scope(tools=["read_document", "get_results"])
reader = preview.preview_attenuate(tools=["read_document"], agent="document-reader")
reader.allowed, reader.allowed_tools      # (True, ['read_document'])
```

```ts
const preview = await govern.previewScope({ tools: ["read_document", "get_results"] });
const reader = preview.previewAttenuate({ tools: ["read_document"], agent: "document-reader" });
```

A preview is data, not a scope: it cannot authorize, delegate or mint a token.
When a scope would be refused, `allowed` is false and `violations` and `reason`
say why (`reason_code` is `DELEGATION_DEPTH_EXCEEDED` for a hop past the depth
limit). `scope.preview_attenuate(...)` / `scope.previewAttenuate(...)` previews
a child of a live scope the same way.

## Worth knowing

- A typical chain — orchestrator → task agent → tool agent — is depth 2 or 3,
  well inside the default limit.
- A scope bounds what a delegated agent may *hold*, checked when you delegate,
  and a governor from `delegate` checks every `authorize` and `tool` call
  against it (tool, resource, intent and time budget) before the policy. A call
  outside the scope is denied and recorded; the policy decides every call inside
  it, so confining a sub-agent means narrowing the scope **and** writing the
  policy. See [using the governor](using-the-governor.md#a-delegated-governor-checks-its-scope).
- A delegated governor acts only under its scope. It cannot mint a root scope,
  a scope token or an approval, rename itself with `as`, delegate a scope from
  outside its own lineage, change policies, the audit sink or the backend, or
  take an approval hook; each refusal is recorded. A request for more than
  the parent holds is refused (`AttenuationDenied`), and a time budget is
  granted exactly or refused, never shortened.
- A token's claims are readable by anyone holding it. Do not put anything
  confidential in a scope.
- An attenuation for a named sub-agent (`attenuate(agent=…)` or `delegate()`)
  records that sub-agent's `actor_chain`, and its `resource` reads
  `scope for <name>`, on grants and refusals alike.
- `scope.expired` and `scope.assert_active()` tell you whether a scope you have
  held across time can still act.

## Next

- **[Sub-agent confinement](../examples/patterns/subagent-confinement.md)**
  — the pattern, with the tests that prove it.
- **[Govern an agent you already have](governed-agents.md)** — attenuated
  scopes behind a framework agent.
- **[How policy works](policies.md)** — the Cedar layer that decides each
  individual action underneath the tree.
