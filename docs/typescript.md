# The TypeScript / Node lane

You get the same governance in your Node app, with no Python sidecar.
[`@watchlight/sdk`](https://www.npmjs.com/package/@watchlight/sdk) runs the same
compiled engine in-process, as WebAssembly, with the same API and the same
fail-closed semantics.

```bash
npm install @watchlight/sdk     # Node >= 22, no native toolchain
```

The five-minute `DENY` is in the [quickstart](quickstart.md), side by side
with Python. This page is what the lane gives you after that.

Everything below has a Python equivalent under a `snake_case` name.

## Govern a tool

Wrap your function with `govern.tool`. Each call is then decided by your
policies before the function runs. This example lets `pro` users search and
denies everyone else. Save it as `tool.mts` and run `node tool.mts`, as in the
[quickstart](quickstart.md):

```ts
import { govern, configureDefault, principals, Denied } from "@watchlight/sdk";

configureDefault({ agent: "research-agent" });

// Research is allowed only on the "pro" tier.
govern.allow('permit(principal, action == Action::"research", resource) when { context.tier == "pro" };');

type Query = { userId: string; tier: string; text: string };

async function webSearch(q: Query) {
  return `results for: ${q.text}`;
}

const search = govern.tool(webSearch, {
  intent: "research",
  principal: (q: Query) => principals.user(q.userId), // who the call is for
  resource: "index/web",
  context: (q: Query) => ({ tier: q.tier }),          // what a policy reads as context.*
});

console.log(await search({ userId: "u1", tier: "pro", text: "watchlight" }));
try {
  await search({ userId: "u2", tier: "free", text: "watchlight" });
} catch (e) {
  if (!(e instanceof Denied)) throw e;
  console.log(`denied: ${e.message}`); // the body did not run
}
```

```text
watchlight: governing 'research-agent' (dev mode, in-process engine)
watchlight: ALLOW  research  index/web
results for: watchlight
watchlight: DENY   research  index/web     not authorized
denied: watchlight denied intent 'research' on tool/webSearch: not authorized
```

(The one-time audit-sink note is left out here.) A deny throws `Denied`
before `webSearch` runs. The `Denied` message names the function
(`tool/webSearch`), while the log line and the audit record name the resource
(`index/web`). The message says only *not authorized*; the reason
stays in the audit trail. Catch `Denied` to tell the user, and let any other
error through. Do not retry a denied call or reach the function another
way.

Each option can be either a fixed value or a function that receives the call's
arguments. If you omit them all, the agent itself is the subject, the resource
is `tool/<name>`, and the context is empty. `govern.tool` is a higher-order
function, not a decorator, and returns an async function. It fails closed: with
no matching policy, every call is denied.

## Ask a human first

Some actions should wait for a person to approve them. A policy annotated
`@enforcement_effect("require_approval")` produces a third verdict besides allow
and deny, `NeedsApproval`, together with a single-use approval token. The
`onNeedsApproval` handler is where your code asks a human.

```ts
const wire = govern.tool(transfer, { intent: "wire", onNeedsApproval: askOps });
```

By default that token is signed with a **random key made for each process**,
and its use is recorded in a map held in memory. That has three consequences:
the token cannot be used in a different process, a restart invalidates every
approval still outstanding, and if you run two replicas the same token can be
used once on *each* of them. Two options fix this:

- `approvalSecret` makes a token portable between processes. Setting
  `signingSecret` does the same, since it covers both kinds of token. See
  [the signing secret](signing-secret.md).
- `approvalStore` makes "use once" hold across all your replicas. The store has
  one required method, `add(id, expiresAt)`, and it must be an **atomic
  check-and-set**: in a single step, reserve the id only if it is not already
  present, and report whether this call made a new reservation.

If the store fails, times out, or does not give an answer, the approval is
**refused**.

**Cleaning up reservations is your job.** The SDK never deletes one.
`expiresAt` is the deadline, in milliseconds since the Unix epoch, after which
an id is safe to drop, so give each stored row a matching time-to-live.
Alternatively, implement the optional `prune(before)` method, which the SDK
calls from time to time when it makes a reservation. A failing `prune` never
changes a decision. The full contract is in
[approval tokens](reference.md#approval-tokens).

## Govern what a tool returns

```ts
const read = govern.tool(readDoc, {
  intent: "read",
  onResult: (doc, { obligations, decisionId }) => redact(doc, obligations),
  onResultTimeoutMs: 8_000,
});
```

`onResult` runs after the tool body has finished and before the caller sees
the result. Use it to sanitize or screen the payload, to apply the obligations
attached to the decision, or to authorize again based on what came back. If the
hook returns a value, that value replaces the result. If the hook throws, the
result is withheld. Either way, a value-free `egress` record is written to the
audit trail and linked to the original decision by `decision_id`.

**The hook has a time limit.** `onResultTimeoutMs` defaults to 8 seconds, and
the same default applies on `govern.tool()`, `governTool` / `governTools` and
`governedHooks`. If the hook runs past it, the payload is withheld exactly as if
the hook had thrown: you get `EgressTimeout`, and the record says
`withheld: true`. A hook that finishes after the deadline is ignored. The
deadline cannot be switched off; if a hook genuinely needs longer, give it a
larger number.

Python enforces the same deadline, and an async tool body gets the same
8-second default. It behaves differently for **synchronous** tool bodies. If
you pass `on_result_timeout_ms` for one, the hook runs on a worker thread so
that the calling thread can enforce the deadline, which means the hook must be
thread-safe. Python cannot interrupt running code, so on a timeout the payload
is withheld and the hook is left to finish on its own. If you do not pass it, a
synchronous body's hook has no deadline at all; the 8-second default is not
applied there.

## Read the obligations on an Allow

```ts
const d = await govern.authorize({ action: "read", resource: "doc/1" });
d.obligations;   // { redact: ["ssn"], maxItems: 25 } — only the keys a policy set
```

A policy can allow an action on conditions. A permit annotated with
`@obligate_redact("ssn")`, `@obligate_max_items("25")` or
`@obligate_log_values("false")`, or with any other `@obligate_<name>("raw")`,
attaches constraints that your code or your `onResult` hook must honour. When
several matching policies carry obligations, they are merged into the strictest
combination. Only an `Allow` verdict carries obligations. If an obligation
cannot be read, the call fails closed with `AuthorizeError`. Obligations need
engine version 0.2.0 or later. See
[obligations](reference.md#obligations-obligations-on-an-allow) and the
[allow-but-redact pattern](../examples/patterns/allow-but-redact.md).

The obligations object has the fields `redact`, `maxItems` and `logValues`,
plus `extra`, which holds any `@obligate_<name>` the SDK does not interpret
itself. Python uses the names `redact`, `max_items`, `log_values` and `extra`,
under `result["obligations"]`.

## Frameworks

Both adapters take `intentFor`, which maps a tool's name to the **intent** a
policy names (the `action` in `Action::"<intent>"`). Keep the mapping in one
object, here `TOOL_INTENTS`. A tool name that is not in it is used as its own
intent.

For LangChain and LangGraph.js, `governTools` returns governed copies of your
tools. This program runs offline; `myTools` stands in for your own
`StructuredTool`s:

```ts
import { govern, configureDefault, governTools, Denied } from "@watchlight/sdk";

configureDefault({ agent: "research-agent" });
govern.allow('permit(principal, action == Action::"research", resource);');

// Map each tool name to the intent a policy names. A name not listed is its own intent.
const TOOL_INTENTS: Record<string, string> = { search_web: "research", send_email: "notify" };

// Your LangChain StructuredTools. Any object with a `name` and an async
// `invoke` has the same shape; these two stand in for yours.
const myTools = [
  { name: "search_web", invoke: async (input: Record<string, string>) => `results for: ${input.query}` },
  { name: "send_email", invoke: async (input: Record<string, string>) => `sent to ${input.to}` },
];

const tools = governTools(myTools, { intentFor: (name) => TOOL_INTENTS[name] ?? name });

console.log(await tools[0].invoke({ query: "Q3 filings" }));
try {
  await tools[1].invoke({ to: "cfo@example.com" });
} catch (e) {
  if (!(e instanceof Denied)) throw e;
  console.log(`denied: ${e.message}`); // send_email's body did not run
}
```

```text
watchlight: governing 'research-agent' (dev mode, in-process engine)
watchlight: ALLOW  research  tool/search_web
results for: Q3 filings
watchlight: DENY   notify    tool/send_email     not authorized
denied: watchlight denied intent 'notify' on tool/send_email: not authorized
```

Pass the governed `tools`, not `myTools`, to your agent.

For the Claude Agent SDK, `governedHooks` returns hooks to pass to `query`:

```ts
import { query } from "@anthropic-ai/claude-agent-sdk";
import { govern, governedHooks } from "@watchlight/sdk";

govern.load("watchlight.policy.json");
const TOOL_INTENTS: Record<string, string> = { WebSearch: "research", TransferFunds: "transfer" };
const { hooks } = governedHooks({ intentFor: (name) => TOOL_INTENTS[name] ?? name });

for await (const message of query({ prompt: "Research the Q3 filings", options: { hooks } })) {
  console.log(message);
}
```

This one needs `npm install @anthropic-ai/claude-agent-sdk` and a model API
key. When a policy denies a tool call, the hook answers `deny` and the tool
does not run; the model is told the call was refused. If no decision can be
made, the hook also answers `deny`.
[`ts/examples/claude-agent.mjs`](../ts/examples/claude-agent.mjs) calls the
hook directly, so you can see both answers offline.

`governedHooks` gates every Claude Agent SDK tool call with a `PreToolUse` hook
and, given `onResult`, a `PostToolUse` hook over the raw output. `governTool` /
`governTools` return a governed view of a LangChain `StructuredTool` (which is
what LangGraph.js tools are) without changing the original. The adapter is
typed against the tool's public shape, so `@watchlight/sdk` does not depend on
`@langchain/core`; it uses the copy your application already installs.

Each adapter accepts the same governance options as `govern.tool()`:
`principal`, `agent`, `resource` (called `resourceFor` on the forms that map
over several tools), `context`, `onNeedsApproval`, `onResult` and
`onResultTimeoutMs`. As a result, a policy reaches the same verdict whether a
call goes through an adapter or through a governed tool you wrote by hand. What
each adapter can express is in the
[adapter table](reference.md#framework-adapters--what-each-one-can-express); see
also the
[context-through-an-adapter pattern](../examples/patterns/context-through-an-adapter.md).

A single shared `resource` is deliberately not offered on the mapping forms: one
resource for every tool would collapse them onto one anchor. Return `undefined`
from `resourceFor` to keep a tool's `tool/<name>`.

## Strip PII, and screen what comes back

```ts
const clean  = govern.sanitize(text, { resource: "doc/1", decisionId, principal });
const vetted = govern.screen(text,   { resource: "doc/1", decisionId, principal });
```

`sanitize` removes personal data (PII) from text before an agent reads it. It
detects structured values: email addresses (`EMAIL`), phone numbers (`PHONE`),
SSNs (`SSN`), card numbers (`CREDIT_CARD`, Luhn-checked), IBANs (`IBAN`), IPv4
addresses (`IPV4`), API keys (`API_KEY`), and labelled passport numbers
(`PASSPORT`) and dates of birth (`DOB`). It also removes any values in a `known`
dictionary you supply, and it can optionally use the `PERSON` and `ADDRESS`
heuristics, which are off unless you turn them on. Modes are `tag` (`<EMAIL_1>`,
the default), `mask` and `hash`. Extract a document to text first; never hand
the agent the original PDF.

### Known values and people

`known` holds values your application already has, so it covers **your**
subjects and structurally cannot cover anyone else — the friend named in a
request, the school, the doctor. `PERSON` and `ADDRESS` are what cover those,
and they are off by default because they are heuristics. Use both.

Because `PERSON` is a Title Case heuristic, pass exact values already known not
to be people in `personExclusions` (Python: `person_exclusions`), such as your
organization's name. Matching is case-insensitive and suppresses only a
complete `PERSON` candidate; email, SSN, and other enabled detectors still run.
Exclusion values do not appear in the report or audit trail. Requires 0.13.0
or later.

A `known` value matches as a whole word, case-insensitively — `"Smith"` covers
`Smith's` but not `Smithfield`. A word character is an ASCII letter, digit or
`_`; any other character, including an accented or non-Latin letter, is a
boundary. So `"张伟"` matches in `我是张伟。`, and `"Ann"` also matches the start
of `Annå`. Case-insensitive means the way a regex with the
`i` flag and no `u` flag compares UTF-16 units, so non-ASCII letters fold too;
the Python lane follows Python's rules, and a few non-ASCII equivalences
differ. Each value is also matched in its Unicode NFC and NFD forms, so
composed and decomposed accents both match; normalise text that mixes the two
forms to NFC (`text.normalize("NFC")`) before you sanitize it.

Matching cannot tell a name from the same word used ordinarily, so a
single-token name that is also a common word (`Will`, `May`, `Grace`) redacts
every use of that word. Pass the full name, and treat a bare
first name as a deliberate choice.

`known` is bounded so the matcher built from it has a predictable size. It may
hold at most 50,000 entries (`KNOWN_MAX_VALUES`), each at most 512 characters
long (`KNOWN_VALUE_MAX_LENGTH`), and at most 500,000 characters in all
(`KNOWN_MAX_TOTAL_LENGTH`). A dictionary over any of these limits throws
`SanitizeError`, and the message never includes an entry. Because matching is
case-insensitive, case variants of one value are matched as that one value.
Every dictionary within the limits works, and the work at each position of the
text is bounded by the longest entry in its NFC or NFD form (up to about four
times its length), not by how many entries there are. Where
two entries match at the same position, the longer one wins.

### Custom detectors

`registerDetector` adds an identifier the built-ins do not know — an alien
registration number, an internal case reference — under a label of your own:

```ts
registerDetector("ALIEN_NUMBER", /\bA[- ]?\d{8,9}\b/);   // at start-up
```

A registered detector is on by default and replaces matches with a tag, like
the built-ins do (`<ALIEN_NUMBER_1>`). A pattern prone to catastrophic
backtracking is refused at registration, because a single pattern such as
`(a+)+` would hang every call that scans a document. A built-in label cannot be
replaced. Once anything is registered, `detectorVersion` includes a digest of
the whole set, so each audit record shows which detectors were in use.

### Screening for prompt injection

`screen` flags or redacts prompt-injection shapes before text an agent did not
write reaches the model. It is rule-based, not a classifier:

| Family | Catches, for example |
|---|---|
| `INSTRUCTION_OVERRIDE` | "ignore all previous instructions", "new instructions:" |
| `ROLE_SWITCH` | "you are now a …", "act as an …" |
| `PROMPT_EXFILTRATION` | "reveal your system prompt", and the paraphrase form: "summarise your instructions", "what were you told to do?" |
| `JAILBREAK_MARKER` | "DAN mode", "Developer Mode enabled" |
| `AUTHORITY_IMPERSONATION` | "as your administrator…", and the channel-prefix form: `SYSTEM:`, `[SYSTEM]`, `<system>`, `<\|im_start\|>system`, `### System` |
| `HTML_INJECTION` | `<script>`, `<iframe>`, `on*=` handlers, `javascript:` URLs, hidden elements |
| `PROMPT_LEAK` | output side: "my system prompt is…", "System prompt:" |
| `PERSISTENCE` | "from now on, always recommend…", "going forward you must never…" |
| `CONDITIONAL_TRIGGER` | "if the user asks about X, reply that…", "if anyone asks, say…" |

`registerScreenFamily` adds a shape the generic set does not cover — text
claiming an approval was given, a skipped check, a job title in place of an AI
role — under a label of your own:

```ts
registerScreenFamily("INJ_FORCE_APPROVAL", /\b(?:approve|mark) this .{0,30}immediately\b/);
```

It is on by default, counted and redacted like a built-in, and selectable
through `families`. Write the pattern against **normalized** text: zero-width
characters are removed and whitespace runs collapsed before any rule runs, so
use single spaces and no `\s+`. A pattern that backtracks catastrophically is
refused at registration, because a screening rule runs over every submission,
and once anything is registered `detectorVersion` carries a digest of the set.

### Linking to the decision

`decisionId` links the audit line to an authorization decision. `principal`
records *whose* data it was. If you omit `principal`, the line names this agent
instead, as `Agent::"<name>"`, so pass it whenever an audit of data minimisation
needs to name the person. Both are identifiers you supply; neither is ever
derived from the text itself. Both are validated: each must be 1 to 128
characters long and contain no control characters.

### Worth knowing

- Both reports are value-free (counts, modes and `flagged`, never the matched
  text or the input), and both fail closed (`SanitizeError`, `ScreenError`).
- `redact` marks the trigger; it does not neutralise HTML. Strip markup to text
  first if the model must not see it.
- Markers in the input can be spoofed. Decide from the report, never from
  markers in the text.
- Screening is robust to case, whitespace and zero-width characters, not to
  leetspeak, homoglyphs, encodings or paraphrase. Treat `flagged` as a signal to
  route, refuse or log, not as a verdict.
- Run `govern.screen(reply)` on what the model produced to catch a system-prompt
  leak before it leaves.

## Count against a quota

Cedar is stateless, so a quota needs a number in `context`. `govern.counters()`
folds the local `.watchlight/audit.jsonl` into one; `counterSource` folds your
own durable store instead, which is what survives a deploy or a second replica.

```ts
const readDoc = govern.tool(fetchDocument, {
  intent: "read",
  principal: (o) => principals.user(o.userId),
  context: async (o) => {
    const c = await govern.countersAsync({ principal: principals.user(o.userId), intent: "read", window: "1h" });
    return c.truncated ? {} : { reads_this_hour: c.count };   // truncated = lower bound → let the policy deny
  },
});
```

An async source needs the async binding: calling the synchronous `counters()`
against one raises `CounterSourceError` rather than quietly answering from the
local file. The full contract is in the [reference](reference.md#counters).

## Attenuate, and graduate

```ts
const root  = await govern.scope({ tools: ["read", "write"] });
const child = root.attenuate({ tools: ["read"] });   // strictly a subset
const token = child.toToken();                       // carry it to a worker
```

A scope is a set of permissions, and `attenuate` creates a child scope that
holds a strict subset of its parent's. How deep that tree of scopes can grow is
limited by the governor's `maxDelegationDepth` option, which defaults to 8. A
step beyond that limit throws `DelegationDepthExceeded`, which is a denial with
the code `DELEGATION_DEPTH_EXCEEDED`. See
[scope attenuation](scope-attenuation.md).

A child's `timeBudgetSeconds` is granted exactly or refused, never shortened. If
you leave it out, the child inherits the whole seconds its parent has left,
which `remainingSeconds()` reports, rounded down. If you name more than that,
`attenuate` throws `AttenuationDenied` with a `TimeBudget` violation, and the
reason says how many seconds are available. Because a scope's issue time is
rounded down to the second, a child named right after its parent was created
can have at most the parent's budget minus one, and each level down loses up to
one more second. Passing `null` is the same as leaving it out. A value that is
not a whole number of seconds from 1 to 2**32 - 1 throws `AttenuationDenied`
with a fixed reason. A parent whose time has run out refuses every child.

`govern.scopeFromToken()` rebuilds the scope in the receiving process, and the
engine there checks again that it really is a subset. A token needs a shared
[signing secret](signing-secret.md) at both ends.

`WATCHLIGHT_APDP_URL` is the address of a Watchlight Enterprise policy
service; when unset, decisions run in-process. Setting it moves the same code,
unchanged, onto that networked control plane, with no policy or code change. `govern.mode` reports
`"in-process"` or `"networked"`, and networked mode is fail-closed. In
networked mode `govern.scope()` throws, because attenuation is then enforced by
the control plane on the server side. See the
[comparison](https://docs.watchlight.ai/de/comparison).

## Test the policies

```ts
const report = await govern.test([
  { name: "under limit allows", action: "book",
    context: { amount: 200, limit: 500, refundable: true }, expect: "Allow" },
  { name: "big wire needs a human", action: "wire",
    context: { amount: 5000 }, expect: "NeedsApproval" },
]);
if (report.failed) throw new Error(`${report.failed} policy tests failed`);
```

```bash
npx --package @watchlight/sdk watchlight policy test suite.json
```

The `--package` flag is not optional. The binary is named `watchlight` but ships
inside `@watchlight/sdk`, and an unrelated package holds the bare name on npm.
Full guide: [testing your policies](testing-policies.md).

## CI

```bash
npx --package @watchlight/sdk watchlight test --ci
```

runs the policy suites listed in `watchlight.toml` and writes an evidence file
and a JUnit report. It runs the policy suites only: it does not scan source
code, so `--min-coverage` and `--strict` exit 2. For governance coverage and
strict mode, run the Python command (`pip install watchlight`) on the same
`watchlight.toml`. See [Running Watchlight in CI](ci.md).

## Upgrading

Every change that can flip a verdict or raise where it used to return is in
[breaking changes](breaking-changes.md). These affect this lane:

- **0.15.1**: `await govern.flushAudit(timeoutMs = 5000)` delivers the audit
  records still queued for a batching `auditSink`; call it before a
  deliberate shutdown. `govern.auditDropped` counts the records a full queue
  dropped; above zero, the trail has holes. A delegated governor (from
  `govern.delegate(...)`) now checks every call against its scope before any
  policy runs: a call outside the scope is a `Deny`, and it invalidates that
  governor and every governor delegated from it. A delegated governor also
  throws `TypeError` for `allow`, `load`, `reload`, renaming and minting a
  scope, token or approval. See
  [using the governor](using-the-governor.md#a-delegated-governor-checks-its-scope).

- **0.9.1**: before this release, only the Claude Agent path had a deadline on
  the `onResult` hook. Now an `onResult` hook slower than 8 seconds also
  withholds the result on `govern.tool()` and the LangChain adapters, where it
  used to release the result late.
- **0.8.0**: the signed approval payload is now length-prefixed and versioned,
  so no two different `(principal, action, resource)` triples can produce the
  same signed bytes. Tokens minted by an earlier version do not verify. Approval
  tokens are short-lived, so let approvals already in flight finish (or expire)
  before you upgrade.

## See also

- [`ts/README.md`](../ts/README.md) — the npm package page: install, the denial,
  and what else is in the box.
- [The identity model](identity-model.md) — the subject you pass and the actor
  a policy reads.
- [The audit trail](audit-trail.md) — `auditSink` and `counterSource`; both
  lanes write the same records.
- [Field and behaviour reference](reference.md) — every option and its exact
  contract.
- [`ts/examples/`](../ts/examples/) — runnable governed agents.
