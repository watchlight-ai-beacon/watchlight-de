# How policy works

Every decision is one [Cedar](https://www.cedarpolicy.com/) evaluation: *may this
principal take this action on this resource, in this context?* Policies are
`permit` and `forbid` rules you keep in a [policy file](policy-files.md).

```cedar
permit(principal, action == Action::"read", resource)
when { context.tier == "gold" };
```

## The request

| You pass | A policy names it | Example |
|---|---|---|
| `principal` — on whose behalf | `principal`, or `principal == User::"alice"` | `User::"db:4412"` |
| `action` — the verb | `action`, or `action == Action::"read"` | `read` |
| `resource` — what it acts on | `resource`, or `resource == Resource::"doc-1"` | `trip/AX8821` |
| `context` — the runtime facts | `context.amount`, `context.mfa`, … | `{"amount": 500}` |

A bare word — `principal`, `action`, `resource` — matches anything. `==` pins it.

## Default deny

No rule that permits a request means `Deny`. You open access one `permit` at a
time, and a governor with no policies at all denies everything.

```python
govern.load("watchlight.policy.json")
assert govern.has_policies, "no policies loaded — every call would be denied"
```

## `when` and `unless`

`when { … }` must be true for a rule to apply; `unless { … }` must be false.
Both read `context`, which is where every runtime fact lives.

```cedar
// spend cap
permit(principal, action == Action::"transfer", resource)
when { context.amount <= 1000 };

// kill switch: normal authority, revoked by a flag
permit(principal == Agent::"payments", action, resource)
unless { context.quarantined == true };
```

## `forbid` wins

A request is allowed only when at least one `permit` matches it and no `forbid`
does. A single matching `forbid` overrides any number of matching permits.

```cedar
permit(principal == User::"admin", action, resource);
forbid(principal, action == Action::"delete", resource);   // admin still can't delete
```

That is why a `forbid` is the right shape for a hard boundary — a compliance
rule, a quarantine — that must hold whatever else is granted.

## Name the entity type

The accepted principal types are `User`, `Agent`, `Group`, `Role`, `Tool`,
`Resource` and `Workflow`. Write the type on both sides:

```python
from watchlight import principals

govern.authorize(action="book", principal=principals.user("db:4412"))
```

A **bare** identifier, such as `db:4412` with no `Type::`, is read as a `User`.
It matches `principal is User` and a policy naming `User::"db:4412"`, and it
never matches a policy that names the id under another type. So write the type
for an agent, a group or a role.

Build a reference from an outside id with `principals.user`, `principals.agent`
or `principals.entity`. The engine parses a request reference strictly, so a
quote, an apostrophe or a backslash in the id must be escaped, and the helpers
do that. They refuse an id with a character that is not printable, such as a
no-break space or a zero-width space, because the engine accepts it only as
`\u{…}`. A reference with an unescaped quote or apostrophe, or with anything
after the closing quote, is refused as an invalid request. When you generate a policy from data,
`principals.for_policy` (TypeScript `policyEntityRef`) builds the same string
for the policy text.

The action is always type `Action`; a policy giving it another type is rejected.
Full detail is in [the identity model](identity-model.md).

## What the engine resolves

Most policies decide on **runtime facts** that you pass in at call time. For
those, the engine reliably resolves the following:

- Any `context.*` field you pass. You can compare it with `==`, `!=`, `<`, `<=`,
  `>` and `>=`, and combine comparisons with `&&` (and), `||` (or) and `!` (not).
- An `==` test on the principal, the action or the resource, such as
  `principal == User::"alice"`.
- `is`, which tests an entity's type, as in `principal is User`.
- `like`, which matches a string against a glob pattern, as in
  `context.path like "public/*"`.
- `.contains()`, `.containsAny()` and `.containsAll()`, which test a set that
  you put in `context`.

Three things do **not** resolve, in either edition, and none of them can ever
allow. There is no entity store to consult.

- App-defined entity attributes, such as `principal.clearance`. The policy
  loads, and the rule denies.
- Entity relationships, such as `principal in Group::"admins"`.
- `in` against a list of strings, such as `context.role in ["admin", "ops"]`.
  `in` is the entity-hierarchy operator, not list membership.

The Python package refuses a policy that uses `in` this way: `allow` and
`load` raise `PolicyCompileError`. (`action in [Action::"read", Action::"list"]`
is the form of `in` to use: a list of actions in the action scope.) The
TypeScript SDK's current engine loads such a policy without an error, and the
rule never matches, even when the role *is* `admin`. Pass those facts in `context` and test membership with a
set: `context.roles.contains("admins")`,
`context.roles.containsAny(["admin", "ops"])`, `context.role == "editor"`.

> [!NOTE]
> **String matching uses `like`, not `.startsWith()`**
>
> Cedar has no `.startsWith()` or `.endsWith()` on **strings**, and a policy
> using them fails to load. `.contains()` is for sets only: on a string the
> policy loads, and the rule denies. Use a glob: `like "analyze_*"`,
> `like "*_report"`, `like "*write*"`.

## Cheat sheet

| You want to… | Write |
|---|---|
| Match a specific user | `principal == User::"alice"` |
| Match any user | `principal is User` |
| Match one action | `action == Action::"read"` |
| Match one resource | `resource == Resource::"doc-1"` |
| Require a condition | `when { context.mfa == true }` |
| Exclude a condition | `unless { context.quarantined == true }` |
| Match a string pattern | `when { context.path like "public/*" }` |
| Numeric guard | `when { context.amount <= 1000 }` |
| Hard block, beats any permit | `forbid(...)` |
| Guard a key that may be absent | `when { context has owner && … }` |

A rule that reads a key nothing supplied falls through to `Deny`, so write `has`
before the comparison.

The full language is documented at
[docs.cedarpolicy.com](https://docs.cedarpolicy.com/policies/syntax-operators.html).

## Next

- [Governance patterns](../examples/patterns/README.md) — a policy for each
  high-stakes decision, each one run against the real engine on every commit.
- [The identity model](identity-model.md) — what `principal` and `context.actor`
  contain, and what a policy can name.
- [Enforcement effects](enforcement-effects.md) — the annotation that holds an
  action for a person, and the one that runs a rule without enforcing it.
- [Role-based access control](rbac.md) — passing one role or several, and the
  membership test to use.
- [Attribute-based access control](abac.md) — deciding on runtime facts, and
  bounding a role with them.
- [Testing your policies](testing-policies.md) — golden fixtures, and the CLI
  that fails a CI run.
