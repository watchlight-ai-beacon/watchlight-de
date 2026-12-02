"""``create_governed_deep_agent`` — the one-import drop-in factory.

Wraps ``deepagents.create_deep_agent`` so the customer's only changes
are: one import swap, one ``agent_slug`` argument, and ≤3 env knobs. The
factory:

  (a) constructs the :class:`WatchlightDeepAgentsPlugin` from env
      (fail-loud on missing ``WATCHLIGHT_APDP_URL``);
  (b) prepends the root governance ``AgentMiddleware`` to ``middleware=``;
  (c) pre-registers a **governed** ``general-purpose`` sub-agent so
      deepagents does not auto-add its own *ungoverned* one;
  (d) injects a child governance middleware into every ``SubAgent``'s
      own ``middleware`` list so sub-agents authorize against their own
      attenuated handle — **refusing** (fail-closed) any sub-agent that
      cannot be governed by injection (``CompiledSubAgent`` /
      ``AsyncSubAgent``);
  (e) leaves tool bodies, sub-agent prompts, and the model loop
      untouched (customers never modify their agent's tool code).

This factory is the **single governed-construction path** — the only
one that guarantees every spawnable sub-agent is attenuated. The
standalone ``plugin.middleware()`` ("Option B") governs the root agent
but **refuses sub-agent spawns** (it cannot reach ``subagents=`` to
inject child governance); use this factory whenever the agent delegates.
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Dict, List, Optional, Sequence

from .middleware import (
    STATE_TOKEN_KEY,
    build_governance_middleware,
    close_invocation,
    end_invocation,
    open_invocation,
)
from .plugin import WatchlightDeepAgentsPlugin
from .subagents import (
    ensure_general_purpose_subagent,
    inject_child_governance_middleware,
)


def create_governed_deep_agent(
    *,
    agent_slug: str,
    subagent_scopes: Optional[Dict[str, Dict[str, Any]]] = None,
    subagent_slugs: Optional[Dict[str, str]] = None,
    plugin: Optional[WatchlightDeepAgentsPlugin] = None,
    middleware: Sequence[Any] = (),
    subagents: Optional[List[Any]] = None,
    **create_deep_agent_kwargs: Any,
) -> Any:
    """Build a governed ``deepagents`` agent — the recommended drop-in.

    Args:
        agent_slug: The registered Watchlight slug for the root agent
            (the ONE required extra arg). Resolved server-side to a
            UUID — never inferred from the model's prompt.
        subagent_scopes: Per-subagent attenuation keyed by deepagents
            subagent ``name`` (strict subset; fail-closed when omitted).
        subagent_slugs: Optional deepagents subagent ``name`` → Watchlight
            slug map. Defaults to the subagent name.
        plugin: An explicit plugin instance. Defaults to
            :meth:`WatchlightDeepAgentsPlugin.from_env` — fail-loud on
            missing config.
        middleware: The customer's own middleware list; the root
            governance middleware is prepended.
        subagents: The ``subagents=`` value; each entry gets a child
            governance middleware injected.
        **create_deep_agent_kwargs: Forwarded verbatim to
            ``deepagents.create_deep_agent`` (``model``, ``tools``,
            ``system_prompt``, ``backend``, …).

    Returns:
        The ``CompiledStateGraph`` from ``create_deep_agent`` — the same
        object the customer would otherwise have used, now governed.
    """
    from deepagents import create_deep_agent

    if plugin is None:
        plugin = WatchlightDeepAgentsPlugin.from_env()

    scopes = subagent_scopes or {}
    slugs = subagent_slugs or {}

    def _child_mw_factory() -> Any:
        return build_governance_middleware(
            plugin=plugin,
            agent_slug=agent_slug,
            subagent_scopes=scopes,
            subagent_slugs=slugs,
            is_child=True,
        )

    # Pre-register a GOVERNED ``general-purpose`` sub-agent so
    # deepagents does not auto-add its own UNGOVERNED one (which would
    # carry the main agent's full tool set with no ``watchlight_governance``
    # slot). Zero-privilege unless the operator scopes ``general-purpose``.
    governed_subagents = ensure_general_purpose_subagent(subagents)

    # Inject child governance into EVERY spawnable
    # sub-agent (custom + the general-purpose we just registered). This
    # RAISES (fail-closed) on any spec that cannot be governed by
    # injection (CompiledSubAgent / AsyncSubAgent) — an un-attenuable
    # sub-agent aborts construction rather than running ungoverned. Only
    # once this returns can we truthfully mark child governance
    # guaranteed on the root middleware.
    inject_child_governance_middleware(governed_subagents, _child_mw_factory)

    root_mw = build_governance_middleware(
        plugin=plugin,
        agent_slug=agent_slug,
        subagent_scopes=scopes,
        subagent_slugs=slugs,
        is_child=False,
        # The factory is the ONE governed-construction path: every
        # spawnable sub-agent above has a child governance middleware.
        # This unlocks the root ``task``-tool interception (Option B,
        # which cannot inject, leaves this False and refuses spawns).
        child_governance_guaranteed=True,
    )

    merged_middleware = [root_mw, *middleware]
    graph = create_deep_agent(
        middleware=merged_middleware,
        subagents=governed_subagents,
        **create_deep_agent_kwargs,
    )
    graph.__class__ = _governed_graph_class(type(graph))
    return graph


#: The governed subclass made for each compiled-graph class.
_GOVERNED_CLASSES: Dict[type, type] = {}


def _governed_graph_class(base: type) -> type:
    """A subclass of the compiled graph's class whose ``astream`` closes the
    runs an invocation leaves open when the graph exits by an exception
    that no governance hook saw.

    The governance middleware closes a run in ``after_agent``, and when an
    exception escapes its model or tool wrap. A graph can also end
    elsewhere: a recursion limit, an exception from another middleware's
    hook, a cancel while another middleware runs, a stream the caller stops
    reading. LangGraph runs no hook then, so without this the root stayed
    open, and stayed counted as a live governed run, refusing every
    tool-binding provider request in the process. Every async entry point
    of a compiled graph (``ainvoke``, ``abatch``, ``astream_events``) runs
    through ``astream``. The graph this factory returns is given this class
    (its own object only; no framework class is changed), so the copies
    LangGraph makes of it (``copy``, ``with_config``) keep it too.
    """
    cached = _GOVERNED_CLASSES.get(base)
    if cached is not None:
        return cached

    class GovernedDeepAgentGraph(base):  # type: ignore[valid-type,misc]
        async def astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            invocation, token = open_invocation()
            try:
                async for part in super().astream(*args, **kwargs):
                    yield part
            except BaseException as exc:
                await _close_unless_paused(self, invocation, exc, _config_of(args, kwargs))
                raise
            finally:
                end_invocation(token)

    GovernedDeepAgentGraph.__name__ = base.__name__
    GovernedDeepAgentGraph.__qualname__ = base.__qualname__
    _GOVERNED_CLASSES[base] = GovernedDeepAgentGraph
    return GovernedDeepAgentGraph


def _config_of(args: tuple, kwargs: Dict[str, Any]) -> Any:
    """The ``config`` an ``astream(input, config, ...)`` call was given."""
    if "config" in kwargs:
        return kwargs["config"]
    return args[1] if len(args) > 1 else None


async def _close_unless_paused(
    graph: Any, invocation: Any, exc: BaseException, config: Any
) -> None:
    """Close the runs the invocation opened or resolved, unless the thread
    is paused.

    The thread's latest checkpoint decides. With an interrupt pending there,
    the run is paused, not ended (a caller that stops reading at the
    interrupt, or a resume that failed before it answered the interrupt):
    it stays open for the resume. Otherwise the run is over, even when the
    caller merely stopped reading mid-run: LangGraph defines no pause there,
    and a run left open keeps the process refusing every tool-binding
    provider request, so closing it is the fail-closed choice; a later
    invocation of that thread is refused with ``GovernanceUnavailable``.
    The checkpoint also names the thread's root run, so a resumed run that
    fails before any governance hook ran is closed too. A state that cannot
    be read (no checkpointer) counts as not paused.
    """
    snapshot = None
    try:
        snapshot = await graph.aget_state(config)
    except Exception:  # noqa: BLE001 - no checkpointer, or unreadable: not paused
        snapshot = None
    if snapshot is not None:
        if getattr(snapshot, "interrupts", None):
            return
        values = getattr(snapshot, "values", None)
        token = values.get(STATE_TOKEN_KEY) if isinstance(values, dict) else None
        if isinstance(token, str):
            invocation.note(token)
    await close_invocation(invocation, exc)


__all__ = ["create_governed_deep_agent"]
