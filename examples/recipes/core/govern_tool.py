"""Fail-closed authorization, delegation limits and a value-free audit trail for
any Python agent, with the ``watchlight`` package's ``@govern.tool`` decorator.

    pip install watchlight
    python examples/recipes/core/govern_tool.py

Use this when your framework has no Watchlight plugin (for example CrewAI,
AutoGen or the OpenAI Agents SDK): decorate each tool function, then register
the decorated function with your framework as usual. Every call is decided by
the in-process engine before the body runs.

What it shows:

1. Policies that permit two tools; everything else is denied.
2. An allowed tool runs; a denied tool raises ``Denied`` and its body never runs.
3. A sub-agent created with ``delegate``: it may call only the tools its scope
   grants, its calls carry the delegation chain for policies to read, and a
   child scope can never be wider than its parent's (``AttenuationDenied``).
4. The value-free audit trail.
"""

from __future__ import annotations

# [start:imports]
import json
import tempfile
from pathlib import Path
from typing import List

from watchlight import AttenuationDenied, Denied, Watchlight
# [end:imports]

#: The tool bodies that actually ran, to prove a denied body never runs.
RAN: List[str] = []


def main() -> None:
    audit_dir = Path(tempfile.mkdtemp())

    # [start:governor]
    # One governor per policy set. `agent` names the agent on every record.
    # A governor with no policies denies every call.
    govern = Watchlight(agent="research-agent", audit_dir=str(audit_dir))
    # [end:governor]

    # [start:policy]
    # @govern.tool asks for Action::"<intent>" on Resource::"tool/<function name>".
    # The SDK sets context.actor (the agent making the call) and
    # context.actor_chain (the delegation chain, root first); a caller cannot
    # set or change either.
    govern.allow(
        'permit(principal, action == Action::"search", resource == Resource::"tool/search_docs") '
        'when { context.actor_chain.contains("research-agent") };',
        name="search-docs",
    )
    govern.allow(
        'permit(principal, action == Action::"report", resource == Resource::"tool/send_report") '
        'when { context.actor == "research-agent" };',
        name="send-report-root-only",
    )
    assert govern.has_policies
    # [end:policy]

    # [start:tools]
    @govern.tool(intent="search")
    def search_docs(query: str) -> str:
        RAN.append("search_docs")
        return "3 matching documents"

    @govern.tool(intent="report")
    def send_report(recipient: str) -> str:
        RAN.append("send_report")
        return "report sent"

    @govern.tool(intent="delete")  # governed, but no policy permits it
    def delete_records(table: str) -> str:
        RAN.append("delete_records")
        return "deleted"
    # [end:tools]

    # [start:run]
    print("ALLOW", search_docs("quarterly revenue"))
    print("ALLOW", send_report("finance"))
    try:
        delete_records("customers")
        raise SystemExit("delete_records must be denied")
    except Denied as denied:
        print("DENY ", denied)
    assert "delete_records" not in RAN, "a denied tool body must never run"
    # [end:run]

    # [start:delegate]
    # A sub-agent under a root scope. Its records carry
    # actor_chain = ["research-agent", "summarizer"].
    root = govern.scope(tools=["search_docs", "send_report"])
    summarizer = govern.delegate(root, "summarizer", tools=["search_docs"])

    # A delegated governor checks each tool's function name against its scope
    # before the policy, so the sub-agent's tools keep the names it grants.
    def summarizer_tools():
        @summarizer.tool(intent="search")
        def search_docs(query: str) -> str:
            RAN.append("summarizer_search")
            return "2 matching documents"

        @summarizer.tool(intent="report")
        def send_report(recipient: str) -> str:
            RAN.append("summarizer_report")
            return "report sent"

        return search_docs, send_report

    summarizer_search, summarizer_report = summarizer_tools()
    print("ALLOW summarizer", summarizer_search("revenue summary"))

    # A child can never hold more than its parent: widening is refused.
    try:
        govern.delegate(summarizer, "mailer", tools=["send_report"])
        raise SystemExit("a wider child scope must be refused")
    except AttenuationDenied as refused:
        print("DENY  mailer scope", refused.violations)

    # Outside the sub-agent's scope: denied before the policy is asked, and the
    # sub-agent is invalidated, so every later call through it is denied too.
    try:
        summarizer_report("finance")
        raise SystemExit("send_report must be denied for the sub-agent")
    except Denied as denied:
        print("DENY  summarizer", denied)
    assert "summarizer_report" not in RAN, "the sub-agent's denied call must never run"
    # [end:delegate]

    # [start:audit]
    # One JSON object per decision and per scope, never an argument value.
    # Pass audit_sink= to also send every record to your own store.
    audit_file = audit_dir / "audit.jsonl"
    for line in audit_file.read_text().splitlines():
        record = json.loads(line)
        print("AUDIT", record["event"], record.get("agent"), record["resource"], record["decision"])
    assert "quarterly revenue" not in audit_file.read_text(), "no argument value is recorded"
    # [end:audit]

    assert RAN == ["search_docs", "send_report", "summarizer_search"], RAN


if __name__ == "__main__":
    main()
