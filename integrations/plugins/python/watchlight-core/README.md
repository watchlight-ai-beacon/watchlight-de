# watchlight-agent-sdk

The Watchlight Agent SDK asks a Watchlight backend "may this agent do this?"
before an agent acts, and reports what the agent did. The backend answers
`Allow` or `Deny` by evaluating your Cedar policies. The same code runs
against the Developer Edition engine inside your process and against
Watchlight Beacon (Enterprise).

Import it as `watchlight_core`. The SDK is open source (Apache-2.0).

## Install

```bash
pip install watchlight-agent-sdk "watchlight-engine>=0.2.5,<0.3"
```

`watchlight-engine` is the compiled Developer Edition engine that
`InProcessClient` uses. Python 3.10 or later.

## Quickstart

```python
import asyncio
from watchlight_core import InProcessClient

POLICIES = [{"name": "reader", "code": 'permit(principal is Agent, action == Action::"read", resource) when { principal.name == "research-agent" };'}]

async def main():
    gov = InProcessClient(POLICIES)  # decisions are made in-process, with no network
    agent = await gov.resolve_agent("research-agent")
    me = f'Agent::"{agent["id"]}"'  # the principal is the agent's id, never its slug
    print((await gov.authorize(me, "read", "dataset"))["decision"])
    print((await gov.authorize(me, "delete", "dataset"))["decision"])

asyncio.run(main())
```

```text
Allow
Deny
```

