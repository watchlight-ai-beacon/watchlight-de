# The audit trail

Every decision is appended to `.watchlight/audit.jsonl` as one JSON line — the
verdict, who it was for, what was asked. It never records the argument values.
That holds for a decision made through a framework plugin
(`watchlight.<framework>.governed_plugin`) as well as for one made through the
governor: both write the same record, through the same code.

## What a record looks like

Run the [complete example](using-the-governor.md#a-complete-example) on the
governor page. It makes one allowed call and one denied call, and
`.watchlight/audit.jsonl` then holds these two lines, exactly as the Python
governor wrote them. The Node governor writes the same fields, with no spaces
and a time in milliseconds:

```text
{"ts": "2026-12-08T02:43:52.324803+00:00", "agent": "statements-api", "principal": "User::\"db:4412\"", "intent": "read_statement", "event": "decision", "resource": "account/acct-100", "decision": "Allow", "decision_id": "3397598d-72cf-47e9-8c9e-428c20693cd9"}
{"ts": "2026-12-08T02:43:52.325310+00:00", "agent": "statements-api", "principal": "User::\"db:9001\"", "intent": "read_statement", "event": "decision", "resource": "account/acct-100", "decision": "Deny", "decision_id": "da00d4c7-337c-463f-9f26-54940abb7399"}
```

A call that a delegated governor refuses because it is outside the scope also
names the delegation chain, why it was refused, and which part of the scope it
broke. This line comes from the
[delegated governor example](using-the-governor.md#a-delegated-governor-checks-its-scope):

```text
{"ts": "2026-12-08T02:43:52.400147+00:00", "agent": "seat-picker", "actor_chain": ["travel-agent", "seat-picker"], "principal": "Agent::\"seat-picker\"", "intent": "book", "event": "decision", "resource": "resource", "decision": "Deny", "decision_id": "c750f917-00f6-4f0b-8251-e241716160cb", "reason_code": "scope_violation", "violations": ["AllowedTools"]}
```

| Field | What it holds |
|---|---|
| `ts` | When the decision was made, as an ISO-8601 UTC time. |
| `agent` | The name of the governor that made the decision. |
| `principal` | Who the call was for. Without one, it is `Agent::"<agent>"`. |
| `intent` | The action that was asked for. |
| `event` | The kind of record: `"decision"` here. |
| `resource` | What the call touches. |
| `decision` | `Allow`, `Deny` or `NeedsApproval`. |
| `decision_id` | A unique id for the decision. Use it to join this record to your own logs. A decision made by a framework plugin has none. |
| `actor_chain` | Only on a call through a delegated governor: the chain of agent names, root first. |
| `reason_code`, `violations` | Only on a call a delegated governor refused against its scope: the reason (`scope_violation`, `intent_required`, `time_budget_exceeded`, `delegation_invalidated` or `scope_missing`) and the parts of the scope it broke. A delegated governor's refusal to create new authority has the `reason_code` `authority_refused`. A Python framework plugin's call that did not return the engine's `Allow` adds a `Deny` after it: `reason_code` `governance_halted` when the handle refused it because its run halted (governance could not be reached), `cancelled` when the call was cancelled first. That `Deny` is a marker, not a policy decision: `count_audit_records` and `countAuditRecords` never count it, in any outcome, and the `Allow` before it still counts as allowed. |
| `approved` | Only when an approval token turned a `NeedsApproval` into an `Allow`. Always `true`. |
| `execution_id` | Only on a decision a Python framework plugin made inside a run: the run's id. |
| `refused_term`, `refused_principal` | Only on a `Deny` a Python framework plugin recorded for a call whose action, resource, execution id or principal broke a name rule. Always `true`; the field holds a value-free marker instead of the name. |

This table covers the fields of a decision record. The
[audit forensics reference](../examples/showcase/audit-forensics/README.md)
lists every field of every record kind.

No decision record holds the call's argument values or the reason text of a
deny. A refused attenuation record carries the refusal's reason in `reason`,
which can name the refused tools (see
[scope attenuation](scope-attenuation.md#what-happens-when-a-sub-agent-asks-for-more-than-its-parent-has)).
There is nothing secret in the samples above: they are the whole lines.

## Watch decisions land

```bash
watchlight dev            # → http://127.0.0.1:7000
```

That command tails the audit file and streams every ALLOW and DENY as it
happens. Run your agent in another terminal. It shows this machine only.

## Send records to your own store

Here `my_store` stands for your own store's client.

```python
govern = Watchlight(agent="my-agent", audit_sink=lambda record: my_store.insert(record))
```

Every record is also handed to your function, with the same fields the file
line carries. That covers every kind of record: decisions, sanitizations,
screenings, egress dispositions and attenuations. The file stays on as well.
A sink can never block or change a decision: an error it raises never reaches
your code, and the failure is reported once. (A sink still runs inside the
decision, so it adds its own time to each call; the next section shows how to
move it off that path.)

Each record says what kind it is in its `event` field. A decision record has
`"event": "decision"`, and every other record carries the name of its kind. A
decision written by an earlier release has no `event` field at all, so treat a
missing `event` as a decision. For typed code, TypeScript exports the union type
`AuditRecord`, and Python exports `TypedDict`s with the same names. A sink that
only forwards records can stay untyped.

Set `audit_file=False` and the sink becomes the sole destination: no
`.watchlight` directory, no file. Then `watchlight dev` has nothing to tail, and
`govern.counters(...)` raises rather than counting zero.

### Keep the sink off the request path

The sink is called inside the decision, before your tool body returns. Anything
durable — a database, an object store, a log service — is too slow to sit there.
Configure batching, and a background worker hands your sink a **list** of
records instead.

Save this as `batch.py` and run `python batch.py`:

```python
# batch.py: hand audit records to your store in batches, off the request path.
import json

from watchlight import Watchlight


stored = []  # stands in for your store


def insert_many(records):
    # Your store's bulk insert. It receives a list of records, never one record.
    stored.extend(records)


govern = Watchlight(
    agent="statements-api",
    audit_sink=insert_many,
    audit_sink_batch=100,      # hand over at most 100 records at a time
    audit_sink_interval=2.0,   # and at least every 2 seconds
)
govern.allow('permit(principal == User::"db:4412", action == Action::"read_statement", resource);')

govern.authorize(action="read_statement", principal='User::"db:4412"', resource="account/acct-100")
govern.authorize(action="read_statement", principal='User::"db:9001"', resource="account/acct-100")

govern.flush_audit(timeout=5.0)  # wait for the queued records before you exit
print(f"stored {len(stored)} records")
for record in stored:
    print(json.dumps(record))
print("dropped:", govern.audit_dropped)
```

Or save this as `batch.mjs` and run `node batch.mjs`:

```ts
// batch.mjs: hand audit records to your store in batches, off the request path.
import { Watchlight } from "@watchlight/sdk";

const stored = []; // stands in for your store

function insertMany(records) {
  // Your store's bulk insert. It receives an array of records, never one record.
  stored.push(...records);
}

const govern = new Watchlight({
  agent: "statements-api",
  auditSink: insertMany,
  auditSinkBatch: 100,       // hand over at most 100 records at a time
  auditSinkInterval: 2000,   // and at least every 2000 milliseconds
});
govern.allow('permit(principal == User::"db:4412", action == Action::"read_statement", resource);');

await govern.authorize({ action: "read_statement", principal: 'User::"db:4412"', resource: "account/acct-100" });
await govern.authorize({ action: "read_statement", principal: 'User::"db:9001"', resource: "account/acct-100" });

await govern.flushAudit();   // required before you exit: see below
console.log(`stored ${stored.length} records`);
for (const record of stored) console.log(JSON.stringify(record));
console.log("dropped:", govern.auditDropped);
```

The Python program prints this. The Node one prints the same records with
their fields written without spaces and a time in milliseconds:

```text
watchlight: governing 'statements-api' (dev mode, in-process engine)
watchlight: ALLOW  read_statement account/acct-100
watchlight: DENY   read_statement account/acct-100     not authorized
stored 2 records
{"ts": "2026-12-08T02:40:32.421378+00:00", "agent": "statements-api", "principal": "User::\"db:4412\"", "intent": "read_statement", "event": "decision", "resource": "account/acct-100", "decision": "Allow", "decision_id": "8d6fd9d7-5bdc-40c9-bdf3-f753767bb021"}
{"ts": "2026-12-08T02:40:32.422113+00:00", "agent": "statements-api", "principal": "User::\"db:9001\"", "intent": "read_statement", "event": "decision", "resource": "account/acct-100", "decision": "Deny", "decision_id": "70c36011-e465-4cb4-94ce-0e7537d033e8"}
dropped: 0
```

How batching works:

- **Your sink receives a list.** Setting `audit_sink_batch` or
  `audit_sink_interval` (`auditSinkBatch`, `auditSinkInterval`) turns batching
  on and changes what your sink receives, so a sink written for one record has
  to be adapted. TypeScript names the type `BatchAuditSink`.
- **When a batch is handed over.** Python hands the sink whatever is queued
  as soon as its worker is free, so under light load a batch can hold one
  record. TypeScript waits up to `auditSinkInterval`, and hands a batch over
  at once when it reaches `auditSinkBatch`.
- **The decision does not wait for the sink.** 50 decisions against a 50ms
  sink cost 3ms rather than 2.5 seconds. One TypeScript exception: when a
  batch fills, a synchronous sink runs inline, inside the decision that
  filled it.
- **The local file is written first.** Batching changes only when your sink is
  called. Each record still goes to `.watchlight/audit.jsonl` at once, unless
  you turned the file off.
- **Flush before you exit.** In Python, queued records are delivered when the
  process exits normally. To wait for them yourself, call
  `govern.flush_audit(timeout=5.0)`; no new delivery starts after the timeout.
  In TypeScript, queued records are not delivered at exit, so call
  `await govern.flushAudit()` before the process ends. It delivers them and
  waits up to 5000 milliseconds, or the number you pass, for an asynchronous
  sink to settle.
- **A sink that raises is reported once per kind of error.** Only the error's
  class name is printed. The worker keeps running, so the trail does not stop
  for the rest of the process.

### Check for dropped records: `audit_dropped`

The batching queue holds at most 10,000 records. A destination that stops
responding must not turn into unbounded memory growth in the application it is
auditing. So when the queue is full, the oldest record is dropped to make room
for the newest, and the governor prints one warning the first time. The
Python governor prints this; the TypeScript one names `auditSinkBatch`:

```text
watchlight: the audit sink queue is full — records are being dropped, oldest first, because the sink is slower than the rate records are produced. Raise audit_sink_batch, or make the sink faster. Further drops are not reported; AuditTrail.dropped counts them.
```

`govern.audit_dropped` (TypeScript: `govern.auditDropped`) counts every record
dropped this way since the governor was built:

- **`0`** means your sink was handed every record.
- **Above zero** means records are missing from your sink's store, and there
  is no way to tell which ones. The local `.watchlight/audit.jsonl`, when it is
  on, still has them, because it is written before the queue.

Check it:

- after `flush_audit()` at shutdown, and log the value with the shutdown;
- in a health check or a metrics export, so an alert fires when it rises;
- after a load test, to learn whether your sink keeps up.

If it rises, make the sink faster or raise `audit_sink_batch`, so each call to
the sink carries more records.

Reference sinks — Postgres, OTLP, a webhook — are in
[`examples/patterns/audit-sink.md`](../examples/patterns/audit-sink.md). The
field table for each record kind is in
[`examples/showcase/audit-forensics`](../examples/showcase/audit-forensics/README.md).

## Configure the default governor

Here `my_store` stands for your own store's client.

```python
from watchlight import govern, configure_default

configure_default(agent="billing-agent", audit_sink=my_store.insert)
```

Do this before the first governed call. After that call, passing the same
options again does nothing, and passing a different value for any option raises
an error that names the option. `can_configure_default()` tells you whether
configuring is still possible, without changing anything.

Three environment variables do the same job where the code is not yours to
change — a test run, a container, a CI job:

| Variable | Effect |
|---|---|
| `WATCHLIGHT_AUDIT_DIR` | directory `audit.jsonl` is written into (default `.watchlight`) |
| `WATCHLIGHT_AUDIT_FILE` | `0` / `false` / `no` / `off` writes no local file at all — which also turns quota counting off, unless a `counter_source` is configured |
| `WATCHLIGHT_AGENT` | the agent name, when the `agent` option does not give one |

All three apply to the default governor and to one you construct, for any option
you did not pass yourself.

```bash
WATCHLIGHT_AUDIT_FILE=0 pytest    # this run adds nothing to the app's audit.jsonl
```

Precedence is option, then environment, then default. `watchlight dev` reads
`WATCHLIGHT_AUDIT_DIR` too.

## Count past decisions for a quota

In this fragment, `govern` is your governor.

```python
c = govern.counters(principal='User::"u1"', intent="read", window="1h")
govern.authorize(action="read", principal='User::"u1"', context={"reads_this_hour": c["count"]})
```

`counters` counts the matching decisions in the trail, using each record's
timestamp to decide whether it falls inside the window, and returns a number a
policy can compare against. It reads the local file as a stream and scans at
most 64 MiB of it.

That file belongs to one container and does not survive a deploy. The
`counter_source` option (`counterSource` in TypeScript) answers the same query
from the durable store your sink writes to, so the quota covers every replica:

In this fragment, `my_store` stands for your own store's client.

```python
govern = Watchlight(
    agent="my-agent",
    audit_sink=lambda record: my_store.insert(record),
    counter_source=lambda query: my_store.count_decisions(query),
)
```

Your source is handed the resolved query and must return a non-negative integer:

```python
{
    "principal": 'User::"u1"',
    "outcome":   "allowed",                       # or "denied" / "all"
    "window":    {"start": "2026-09-06T23:37:11.525Z",
                  "end":   "2026-09-07T00:37:11.525Z",
                  "seconds": 3600},
    "intent":    "read",                          # omitted entirely when not filtered on
}
```

`intent` and `resource` are **absent** rather than `None` when you did not filter
on them, so read them with `query.get("intent")`. The Python and TypeScript SDKs
pass the same keys and the same JSON, so one counting service can serve a Python
caller and a Node caller without handling two different shapes.

**It must count decision rows only.** The trail also carries `sanitization`,
`screening`, `egress` and `attenuation` records, so a query filtered on principal
and window alone over-counts and the quota denies early. When a counter source
is configured, counting never falls back to the local file.

Reading a durable store is a network call, so use `counters_async(...)` in
Python or `countersAsync(...)` in TypeScript, and call it from an async context
binding (an `async` function passed as `context`):

In this fragment, `govern` is your governor and `user` returns the principal for a call.

```python
async def quota(o):
    c = await govern.counters_async(principal=user(o), intent="read", window="1h")
    return {} if c["truncated"] else {"reads_this_hour": c["count"]}

@govern.tool("read", principal=user, context=quota)
async def fetch_document(o): ...
```

The full counting rules are in
[`examples/patterns/quotas.md`](../examples/patterns/quotas.md).

## Decisions made by a framework plugin

A framework plugin built with `governed_plugin()` writes one decision record for
every decision it makes. The record has the same fields as one written by
`authorize()`, plus `execution_id`, the execution id the decision was made
under. That is normally the run's id; if you pass your own `execution_id` to
`authorize_action`, the record carries yours. A sub-agent's decision names the
sub-agent as `agent` and carries the delegation chain in `actor_chain`. The
plugin's run handle refuses some calls itself: every call after the run is
quarantined, severed, terminated or revoked, a call whose intent is not a
typed intent (an objective and a category), and a call cancelled before the
engine answered. Every authorize call on the handle that ends without a record
from the engine is recorded by the handle, once. A refused spawn, or a refusal
a framework makes before it reaches a handle, is not an authorize call and
writes no decision record. The one exception is a handle read from
`watchlight_core.current_subagent_handle()`, which is the SDK's own handle; see
[integrations](integrations.md#what-the-plugin-records). A `preflight_step` is
advisory and writes no record; the gate is `authorize_action`. Every field is
recorded exactly as given, as on the direct path, so `counters()` matches it
exactly. The plugin applies the direct path's name limits at the decision: a
principal, action, resource or `execution_id` that breaks one is refused before
the engine sees it. Through the run handle, that refusal is a `Deny` and is
recorded with a value-free marker in place of the term. When the principal is
intact, the record is marked `"refused_term": true` and counts as a denied
decision of that principal, inside its window. When the principal itself was
refused, the record is marked `"refused_principal": true` and counts as a
denied decision of every principal, but only inside its window and never as
allowed. An agent name the engine refuses (empty, longer than 256 bytes, with
a control character or surrounding whitespace) opens no run, so nothing is
recorded for it. See [integrations](integrations.md#what-the-plugin-records).

A sub-agent's call outside the scope its spawn granted is denied and recorded
as a `Deny` like any other decision. When that denial invalidates the
sub-agent's handle, the SDK also writes a value-free `scope_violation_observed`
line, which is not a decision and is never counted. See
[integrations](integrations.md#a-sub-agent-is-confined-to-the-scope-its-spawn-granted).

The plugin also writes `execution_started` and `execution_completed` lines when
a run begins and ends. Those lines name their kind in `event_type`, and they
have neither an `event` nor a `decision` field.

`governed_plugin()` takes `audit_sink`, `audit_sink_batch` and
`audit_sink_interval`, and they mean exactly what they mean on `Watchlight`.
The sink receives the decision records. The lifecycle lines and the sub-agent
`attenuation` lines are written to the file only.

Writing a record works the same way on both paths. The file is written first,
then the sink is called. Neither can raise into your code or change a decision:
if the file cannot be written, the decision still stands, and a sink failure is
reported once. A synchronous sink without batching does run inside the decision
and adds its own time to it, on both paths. On the plugin path the decision is
made on your event loop, so a slow synchronous sink also holds up every other
task on that loop. Use batching or an `async` sink there. The decision itself
fails closed on both paths. A request the engine cannot evaluate is recorded as
a `Deny` and then raised.

The TypeScript adapters, `governTool()` and `governedHooks()`, decide through
the governor's own `authorize`, so they have always written one decision
record per decision. They write no run lifecycle lines.

## Show a scope without recording it

`scope()` and `attenuate()` grant authority, and every grant is recorded. To show
what an agent or a sub-agent would hold — on an admin page, say — preview it
instead. A preview runs the same engine check and records nothing:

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
say why. `scope.preview_attenuate(...)` in Python, or `scope.previewAttenuate(...)`
in TypeScript, previews a child of a live scope the same way.

## Worth knowing

- The audit file is shared. Every governor pointed at the same directory appends
  to the same `audit.jsonl`, so records interleave and are told apart by their
  fields.
- With neither a file nor a sink, the SDK says so once rather than discarding
  records silently.
- An async context binding needs an `async def` body. A synchronous tool cannot
  await one and raises `TypeError`.
- `authorize` takes a context you have already resolved. Handing it an
  unresolved awaitable raises `UnresolvedContextError` and records no decision.
- A file shared with a framework plugin also holds its run lifecycle lines,
  which have no `event` field. A query that reads a missing `event` as a
  decision must also require a `decision` field, for example in jq:
  `select(has("decision") and ((.event // "decision") == "decision"))`.
  `counters()` and `watchlight dev` already do this.
- A line in the file that `counters()` cannot read is never echoed, and it
  counts toward every quota until the file is repaired or rotated; it never
  ages out of a window. A decision whose `ts` cannot be read counts toward
  every quota it matches. A record marked `"oversized": true` is one the
  trail shortened because it would have been longer than 512 KiB or nested
  deeper than the counters read: those fields hold only their length and a
  digest, and it counts toward every quota. A decision marked
  `"refused_term": true` or `"refused_principal": true` in a shape the SDK
  does not write counts toward every quota too, and so does a marker
  `reason_code` (`cancelled`, `governance_halted`) on anything but a `Deny`.
  `watchlight audit check` lists them by line number. The `Deny` markers
  themselves are not decisions and never count.

## See also

- [Using the governor](using-the-governor.md) — where the governor is
  constructed, and the lifecycle of the default one.
- [`examples/showcase/audit-forensics/`](../examples/showcase/audit-forensics/README.md)
  — every record kind's fields, and the queries that join them.
- [`examples/patterns/audit-sink.md`](../examples/patterns/audit-sink.md) ·
  [`examples/patterns/quotas.md`](../examples/patterns/quotas.md)
