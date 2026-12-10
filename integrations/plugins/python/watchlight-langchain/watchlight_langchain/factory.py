"""``create_governed_agent``: a LangChain ``create_agent`` agent, governed.

The factory is the one way to build a governed agent in v0.1. It calls
``langchain.agents.create_agent`` with the Watchlight lifecycle middleware
first and the Watchlight gate middleware last around your own middleware,
and returns the compiled graph re-classed so that every invocation is
tracked and closed on every exit (see :mod:`watchlight_langchain._lifecycle`).
"""

from __future__ import annotations

from typing import Any, Optional, Sequence

from . import _lifecycle as lc
from .middleware import WatchlightGateMiddleware, WatchlightLifecycleMiddleware
from .plugin import DEFAULT_TTL_SECONDS, WatchlightLangChainPlugin, _check_ttl
from .subagents import _check_middleware, prepare_tools


def create_governed_agent(
    model: Any,
    tools: Optional[Sequence[Any]] = None,
    *,
    agent_slug: str,
    plugin: Optional[WatchlightLangChainPlugin] = None,
    middleware: Sequence[Any] = (),
    subagents: Optional[Sequence[Any]] = None,
    goal_id: Optional[str] = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    **create_agent_kwargs: Any,
) -> Any:
    """Build a governed LangChain agent.

    Args:
        model: As for ``create_agent``: a chat model or a
            ``"provider:model"`` string.
        tools: As for ``create_agent``.
        agent_slug: The registered Watchlight agent this agent runs as.
            Configuration only: never taken from a prompt.
        plugin: The plugin. Defaults to
            :meth:`WatchlightLangChainPlugin.from_env`, which raises
            :class:`BackendNotConfigured` without ``WATCHLIGHT_APDP_URL``.
        middleware: Your own middleware. They run between the Watchlight
            lifecycle middleware (first) and the Watchlight gate (last): a
            tool or model call is decided on the request your middleware
            pass on, and a retry of yours gets one decision per attempt.
        subagents: Governed sub-agents, appended to ``tools``: each a tool
            from ``plugin.subagent`` on the same plugin, or a mapping of
            ``plugin.subagent``'s keyword arguments. A ``plugin.subagent``
            tool passed in ``tools`` is governed the same way.
        goal_id: The run goal, set in code. A ``declare_intent`` call can
            only narrow within it.
        ttl_seconds: The session TTL, and how long a run paused at an
            interrupt waits for its resume before it is closed as failed.
        **create_agent_kwargs: Forwarded to ``create_agent``
            (``system_prompt``, ``checkpointer``, ``response_format``, ...).

    Returns:
        The compiled graph. Invoke it with ``await agent.ainvoke(...)`` or
        ``agent.astream(...)``; the synchronous ``invoke``, ``stream`` and
        ``batch`` are refused with ``GovernanceUnavailable``.
    """
    from langchain.agents import create_agent

    if not isinstance(agent_slug, str) or not agent_slug.strip():
        raise ValueError("agent_slug must be a non-empty string")
    _check_ttl(ttl_seconds)
    if "middleware" in create_agent_kwargs:  # pragma: no cover - a keyword above
        raise TypeError("pass your middleware with middleware=")
    middleware = list(middleware)
    _check_middleware(middleware)
    if plugin is None:
        plugin = WatchlightLangChainPlugin.from_env()
    lc.install_backstop()
    lifecycle = WatchlightLifecycleMiddleware(
        plugin=plugin, agent_slug=agent_slug, goal_id=goal_id, ttl_seconds=ttl_seconds
    )
    gate = WatchlightGateMiddleware(plugin=plugin)
    all_tools, _ = prepare_tools(plugin, tools, middleware, gate, subagents)
    graph = create_agent(
        model, all_tools, middleware=[lifecycle, *middleware, gate], **create_agent_kwargs
    )
    graph.__class__ = lc.governed_graph_class(type(graph))
    return graph


__all__ = ["create_governed_agent"]