The policy lets the research agent read and nothing else, so `delete` is
denied. [What a deny looks like](#what-a-deny-looks-like) shows what your code
gets back. These two calls write no file: `InProcessClient` writes lineage
events to `.watchlight/audit.jsonl` in the current directory when a run
publishes them, and this quickstart starts no run.

### Agent-scoped policies

The principal of a governed call is the agent's **id**, `Agent::"<agent uuid>"`,
never its slug. `start_run("research-agent")` resolves the slug to that id before
the first decision. On Enterprise the id is the agent's registry id. Under
`InProcessClient` it is the id `resolve_agent` returns, a UUID derived from the
slug. A policy that names the slug as the id, `principal == Agent::"research-agent"`,
therefore matches neither.

Scope a rule to one agent with its attributes instead. Both backends set them from
a trusted source, never from the request:

- `principal.name` is the agent's registered name: the `name` that `resolve_agent`
  returns. On Enterprise it is the name on the registry record. Under `InProcessClient`
  it is the slug, because the Developer Edition has no other name for an agent.
- `principal.slug` is the slug you start the run with, on both backends. The
  registry derives a slug from the name (an agent registered as `research-agent`
  gets the slug `agent-research-agent`), so when one policy must decide the same on
  both backends, use the slug.

```cedar
permit(principal is Agent, action == Action::"read", resource)
when { principal.name == "research-agent" };
```

- Match each agent by name, as above: `principal.name == "<agent slug>"` in the
  `when` clause. Never write `principal is Agent` without that condition: on its
  own it permits every governed agent.
- A `forbid` scoped by name or slug applies to that agent. Still prefer a `forbid`
  for every principal, for example
  `forbid(principal, action == Action::"delete", resource);`, and narrow the
  `permit` rules instead: a `forbid` whose condition never matches forbids nothing,
  so a mistyped name there allows what it was meant to stop. A mistyped name in a
  `permit` only denies.
- `principal in Group::"..."` does not match: the engine builds no group membership
  yet.

### Govern a framework agent

Install the plugin for your framework (`pip install watchlight-langgraph` for
this example) and point it at a backend. Your agent code doesn't change:

```python
import asyncio
from watchlight_core import InProcessClient
from watchlight_langgraph import WatchlightLangGraphPlugin   # or -adk, -bedrock, -pydantic-ai, …

POLICIES = [{"name": "reader", "code": 'permit(principal is Agent, action == Action::"read", resource) when { principal.name == "research-agent" };'}]


async def main():
    # The backend is the one argument that differs from production.
    plugin = WatchlightLangGraphPlugin(governance=InProcessClient(POLICIES))
    async with await plugin.start_run("research-agent") as handle:
        print("read:", await handle.authorize_action("read", "dataset"))
        print("delete:", await handle.authorize_action("delete", "dataset"))

asyncio.run(main())
```

```text
read: True
delete: False
```

A run handle's `authorize_action` returns `True` or `False`. Act only on
`True`.

### Record a custom agent's runs

For an agent not built on a supported framework, the `@watchlight` decorator
records each call of a function as a run: an `execution_started` event before
it runs, and an `execution_completed` or `execution_failed` event after. It
decides nothing. To govern what the function does, ask `authorize` before each
action, as this example does:

```python
import asyncio
from watchlight_core import InProcessClient, watchlight

POLICIES = [{"name": "reader", "code": 'permit(principal is Agent, action == Action::"read", resource) when { principal.name == "research-agent" };'}]
gov = InProcessClient(POLICIES)


@watchlight(agent_id="research-agent", apdp_client=gov)   # records the run; decides nothing
async def run_research(query: str) -> str:
    agent = await gov.resolve_agent("research-agent")
    me = f'Agent::"{agent["id"]}"'
    if (await gov.authorize(me, "read", "dataset"))["decision"] != "Allow":
        raise PermissionError("read on dataset: not allowed")
    return f"report on {query}"

print(asyncio.run(run_research("filings")))
```

```text
report on filings
```

Under `InProcessClient`, the two run events are written to
`.watchlight/audit.jsonl`.

## What a deny looks like

A deny is a value your code gets back, not an exception:

- `authorize` returns a result whose `decision` is `"Deny"`, as in the
  [Quickstart](#quickstart).
- A run handle's `authorize_action` returns `False`, as in
  [Govern a framework agent](#govern-a-framework-agent).

Your code must not act on a deny, and must not retry it. With `ApdpClient`, a
server that cannot be reached, a timeout, an HTTP error or an answer the SDK
cannot read is also a `Deny`. A Deny with no decision behind it (`refusal` is
`"unreachable"`) also halts the run; see
[When governance cannot be reached, the run halts](#when-governance-cannot-be-reached-the-run-halts).
A decision that ends the run raises instead; see [Errors](#errors).

### Telling an outage from a policy deny

A run handle's `authorize_action` returns `True` or `False`. To learn why an
action was refused, call `authorize_action_detailed` instead. It returns an
`AuthorizeResult`. Its `refusal` field says why a Deny happened:

| `refusal` | Meaning |
|---|---|
| `"policy"` | A policy or a governance check denied the action. |
| `"unreachable"` | No decision was made: the backend could not be reached, timed out, or sent an answer the SDK could not read. |
| `"invalid_request"` | The request was refused before any policy ran, for example an unknown or ended run, a malformed intent, a reserved governance action name, a principal, action or resource the backend refused with a `TypeError`, or a malformed entity reference (reason `malformed_entity_reference`: a typed term that is not a Cedar entity UID in its normal form, or a bare term that is empty or has a quote or a control character). |
| `"approval_unavailable"` | The call needs human approval and no one can approve it. `InProcessClient` has no approver, so a call that a policy service would hold for approval (`needs_approval`), such as a `financial_operation` intent with a justification, is refused. |
| `None` | The result is an Allow or `needs_approval`, or the cause of the Deny is not known. |

Branch on `refusal`, never on the `reason` text. The text is for people and
can change.

Both kinds of Deny stop the action. The difference is what you do next: a
policy deny is an answer, and an outage is something to alert on. This
example uses the LangGraph plugin and the in-process engine:

```python
import asyncio
from watchlight_core import InProcessClient
from watchlight_langgraph import WatchlightLangGraphPlugin

POLICIES = [{"name": "reader", "code": 'permit(principal is Agent, action == Action::"read", resource) when { principal.name == "research-agent" };'}]


class GovernanceDown(Exception):
    """No decision was made. Alert on it; the action did not run."""


async def guarded(handle, action, resource):
    result = await handle.authorize_action_detailed(action, resource)
    if result.is_allow():
        return
    if result.refusal == "unreachable":
        raise GovernanceDown(f"{action} on {resource}: no decision was made")
    # "policy", "invalid_request", None, or needs_approval: not allowed.
    raise PermissionError(f"{action} on {resource}: {result.decision} ({result.refusal})")


async def main():
    plugin = WatchlightLangGraphPlugin(governance=InProcessClient(POLICIES))
    async with await plugin.start_run("research-agent") as handle:
        await guarded(handle, "read", "dataset")
        print("read: allowed")
        try:
            await guarded(handle, "delete", "dataset")
        except GovernanceDown as e:
            print("outage:", e)
        except PermissionError as e:
            print("denied:", e)

asyncio.run(main())
```

```text
read: allowed
denied: delete on dataset: deny (policy)
```

When the backend cannot be reached, the same call prints
`outage: delete on dataset: no decision was made`. In both cases `guarded`
raises, so the action never runs. Do not retry a policy deny.

## When governance cannot be reached, the run halts

A policy deny and an outage end differently:

| Refusal | What happens to the run |
|---|---|
| `refusal` is `"policy"`, `"invalid_request"` or `None`, a `needs_approval`, a sub-agent refused for its scope (`ScopeAttenuationDenied`) or intent, a spawn the server refused (`GovernanceRefused`), or a run refused for its missing credential (`RunUncredentialed`). An invalid request includes a malformed entity reference and a request that does not conform to the engine's schema, such as a tool named `Foo::"bar"`: the policy service answers it with a `400` whose body carries `"reason_code": "invalid_request"`, and in process `watchlight-engine` 0.2.6 or later raises `EngineRequestError` (with 0.2.5, the engine raises for a schema-invalid request and the run halts) | The action does not run. Report the refusal to the agent; the run goes on. Never retry it. |
| Governance gave no answer: `refusal` is `"unreachable"` (a backend `authorize` that raises counts too, and so do an error from the policy service with no `reason_code` and any in-process engine exception other than `EngineRequestError` and a trust-coded `EngineContainmentError`), the provider-hosted tool gate got no decision in time, the run's start record was not accepted, `submit_plan` or `preflight_step` got no answer, or a sub-agent spawn got no answer or one the SDK refuses (`GovernanceUnavailable`) | The run **halts**. The agent makes no further model call and no tool call. |

A halt covers the whole run tree: the root run and every sub-agent, whichever
of them got the refusal. It is never cleared, even when governance answers
again. Start a new run instead.

What a halted run does:

- `handle.is_halted()` returns `True` on every handle of the tree. It is the
  test for "the run halted". A plugin's own `GovernanceHalt` subclass (with a
  `code` of its own) names a refusal of another kind, and does not halt the
  run by itself.
- `handle.ensure_not_halted()` raises `GovernanceUnavailable`. A plugin calls it
  before every model call, so the run ends at the next turn.
- `handle.halt(reason)` halts the tree. A plugin calls it when a call it
  bounded itself got no decision. It is idempotent and returns `True` only
  for the call that halted the tree; `reason` is a short value-free name,
  only logged.
- `authorize_action`, `authorize_action_detailed`, `spawn_subagent`,
  `submit_plan` and `preflight_step` raise `GovernanceUnavailable` before
  anything is sent. The call that found governance unreachable returns its
  Deny; only the calls after it raise. A call already in flight when the
  tree halts raises too, even when its answer is an Allow.
- Recording what happened still works: `publish_observation`, the run's end and
  `flush_lineage()`.
- The run ends with one terminal `execution_failed` event whose
  `payload.reason_code` is `governance_unavailable`. It never also writes
  `execution_completed`. When the run ended on an exception (it left
  `async with` on one), `payload.error_type` names the exception's type.

`GovernanceUnavailable` is a kind of `GovernanceHalt`. Its `code` is
`"governance_unavailable"`, and a run handle raises it only once the tree has
halted. Branch on the class or on `code`, never on the message.
`GovernanceRefused` and `RunUncredentialed` are kinds of `WatchlightError`,
not of `GovernanceHalt`.

This example uses the LangGraph plugin and the in-process engine, and makes
the engine unreachable halfway through the run:

```python
import asyncio
from watchlight_core import GovernanceUnavailable, InProcessClient
from watchlight_langgraph import WatchlightLangGraphPlugin

POLICIES = [{"name": "reader", "code": 'permit(principal is Agent, action == Action::"read", resource) when { principal.name == "research-agent" };'}]


async def main():
    backend = InProcessClient(POLICIES)
    plugin = WatchlightLangGraphPlugin(governance=backend)
    try:
        async with await plugin.start_run("research-agent") as handle:
            denied = await handle.authorize_action_detailed("delete", "dataset")
            print("policy deny:", denied.refusal, "halted:", handle.is_halted())

            async def down(**_kw):
                # Stands in for a governance service that cannot be reached.
                raise ConnectionError("governance is down")

            backend.authorize = down
            result = await handle.authorize_action_detailed("read", "dataset")
            print("outage:", result.refusal, "halted:", handle.is_halted())
            handle.ensure_not_halted()  # call this before every model call
            print("never printed")
    except GovernanceUnavailable as e:
        print("run ended:", e.code)

asyncio.run(main())
```

```text
policy deny: policy halted: False
outage: unreachable halted: True
run ended: governance_unavailable
```

The policy deny leaves the run going. The outage halts it, and
`ensure_not_halted()` ends it with `GovernanceUnavailable`.

### The halted run's terminal event

The terminal `execution_failed` event is held from the run's end until the
governance service accepts it. The SDK sends the same event (same `event_id`)
again, with a growing wait of up to 30 seconds, and closes the run's session
once it is accepted. The event is not dropped while the process runs.

The run's end waits up to 5 seconds for it. To wait longer, for example
before the process exits, call `flush_lineage()`:

```python
# A fragment: `handle` is the run handle of a run that has ended.
delivered = await handle.flush_lineage(timeout_s=60)  # None waits until accepted
```

It returns `True` once nothing is held, and `False` when the wait ended first
(the event stays held and is sent again). With `ApdpClient` the event is sent
under the run's own credential, so it can be delivered until that credential
expires. The run's session stays open until then, and is closed once the event
is accepted.

An event that can never be accepted is not sent again. When the run's
credential is gone, or the server refuses the event (a `401`, `403` or `409`,
or another client error), the SDK stops, logs an ERROR with the reason
(`run_uncredentialed`, `http_401`), closes the session and `flush_lineage()`
returns `False`. A server error (`5xx`), a timeout or a rate limit is
transient: the event is sent again. A process that exits while
an event is still held logs an ERROR for each one at exit.

### Bound the wait with `timeout_s`

`authorize_action`, `authorize_action_detailed`, `spawn_subagent`,
`submit_plan` and `preflight_step` take `timeout_s`, in seconds. When no
answer comes in time, the run tree halts and the call raises
`GovernanceUnavailable`:

```python
# A fragment: `handle` is an open run handle.
result = await handle.authorize_action_detailed("read", "dataset", timeout_s=10)
```

Only the `timeout_s` deadline halts the tree. A cancellation never does:
your own `asyncio.wait_for`, a sibling branch that finished first, or an
interrupt cancels the call, it ends with `CancelledError`, the action does
not run, and the run goes on (and can end normally). So pass `timeout_s`
instead of wrapping the call in `asyncio.wait_for`. A plugin that bounds a
call some other way calls `handle.halt("authorize_timeout")` from its own
timeout handler. When the deadline and a cancellation land at the same
moment, the tree halts and the call still ends with `CancelledError`.

## Sub-agents: install once at the root

<a id="install-once-at-the-root"></a>

A plugin is installed once, at the root of your agent system, and governs
everything beneath it. Identity is not declared in code: the root run is the
agent your verified credential is bound to, and sub-agents need no
registration.

Open the root run without naming an agent. With `ApdpClient`, Watchlight opens
it as the agent the credential is bound to (an agent API key, or an identity
provider client mapped to an agent) and tells the SDK which agent that is. A
credential that is not bound to one agent, such as a tenant's shared plugin
credential, is refused with `CredentialBindsNoAgent`; nothing guesses an agent.
In the Developer Edition there is no credential, so the process's configured
identity plays that role: `InProcessClient(agent="orchestrator")` or the
`WATCHLIGHT_AGENT` environment variable.

```python
import asyncio

from watchlight_core import InProcessClient, open_root_session

# The orchestrator may run search.
POLICIES = [{"name": "search", "code": 'permit(principal is Agent, action == Action::"execute", resource == Resource::"search") when { principal.name == "orchestrator" };'}]


async def main():
    gov = InProcessClient(POLICIES, agent="orchestrator")
    session = await open_root_session(gov)  # the run is the credential's agent
    print(session.agent_id)

asyncio.run(main())
```

It prints the agent's id, a UUID that the in-process engine derives from the
name `orchestrator`, the same on every run.

Spawn a sub-agent by its label, the name your framework already gives it (a
deepagents or Claude `subagent_type`, an ADK `agent.name`, a Strands node id).
This program uses the Claude Agent SDK plugin (`pip install
watchlight-claude-agent "watchlight-engine>=0.2.5,<0.3"`) and runs offline:

```python
import asyncio

from watchlight_claude_agent import WatchlightClaudeAgentSDKPlugin
from watchlight_core import ChildIntent, InProcessClient

# The orchestrator may run search. The child runs as its parent's agent.
POLICIES = [{"name": "search", "code": 'permit(principal is Agent, action == Action::"execute", resource == Resource::"search") when { principal.name == "orchestrator" };'}]


async def main():
    plugin = WatchlightClaudeAgentSDKPlugin(governance=InProcessClient(POLICIES, agent="orchestrator"))

    async with await plugin.start_run("orchestrator") as handle:
        child = await handle.spawn_subagent(
            child_label="research-agent",  # the Claude subagent_type
            child_intent=ChildIntent("research", "collect the filings"),
            allowed_tools=["search"],
        )
        print("search:", await child.authorize_action("execute", "search"))
        print("send_email:", await child.authorize_action("execute", "send_email"))

asyncio.run(main())
```

```text
search: True
send_email: False
```

The child holds only `search`, so `send_email` is refused by its scope
(`out_of_scope_tool_call` in `.watchlight/audit.jsonl`) before any policy runs.

`spawn_subagent(child_label=...)` is the shared run handle's method. The run
handles of `watchlight-langgraph`, `watchlight-langchain`,
`watchlight-deepagents` and `watchlight-pydantic-ai` take the child agent's slug
as the first argument instead, with no `child_label`:
`await handle.spawn_subagent("research-agent", child_intent=..., allowed_tools=[...])`.
That child runs as the agent the slug names, so its policies match
`principal.name == "research-agent"`.

`child_intent` is required: the child's own intent category, within the
parent's intent bounds, and the objective the parent gives it. A call without
it raises `TypeError`.

The child is always attenuated to a strict subset of its parent's scope, under
the usual rules: a time budget above what the parent has left is refused, and
delegation depth is limited. Its label is recorded in lineage and reaches
policy as `context.subagent_label`, as evidence only; it never grants anything.
Without further configuration the child runs as its parent's agent. An
operator can map a label to a registered agent for a tenant, and the child then
runs as that agent, still spawned and attenuated under its parent. In the
Developer Edition the equivalent is `InProcessClient(subagent_agents={"critic":
"critic-agent"})`.

Naming the agent is still supported as an optional override:
`open_root_session(backend, agent_slug="research-agent")`,
`create_session(agent_id=...)`, and `spawn_subagent(child_agent_id=...,
child_intent=...)` still take a name. When the credential is bound to an agent, Watchlight refuses a name
that does not match it. The connector backend (`SidecarBackend`) still needs the
agent to be named.

## Configuration

The Developer Edition needs no configuration: `InProcessClient(POLICIES)` is
enough. The settings below choose the backend, reach Enterprise, and tune
lineage delivery.

### Settings

| Variable | What it sets |
|---|---|
| `WATCHLIGHT_BACKEND` | `sidecar` or `in_process`. Any other value is refused. See [Choosing a backend](#choosing-a-backend). |
| `WATCHLIGHT_AGENT` | Developer Edition: the agent slug the process runs as, when `InProcessClient(agent=...)` is not given. |
| `WATCHLIGHT_APDP_URL`, `WATCHLIGHT_PROXY_URL` | Enterprise: the server and the Watchlight proxy. |
| `WATCHLIGHT_PLUGIN_TOKEN` | Enterprise: the plugin credential, read by `Credential.from_env()`. |
| `WATCHLIGHT_CREDENTIAL_FILE` | Enterprise: the path of a credential file. The default is `/etc/watchlight/plugin.cred` on Linux and macOS. |
| `WATCHLIGHT_CREDENTIAL_AWS_SECRET_ID` | Enterprise: an AWS Secrets Manager secret that holds the credential. Needs the `aws` extra. |
| `WATCHLIGHT_APDP_ALLOW_PLAINTEXT` | `true` allows a plain `http://` server URL to a host that is not loopback. |
| `WATCHLIGHT_PROXY_ALLOW_PLAINTEXT` | `true` allows a plain `http://` Watchlight proxy URL to a host that is not loopback. |
| `WATCHLIGHT_PROXY_CA_CERT` | A PEM CA bundle used to verify an `https://` Watchlight proxy. |
| `WATCHLIGHT_PROXY_NO_PROXY` | A comma-separated list of hosts that replaces the default list of hosts not sent through the proxy. A wildcard entry is refused. |
| `WATCHLIGHT_SIDECAR_SOCKET`, `WATCHLIGHT_SIDECAR_ADDR`, `WATCHLIGHT_SIDECAR_SECRET_FILE` | Where the Watchlight connector is. See [How `SidecarBackend` reaches the connector](#how-sidecarbackend-reaches-the-connector). |
| `WATCHLIGHT_LINEAGE_RETRY_MAX_ATTEMPTS`, `WATCHLIGHT_LINEAGE_RETRY_MAX_WAIT_SECONDS` | Lineage retries. See [Lineage delivery and retries](#lineage-delivery-and-retries). |
| `WATCHLIGHT_LOG_LEVEL`, `WATCHLIGHT_LOG_FORMAT` | Read by `configure_logging()`: the level (default `INFO`) and `text` (default) or `json`. |

The full list of variables that select Enterprise is
`watchlight_core.sidecar_backend.ENTERPRISE_ENV_VARS`.

### Choosing a backend

`select_backend()` picks the backend for a plugin. The rules are short, and
the SDK never falls back quietly from one backend to another:

1. If you pass a backend explicitly (`select_backend(my_backend)`), that
   backend is used.
2. Otherwise, if `WATCHLIGHT_BACKEND=sidecar` or any Enterprise variable is
   set, the SDK uses `SidecarBackend` and requires the connector. The
   Enterprise variables are every endpoint, credential, run-grant, TLS and
   connector setting the plugins read, such as `WATCHLIGHT_APDP_URL`,
   `WATCHLIGHT_PROXY_URL`, `WATCHLIGHT_PLUGIN_TOKEN`,
   `WATCHLIGHT_CREDENTIAL_FILE`, `WATCHLIGHT_RUN_CREDENTIAL`,
   `WATCHLIGHT_APDP_MTLS_CERT_PATH` and `WATCHLIGHT_SIDECAR_SOCKET`; the
   full list is `watchlight_core.sidecar_backend.ENTERPRISE_ENV_VARS`. If
   the connector is not running or cannot be reached, the run is refused
   with `GovernanceUnavailable`.
3. Otherwise the SDK uses the Developer Edition backend, `InProcessClient`.

`WATCHLIGHT_BACKEND` accepts `sidecar` or `in_process`. Any other value is
refused, and so is `in_process` together with an Enterprise variable.

#### How `SidecarBackend` reaches the connector

`SidecarBackend` is a thin client. The connector holds the plugin credential,
every run credential and every egress token, and talks to the control plane
itself. Your process only ever holds an opaque run reference, so no token can
end up in your heap, your logs or an exception.

You tell the SDK where the connector is; it never guesses.

- **A Unix socket** is the preferred way. Set `WATCHLIGHT_SIDECAR_SOCKET` to
  the socket's absolute path. Without it, the SDK uses the connector's default
  path, `$XDG_RUNTIME_DIR/watchlight/control.sock` or
  `/tmp/wl-<uid>/control.sock`. Before connecting, the SDK checks that the
  socket's directory has mode 0700 and belongs to your user, that no parent
  directory lets another user replace it, and that the socket itself is yours.
  After connecting, it asks the kernel which user is on the other end and
  refuses any user but yours.
- **Loopback TCP** is for platforms where a shared socket is not possible. Set
  `WATCHLIGHT_SIDECAR_ADDR` to the connector's address as an IP literal and a
  port, such as `127.0.0.1:41000` or `[::1]:41000` (host names such as
  `localhost` are refused). Set `WATCHLIGHT_SIDECAR_SECRET_FILE` to the path
  of the secret file the connector writes. The secret never goes in an
  environment variable or on a command line, and it never crosses the
  connection: the SDK and the connector prove to each other that they know
  it, and the SDK checks the connector's proof before it sends anything else.
- **A connector you launch yourself**: `SidecarBackend.launch(argv)` starts
  the connector, reads its address and secret from its standard output pipe,
  and keeps the secret in memory only. Once that connector exits, the backend
  never connects to its port again.

Every error, timeout or malformed answer from the connector is treated as a
refusal: `authorize` returns a Deny, and a refused sub-agent spawn raises, so
the child never runs. If the connection to the connector is lost, every run
that was open on it is treated as killed.

A request the connector does not answer within `request_timeout_s` (60
seconds by default) gets its fail-closed answer at that point, but a late
answer alone does not end the connection, because some connector paths are
slow on purpose: a session create that waits on the control plane, or a
lineage publish or session close that the connector retries for up to its
retry budget, which operators can raise to 300 seconds. Instead the SDK then
asks the connector for its health. If that also gets no answer within 5
seconds, the connection is dropped and its runs are treated as killed,
because a connection that has stopped answering can no longer deliver kill
signals either. A run that a timed-out create or spawn makes later is ended
as soon as its answer arrives.

#### Egress

`await backend.fetch_egress(run)` returns where the run's outbound traffic
goes: the connector's local proxy URL and the name of the header that carries
the run's marker. It does not return a CA bundle, and the SDK does not change
any trust settings. The connector inspects traffic with a CA that your
organisation issues, and you configure your clients to trust that CA in the
same way you configure any other internal CA.

### Lineage delivery and retries

Lineage events and the run's session close are retried when the server answers
`429`, `502`, `503` (it cannot yet know the run's state) or `504`, or the
connection fails. The SDK waits with exponential backoff and jitter and honours
`Retry-After`. A retried event is deduplicated by its `event_id`. A `500` and
every other `4xx` are final and never retried.

| Variable | Default | Range |
|---|---|---|
| `WATCHLIGHT_LINEAGE_RETRY_MAX_ATTEMPTS` | `6` | 1 to 20 |
| `WATCHLIGHT_LINEAGE_RETRY_MAX_WAIT_SECONDS` | `30` (hard wall-clock bound) | 0 to 300 |

A run's events are sent in call order. Authorization is never retried or delayed by lineage. The
`execution_started` sent before `authorize` is one direct attempt that never
waits behind a retry; if it fails, `authorize` fails closed (an action whose
execution was never started would be dropped from lineage), and a transient
failure is also queued for background delivery. Other events emitted while a
decision is applied (`execution_quarantined`) get one attempt if nothing else
is being sent for the run, and are otherwise queued; such an event can land
after a batch that was being retried when it was emitted, and the lineage view
orders events by timestamp. The quarantine kill signal fires before any
lineage is sent.

When a batch runs out of budget, the SDK logs one WARNING with
`reason=lineage_retry_exhausted` (event types and counts, no payloads), and
the run's later events get one attempt each and are then queued, until one is
delivered. When the run ends, the SDK waits up to one budget for its queued
events. `ApdpClient.lineage_delivery_counters` counts retries, give-ups,
queued batches and cancelled publishes.

### Moving to Watchlight Beacon (Enterprise)

The Developer Edition decides with the engine inside your process. Watchlight
Beacon is the Enterprise server: it makes the decisions, knows your agents and
receives the lineage. Your agent and plugin code stay the same. You change
the backend.

| Backend | Use |
|---|---|
| `InProcessClient` | Developer Edition: the compiled engine in your process, with no server and no network. |
| `ApdpClient` | Enterprise: the Beacon server, over HTTPS. |
| `SidecarBackend` | Enterprise, through the Watchlight connector (`wl-sidecar`) on the same host or pod. |

What changes when you move:

- **Configuration.** Build an `ApdpClient` with your server's URL and a
  credential, or set the Enterprise variables and let `select_backend()`
  choose. See [Settings](#settings) and
  [Choosing a backend](#choosing-a-backend).
- **Identity.** The root run is the agent your credential is bound to. See
  [Sub-agents: install once at the root](#sub-agents-install-once-at-the-root).
- **Agent ids and names.** They come from the registry record, not from the
  slug. See [Agent-scoped policies](#agent-scoped-policies).
- **Lineage.** Events go to the server instead of the local file.
- **Features.** `application_id`, declared root runs and `subject_token` work;
  the Developer Edition refuses them.

On either backend the SDK returns a decision and your code, or a plugin, acts
on it. See [What is and is not enforced](#what-is-and-is-not-enforced).

### Require a declared intent (greenfield)

`greenfield_require_declared_policy()` returns the greenfield sample policy: it forbids every action but the governance actions in `GOVERNANCE_ACTIONS` (`spawn_subagent`, `open_declared_root`, `chat`, `invoke_agent_version`, the decisions a run needs before it can declare) unless the decision's `context.execution.intent_provenance` is `declared`. Load it next to your permits:

```python
from watchlight_core import InProcessClient, greenfield_require_declared_policy

backend = InProcessClient([*POLICIES, {"name": "greenfield-require-declared-intent", "code": greenfield_require_declared_policy()}])
```

The four governance action names are reserved: a tool is never decided under one. `ensure_tool_action(action)` raises `ReservedActionError` for one, in any form (`chat`, `Action::"chat"`), and a run handle's `authorize_action` and `authorize_action_detailed` refuse one before any policy is evaluated (`refusal` `invalid_request`).

What it refuses, what it leaves alone and what each backend sets are in [Require a declared intent (greenfield)](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/integrations.md#require-a-declared-intent-greenfield).

## Errors

`authorize` does not raise for a deny or for an unreachable server: it
returns a `Deny`. The errors in the table below are raised by the other calls.
Branch on the error class and its attributes, not on the message text.

| Error | Meaning |
|---|---|
| `GovernanceUnavailable` | The backend did not open the run or could not be reached, or the run has halted because governance could not be reached (see [When governance cannot be reached, the run halts](#when-governance-cannot-be-reached-the-run-halts)). `code` is `"governance_unavailable"`. Do not proceed. A kind of `GovernanceHalt`. |
| `GovernanceHalt` | The base class of every error that ends a run because governance gave no decision. `code` names the kind. |
| `GovernanceRefused` | The server answered `401` or `403`. `status_code`, `error`, `reason` and `code` carry its refusal code. A kind of `WatchlightError`, not of `GovernanceUnavailable`: the server decided, so the run does not halt. |
| `CredentialBindsNoAgent` | A root run was opened without naming an agent, and the credential is not bound to one agent. |
| `DeclaredRootRefused` | A declared root run was not opened. |
| `AgentNotRegistered` | The agent slug is not registered. Not transient; do not retry. |
| `CredentialNotFound`, `InvalidCredential` | No credential could be loaded, or the one loaded is malformed or incomplete. |
| `InsecureChannelError` | The server URL would send credentials over plain HTTP. |
| `ScopeAttenuationDenied` | A sub-agent was refused because it asked for more than its parent has. `violations` lists the dimensions. |
| `RunHandleInvalidated` | A sub-agent was refused because its parent's run handle has been invalidated. |
| `IntentRefused` | The intent is not a typed intent. Raised before any request is sent. |
| `HostedToolRefused` | A provider-hosted tool was not allowed, so the model call must not be sent. |
| `WatchlightContractError` | An SDK call was made in a state its contract forbids. |
| `AgentQuarantinedError`, `ExecutionTerminatedError`, `SubtreeSeveredError`, `AgentRevokedError` | The backend's decision ended the run. |

## Provider-hosted tools

Some tools run on the model provider's servers during the model call: web
search, code execution, file search, image generation and remote MCP servers.
No framework tool hook runs for them, so a plugin authorizes each one before it
sends the model call. Call `require_hosted_request_allowed` as the last step
before every model call, with the full request you are about to send:

```python
# A fragment: it runs inside your plugin's async model-call code, where
# `handle` is the run handle, `request` the request and `client` your model client.
from watchlight_core import HostedToolTurn, require_hosted_request_allowed

turn = HostedToolTurn()  # one per model call
await require_hosted_request_allowed(
    handle,
    request,  # the whole request, not only its tools
    turn,
    registered_mcp_servers={"https://mcp.example.com/mcp": "docs-mcp"},
)
response = await client.call(request)  # reached only when every tool is allowed
turn.seal()
```

Pass the full request, not just its `tools`. Some fields outside `tools` turn
on a hosted capability too, and the gate reads them, at the top level and in
the passthrough scopes `config` (read as Gemini, so a function in
`config.tools` is gated), `extra_body`, `additionalModelRequestFields` (Bedrock
Converse) and `http_options.extra_body` (Gemini):

- `web_search_options` (OpenAI Chat Completions) is decided as `web_search`.
- `prompt` given as anything but a string (an OpenAI Responses stored prompt, which can
  carry its own tools) is decided as `Tool::"stored_prompt"`. It is refused
  unless a policy allows that resource.
- `mcp_servers` (Anthropic) is decided per server, like any remote MCP server.
- `cached_content` (Gemini, which can carry tools) is decided as
  `Tool::"cached_content"`. It is refused unless a policy allows that
  resource.
- `search_parameters` (xAI Live Search) is decided as `live_search`.
- `container` (Anthropic) is decided per skill: each `container.skills` entry
  is one decision on `Tool::"skill"`, with `context.hosted_tool.skill_type`
  and `context.hosted_tool.skill_id` naming it. A container given as an id
  loads no skills. A container that is neither a plain id nor `{id, skills}`
  with well-formed skills is refused, and so is a container or skill entry
  with a key the gate does not know.

The gate makes one decision per hosted tool, as `Action::"execute"` on
`Tool::"<kind>"` (for example `Tool::"web_search"`) with
`context.builtin_tool` set to `true` and `context.hosted_tool` naming the
provider and kind. A remote MCP server is decided as
`Resource::"mcp://<name>/"`, where the name is the one you registered for its
URL. A server you did not register is refused, and so is a server URL with
credentials, a backslash, whitespace, control characters or non-ASCII
characters. An `allowed_tools` list with more than 64 names, or with a name
that is not a plain token, is refused rather than shortened. A deny, a
required approval, an error or a timeout refuses the whole model call, and the
gate never removes a tool to make a call pass.

A `file_search` tool is decided with the stores it searches:
`context.hosted_tool.vector_store_ids` lists them, sorted and without
repeats (OpenAI `vector_store_ids`, Gemini `fileSearchStoreNames`, and in the
Python SDK Pydantic AI `file_store_ids`), so a policy can limit which stores
an agent may search. The same tool with other stores is another decision.
Store ids that are not a list of at most 64 plain ids are refused before any
decision. Store ids and skill ids appear only in the decision's context, never
in a hosted tool's summary.

`require_hosted_request_allowed` raises `HostedToolRefused` on a refusal; its
`gate.result` carries the decision (a required approval keeps its approval
request id, which you must not log). `authorize_hosted_request` returns the
result instead; test its `allowed` attribute, because the result itself has
no truth value and raises `TypeError` if you test it. A turn caches allows
only for its own model call; seal it once the call is made.

For a synchronous model call, use `require_hosted_request_allowed_blocking`.
It takes the same arguments plus `run_loop`, the event loop the run was opened
on. It makes the same decisions on an event loop on another thread while the
calling thread waits. It uses the backend's own I/O-loop thread when the
backend has one (the Enterprise sidecar backend), and otherwise `run_loop` if
that loop is running on another thread. Otherwise it refuses the call. That
covers: no such loop, a caller on that loop's own thread (waiting there would
deadlock), a closed or stopped loop, and no answer within the timeout. A
request that enables no hosted tool passes without any loop.
Any other error, such as a misused turn, an unreadable request or a failure
inside the gate, also refuses the call with `HostedToolRefused`. A run-ending
decision (quarantine, terminate, sever, revoke) raises its own error. Every
refusal seals the turn, so a decision that arrives after the wait gave up is
never reused.

`authorize_hosted_tools` and `normalize_hosted_tools` read a tools list only.
They miss request-level hosted tools; use `require_hosted_request_allowed` for
a full request. A request that is not a mapping or pydantic model, or that
looks like a single tool, raises `TypeError`. So does a passthrough scope or
`toolConfig` that is present but is not a mapping or pydantic model (a list, a
string or another class instance), and scopes nested more than three levels
deep, and a scope that carries two spellings of one key (`extra_body` and
`extraBody`, `http_options` and `httpOptions`, `toolConfig` and `tool_config`,
`additionalModelRequestFields` and `additional_model_request_fields`,
`cached_content` and `cachedContent`): the gate refuses what it cannot read
unambiguously. Mappings and lists are read only as an exact `dict` with
string keys, `list` or `tuple`: a dict subclass, another `Mapping`, a list
subclass or any other iterable (a generator, a view, a custom iterable)
raises `TypeError`, because its iteration can leave out a key or an entry
that the provider SDK's JSON body still carries, or yield different entries
when the SDK iterates it again. A dict value that is callable raises
`TypeError` too, as a function value does in the TypeScript SDK (where
`JSON.stringify` would call a `toJSON` function). A pydantic model is read
from what pydantic serializes (its `__dict__` and its extra fields), never through
attribute access, and a model class that replaces `__getattribute__`,
`__getattr__`, `model_dump`, `model_dump_json` or its serializer, or that has a
custom model or field serializer, a computed field, an excluded field
(`Field(exclude=True)` or `exclude_if`), or an alias naming another field,
raises `TypeError`. A Pydantic AI native tool is read from its dataclass
fields in `__dict__`; a class that hooks attribute access or shadows a field
with a property raises `TypeError`. The TypeScript SDK reads plain
objects only; this SDK also reads pydantic models, because the Python SDKs'
request types (such as google-genai's `GenerateContentConfig`) are pydantic
models. A malformed registry raises
`WatchlightContractError`, and a remote MCP entry that names both a
`server_url` and a `connector_id` is refused as ambiguous. Register an OpenAI
connector under the key `connector:<id>`; a `connector:` string given as a
server URL is refused. A `HostedTool` shows only the server's origin
(`scheme://host[:port]`) and label; the full URL stays private to the registry
lookup. It is not a dataclass field, so `dataclasses.asdict`, `vars`, `copy`
and `pickle` never carry it, and a copied MCP tool is refused as unregistered.

`normalize_hosted_request` and `normalize_hosted_tools` read the OpenAI,
Anthropic, Gemini (including `mcp_servers`), xAI, Bedrock Converse and
Pydantic AI shapes. Function tools are left to the framework's tool hook.
A tool entry of one shape (a function, a Bedrock `toolSpec` or `systemTool`, a
typed entry) that also carries a key another provider reads as a hosted tool
(a Gemini field such as `googleSearch` or `mcpServers`, an MCP `server_url` or
`server_label`, or `systemTool`) raises `TypeError`, as does an entry with
both `systemTool` and `toolSpec`: a provider SDK that copies the keys it knows
would otherwise send a hosted tool that was never decided. A
tool of a shape they do not know is reported by its type name, so a policy
decides it, and without a policy that allows it, it is denied. Summaries
carry no arguments, headers, tokens or URL paths: an MCP server appears by
its host. `publish_hosted_tool_observed` records a hosted tool invocation as
a `tool_call_observed` event with `metadata.hosted_tool` set to `true`.

A plugin whose framework can put hosted tools on a model call sets
`supports_hosted_tools = True` and defines
`async def conformance_hosted_tool_call(self, probe)`, which makes one model
call of `probe.request` through the plugin's own wiring, using
`probe.wrap(handle)` as the run handle, `probe.registered_mcp_servers` as the
registry and `probe.model_client` as the provider client. A plugin that passes
a provider hint to the gate also sets `hosted_tool_provider`. A plugin whose
model call goes through a provider SDK (where `provider_sdk_gate` decides it)
sends it with `probe.provider_sdk_client()`: a real client of the first
supported SDK that is installed (`anthropic`, `openai`, `google-genai`), on a
mock transport, whose `send(request)` posts the request to that provider's
model-call endpoint and whose `client` a framework model class can take. The
probe then reads the request as that SDK's provider, so such a plugin leaves
`hosted_tool_provider` unset. With no supported SDK installed it fails
invariant 19 with a message that names them; it never skips. The probe request
carries request-level hosted tools, so a plugin that gates only
`request["tools"]` fails. Conformance invariant 19 drives that hook and fails a
plugin that calls the model without the gate, or after a refusal, and a
plugin whose hook raises while every hosted tool is allowed. The plugins
whose frameworks can carry hosted tools are listed in
`HOSTED_TOOL_PLUGINS_REQUIRED`; one of them that does not declare support
fails, unless it is still in `HOSTED_TOOL_PLUGINS_PENDING`. That set is
empty from `watchlight-agent-sdk-testing` 0.1.2, and the core tests require it
to be empty from core 0.12.1: every listed plugin decides provider-hosted
tools before a model call, so one that does not declare support fails.
`check_required_hosted_tool_plugin(module)`
runs invariant 19 for one listed plugin on its own (some never call
`run_conformance`); the core tests run it for every listed plugin in the
environment that installs them all, where a plugin that cannot be imported
fails. A plugin whose constructor needs more than `apdp_url` defines a
`conformance_hosted_tool_instance()` classmethod that returns an instance to
drive.

### Deciding on the request the provider SDK sends

A framework sees only part of what its model integration sends. An
integration can add request fields of its own, such as
`ChatAnthropic(mcp_servers=...)`, so a gate placed in the framework can miss
a hosted tool. `watchlight_core.provider_sdk_gate` makes the decision where
the request leaves the process: it wraps, once and at class level, the method
that every request of a supported provider SDK passes through, and reads the
request body the SDK is about to send.

| SDK | Wrapped | Body read |
|---|---|---|
| `anthropic` (from 0.69) | `SyncAPIClient.request`, `AsyncAPIClient.request` | `json_data` merged with `extra_body`, as the SDK merges them |
| `openai` (from 1.109; also xAI through its base URL) | `SyncAPIClient.request`, `AsyncAPIClient.request`; the `connect` of Realtime, Responses WebSocket, Live and its sideband and forks | the same |
| `google-genai` (from 1.53) | `BaseApiClient.request`, `async_request`, `request_streamed`, `async_request_streamed`; Live `connect`; the NextGen base SDK's `do_request` and `do_request_async` | the REST body, with the `extra_body` of the client's and the call's `http_options` merged in as the SDK merges it |

That covers every resource method of those SDKs, including streams, `parse`,
the beta resources and batches. Each request is then treated by its
endpoint. Reads and deletes always pass. A write that matches no row below is
refused, because an API the gate does not know is never assumed to be safe.

Each refusal of a socket API or a NextGen write is recorded on the run as a
value-free `tool_call_observed` event: the provider, the API family and, for
an HTTP request, its method. A client subclass that changes the request
after the gate (its own `_prepare_options` hook or `default_query`) is
operator code and out of scope.

| Endpoint | Treatment |
|---|---|
| Anthropic Messages, count tokens | decided |
| Anthropic Message Batches | each request decided; one refusal refuses the batch |
| OpenAI Chat Completions, Responses, input tokens, Completions | decided |
| OpenAI Responses with `previous_response_id` or `conversation` | refused (the tools of the stored response are not in the request) |
| OpenAI Batches | refused (the requests are in a file, not in the request) |
| OpenAI Assistants, Threads and runs | refused (the tools are stored on the server) |
| OpenAI Realtime, Responses WebSocket, Live (and its sideband and forks), Gemini Live | refused before the socket opens (the tools are set over the socket), whether opened with `with`, `async with` or `enter()`; the OpenAI ones are found in the installed SDK, so a socket API a newer SDK adds is refused too |
| Gemini NextGen APIs (interactions, agents, triggers, environments, webhooks, credentials, voices) | a write (anything but GET or HEAD, or a read with an `X-HTTP-Method-Override` or `X-HTTP-Method` header) is refused (tools and agents run on the server); reads pass |
| Gemini `generateContent`, `streamGenerateContent`, `countTokens`, cached contents | decided |
| Gemini batches | refused |
| Files, uploads, embeddings, moderations, audio, images, vector stores, containers, conversations, cancels | pass (they send no tools) |
| Anthropic Skills API (creating a skill or a version) | pass (a skill runs only when a model call loads it, and each loaded skill is decided) |
| Anything else that writes | refused |

The gate acts only inside a governed context. A plugin marks each run with
`attach_run(handle, run_loop=..., registered_mcp_servers=...)` when the run
opens, and ends it with `detach_run(attachment)`. `attach_run` installs the
wraps, and refuses the run with `GovernanceUnavailable` when a wrap was
replaced. Then:

- In the run's own context, while the run is open, a decided request needs an
  allow for every hosted tool it enables, as `require_hosted_request_allowed`
  makes them. A synchronous request waits on
  `require_hosted_request_allowed_blocking`, deciding on the run's loop, so a
  synchronous call made on that loop's own thread is refused rather than
  deadlocking. A refused API raises `ProviderApiRefused`. Nothing is sent
  after a refusal.
- A task that outlived its run still carries the run's context. It is
  refused every request that binds a tool (a function tool or a hosted tool)
  and every refused API.
- Code with no run in its context, while a governed run is live anywhere in
  the process (a bare thread, a fresh `contextvars.Context`), is refused every
  request that binds a tool, with `UnmarkedToolBindingRefused`, and every
  refused API. The refusal is logged at WARNING with the reason
  `unmarked_tool_binding` and counted (`unmarked_refusals()`); it does not end
  the live run. A request that binds no tool passes. As with the other
  process-wide backstops, an unrelated agent in the same process is refused
  while a governed run is live, so run such agents in a separate process.
- With no governed run live, nothing changes.

A function tool alone needs no decision here: the framework's tool hook
decides each call. The plugins' own framework layer sets the run marker and
checks their entry points; the hosted-tool decision is made here.

A request whose path the HTTP client could rewrite before sending is
refused in a governed context, never normalised. That covers a `.` or `..`
segment, an empty segment, a percent-encoded dot, slash or backslash, or a
backslash: `files/../responses` would be sent to `responses`.

What this gate does not cover. It stops mistakes, not deliberate bypass by
code in the same process:

- a subclass of an SDK client that overrides `request` itself, since the wrap
  is on the SDK's base class;
- code that puts a wrapped method's `__wrapped__` original back after a run
  has opened, since the wraps are checked when a run opens, not on every
  request;
- a model call made without one of these SDKs, such as with raw `httpx` or
  another HTTP client.

For those, route the workload's outbound HTTPS through the Watchlight proxy
(Enterprise). The proxy then decides which hosts the process can reach. On
that route it does not read the request body, so it limits where a request
can go rather than deciding the hosted tools in it.

#### Naming the run on each request

The same wrap names the run for the Watchlight connector. While a process has a run on the connector, every request of a supported provider SDK leaves with the marker of the run acting in its context. Each sub-agent sends its own marker and never its parent's, and runs that share one client stay separate request by request, even on a pooled connection. When a run starts, core routes the process to the connector. It sets every proxy variable to the connector's egress listener and replaces `NO_PROXY` with loopback only, keeping both for the life of the process. A value already set is overwritten, and there's no exclusion list. It then does a real TLS handshake through the listener under each installed provider SDK's own trust, once per process and endpoint, and refuses the run if none passes. If only some pass, it logs a warning naming the SDK and host, and that SDK's requests fail at TLS. Watch for that warning: the matching metric, `wl.egress.handshake_partial_failures`, exports only if your process sets a global OpenTelemetry meter provider. The handshake shows trust reaches a certificate through that endpoint; it doesn't prove the endpoint is the connector. A connector that restarts on a new port refuses runs until the process restarts. Core installs no trust: distribute your CA to the agents as you do any internal CA, and with name constraints make sure they cover your providers' hosts.

A provider SDK client must be built with that route. Each request is refused unless the client's route for that URL is the connector, so a client built at import needs the proxy variables set in the deployment before the process starts. Google's google-auth transport (`Vertex` mTLS) is refused too. google-genai's file upload and download aren't checked and carry no marker: built after the route they reach the connector and are refused, and built before it they go direct.

**Other traffic isn't covered by these checks.** Ordinary tool HTTP in the process, and calls to private non-loopback services, now go to the connector with no marker. They're attributed by the connection report on Linux and refused with a 407 elsewhere. Subprocesses inherit the variables. A client given its own transport, `trust_env=False`, or plain `aiohttp`, which ignores the proxy variables by default, may go direct: for those, your deployment's network policy is what stops direct egress.

The connector removes the marker before it forwards the request. The marker is an opaque value that holds no session id or credential, and only the local listener can redeem it, so a remote host can do nothing with one. It doesn't confine the client: a client set up to bypass the connector sends the marker to wherever it connects. The provider SDK check above refuses that client when its route can be read; for anything else the control is your network policy, not the marker.

If no live run can be named, the request is refused with `EgressRefused` and nothing is sent. That covers a run that has ended, a sub-agent with no egress of its own, and a thread that lost its context. A process on the relay, or with no governed egress, is unchanged.

A deployment puts a plugin on the connector with `WATCHLIGHT_BACKEND=sidecar`, or with `WATCHLIGHT_SIDECAR_SOCKET` or `WATCHLIGHT_SIDECAR_ADDR`. The other Watchlight variables don't select it, so an install with no connector stays where it is. Nothing falls back from the connector to the relay. A sub-agent is refused at spawn if the connector gives it no egress endpoint, and its session is closed.

Other traffic, such as a tool's own HTTP client or an unsupported SDK, has no marker. It falls to the connection report, which the connector honours only on Linux. On any other platform the connector refuses that request with a 407, so such a client stops working there rather than leaving unattributed.

## OpenTelemetry export

Core can export a subset of a governed run's lineage to any OTLP/HTTP receiver:
an OpenTelemetry Collector, an observability backend, or a SIEM that accepts
OTLP. Export is off by default. When it is off, core never imports
OpenTelemetry.

### Install

```bash
pip install 'watchlight-agent-sdk[otlp]'
```

The extra adds `opentelemetry-api`, `opentelemetry-sdk` and
`opentelemetry-exporter-otlp-proto-http`.

### Settings

| Variable | Default | Meaning |
|---|---|---|
| `WL_OTLP_PROFILE` | `off` | `off`, `metrics`, `standard` or `governance` (any case). An unrecognised value is `off`, with a warning. |
| `WL_OTLP_ENDPOINT` | none | Base URL of your OTLP/HTTP receiver, such as `http://otel-collector:4318`. Each signal goes to its standard path under it: `/v1/traces`, `/v1/metrics`, `/v1/logs`. It must start with `http://` or `https://` and have no credentials, query or fragment; a path that ends in a signal path must use lower case. Required when the profile is not `off`. |
| `WL_OTLP_HEADERS` | none | Headers sent with every export, as `key=value,key2=value2`, for example the receiver's API key. A malformed entry is dropped. |
| `WL_OTLP_SAMPLE_RATE` | `1.0` | Trace sampling rate, clamped to 0.0 to 1.0. An invalid number is `1.0`, with a warning. It applies to exported spans only, never to lineage. |
| `WL_OTLP_RESOURCE_ATTRIBUTES` | none | OpenTelemetry resource attributes, as `key=value,key2=value2`, such as `deployment.environment=prod`. Signals carry `service.name=watchlight` unless you set it here. |
| `WL_OTLP_GOVERNANCE_ANOMALY_FLOOR` | `info` | Lowest anomaly severity exported as a log under `governance`: `debug`, `info`, `warn` or `error`. |
| `WL_OTLP_EXPORT_TIMEOUT_SECONDS` | `5` | Bound on one export to the receiver, retries included, clamped to 0.5 to 30. An invalid number is `5`, with a warning. |

A profile other than `off` with no endpoint, or with an endpoint that breaks the
rules above, raises `OtlpConfigurationError`. A
profile other than `off` without the `[otlp]` extra raises `ImportError`. Both
are raised when the Watchlight backend (`ApdpClient`, `InProcessClient` or
`SidecarBackend`) is built, so your process fails at startup, before any run.

### Profiles

Each profile includes everything in the one before it.

| Profile | Exports |
|---|---|
| `off` | Nothing. |
| `metrics` | Counters `wl.authz.requests` (governance decisions on tool and model calls, counted from each call's decision record (an unphased or `started` event), labelled with the decision), `wl.tool.calls` (labelled with the decision), `wl.lineage.events_published` (run lifecycle), `wl.plan.events` (labelled with `plan_kind`) and `wl.quarantine.events` (labelled with `trigger`), and the histogram `wl.tool.duration_ms`. Labels: `tenant_id` (when it is an identifier, else left out), `source` (an identifier, else `other`), `authority_class` (`Constrained`, `Standard`, `Elevated` or `Custodial`, else `other`). See [Metrics](#metrics). |
| `standard` | Metrics, plus spans: `agent.completed` or `agent.failed` as the run's root span and `agent.started` under it, `tool.<action>` for tool calls (no arguments), `api.request` for model and API calls (model name, no prompt), `agent.spawn` for sub-agents, `policy.decision` for policy decisions (`wl.policy.action`, `wl.policy.resource`, `wl.policy.decision`; never the reason), and `agent.quarantine` for a quarantined run. `wl.tool.decision` and `wl.policy.decision` are `Allow`, `Deny`, `needs_approval` or `none` (matching ignores case and `_`); any other value is `none`. An `agent.failed` span carries `wl.error.code` (the error type when it is an identifier of letters, digits, `_`, `.`, `:`, `-`, up to 128 characters, else `unknown_error`) and the fixed status description `execution_failed`, never the error text. A plan and the run's intent are exported too (see below). Each span carries `wl.execution_id`, `wl.agent_id`, `wl.session_id` and `wl.tenant_id` where the event has them and they are identifiers (see below). A resource, an API path, a principal or a model name is exported only when it is printable ASCII with no space, up to 512 characters. A run's spans form one trace (see [Trace shape](#trace-shape)). |
| `governance` | Standard, plus a log record for each customer-visible anomaly at or above `WL_OTLP_GOVERNANCE_ANOMALY_FLOOR`, such as the use of a revoked or expired token, a tenant mismatch, a goal drift or a quarantined run. Only the known anomaly kinds listed below become a log; any other event type does not. A log's body is its event type (never a description), and its severity is one of `debug`, `info`, `low`, `warn`, `warning`, `high`, `error`, `critical` or `fatal`; any other value becomes the kind's default. |

Plan, intent, quarantine and anomaly logs carry only these attributes, plus the run attributes every span carries (`wl.execution_id`, `wl.parent_execution_id`, `wl.agent_id`, `wl.session_id`, `wl.tenant_id`, `wl.source`, `wl.authority_class`, where the event has them). Each run attribute is exported only when it is an identifier (letters, digits, `_`, `.`, `:`, `@`, `/`, `-`, up to 128 characters); any other value is left out, never cut. `wl.goal_id` is exported only when it looks like an identifier (letters, digits, `_`, `.`, `:`, `-`, up to 128 characters):

| Event | Signal | Attributes | Profile |
|---|---|---|---|
| `plan_observed` (exported when it reaches the exporter: through the run handle, or through a plugin's handler or emitter that was passed `otlp_exporter=`) | A zero-length `plan.observed` span under the run's root | `wl.plan.kind` (`upfront`, `incremental`, `inferred`, else `unknown`), `wl.plan.tool_count` (the plan's true count), `wl.plan.tools` (at most 32 valid names, each at most 64 characters, duplicates removed), `wl.plan.tools_truncated` | `standard` and up |
| Intent on `execution_started` | Attributes on the `agent.started` span | `wl.intent.category` (a built-in category, `custom` for a custom one, else `unknown`), `wl.intent.provenance` (`declared`, `plugin_derived`, `proxy_inferred`, `absent`, else `unknown`), `wl.goal_id` | `standard` and up |
| `execution_quarantined` | Span `agent.quarantine` with status ERROR, and a log under `governance` (body `execution_quarantined`, severity `high`, subject to the floor) | `wl.quarantine.trigger` (`anomaly_model` when a model flagged the run, else `policy`), `wl.quarantine.severity` (`high`); the log also carries the fixed `wl.anomaly.kind` (`execution_quarantined`) and `wl.anomaly.severity` (`high`) | span `standard` and up, log `governance` |
| A customer-visible anomaly: `token.revoked_use_attempt`, `token.expired_use_attempt`, `token.tenant_mismatch`, `token.cross_tenant_session`, `token.geo_shift`, `agent.goal_drift`, `agent.behavior_outlier`, `agent.subagent_intent_drift` or `agent.plan_act_mismatch` (no other kind) | A log under `governance` (body: the event type; severity: a known level, else the kind's default; subject to the floor) | `wl.anomaly.kind`, `wl.anomaly.severity`, and each only when well-formed: `wl.anomaly.credential_id` (letters, digits, `_`, `.`, `:`, `-`, up to 128 characters), `wl.anomaly.credential_kind` (`plugin` or `service`), `wl.anomaly.asn` and `wl.anomaly.prior_asn` (an integer from 0 to 4294967295), `wl.anomaly.failure_count` (an integer from 0 to 4294967295), on `token.` kinds only. A value that fails its check is dropped. An `agent.` log carries only `wl.anomaly.kind`, `wl.anomaly.severity` and the run attributes, never a score, threshold, feature, goal hash or plan. Never the client IP, the user agent, the ASN's organisation or a description | `governance` |

### Trace shape

- **One trace per run.** The trace id and the root span id are derived from the
  run's `execution_id` (a SHA-256 hash), and every other span id from its
  event's `event_id`. Any process, any batch and any export order gives the
  same ids, so spans exported by two processes join one trace, and
  `WL_OTLP_SAMPLE_RATE` keeps or drops a whole run.
- **The root spans the run.** The run's terminal event is its root span:
  `agent.completed` or `agent.failed`. It ends at the event's time and starts
  the run's `duration_ms` before it (at most 7 days).
- **Everything else is under the root.** `agent.started` (with the intent
  attributes), `tool.<action>`, `api.request`, `agent.spawn`, `plan.observed`,
  `policy.decision` and `agent.quarantine` are children of the root. Each ends
  at its event's time. A tool or model span starts the event's
  `payload.duration_ms` before that when the plugin sets it; the others have no
  length. `watchlight-langchain` records its tool and model calls before they
  run, with no duration, so its tool and model spans are under the root and
  have no length.
- **One record per tool call.** A plugin that publishes a tool call in two
  halves marks them with `metadata.phase`: the `started` half makes no span,
  and the `completed` half (or an event with no phase) is the call's one span.
  The rule for plugins: a call the plugin lets run is recorded `started`, then
  `completed` when it returns or raises; a cancelled call keeps only its
  `started` record; a call recorded once because it was refused is unphased.
  `watchlight-adk` 0.4.5 and later and `watchlight-msaf` 0.1.2 and later
  record every tool call, an allowed one included, as one unphased record.
  `watchlight-langgraph` marks its halves from 0.6.0; before that, each of its
  tool calls shows as two spans and counts twice in `wl.tool.calls`.
- **Sub-agents.** A sub-agent's run is its own trace. Its root and its
  `agent.started` link to the parent run's root span.
- **No made-up root.** A run whose terminal event never arrives (a crash, a
  kill, a lost event) has no root span; its spans still share the trace id,
  and your trace viewer shows the root as missing. A second terminal event of
  a run is a zero-length child with its own name. Each exporter remembers the
  last 4,096 runs whose root it exported; past that, a run can get a second
  root.
- **Never inside your spans.** No exported span is ever the current span, and
  none is parented to a span your process has open or adds events to it.
- **Logs.** A quarantine log carries the trace id and span id of its
  `agent.quarantine` span, and an anomaly log those of its run's root.

### Metrics

- `wl.authz.requests`: governance decisions on tool and model calls,
  counted from each call's decision record (an unphased or `started`
  event). That is a tool call's `payload.decision` or a model call's
  `metadata.decision`, when it is `Allow`, `Deny` or `needs_approval`.
  A decision that requires approval is counted with the `needs_approval`
  label. A later resolution of the approval (`Allow` or `Deny`) is counted
  again, because two decisions happened. A `completed` record is not counted.
  A `policy_decision_made` event is a `policy.decision` span, not a count.
- Runs of `watchlight-langchain`, `watchlight-langgraph` 0.6.0 and later,
  `watchlight-strands`, `watchlight-claude-agent`, `watchlight-pydantic-ai`,
  `watchlight-deepagents` and `watchlight-bedrock` feed `wl.authz.requests`.
  `watchlight-adk` 0.4.5 and later feeds it when you pass `otlp_exporter=`
  (including its hosted-tool and provider-API refusals), and
  `watchlight-msaf` 0.1.2 and later when your code exports its events. Each
  writes one unphased record per tool call.
- `wl.tool.calls` counts each tool call once (its `started` half is not
  counted), and `wl.tool.duration_ms` records the call's duration when the
  plugin sets one.
- The `decision` label is `Allow`, `Deny`, `needs_approval` or `none`
  (matching ignores case and `_`, so `NeedsApproval` is `needs_approval`);
  any other value is `none`, and a call with no decision is `none`.
- The `source` label is the event's `metadata.source` when it is an
  identifier, else `other`; the `authority_class` label is `Constrained`,
  `Standard`, `Elevated` or `Custodial`, else `other` (and the span
  attribute `wl.authority_class` is left out). The `source` label is bounded
  in length, not in the number of values: a plugin must set a fixed source
  string (such as `myframework.callback`), never a per-run or per-call value.
- A number (`wl.execution.duration_ms`, `wl.execution.actions_taken`,
  `wl.execution.actions_denied`, `wl.tool.duration_ms` and the
  `wl.tool.duration_ms` histogram) is exported only when it is an integer, or
  a finite number, from 0 to 2^63-1; any other value is left out, and the
  rest of the event is still exported.
- `wl.authz.duration_ms` is registered but never recorded: no event carries
  the decision's latency.

### What is never exported

Whatever the profile, every event is redacted before any signal is built from
it. These never leave the process by OTLP:

- prompts, messages and tool arguments (`tool_args`, `tool_input`,
  `input_summary`, `prompt_summary`, `prompts`, `messages`, `input_str`);
- an intent's objective, a custom intent category's name, a plan's rationale,
  an outcome and free-form logs;
- a quarantine's reason, policy, anomaly score, threshold and contributing
  features;
- a failed run's error text and a policy decision's reason;
- an anomaly's client IP, user agent, ASN organisation and description;
- drift and baseline statistics, and the numeric blast-radius score (only its
  `authority_class` label is exported);
- policy internals: the policies evaluated or matched, the determining policy
  and the evaluation time;
- credential internals, and the anomalies `token.failed_auth.repeated`,
  `token.kind_mismatch` and `baseline.integrity_violation`.

### Turn it on from the environment

```bash
export WL_OTLP_PROFILE=standard
export WL_OTLP_ENDPOINT=https://otel-collector.example.com:4318
export WL_OTLP_HEADERS="x-api-key=<your receiver key>"
```

Nothing changes in your code. Each run handle uses one exporter per process,
built from these variables, and exports what the handle publishes: the run's
`execution_started`, `execution_completed` or `execution_failed`, the
observations you publish with `publish_observation`, and quarantine events.

Some plugins also publish events of their own, outside the run handle, such
as plans, tool spans and a sub-agent's start and end. Whether those events
are exported depends on the plugin. This table covers every plugin in this
repository:

| Plugin | Its own events |
|---|---|
| `watchlight-langgraph` 0.6.0 or later | Exported from the environment. With no `otlp_exporter=`, the callback handler uses the run's exporter, which is built from `WL_OTLP_*`. |
| `watchlight-langchain` 0.2.0 or later | Exported from the environment. With no `otlp_exporter=`, its events use the exporter built from `WL_OTLP_*`. |
| `watchlight-adk` | Exported only when you pass `otlp_exporter=`. Its `LineageEmitter` does not read the environment. |
| `watchlight-bedrock` | The trace events it publishes are exported only when you pass `otlp_exporter=`. The `execution_started` it publishes with the run's declared intent is never exported. |
| `watchlight-deepagents` | A sub-agent's start and end are never exported. They go straight to the backend, and the plugin takes no `otlp_exporter=`. Its tool and model events go through the run handle, so they are exported. |
| `watchlight-pydantic-ai` | A sub-agent's start, completion and failure are never exported, for the same reason. |
| `watchlight-claude-agent` | A sub-agent's own events (its start and its tool calls) are never exported, for the same reason. The root run's tool events go through the run handle, so they are exported. |
| `watchlight-strands` | None of its own: everything it records goes through the run handle. |
| `watchlight-msaf` | None of its own: it translates events, and your code publishes them (see its README). |

For ADK and Bedrock, pass the exporter explicitly (see below). In every plugin,
the events the run handle publishes, such as the run's start and end, are
exported from the environment.

When the variables cannot be used and the backend did not check them when it
was built (a custom backend), the first run logs an error and the process
exports nothing; later runs skip the build and log at debug.

### Pass an exporter explicitly

```python
# A fragment: `receiver_key` is your receiver's key, read from your secret
# store (never written in code), and `plugin` is your Watchlight plugin.
from watchlight_core import OtlpConfig, OtlpProfile, WatchlightOtlpExporter

exporter = WatchlightOtlpExporter(
    OtlpConfig(
        profile=OtlpProfile.STANDARD,
        endpoint="https://otel-collector.example.com:4318",
        headers={"x-api-key": receiver_key},
        resource_attributes={"deployment.environment": "prod"},
    )
)
plugin.otlp_exporter = exporter  # or the plugin's otlp_exporter= argument
```

A plugin that takes `otlp_exporter=` hands it to core. With no exporter on the
plugin, core uses `WatchlightOtlpExporter.from_env()`. A run handle's
`otlp_exporter()` returns the exporter the run uses (or `None`) and never
raises, so a plugin's callback handler can share it. One exporter remembers
the `event_id` of the last 4,096 events it exported, so an event that reaches
it by two paths (the plugin's and the run handle's) is exported once.

### Sending to a SIEM or another receiver

Any receiver that accepts OTLP over HTTP (protobuf) works: point
`WL_OTLP_ENDPOINT` at it, or at a collector that forwards to it. Put the
receiver's key or token in `WL_OTLP_HEADERS` (or `OtlpConfig.headers`). Header
values are sent only to the endpoint. They are never logged and are left out of
the config's `repr`. Use `https://` for any receiver that is not on the same
host. Never put a credential in the endpoint URL: OpenTelemetry's own warnings
log that URL when an export fails, and core refuses a URL with a user name or
password in it.

### What export does and does not promise

- **Forks.** A process forked while a flush is in flight starts with no flush
  in flight and no cool-down; it flushes its own copy of the buffers.

- **Self-reported.** These signals are telemetry the agent's own process
  reports. With Watchlight Enterprise, the server's lineage is the
  authoritative record. In the Developer Edition the record is
  `.watchlight/audit.jsonl`, which is not signed. Use OTLP for dashboards and
  alerts, and the lineage for audit.
- **Only what was accepted.** An event is exported only after the backend
  accepted it. An event the backend refuses when it is published is never
  exported. An event that `ApdpClient` queued for background delivery is
  exported when it is queued, even if the server later refuses it. With
  `SidecarBackend`, a batch the connector accepted only in part exports
  nothing. A policy Deny is an accepted event, so it is exported.
- **Best effort.** An export failure is logged at debug and dropped. It never
  changes an authorization decision, a publish result or lineage, and a
  receiver that is down never fails a run. When a run closes, core flushes the
  exporter for at most two seconds, with at most one flush in flight. When
  that flush fails or runs out of time (the receiver is down or does not
  answer), later closes skip the flush for a cool-down of 30 seconds that
  doubles up to 5 minutes, or until the flush in flight succeeds; so while
  the receiver is down, the first close may wait up to two seconds and later
  closes do not wait. A close's outcome never changes.
- **Built when the run starts.** The exporter a run uses is resolved when
  the run starts, before its first event. When the process's environment
  exporter is not yet built (a backend other than the built-in three, which
  build it when they are constructed), it is built on a worker thread, not on
  the event loop.

## Limits

### What is and is not enforced

Every decision is made by the backend, never in this package. The SDK shapes
the request, sends it and gives your code the answer.

Enforced:

- `authorize` answers `Allow` or `Deny`. With `ApdpClient`, anything that is
  not a well-formed decision from the server is a `Deny`: a connection error,
  a timeout, an HTTP error status, a body that is not JSON, or a response the
  SDK does not recognise.
- A run-ending decision (quarantine, terminate, sever, revoke) raises its own
  error, listed under [Errors](#errors).
- A sub-agent spawn that the backend refuses raises, so your code gets no run
  handle for the child.
- `ApdpClient` refuses a plain `http://` server URL to a host that is not
  loopback, when it is built, with `InsecureChannelError`.
  `WATCHLIGHT_APDP_ALLOW_PLAINTEXT=true` turns that check off; use it only on
  a private link that does not leave the node.

Not enforced:

- The SDK does not stop code that never asks. An action is governed only where
  your code, or a framework plugin, asks for a decision before it acts and
  honours a `Deny`.
- A failed lineage report never stops the run. `publish_events` returns
  `False` and logs the failure. See
  [Lineage delivery and retries](#lineage-delivery-and-retries) for the one
  event that `authorize` waits for.
- With `InProcessClient`, lineage is the local file `.watchlight/audit.jsonl`.
  Nothing is sent to a server.
- `InProcessClient` refuses what needs Enterprise: `application_id`, a
  declared root run and `subject_token`.
- The provider SDK gate and the connector route have limits of their own.
  They are listed where those features are described, under
  [Provider-hosted tools](#provider-hosted-tools).

## Learn more

- **Documentation:** https://docs.watchlight.ai/de
- **Developer Edition** and **Enterprise:** https://watchlight.ai

## License

Apache-2.0.

## Trademarks

LangGraph, Google ADK, Amazon Bedrock, Microsoft Agent Framework, Pydantic AI,
Anthropic, OpenAI, Gemini, xAI and other product names in this README belong
to their respective owners. They are used only to describe compatibility.
This SDK is not affiliated with, endorsed by or sponsored by them.
