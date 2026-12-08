# Changelog

Releases before 0.6.0 are in the repository's
[CHANGELOG](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/CHANGELOG.md).

## 0.7.1

### Changed (breaking)

- A declared objective must be a non-empty string. `handle.callback_handler(declared_intent_objective=...)` raises `WatchlightContractError` naming `declared_intent_objective` for `""`, a string that is empty once whitespace is collapsed, or a value that is not a string (a dict, a number), when the handler is built and before any call runs. Nothing is recorded or sent, no handler is built, and the handle accepts a valid objective afterwards. `WatchlightCallbackHandler` and `WatchlightAsyncCallbackHandler` built by hand raise the same error. `None` declares no objective.
- A `WatchlightCallbackHandler` or `WatchlightAsyncCallbackHandler` built by hand with `run_handle=` and `declared_intent_objective=` records the objective on the run handle, as `callback_handler` does, so the run's `execution_started` carries it with provenance `declared`. It raises `WatchlightContractError`, building nothing, when the run's start was already written, when the objective conflicts with the run's, or when `execution_id` is not the run's own (a sub-agent's intent comes from its spawn).
- Works with `watchlight-agent-sdk` 0.12.6 or later, below 0.13 (the floor is unchanged); `watchlight-agent-sdk` 0.12.7 refuses the same objectives in the run handle too.

## 0.7.0 (2026-12-07)

### Changed (breaking)

- Declare a run's objective before its first call; a declaration after the run has started, or one that conflicts with an existing declaration, raises `WatchlightContractError`. Each run writes one `execution_started`.
- Conflicting objectives are refused in either order: a handler whose objective differs from one the agent declared with `watchlight.declare_intent` raises `WatchlightContractError`, and the agent's `watchlight.declare_intent` with an objective other than the handler's returns `rejected` (recorded as intent drift); the same objective is accepted. The handler raises `WatchlightContractError` when its objective comes after the run's start was written, or when it names another `execution_id` (a sub-agent's intent comes from its spawn). An agent that declares an objective when the operator declared none is still accepted, at any point of the run, and its intent rides on later authorize calls.
- The run's one `execution_started` is the run handle's (`metadata.source` `langgraph.workload`). The handle writes it at the first of: the run's first authorize, preflight, plan or spawn (before that request is sent), its first published event, the graph's top-level chain start, or the run's close (a run that did nothing writes its start, then its end). `callback_handler(declared_intent_objective=...)` records the objective on the run handle when the handler is built, and the start carries it with provenance `declared`. The callback handler writes no `execution_started` for its run's own execution, nor for an execution the run's tree already started (a spawned sub-agent's); a handler for an execution not yet started writes its start. The run's `duration_ms` counts from `async with` entry.
- Requires `watchlight-agent-sdk` 0.12.6 or later, below 0.13, for the base dependency and the `[otlp]` extra.

### Clarification

- 0.6.0 said `otlp_exporter=` has "the same meaning as in `watchlight-langchain` and `watchlight-adk`". It matches `watchlight-langchain` only: with no exporter passed, both export their own events through the exporter built from `WL_OTLP_*`, while `watchlight-adk` exports its own events only through an exporter passed to it.

## 0.6.0

### Added

- Lineage: the `completed` record of a tool call carries `metadata.completion`, `returned` or `raised`.
- OpenTelemetry export. `WatchlightLangGraphPlugin(otlp_exporter=...)` takes a `WatchlightOtlpExporter`, stored as `plugin.otlp_exporter`, with the same meaning as in `watchlight-langchain` and `watchlight-adk`; anything else raises `TypeError`. With none, the exporter built from `WL_OTLP_PROFILE` and `WL_OTLP_ENDPOINT` is used, so those two variables are enough: every event a run publishes is exported once the backend accepted it, a sub-agent's start and end and the callback handler's events included (they now go through `publish_and_export` too). Each run is one trace rooted at its end, a sub-agent's trace links to its parent's root, and each tool call is one span whose length is the tool body's time. Off by default. An exporter that fails never changes a decision, a tool result or lineage. The README's "OpenTelemetry export" section lists the profiles, what is never exported and the behaviour while the receiver is down.
- A tool call the `ToolNode` gate refuses on a Deny decision, its own decision timeout, an unreadable call or an unexpected error is recorded in the run's lineage: one `tool_call_observed` with `decision` `Deny`, no `metadata.phase`, `metadata.refused` only for a cause the plugin saw itself (`timeout` for its own decision timeout, `invalid_request` for a call it could not read, `unreachable` for an exception that is not Watchlight's; a Deny answer from the SDK, which is also how it fails closed when the backend cannot be reached, carries no `refused`) and the argument names and types only. The refusal is raised whatever happens to that record.
- New `[otlp]` extra: `watchlight-agent-sdk[otlp]>=0.12.4,<0.13`.
- Python 3.10 to 3.13 classifiers.

