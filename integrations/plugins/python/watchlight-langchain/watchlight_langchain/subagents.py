"""Governed sub-agents: ``create_governed_subagent`` and ``plugin.subagent``.

The governed form of LangChain's "sub-agent as a tool":

::

    researcher = create_governed_subagent(model, [search], plugin=plugin)
    research = plugin.subagent(
        researcher,
        name="research",
        description="Research a question on the web.",
        agent_slug="research-subagent",
        scope=RequestedScope(allowed_tools=["search"]),
    )
    agent = create_governed_agent(model, [research], agent_slug="lead-agent", plugin=plugin)

* **Built governed.** ``plugin.subagent`` accepts only a graph built by
  :func:`create_governed_subagent` for the same plugin, so the child's loop
  is proven to carry the Watchlight middleware in child mode. A child built
  with a checkpointer, ``interrupt_before`` / ``interrupt_after`` or a
  human-in-the-loop middleware is refused.
* **The spawn is the decision.** A call of the sub-agent tool asks the
  server to spawn the child with the configured scope; the server checks
  identity, scope and depth. A refused spawn never runs the child.
* **Isolated.** The child gets one ``HumanMessage`` (the ``request``, at
  most 32 KiB) and fresh state. Its state never merges into the parent's;
  the tool returns the text of its last answer.
* **Bounded.** A granted time budget is also enforced locally. A
  quarantine, terminate, revoke or sever in the child ends the whole tree,
  the parent included.
"""

from __future__ import annotations

import asyncio
import re
import weakref
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from watchlight_core import GovernanceUnavailable, RequestedScope, get_logger
from watchlight_core.scope import ResourceMatcher

from . import _lifecycle as lc
from .middleware import (
    SUBAGENT_DID_NOT_COMPLETE,
    SUBAGENT_INTERRUPTED,
    TREE_ENDING_ERRORS,
    WatchlightChildLifecycleMiddleware,
    WatchlightGateMiddleware,
    WatchlightLifecycleMiddleware,
    current_spawn_grant,
)

logger = get_logger("watchlight_langchain.subagents")

#: The largest ``request`` a sub-agent tool accepts, in UTF-8 bytes.
SUBAGENT_REQUEST_MAX_BYTES = 32 * 1024

#: What the tool returns when the child ends with no text answer.
SUBAGENT_NO_TEXT = "Watchlight: the sub-agent finished without a text answer."

#: The keys a scope mapping may carry.
SCOPE_KEYS = frozenset(
    {"allowed_tools", "allowed_resources", "allowed_intents", "max_depth", "time_budget_seconds"}
)

#: The keyword arguments of ``plugin.subagent`` (and of a ``subagents=``
#: mapping).
SUBAGENT_KWARGS = frozenset({"agent", "name", "description", "agent_slug", "scope", "child_intent"})

_TOOL_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

#: The child lifecycle middleware's run TTL. A child never pauses (an
#: interrupt stops it), so it only bounds a session left open.
_CHILD_TTL_SECONDS = 3600


def _refused(what: str) -> GovernanceUnavailable:
    return GovernanceUnavailable(f"Watchlight refused the sub-agent: {what}")


# ─── The marker on a governed child graph ────────────────────────────


@dataclass(frozen=True, eq=False)
class _ChildMarker:
    """What ``create_governed_subagent`` proved about a child graph. Kept
    in a module-private table keyed by the graph object, never on it."""

    plugin: Any
    lifecycle: WatchlightChildLifecycleMiddleware
    tools: Tuple[Any, ...]
    tool_names: FrozenSet[str]
    #: The sub-agent tools the child itself holds.
    nested: Tuple["_SubagentSpec", ...]


_CHILD_GRAPHS: Dict[int, Tuple["weakref.ref[Any]", _ChildMarker]] = {}


def _stamp(graph: Any, marker: _ChildMarker) -> None:
    key = id(graph)
    _CHILD_GRAPHS[key] = (weakref.ref(graph), marker)
    weakref.finalize(graph, _CHILD_GRAPHS.pop, key, None)


