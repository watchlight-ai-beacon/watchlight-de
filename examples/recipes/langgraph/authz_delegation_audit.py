"""Deterministic authorization, delegation limits and a value-free audit trail
for a LangGraph agent.

    pip install watchlight-langgraph "watchlight-engine>=0.2.5,<0.3"
    python examples/recipes/langgraph/authz_delegation_audit.py

What it shows, with the Developer Edition engine running in this process (no
server, no network, no API key):

1. A Cedar policy that permits two tools for two named agents. Nothing else is
   permitted, so every other tool call is denied (deny by default).
2. A LangGraph ``StateGraph`` whose tools run through ``ToolNode``. While a
   governed run is open, the plugin decides every tool ``ToolNode`` runs before
   it runs: an allowed tool runs, a denied tool raises ``ToolDenied`` and its
   body never runs.
3. A sub-agent spawned with ``spawn_subagent``: it may run only the tools its
   parent granted it, even where the policy would permit more.
4. The audit trail: value-free lineage records, with no tool argument values.

The model is LangChain's deterministic ``GenericFakeChatModel``, so the recipe
gives the same result on every run. In your application, use a supported chat
model class (``ChatAnthropic``, ``ChatOpenAI``, ``AzureChatOpenAI``,
``ChatXAI`` or ``ChatGoogleGenerativeAI``); the gate is the same.
"""

from __future__ import annotations

# [start:imports]
import asyncio
import json
import tempfile
from pathlib import Path
from typing import Annotated, List, TypedDict

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from watchlight_core import ChildIntent, InProcessClient
from watchlight_langgraph import WatchlightLangGraphPlugin
from watchlight_langgraph.governance import ToolDenied
# [end:imports]

# [start:policy]
# The plugin asks for Action::"execute" on Resource::"<tool name>". The agent
# is Agent::"<uuid>"; principal.name is the slug the run was started with.
# Only these two permits exist, so every other tool, and every other agent,
# is denied.
POLICIES = [
    {
        "name": "research-tools",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"search_docs") '
            'when { ["research-agent", "summarizer"].contains(principal.name) };'
        ),
    },
    {
        "name": "report-tool",
        "code": (
            'permit(principal is Agent, action == Action::"execute", '
            'resource == Resource::"send_report") '
            'when { ["research-agent", "summarizer"].contains(principal.name) };'
        ),
    },
]
# [end:policy]

#: The tool bodies that actually ran, to prove a denied body never runs.
RAN: List[str] = []


# [start:tools]
@tool
def search_docs(query: str) -> str:
    """Search the internal documentation."""
    RAN.append("search_docs")
    return "3 matching documents"


@tool
def send_report(recipient: str) -> str:
    """Send the research report."""
    RAN.append("send_report")
    return "report sent"


@tool
def delete_records(table: str) -> str:
    """Delete every record in a table."""
    RAN.append("delete_records")
    return "deleted"


TOOLS = [search_docs, send_report, delete_records]
# [end:tools]


# [start:graph]
class State(TypedDict):
    messages: Annotated[List[BaseMessage], add_messages]


def build_graph(tool_name: str, args: dict):
    """A model node that asks for one tool call, then the ToolNode that runs it.

    The fake model returns a scripted tool call and binds no tools. With a real
    model you would use ``create_agent(model, TOOLS)``; its tools also run
    through ToolNode, so the same gate decides them.
    """
    model = GenericFakeChatModel(
        messages=iter([AIMessage(content="", tool_calls=[{"name": tool_name, "args": args, "id": "call-1"}])])
    )

    def agent(state: State) -> dict:
        return {"messages": [model.invoke(state["messages"])]}

    graph = StateGraph(State)
    graph.add_node("agent", agent)
    graph.add_node("tools", ToolNode(TOOLS))
    graph.set_entry_point("agent")
    graph.add_edge("agent", "tools")
    graph.add_edge("tools", END)
    return graph.compile()
# [end:graph]


