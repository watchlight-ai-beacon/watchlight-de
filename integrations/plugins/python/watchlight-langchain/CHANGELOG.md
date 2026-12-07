# Changelog

## 0.2.1 (unreleased)

Requires `watchlight-agent-sdk>=0.12.3,<0.13`.

- When a decision in one sub-agent ends the run, every sub-agent call running beside it is stopped and raises that same decision, for example `ExecutionTerminatedError`. The caller always gets the decision. Before this release, LangGraph could raise `NodeCancelledError` for the stopped call instead, depending on which call finished first. A cancel that Watchlight did not send (for example, your code cancels the task that runs the agent) still reaches you as `asyncio.CancelledError`. On Python 3.10, which cannot count cancel requests, the stopped call still ends with a cancel.

## 0.2.0 (unreleased)

Requires `watchlight-agent-sdk>=0.12.3,<0.13`.

- OpenTelemetry export. `WatchlightLangChainPlugin(otlp_exporter=...)` takes a `WatchlightOtlpExporter`, stored as `plugin.otlp_exporter`, with the same meaning as in `watchlight-langgraph` and `watchlight-adk`; anything else raises `TypeError`. With none, the exporter built from `WL_OTLP_PROFILE` and `WL_OTLP_ENDPOINT` is used, so those two variables are enough: every event a run publishes is exported once the backend accepted it, a sub-agent's start and end included (they now go through `publish_and_export` too). Off by default. An exporter that fails never changes a decision, a tool result or lineage. The README's "OpenTelemetry export" section lists the profiles, what is never exported and the behaviour while the receiver is down. Plan events and the run's intent category are not exported yet.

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
