"""Require a declared intent before a LangChain agent's tool calls run.

    pip install watchlight-langchain "watchlight-engine>=0.2.5,<0.3"
    python examples/recipes/langchain/greenfield_declared_intent.py

What it shows, with the Developer Edition engine running in this process (no
server, no network, no API key):

1. Greenfield mode: the agent is given the ``watchlight.declare_intent`` tool.
2. A ``forbid`` policy that reads ``context.execution.intent_provenance``. The
   engine sets it on every decision: ``declared`` once the run has declared
   its intent through the tool, else ``absent``. So a tool call made before a
   declaration is refused, and the same call after one is allowed.
3. The declare-intent call itself is never decided by policy, and the policy
   names it anyway, so it stays allowed whatever else the policy says.

The model is a scripted subclass of LangChain's deterministic
``GenericFakeChatModel``: it replays scripted tool calls and binds no tools.
In your application, use a supported chat model class; the gate is the same.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any, Dict, List

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from watchlight_core import DECLARE_INTENT_TOOL_NAME, InProcessClient
from watchlight_langchain import WatchlightLangChainPlugin, create_governed_agent

# The plugin asks for Action::"execute" on Resource::"<tool name>".
POLICIES = [
    {
        "name": "research-search",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"search_docs") '
            'when { principal.name == "research-agent" };'
        ),
    },
    {
        # Greenfield: refuse every tool call until the run has declared its
        # intent. The declare-intent tool is named so that it always stays
        # allowed.
        "name": "greenfield-require-declared-intent",
        "code": (
            'forbid(principal, action == Action::"execute", resource) '
            'when { resource != Resource::"watchlight.declare_intent" && '
            'resource != Resource::"watchlight_declare_intent" } '
            'unless { context has execution && context.execution has intent_provenance && '
            'context.execution.intent_provenance == "declared" };'
        ),
    },
]

REFUSED = "Watchlight refused this action. The tool did not run."

#: The tool bodies that actually ran, to prove a refused body never runs.
RAN: List[str] = []


@tool
def search_docs(query: str) -> str:
    """Search the internal documentation."""
    RAN.append("search_docs")
    return f"3 documents match {query!r}"


class ScriptedChatModel(GenericFakeChatModel):
    """Replays scripted tool calls; binds no tools."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self


def scripted(*calls: Dict[str, Any]) -> ScriptedChatModel:
    turns = [
        AIMessage(content="", tool_calls=[{**call, "type": "tool_call"}]) for call in calls
    ]
    return ScriptedChatModel(messages=iter(turns + [AIMessage(content="done")]))


SEARCH = {"name": "search_docs", "args": {"query": "retention policy"}, "id": "c1"}
DECLARE = {
    "name": DECLARE_INTENT_TOOL_NAME,
    "args": {"objective": "Find the retention policy", "category": "research"},
    "id": "d1",
}


async def run(plugin: WatchlightLangChainPlugin, *calls: Dict[str, Any]) -> List[ToolMessage]:
    agent = create_governed_agent(
        scripted(*calls), [search_docs], agent_slug="research-agent", plugin=plugin
    )
    out = await agent.ainvoke({"messages": [{"role": "user", "content": "Find the retention policy."}]})
    return [m for m in out["messages"] if isinstance(m, ToolMessage)]


async def main() -> None:
    audit = Path(tempfile.mkdtemp()) / "audit.jsonl"
    plugin = WatchlightLangChainPlugin(
        governance=InProcessClient(POLICIES, audit_path=str(audit)),
        intent_enforcement_mode="greenfield",
        # Only for this recipe: the scripted model is listed as plain chat.
        allowed_model_classes=[f"{__name__}:ScriptedChatModel"],
        log_decisions=False,
    )

    # 1. No declaration: the policy permits search_docs, and the greenfield
    #    forbid refuses it, because the run's intent provenance is "absent".
    (search,) = await run(plugin, SEARCH)
    assert search.content == REFUSED, "an undeclared call must be refused"
    assert RAN == [], "a refused tool body never runs"
    print("before a declaration:", search.name, search.status)

    # 2. Declared first: the declaration is allowed, and the same call runs.
    declare, search = await run(plugin, DECLARE, SEARCH)
    assert declare.status == "success", "the declare-intent call is never refused"
    assert search.status == "success" and RAN == ["search_docs"]
    print("after a declaration: ", search.name, search.status)


if __name__ == "__main__":
    asyncio.run(main())