async def main() -> None:
    audit_path = Path(tempfile.mkdtemp()) / "audit.jsonl"

    # [start:plugin]
    plugin = WatchlightLangGraphPlugin(
        # The Developer Edition engine, in this process. Without a policy that
        # permits a call, the call is denied.
        governance=InProcessClient(POLICIES, audit_path=str(audit_path)),
        # Only for this recipe: the deterministic fake model is not a supported
        # provider class, so it is listed as plain chat. It binds no tools.
        allowed_model_classes=[
            "langchain_core.language_models.fake_chat_models:GenericFakeChatModel"
        ],
    )
    # [end:plugin]

    # [start:run]
    async with await plugin.start_run(agent_slug="research-agent") as run:
        # Value-free tool and model events. Declare the operator's objective
        # here, before the run's first call: a later or conflicting
        # declaration raises WatchlightContractError.
        run.callback_handler(
            async_handler=True,
            declared_intent_objective="Find and summarise the revenue docs",
        )

        # Allowed: the policy permits search_docs for research-agent.
        result = await build_graph("search_docs", {"query": "quarterly revenue"}).ainvoke(
            {"messages": [HumanMessage("Find the revenue docs")]}
        )
        print("ALLOW search_docs ->", result["messages"][-1].content)

        # Denied: no policy permits delete_records. ToolDenied is raised and
        # the tool body never runs.
        try:
            await build_graph("delete_records", {"table": "customers"}).ainvoke(
                {"messages": [HumanMessage("Clean up the customers table")]}
            )
            raise SystemExit("delete_records must be denied")
        except ToolDenied as denied:
            print("DENY  delete_records ->", denied)
        assert "delete_records" not in RAN, "a denied tool body must never run"
        # [end:run]

        # [start:subagent]
        # The sub-agent may run only search_docs, although the policy would
        # also permit send_report for it.
        child = await run.spawn_subagent(
            "summarizer",
            child_intent=ChildIntent(category="research", objective="Summarise the revenue docs"),
            allowed_tools=["search_docs"],
            max_depth=0,  # the sub-agent may not spawn further sub-agents
        )
        async with child:
            result = await build_graph("search_docs", {"query": "revenue summary"}).ainvoke(
                {"messages": [HumanMessage("Summarise")]}
            )
            print("ALLOW summarizer search_docs ->", result["messages"][-1].content)

            # Outside the sub-agent's grant: denied, and the body never runs.
            try:
                await build_graph("send_report", {"recipient": "finance"}).ainvoke(
                    {"messages": [HumanMessage("Send the summary")]}
                )
                raise SystemExit("send_report must be denied for the sub-agent")
            except ToolDenied as denied:
                print("DENY  summarizer send_report ->", denied)
        assert "send_report" not in RAN, "a tool outside the sub-agent's grant must never run"
        # [end:subagent]

    # [start:audit]
    # The audit trail: one JSON object per line, for the run, the sub-agent and
    # each model and tool call. Records carry event types, ids, tool names,
    # decisions and counts, never argument values or prompt text.
    records = [json.loads(line) for line in audit_path.read_text().splitlines() if line.strip()]
    for record in records:
        payload = record.get("payload") or {}
        print(
            "AUDIT",
            record.get("event_type") or record.get("event"),
            (payload.get("tool") or {}).get("identifier") or record.get("resource") or "-",
            record.get("decision") or payload.get("decision") or payload.get("error_type") or "-",
            {k: payload[k] for k in ("actions_taken", "actions_denied") if k in payload} or "",
        )
    assert "quarterly revenue" not in audit_path.read_text(), "no argument value is recorded"
    # [end:audit]

    # The denials are in the trail: the denied tool call and the sub-agent's
    # out-of-scope call, each as a Deny.
    assert any(
        (r.get("event_type") or r.get("event")) == "tool_call_observed"
        and ((r.get("payload") or {}).get("tool") or {}).get("identifier") == "delete_records"
        and (r.get("decision") or (r.get("payload") or {}).get("decision")) == "Deny"
        for r in records
    )
    assert any(r.get("event") == "scope_violation_observed" and r.get("decision") == "Deny" for r in records)
    assert RAN == ["search_docs", "search_docs"], RAN



# [start:otlp]
# Optional: export the run's value-free lineage to your own OpenTelemetry
# collector as well. Not run here (it needs a collector, and
# `pip install "watchlight-agent-sdk[otlp]"`). Set the variables before the
# process starts:
#
#   # off (default) | metrics | standard | governance. Any other value logs a
#   # warning and turns export off, so check the spelling.
#   export WL_OTLP_PROFILE=standard
#   # Your collector's OTLP/HTTP base URL. With a profile other than off, a
#   # missing or malformed URL raises OtlpConfigurationError when
#   # InProcessClient(...) is built.
#   export WL_OTLP_ENDPOINT=http://otel-collector:4318
#   # Comma-separated key=value pairs sent with each export. An entry without
#   # "=" is dropped. Read the value from your secret store.
#   export WL_OTLP_HEADERS="x-api-key=<read it from your secret store>"
# [end:otlp]


if __name__ == "__main__":
    asyncio.run(main())