def _marker_of(graph: Any) -> Optional[_ChildMarker]:
    item = _CHILD_GRAPHS.get(id(graph))
    if item is None:
        return None
    ref, marker = item
    return marker if ref() is graph else None


# ─── Sub-agent tools ─────────────────────────────────────────────────


@dataclass(eq=False)
class _SubagentSpec:
    plugin: Any
    name: str
    description: str
    agent_slug: str
    scope: RequestedScope
    category: Optional[str]
    graph: Any
    lifecycle: WatchlightChildLifecycleMiddleware
    tool: Any = None

    def config_ok(self) -> bool:
        """The child graph still carries no checkpointer and no static
        interrupt (checked again on every spawn)."""
        graph = self.graph
        return (
            getattr(graph, "checkpointer", None) is None
            and not getattr(graph, "interrupt_before_nodes", None)
            and not getattr(graph, "interrupt_after_nodes", None)
        )

    @staticmethod
    def request_ok(args: Any) -> bool:
        """One string argument, ``request``, of at most 32 KiB."""
        return (
            isinstance(args, dict)
            and set(args) == {"request"}
            and _request_ok(args["request"])
        )


def _request_ok(request: Any) -> bool:
    return (
        isinstance(request, str)
        and len(request.encode("utf-8", "surrogatepass")) <= SUBAGENT_REQUEST_MAX_BYTES
    )


_SUBAGENT_TOOLS: Dict[int, Tuple["weakref.ref[Any]", _SubagentSpec]] = {}


def subagent_spec(tool: Any) -> Optional[_SubagentSpec]:
    """The spec of a tool built by ``plugin.subagent``, or ``None``."""
    item = _SUBAGENT_TOOLS.get(id(tool))
    if item is None:
        return None
    ref, spec = item
    return spec if ref() is tool else None


def _normalize_scope(scope: Any) -> RequestedScope:
    if isinstance(scope, RequestedScope):
        fields: Mapping[str, Any] = {
            "allowed_tools": scope.allowed_tools,
            "allowed_resources": scope.allowed_resources,
            "allowed_intents": scope.allowed_intents,
            "max_depth": scope.max_depth,
            "time_budget_seconds": scope.time_budget_seconds,
        }
    elif isinstance(scope, Mapping):
        unknown = set(scope) - SCOPE_KEYS
        if unknown:
            raise _refused(f"unknown scope keys {sorted(map(str, unknown))}")
        fields = scope
    else:
        raise _refused(
            "scope= is required: a RequestedScope or a mapping of its fields "
            "(RequestedScope() grants nothing)"
        )
    tools = fields.get("allowed_tools") or []
    resources = fields.get("allowed_resources") or []
    intents = fields.get("allowed_intents") or []
    if not isinstance(tools, (list, tuple)) or not all(isinstance(t, str) and t for t in tools):
        raise _refused("allowed_tools must be a list of tool names")
    if not isinstance(resources, (list, tuple)) or not all(
        isinstance(r, (str, ResourceMatcher)) for r in resources
    ):
        raise _refused("allowed_resources must be a list of resource matchers")
    if not isinstance(intents, (list, tuple)) or not all(isinstance(i, str) and i for i in intents):
        raise _refused("allowed_intents must be a list of intent categories")
    if len(intents) > 1:
        raise _refused("allowed_intents may name at most one category")
    depth = fields.get("max_depth", 0)
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
        raise _refused("max_depth must be a whole number of 0 or more")
    budget = fields.get("time_budget_seconds")
    if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int) or budget < 1):
        raise _refused("time_budget_seconds must be None or a whole number of seconds of 1 or more")
    return RequestedScope(
        allowed_tools=list(tools),
        allowed_resources=list(resources),
        allowed_intents=list(intents),
        max_depth=depth,
        time_budget_seconds=budget,
    )


