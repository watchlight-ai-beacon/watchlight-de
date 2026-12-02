# Changelog

## 0.1.0 (unreleased)

First release.

- `create_governed_agent(...)`: a LangChain v1 `create_agent` agent with a Watchlight lifecycle middleware placed first and a Watchlight gate placed last.
- Every tool call is decided as `Action::"execute"` on the exact tool name before it runs; a denied, unreachable or timed-out decision returns an opaque error to the model, and an action that needs approval is refused and recorded as `needs_approval`.
- Every model call is checked before its provider request is sent (provider-hosted tools, chat model classes).
- A run opens before the first model call and closes on every exit; a run paused at an interrupt waits at most its TTL.
- The synchronous `invoke`, `stream` and `batch` are refused.
- Greenfield `watchlight.declare_intent`, narrowing within the goal set in code.
- No argument value and no prompt text leaves the process.