### Changed (breaking)

- Requires `watchlight-agent-sdk` 0.12.4 or later (was 0.12.2), below 0.13. The handler reads the run's exporter through the public `BaseRunHandle.otlp_exporter()`.
- The objective is no longer derived from prompts. With no declared objective, `execution_started` carries neither `intent_objective` nor `intent_provenance` (never a placeholder). Declare it with `handle.callback_handler(declared_intent_objective=...)` or the `watchlight.declare_intent` tool; it is recorded with provenance `declared` and no `intent_category`: none is derived or guessed. A policy or an `intent_enforcement_mode` that requires an objective now refuses runs that had only a derived one. The `watchlight_langgraph.intent` module is removed.
- A tool call the plugin lets run has two records, both with the decision it ran under: `started` when the tool starts and `completed` when it returns or raises, with the tool body's `duration_ms` and `metadata.completion` (`returned` or `raised`, never the exception's text). A cancelled call has only its `started` record. Before, the start had no decision and the end carried `decision` `completed`. `metadata.phase` is set on every call the plugin lets run: `started`, then `completed` when the call returns or raises; a cancelled call keeps only its `started` record. A call recorded once because it was refused has none. A call the plugin did not decide carries no decision, never Allow.
- `handle.callback_handler(otlp_exporter=...)` and the handler classes raise `TypeError` for anything but a `WatchlightOtlpExporter` or `None`, when the handler is built. With none, the handler exports to its run's exporter (the plugin's, else the one from `WL_OTLP_*`); a handler built without a run uses the one from `WL_OTLP_*`. A batch the backend did not accept is no longer exported.

### Fixed

- A tool call's end record carries the tool body's `duration_ms`; before, it had none. Each tool call is counted once in `wl.tool.calls`, and its decision once in `wl.authz.requests`.
- A run has exactly one terminal event, sent by the run handle when the run ends: `execution_failed` when the `async with` block raises or the run is terminated, else `execution_completed`. An error inside the run (a tool, a model call or an inner graph step that raises, a gate refusal the application catches, or, with newer langchain-core, a cancelled tool) no longer records `execution_failed`. A tool that raises keeps its `completed` record with `metadata.completion` `raised`. A model call that raises gets a second `api_request_observed` record for the same call, with `metadata.phase` `completed`, `metadata.completion` `raised`, `metadata.error_type` (the exception's class, never its text) and the call's `duration_ms`; its start record then has `metadata.phase` `started`. A cancelled tool or model call keeps only its start record. An inner graph step's own error has no record of its own: the handler records no start for a graph step. Before, each such error recorded an `execution_failed` when it was reported and again for each graph step it passed through, the run's real end was not sent, and its OTLP root span was a zero-length `agent.failed` at the first error. The same holds for a sub-agent. The run's terminal event now has `metadata.source` `langgraph.run_handle_close` or `langgraph.run_handle_terminate` and the run's real `duration_ms`, so its OTLP root spans the run; the callback handler no longer sends one for its run (the graph's end, `on_agent_finish`), since a run can invoke a graph more than once. A handler built without a run handle still sends the top-level graph's end or error. Decisions, refusals and raised exceptions are unchanged; the terminal event names the exception's class only.
- README: root-run guidance is one root run per execution context, with `handle.spawn_subagent(...)` for nested agents; the list of recorded gate refusals is exact; the OpenTelemetry section and metrics table describe `watchlight-agent-sdk` 0.12.4.

### Known limits

- A root run's intent category reads `unknown` in OTLP.