def _check_nested(scope: RequestedScope, nested: Sequence[_SubagentSpec]) -> None:
    """A sub-agent tool the child holds asks for no more than the child is
    given."""
    outer_tools = set(scope.allowed_tools)
    for inner in nested:
        if inner.name not in outer_tools:
            raise _refused(f"the scope does not name the nested sub-agent tool {inner.name!r}")
        if not set(inner.scope.allowed_tools) <= outer_tools:
            raise _refused(f"the nested sub-agent {inner.name!r} asks for tools this scope does not give")
        if inner.scope.max_depth > scope.max_depth - 1:
            raise _refused(f"the nested sub-agent {inner.name!r} asks for more depth than this scope gives")
        if (
            scope.time_budget_seconds is not None
            and inner.scope.time_budget_seconds is not None
            and inner.scope.time_budget_seconds > scope.time_budget_seconds
        ):
            raise _refused(f"the nested sub-agent {inner.name!r} names a longer time budget than this scope")


def _check_child_graph(agent: Any, plugin: Any) -> _ChildMarker:
    marker = _marker_of(agent)
    if marker is None:
        raise _refused(
            "agent= must be a graph built by watchlight_langchain.create_governed_subagent "
            "(a plain create_agent graph, a governed root agent, a runnable or a factory is "
            "not accepted)"
        )
    if marker.plugin is not plugin:
        raise _refused("the sub-agent graph was built for another plugin instance")
    if getattr(agent, "checkpointer", None) is not None:
        raise _refused("a sub-agent graph may not carry a checkpointer")
    if getattr(agent, "interrupt_before_nodes", None) or getattr(agent, "interrupt_after_nodes", None):
        raise _refused("a sub-agent graph may not set interrupt_before or interrupt_after")
    return marker


def build_subagent_tool(
    plugin: Any,
    agent: Any,
    *,
    name: Any,
    description: Any,
    agent_slug: Any,
    scope: Any,
    child_intent: Any = None,
) -> Any:
    """Build a governed sub-agent tool (see ``WatchlightLangChainPlugin.subagent``)."""
    from langchain_core.tools import StructuredTool

    marker = _check_child_graph(agent, plugin)
    if not isinstance(name, str) or not _TOOL_NAME.match(name):
        raise _refused("name must be 1 to 64 letters, digits, '_' or '-'")
    if not isinstance(description, str) or not description.strip():
        raise _refused("description must be a non-empty string")
    if not isinstance(agent_slug, str) or not agent_slug.strip():
        raise _refused("agent_slug must be a non-empty string")
    if child_intent is not None and (not isinstance(child_intent, str) or not child_intent.strip()):
        raise _refused("child_intent must be an intent category or None")
    requested = _normalize_scope(scope)
    granted_names = set(marker.tool_names)
    outside = [t for t in requested.allowed_tools if t not in granted_names]
    if outside:
        raise _refused(f"allowed_tools names tools the sub-agent does not have: {sorted(outside)}")
    _check_nested(requested, marker.nested)
    # The category: the sub-agent's own, else the one the scope pins, else
    # the plugin's, else (at spawn) the parent's.
    pinned = requested.allowed_intents[0] if len(requested.allowed_intents) == 1 else None
    if child_intent and pinned and child_intent != pinned:
        raise _refused("the scope's intent category differs from child_intent")
    category = child_intent or pinned or getattr(plugin, "child_intent_category", None)

    spec = _SubagentSpec(
        plugin=plugin,
        name=name,
        description=description,
        agent_slug=agent_slug,
        scope=requested,
        category=category,
        graph=agent,
        lifecycle=marker.lifecycle,
    )
    holder: List[Any] = []

    async def _run(request: str, tool_call_id: str) -> Any:
        return await _run_child(spec, holder[0], request, tool_call_id)

    tool = StructuredTool.from_function(
        coroutine=_run,
        name=name,
        description=description,
        args_schema=_args_schema(),
    )
    holder.append(tool)
    spec.tool = tool
    _SUBAGENT_TOOLS[id(tool)] = (weakref.ref(tool), spec)
    weakref.finalize(tool, _SUBAGENT_TOOLS.pop, id(tool), None)
    return tool


_ARGS_SCHEMA: Optional[type] = None


def _args_schema() -> type:
    global _ARGS_SCHEMA
    if _ARGS_SCHEMA is None:
        from langchain_core.tools import InjectedToolCallId
        from pydantic import BaseModel, Field
        from typing_extensions import Annotated

        class SubagentRequest(BaseModel):
            request: str = Field(description="The task for the sub-agent, in plain text.")
            tool_call_id: Annotated[str, InjectedToolCallId]

        _ARGS_SCHEMA = SubagentRequest
    return _ARGS_SCHEMA


