# Quickstart

You put a real, fail-closed `ALLOW` / `DENY` in front of an agent's tools, with
zero infrastructure, in about five minutes.

## 1. Install

```bash
python -m venv .venv && source .venv/bin/activate
pip install watchlight
```

Prebuilt wheels cover Linux (x86_64, aarch64), macOS (Apple Silicon, Intel)
and Windows (x86_64) on CPython 3.9+, so you need no Rust toolchain. On Node
22+, `npm install @watchlight/sdk` gives you the same engine and the same
decisions; see [TypeScript / Node](typescript.md).

## 2. Govern a tool

Save as `agent.py` and run `python agent.py`:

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

```text
watchlight: governing 'research-agent' (dev mode, in-process engine)
watchlight: ALLOW  research  tool/web_search
results for: watchlight docs
watchlight: DENY   transfer  tool/transfer_funds     not authorized
watchlight denied intent 'transfer' on tool/transfer_funds: not authorized
```

It also prints a one-time note that no audit sink is configured: the default
governor writes only to the local audit file until you pass
`configure_default(audit_sink=...)`.

**TypeScript / Node.** The same program, with the same policy. Save it as
`agent.mts` in a project where you ran `npm install @watchlight/sdk`, and run
`node agent.mts`. Node 22.18 or later runs a TypeScript file directly; on an
earlier Node 22, run `node --experimental-strip-types agent.mts`.

```ts
import { govern, configureDefault, Denied } from "@watchlight/sdk";

configureDefault({ agent: "research-agent" });

// Permit ONLY "research". Fail-closed: everything else is denied.
govern.allow('permit(principal, action == Action::"research", resource);');

async function webSearch(query: string) { return `results for: ${query}`; }
async function transferFunds(to: string, amount: number) { return `sent $${amount} to ${to}`; }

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

```text
watchlight: governing 'research-agent' (dev mode, in-process engine)
watchlight: ALLOW  research  tool/webSearch
results for: watchlight docs
watchlight: DENY   transfer  tool/transferFunds     not authorized
watchlight denied intent 'transfer' on tool/transferFunds: not authorized
```

The decisions are the same. Node names each tool after its function, so the
resources are `tool/webSearch` and `tool/transferFunds`. `govern.tool` returns
an async function, so you `await` each call. Node prints the same one-time
audit-sink note, after the first decision.

The `transfer_funds` body never ran. `@govern.tool` declares the **intent** a
function serves; the engine authorizes that intent before entering the body,
and writes the verdict to the [audit trail](glossary.md#terms),
`.watchlight/audit.jsonl`.

The refused caller is told only *not authorized*. The specific reason stays in
the trail.

## 3. Watch every decision live

```bash
watchlight dev            # → http://127.0.0.1:7000
```

That command tails the audit trail and streams every `ALLOW` and `DENY` as it
happens. Run your agent in one terminal and this in another.

## 4. Load policies from a file

`govern.allow(...)` is fine for one rule. Past that, keep your policies in a
file and [test them](testing-policies.md).

Save this as `watchlight.policy.json`, in the directory you run the agent from:

```json
[
  { "name": "research-only",
    "code": "permit(principal, action == Action::\"research\", resource);" }
]
```

Then replace the `govern.allow(...)` line with a `govern.load(...)` line and a
check. Here is the complete `agent.py`:

```python
from watchlight import govern, configure_default, Denied

configure_default(agent="research-agent")                # the name on every record

# Load the policies from the file. A missing, invalid or empty file raises here.
govern.load("watchlight.policy.json")
if not govern.has_policies:
    raise RuntimeError("no policies loaded — every call would be denied")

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

Run `python agent.py`. The file holds the same rule as step 2, so you get the
same `ALLOW` and `DENY`:

```text
watchlight: governing 'research-agent' (dev mode, in-process engine)
watchlight: ALLOW  research  tool/web_search
results for: watchlight docs
watchlight: DENY   transfer  tool/transfer_funds     not authorized
watchlight denied intent 'transfer' on tool/transfer_funds: not authorized
```

**TypeScript / Node.** The complete `agent.mts`, with the same policy file:

```ts
import { govern, configureDefault, Denied } from "@watchlight/sdk";

configureDefault({ agent: "research-agent" });

// Load the policies from the file. A missing, invalid or empty file throws here.
govern.load("watchlight.policy.json");
if (!govern.hasPolicies) throw new Error("no policies loaded — every call would be denied");

async function webSearch(query: string) { return `results for: ${query}`; }
async function transferFunds(to: string, amount: number) { return `sent $${amount} to ${to}`; }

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

Run `node agent.mts`. It prints the same decisions with the TypeScript tool
names:

```text
watchlight: governing 'research-agent' (dev mode, in-process engine)
watchlight: ALLOW  research  tool/webSearch
results for: watchlight docs
watchlight: DENY   transfer  tool/transferFunds     not authorized
watchlight denied intent 'transfer' on tool/transferFunds: not authorized
```

`load` reads the path from the directory you run the program in. It raises if
the file is missing, is not valid JSON or holds no policies, so a bad file stops
the program at start-up. Without the file, `python agent.py` stops with:

```text
FileNotFoundError: load: no such policy file: watchlight.policy.json
```

and `node agent.mts` with:

```text
Error: load: no such policy file: watchlight.policy.json
```

The check after `load` guards the case where loading was skipped: with no
policies, every call is denied. [Policy files](policy-files.md) lists the
shapes a file can take.

You now have a governed program whose policies live in a file. Next, add
Watchlight to a real agent.

## Where to go next

- **[Add Watchlight to an agent you already have](integrations.md)**: LangChain,
  LangGraph, DeepAgents, Pydantic AI, the Claude Agent SDK, Google ADK, Strands,
  AWS Bedrock, the Microsoft Agent Framework, or
  **[an MCP server](mcp-server.md)**. Each has a complete program with an
  allowed and a denied call.
- **[Using the governor](using-the-governor.md)**: where the governor goes in a
  request handler, a worker, a test.
- **[How policy works](policies.md)**: the Cedar model, and the entity types a
  policy has to name.
- **[The identity model](identity-model.md)**: what to pass as `principal`, and
  how a policy names the acting runtime.
- **[Examples](../examples/README.md)**: runnable programs and copy-paste
  policy recipes.
