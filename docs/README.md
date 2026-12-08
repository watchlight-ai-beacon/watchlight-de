# Documentation

The [repository README](../README.md) gets you to your first `DENY`. These pages
pick up from there. They are plain Markdown and are read here, in the
repository: every link between them is a relative link to a file beside it.

## Start

| Page | Read it when |
|---|---|
| [Overview](overview.md) | You want to know what the Developer Edition is, which package does what, and where it fits. |
| [Quickstart](quickstart.md) | You want a governed tool and your first `ALLOW` and `DENY` in a few minutes. |
| [Add Watchlight to an agent you already have](integrations.md) | Your agent is built on LangChain, LangGraph, DeepAgents, Pydantic AI, the Claude Agent SDK, Google ADK, Strands, AWS Bedrock or the Microsoft Agent Framework, or calls an MCP server: the install line, a complete program with an allowed and a denied call, and the error to catch. |
| [Using the governor](using-the-governor.md) | You are placing the governor in a real app — a request handler, a worker, a test. |
| [The TypeScript / Node lane](typescript.md) | You are governing a Node app: approvals, egress hooks, obligations, the framework adapters. |

## For coding agents

| Page | Read it when |
|---|---|
| [Integration guide for coding agents](agents/integrate.md), [API reference for coding agents](agents/reference.md), [skills](../skills/), [recipes](../examples/recipes/README.md) and [`llms.txt`](../llms.txt) | You, or the coding assistant you use, are adding Watchlight to an agent: the install matrix, a tested recipe per framework, every option and error, and an index for language models. |

## Write policy

| Page | Read it when |
|---|---|
| [How policy works](policies.md) | You are writing Cedar and want the request shape, default deny, and what the engine resolves. |
| [Policy files](policy-files.md) | You are loading policies from a file: the shapes a file can take, what a load refuses, and one file for the governor and the MCP PEP. |
| [Role-based access control](rbac.md) | You are carrying a user's role, or several, into a decision. |
| [Attribute-based access control](abac.md) | You are deciding on runtime facts — an amount, a region, a verified session. |
| [Enforcement effects](enforcement-effects.md) | You want a policy to hold an action for a person, run a rule in monitor mode, or you are reading `@enforcement_effect`. |
| [Testing your policies](testing-policies.md) | You want to prove a policy behaves before it gates anything real, and fail a CI run when it does not. |
| [Running Watchlight in CI](ci.md) | You want one CI step (`watchlight test --ci`) that runs your policy suites, reports which of your tools are governed, and writes evidence and a JUnit report. Starts with a five-minute quickstart. |
| [Scan rules](ci-scan-rules.md) | A `watchlight test --ci` item surprised you, or you want a complete example of each form of governance the scan counts. |

## Govern agents and servers

| Page | Read it when |
|---|---|
| [The identity model](identity-model.md) | You need a decision to say *who it was for*: the subject, the acting runtime, the delegation chain. |
| [What a plugin run records and refuses](integrations.md#what-a-plugin-run-records-and-refuses) | You need the details of a framework plugin's run: its audit records, a sub-agent's grant, typed intents and per-call principals. |
| [Sub-agent scope attenuation](scope-attenuation.md) | Your agent spawns sub-agents, and each must get a strict subset of its parent's authority. |
| [Govern an MCP server](mcp-server.md) | You are putting the MCP PEP in front of an MCP server, over HTTP or stdio. |
| [Using Watchlight with an MCP gateway you already run](existing-mcp-gateway.md) | Your agents reach MCP servers through a gateway, and you want each tool call decided by policy without re-routing traffic. |
| [The audit trail](audit-trail.md) | You want to watch decisions land, ship them to your own store, or count them for a quota. |
| [The signing secret](signing-secret.md) | You need a scope or an approval to cross a process boundary, or you are rotating the secret. |

## Reference

| Page | Read it when |
|---|---|
| [Field and behaviour reference](reference.md) | You need every option, every record field and every error, and what is enforced versus advisory. |
| [Read the editions table from code](reference.md#read-the-editions-table-from-code) | You want the Developer Edition and Enterprise capability table as data, from Python or Node. |
| [Extending Watchlight](extending.md) | You are plugging your own code in — a detector, a screening rule, an audit sink, a counter source. |
| [Cross-backend conformance](../integrations/plugins/python/watchlight-agent-sdk-testing/README.md#cross-backend-conformance) | You maintain a plugin and want to check that it decides the same with the in-process engine and with a networked policy service. |
| [Glossary](glossary.md) | A word is doing more work than you expected and you want it pinned down. |
| [Watchlight and the Cedar ecosystem](ecosystem.md) | You already know Cedar and want to see where Watchlight sits beside the other Cedar tools. |
| [Developer Edition and Enterprise](editions.md) | You want to know which capabilities the Developer Edition includes and what Enterprise adds. |
| [Changelog](../CHANGELOG.md) | You want to know what a version added before deciding to upgrade. |
| [Breaking changes](breaking-changes.md) | You are bumping the version and need to know what flips a verdict. |

Runnable programs, policy recipes and end-to-end showcases are in
[`examples/`](../examples/README.md).

**Upgrading?** [The changelog](../CHANGELOG.md) says what each version added; [breaking changes](breaking-changes.md) says what to do about it. Read that one first. Only some of
them announce themselves with an error; the rest surface as a denial that looks
exactly like a policy of yours doing its job.

**Found a mistake?** A documentation error is a bug. Every example here is
written to be pasted and run, so open an issue or a pull request.
`scripts/check_docs_gfm.py` checks that these pages stay plain GitHub Markdown
and that every link between them resolves.
