# Changelog

Releases before 0.6.0 are in the repository's
[CHANGELOG](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/CHANGELOG.md).

## 0.6.0 (unreleased)

Requires `watchlight-agent-sdk>=0.12.3,<0.13`.

- OpenTelemetry export. `WatchlightLangGraphPlugin(otlp_exporter=...)` takes a `WatchlightOtlpExporter`, stored as `plugin.otlp_exporter`, with the same meaning as in `watchlight-langchain` and `watchlight-adk`; anything else raises `TypeError`. With none, the exporter built from `WL_OTLP_PROFILE` and `WL_OTLP_ENDPOINT` is used, so those two variables are enough: every event a run publishes is exported once the backend accepted it, a sub-agent's start and end and the callback handler's events included (they now go through `publish_and_export` too). Off by default. An exporter that fails never changes a decision, a tool result or lineage. The README's "OpenTelemetry export" section lists the profiles, what is never exported and the behaviour while the receiver is down.
- `handle.callback_handler(otlp_exporter=...)` and the handler classes keep their `otlp_exporter` argument: an exporter for that handler's events only. It now raises `TypeError` for anything but a `WatchlightOtlpExporter` or `None`, when the handler is built. With none, the handler exports to its run's exporter (the plugin's, else the one from `WL_OTLP_*`); a handler built without a run uses the one from `WL_OTLP_*`. A batch the backend did not accept is no longer exported.
- Not exported: a tool call the `ToolNode` gate denies (`ToolDenied`; the plugin publishes no event for it, the server records the decision), a root run's intent category (`wl.intent.category` reads `unknown`), and plans of `create_agent` and `create_react_agent` graphs, which do not fire LangChain's agent-action callback.
- New `[otlp]` extra: `watchlight-agent-sdk[otlp]`.
