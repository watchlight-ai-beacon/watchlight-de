# Recipes

Each recipe is one short program that adds Watchlight to one framework. It
shows an allowed call, a denied call, a sub-agent held to a narrower scope and
the audit trail. The [integration guide](../../docs/agents/integrate.md) and
the [API reference](../../docs/agents/reference.md) quote these files, and CI
runs every one on every change, so the code in the docs is code that works.

Every recipe runs offline, in your process, with no server, no account and no
API key.

## The recipes

| Recipe | What it shows |
|---|---|
| [`core/govern_tool.py`](core/govern_tool.py) | `@govern.tool` on plain Python functions, `delegate` to a sub-agent and the audit trail. Use it for CrewAI, AutoGen, the OpenAI Agents SDK or plain Python. |
| [`core/reference_api.py`](core/reference_api.py) | One short example per topic of the `watchlight` API, as the API reference quotes it. |
| [`typescript/govern_tool.mjs`](typescript/govern_tool.mjs) | The same as `core/govern_tool.py`, with `@watchlight/sdk` in Node. |
| [`typescript/reference_api.mjs`](typescript/reference_api.mjs) | One short example per topic of the `@watchlight/sdk` API. |
| [`langgraph/authz_delegation_audit.py`](langgraph/authz_delegation_audit.py) | `watchlight-langgraph`: a governed graph run, a sub-agent, the audit trail and optional OpenTelemetry export. |
| [`langchain/authz_subagent_audit.py`](langchain/authz_subagent_audit.py) | `watchlight-langchain`: a governed agent and a sub-agent. |
| [`langchain/greenfield_declared_intent.py`](langchain/greenfield_declared_intent.py) | `watchlight-langchain` in greenfield mode: a policy refuses tool calls until the run has declared its intent. |
| [`deepagents/authz_subagent_audit.py`](deepagents/authz_subagent_audit.py) | `watchlight-deepagents`: a governed agent and a task sub-agent. |
| [`pydantic_ai/authz_subagent_audit.py`](pydantic_ai/authz_subagent_audit.py) | `watchlight-pydantic-ai`: `@guarded_tool()` and a sub-agent granted no tools. |
| [`claude_agent/authz_subagent_audit.py`](claude_agent/authz_subagent_audit.py) | `watchlight-claude-agent`: the `PreToolUse` hooks and a sub-agent. |
| [`adk/authz_subagent_audit.py`](adk/authz_subagent_audit.py) | `watchlight-adk`: model turns, tool calls and a hand-over to a sub-agent. |
| [`strands/authz_subagent_audit.py`](strands/authz_subagent_audit.py) | `watchlight-strands`: a governed agent and an agent used as a tool. |
| [`bedrock/converse_tool_use_authz.py`](bedrock/converse_tool_use_authz.py) | `watchlight-bedrock`: the tool calls a Converse response asks for. |
| [`msaf/lineage_and_your_own_gate.py`](msaf/lineage_and_your_own_gate.py) | `watchlight-msaf`: value-free lineage, plus a gate you add yourself, because the plugin blocks nothing. |

## Run one

Install what the recipe's docstring lists, then run it. For example:

<!-- not-run: shell-install -->
```bash
pip install watchlight-langgraph "watchlight-engine>=0.2.5,<0.3"
python examples/recipes/langgraph/authz_delegation_audit.py
```

A Node recipe needs Node 22 or later and `@watchlight/sdk`. From a clone,
build the package first; the recipe loads that build when the package is not
installed:

<!-- not-run: shell-install -->
```bash
cd ts && npm ci && npm run build && cd ..
node examples/recipes/typescript/govern_tool.mjs
```

A recipe exits 0 when every allow and every deny came out as expected. It
stops with an error naming the check that failed otherwise.

## Expected output

Each recipe prints one line per decision, then the audit records. The
LangGraph recipe prints:

<!-- not-run: output -->
```text
ALLOW search_docs -> 3 matching documents
DENY  delete_records -> delete_records: denied by Watchlight policy
ALLOW summarizer search_docs -> 3 matching documents
DENY  summarizer send_report -> send_report: denied by Watchlight policy
```

The `core` recipe prints:

<!-- not-run: output -->
```text
ALLOW 3 matching documents
ALLOW report sent
DENY  watchlight denied intent 'delete' on tool/delete_records: not authorized
ALLOW summarizer 2 matching documents
DENY  mailer scope ['AllowedTools']
DENY  summarizer watchlight denied intent 'report' on tool/send_report: not authorized
```

The audit lines that follow carry event types, ids, tool names, decisions and
counts. They never carry argument values or prompt text.

## How the recipes stay honest

- **`RAN`.** Each tool body appends its name to a list called `RAN` when it
  runs. The recipe then asserts that a denied tool's name is not in `RAN`.
  This proves the denied body never ran, not only that an error was raised.
- **Scripted models.** A recipe cannot call a real model and still give the
  same result on every run. So each one uses a model built on the
  framework's own model class, scripted to ask for the same tool calls every
  time: `ScriptedChatModel` (LangChain and Deep Agents), `GenericFakeChatModel` (LangGraph), `FunctionModel`
  (Pydantic AI), `ScriptedLlm` (ADK), `ScriptedModel` (Strands),
  `ScriptedChatClient` (Agent Framework) and botocore's `Stubber` (Bedrock).
  The Claude Agent SDK recipe calls the governance hooks the way Claude Code
  does. In your application, use a real model; the gate is the same.
- **No provider SDK.** No recipe imports a model provider's SDK.

## Run them all

`run.py` checks and runs every recipe:

<!-- not-run: shell-install -->
```bash
python examples/recipes/run.py                       # every recipe
python examples/recipes/run.py --only langgraph      # one framework
python examples/recipes/run.py --static              # the source checks only
python examples/recipes/run.py --node node           # the Node.js for .mjs recipes
```

Before it runs anything, it checks each recipe's source:

- it asserts at least one denial;
- it has no unconditional `permit(principal, action, resource);`;
- it imports no model provider SDK.

Then it runs each recipe in a fresh temporary directory, with network egress
pointed at a closed local port and no `*_API_KEY` variable. Each recipe must
exit 0 within 180 seconds.
