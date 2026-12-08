# Sub-agent scope attenuation

A sub-agent's blast radius is exactly the set of tools it holds. Attenuation is
the guarantee that a child can only ever do *less* than the agent that spawned
it — never more.

```python
from watchlight import govern

# what the top-level agent starts with
root = govern.scope(tools=["read_file", "web_search", "send_email"], intents=["research"])

researcher = root.attenuate(tools=["read_file", "web_search"])   # no send_email
reader     = researcher.attenuate(tools=["read_file"])           # narrower still

print(researcher.allowed_tools)  # ['read_file', 'web_search']
print(reader.allowed_tools)      # ['read_file']
```

Hand each sub-agent its own scope's `allowed_tools` and it is structurally
incapable of reaching for anything else.

`govern.scope(...)` declares the root authority, the most that any agent in
the tree can hold. `.attenuate(...)` derives a child from it: every dimension
you pass (tools, intents, resources) is checked against the parent, and any
dimension you leave out is inherited unchanged.

A governor from `govern.delegate(scope, "name")` holds that scope and checks
each of its calls against it before the policy, so a sub-agent that reaches for
a tool outside its scope is denied, not just left without the tool.

To see what the child actually received, read `.allowed_tools`,
`.allowed_intents`, `.allowed_resources` and `.depth`. These report the grant
the engine accepted, never the request you made.

## It refuses to widen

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
