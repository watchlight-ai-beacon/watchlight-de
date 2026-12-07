---
name: watchlight-bedrock
description: Add deterministic, fail-closed authorization and a value-free audit trail to Amazon Bedrock workloads with the watchlight-bedrock plugin. Every toolUse a Bedrock Converse, ConverseStream or InvokeModel response asks for is decided by Cedar policy before your code sees it; Bedrock Agents action-group Lambdas are decided by the watchlight_bedrock_action decorator before the Lambda body runs; hosted agent capabilities are decided before invoke_agent. Use when a boto3 bedrock-runtime or bedrock-agent-runtime project, or a Bedrock Agents action-group Lambda, needs tool calls allowed or denied by policy, or an audit log of agent actions.
license: Apache-2.0
metadata:
  watchlight_package: watchlight-bedrock
  watchlight_version: ">=0.4.0,<0.5"
---

# Govern Amazon Bedrock tool use with Watchlight

`watchlight-bedrock` decides tool calls before they run. On a wrapped
`bedrock-runtime` client, every `toolUse` the model asks for is decided before
your code sees the response. The Developer Edition engine runs in the process:
no server, no account.

## Install

<!-- not-run: shell-install -->
```bash
pip install watchlight-bedrock boto3 "watchlight-engine>=0.2.5,<0.3"
```

Python 3.10 or later. The plugin does not install boto3 or botocore: the
wrapped clients need boto3 and botocore 1.35.74 or later. Install the plugin
by name, not through a `watchlight[...]` extra.

## Steps

1. Write the policy: one `permit` per tool the agent may run.

<!-- snippet: examples/recipes/bedrock/converse_tool_use_authz.py#policy -->
```python
# The plugin asks for Action::"execute" on Resource::"<tool name>" for every
# toolUse. The agent is Agent::"<uuid>"; principal.name is the slug the run
# was started with. Only this permit exists, so every other tool, and every
# other agent, is denied.
POLICIES = [
    {
        "name": "payments-lookup",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"lookup_balance") '
            'when { principal.name == "payments-agent" };'
        ),
    },
]
```
<!-- /snippet -->

2. Create the plugin with the in-process engine.

<!-- snippet: examples/recipes/bedrock/converse_tool_use_authz.py#plugin -->
```python
plugin = WatchlightBedrockPlugin()
# The Developer Edition engine, in this process. Without a policy that
# permits a call, the call is denied.
plugin.apdp = InProcessClient(POLICIES, audit_path=str(audit_path))
```
<!-- /snippet -->

3. Call Converse through the wrapped client inside a governed run. An allowed
   turn is returned and your code runs its tools; a denied turn raises
   `BedrockToolUseRefused` and no tool of it runs.

<!-- snippet: examples/recipes/bedrock/converse_tool_use_authz.py#run -->
```python
async with await plugin.start_run("payments-agent") as run:
    runtime = run.bedrock_runtime(client)  # every model call on it is governed
    messages = [{"role": "user", "content": [{"text": "Check my balance"}]}]

    # Allowed: every toolUse in the turn was decided Allow, so run them.
    response = await runtime.converse(modelId=MODEL_ID, messages=messages, toolConfig=TOOL_CONFIG)
    for block in response["output"]["message"]["content"]:
        use = block["toolUse"]
        print("ALLOW", use["name"], "->", TOOLS[use["name"]](**use["input"]))

    # Denied: no policy permits send_payment. The turn is withheld, so no
    # tool of it runs. Tell the model, never retry the call another way.
    try:
        await runtime.converse(modelId=MODEL_ID, messages=messages, toolConfig=TOOL_CONFIG)
        raise SystemExit("send_payment must be denied")
    except BedrockToolUseRefused as refused:
        print("DENY ", refused.tool_name, "->", refused.reason)
        messages.append(refused.assistant_message)
        messages.append({"role": "user", "content": refused.tool_results()})
    assert "send_payment" not in RAN, "a denied tool body must never run"
```
<!-- /snippet -->

4. Read the audit trail. It is value-free: no tool arguments.

