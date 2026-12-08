# Changelog

Releases before 0.2.0 are listed in the repository [CHANGELOG](../../../../CHANGELOG.md).

## 0.2.0 (unreleased)

Requires `watchlight-agent-sdk>=0.12.2,<0.13`.

- The cross-backend conformance harness, `watchlight_core_testing.compat`. It runs one standard scenario through a plugin against the in-process engine (`InProcessClient`) and against a networked policy service through `ApdpClient`, and compares the two recordings step by step: each verdict and reason class (`refusal` plus any typed scope code), which tool bodies ran and how often, each spawn's grant (tools, resources and intents as sets), and, for each execution in the run tree, the events the plugin published. Ids, timestamps, `duration_ms`, signatures, server-added credential and source fields and reason text are left out. A recording also fails when a `publish_events` call raised or was refused, when an execution has no `execution_started` or more than one, when a started execution has no terminal event, or when a tool body ran in a refused step. The scenario's steps are a root run, an allowed call, a denied call, a spawn narrowed to a subset of the parent's tools and resources, an out-of-scope call by the sub-agent and the end of the run; `run_scenario(..., between_steps=hook)` calls the hook between steps.
- `PluginAdapter`, the protocol an adapter implements: `build(backend, scripted_model)`, `run(step)` and `tool_body_counter()`.
- The first adapter, `watchlight_core_testing.compat.adapters.langchain.LangChainAdapter`, for `watchlight-langchain`, with a scripted model (no real model call). Install it with the new extra: `pip install "watchlight-agent-sdk-testing[compat-langchain]"`. It imports LangChain only when it is built.
