# watchlight-bedrock

Watchlight authorization for AWS Bedrock, fail-closed: action-group Lambdas of Bedrock Agents, the hosted capabilities a Bedrock agent runs inside AWS (code interpreter, knowledge bases and others), and the tool loop of workloads that call the Bedrock runtime directly (Converse, ConverseStream, InvokeModel).

`watchlight-bedrock` puts a Watchlight authorization decision in front of three things: the action-group tool calls a Bedrock agent makes through your Lambdas (each is allowed or denied *before* your Lambda body runs), the hosted capabilities a Bedrock agent runs inside AWS (decided before `invoke_agent` is called), and the tool calls of workloads that call the Bedrock runtime themselves (decided before your code sees them). It is a thin layer over Watchlight's governance primitives; the policy decisions run on Watchlight's engine, in-process for local development or on the governed control plane in production.

Read [Limits](#limits) before you deploy: it says exactly what the plugin does
and does not enforce, and which Bedrock workloads it covers.

> **Independent third-party plugin.** This is an independent integration built by Watchlight AI. It is **not affiliated with, endorsed by, or sponsored by** Amazon Web Services (AWS). `Amazon Bedrock` and related names are trademarks of Amazon Web Services (AWS), used here nominatively only to describe compatibility.

> **Amazon Bedrock Agents Classic is in maintenance mode** ([AWS documentation](https://docs.aws.amazon.com/bedrock/latest/userguide/agents-classic-maintenance-mode.html)). It closed to new customers on 30 July 2026: only accounts with Agents activity in the past 12 months can call `CreateAgent`, and only accounts that called `InvokeInlineAgent` in the past 12 months can keep calling `InvokeInlineAgent`. Existing agents keep working, and AWS has announced no end-of-life date. This plugin covers Bedrock Agents for accounts that already use it. For new Bedrock agent workloads, AWS recommends Amazon Bedrock AgentCore. AgentCore is not covered by this plugin: code you deploy to AgentCore Runtime with a framework Watchlight supports can use that framework's plugin, and the AgentCore harness, Gateway and Memory are not covered (see [Which Bedrock workloads are covered](#which-bedrock-workloads-are-covered)).

## Install

```bash
pip install watchlight-bedrock
```

The plugin requires `watchlight-agent-sdk` 0.12.1 or later, below 0.13, which `pip` installs with it. For the in-process Developer Edition engine, add `"watchlight-engine>=0.2.5,<0.3"` (the [Quickstart](#quickstart) uses it).

### boto3 and botocore

The plugin does not install boto3 or botocore, and offers no extra that does: install them yourself. The Lambda decorator (`@watchlight_bedrock_action`) does not need them. The wrapped clients (`bedrock_agent_runtime()`, `bedrock_runtime()`) need **boto3 1.35.74 and botocore 1.35.74 or later**.

botocore reads each response with the service model it ships, and drops every field that model does not know. With an older model, an agent's orchestration type or collaboration mode would never reach the plugin's checks. So wrapping a client checks that client's own service model (`client.meta.service_model`) for every field the checks read. If one is missing, or the model cannot be read, the wrap is refused with `SdkModelOutdated` (a `BedrockRequestRefused`, `reason="sdk_model_outdated"`), which names the missing fields. The check reads the model, not the version number, so models loaded from `AWS_DATA_PATH` or a vendored botocore are judged by what they contain.

CI tests the plugin at exactly boto3 1.35.74 and botocore 1.35.74, at the newest boto3, and with no boto3 installed.

## Quickstart

This program governs the tool calls a Converse model asks for. It runs offline:
botocore's `Stubber` plays the model, and the Developer Edition engine decides
in your process, so there is no AWS account, server or API key. Install
`pip install watchlight-bedrock boto3 "watchlight-engine>=0.2.5,<0.3"`, save
it as `quickstart.py` and run `python quickstart.py`:

```python
import asyncio

import boto3
from botocore import UNSIGNED
from botocore.config import Config
from botocore.stub import Stubber
from watchlight_bedrock import BedrockToolUseRefused, WatchlightBedrockPlugin
from watchlight_core import InProcessClient

# The payments agent may run lookup_balance. Nothing else is allowed.
POLICIES = [{"name": "payments-lookup", "code": 'permit(principal is Agent, action == Action::"execute", resource == Resource::"lookup_balance") when { principal.name == "payments-agent" };'}]

MODEL_ID = "anthropic.claude-sonnet-4-5-20250929-v1:0"
ARGS = {"type": "object", "properties": {"account": {"type": "string"}, "amount": {"type": "number"}}}
TOOL_CONFIG = {"tools": [{"toolSpec": {"name": n, "description": n, "inputSchema": {"json": ARGS}}}
                         for n in ("lookup_balance", "send_payment")]}


def model_asks_for(name, args):
    """A Converse response in which the model asks for one tool call."""
    use = {"toolUse": {"toolUseId": f"tu_{name}", "name": name, "input": args}}
    return {"output": {"message": {"role": "assistant", "content": [use]}}, "stopReason": "tool_use",
            "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2}, "metrics": {"latencyMs": 1}}


async def main():
    plugin = WatchlightBedrockPlugin()
    plugin.apdp = InProcessClient(POLICIES)  # the Developer Edition engine, in this process

    # botocore's Stubber plays the model, so nothing is sent to AWS.
    client = boto3.client("bedrock-runtime", region_name="us-east-1", config=Config(signature_version=UNSIGNED))
    stub = Stubber(client)
    stub.add_response("converse", model_asks_for("lookup_balance", {"account": "acct-4111"}))
    stub.add_response("converse", model_asks_for("send_payment", {"account": "acct-4111", "amount": 950}))
    stub.activate()

    async with await plugin.start_run("payments-agent") as run:
        runtime = run.bedrock_runtime(client)  # every model call on it is governed
        messages = [{"role": "user", "content": [{"text": "Check my balance"}]}]

        response = await runtime.converse(modelId=MODEL_ID, messages=messages, toolConfig=TOOL_CONFIG)
        for block in response["output"]["message"]["content"]:
            print("ALLOW", block["toolUse"]["name"])  # every toolUse was allowed: run it

        try:
            await runtime.converse(modelId=MODEL_ID, messages=messages, toolConfig=TOOL_CONFIG)
        except BedrockToolUseRefused as refused:
            print("DENY ", refused.tool_name, "->", refused.reason)  # no tool of this turn runs
            print(refused)
            print(refused.tool_results())  # send these back so the model learns the call did not run

asyncio.run(main())
```

```text
ALLOW lookup_balance
DENY  send_payment -> denied
Watchlight refused the tool call 'send_payment' (denied); no tool call of this turn may run
[{'toolResult': {'toolUseId': 'tu_send_payment', 'status': 'error', 'content': [{'text': 'Denied by Watchlight policy. The tool was not run.'}]}}]
```

The policy permits `lookup_balance` for the payments agent and nothing else,
so the second turn, which asks for `send_payment`, is refused before your code
sees it. The run and both decisions are written to `.watchlight/audit.jsonl`,
with no argument values. The
[recipe](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/examples/recipes/bedrock/converse_tool_use_authz.py)
is the same program with the audit trail printed.

In your application, create the client as usual and let boto3 find
credentials from its normal chain. Never put AWS keys in code.

### Bedrock runtime tool use (outside Bedrock Agents)

Many workloads do not use Bedrock Agents. They call `bedrock-runtime` directly with `converse`, `converse_stream` or `invoke_model`, and their own code runs each tool the model asks for. `GovernedBedrockRuntime` governs that loop on a Watchlight run. The [Quickstart](#quickstart) shows it.

On every model call, `GovernedBedrockRuntime`:

1. **Gates the request before it is sent.** It checks the final request, `toolConfig` and `additionalModelRequestFields` included, for provider-hosted tools (a Bedrock `systemTool`, an Anthropic server tool). Each is authorized through the same shared gate every Watchlight plugin uses. Anything but an Allow raises `HostedToolRefused`, and the model is never called.
2. **Authorizes every tool use before your code sees it.** Each `toolUse` the model asks for gets one Watchlight decision (`action="execute"`, the tool name as the resource), with argument names and types only, never values. Argument names come from the model, so they are checked first: every name must be declared in the tool's `inputSchema` `properties` and be a short plain name (at most 64 letters, digits, `_`, `-` or `.`; at most 32 of them). A tool whose schema declares no properties accepts only an empty input, so declare the properties of every tool that takes arguments. A denial, an approval requirement, an unreachable or silent policy service, a tool the request never declared, an undeclared argument, or a tool call that cannot be read raises `BedrockToolUseRefused`. The response is withheld, so none of the turn's tool calls run. A run-ending decision (quarantine, termination) raises its own error.
3. **Holds a streamed turn back until every tool use in it is decided.** With `converse_stream`, the turn's events are held until `messageStop`, the same guarantee as `converse`: nothing from the turn reaches your code before every tool use in it is allowed. Each block is tracked by its `contentBlockIndex`. A stream whose blocks cannot be read is refused: a block or delta that is not an object, a tool delta for a block that is not a started tool use, a block started twice, a tool use that never stops, or content after the turn. A refusal raises from the stream and closes it.
4. **Records each decision.** Watchlight's decision log has every allow and deny, with the agent, the tool and the result. The plugin also publishes a value-free `tool_call_observed` event on the run for each decision.

Wrapping a client also locks it. Any model call made on that client directly, outside the wrapper, is refused (`BedrockRequestRefused`, reason `ungoverned_call`). Only operations that invoke no model (`ApplyGuardrail`, `CountTokens`, `GetAsyncInvoke`, `ListAsyncInvokes`) still work directly.

The lock covers calls made on the wrapped client through its normal boto3 methods. It is there to catch a call that misses the wrapper by mistake. A model call made any other way in the same process, such as on a second `bedrock-runtime` client you did not wrap, goes to the provider directly and this plugin does not see it. To govern every outbound request whatever the client code does, route the workload's egress through the Watchlight proxy (`connect_proxy_url`).

### Govern an action-group Lambda

Wrap your action-group Lambda. The decorator asks the Watchlight server at `apdp_url` for each decision:

```python
import os
from watchlight_bedrock import watchlight_bedrock_action

@watchlight_bedrock_action(
    apdp_url=os.environ["APDP_URL"],
    # The Bedrock agents (ten-character agent ids) this Lambda serves.
    # Required: an event from any other agent is refused.
    allowed_agent_ids=["<AGENT_ID>"],
    # The registered Watchlight agent this Lambda acts as.
    fallback_agent_slug="research-agent",
    # The only actions this Lambda may serve under that agent.
    fallback_allowed_actions=["research_tools/search"],
)
def lambda_handler(event, context):
    # Runs only if the tool call was allowed. On a refusal the decorator
    # returns a Bedrock-shaped refusal and this body never executes.
    return _do_real_work(event)
```

The decorator sends the first 256 UTF-8 bytes of each event's `inputText` (the user's prompt) to Watchlight as the run's `intent_objective`; see "What leaves the process" under [What it enforces today](#what-it-enforces-today).

Allow only Bedrock, acting for that agent, to invoke the Lambda. Its resource policy must grant `lambda:InvokeFunction` to the `bedrock.amazonaws.com` service principal alone, with an `AWS:SourceArn` condition naming the agent, and no other statement may grant it. For example (replace the placeholders):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "AllowBedrockAgentOnly",
      "Effect": "Allow",
      "Principal": { "Service": "bedrock.amazonaws.com" },
      "Action": "lambda:InvokeFunction",
      "Resource": "arn:aws:lambda:<REGION>:<ACCOUNT_ID>:function:<FUNCTION_NAME>",
      "Condition": {
        "StringEquals": { "AWS:SourceAccount": "<ACCOUNT_ID>" },
        "ArnLike": { "AWS:SourceArn": "arn:aws:bedrock:<REGION>:<ACCOUNT_ID>:agent/<AGENT_ID>" }
      }
    }
  ]
}
```

With the AWS CLI: `aws lambda add-permission --function-name <FUNCTION_NAME> --statement-id AllowBedrockAgentOnly --action lambda:InvokeFunction --principal bedrock.amazonaws.com --source-account <ACCOUNT_ID> --source-arn arn:aws:bedrock:<REGION>:<ACCOUNT_ID>:agent/<AGENT_ID>`.

### Bedrock Agents: hosted capabilities

A Bedrock agent can run some capabilities inside AWS, where no Lambda of yours is called: the code interpreter, user input, the Anthropic computer, bash and text-editor tools, and knowledge-base retrieval. `@watchlight_bedrock_action` never sees these, so the plugin decides them before the agent is invoked. Invoke the agent through `RunHandle.bedrock_agent_runtime()`:

```python
import boto3

async with await plugin.start_run("research-agent") as run:
    agents = run.bedrock_agent_runtime(
        boto3.client("bedrock-agent-runtime"),
        agent_client=boto3.client("bedrock-agent"),
    )
    response = await agents.invoke_agent(
        agentId=AGENT_ID,
        agentAliasId=ALIAS_ID,
        sessionId=run.session_id,
        inputText=question,
    )
```

On every `invoke_agent` call, the plugin goes through these steps:

1. It resolves the alias to the agent version it points at. It does this on every call, because an alias can be pointed at a new version at any time.
2. It reads that version's definition (its collaboration, orchestration and memory settings), action groups and knowledge bases. A numbered version is read once and cached, because a version never changes; a definition that was refused is not cached. The `DRAFT` version is read on every call, because it can change at any time, and runs only when the working draft is the prepared draft (see "What it enforces today").
3. It asks Watchlight for a decision on every hosted capability the version enables, and on every knowledge base the call names in `sessionState.knowledgeBaseConfigurations`. Each one is authorized as `Tool::"<kind>"` with `builtin_tool: true`. The kinds are `code_interpreter`, `user_input`, `computer_use`, `bash`, `text_editor` and `knowledge_base_retrieval`. Disabled action groups and knowledge bases are skipped. Action groups that call your Lambda are governed by `@watchlight_bedrock_action`. Action groups that return control to your code (`customControl: RETURN_CONTROL`) are not governed yet, so an agent version or inline request with an enabled one is refused (`reason="return_control_unsupported"`). Actions with user confirmation enabled (`requireConfirmation` / `x-requireConfirmation`) also return control for the confirmation, so they are refused in 0.4.0, Lambda action groups included.
4. For a numbered version, it asks Watchlight for a decision on action `invoke_agent_version` with resource `bedrock://agent/<agent id>/version/<n>`, on every call. Nothing grants a version by default (see "Granting an agent version" below). `DRAFT` needs no grant; it is checked from its definition, as in step 2.
5. Only when the version and every capability are allowed does it call `invoke_agent`, with the trace on and the Watchlight session attributes your action-group Lambdas read.
6. While you read the response stream, a trace part that shows custom orchestration (`customOrchestrationTrace`) ends the run. So does a `returnControl` event, on `invoke_agent` and `invoke_inline_agent`, and so does a trace part (`orchestrationTrace` or `routingClassifierTrace`) whose `invocationInput.actionGroupInvocationInput.executionType` is not `LAMBDA` (`RETURN_CONTROL`, a value the plugin does not know, or none): it is withheld, the stream is closed, and `BedrockRequestRefused` (`reason="return_control_unsupported"`) is raised. See "Custom orchestration seen in the trace" below.

The call is refused, and `invoke_agent` is never made, in these cases:

- policy does not grant the numbered agent version (`reason="agent_version_not_permitted"`), or the decision fails or times out;
- a capability is denied, needs approval, or gets no decision in time;
- the agent's definition can't be read, for example because a permission is missing or a read fails;
- an action group has a signature the plugin does not know;
- a knowledge base on the call has no valid id;
- the agent is a supervisor (multi-agent collaboration is not governed yet);
- the agent runs a custom orchestration Lambda or a prompt override Lambda, which Bedrock calls on every step outside `@watchlight_bedrock_action`;
- the agent version has memory enabled, or the call passes `memoryId` (`reason="memory_unsupported"`);
- an enabled action group returns control to your code (`customControl`, any value), or, for `invoke_inline_agent`, any action group in the request does (`reason="return_control_unsupported"`); an `actionGroupExecutor` that is not an object is refused as malformed;
- the call answers a return of control: `sessionState` (for `invoke_agent`) or `inlineSessionState` (for `invoke_inline_agent`) has `returnControlInvocationResults` or `invocationId`, whatever its value (`reason="return_control_unsupported"`, before anything is read, decided or sent);
- the call answers a user confirmation (`confirmationState` in `returnControlInvocationResults`). Actions with user confirmation enabled (`requireConfirmation` / `x-requireConfirmation`) also return control for the confirmation, so they are refused in 0.4.0, Lambda action groups included. The run ends when Bedrock returns control for the confirmation, and the answer is refused as above;
- the call resolves to `DRAFT` and the working draft is not the prepared draft (`reason="draft_not_prepared"`);
- the call sets session attributes that start with `watchlight_`.

A refusal raises `HostedToolRefused`, or `BedrockRequestRefused` with a short `reason`. `invoke_inline_agent` is gated the same way, from the action groups and knowledge bases in the request. An inline agent with collaborators is refused.

Only calls made through `bedrock_agent_runtime()` go through. Constructing `WatchlightBedrockPlugin` installs a check on every `bedrock-agent-runtime` client in the process, wrapped or not, including clients created before the plugin (a module-level `boto3.client(...)`, or a client from an earlier `boto3.Session`). On any such client, `invoke_agent`, `invoke_inline_agent`, and every other operation that runs an agent, a flow, a model or a retrieval is refused with `BedrockRequestRefused` (`reason="ungoverned_call"`). So are operations that return stored content (`get_agent_memory`, `get_invocation_step`, `list_invocation_steps`, flow snapshot and event reads), every delete, and flow control (`stop_flow_execution`). The refusal happens before anything is sent. An operation goes through only when `bedrock_agent_runtime()` makes it on that same client. A call to another client made from inside a wrapped call is refused. The check does not expose the function it replaces: unwrapping it (`inspect.unwrap`, or instrumentation that follows `__wrapped__`) returns the check itself, so such a call is refused too.

Only the lifecycle of a session and of an invocation (`create_session`, `get_session`, `list_sessions`, `update_session`, `end_session`, `create_invocation`, `list_invocations`) and tags are not refused.

The check applies to the whole process: an unrelated `bedrock-agent-runtime` client in the same process is refused too, so run code that must call Bedrock Agents ungoverned in a separate process. A client class that does not go through botocore's `BaseClient._make_api_call` (aiobotocore's, for example) is checked only if it is created after the plugin is constructed.

#### Granting an agent version

A grant attests that the version has **no custom orchestration**. No Bedrock API shows a numbered version's orchestration type, so the grant is the control that comes before the call: grant a version only once you know it uses Bedrock's standard orchestration. Creating a new version grants nothing, and an alias moved to a version without a grant is refused on its next call.

Name the full resource: one agent and one version per grant. Never grant versions with a wildcard or a pattern (`like "bedrock://agent/*"`, or a condition that matches any version), and never use `resource` unconstrained with this action. A wildcard grant would also cover versions created later, which nobody has checked.

Keep the AWS side in step with the grant. Allow `bedrock:UpdateAgent`, `bedrock:CreateAgentVersion` and `bedrock:UpdateAgentAlias` only to the people who also write Watchlight policy, or require a review for them. Do the same for `lambda:UpdateFunctionCode` and `lambda:UpdateFunctionConfiguration` on the Lambdas the agent's action groups call: a grant attests to the version's definition, not to code that changes later.

```cedar
permit(
    principal is Agent,
    action == Action::"invoke_agent_version",
    resource == Resource::"bedrock://agent/AGENT12345/version/3"
) when { principal.name == "research-agent" };
```

The decision is opaque to the caller (`agent_version_not_permitted`) and is recorded in lineage like any other decision.

**One-call window when an alias moves.** The plugin resolves the alias and decides its version just before `invoke_agent`. If someone points the alias at another version in between, that one call runs a version that was not decided. The trace check below covers custom orchestration in that window, and the next call decides the new version. To close the window, invoke a pinned version through an alias only you release (see "Alias repointing" under [Limits of the Bedrock API](#limits-of-the-bedrock-api)).

#### Custom orchestration seen in the trace

The plugin always calls `invoke_agent` with `enableTrace=True`, whatever the call passes. If a `customOrchestrationTrace` part arrives while you read `response["completion"]`, the plugin stops reading the stream and raises `CustomOrchestrationObserved` (a `BedrockRequestRefused`, `reason="custom_orchestration_observed"`). It ends the run, with that reason, the agent, alias and version on the `execution_failed` event, and refuses every later call through the same `bedrock_agent_runtime()`. This does not stop the Lambda, which runs in AWS, and it only applies to a stream you read. It shows that the case happened and halts the run; it is not prevention. The version grant is the control.

For local development, the Developer Edition runs the orchestrator side with
the compiled engine in-process:

```python
import boto3
from watchlight_bedrock import WatchlightBedrockPlugin
from watchlight_core import InProcessClient

# A Cedar policy: the research agent may read, nothing else.
# The principal is the agent's id, Agent::"<agent uuid>"; `principal.name` is
# its registered name (under InProcessClient, the slug it was started with).
POLICIES = [
    {"name": "reader",
     "code": 'permit(principal is Agent, action == Action::"read", resource) when { principal.name == "research-agent" };'},
]

plugin = WatchlightBedrockPlugin()
plugin.apdp = InProcessClient(POLICIES)   # decisions run in-process, no server, no network

async def run_agent(question: str) -> str:
    async with await plugin.start_run("research-agent") as handle:
        agents = handle.bedrock_agent_runtime(
            boto3.client("bedrock-agent-runtime"),
            agent_client=boto3.client("bedrock-agent"),
        )
        response = await agents.invoke_agent(
            agentId=AGENT_ID,
            agentAliasId=ALIAS_ID,
            sessionId=handle.session_id,
            inputText=question,
        )
        return _consume_event_stream(response)
```

Under `InProcessClient`, the run's start and its completion (or failure) are written as events to `.watchlight/audit.jsonl` in the current directory. With the policy above, an alias that points at the working draft of an agent with no hosted capabilities is invoked. An alias that points at a numbered version is refused with `BedrockRequestRefused` (`reason="agent_version_not_permitted"`) until the policy grants that version (see [Granting an agent version](#granting-an-agent-version)).

## What a deny looks like

A refused call never runs, and the refusal is shaped for where it happened:

- **Converse and InvokeModel tool use**: `BedrockToolUseRefused`, as in the
  [Quickstart](#quickstart). Its `reason` is `denied`, `approval_required`,
  `unavailable`, `undeclared_tool`, `undeclared_argument` or `malformed`.
  None of the turn's tool calls may run. Send `refused.assistant_message` and
  `refused.tool_results()` back so the model learns that. A run-ending
  decision raises its own error.
- **An action-group Lambda**: the decorator returns a Bedrock-shaped refusal
  and your Lambda body does not run. For example, a call the Lambda's
  `fallback_allowed_actions` does not list is refused before any session
  opens. This function-schema event asks for `research_tools/delete_all`:

  ```json
  {
    "messageVersion": "1.0",
    "response": {
      "actionGroup": "research_tools",
      "function": "delete_all",
      "functionResponse": {
        "responseState": "REPROMPT",
        "responseBody": {
          "TEXT": {
            "body": "Watchlight: this action was refused. It did not run. Do not retry it."
          }
        }
      }
    }
  }
  ```

  `REPROMPT` lets the agent continue. A refusal that ends the run uses
  `FAILURE`, and an API-schema event gets an `httpStatusCode` response
  instead. [Limits](#limits) lists every case.
- **Hosted capabilities of a Bedrock agent**: `invoke_agent` is never called.
  The call raises `HostedToolRefused`, or `BedrockRequestRefused` with a short
  `reason`.

Do not retry a refused call, and do not reach the tool another way.

## Configuration

### Credentials and handlers

With no `apdp_api_key=`, the plugin loads the default Watchlight credential (`Credential.from_default()`): AWS Secrets Manager when `WATCHLIGHT_CREDENTIAL_AWS_SECRET_ID` is set, then `WATCHLIGHT_PLUGIN_TOKEN` with `WATCHLIGHT_TENANT_ID`, then the credential file (`WATCHLIGHT_CREDENTIAL_FILE`, else `/etc/watchlight/plugin.cred`). A credential that is present but cannot be loaded (a malformed token, or a corrupt or unreadable credential file, including one at the default path) raises `CredentialNotFound` when the plugin is built, before any request; it never falls back to no credential. Only when no credential source exists at all does the plugin send no credential, and the server refuses the run. Never put a key in source.

Several decorated handlers can run in one process. Handlers given the same `apdp_url`, `tenant_id` and `apdp_api_key` share one plugin and its HTTP client; a handler given a different value for any of the three has its own plugin and sends its own credential. What a plugin reads from the environment (the default credential, `WATCHLIGHT_PROXY_URL`, `WATCHLIGHT_APPLICATION_ID`) is read once, when that plugin is first built.

The decorator bounds each step (opening the run, the decision) by the Lambda's remaining time, `context.get_remaining_time_in_millis()`, less 0.5 s, and by 30 s. A step that does not finish in time is refused, and the body does not run. After the call the decorator closes the run and waits for the close within the same remaining time less 0.5 s, so it is normally sent before Lambda freezes the environment; a close that does not finish in time is not cancelled and completes in the background or at the next thaw. With `WATCHLIGHT_PROXY_URL` set, a new invocation first waits, within its time bound, for the previous invocation's close, and is refused if that run is still closing. With no context (`None`, or an object without that method) each step waits at most 30 s. In unit tests, pass `None` or a context whose `get_remaining_time_in_millis()` returns a number of milliseconds: a `MagicMock()` context returns no number, so every call is refused.

### Require a declared intent (greenfield)

With `intent_enforcement_mode="greenfield"` (or `WATCHLIGHT_INTENT_ENFORCEMENT_MODE=greenfield`), `plugin.synthetic_action_group_schema()` gives the `watchlight_intent` action group the agent declares its intent with. Every decision carries `context.execution.intent_provenance`: `declared` once the run has declared its intent, else `absent`. To refuse every action until the run declares, load the greenfield sample policy, `watchlight_core.greenfield_require_declared_policy()`, next to your permits; see [Require a declared intent (greenfield)](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/integrations.md#require-a-declared-intent-greenfield). It leaves alone only the decisions a run needs before it can declare (`watchlight_core.GOVERNANCE_ACTIONS`). An action-group call, decided as `Action::"<action group>/<API path>"`, is refused until the session declares.

### Attributing runs to an AI application

Every governed run can be attributed to the AI application the agent belongs to. Pass `application_id="<application UUID>"` to `WatchlightBedrockPlugin(...)`, or per run to `start_run(...)`, or set `WATCHLIGHT_APPLICATION_ID` in the environment — an explicit argument wins over the env var. The id is sent on session create and bound to the run credential and to every sub-agent the run spawns; the server refuses the session if the agent is not a member of that application. An agent in exactly one application needs nothing here. The id is explicit configuration, never inferred from prompts or names, and it is an Enterprise feature: the in-process Developer Edition engine refuses it.

### Permissions for the agent definition read

The `bedrock-agent` client needs these read-only IAM actions on the agents you invoke. If one is missing, the call is refused.

```json
{
  "Effect": "Allow",
  "Action": [
    "bedrock:GetAgent",
    "bedrock:GetAgentVersion",
    "bedrock:GetAgentAlias",
    "bedrock:ListAgentActionGroups",
    "bedrock:GetAgentActionGroup",
    "bedrock:ListAgentKnowledgeBases"
  ],
  "Resource": [
    "arn:aws:bedrock:<region>:<account>:agent/<agent id>",
    "arn:aws:bedrock:<region>:<account>:agent-alias/<agent id>/*"
  ]
}
```

### Declaring the run's objective

The objective is one sentence that says what the run is for. To declare it from your own orchestrator, pass it to `start_run` with the declared provenance. The run's `execution_started` event carries it with provenance `declared`:

```python
from watchlight_core import IntentProvenance

async with await plugin.start_run(
    "research-agent",
    intent_objective="Collect the Q3 filings",
    intent_provenance=IntentProvenance.DECLARED,
) as handle:
    ...
```

A provenance is recorded only with its objective. `start_run` refuses a pair it cannot record as given, before the agent is resolved or a session is opened, so nothing is sent:

- With `IntentProvenance.DECLARED`, an `intent_objective` that is missing, `None`, or empty once whitespace is collapsed raises `ValueError`.
- With `IntentProvenance.ABSENT`, a non-empty `intent_objective` raises `ValueError`.
- An `intent_objective` that is not a string raises `TypeError`, whatever the provenance.
- An `intent_provenance` that is not an `IntentProvenance` (or its wire value, such as `"declared"`) raises `TypeError`.

To declare no objective, leave out both `intent_objective` and `intent_provenance`. With no provenance, `PLUGIN_DERIVED` or `PROXY_INFERRED`, an objective that is `None` or blank (for example, extracted from an empty prompt) records no objective and no provenance, and no `execution_started` event is sent for it.

The objective is recorded as every Watchlight package records it (`watchlight_core.truncate_intent_objective`): each run of whitespace, newlines included, becomes one space, the ends are stripped, and the text is cut to its first 256 UTF-8 bytes on a character boundary, with no trailing space. `"audit\n\tQ3   invoices"` is recorded as `"audit Q3 invoices"`. The same applies to the `inputText` the Lambda decorator sends.

### Two backends, same code

|  | Backend | Runs |
|---|---|---|
| **Developer Edition** | `InProcessClient` | The compiled engine, **in-process** — no server, no network |
| **Enterprise** | `ApdpClient` | The governed control plane — signed lineage, drift detection, fleet-wide governance |

Moving from local to production means pointing the plugin at the control plane:

```python
plugin = WatchlightBedrockPlugin("https://watchlight.your-company.example")
# The credential is loaded from the environment or your credential provider
# (for example WATCHLIGHT_CREDENTIAL_FILE); never put a key in source.
```

A run is refused with `AgentNotRegistered` only when the agent is not registered. When the server refuses the credential, refuses the request for its licence, or cannot be reached, `start_run` raises `GovernanceUnavailable` instead, so the reason is not mistaken for a missing agent.

## Errors

Branch on the error class and its `reason`, never on the message text.

| Error | Raised when |
|---|---|
| `BedrockToolUseRefused` | A tool use the model asked for was refused. `reason` says why; see [What a deny looks like](#what-a-deny-looks-like). |
| `HostedToolRefused` | A hosted tool or capability was denied, needs approval, or got no decision in time. The model or agent is not called. |
| `BedrockRequestRefused` | A request was refused before it was sent. `reason` is one of the values below. |
| `SdkModelOutdated` | A wrapped client's botocore service model lacks a field the checks read (`reason="sdk_model_outdated"`). |
| `RequestChangedAfterDecision` | A boto3 event handler changed a decided request (`reason="request_changed_after_decision"`). |
| `TransportCheckMissing` | Something replaced the request check as the client's transport (`reason="transport_check_missing"`). Wrap a fresh client. |
| `SdkInternalsUnsupported` | The client's botocore internals are not the ones the check reads (`reason="sdk_internals_unsupported"`). Also a `TypeError`. |
| `CustomOrchestrationObserved` | The trace showed custom orchestration (`reason="custom_orchestration_observed"`). The run ends. |
| `AgentNotRegistered` | The agent is not registered. |
| `GovernanceUnavailable` | The run could not be opened: the server refused the credential or its licence, or could not be reached, or the egress proxy could not start. `SidecarRunActive` is one kind. |
| `CredentialNotFound` | A credential is present but cannot be loaded. Raised when the plugin is built. |

`BedrockRequestRefused` carries one of these `reason` values:

| `reason` | Meaning |
|---|---|
| `agent_version_not_permitted` | No policy grants the agent version the alias resolves to. |
| `agent_definition_unreadable` | The agent's definition could not be read, or the call names no agent or alias. Check the `bedrock-agent` read permissions. |
| `custom_orchestration_observed` | The trace showed custom orchestration. The run was ended. |
| `custom_orchestration_unsupported` | The agent has a custom orchestration Lambda. |
| `draft_not_prepared` | The working draft is not the prepared draft that `DRAFT` runs. |
| `knowledge_base_unresolved` | A knowledge base on the call has no valid id. |
| `malformed` | The agent id is not a Bedrock agent id, or the session state, an action group or the model response could not be read. |
| `memory_unsupported` | The agent has memory enabled, its memory configuration could not be read, or the call passes `memoryId`. |
| `prompt_override_lambda_unsupported` | The agent has a prompt override Lambda. |
| `request_changed_after_decision` | A boto3 event handler changed a decided request. |
| `return_control_unsupported` | An action group returns control to your code, the call answers a return of control, or the agent returned control. |
| `sdk_internals_unsupported` | The client's botocore internals are not the ones the check reads. |
| `sdk_model_outdated` | The client's botocore service model lacks a field the checks read. |
| `session_attributes_conflict` | The call sets a session attribute whose name starts with `watchlight_`, which Watchlight sets itself. |
| `stored_prompt` | The model id is a Prompt Management ARN, which can carry its own tools. Pass the model id and the request instead. |
| `supervisor_unsupported` | The agent is a multi-agent supervisor. |
| `tool_use_not_covered` | InvokeModel tool use for a model other than Anthropic Claude, or streamed InvokeModel with tools. Use Converse or `converse_stream`. |
| `transport_check_missing` | The request check is not the client's transport any more. Wrap a fresh client. |
| `ungoverned_call` | A model or agent call was made on a wrapped client outside the wrapper. |
| `unreadable_body` | An InvokeModel body is not one JSON object, or repeats a key. |
| `unreadable_request` | The request parameters could not be copied. |

[Limits](#limits) says when each one applies.

## OpenTelemetry

The run's own events (its start and end, and the events the run handle
publishes) go through the exporter you pass as `otlp_exporter=`, else the one
the SDK builds from the `WL_OTLP_*` environment variables. The trace events this plugin publishes from a Bedrock
agent's response are exported only when you pass `otlp_exporter=` to
`WatchlightBedrockPlugin`. The `execution_started` it publishes with the run's
declared intent is never exported. The SDK README describes the
[settings, profiles and signals](https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/integrations/plugins/python/watchlight-core/README.md#opentelemetry-export).

## Limits

### What it enforces today

- **Action-group Lambdas (`@watchlight_bedrock_action`).** Every invocation is either authorized by Watchlight or refused. The decorator fails closed: a denial, an unreachable backend, or any error in the enforcement path returns a Bedrock-shaped refusal, and your Lambda body never runs. The refusal matches the event's style. A function-schema event (`function`) gets a `functionResponse` with an opaque text body. A plain policy deny, or an action outside `fallback_allowed_actions`, uses `responseState: "REPROMPT"` with the text "Watchlight: this action was refused. It did not run. Do not retry it.", so the agent continues. Everything else uses `"FAILURE"`, which ends the Bedrock session: a decision that ends the run (quarantine, terminate, sever_subtree, revoke, or one the plugin does not know), an authorization answer that cannot be read, an enforcement error, a run that cannot be opened, a Watchlight hand-off, no fallback root configured, a malformed event, or an unlisted agent. An API-schema event (`apiPath`) gets an `httpStatusCode` response whose JSON body says why: 400 for a malformed event (a missing or malformed `agent.id` included), 403 for any refusal of a well-formed event (a deny, a run-ending decision such as quarantine, an authorization answer that cannot be read, or a well-formed agent id that is not listed), 500 for an error raised in the enforcement path.
- **The agent id comes from your configuration, not the event.** The `agent.id` in a Bedrock event is not authenticated. The decorator requires `allowed_agent_ids`, an explicit, non-empty list of the ten-character Bedrock agent ids the Lambda serves, and raises `ValueError` at decoration without one. An event whose `agent.id` is missing, malformed or not listed is refused before any session opens. An event with no valid `actionGroup`, or with neither or both of `apiPath` and `function`, is refused the same way, and so is an `apiPath` that is not a plain schema path: an empty, `.` or `..` segment (so `//x`, `/a//` or `//`; one trailing `/`, as in AWS's example `/getWeather/{location}/`, and `/` alone are accepted), a `%` (percent encoding), a quote or backslash, or a control, format or line or paragraph separator character (Unicode categories Cc, Cf, Zl, Zp). Paths such as `/pets/{petId}` and `/v1.2/get-item` are accepted. Nothing in the event is defaulted. Events from the Lambda executors of an inline agent (`InvokeInlineAgent`) are refused unless they carry a listed ten-character `agent.id`. The list bounds which agent, and so which resource URI, an event can name; who can deliver an event at all is controlled by the Lambda resource policy shown in [Govern an action-group Lambda](#govern-an-action-group-lambda), which you must set.
- **Standalone root per invocation.** The decorator authorizes a call only under a root run it opens itself for that invocation (`fallback_agent_slug`). This root needs an explicit scope, `fallback_allowed_actions`: the list of `"{actionGroup}/{apiPath}"` names this Lambda may serve (the `apiPath` without its leading slash). Each entry must match the schema path exactly as Bedrock sends it, a trailing slash included: for the schema path `/getWeather/{location}/` the entry is `"weather/getWeather/{location}/"`, and `"weather/getWeather/{location}"` does not match it. The schema path `/` is the entry `"weather/"`. A call outside that list is refused before any session opens. A call inside it is still decided by Watchlight policy. The run is closed when the invocation ends. When it opens the run, the decorator sends the first 256 UTF-8 bytes of the event's `inputText` as the run's `intent_objective` (see "What leaves the process" below). `fallback_allowed_actions` is checked locally only. A grant that the server checks (the agent's registered `allowed_tools`, an application's tools, or a sub-agent's `allowed_tools`) names a Bedrock action by its full URI, `bedrock://agent/<agentId>/action/<actionGroup><apiPath>`, never by the `"{actionGroup}/{apiPath}"` name.
- **Hosted capabilities of Bedrock Agents.** Calls through `RunHandle.bedrock_agent_runtime()` read the agent's definition and authorize every hosted capability it enables before `invoke_agent` is called. See [Bedrock Agents: hosted capabilities](#bedrock-agents-hosted-capabilities).
- **`DRAFT` runs only when the working draft is the prepared draft.** A call that resolves to `DRAFT` (including the test alias `TSTALIASID`) runs the draft Bedrock last prepared, but the plugin reads the working draft. So such a call is refused (`BedrockRequestRefused`, `reason="draft_not_prepared"`) unless the agent's `agentStatus` is `PREPARED` and its `preparedAt` is at or after the `updatedAt` of the agent, of every action group (enabled or disabled) and of every knowledge-base association. A missing or unreadable timestamp refuses. Run `PrepareAgent` after each change to the draft, or invoke a numbered version. These values come from the same reads as the capability check, on every call. A change made between that read and the invocation is not seen by it; the trace watch covers custom orchestration in that window (see "Draft prepared between the read and the call" below). An action group deleted, or a knowledge base disassociated, after the agent was prepared leaves no `updatedAt` to compare, so it may not be detected until the next prepare. To avoid this, invoke a numbered version, or allow `bedrock:DeleteAgentActionGroup` and `bedrock:DisassociateAgentKnowledgeBase` only to the people who release agents.
- **The decided request is the request sent.** boto3 runs the client's event handlers after the plugin decides a call (`provide-client-params`, `before-parameter-build`, `before-endpoint-resolution`, `before-call`, `before-send`), and any of them can change the request. So wrapping a client with `bedrock_runtime()` or `bedrock_agent_runtime()` also checks every HTTP request that client sends, at its transport, against the request botocore builds from the decided parameters: the method; the host, path and query; the headers bound to request fields, every `X-Amzn-Bedrock-*` header, `Content-Type`, `Content-Encoding`, `X-Amz-Target` and any `Host` header; and the body, which must be exactly one JSON document with no duplicate key (compared by value and type), or the same bytes for a blob payload. Signing, user-agent, retry and trace headers are not compared. A request a handler changed (a tool or knowledge base added, another agent alias, another model, another host) is refused with `RequestChangedAfterDecision` (a `BedrockRequestRefused`, `reason="request_changed_after_decision"`) and nothing is sent. One decision covers one call: its retries share botocore's invocation id (`amz-sdk-invocation-id`) and are checked again, and a second call made under the same decision, even an identical one, is refused. A request sent on a wrapped client without a decision goes through only when its path, decoded once, has no further percent escape (double encoding), no `.` or `..` segment, no backslash (raw or encoded) and no control character, and the path as sent matches exactly one operation the client may make directly and no other operation (an encoded `/` inside an ARN stays part of its label, so `GetAsyncInvoke` and tag operations on an ARN still work); [Bedrock runtime tool use](#bedrock-runtime-tool-use-outside-bedrock-agents) lists those operations. Each call is checked against its own decision, so calls on one client from several threads or tasks are each checked correctly. A handler that answers a call itself, such as botocore's `Stubber`, sends nothing and is not refused. The check replaces only that client's own `_endpoint._send`; nothing else is patched. Before each governed call the wrapper verifies that the check is still the client's transport (the same `_endpoint`, `_send` and `http_session`); if not, the call is refused with `TransportCheckMissing` (`reason="transport_check_missing"`) and the check is not installed again: wrap a fresh client. A client whose botocore internals are not the ones the check reads (an asynchronous client such as aiobotocore's, a protocol other than rest-json, or no `_endpoint`, `_send`, `http_session` or `_serializer`) is refused when it is wrapped with `SdkInternalsUnsupported` (a `BedrockRequestRefused` and a `TypeError`, `reason="sdk_internals_unsupported"`). An `InvokeModel` body with a duplicate key is refused before the decision (`reason="unreadable_body"`). This catches a library or framework handler that changes a decided request; code in your process that deliberately replaces the client's transport between the check and the send is out of its reach, and the Watchlight proxy is the control for that.
- **Orchestrator hand-off is refused today.** `bedrock_agent_runtime()` passes the Watchlight session and agent ids to the Lambda, but no run credential crosses the AWS boundary, by design. Without that credential the Lambda cannot act under the orchestrator's run, so the decorator refuses any invocation that carries Watchlight session attributes. **Known limit in 0.4.0:** every `bedrock_agent_runtime().invoke_agent` call adds those attributes, so the action-group Lambdas (decorated with `@watchlight_bedrock_action`) behind an agent you invoke through `bedrock_agent_runtime()` refuse every tool call until a scoped hand-off ships. The hosted capabilities of that agent are still decided. The standalone root above serves Lambdas behind an agent invoked without `bedrock_agent_runtime()`. A later release adds an explicit opt-out that sends no hand-off attributes, so the Lambda acts as its own standalone root.
- **Multi-agent collaborators are refused, not run as roots.** A collaborator invoked with a Watchlight parent reference is refused, because a governed cross-process spawn (with an attenuated child scope) is not available yet. A partial parent reference is refused as well. Neither ever falls back to a fresh root.
- **Agent memory is refused.** Bedrock agent memory keeps content across sessions, which the plugin cannot scope to a run. So `invoke_agent` is refused (`BedrockRequestRefused`, `reason="memory_unsupported"`) when the agent version it resolves to has memory enabled (`memoryConfiguration.enabledMemoryTypes` not empty, read from `GetAgent` for `DRAFT` and `GetAgentVersion` for a numbered version) or a memory configuration that cannot be read, and when the call passes `memoryId`, whatever its value. A call with `memoryId` is refused before anything is read or sent. A missing `memoryConfiguration` means memory is not enabled (it is optional in the service model). Reading or deleting stored memory (`get_agent_memory`, `delete_agent_memory`) is refused as an ungoverned call (see [Bedrock Agents: hosted capabilities](#bedrock-agents-hosted-capabilities)).
- **The decorator's event loop.** Each step of a decorated invocation runs on one event loop per process, owned by a background thread, so the cached HTTP client keeps its connections across warm invocations. The handler works from any thread, from several threads at once, from code that already runs an event loop, and in a forked child. Each step is bounded by the Lambda's remaining time (see [Credentials and handlers](#credentials-and-handlers)); a step that does not finish in time is refused and the body does not run.
- **Bedrock Agents' own planning and model turns are not gated.** Bedrock plans server-side. For Bedrock Agents, the plugin governs the hosted capabilities the agent may use and the tool calls that reach your Lambdas, not the model's reasoning. Workloads that call the Bedrock runtime themselves are covered in [Bedrock runtime tool use](#bedrock-runtime-tool-use-outside-bedrock-agents).
- **What leaves the process.** Argument values never do: an authorization request carries argument names, count and declared types only. From a decorated Lambda, each authorization request carries the action (`{actionGroup}/{apiPath}`), the resource URI (`bedrock://agent/<agentId>/action/<actionGroup><apiPath>`), the tenant id, and the event's agent id, agent alias (when present), action group, `apiPath` and `httpMethod`. A declared intent is not added: the `watchlight_intent/declare_intent` tool records it under the session's `watchlight_session_id` attribute, but the decorator looks it up under the id of the run it opens for each invocation, and the two never match, so the declared objective, category and justification are not sent with these requests in 0.4.0. **Prompt text also leaves the process:** the decorator sends the event's `inputText`, with each run of whitespace collapsed to one space, trimmed, and cut to its first 256 UTF-8 bytes, as the run's `intent_objective` when it opens the run (on the `execution_started` event, marked as plugin-derived). It is not redacted, so do not put secrets or personal data in the prompt if that text must stay in your account. A later release makes this opt-in.
- **Egress.** When a Watchlight proxy URL is configured (`connect_proxy_url` or `WATCHLIGHT_PROXY_URL`), `start_run` refuses the run with `GovernanceUnavailable` if Watchlight issued no proxy token or the local CONNECT sidecar fails to start. It never falls back to direct egress. **One governed run per process.** While a run owns the egress proxy, starting another run in the same process raises `SidecarRunActive` (a `GovernanceUnavailable`) and leaves the running one as it is. The owning run releases it when it ends, or when its session expires (`ttl_seconds`, 3600 by default) if it is never completed. Once the owner has ended, its proxy answers every new CONNECT with 403, so traffic fails rather than going direct. Run concurrent governed runs in separate processes.

### Limits of the Bedrock API

- **Alias repointing.** `invoke_agent` takes an alias, not a version. The plugin resolves the alias and gates that version just before the call, but if someone points the alias at another version in the moment between the two, Bedrock runs a version that was not gated. To close this, give the alias a pinned version and allow `bedrock:UpdateAgentAlias` only to the people who release agents.
- **Draft prepared between the read and the call.** For a call that resolves to `DRAFT`, the plugin reads the draft and checks that it is the prepared draft just before `invoke_agent`. If someone prepares the agent again in the moment between the two, Bedrock runs a draft that was not read. The trace check covers custom orchestration in that window, and the next call reads the new draft. To close it, allow `bedrock:PrepareAgent` only to the people who release agents, as with `bedrock:UpdateAgentAlias` for an alias, or invoke a numbered version.
- **Deleted action groups and disassociated knowledge bases on `DRAFT`.** An action group deleted, or a knowledge base disassociated, after the agent was prepared leaves no `updatedAt` to compare, so it may not be detected until the next prepare. To avoid this, invoke a numbered version, or allow `bedrock:DeleteAgentActionGroup` and `bedrock:DisassociateAgentKnowledgeBase` only to the people who release agents.
- **Custom orchestration on a numbered version.** Bedrock reports the orchestration type only for the working draft, not for a numbered version. So the plugin cannot tell whether a version was created while the draft used a custom orchestration Lambda. That is why a numbered version runs only when your policy grants it: whoever writes the grant attests how that version was built. The plugin also still refuses a numbered version when the current draft uses custom orchestration. Allow `bedrock:UpdateAgent`, `bedrock:CreateAgentVersion` and `bedrock:UpdateAgentAlias` only to the people who also write Watchlight policy, or require a review for them.

### Which Bedrock workloads are covered

| Workload | Covered |
|---|---|
| Bedrock Agents action-group Lambdas | Yes, with `@watchlight_bedrock_action`; refused behind an agent invoked through `bedrock_agent_runtime()` in 0.4.0 (see "Orchestrator hand-off is refused today") |
| Bedrock Agents hosted capabilities (`invoke_agent`, `invoke_inline_agent`) | Yes, through `bedrock_agent_runtime()` |
| Supervisor agents and inline collaborators | **Refused** |
| `converse` with tools | Yes |
| `converse_stream` with tools | Yes |
| `invoke_model`, Anthropic Claude (Messages API) with tools | Yes |
| `invoke_model` without tools, any model | Passed through (there is no tool use to govern) |
| `invoke_model` with tools, any other model family | **Refused** (use `converse`) |
| `invoke_model_with_response_stream` with tools | **Refused** (use `converse_stream`); without tools it is passed through |
| A Prompt Management ARN as `modelId` | **Refused**: a stored prompt can carry its own tools |
| `invoke_model_with_bidirectional_stream`, `start_async_invoke` | **Refused** on a governed client |
| Frameworks that call Bedrock for you (Strands, LangGraph and others) | Use that framework's Watchlight plugin |
| Bedrock agent memory (`memoryConfiguration`, `memoryId`) | **Refused** |
| Return of control (`customControl: RETURN_CONTROL`) | **Refused** (planned) |
| User confirmation (`requireConfirmation` / `x-requireConfirmation`), Lambda action groups included | **Refused** (planned): the confirmation returns control |
| Amazon Bedrock AgentCore | Not covered by this plugin. Code you deploy to AgentCore Runtime with a framework Watchlight supports can use that framework's plugin; the AgentCore harness, Gateway and Memory are not covered. |
| Tool calls your code parses out of free text | Not visible at this layer; not governed |
| A boto3 client you never wrapped | Not governed: wrap every `bedrock-runtime` client your agent uses |

Refused means the request is never sent: the plugin fails closed on anything it cannot read.

## Links

- Documentation: https://docs.watchlight.ai/de
- Website: https://watchlight.ai

## License

Apache-2.0
