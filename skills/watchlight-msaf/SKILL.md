---
name: watchlight-msaf
description: Record value-free Watchlight lineage for a Microsoft Agent Framework agent with the watchlight-msaf plugin. The plugin records lineage only and does not enforce anything; it never blocks a tool call. This skill also shows the fail-closed tool gate you add yourself, an Agent Framework FunctionMiddleware that asks the Watchlight engine before every tool call. Use when a Microsoft Agent Framework (agent-framework-core) project needs an audit log of runs and tool calls without argument values, or needs tool calls allowed or denied by Cedar policy through its own middleware.
license: Apache-2.0
metadata:
  watchlight_package: watchlight-msaf
  watchlight_version: ">=0.1.1,<0.2"
---

# Microsoft Agent Framework lineage with Watchlight

**`watchlight-msaf` does not enforce.** It translates lifecycle captures into
value-free lineage events. It does not hook into the framework, does not call
an authorization backend, and never blocks, changes or denies a tool call.
Installing it adds no authorization. To block a tool, your code must ask a
governance backend before the tool runs and refuse it unless the answer is
Allow. This skill shows both.

## Install

<!-- not-run: shell-install -->
```bash
pip install watchlight-msaf "agent-framework-core>=1.19,<1.20" "watchlight-engine>=0.2.5,<0.3"
```

Python 3.10 or later. This installs `watchlight-agent-sdk` (imported as
`watchlight_core`) with it. The plugin does not install the Agent Framework.
Install the plugin by name, not through a `watchlight[...]` extra.

## Steps

1. Write the policy: one `permit` per tool the agent may run.

<!-- snippet: examples/recipes/msaf/lineage_and_your_own_gate.py#policy -->
```python
# Your gate asks for Action::"execute" on Resource::"<tool name>". The agent is
# Agent::"<uuid>"; principal.name is the slug it was resolved with. Only this
# permit exists, so every other tool, and every other agent, is denied.
POLICIES = [
    {
        "name": "research-search",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"search_docs") '
            'when { principal.name == "research-agent" };'
        ),
    },
]
```
<!-- /snippet -->

2. Write the gate yourself: a `FunctionMiddleware` that asks the engine before
   each tool call, refuses with a `MiddlewareFailure` subclass, and collects
   captures for lineage.

<!-- snippet: examples/recipes/msaf/lineage_and_your_own_gate.py#gate -->
```python
class ToolDenied(MiddlewareFailure):
    """The policy did not allow the tool. MiddlewareFailure aborts the run."""


class WatchlightGate(FunctionMiddleware):
    """Your code, not the plugin: decide each tool call before it runs."""

    def __init__(self, client: InProcessClient, agent: Dict[str, Any], session: Any) -> None:
        self.client, self.agent, self.session = client, agent, session
        self.captures: List[Dict[str, Any]] = []

    async def process(self, context: FunctionInvocationContext, call_next) -> None:
        name, args = context.function.name, dict(context.arguments or {})
        self.captures.append({"hook": "tool_invocation_start", "tool_name": name, "tool_args": args})
        try:
            decision = await self.client.authorize(
                principal=f'Agent::"{self.agent["id"]}"', action="execute", resource=name,
                session_id=self.session.session_id, run=self.session.run,
            )
        except Exception as exc:  # no decision is a refusal: fail closed
            raise ToolDenied(f"{name}: no decision ({type(exc).__name__})") from exc
        if decision.get("decision") != "Allow":
            raise ToolDenied(f"{name}: denied by policy")
        await call_next()
        self.captures.append({"hook": "tool_invocation_complete", "tool_name": name,
                              "tool_args": args, "decision": "Allow"})
```
<!-- /snippet -->

3. Open a session on the in-process engine and create the gate.

<!-- snippet: examples/recipes/msaf/lineage_and_your_own_gate.py#plugin -->
```python
# The Developer Edition engine, in this process. Without a permit, Deny.
client = InProcessClient(POLICIES, audit_path=str(audit_path))
agent = await client.resolve_agent("research-agent")
session = await client.create_session(agent_id=agent["id"])
if session is None:
    raise RuntimeError("the backend did not open a session")
gate = WatchlightGate(client, agent, session)
```
<!-- /snippet -->

4. Run the agent with the gate as middleware. An allowed tool runs; a denied
   tool raises `ToolDenied` and its body never runs.

