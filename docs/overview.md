# Watchlight Developer Edition

**Govern an AI agent in five minutes. One install, zero infrastructure, same API
as production.**

```bash
pip install watchlight        # Python 3.9+, prebuilt wheels
npm install @watchlight/sdk   # Node 22+, the compiled engine comes with it
```

Watchlight puts a policy decision point in front of every action your agents
take. It authorizes each tool call and records a value-free audit trail.

The Developer Edition runs the real authorization engine **in-process**: no
server, no database, no signup. When it says `Deny`, it denies for the same
reasons production does.

```python
from watchlight import govern, configure_default, Denied

configure_default(agent="research-agent")   # the name on every record

# Permit ONLY "research". Fail-closed: everything else is denied.
govern.allow('permit(principal, action == Action::"research", resource);')

@govern.tool(intent="research")
def web_search(query: str) -> str:
    return f"results for: {query}"

@govern.tool(intent="transfer")           # governed, but no policy permits it
def transfer_funds(to: str, amount: int) -> str:
    return f"sent ${amount} to {to}"      # never runs — denied first

web_search("watchlight docs")             # ALLOW → the body runs
transfer_funds("mallory", 1000)           # DENY  → raises Denied, before the body
```

**That `DENY` is the product.** The `transfer_funds` body never ran, and the
decision is already on disk in `.watchlight/audit.jsonl`.

→ **[Quickstart](quickstart.md)**: the full program, its output, and the live
console.

## What you can govern

| | Python | Node: `npm install @watchlight/sdk` |
|---|---|---|
| **A tool you wrote** | `pip install watchlight` → `@govern.tool(intent=…)` | `govern.tool(fn, { intent })` |
| **A framework agent** | a framework plugin, for example `pip install watchlight-langchain "watchlight-engine>=0.2.5,<0.3"` (see [add Watchlight to an agent you already have](integrations.md)) | `governedHooks()` for the Claude Agent SDK, `governTool()` for LangChain / LangGraph.js |
| **An MCP server** | `pip install 'watchlight[mcp]'`: a [policy enforcement point](mcp-server.md) in front of any MCP server | point any MCP client at that same PEP |
| **Your own app** | `govern.authorize(…)` | `await govern.authorize({…})` |

Each framework plugin is its own package: `watchlight-langchain`,
`watchlight-langgraph`, `watchlight-deepagents`, `watchlight-pydantic-ai`,
`watchlight-claude-agent`, `watchlight-adk`, `watchlight-strands`,
`watchlight-bedrock`, and `watchlight-msaf` (lineage only, no enforcement).
Install the one you need next to `watchlight`; the
[README](../README.md#framework-plugins) lists what each one covers. `pip install "watchlight[all]"` installs what the docs examples
use, but it pins an older SDK, so install the plugins on their own, not
alongside it. On the Node lane `@watchlight/sdk` is the only install you need;
see [TypeScript / Node](typescript.md).

Both lanes write `.watchlight/audit.jsonl`, and `watchlight dev` tails it:

```bash
watchlight dev            # → http://127.0.0.1:7000
```

## Who is acting, and on whose behalf

A governed call answers separate questions, and that is what separates a
policy from an `if`.

| Question | Where it goes |
|---|---|
| On whose behalf does this run? | `principal`, the subject, e.g. `User::"db:4412"` |
| Which runtime is acting? | `context.actor`, set by the SDK from the agent name |
| Through whose delegation? | `context.actor_chain` |
| Under what narrowed authority? | `govern.scope(tools=[...])` |

The SDK sets `context.actor` itself and refuses a caller-supplied value that
disagrees, so a policy can trust it. → [The identity model](identity-model.md)

## A note on identity

The Developer Edition authorizes the principal you **assert**: the `agent` you
construct the governor with, or the `Watchlight-Agent-Id` header on a governed
MCP request. It does not cryptographically *prove* the caller. On your own
machine, running both sides, that is the right trade.

Bind any non-loopback listener behind something that authenticates the caller,
such as a reverse proxy doing mTLS or OIDC. Enterprise attests identity with
OIDC and mTLS, and your policies stay the same.

## The license

The SDKs, the CLI and `watchlight dev`, scope attenuation, the framework
plugins, the MCP PEP's transport layer and every example are open and
Apache-2.0. Policies are standard [Cedar](https://www.cedarpolicy.com/).

The decision engine ships compiled (`watchlight-engine`, `@watchlight/engine`
and the `watchlight-mcp` runtime) under the Watchlight Developer Edition
license. It is **free to use, including in production and commercially**. A
commercial license is needed only to re-offer the engine itself as a hosted
authorization service. To govern agents across a fleet from one control plane,
contact [sales@watchlight.ai](mailto:sales@watchlight.ai) about Enterprise.

## Where to go next

- **[Quickstart](quickstart.md)**: your first `ALLOW` / `DENY`.
- **[Using the governor](using-the-governor.md)**: where the governor goes in a
  request handler, a worker, a test.
- **[How policy works](policies.md)**: the Cedar model, in five minutes.
- **[Add Watchlight to an agent you already have](integrations.md)**: a
  runnable program for each framework plugin, and the MCP PEP.
- **[Developer Edition and Enterprise](editions.md)**: what the control plane
  adds, and when to reach for it.