<!-- snippet: examples/recipes/bedrock/converse_tool_use_authz.py#audit -->
```python
# The audit trail: one JSON object per line, for the run and each tool
# decision. Records carry event types, ids, tool names and decisions,
# never argument values.
records = [json.loads(line) for line in audit_path.read_text().splitlines() if line.strip()]
for record in records:
    payload = record.get("payload") or {}
    print(
        "AUDIT",
        record.get("event_type") or record.get("event"),
        (payload.get("tool") or {}).get("identifier") or "-",
        payload.get("decision") or record.get("decision") or "-",
    )
assert "acct-4111" not in audit_path.read_text(), "no argument value is recorded"
```
<!-- /snippet -->

## What a deny looks like

`converse` raises `BedrockToolUseRefused` and no tool call of that turn may
run. `refused.reason` is `denied`, and the message is:

<!-- not-run: output -->
```text
Watchlight refused the tool call 'send_payment' (denied); no tool call of this turn may run
```

Send `refused.tool_results()` back to the model so it learns none of them
ran. Report it and stop; do not retry.

## Rules

- Deny by default. Write only `permit` policies for what the agent may do;
  everything else is denied. Never write `permit(principal, action, resource);`.
- For Converse tool use the plugin asks for `Action::"execute"` on
  `Resource::"<tool name>"`. The principal is `Agent::"<uuid>"`; match the
  agent with `principal.name == "<agent slug>"`. Do not use
  `principal is Agent` alone: it permits every agent.
- Make every model call through `run.bedrock_runtime(client)` inside
  `async with await plugin.start_run(...) as run:`. A model call made on the
  wrapped client directly is refused; a second client you never wrapped is
  not governed, so wrap every `bedrock-runtime` client.
- Declare every argument of every tool in its `inputSchema` `properties`. An
  undeclared argument, or a tool the request never declared, is refused.
- On `BedrockToolUseRefused`, none of the turn's tool calls may run. Send
  `refused.tool_results()` back to the model; never run the tool another way.
- For a Bedrock Agents action-group Lambda, use `@watchlight_bedrock_action`
  with an explicit `allowed_agent_ids` list and `fallback_allowed_actions`.
  Restrict the Lambda's resource policy to `bedrock.amazonaws.com` with an
  `AWS:SourceArn` condition naming the agent.
- Never put AWS keys or the Watchlight credential in code. boto3 finds AWS
  credentials through its normal chain; the Enterprise plugin credential
  comes from the environment or a secret store.

## Verify

Run the complete recipe; it exits non-zero if any allow or deny is wrong. It
answers the model calls with botocore's `Stubber`, so nothing is sent to AWS:
[examples/recipes/bedrock/converse_tool_use_authz.py](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/bedrock/converse_tool_use_authz.py).

## Not enforced

- Bedrock Agents' own planning and model turns run in AWS and are not gated.
  The plugin decides the hosted capabilities an agent may use and the tool
  calls that reach your Lambdas.
- A tool call your code parses out of free text is not visible to the plugin.
- A `bedrock-runtime` client you never wrapped is not governed. In the
  Developer Edition, wrap every client your code creates. A network egress
  proxy that enforces policy whatever the client code does is an Enterprise
  capability ([editions](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/editions.md)).
- In 0.4.0, action-group Lambdas behind an agent invoked through
  `bedrock_agent_runtime()` refuse every tool call (no run credential crosses
  the AWS boundary). Return of control, user confirmation, agent memory and
  multi-agent collaborators are refused.
- Amazon Bedrock AgentCore is not covered by this plugin.

## Errors

| Error | Meaning |
|---|---|
| `BedrockToolUseRefused` | A `toolUse` was denied, needs approval, had no decision, or was undeclared or unreadable (`reason`). No tool of the turn may run. |
| `HostedToolRefused` | A provider-hosted tool or hosted agent capability was not allowed. The model or agent was not called. |
| `BedrockRequestRefused` | A request was refused before it was sent (`reason`, for example `ungoverned_call`, `memory_unsupported`, `agent_version_not_permitted`). |
| `GovernanceUnavailable` | No decision could be made, or the run could not be opened. Do not proceed. |
| `AgentNotRegistered` | The agent is not registered with the Enterprise backend. |

Full reference: [watchlight-bedrock README](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-bedrock/README.md).