# ─── Running the child ───────────────────────────────────────────────


def _no_grant(name: str) -> GovernanceUnavailable:
    return GovernanceUnavailable(
        f"Watchlight refused to run the sub-agent {name!r}: its tool was called "
        "without a spawn granted to this call. Give the tool to an agent built with "
        "create_governed_agent or create_governed_subagent. Nothing ran."
    )


def _error(text: str, call_id: str, name: str) -> Any:
    from langchain_core.messages import ToolMessage

    return ToolMessage(content=text, tool_call_id=call_id, name=name, status="error")


def _final_text(result: Any) -> str:
    from langchain_core.messages import AIMessage

    messages = result.get("messages") if isinstance(result, dict) else None
    last = None
    for message in reversed(messages or []):
        if isinstance(message, AIMessage):
            last = message
            break
    if last is None:
        return ""
    content = last.content
    if isinstance(content, str):
        return content
    parts = []
    for block in content if isinstance(content, list) else []:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(p for p in parts if p)


def _callbacks_only(config: Any) -> Any:
    """The parent's callbacks, so tracing nests the child, without the tags
    and metadata they would otherwise pass on. Callbacks only observe."""
    callbacks = config.get("callbacks") if isinstance(config, dict) else None
    if callbacks is None or isinstance(callbacks, list):
        return callbacks
    try:
        return type(callbacks)(
            handlers=list(callbacks.handlers),
            inheritable_handlers=list(callbacks.inheritable_handlers),
            parent_run_id=callbacks.parent_run_id,
        )
    except Exception:  # noqa: BLE001 - tracing is not governance
        logger.debug("the parent's callbacks could not be passed on", exc_info=True)
        return None


async def _invoke_detached(graph: Any, request: str, timeout_s: Optional[float]) -> Any:
    """Run the child as a top-level graph: with the parent's callbacks and
    nothing else of its config (no configurable keys, checkpoint namespace,
    thread, store, interrupt or resume state, tags or metadata), under its
    local timer."""
    from langchain_core.messages import HumanMessage
    from langchain_core.runnables.config import var_child_runnable_config

    callbacks = _callbacks_only(var_child_runnable_config.get())
    reset = var_child_runnable_config.set(None)
    try:
        call = graph.ainvoke(
            {"messages": [HumanMessage(content=request)]},
            {"callbacks": callbacks} if callbacks is not None else None,
        )
        if timeout_s is None:
            return await call
        timeout = getattr(asyncio, "timeout", None)
        if timeout is None:  # Python 3.10
            return await asyncio.wait_for(call, timeout_s)
        async with timeout(timeout_s):
            return await call
    finally:
        var_child_runnable_config.reset(reset)


def _past(deadline: Optional[float]) -> bool:
    return deadline is not None and asyncio.get_running_loop().time() >= deadline


async def _run_child(spec: _SubagentSpec, tool: Any, request: Any, call_id: Any) -> Any:
    grant = current_spawn_grant()
    if (
        grant is None
        or grant.tool is not tool
        or grant.call_id != call_id
        or grant.started
        or grant.claimed
        or grant.revoked
    ):
        raise _no_grant(spec.name)
    if not _request_ok(request):
        raise _no_grant(spec.name)
    grant.started = True
    child = grant.child
    try:
        outcome = await _child_outcome(spec, grant, request, call_id)
    except asyncio.CancelledError:
        raise
    except BaseException:
        ended = lc.tree_ended(child)
        if ended is None:
            raise
        await _end_tree(grant, ended)
        raise ended from None
    # A decision that ends the tree was raised in the child and swallowed
    # there (a middleware turned it into a message): it still ends the
    # tree, whatever the child returned.
    ended = lc.tree_ended(child)
    if ended is not None:
        await _end_tree(grant, ended)
        raise ended
    return outcome


async def _end_tree(grant: Any, exc: BaseException) -> None:
    await lc.close_run(grant.token, exc)
    _tag_origin(exc, grant.child)