<!-- snippet: examples/recipes/msaf/lineage_and_your_own_gate.py#run -->
```python
def build_agent(tool_name: str, args: Dict[str, Any]) -> Agent:
    return Agent(client=ScriptedChatClient(tool_name, args),
                 tools=[search_docs, delete_records], middleware=[gate])

gate.captures.append({"hook": "workflow_run_start", "intent_objective": "Find the revenue docs",
                      "intent_provenance": "declared"})
result = await build_agent("search_docs", {"query": "quarterly revenue"}).run("Find the revenue docs")
print("ALLOW search_docs ->", result.text)

try:
    await build_agent("delete_records", {"table": "customers"}).run("Clean up the customers table")
    raise SystemExit("delete_records must be denied")
except ToolDenied as denied:
    print("DENY  delete_records ->", denied)
    gate.captures.append({"hook": "workflow_run_error", "error_type": "ToolDenied",
                          "policy_denied": True})
assert "delete_records" not in RAN, "a denied tool body must never run"
```
<!-- /snippet -->

5. Translate the captures and write the lineage. It is value-free: no tool
   arguments.

<!-- snippet: examples/recipes/msaf/lineage_and_your_own_gate.py#audit -->
```python
# Translate the captures into value-free lineage and write it to the audit
# file. Events carry tool names, argument names and types, decisions and
# counts, never argument values.
events = translate_msaf_events(captures=gate.captures, execution_id=session.execution_id,
                               agent_id=agent["id"], session_id=session.session_id)
await client.publish_events(session.run, events)
await client.complete_session(session.run)

records = [json.loads(line) for line in audit_path.read_text().splitlines() if line.strip()]
for record in records:
    payload = record.get("payload") or {}
    print(
        "AUDIT", record.get("event_type"),
        (payload.get("tool") or {}).get("identifier") or ",".join(payload.get("intended_tools") or []) or "-",
        payload.get("decision") or ("policy_denied" if payload.get("policy_denied") else "-"),
    )
assert "quarterly revenue" not in audit_path.read_text(), "no argument value is recorded"
```
<!-- /snippet -->

## What a deny looks like

The recipe's gate raises its own `ToolDenied` and the tool body never runs.
The message is:

<!-- not-run: output -->
```text
delete_records: denied by policy
```

Report it and stop; do not retry.

## Rules

- The plugin only records. Every tool call is allowed unless your own code
  asks the backend first and refuses on any answer other than `Allow`.
- Deny by default. Write only `permit` policies; everything else is denied.
  Never write `permit(principal, action, resource);`.
- Your gate chooses the action and resource. The recipe asks for
  `Action::"execute"` on `Resource::"<tool name>"` with the principal
  `Agent::"<uuid>"`; match the agent with `principal.name == "<agent slug>"`,
  never `principal is Agent` alone.
- In Agent Framework function middleware, refuse by raising
  `MiddlewareFailure` (or a subclass). An ordinary exception becomes a tool
  error result and the run continues. Do not call `call_next()` on a refusal.
- Treat an error while deciding as a refusal (fail closed).
- Build captures from the hooks yourself and pass them to
  `translate_msaf_events`. For a sub-agent step, pass its own `execution_id`
  and `parent_execution_id`.
- Never put credentials in code. The Enterprise credential comes from the
  environment or a secret store.

## Verify

Run the complete recipe; it exits non-zero if any allow or deny is wrong:
[examples/recipes/msaf/lineage_and_your_own_gate.py](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/msaf/lineage_and_your_own_gate.py).

## Not enforced

- Nothing in `watchlight-msaf` enforces. A tool call your middleware does not
  check is not authorized; it runs.
- Function middleware sees only tools the Agent Framework invokes. A function
  your code calls directly is not checked.
- Model calls are not gated by this recipe.

## Errors

| Error | Meaning |
|---|---|
| `ToolDenied` (your `MiddlewareFailure` subclass) | Your gate refused the tool; its body did not run and the run was aborted. |
| `TypeError`, `ValueError` from `translate_msaf_events` | `captures` is not a list or tuple, or an id is missing or empty. |
| `create_session` returns `None` | The backend opened no session. Stop. |
| `WatchlightContractError` | The in-process engine refused an Enterprise-only field such as `application_id`. |

Full reference: [watchlight-msaf README](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-msaf/README.md).
