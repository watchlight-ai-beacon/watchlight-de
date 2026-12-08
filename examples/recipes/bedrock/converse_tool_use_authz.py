"""Deterministic, fail-closed authorization of Amazon Bedrock Converse tool use,
with a value-free audit trail.

    pip install watchlight-bedrock boto3 "watchlight-engine>=0.2.5,<0.3"
    python examples/recipes/bedrock/converse_tool_use_authz.py

What it shows, with the Developer Edition engine running in this process (no
server, no network, no AWS account, no API key):

1. A Cedar policy that permits one tool for one named agent. Nothing else is
   permitted, so every other tool call is denied (deny by default).
2. A ``bedrock-runtime`` client wrapped with ``run.bedrock_runtime(...)``.
   Every ``toolUse`` the model asks for is decided before your code sees it:
   an allowed turn is returned and your code runs the tool; a denied turn
   raises ``BedrockToolUseRefused``, the response is withheld, and the tool
   body never runs.
3. The audit trail: value-free lineage records, with no tool argument values.

The model's answers come from botocore's ``Stubber``, so nothing is sent to
AWS and the recipe gives the same result on every run. The client is unsigned
(``signature_version=UNSIGNED``) because the stub needs no credentials; in
your application, create the client as usual and let boto3 find credentials
from its normal chain. Never put AWS keys in code.
"""

from __future__ import annotations

# [start:imports]
import asyncio
import json
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List

import boto3
from botocore import UNSIGNED
from botocore.config import Config
from botocore.stub import Stubber
from watchlight_bedrock import BedrockToolUseRefused, WatchlightBedrockPlugin
from watchlight_core import InProcessClient
# [end:imports]

# [start:policy]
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
# [end:policy]

MODEL_ID = "anthropic.claude-sonnet-4-5-20250929-v1:0"

#: The tool bodies that actually ran, to prove a denied body never runs.
RAN: List[str] = []


def lookup_balance(account: str) -> str:
    RAN.append("lookup_balance")
    return "balance: 120.00"


def send_payment(account: str, amount: float) -> str:
    RAN.append("send_payment")
    return "sent"


TOOLS: Dict[str, Callable[..., str]] = {"lookup_balance": lookup_balance, "send_payment": send_payment}


def _spec(name: str) -> dict:
    # Declare every argument: an argument the schema does not declare is refused.
    props = {"account": {"type": "string"}, "amount": {"type": "number"}}
    return {"toolSpec": {"name": name, "description": name, "inputSchema": {"json": {"type": "object", "properties": props}}}}


TOOL_CONFIG = {"tools": [_spec("lookup_balance"), _spec("send_payment")]}


def model_asks_for(name: str, args: Dict[str, Any]) -> dict:
    """A Converse response in which the model asks for one tool call."""
    use = {"toolUse": {"toolUseId": f"tu_{name}", "name": name, "input": args}}
    return {
        "output": {"message": {"role": "assistant", "content": [use]}},
        "stopReason": "tool_use",
        "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
        "metrics": {"latencyMs": 1},
    }


async def main() -> None:
    audit_path = Path(tempfile.mkdtemp()) / "audit.jsonl"

    # [start:plugin]
    plugin = WatchlightBedrockPlugin()
    # The Developer Edition engine, in this process. Without a policy that
    # permits a call, the call is denied.
    plugin.apdp = InProcessClient(POLICIES, audit_path=str(audit_path))
    # [end:plugin]

    client = boto3.client("bedrock-runtime", region_name="us-east-1", config=Config(signature_version=UNSIGNED))
    stub = Stubber(client)
    stub.add_response("converse", model_asks_for("lookup_balance", {"account": "acct-4111"}))
    stub.add_response("converse", model_asks_for("send_payment", {"account": "acct-4111", "amount": 950}))
    stub.activate()

    # [start:run]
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
    # [end:run]
    stub.assert_no_pending_responses()

    # [start:audit]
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
    # [end:audit]

    observed = [r for r in records if r.get("event_type") == "tool_call_observed"]
    assert [r["payload"]["decision"] for r in observed] == ["Allow", "Deny"], "the denial is in the trail"
    assert RAN == ["lookup_balance"], RAN


if __name__ == "__main__":
    asyncio.run(main())