def _tag_origin(exc: BaseException, child: Any) -> None:
    if getattr(exc, lc.SUBAGENT_ORIGIN_ATTR, None) is None:
        try:
            setattr(exc, lc.SUBAGENT_ORIGIN_ATTR, getattr(child, "execution_id", None))
        except Exception:  # noqa: BLE001 - the record is best-effort
            pass


async def _child_outcome(spec: _SubagentSpec, grant: Any, request: str, call_id: Any) -> Any:
    child = grant.child
    try:
        result = await _invoke_detached(spec.graph, request, grant.timeout)
    except TREE_ENDING_ERRORS as exc:
        # The tree is no longer trusted: the typed decision leaves this
        # tool as itself and ends the parent too, named as its origin.
        lc.note_tree_ending(child, exc)
        await _end_tree(grant, exc)
        raise
    except asyncio.CancelledError as exc:
        await lc.close_run(grant.token, exc)
        raise
    except Exception as exc:  # noqa: BLE001 - see below
        if lc.is_interrupt(exc):
            await lc.close_run(grant.token, lc.SubagentInterrupted("the sub-agent asked for human input"))
            return _error(SUBAGENT_INTERRUPTED.format(name=spec.name), call_id, spec.name)
        if lc.is_graph_control_flow(exc):
            # A handoff or a drain: the child closes under its own rules
            # and the effect reaches the parent.
            await lc.close_run(grant.token, exc)
            raise
        if isinstance(exc, asyncio.TimeoutError) and _past(grant.deadline):
            exc = lc.SubagentTimedOut("the sub-agent ran past its time budget")
        await lc.close_run(grant.token, exc)
        return _error(SUBAGENT_DID_NOT_COMPLETE.format(name=spec.name), call_id, spec.name)
    if lc.run_open(grant.token):
        # The child returned without closing: it stopped at an interrupt,
        # or ended in a way no hook saw. Either way it is closed as failed.
        interrupted = isinstance(result, dict) and "__interrupt__" in result
        await lc.close_run(
            grant.token,
            lc.SubagentInterrupted("the sub-agent asked for human input")
            if interrupted
            else lc.RunCutShort("the sub-agent returned without closing its run"),
        )
        text = SUBAGENT_INTERRUPTED if interrupted else SUBAGENT_DID_NOT_COMPLETE
        return _error(text.format(name=spec.name), call_id, spec.name)
    if not grant.claimed:
        return _error(SUBAGENT_DID_NOT_COMPLETE.format(name=spec.name), call_id, spec.name)
    return _final_text(result) or SUBAGENT_NO_TEXT


# ─── Building governed graphs ────────────────────────────────────────


def _tool_name(tool: Any) -> Optional[str]:
    if isinstance(tool, dict):
        name = tool.get("name")
    else:
        name = getattr(tool, "name", None) or getattr(tool, "__name__", None)
    return name if isinstance(name, str) and name else None


def prepare_tools(
    plugin: Any,
    tools: Optional[Sequence[Any]],
    middleware: Sequence[Any],
    gate: WatchlightGateMiddleware,
    subagents: Optional[Sequence[Any]] = None,
) -> Tuple[List[Any], List[_SubagentSpec]]:
    """The agent's tools with its ``subagents=`` appended, after the
    construction checks: every sub-agent tool belongs to this plugin, and no
    two tools the model can call share a name. Registers the sub-agent
    tools with the gate."""
    all_tools: List[Any] = list(tools or [])
    for entry in subagents or ():
        if isinstance(entry, Mapping):
            unknown = set(entry) - SUBAGENT_KWARGS
            if unknown or "agent" not in entry:
                raise _refused(
                    f"a subagents= mapping takes exactly the keyword arguments of "
                    f"plugin.subagent ({sorted(SUBAGENT_KWARGS)})"
                )
            kwargs = dict(entry)
            all_tools.append(plugin.subagent(kwargs.pop("agent"), **kwargs))
        elif subagent_spec(entry) is not None:
            all_tools.append(entry)
        else:
            raise _refused(
                "a subagents= entry must be a tool from plugin.subagent or a mapping of its "
                "keyword arguments"
            )
    specs: List[_SubagentSpec] = []
    for tool in all_tools:
        spec = subagent_spec(tool)
        if spec is None:
            continue
        if spec.plugin is not plugin:
            raise _refused(f"the sub-agent tool {spec.name!r} was built by another plugin instance")
        specs.append(spec)
    names: List[str] = []
    for tool in [*all_tools, *(t for m in middleware for t in (getattr(m, "tools", None) or ())), *gate.tools]:
        name = _tool_name(tool)
        if name is not None:
            names.append(name)
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise GovernanceUnavailable(
            f"Watchlight refused the agent: two tools share a name ({duplicates}); "
            "a tool call could not be matched to one tool"
        )
    gate._subagents.update({id(s.tool): s for s in specs})
    return all_tools, specs


