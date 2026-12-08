# Govern an agent you already have

Adding Watchlight to an agent framework is covered on one page:
[Add Watchlight to an agent you already have](integrations.md).

That page has, for each framework, the install line, a complete program with an
allowed and a denied call, what the deny looks like and the error to catch:

- [LangChain](integrations.md#langchain)
- [LangGraph](integrations.md#langgraph), including
  [declaring the run's objective first](integrations.md#langgraph-declare-the-runs-objective-first)
- [DeepAgents](integrations.md#deepagents)
- [Pydantic AI and the Claude Agent SDK](integrations.md#pydantic-ai-and-the-claude-agent-sdk)
- [Google ADK](integrations.md#google-adk)
- [Strands Agents](integrations.md#strands-agents)
- [AWS Bedrock](integrations.md#aws-bedrock)
- [Microsoft Agent Framework](integrations.md#microsoft-agent-framework)

It also covers where the backend comes from
([`WATCHLIGHT_APDP_URL`](integrations.md#moving-to-enterprise-watchlight_apdp_url)),
[what a plugin run records](integrations.md#what-the-plugin-records),
[per-call governance on the run handle](integrations.md#per-call-governance-goes-on-the-run-handle)
and [writing a policy that matches a plugin's agent](integrations.md#write-a-policy-that-matches-a-plugins-agent).
