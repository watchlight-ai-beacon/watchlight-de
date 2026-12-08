# Field & Behavior Reference

This page lists every field the Developer Edition accepts, what each one does,
and what it does **not** do. The second part matters: a field that looks like a
control but enforces nothing is dangerous, because you may rely on it without
knowing it has no effect. So every field below carries one of these labels:

- **Enforced** means the engine reads the field and it can change the decision.
- **Advisory** means the field is accepted and passed along (for example into
  lineage), but it does **not** limit the decision in the Developer Edition.
- **Platform** means the field is filled in and enforced by the governed
  control plane (**Watchlight Enterprise**). In the in-process engine it has no
  effect, or holds a constant placeholder value.

Everything on this page was checked against the published `watchlight-engine`
wheel.

## `authorize` request

An authorization request names who is acting (`principal`), what they want to do
(`action`), what they want to do it to (`resource`), and optionally extra facts
(`context`) and a declared purpose (`intent`):

```json
{ "principal": "...", "action": "...", "resource": "...",
  "context": { ... }, "intent": { ... } }
```

The table describes how the engine treats each field.

| Field | Status | Notes |
|---|---|---|
| `principal` | **Enforced** | A typed Cedar entity reference: `User::"alice"`, `Agent::"<name>"`. Accepted types are `User`, `Agent`, `Group`, `Role`, `Tool`, `Resource`, `Workflow`; any other refuses the call (`AuthorizeRequestError`, audited as a Deny). A bare untyped string is read as a `User`: `x` is `User::"x"`, and it never matches a policy naming that id under another type. Empty, whitespace-only or control-character values raise. Omitted, the SDK sends `Agent::"<agent-name>"`. See [the identity model](identity-model.md#what-principal-contains). |
| `action` | **Enforced** | Matched as `Action::"<value>"`. |
| `resource` | **Enforced** | Matched as `Resource::"<value>"`. |
| `context.<key>` | **Enforced** | Read by Cedar `when` / `unless`. A missing key referenced by a **`forbid`** denies — a deliberate deviation from raw Cedar. |
| `context.actor` | **Reserved · Enforced** | The acting agent, set by the SDK from the governor's name (RFC 8693 `act.sub`). Read it as `context.actor == "<name>"`. A caller value that differs raises `ReservedContextError`; an identical one is accepted. |
| `context.actor_chain` | **Reserved · Enforced** | The delegation chain, root first, set-valued: `context.actor_chain.contains("<name>")`. Only `delegate` builds it. A caller value that differs raises `ReservedContextError`. It holds at most `max_delegation_depth` + 1 entries (9 by default) and never more than `MAX_ACTOR_CHAIN` (65), with at most 65536 bytes of names in total (`MAX_ACTOR_CHAIN_BYTES`). |
| `context.agent` | **Not usable** | The engine overwrites this key with an object, so a policy comparing it to a string never matches and the call silently denies. Use `context.actor`. |
| `context.agent.anomaly_score` | **Platform** | Behavioral drift score, supplied by the engine and unforgeable. **Stubbed at 0** in DE. |
| `context.agent.quarantined` | **Platform** | Set by the platform's quarantine pipeline; always `false` in DE. |
| `intent.category` | **Enforced** | Drives the intent rules below. |
| `intent.risk_level` | **Enforced** | `critical` requires human approval (below). |
| `intent.objective` / `justification` | **Enforced** | Some categories require a `justification` (below). |

### Intent enforcement (above Cedar)

The engine makes four decisions **no policy expresses**. They fire even under
`permit(principal, action, resource)`, so account for them when you predict a
verdict from your own inputs.

| Intent | Behavior |
|---|---|
| `financial_operation` | **Denied** unless a `justification` is supplied. With one, the call requires **human approval** (see below). |
| `risk_level: critical` | Requires **human approval** (see below). |
| `system_administration` | **Denied** unless a `justification` is supplied |
| `security_compliance` | **Denied** unless a `justification` is supplied |

A call that requires human approval this way is **denied** in the Developer
Edition. The in-process engine has no operator who could approve it, so it
raises no approval request and returns `Deny` (`escalation_required` is
absent or `false`). This is separate from a policy's
`@enforcement_effect("require_approval")`, which the SDK turns into
`NeedsApproval` (see [Approval tokens](#approval-tokens)).

## `attenuate_scope` (sub-agent confinement)

When an agent hands work to a sub-agent, it gives the sub-agent a narrower
scope derived from its own. The engine checks each field of the new scope
against the parent's, so a sub-agent can never hold more authority than the
agent that created it:

| Field | Status | Notes |
|---|---|---|
| `allowed_tools` | **Enforced** | Child must be a subset of the parent's. |
| `allowed_intents` | **Enforced** | Child must be a subset. |
| `allowed_resources` | **Enforced** | The engine compares matchers as **exact strings**: each child matcher must equal one of the parent's, or the parent must hold `*`. The `watchlight` governor checks narrower prefixes itself first; see [Resource matchers in a scope](#resource-matchers-in-a-scope). |
| `max_depth` | **Enforced** | A **decrementing budget**: a child's `max_depth` must be ≤ parent − 1; `0` means the scope cannot delegate further. |
| `time_budget_seconds` | **Enforced** | Omitted, the child inherits the whole seconds its parent has left. A named budget is granted exactly or refused (`TimeBudget`), never shortened: one larger than the parent's own budget or its remaining time is refused. |
| `depth` | **Advisory** | Carried into the granted scope for lineage. In DE it is **not** cross-checked against `max_depth` — don't rely on it as a ceiling; `max_depth`, and the governor's `max_delegation_depth` (8 by default), are the enforced controls. |

### Resource matchers in a scope

A resource matcher is an exact string, the bare `*` (any resource), or a
prefix that ends in one `*`. A scope that holds `tickets/*` admits
`tickets/123` and `tickets/1/42`. It does not admit `tickets/1/../2`: a
resource with a `..` segment is refused by every matcher.

With the `watchlight` governor (`Watchlight`, in both lanes), a sub-agent's
scope can name a narrower prefix. `tickets/1/*` is within `tickets/*`, so
`attenuate` and `delegate` grant it. A matcher outside every parent matcher is
refused with `AttenuationDenied` (`AllowedResources`), and never dropped. The
governor makes this check before it asks the engine. The full rules are in
[Delegated governor matching](#delegated-governor-matching).

```python
# prefix.py: a prefix matcher in a scope, and a narrower one for a sub-agent.
from watchlight import AttenuationDenied, Watchlight

govern = Watchlight(agent="support-agent")
# Short for the example: this policy admits any principal and any resource.
govern.allow('permit(principal, action == Action::"read_ticket", resource);')

root = govern.scope(tools=["read_ticket"], resources=["tickets/*"])

# A narrower prefix is within tickets/*, so the sub-agent scope is granted.
child = root.attenuate(resources=["tickets/1/*"])
print("granted:", child.allowed_resources)

# A matcher outside tickets/* is refused, never dropped.
try:
    root.attenuate(resources=["orders/*"])
except AttenuationDenied as denied:
    print("refused:", ", ".join(denied.violations), "-", denied.reason)

# A delegated governor checks each resource against the scope's matchers.
helper = govern.delegate(child, "ticket-reader")
for resource in ["tickets/1/42", "tickets/2/7", "tickets/1/../2"]:
    print(resource, helper.authorize(action="read_ticket", resource=resource)["decision"])
```

```text
granted: ['tickets/1/*']
refused: AllowedResources - a requested resource is not within the parent scope's resources
watchlight: governing 'ticket-reader' (dev mode, in-process engine)
watchlight: ALLOW  read_ticket tickets/1/42
tickets/1/42 Allow
watchlight: DENY   read_ticket tickets/2/7     not authorized
tickets/2/7 Deny
watchlight: DENY   read_ticket tickets/1/../2     not authorized
tickets/1/../2 Deny
```

The `watchlight:` lines are the dev-mode decision log. The TypeScript lane
(`root.attenuate({ resources: ["tickets/1/*"] })`, `govern.delegate(child,
"ticket-reader")`) prints the same decisions.

> [!CAUTION]
> **The engine and the framework plugins compare resource matchers as exact strings**
>
> Narrower prefixes are a rule of the `watchlight` governor only. The engine's
> `attenuate_scope`, and a framework plugin's run handle
> (`spawn_subagent(..., allowed_resources=...)`), accept a child matcher only
> when it equals one of the parent's, or the parent holds `*`. Under a parent
> that holds `tickets/*`, a child asking for `tickets/*` is granted, and a
> child asking for `tickets/1/*` or `tickets/123` is refused with
> `ScopeAttenuationDenied`:
>
> ```text
> ['tickets/*'] granted
> ['tickets/1/*'] refused: ScopeAttenuationDenied - 1 resource(s) not in parent.allowed_resources (e.g. ["tickets/1/*"])
> ['tickets/123'] refused: ScopeAttenuationDenied - 1 resource(s) not in parent.allowed_resources (e.g. ["tickets/123"])
> ```
>
> On that path, name the sub-agent's exact resources when the root spawns it,
> or give it its parent's matcher unchanged. `*` cannot be granted to a
> sub-agent.

## Delegated governor matching

A governor from `delegate` checks every call against its scope before any
policy runs (see
[a delegated governor checks its scope](using-the-governor.md#a-delegated-governor-checks-its-scope)).
These are the exact rules, the same in both lanes:

- **tool**: a `tool` call checks the function's name; its action is the
  intent. A plain `authorize` call checks its action and, for a `tool/<name>`
  resource, `<name>` too: both must be in the scope's tools. The TypeScript
  `check` and `governedHooks` check the named tool, as `tool` does. A lambda or
  unnamed function has no name to check, so a delegated governor refuses to
  wrap one. To bound what a delegate can do through `tool()` or `check()`,
  restrict its intents as well as its tools.
- **resource**: when the scope lists resources, a matcher must admit the
  resource. The table below gives the matcher rules.
- **intent**: when the scope lists intents, the intent must be one of them; a
  call that names none is denied.
- **time budget**: a spent scope denies every call. The budget is checked when
  a call is decided; a body already running is not interrupted.

A resource is checked against the scope's resource matchers as follows:

| Rule | Detail |
|---|---|
| Matcher forms | An exact, case-sensitive string, or a prefix ending in one `*` (`docs/*`). A scope holding a matcher of any other form admits no resource. |
| No decoding | Matchers and resources are opaque strings, never paths. The governor does not decode or canonicalise them, so a tool that reads a path must canonicalise it itself. |
| Refused by every matcher | A resource holding a control character (C0, DEL, C1, NUL) or a lone surrogate. Also a resource that, after NFKC normalisation, has a segment anywhere that is `..` or starts with `..;` (segments split on `/` and `\`). This holds for an exact matcher too, so `docs/../x` is never admitted. |
| Exact matcher | Otherwise keeps `%` and `\` as characters of the name. |
| Prefix matcher | Also refuses a resource holding a `%` or a `\`, and applies the same checks to the remainder past the prefix. |
| Delegating a scope | Each matcher the child names must be within one of the parent's, or the delegation is refused (`AttenuationDenied`, recorded). A child that names none holds the parent's matchers. |
| A narrower prefix | Within the parent's when what it adds to the parent's prefix passes the checks above and does not end in a run of dots: `docs/a/*` is within `docs/*`; `docs/.*` is not. |

## What a delegated governor refuses

**Calls outside the scope.**

- A call outside the scope is a `Deny`. It never reaches the engine.
- No principal or context binding or body runs. The resource binding runs
  before the resource is checked.
- An approval token cannot admit it.
- Its decision record carries a `reason_code` (`scope_violation`,
  `intent_required`, `time_budget_exceeded`, `delegation_invalidated` or
  `scope_missing`) and the `violations` it broke.
- A tool, resource or intent outside the scope also invalidates the governor.
  Every later call through it, or through a governor delegated from it, is
  denied, and it cannot delegate further or mint a scope token.
- Invalidation is local to the process. A call that passed the scope check
  before a concurrent call invalidated the governor can still complete.

**No new authority.** A delegated governor acts only under the scope it was
delegated.

- `scope`, `preview_scope` / `previewScope`, `scope_from_token` /
  `scopeFromToken`, `mint_approval` / `mintApproval` and `as_` / `as` raise a
  `TypeError`.
- `delegate` from it accepts only its own scope or a scope minted under it.
- `delegate` on any governor refuses a scope the SDK did not mint (a `Scope`
  built by hand), and such a scope mints no token.
- Each refusal is recorded as a `Deny` with the `reason_code`
  `authority_refused`.

**Approvals.** A sub-agent never approves its own call.

- A delegated governor refuses an approval hook when the tool is wrapped
  (`tool` with `on_needs_approval` / `onNeedsApproval`, and the TypeScript
  `governedHooks` with `onNeedsApproval`).
- Its `NeedsApproval` surfaces as the usual `NeedsApproval` error.
- The human approves it through the root governor, which mints the approval
  naming the sub-agent's principal (`mint_approval` / `mintApproval`), and the
  call is made again with that token.

**Immutability.** A delegated governor cannot change policies, the audit sink
or the backend; only the root governor can.

- Who it is and what it may do come from what the SDK recorded when it minted
  the scope and the governor, never from the object.
- Its name, actor chain and scope, and every field of a scope, cannot be
  changed. A write raises a `TypeError` and is recorded.
- Its class or prototype cannot be replaced.
- A copy of a governor has no engine and cannot decide.

## Scope tokens (`to_token` / `scope_from_token`)

`Scope.to_token()` serialises an attenuated scope for another process;
`Watchlight.scope_from_token(token)` (TS: `scope.toToken()` /
`await govern.scopeFromToken(token)`) re-establishes it. A token is shaped
`wls1.<base64url(canonical JSON claims)>.<base64url(HMAC-SHA256)>`, and the HMAC
covers `"wls1." + <payload segment>` under the shared secret.

When a governor receives a token, it runs every check below. If any check
fails, the token is refused.

| Check | Status | Notes |
|---|---|---|
| Secret | **Required** | `signing_secret` / `signingSecret` or `WATCHLIGHT_SIGNING_SECRET`, at least 16 bytes. No default — mint and verify raise `ScopeTokenError("no_secret")` without one. Takes an ordered list to rotate without a cutover: see [the signing secret](signing-secret.md). |
| Length | **Enforced** | Tokens over 16 384 characters are rejected unparsed. |
| Version | **Enforced** | Only `wls1`; the prefix is part of the signed bytes. |
| Encoding | **Enforced** | Strict base64url, no padding, canonical; the payload must be canonical JSON (sorted keys, no whitespace, set arrays sorted by code point). |
| Signature | **Enforced** | Constant-time compare, checked before the payload is parsed. |
| Schema | **Enforced** | Exactly `agent, root, chain, depth, iat, exp`; unknown fields, non-integers, `depth ≠ len(chain)`, `root.max_depth > 64`, or `len(chain) > 64` are rejected — a structural bound; the receiving governor's `max_delegation_depth` also applies. |
| Identity | **Enforced** | `agent` must equal the verifying governor's `agent`. |
| Time | **Enforced** | `iat` at most 60 s in the future; `exp` in the future; `exp − iat ≤` the deepest level's `time_budget_seconds`. Minting caps `exp` at the scope's remaining lifetime. |
| Subset | **Enforced by the engine** | The root is rebuilt and every `chain` level is replayed through `attenuate_scope`; a widened level raises `AttenuationDenied`, and a grant that differs from the claimed level is rejected (`mismatch`). |
| Expiry | **Enforced** | A rebuilt scope's `expires_at` is clamped to `exp`; past it, `attenuate()` / `to_token()` raise `ScopeTokenError("expired")`; `assert_active()` / `.expired` for callers holding a scope across time. |

A shared secret is integrity within one trust domain, not attestation. The root
is rebuilt from the token, so anyone holding the secret can mint any scope, root
included. See [scope attenuation](scope-attenuation.md).

## Reject unknown fields

An unrecognised key — a typo like `max_dept`, or a field the engine does not
read — is **ignored**, so a misspelled constraint silently does nothing. Keep
request and scope objects minimal, and diff them against the tables above.

## MCP PEP (`watchlight-mcp`)

The `watchlight-mcp` package has three entry points that put a policy
enforcement point (PEP) in front of an MCP server: `serve()` for an HTTP
server, `serve_background()` for the same thing on a background thread, and
`serve_stdio()` for a server that speaks over standard input and output. The
full walkthrough, configuration and error codes are on
**[Govern an MCP server](mcp-server.md)**. These are the signatures; they do not run as
written:

```python
# Front a Streamable-HTTP MCP server (HTTP↔HTTP proxy). tls_cert/tls_key
# terminate downstream TLS; upstream_ca trusts a private https upstream
# (the three TLS parameters require watchlight-mcp >= 0.4.0):
serve(listen_addr, upstream_url, upstream_server,
      policy_files=None, audit_path=None, upstream_timeout_ms=30000,
      tls_cert=None, tls_key=None, upstream_ca=None,
      principal_header=None, allow_unattributed=False)   # last two: watchlight-mcp >= 0.4.4

# Non-blocking variant — returns a handle for hot policy reload + shutdown
# (requires watchlight-mcp >= 0.3.0). Takes the same parameters as serve();
# its TLS parameters, like serve()'s, require watchlight-mcp >= 0.4.0:
serve_background(...) -> PepHandle   # .reload_policies(files), .stop(), .running

# Govern a stdio-launched MCP server — spawns it as a child, relays JSON-RPC
# over stdin/stdout (requires watchlight-mcp >= 0.2.0):
# Since 0.4.4 exactly one of agent_id / principal_id is required, unless
# allow_unattributed=True:
serve_stdio(upstream_command, upstream_server, agent_id=None,
            principal_id=None, allow_unattributed=False,
            policy_files=None, audit_path=None)
```

All three authorize every governed call (`tools/call`, `resources/read`,
`resources/subscribe` and `prompts/get`) inside the PEP's process before the call
reaches the server. When a call is refused, the MCP client receives a JSON-RPC
[error code](mcp-server.md#error-codes), not a Python exception. Error
`-32001` means a policy denied the call, and error `-32002` means the call's
identity was missing or refused. Every governed call needs an identity; see
[Identity](mcp-server.md#identity).

`serve()` and `serve_background()` themselves raise a Python exception when
they cannot start, for example when a policy file cannot be read or does not
match the schema, or when the address is already in use.

## Egress hook (`on_result` / `onResult`)

You bind the hook as `@govern.tool(intent, ..., on_result=hook)` in Python, or
`govern.tool(fn, { intent, onResult })` in TypeScript. It works the same way on
`governTool` / `governTools` and `governedHooks` (Claude `PostToolUse`). The
hook receives `(result, info)` **after the body returns and before the caller or
model sees the result**. `info` is `{intent, resource, principal, decision_id}`
(TS: `decisionId`), plus `obligations` when the decision that let the body run
carries any.

What happens next depends on what the hook does:

| Hook outcome | Status | Effect |
|---|---|---|
| returns a value | **Enforced** | The value **replaces** the payload the caller / model receives. |
| returns `None` / `undefined` / `null` | **Enforced** | The payload passes through unchanged. |
| raises / throws | **Enforced** (fail-closed) | The payload is **withheld** and the raw result is never returned. The Claude `PostToolUse` hook cannot throw back to the SDK, so the model receives the opaque `"not authorized"` string instead. |
| outruns `onResultTimeoutMs` / `on_result_timeout_ms` (default 8000 ms) | **Enforced** (fail-closed) | Same as a throw: `EgressTimeout`, `withheld: true`. A hook that settles later is discarded. In TypeScript, and on an async tool body in Python, the deadline always applies and cannot be switched off. On a synchronous Python body it applies only when you pass `on_result_timeout_ms`; the hook then runs on a worker thread. |
| async hook on a **synchronous** body (Python) | **Enforced** (fail-closed) | `TypeError`, and `withheld: true`. An async hook needs an async tool body. |
| `info.decision_id` | **Enforced** | The same id as the decision line that let the body run — the approved decision on a human-in-the-loop path. Pass it to `sanitize(..., decision_id=)` and `screen(..., decision_id=)` inside the hook so their records join too. |
| `info.obligations` | **Enforced** | The obligations of that decision (see [Obligations](#obligations-obligations-on-an-allow)); present only when the Allow carries any. A missing obligation is *no permission*, not *no limit*. |

Every run writes a value-free **`egress`** audit record: `{ts, agent, principal,
intent, event: "egress", resource, replaced, decision_id}` plus `withheld: true`
when the payload was held back. It never carries the result or anything derived
from it. No hook, no `egress` record.

## Framework adapters — what each one can express

An adapter must reach the same verdict a hand-written governed tool reaches for
the same inputs. Where it cannot, the rule fails closed and silently: a policy
reading a term the adapter never carried denies, and that denial looks exactly
like a policy denial.

| Adapter | Intent | Subject | Resource | Cedar `context` | Human-in-the-loop | Egress |
|---|---|---|---|---|---|---|
| `govern.tool()` / `@govern.tool` | `intent` | `principal` | `resource` | `context` | `onNeedsApproval` / `on_needs_approval` | `onResult` / `on_result` |
| `governTool(tool, …)` (TS) | `intent` | `principal` | `resource` | `context` | `onNeedsApproval` | `onResult` |
| `governTools(tools, …)` (TS) | `intentFor(name)` | `principal` | `resourceFor(name)` | `context` | `onNeedsApproval` | `onResult` |
| `governedHooks(…)` (TS) | `intentFor(name)` | `principal` | `resourceFor(call)` | `context` | `onNeedsApproval` | `onResult`, `onResultTimeoutMs` |
| `governed_plugin()` (Python) | per call, `authorize_action(action, …)` | per call, `authorize_action(…, principal=…)` — **needs `watchlight-agent-sdk` ≥ 0.7.0** | per call, `authorize_action(…, resource)` | per call, `authorize_action(…, context=…)` | `authorize_action_detailed` → `needs_approval` | — |

**Bindings.** On `governTool` / `governTools`, `principal`, `resource` and
`context` are each a constant value or a function of the tool's own
`invoke(input, config)` arguments. On `governedHooks`, `principal` and `context`
are a value or a function of the call the SDK is about to make,
`({ toolName, toolInput }) => value`, and `resourceFor` is
`({ toolName, toolInput }) => string | undefined`. Both TS adapters also take
`agent`, the per-adapter rename that lands on the record and in `context.actor`.

**Defaults.** No `principal` → the agent, `Agent::"<name>"`. No `resource` /
`resourceFor` → `tool/<name>`. No `context` → empty, so a rule reading
`context.*` denies. A single shared `resource` is deliberately not offered on
`governTools` or `governedHooks`: it would collapse every tool onto one anchor.
Map per tool with `resourceFor`, returning `undefined` to keep the default.

**Approval.** `governTool` raises `NeedsApproval` carrying the decision id, as
`govern.tool()` does; `governedHooks` denies the call. In both, an
`onNeedsApproval` returning `true` re-authorizes under a single-use token.

**The Python plugins are constructor wiring.** `governed_plugin()` builds a
published framework plugin and hands it the in-process engine. Every per-call
term goes on its run handle, the subject included:

In this fragment, `plugin` is a framework plugin from `governed_plugin()`.

```python
from watchlight import principals

async with await plugin.start_run("support-agent") as handle:
    ok = await handle.authorize_action(
        "read_ticket", "tool/read_ticket",
        principal=principals.user(user_id),
        context={"caller": caller, "owner": owner},
    )
```

Omitted, the subject is the agent that runs — `Agent::"<agent uuid>"`.
`governed_plugin()` refuses `principal=`, `context=` and `resource=` at
construction with a `TypeError`: all three belong to a call.

**Name the entity type on this path.** `principal`, `resource` and the action
reach the engine exactly as written, and a typed reference discriminates:
`User::"u-1"` is not matched by a policy naming `Agent::"u-1"`. A bare name
is read as a `User`, so it matches only a policy naming that id under `User`. The action is
always Cedar type `Action`; a policy giving it another type is rejected.

This path collapsed every term to a bare name before `watchlight-agent-sdk`
0.7.0. Upgrading is a tightening — see [breaking
changes](breaking-changes.md).

## Obligations (`obligations` on an `Allow`)

A `permit` annotated with `@obligate_*` yields an `Allow` that carries structured
constraints the caller **must honour**. The engine parses a closed vocabulary at
load time — a malformed value rejects the policy — and the SDK surfaces it as
`result["obligations"]` (Python) / `d.obligations` (TS). The field appears only
on an `Allow` that carries at least one obligation, an approved
human-in-the-loop `Allow` included. Never on `Deny` or `NeedsApproval`.

| Annotation | Python | TypeScript | Status | Notes |
|---|---|---|---|---|
| `@obligate_redact("ssn, dob")` | `redact: ["ssn","dob"]` | `redact` | **Enforced by you** | Field names to strip before the result reaches the caller or the model. Comma-separated, trimmed, de-duplicated, at least one entry. |
| `@obligate_max_items("25")` | `max_items: 25` | `maxItems` | **Enforced by you** | Upper bound on how many items the caller may act on or return. Integer `1..=4294967295`. |
| `@obligate_log_values("false")` | `log_values: false` | `logValues` | **Enforced by you** | Whether the values handled under this decision may be logged. Exactly `true` / `false`. |
| `@obligate_<name>("raw")` | `extra: {name: ["raw"]}` | `extra` | **Advisory** | Any other key, passed through raw for your own code to interpret: per name, the sorted distinct values every carrying permit declared. Never interpreted. |

"Enforced by you" means the engine guarantees the field is present and exact.
The SDK does not itself redact, cap or silence a logger — read the field in your
code or in the `on_result` / `onResult` hook. Treat a missing obligation as *no
permission*, not *no limit* (`maxItems ?? 0`).

Worth knowing:

- **When several policies carry obligations, the strictest combination wins.**
  `redact` becomes the union of all the lists, `max_items` the smallest value,
  and `log_values` is `true` only if every policy says `true`. `extra[name]`
  keeps the sorted distinct values from all of them.
- **An obligation that cannot be read blocks the call.** If `max_items` is
  outside `1..=4294967295`, `log_values` is not a boolean, or `redact` is not a
  non-empty list of non-blank strings, the SDK raises `AuthorizeError` and the
  tool body does not run.
- **Obligations need engine 0.2.0 or later.** An older engine does not return
  the field at all.
- **Obligations are not logged.** They are strings written by the policy author
  and returned exactly as written, and nothing about them enters the audit
  trail.
- A `govern.test` fixture may state `"obligations": {...}` — see [testing your
  policies](testing-policies.md#asserting-obligations). Pattern: [allow but
  redact](../examples/patterns/allow-but-redact.md).

## Exceptions

The pure-Python API (`pip install watchlight`) signals a refusal by **raising** —
the decorated body or sub-agent spawn never runs. Catch the specific type; each
carries structured attributes so you can report exactly why.

| Exception | Base | Raised when | Attributes |
| --- | --- | --- | --- |
| `Denied` | `PermissionError` | A `@govern.tool` call is refused (fail-closed: no matching permit, or an explicit deny). | `.tool`, `.intent`, `.reason` |
| `AttenuationDenied` | `PermissionError` | `Scope.attenuate(...)` requests authority the parent doesn't hold (not a strict subset). | `.violations` (e.g. `['AllowedTools']`), `.reason` |
| `DelegationDepthExceeded` | `AttenuationDenied` | `Scope.attenuate(...)` or `delegate` would take the tree past `max_delegation_depth`. A deny, recorded in the audit trail with the observed depth and the limit. | `.code` (`"DELEGATION_DEPTH_EXCEEDED"`), `.depth`, `.limit`, `.violations` (`['MaxDepth']`) |
| `PolicyCompileError` | `RuntimeError` | `allow`, `load` or `reload` is given a policy the engine cannot compile. Nothing from that call is added, and `reload` keeps the old set. In TypeScript it surfaces at `await govern.ready()` or the next decision, and every decision throws it until a `reload` succeeds. Since 0.13.0. | `.policy`, `.source` |
| `ScopeTokenError` | `PermissionError` | `Scope.to_token()` / `Watchlight.scope_from_token()` cannot mint or refuses a token: no secret configured, malformed, unknown version, bad signature, wrong agent, future `iat`, expired, over-long lifetime, or an engine grant that differs from the claim. | `.code` (`no_secret`, `weak_secret`, `too_large`, `malformed`, `version`, `signature`, `identity`, `future_iat`, `expired`, `lifetime`, `mismatch`) |

In this fragment, `web_search` is a governed tool.

```python
from watchlight import Denied, AttenuationDenied, DelegationDepthExceeded

try:
    web_search("…")                    # a governed tool
except Denied as e:
    print(e.intent, e.tool, e.reason)  # report and stop — a policy must change
```

`Denied` and `AttenuationDenied` both subclass `PermissionError`, so a single
`except PermissionError` catches every authorization refusal if you don't need to
distinguish them. You import them from the top-level `watchlight` package.

Over the **MCP PEP** (`watchlight-mcp`) the same refusals arrive as JSON-RPC error
codes instead of exceptions — see [Govern an MCP server](mcp-server.md).

## Approval tokens

A permit annotated `@enforcement_effect("require_approval")` yields
`NeedsApproval`. After a human confirms, `govern.mint_approval(action=,
principal=, resource=)` / `govern.mintApproval({ action, principal?, resource? })`
mints a token to pass back to `authorize`. The token is
`<exp>.<nonce>.<hmac-sha256>`, bound to that exact `(principal, action,
resource)`, single-use, and TTL-bounded (2 minutes by default).

Two things decide where a token is valid, and **both defaults are per-process**:

| | Default | What it means | Configure |
|---|---|---|---|
| Signing key | A random key minted at import | A token cannot cross a process boundary, and a restart invalidates every outstanding approval | `approval_secret=` / `approvalSecret` |
| Single use | An in-process map of reserved ids | Atomic *within* the process (N concurrent consumes of one token yield exactly one `Allow`), but behind two replicas the same token can be consumed once on **each** — single-use is per-replica, not per token | `approval_store=` / `approvalStore` |

Both defaults are correct for an agent that runs as a single process. They are
wrong for an agent that runs as several replicas, and the SDK never switches to
a shared setting on its own, so a replicated agent must configure both.

This class is a sketch: `redis` is your Redis client.

```python
class RedisApprovalStore:
    def __init__(self, redis):
        self._redis = redis

    # ONE method, and the check and the set are the SAME step: `SET … NX`
    # reserves the id only if it is absent, and a None reply means it was
    # already there — this consume is a replay, so the approval is refused.
    def add(self, id, expires_at):                       # -> bool
        return self._redis.set(f"wl:appr:{id}", "1", nx=True, pxat=expires_at) is not None


govern = Watchlight(
    approval_secret=os.environ["APPROVAL_SECRET"],       # >= 16 bytes
    approval_store=RedisApprovalStore(redis),            # add(id, expires_at) -> bool
)
```

```ts
const govern = new Watchlight({
  approvalSecret: process.env.APPROVAL_SECRET,
  approvalStore: {
    // SET … NX is the atomic step; a null reply means the id was already there
    add: (id, expiresAt) =>
      redis.set(`wl:appr:${id}`, "1", { NX: true, PXAT: expiresAt }).then((r) => r !== null),
  },
});
```

The table below describes the remaining details of approval tokens and the
store.

| Behavior | Status | Notes |
|---|---|---|
| Secret precedence | `approval_secret` → `$WATCHLIGHT_APPROVAL_SECRET` → the signing secret → random per-process key | One value configures both kinds of token. Both take an ordered list — see [the signing secret](signing-secret.md). |
| Key derivation | **Never the secret itself** | The approval key is `HMAC-SHA256(secret, "watchlight-de:approval-token:v1")`, so an approval token and a scope token cannot be replayed as each other. |
| Weak secret | **`ApprovalError("weak_secret")` at construction** | Minimum 16 bytes. The error never echoes the secret. |
| Signed payload | **Length-prefixed and versioned** | `<utf8 length>:<field>` over the version marker, principal, action, resource, exp and nonce. No two triples can sign the same bytes. Both lanes sign identical bytes, so either verifies the other's token. |
| Store contract | **One atomic check-and-set:** `add(id, expires_at) -> bool` | Reserve `id` only if absent; return `true` when the reservation was new. `id` is `<exp>.<nonce>`, never the signature, so leaked rows yield no usable approval. `expires_at` is epoch milliseconds, so the row can carry a TTL. Synchronous in both lanes; TypeScript also accepts a promise. |
| Why atomic | **A read plus a write cannot enforce single use** | Concurrent consumes across threads, tasks and replicas all reach the store at once, so a read-then-write approves every one of them. In SQL: an insert that fails on a duplicate key. In Redis: `SET key value NX PXAT <expires_at>`. |
| Store failure | **Refuses the approval** | `false`, a raise, a non-boolean return, or (TypeScript) outrunning `DEFAULT_APPROVAL_STORE_TIMEOUT_MS` (2 s) all refuse. Python relies on the client's own timeout. One warning on stderr, then silence. |
| Every refusal | **The same hold** | Expired, tampered, signed with another key, already consumed, or unanswerable all surface as `NeedsApproval` with the uniform `approval required` reason. |
| Enterprise | KMS-signed, in signed lineage | The DE token is a local HMAC; Enterprise mints them KMS-signed into the fleet-wide execution graph. |
| Who expires a reservation | **You do — the SDK never deletes one** | `add` is its only write. An expired token is refused *before* the store is consulted, so a row past its deadline can never admit anything. A store that keeps every row is correct, merely unbounded. |
| Optional `prune(before)` | **Opportunistic, and never moves a verdict** | Called after a reservation, at most once a minute per governor, never concurrently, and not at all when `add` failed. The cutoff lags now by a minute, so a row another replica still needs is never dropped early. A failing `prune` changes nothing. |

Pattern: [destructive actions](../examples/patterns/destructive-actions.md).

## Audit sink

Every decision, `sanitization`, `screening`, `egress` and `attenuation` record is appended, value-free,
to `.watchlight/audit.jsonl`. On an ephemeral host that file is gone on the next
deploy, so the governor takes an **additive** sink — the same records, handed to
your code:

```python
from watchlight import Watchlight
govern = Watchlight(agent="my-agent", audit_sink=lambda record: store.insert(record))
```

```ts
import { Watchlight } from "@watchlight/sdk";
const govern = new Watchlight({ agent: "my-agent", auditSink: (record) => store.insert(record) });
```

### Keeping it off the request path

The sink is called inside the decision, before your tool body returns, so
anything durable is too slow to sit there. Configure batching and a background
worker hands the sink a **list** instead:

In these fragments, `insert_many` (`insertMany`) is your store's bulk insert, as in the [batching example](audit-trail.md#keep-the-sink-off-the-request-path).

```python
Watchlight(agent="my-agent", audit_sink=insert_many, audit_sink_batch=100, audit_sink_interval=2.0)
```

```ts
new Watchlight({ agent: "my-agent", auditSink: insertMany, auditSinkBatch: 100, auditSinkInterval: 2000 });
```

With batching configured, the sink behaves as follows:

| Behavior | Status | Notes |
|---|---|---|
| What the sink receives | **A list, not a record** | Setting either option changes the shape, so a sink written for one record has to be adapted. TypeScript names it `BatchAuditSink`. |
| The cost to a decision | **A queue put** | 50 decisions against a 50ms sink cost 3ms rather than 2.5 seconds. |
| Under pressure | **Bounded, oldest dropped** | A destination that stops responding must not become unbounded memory growth in the application it is auditing. The drop is reported once, and `govern.audit_dropped` (TypeScript: `govern.auditDropped`) counts the dropped records. Above zero means the trail has holes, and where they are is not recoverable. |
| On exit | **Flushed** | Queued records are delivered when the process ends normally. Before a deliberate shutdown, call `govern.flush_audit(timeout=5.0)` (TypeScript: `await govern.flushAudit()`) to wait for them. |
| A sink that raises | **Logged once, worker survives** | Otherwise the trail would stop for the life of the process. |

These rules apply to every sink, batched or not:

| Behavior | Status | Notes |
|---|---|---|
| Record shape | **Identical to the file line** | Its own copy, with exactly the fields the `audit.jsonl` line carries: a decision (`event: "decision", ts, agent, principal, intent, resource, decision, decision_id?, approved?`, and `actor_chain` on a call through a `delegate()`d governor), a `sanitization` or `screening` (counts, mode, `decision_id?`), an `egress`, or an `attenuation` (`node_id, parent_id, tools, depth, reason?`, and `actor_chain` when the scope is for a named sub-agent, whose `resource` then reads `scope for <name>`). Never argument values. Frozen in TypeScript. |
| Coverage | **Every record** | Including the attenuations of every scope derived via `govern.scope()`. |
| The local file | **On by default** | Written *first*; nothing the sink does can alter it. `audit_file=False` / `auditFile: false` makes the sink the sole destination — no `.watchlight` directory, and `counters()` raises instead of counting zero. With neither a file nor a sink the SDK warns once. |
| The default governor | **Configurable until its first record** | `configure_default(...)` / `configureDefault({...})` gives the exported `govern` a name, an `audit_dir`, a sink or a secret before its first governed call, and raises afterwards. An unconfigured default warns once that it has no sink. |
| Sharing | **One file per directory** | Every governor pointed at the same `audit_dir` appends to the same `audit.jsonl`. Those records interleave and are told apart only by their fields. |
| Blocking | **A returned promise is never awaited** | The sink is called synchronously after the append, so a synchronous sink's running time is part of every decision. A promise or awaitable it returns is not awaited: Node leaves it to settle, Python schedules it on the running loop. `authorize` returns the same verdict whether the sink works or fails, and a returned promise that never settles does not delay it. |
| Failure | **Isolated, reported once** | A throw is caught and one warning names the error *type*, never the record. Further failures are silent and the file keeps being written. Delivery is best-effort, so enqueue in the sink and drain with retries if you need every record acknowledged. |

Reference sinks — a Postgres row, an OTLP log record, a webhook — are in the
[audit-sink pattern](../examples/patterns/audit-sink.md).

### The record kinds are typed

There are five kinds, discriminated by `event`: `"decision"` on a decision and
the kind's name on every other one. A decision written before 0.13.0 has no
`event`, so read a missing one as a decision — `counters()` reads both, which is
how it counts decisions and nothing else.

TypeScript exports them as a union, so a sink narrows first and a field read off
the wrong shape stops the build:

```ts
import { type AuditRecord } from "@watchlight/sdk";

const auditSink = (r: AuditRecord) => {
  switch (r.event) {
    case "decision":
    case undefined:      return db.decision(r.principal, r.decision, r.decision_id);  // undefined: written before 0.13.0
    case "sanitization": return db.redaction(r.counts, r.total);
    case "screening":    return db.screening(r.counts, r.flagged);
    case "egress":       return db.egress(r.replaced, r.withheld === true);
    case "attenuation":  return db.scopeNode(r.node_id, r.parent_id, r.tools);
  }
};
```

Python exports the same five as `TypedDict`s — `DecisionRecord`,
`SanitizationRecord`, `ScreeningRecord`, `EgressRecord`, `AttenuationRecord` —
with `AuditRecord` as their union. One honest lane difference: `event` is
optional on `DecisionRecord`, for trails written before 0.13.0, so a checker
cannot narrow the decision case for you. Test it at runtime with
`record.get("event", "decision")` and cast. The distribution carries no `py.typed` marker,
so pyright resolves these from source while mypy treats the package as untyped.

`UnknownAuditRecord`, or a plain `Record<string, unknown>` / `dict`, still
satisfies the sink type, so an existing untyped sink keeps working.

## Counters

The trail is also an **input**. Cedar is stateless, so a quota policy —
`permit(...) when { context.reads_this_hour < 100 }` — needs a number.
`govern.counters(...)` folds the local `audit.jsonl` into it, right before the
decision it feeds:

In these fragments, `govern` is your governor.

```python
c = govern.counters(principal='User::"u1"', intent="read", window="1h")
govern.authorize(action="read", principal='User::"u1"', context={"reads_this_hour": c["count"]})
```

```ts
const c = govern.counters({ principal: 'User::"u1"', intent: "read", window: "1h" });  // synchronous
await govern.authorize({ action: "read", principal: 'User::"u1"', context: { reads_this_hour: c.count } });
```

Both forms return `{ count, principal, intent, resource, outcome, window: { seconds, start, end },
records, skipped, truncated, source }`. Counting works the same way in both
languages, as described below:

| Behavior | Status | Notes |
|---|---|---|
| What counts | **Decision records only** | A line with a string `decision` whose `event` is `"decision"` or absent (written before 0.13.0). Every other record kind is read past and never counted. |
| `outcome` | `allowed` (default) / `denied` / `all` | `allowed` = `decision == "Allow"`, approved ones included. `denied` = every decision that did not let the body run, so `Deny` **and** `NeedsApproval`. `allowed + denied == all`. |
| Matching | **Exact string equality** | `principal` is required and written as it appears on the record (`User::"u1"`). `intent` and `resource` narrow when given. No prefixes, no globs. A record without a `principal` matches no one. |
| Window | `(now − window, now]` | Start exclusive, end inclusive, on the record's own `ts`, never on file order. `window` is `"15m"`, `"1h"`, `"24h"`, `"7d"`, or seconds as a string or integer, positive and at most 366 days; anything else raises. `now` can be pinned to an ISO-8601 string, an aware `datetime` or a `Date` / epoch ms. Clock skew between the writers is yours to manage. |
| Off-by-one | **Counts decisions before this one** | The first call sees `0`, so `< 100` admits exactly 100 and denies the 101st. |
| Source | **`local` (default) or `external`** | `local` folds this container's `audit.jsonl`. An [audit sink](#audit-sink) is never read back, so on an ephemeral host the count restarts with the file. Configure a [counter source](#counter-source) to fold your durable store instead. |
| Bounded read | **Streamed, at most `max_bytes` / `maxBytes` (64 MiB)** | Taken from the **end** of the file. When the file is larger, `truncated` is `true` and `count` is a lower bound — omit the counter so the policy denies, raise the bound, or rotate the file. A line over 1 MiB or nested past 32 levels is skipped unparsed. |
| Cost | **A rescan per call** | No index, no cache. Sub-millisecond on a small trail, hundreds of milliseconds at tens of MiB. Rotate on a schedule longer than your widest window, or lower the bound. |
| Trust boundary | **The file's writers** | Anyone who can write the audit file can reset their own quota, and concurrent writers make the count approximate. |
| Malformed lines | **Skipped, counted in `skipped`** | Invalid JSON, no string `decision`, an unparseable `ts`, a leading BOM, or over the line or nesting cap. Nothing about the line is echoed. |
| Missing file | **Zero counts** | A fresh agent has done nothing yet; not an error. |
| Unreadable file | **`AuditTrailUnreadable`** | Exists but cannot be read. The path is on the error object (`.path`), not in the message. |

The pure form — `count_audit_records(path, ...)` / `countAuditRecords(path, {...})` —
counts any audit file. Pattern:
[quotas](../examples/patterns/quotas.md).

### Counter source

A counter source is the read side of the [audit sink](#audit-sink). The sink
writes the records and the source answers the same question over them, so a
quota spans every replica and survives a deploy.

In this fragment, `db` stands for your database client.

```python
govern = Watchlight(
    audit_sink=lambda record: db.insert("agent_audit", record),
    counter_source=lambda q: db.count_decisions(
        decisions_only=True,                 # event = 'decision', or absent before 0.13.0 — see the table below
        principal=q["principal"], intent=q.get("intent"), resource=q.get("resource"),
        outcome=q["outcome"], after=q["window"]["start"], until=q["window"]["end"],
    ),
)
```

```sql
-- the same query over the jsonb column of the audit-sink pattern
select count(*) from agent_audit
where coalesce(record->>'event', 'decision') = 'decision'   -- decisions only, before and after 0.13.0
  and record->>'principal' = $1
  and record->>'decision'  = 'Allow'      -- outcome = "allowed"
  and ts > $2 and ts <= $3;               -- start exclusive, end inclusive
```

```ts
const govern = new Watchlight({
  auditSink: (record) => db.insert("agent_audit", record),
  counterSource: (q) => db.countDecisions(q),
});
```

A counter source must follow these rules:

| Behavior | Status | Notes |
|---|---|---|
| The query | **Validated and resolved** | `{principal, outcome, window: {seconds, start, end}}`, plus `intent` / `resource` **only when the caller filtered on them** — omitted, never `None`, so one shared counting service sees one shape. `window.start` is exclusive, `window.end` inclusive, both ISO-8601 UTC, so it maps straight onto a range query. Validation runs before the source is called. |
| What it must count | **Decision rows only** | The same rules as the local scan. A `sanitization` or `screening` record can carry a `principal` of its own, so a query filtered on principal and window alone over-counts and the quota denies early. Filter on `event` being `"decision"` or absent: since 0.13.0 a decision carries `"event": "decision"`, so a filter on the absence of `event` alone counts none of the new ones. |
| The return | **A non-negative integer** | At most 2^53 − 1, identical in both lanes. A float, a string, `None` or a negative raises `CounterSourceError`. |
| Failure | **Fail-closed** | A raise becomes `CounterSourceError`, with a value-free message and the original as `__cause__` / `cause`. It never falls back to the local file. Handle it in the `context` binding the way you handle `truncated`: omit the counter, and the policy's Deny is audited. |
| The result | `source: "external"` | `records` and `skipped` describe the local scan that did not happen and are `0`; `truncated` is `false`. |
| Async sources | **`counters_async` / `countersAsync`** | A source may return a promise; read it with the async method. The synchronous `counters()` raises, naming the async one, rather than answering from the local file. |
| No source | **Nothing changes** | The local file is folded as above and `source` is `"local"`. |

#### Which forms compose

A `context` binding on a governed tool may be **synchronous or async**. An
async binding is awaited *before* the decision, so a count that needs a round
trip to your store is part of the context the policy evaluates. The table shows
what happens for each combination of counter source and binding:

| Counter source | `context` binding | What happens |
|---|---|---|
| none — the local file | synchronous | the local count feeds the policy |
| none — the local file | async | the same count, awaited before the decision |
| synchronous source | synchronous | the store's count feeds the policy |
| synchronous source | async | the store's count, awaited before the decision |
| **async source** | **synchronous** | `CounterSourceError`, naming `counters_async` / `countersAsync` — never a quiet fall back to the local file |
| **async source** | **async** | the store's count feeds the policy, through `tool()` |

In this fragment, `govern` is your governor and `user` returns the principal for a call.

```python
async def quota(o):
    c = await govern.counters_async(principal=user(o), intent="read", window="1h")
    return {} if c["truncated"] else {"reads_this_hour": c["count"]}

# An async binding needs an `async def` body: the decision is made before the
# body runs, so a synchronous tool cannot await one and raises `TypeError`.
@govern.tool("read", principal=user, context=quota)
async def fetch_document(o): ...
```

The async form belongs to the tool binding. `authorize` takes a context you have
already resolved. Handing it an unresolved promise raises
`UnresolvedContextError` before anything reaches the engine and writes no
decision record — a programming error is not a decision. Resolve first:

In this fragment, `govern` is your governor and `user_id` is the caller's principal. It runs inside an `async` function.

```python
counts = await govern.counters_async(principal=user_id, intent="read", window="1h")
govern.authorize(action="read", resource="doc", principal=user_id,
                 context={"reads_this_hour": counts["count"]})
```

```ts
const counts = await govern.countersAsync({ principal: userId, intent: "read", window: "1h" });
await govern.authorize({ action: "read", resource: "doc", principal: userId,
                         context: { reads_this_hour: counts.count } });
```

The binding is resolved **once per call**, before the decision and before the
re-decision an approval triggers, so both see the same attributes.

**How far the bound reaches.** A counter bounds one principal over a window,
inside the deployment that writes the records and reads them back. The same
bound evaluated centrally across every agent and environment is a **goal**,
which lives in the governed control plane (Enterprise).

## Performance

The engine runs **in-process**, so an authorization is a function call rather
than a network round-trip. A decision is tens of **microseconds**, which is what
makes it practical in front of *every* tool call.

The figures below were measured on an Apple M4 Max, single-threaded and warm,
with a small three-policy set. Each
figure is the pure decision core, excluding the audit-file write and your tool's
own work:

| | Python (`watchlight-engine`, native wheel) | Node (`@watchlight/engine`, WASM) |
|---|---|---|
| `authorize` p50 | ~33 µs | ~41 µs |
| `authorize` p99 | ~44 µs | ~55 µs |
| Throughput (1 core) | ~30,000 / s | ~24,000 / s |
| Cold start (first decision) | ~9 ms | ~47 ms |
| Add / hot-reload a policy (p50) | ~63 µs | ~91 µs |

Worth knowing:

- **The numbers grow with your policy set and the size of the context.**
  Measure your own set with a warm loop, and gate it with the
  [test harness](testing-policies.md) so that a policy change cannot slow decisions
  down or change a verdict without you noticing.
- **Cold start happens once**, when the engine is constructed. Starting Node's
  WASM engine costs more than loading Python's native wheel, but both happen
  only once per process.
- **Policies can be added to the running engine** with `govern.allow(...)`.
  No restart is needed, and each one takes tens of microseconds.
- **The figures leave out the audit write, but your decisions do not.** A
  synchronous [audit sink](#audit-sink) runs inside the decision, so its whole
  running time is added to every decision. Only an awaitable that the sink
  returns is scheduled without being awaited. Keep the sink's body cheap and
  hand the record to a queue, or configure
  [batching](#keeping-it-off-the-request-path), which turns the cost into a
  queue put.

## Read the editions table from code

Both packages ship the [Developer Edition and Enterprise](editions.md)
capability table as data, so a tool or a report can read it instead of copying
it. It is generated from [`docs/editions.yaml`](editions.yaml) and has the
schema `watchlight.editions/v1`. Each row in `capabilities` has an `id`, a
`capability` name, a `description`, and a `de` and an `enterprise` entry whose
`status` is `included`, `in_process` or `not_included`.

**Python.** The `watchlight` package carries the table as the package file
`_editions.json`. There is no function for it: read the file with
`importlib.resources`. Save as `editions.py` and run `python editions.py`:

```python
import json
from importlib.resources import files

table = json.loads(files("watchlight").joinpath("_editions.json").read_text(encoding="utf-8"))
print(table["schema"])
for row in table["capabilities"][:3]:
    print(f'{row["capability"]}: {row["de"]["status"]} / {row["enterprise"]["status"]}')
```

**Node.** `@watchlight/sdk` exports the table as `editions` from
`dist/editions.js`, with its TypeScript types (`EditionsTable`,
`EditionsCapability`, `EditionStatus`). It is not exported from the package
root, and `dist/editions.js` is a path inside the package, not a stable API
path: it can move in any release. Pin the `@watchlight/sdk` version if you
read it. Save as `editions.mjs` and run `node editions.mjs`:

```js
import { editions } from "@watchlight/sdk/dist/editions.js";

console.log(editions.schema);
for (const row of editions.capabilities.slice(0, 3)) {
  console.log(`${row.capability}: ${row.de.status} / ${row.enterprise.status}`);
}
```

Both print:

```text
watchlight.editions/v1
Framework integration: included / included
Local, in-process authorization: in_process / included
Cedar policies: included / included
```

The two copies hold the same data; `scripts/gen_editions.py --check` and the
test suites check that they match the YAML.

## See also

- [How policy works](policies.md) · [Examples](../examples/README.md) — the Cedar layer
- [Testing your policies](testing-policies.md) — golden fixtures and a CI gate
- [Enforcement effects](enforcement-effects.md) — `@enforcement_effect(...)` and HITL
- [Breaking changes](breaking-changes.md) — read before you bump the version
