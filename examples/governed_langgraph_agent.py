#!/usr/bin/env python3
"""Govern a LangGraph agent's tool calls in-process — zero infrastructure.

    pip install 'watchlight[langgraph]>=0.15.1'
    python examples/governed_langgraph_agent.py

Runs offline — no API key required (the tool bodies are stand-ins; see note below).

Expected output:

    watchlight: research-agent governed in-process (dev mode, zero infra)
    watchlight: ALLOW  read   tool/web_search
    results for: Q1 2026 compliance benchmarks
    watchlight: DENY   write  tool/transfer_funds     (denied before it executed)

This uses the SAME ``WatchlightLangGraphPlugin`` you ship to production — here
wired to the in-process engine via ``watchlight.langgraph.governed_plugin``.
Only the ``read`` action is permitted by ``framework.policy.json``; the
``transfer_funds`` tool is refused by the Cedar engine BEFORE its body runs.

Going to production is one environment variable, not a rewrite:

    WATCHLIGHT_APDP_URL=https://apdp.your-org:8081 python examples/governed_langgraph_agent.py

— the identical code then authorizes against a running policy service.

The tool bodies here are stand-ins so the example runs with no model/API key;
in a real graph you thread ``handle.authorize_action(...)`` into your tool nodes.
The run's objective is declared with ``handle.callback_handler(
declared_intent_objective=...)`` at the top of the block, before the first call.
"""

import asyncio
import pathlib

from watchlight.langgraph import governed_plugin

POLICY = pathlib.Path(__file__).parent / "framework.policy.json"


async def web_search(query: str) -> str:
    return f"results for: {query}"


async def transfer_funds(to: str, amount: int) -> str:  # never runs — denied first
    return f"transferred {amount} to {to}"


async def main() -> None:
    plugin = governed_plugin(POLICY)
    print("watchlight: research-agent governed in-process (dev mode, zero infra)")

    async with await plugin.start_run("research-agent") as handle:
        # Declare the operator's objective before the run's first call
        # (watchlight-langgraph 0.7). The run's one execution_started carries
        # it; a later or conflicting declaration raises WatchlightContractError.
        handle.callback_handler(declared_intent_objective="Research Q1 2026 compliance benchmarks")

        # ALLOW — the policy permits the "read" action.
        if await handle.authorize_action("read", "tool/web_search"):
            print("watchlight: ALLOW  read   tool/web_search")
            print(await web_search("Q1 2026 compliance benchmarks"))

        # DENY — no policy permits "write"; the engine refuses BEFORE the body.
        if await handle.authorize_action("write", "tool/transfer_funds"):
            await transfer_funds("acct-999", 10_000)  # unreachable
        else:
            print(
                "watchlight: DENY   write  tool/transfer_funds"
                "     (denied before it executed)"
            )

    print("\nlineage written to .watchlight/audit.jsonl (value-free)")


if __name__ == "__main__":
    asyncio.run(main())
