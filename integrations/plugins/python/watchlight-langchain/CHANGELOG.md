# Changelog

## 0.2.2 (unreleased)

Requires `watchlight-agent-sdk>=0.12.7,<0.13`.

- Breaking: `WatchlightLangChainPlugin(...)` takes its backend from `governance=`, then `apdp_url=`, then `WATCHLIGHT_APDP_URL`. With none of them, it raises the new `watchlight_langchain.BackendNotConfigured` (a `WatchlightContractError` and a `ValueError`, not a `GovernanceUnavailable`) when it is built, naming `InProcessClient` for the Developer Edition and `WATCHLIGHT_APDP_URL` with the plugin credential for Enterprise; nothing is contacted. A blank `apdp_url` raises the same error, and so does a plugin credential with no server URL. `apdp_url` defaults to `None`. `from_env()` (and `create_governed_agent` without `plugin=`) raises `BackendNotConfigured`, in place of `GovernanceUnavailable`, when `WATCHLIGHT_APDP_URL` is not set or blank.
- Breaking: an `intent_enforcement_mode` or `WATCHLIGHT_INTENT_ENFORCEMENT_MODE` other than `brownfield` or `greenfield` (in any case) raises `ValueError` when the plugin is built, naming the accepted values. An unset or empty variable means `brownfield`.
- In greenfield mode, the model sees the `watchlight.declare_intent` tool as `watchlight_declare_intent`, a name the Anthropic and OpenAI tool lists accept (`^[a-zA-Z0-9_-]{1,64}$`). The gate recognises the tool by its instance, as before; a tool of your own with that name is refused when the agent is built.
- The README's "Intent (greenfield)" section states what greenfield changes: the agent gets the tool, and each tool call is decided by the backend. With `InProcessClient`, your Cedar policies, and for a sub-agent its granted scope, decide each call; to require a declaration, add the greenfield sample policy.
- A tool resolver given to `WatchlightGateMiddleware(resolve_tool=...)` that returns a reserved governance action name (`watchlight_core.GOVERNANCE_ACTIONS`: `spawn_subagent`, `open_declared_root`, `chat`, `invoke_agent_version`, in any form) is refused at call time: the tool does not run, the model gets `REFUSED_MESSAGE`, no decision is requested, and the call's `tool_call_observed` records `decision` `Deny` with `metadata.refused` `reserved_action`.
- A tool call refused with `refusal` `approval_unavailable` (from `InProcessClient` in `watchlight-agent-sdk` 0.12.7 and later: the call needs a human approval and no one can approve it) returns `APPROVAL_MESSAGE` to the model, not `REFUSED_MESSAGE`. The tool does not run and the run continues. Its `tool_call_observed` records `decision` `Deny` with `metadata.refused` `approval_unavailable`; the OTLP decision label is `Deny`.

## 0.2.1 (unreleased)

Requires `watchlight-agent-sdk>=0.12.3,<0.13`.

- A sub-agent call that Watchlight stops, while it is running, because a decision in a sibling sub-agent ended the run raises that same decision (for example `ExecutionTerminatedError`) on Python 3.11 and later. So the caller gets the decision, not LangGraph's `NodeCancelledError`, whichever call finishes first. On Python 3.10 the stopped call ends with a cancel. Any other cancel, for example your code cancelling the task that runs the agent, or a cancel that reaches a call after Watchlight's tool gate has returned, stays `asyncio.CancelledError`.

## 0.2.0 (unreleased)

Requires `watchlight-agent-sdk>=0.12.3,<0.13`.

- OpenTelemetry export. `WatchlightLangChainPlugin(otlp_exporter=...)` takes a `WatchlightOtlpExporter`, stored as `plugin.otlp_exporter`; every event the plugin's runs publish is exported through it. Anything else raises `TypeError`. With none, the exporter built from `WL_OTLP_PROFILE` and `WL_OTLP_ENDPOINT` is used, so those two variables are enough: every event a run publishes is exported once the backend accepted it, a sub-agent's start and end included (they now go through `publish_and_export` too). Off by default. An exporter that fails never changes a decision, a tool result or lineage. The README's "OpenTelemetry export" section lists the profiles, what is never exported and the behaviour while the receiver is down. Plan events and the run's intent category are not exported yet.

## 0.1.0 (unreleased)

First release. Requires `watchlight-agent-sdk>=0.12.2,<0.13`.

- `create_governed_agent(...)`: a LangChain v1 `create_agent` agent with a Watchlight lifecycle middleware placed first and a Watchlight gate placed last.
- Every tool call is decided as `Action::"execute"` on the exact tool name before it runs; a denied, unreachable or timed-out decision returns an opaque error to the model, and an action that needs approval is refused and recorded as `needs_approval`.
- Every model call is checked before its provider request is sent (provider-hosted tools, chat model classes).
- A run opens before the first model call and closes on every exit; a run paused at an interrupt waits at most its TTL.
- The synchronous `invoke`, `stream` and `batch` are refused.
- Greenfield `watchlight.declare_intent`, narrowing within the goal set in code.
- No argument value and no prompt text leaves the process.
- Governed sub-agents: `create_governed_subagent(...)` builds a sub-agent graph, `plugin.subagent(...)` turns it into a tool, and `create_governed_agent(subagents=...)` adds it. Each call is a spawn the server decides with the configured, required `scope`; a refused spawn never runs the sub-agent. The sub-agent gets one `request` of at most 32 KiB and fresh state, and returns the text of its last answer. Its granted time budget is also enforced in process. A quarantine, terminate, revoke or sever decision in a sub-agent ends the whole tree, the parent included.
- Two tools with one name in one agent are refused when the agent is built.
- The hosted-tool conformance hook sends its probe through whichever supported provider SDK is installed (`anthropic`, `openai` or `google-genai`); with none it fails, never skips. `hosted_tool_provider` is `None`.
- A sub-agent always runs under a local timer: the nearer of its granted budget and deadline, else `subagent_timeout_seconds` (default 600, never sent). An expired or unreadable grant refuses the spawn. The sub-agent gets the parent's callbacks and nothing else of its config. Its intent category is `child_intent`, else the scope's single pinned intent, else `child_intent_category`, else the parent's. A run-ending decision in a sub-agent ends the tree even when a middleware in the sub-agent catches it.
