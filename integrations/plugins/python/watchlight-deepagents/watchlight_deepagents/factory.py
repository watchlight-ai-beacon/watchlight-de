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

import asyncio
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence

from .middleware import (
    _HANDLE_REGISTRY,
    STATE_TOKEN_KEY,
    _is_graph_control_flow,
    build_governance_middleware,
    close_invocation,
    end_invocation,
    note_interrupt,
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

#: How long the thread's checkpoint is read for, when a graph exits by an
#: exception no governance hook saw, to tell a paused run from an ended
#: one. A read that takes longer (a hung checkpointer) counts as not
#: paused, and the run closes.
STATE_READ_TIMEOUT_S = 1.0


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
    LangGraph makes of it (``copy``, ``with_config``) keep it too. It is
    named ``Governed<base name>`` (``GovernedCompiledStateGraph``) and lives
    in this module, so a traceback through it says what it is.
    """
    cached = _GOVERNED_CLASSES.get(base)
    if cached is not None:
        return cached

    class _Governed(base):  # type: ignore[valid-type,misc]
        async def astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            invocation, token = open_invocation()
            try:
                async for part in super().astream(*args, **kwargs):
                    if _carries_interrupt(part):
                        note_interrupt()
                    yield part
            except BaseException as exc:
                await _close_unless_paused(self, invocation, exc, _config_of(args, kwargs))
                raise
            finally:
                end_invocation(invocation, token)

    _Governed.__name__ = f"Governed{base.__name__}"
    _Governed.__qualname__ = _Governed.__name__
    _Governed.__module__ = __name__
    _GOVERNED_CLASSES[base] = _Governed
    return _Governed


def _carries_interrupt(part: Any) -> bool:
    """Whether a streamed part reports an interrupt, in any stream mode and
    namespace: ``{"__interrupt__": ...}``, alone or last in a
    ``(namespace, chunk)``, ``(mode, chunk)`` or ``(namespace, mode, chunk)``
    tuple."""
    if isinstance(part, tuple) and part:
        part = part[-1]
    return isinstance(part, dict) and "__interrupt__" in part


def _config_of(args: tuple, kwargs: Dict[str, Any]) -> Any:
    """The ``config`` an ``astream(input, config, ...)`` call was given."""
    if "config" in kwargs:
        return kwargs["config"]
    return args[1] if len(args) > 1 else None


async def _close_unless_paused(
    graph: Any, invocation: Any, exc: BaseException, config: Any
) -> None:
    """Close the runs the invocation acts for, unless the run is paused.

    Paused means an interrupt is pending: the invocation streamed one (or
    one a sub-agent raised passed through a governance wrap) and then the
    caller stopped reading or cancelled, or the thread's latest checkpoint
    holds one (a resume that failed before it answered the interrupt). A
    paused run stays open for the resume. Otherwise the run is over, even when the
    caller merely stopped reading mid-run: LangGraph defines no pause
    there, and a run left open keeps the process refusing every
    tool-binding provider request, so closing it is the fail-closed choice;
    a later invocation of that thread is refused with
    ``GovernanceUnavailable``.

    The runs stop counting as live before the checkpoint is read, and count
    again only when the read shows the run paused. The read is bounded by
    :data:`STATE_READ_TIMEOUT_S`; one that fails, times out or is cancelled
    counts as not paused (a cancel is raised again once the runs are
    closed). The checkpoint also names the thread's run: a resumed run that
    fails before any governance hook ran is closed too, and so is a paused
    run that new input to its thread replaced. A run another live
    invocation acts for (a concurrent invocation of the same thread) is
    never closed.
    """
    if _is_graph_control_flow(exc):
        return
    if invocation.interrupted and isinstance(exc, (GeneratorExit, asyncio.CancelledError)):
        # The caller stopped reading (or cancelled) at an interrupt, maybe
        # a sub-agent's one the parent's checkpoint does not hold yet.
        return
    handles = [
        _HANDLE_REGISTRY[t].handle for t in invocation.tokens if t in _HANDLE_REGISTRY
    ]
    for handle in handles:
        _release(handle)
    snapshot = None
    cancelled: Optional[BaseException] = None
    try:
        snapshot = await asyncio.wait_for(graph.aget_state(config), STATE_READ_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - no checkpointer, unreadable or slow: not paused
        snapshot = None
    except BaseException as read_exc:  # a cancel: not paused, close, then re-raise
        snapshot = None
        cancelled = read_exc
    if snapshot is not None and getattr(snapshot, "interrupts", None):
        if _count_again(handles):
            return
    elif snapshot is not None:
        values = getattr(snapshot, "values", None)
        if isinstance(values, dict):
            invocation.note(values.get(STATE_TOKEN_KEY))
    await close_invocation(invocation, exc)
    if cancelled is not None:
        raise cancelled


def _release(handle: Any) -> None:
    release = getattr(handle, "_release_hosted_gate", None)
    if callable(release):
        release()


def _count_again(handles: List[Any]) -> bool:
    """Count a paused run's root as live again. False when it cannot be
    (a wrap was replaced meanwhile): the run is then closed."""
    try:
        for handle in handles:
            count = getattr(handle, "_count_live_for_hosted_gate", None)
            if callable(count):
                count()
    except Exception:  # noqa: BLE001 - fail closed: close the run
        return False
    return True


__all__ = ["create_governed_deep_agent"]