def _check_middleware(middleware: Sequence[Any]) -> None:
    for item in middleware:
        if isinstance(item, (WatchlightLifecycleMiddleware, WatchlightGateMiddleware)):
            raise ValueError(
                "the Watchlight middleware is installed by create_governed_agent and "
                "create_governed_subagent; do not pass it in middleware="
            )


def create_governed_subagent(
    model: Any,
    tools: Optional[Sequence[Any]] = None,
    *,
    plugin: Any,
    middleware: Sequence[Any] = (),
    **create_agent_kwargs: Any,
) -> Any:
    """Build a sub-agent graph for ``plugin.subagent``.

    Calls ``create_agent`` with the Watchlight lifecycle middleware first
    and the gate last, both in child mode: the graph runs only from its
    sub-agent tool, as the run its parent's spawn granted, and each of its
    tool calls is decided as the sub-agent. Invoked directly, it is refused
    before any model turn.

    Refused with ``GovernanceUnavailable``: a ``checkpointer``,
    ``interrupt_before`` or ``interrupt_after``, and a human-in-the-loop
    middleware (a sub-agent cannot pause), and two tools with one name.
    """
    from langchain.agents import create_agent
    from langchain.agents.middleware import HumanInTheLoopMiddleware

    from .plugin import WatchlightLangChainPlugin

    if not isinstance(plugin, WatchlightLangChainPlugin):
        raise _refused("plugin= must be a WatchlightLangChainPlugin")
    if "middleware" in create_agent_kwargs:  # pragma: no cover - a keyword above
        raise TypeError("pass your middleware with middleware=")
    if create_agent_kwargs.get("checkpointer") is not None:
        raise _refused("a sub-agent may not carry a checkpointer")
    if create_agent_kwargs.get("interrupt_before") or create_agent_kwargs.get("interrupt_after"):
        raise _refused("a sub-agent may not set interrupt_before or interrupt_after")
    middleware = list(middleware)
    if any(isinstance(m, HumanInTheLoopMiddleware) for m in middleware):
        raise _refused("a sub-agent may not carry a human-in-the-loop middleware")
    _check_middleware(middleware)
    lc.install_backstop()
    lifecycle = WatchlightChildLifecycleMiddleware(plugin=plugin, ttl_seconds=_CHILD_TTL_SECONDS)
    gate = WatchlightGateMiddleware(plugin=plugin)
    all_tools, specs = prepare_tools(plugin, tools, middleware, gate)
    graph = create_agent(
        model, all_tools, middleware=[lifecycle, *middleware, gate], **create_agent_kwargs
    )
    graph.__class__ = lc.governed_graph_class(type(graph))
    callable_tools = [
        *all_tools,
        *(t for m in middleware for t in (getattr(m, "tools", None) or ())),
        *gate.tools,
    ]
    _stamp(
        graph,
        _ChildMarker(
            plugin=plugin,
            lifecycle=lifecycle,
            tools=tuple(callable_tools),
            tool_names=frozenset(n for n in map(_tool_name, callable_tools) if n),
            nested=tuple(specs),
        ),
    )
    return graph


__all__ = [
    "SUBAGENT_NO_TEXT",
    "SUBAGENT_REQUEST_MAX_BYTES",
    "create_governed_subagent",
]
