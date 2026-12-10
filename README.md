# Watchlight — Developer Edition

Deterministic, fail-closed authorization, delegation limits and a value-free audit trail for AI agents: every tool call is decided by your Cedar policies before it runs, in-process, with zero infrastructure.

<p align="center">
  <a href="https://www.watchlight.ai">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/watchlight-ai-beacon/watchlight-de/main/.github/assets/watchlight-logo-white.svg" />
      <img alt="Watchlight" src="https://raw.githubusercontent.com/watchlight-ai-beacon/watchlight-de/main/.github/assets/watchlight-logo-dark.svg" width="340" />
    </picture>
  </a>
</p>

<p align="center"><b>Govern an AI agent in five minutes. One install, zero infrastructure, same API as production.</b></p>

<p align="center">
  <a href="https://pypi.org/project/watchlight/"><img alt="PyPI" src="https://img.shields.io/pypi/v/watchlight?color=fbbf24&amp;label=watchlight" /></a>
  <a href="https://pypi.org/project/watchlight/"><img alt="Python 3.9+" src="https://img.shields.io/badge/python-3.9%2B-fbbf24" /></a>
  <a href="https://www.npmjs.com/package/@watchlight/sdk"><img alt="npm" src="https://img.shields.io/npm/v/@watchlight/sdk?color=fbbf24&amp;label=%40watchlight%2Fsdk" /></a>
  <a href="https://www.npmjs.com/package/@watchlight/sdk"><img alt="Node 22+" src="https://img.shields.io/badge/node-22%2B-fbbf24" /></a>
  <a href="LICENSE"><img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue" /></a>
  <a href="docs/README.md"><img alt="Docs" src="https://img.shields.io/badge/docs-docs%2F-fbbf24" /></a>
</p>

Watchlight authorizes every action an AI agent takes against your
[Cedar](https://www.cedarpolicy.com/) policies, before it runs, and records a
value-free audit trail. The **Developer Edition** runs the engine in-process:
no server, no database, no account, and the same API as production.

```bash
pip install watchlight        # Python 3.9+, prebuilt wheels
npm install @watchlight/sdk   # Node 22+, the compiled engine comes with it
```

## Quickstart: govern your own tools

**Python** — save as `agent.py`, run `python agent.py`:

```python
from watchlight import govern, configure_default, Denied

configure_default(agent="research-agent")                # the name on every record

# Permit ONLY "research". Fail-closed: everything else is denied.
govern.allow('permit(principal, action == Action::"research", resource);')

@govern.tool(intent="research")
def web_search(query: str) -> str:
    return f"results for: {query}"

@govern.tool(intent="transfer")           # governed, but no policy permits it
def transfer_funds(to: str, amount: int) -> str:
    return f"sent ${amount} to {to}"      # never runs — denied first

print(web_search("watchlight docs"))      # ALLOW → the body runs
try:
    transfer_funds("mallory", 1000)       # DENY → refused before the body runs
except Denied as e:
    print(e)                              # report it; never retry the call another way
```

**Node** — the same program in JavaScript. Save it as `agent.mjs` in a project
where you ran `npm install @watchlight/sdk`, and run `node agent.mjs`:

```js
import { govern, configureDefault, Denied } from "@watchlight/sdk";

configureDefault({ agent: "research-agent" });

govern.allow('permit(principal, action == Action::"research", resource);');

async function webSearch(query) { return `results for: ${query}`; }
async function transferFunds(to, amount) { return `sent $${amount} to ${to}`; }

const search   = govern.tool(webSearch,     { intent: "research" });
const transfer = govern.tool(transferFunds, { intent: "transfer" });   // nothing permits it

console.log(await search("watchlight docs"));   // ALLOW → the body runs
try {
  await transfer("mallory", 1000);              // DENY → refused before the body runs
} catch (e) {
  if (e instanceof Denied) console.log(e.message);   // report it; never retry the call another way
  else throw e;
}
```

The TypeScript version, with type annotations, is in the
[quickstart](docs/quickstart.md#2-govern-a-tool).

Both lanes make the same decisions. The Python program prints:

```text
watchlight: governing 'research-agent' (dev mode, in-process engine)
watchlight: ALLOW  research  tool/web_search
results for: watchlight docs
watchlight: DENY   transfer  tool/transfer_funds     not authorized
watchlight denied intent 'transfer' on tool/transfer_funds: not authorized
```

The Node program names each tool after its function, so its resources are
`tool/webSearch` and `tool/transferFunds`:

```text
watchlight: governing 'research-agent' (dev mode, in-process engine)
watchlight: ALLOW  research  tool/webSearch
results for: watchlight docs
watchlight: DENY   transfer  tool/transferFunds     not authorized
watchlight denied intent 'transfer' on tool/transferFunds: not authorized
```

The denied body never ran, and the decision is already in
`.watchlight/audit.jsonl`, the [audit trail](docs/glossary.md#terms). Both
lanes also print a one-time note on stderr that no audit sink is configured.

## Govern an MCP server you didn't write

The MCP [policy enforcement point](docs/glossary.md#terms) (PEP) sits in front of any MCP server and
decides every `tools/call` before the server sees it. Neither the server nor
the client changes, apart from one header on the client.

```bash
pip install 'watchlight[mcp]'
```

```python
# pep.py — run it, then point your MCP client at http://127.0.0.1:9700/mcp
import watchlight_mcp

watchlight_mcp.serve(
    listen_addr="127.0.0.1:9700",
    upstream_url="http://localhost:3000/mcp",   # https works too; a private CA goes in upstream_ca=
    upstream_server="github",
    policy_files=["mcp.policy.json"],
    audit_path=".watchlight/audit.jsonl",       # watchlight dev tails this
)
```

A denied call never reaches the server. The client names itself with a
`Watchlight-Agent-Id` header, and a call without one is refused. Keep the
listener on loopback (see [identity](#identity)). `serve_stdio(...)` does the
same for a local stdio server, which takes its identity from `agent_id=` at
start-up. The runnable example is
[`examples/governed_mcp_server.py`](examples/governed_mcp_server.py).

## Framework plugins

Each plugin governs an agent built on one framework from inside the agent
process. Each enforcing plugin decides every call it covers by policy before
the call runs, and refuses anything unclear. Every enforcing plugin runs on the
in-process Developer Edition engine, and the same code runs against Watchlight
Enterprise.

| Framework | Package | Notes |
|---|---|---|
| LangChain v1 (`create_agent`) | [`watchlight-langchain`](integrations/plugins/python/watchlight-langchain/) | Tool calls and model calls |
| LangGraph | [`watchlight-langgraph`](integrations/plugins/python/watchlight-langgraph/) | Every `ToolNode` tool while a governed run is open |
| DeepAgents | [`watchlight-deepagents`](integrations/plugins/python/watchlight-deepagents/) | Tool calls, filesystem calls, sub-agent spawns |
| Pydantic AI | [`watchlight-pydantic-ai`](integrations/plugins/python/watchlight-pydantic-ai/) | Wrapped tools, runs and nested runs |
| Claude Agent SDK | [`watchlight-claude-agent`](integrations/plugins/python/watchlight-claude-agent/) | Tool calls and sub-agent spawns |
| Google ADK | [`watchlight-adk`](integrations/plugins/python/watchlight-adk/) | Tool calls, model turns, built-in tools, sub-agents |
| Strands Agents | [`watchlight-strands`](integrations/plugins/python/watchlight-strands/) | Python, MCP and agent tools |
| AWS Bedrock | [`watchlight-bedrock`](integrations/plugins/python/watchlight-bedrock/) | Runtime clients, Bedrock Agents, action-group Lambdas |
| Microsoft Agent Framework | [`watchlight-msaf`](integrations/plugins/python/watchlight-msaf/) | Lineage only, no enforcement |

Install a plugin with the engine, for example
`pip install watchlight-langchain "watchlight-engine>=0.2.5,<0.3"`.
[Add Watchlight to an agent you already have](docs/integrations.md) has a
complete program for each plugin, with an allowed and a denied call. Each
plugin's README covers its quickstart and its limits. The plugins are
independent integrations, not affiliated with the framework vendors.

On Node, `@watchlight/sdk` provides `governedHooks()` for the Claude Agent SDK
and `governTool()` for LangChain and LangGraph.js.

## What else you can govern

| | Python | Node |
|---|---|---|
| **A tool you wrote** | `watchlight` → `@govern.tool(intent=…)` | `@watchlight/sdk` → `govern.tool(fn, { intent })` |
| **Your own app** | `govern.authorize(…)`, or `watchlight-agent-sdk` (imports as `watchlight_core`) for sessions, preflight and local lineage | `await govern.authorize({…})` |

`pip install "watchlight[all]>=0.15.1"` installs what the docs examples use: the
current releases of `watchlight-agent-sdk` (0.12), the LangGraph, Pydantic AI,
Claude Agent SDK and DeepAgents plugins, and the MCP PEP. It needs Python 3.11
or later. The plugins it does not include install on their own, alongside it.
Both lanes write `.watchlight/audit.jsonl`, and `watchlight dev` shows it at
`http://localhost:7000`.

## Who is acting, and for whom

A policy sees two identities: the runtime that acts (the agent) and the subject
it acts for.

```cedar
// this runtime may book for any user
permit(principal is User, action == Action::"book", resource)
when { context.actor == "flight-booker" };
```

| Question | Where it goes |
|---|---|
| On whose behalf? | `principal`, e.g. `User::"db:4412"` |
| Which runtime? | `context.actor`, set by the SDK from the agent name |
| Through whose delegation? | `context.actor_chain` |
| Under what narrowed authority? | `govern.scope(tools=[...])` |

The SDK sets `context.actor` itself and refuses a caller-supplied value that
disagrees, so a policy can rely on it. A scope token that carries a narrowed
scope to another process is HMAC-signed, so it holds integrity only within one
trust domain (see [the signing secret](docs/signing-secret.md)).

## Identity

The Developer Edition authorizes the principal you **assert**: the `agent` name,
or the `Watchlight-Agent-Id` header on an MCP request. It does not prove the
caller. Put any non-loopback listener behind something that authenticates the
caller, such as a reverse proxy doing mTLS or OIDC. Enterprise attests identity
with OIDC and mTLS, and your policies stay the same.

## Where to go next

- [Documentation index](docs/README.md): every page, and when to read it.
- [Running Watchlight in CI](docs/ci.md): `watchlight test --ci` runs your
  policy suites, finds the tools your code defines, reports which are
  governed, and writes an evidence file and a JUnit report.
- For coding agents: the [integration guide](docs/agents/integrate.md), the
  [API reference](docs/agents/reference.md), [skills](skills/), tested
  [recipes](examples/recipes/README.md) for every framework, and
  [`llms.txt`](llms.txt).
- [`examples/`](examples/): runnable programs. Start with
  [`governed_research_agent.py`](examples/governed_research_agent.py) or
  [`ts/examples/agent.mjs`](ts/examples/agent.mjs).
- [`examples/patterns/`](examples/patterns/): policy recipes for spending money,
  deleting things, messaging the outside world and stopping a runaway agent.
- [Watchlight AI Enclave](https://github.com/watchlight-ai-beacon/watchlight-enclave):
  run an unattended agent in CI behind a recording guard, with a verifiable
  evidence bundle.
- [Enterprise Agentic IAM Reference Architecture](https://github.com/watchlight-ai-beacon/agentic-iam-reference-architecture):
  a vendor-neutral working draft on extending existing IAM, PAM and IGA to
  govern AI agents: agent identity, effective authority per run, delegation,
  and the evidence that shows the controls worked.

## Developer Edition and Enterprise

The Developer Edition keeps every control that fits in one process: fail-closed
decisions, delegation attenuation, explicit scopes and a value-free audit trail.
Enterprise points the same code at a control plane and adds the controls that
need state outside your process. [Editions](docs/editions.md) says what each row
means; the table is generated from [`docs/editions.yaml`](docs/editions.yaml).

<!-- editions:start -->
<!-- Generated from docs/editions.yaml by scripts/gen_editions.py. Edit the YAML and re-run the script; do not edit this table by hand. -->

| Capability | Developer Edition | Enterprise |
|---|---|---|
| Framework integration | Included | Included |
| Local, in-process authorization | In-process (decided inside your process, with no server to run) | Included |
| Cedar policies | Included | Included |
| Delegation attenuation | Included | Included |
| Human approval tokens | Included | Included |
| Policy unit testing | Included | Included |
| Local, value-free audit records | Included | Included |
| MCP policy enforcement point | Included | Included |
| OpenTelemetry export | Included | Included |
| Sanitization and screening | Included | Included |
| Quotas and counters | Included | Included |
| Centralized policy management | Not included | Included |
| Network egress enforcement proxy | Not included | Included |
| Credential brokering | Not included | Included |
| Fleet-wide revocation | Not included | Included |
| Runtime quarantine | Not included | Included |
| Delegation subtree containment | Not included | Included |
| Behavioral drift detection | Not included | Included |
| Hash-chained, signed audit log with verification | Not included | Included |
| Signed run-lifecycle lineage | Not included | Included |
| Workload identity | Not included | Included |
| Centralized approval queue | Not included | Included |
| Agent and MCP discovery and registry | Not included | Included |
| Multi-tenant RBAC and SSO | Not included | Included |
| Enterprise support and SLAs | Not included | Included |

<!-- editions:end -->

In the Developer Edition a containment policy (quarantine, terminate, sever,
revoke) denies the call, but the containment action itself does not fire; see
[enforcement effects](docs/enforcement-effects.md).

→ [watchlight.ai/platform](https://www.watchlight.ai/platform) ·
[sales@watchlight.ai](mailto:sales@watchlight.ai?subject=Watchlight%20Enterprise)

## License

The SDKs, CLI, `watchlight dev` dashboard, framework plugins, the MCP PEP's
transport layer and the examples are Apache-2.0. Policies are standard
[Cedar](https://www.cedarpolicy.com/). The decision engine (`watchlight-engine`,
`@watchlight/engine` and the `watchlight-mcp` runtime) ships compiled under the Watchlight Developer
Edition license. It is free to use, including in production and commercially.
A commercial license is needed only to re-offer the engine itself as a hosted
authorization service.
