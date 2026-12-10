"""The two Watchlight middleware a governed agent carries.

:func:`watchlight_langchain.create_governed_agent` installs both, at fixed
positions; v0.1 has no public hand-built middleware list.

* **Lifecycle, placed first** (``watchlight_lifecycle``): ``before_agent``
  opens the root run (owner rule, root admission, live count for the
  provider SDK gate) before anything else runs; ``before_model`` refuses a
  quarantined or unknown run before the model is called; ``after_agent``,
  which runs last, closes it.
* **Gate, placed last** (``watchlight_gate``): the innermost
  ``wrap_tool_call`` and ``wrap_model_call``, so it decides exactly what
  runs. A middleware placed before it sees the request first and may change
  it; the gate decides on what that middleware passes on, and nothing can
  change the call between the decision and the tool. A retry placed before
  it gets one decision per attempt.

Tool calls are decided as ``Action::"execute"`` on the exact tool name. An
Allow runs the call under a single-use backstop grant; a Deny, an
unreachable backend or a timeout gives the model an opaque error
``ToolMessage`` and the tool never runs; an approval requirement is refused
(this agent cannot pause for one) and recorded as ``needs_approval``.

A sub-agent tool built with ``plugin.subagent`` is not decided as a tool:
its spawn is the decision (see :mod:`watchlight_langchain.subagents`). A
spawned child runs with the same two middleware in child mode: its
lifecycle middleware claims the run its parent's spawn granted, and its
gate decides each of its calls as the child.

Only the async hooks govern. Every sync hook refuses with
``GovernanceUnavailable`` before any model call.
"""

from __future__ import annotations

import asyncio
import contextvars
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from langchain.agents.middleware.types import AgentMiddleware

from watchlight_core import (
    AgentQuarantinedError,
    AgentRevokedError,
    ExecutionTerminatedError,
    GovernanceUnavailable,
    RunHandleState,
    SubtreeSeveredError,
    WatchlightError,
    attribution,
    get_logger,
    langchain_backstop,
    plugin_child_intent,
    root_admission,
    summarize_arg_keys,
)
from watchlight_core import is_reserved_action
from watchlight_core import langchain_tool_backstop as backstop
from watchlight_core import results as _results
from watchlight_core.hosted_tools import HostedToolRefused, publish_hosted_tool_observed
from watchlight_core.langchain_backstop import UnknownModelClassRefused
from watchlight_core.provider_sdk_gate import UnmarkedToolBindingRefused

from . import _lifecycle as lc
from ._state_schema import WatchlightRunState
from .synthetic_tools import build_declare_intent_tool
from .traces import (
    URI_SCHEME,
    model_endpoint,
    redacted_arg_metadata,
    redacted_input_summary,
    tool_decision,
    tool_endpoint,
)

#: The refusal class of a call that needs an approval no one can give
#: (``watchlight-agent-sdk`` 0.12.7 and later). An older SDK never returns
#: it, so its value here only has to match.
REFUSAL_APPROVAL_UNAVAILABLE: str = getattr(
    _results, "REFUSAL_APPROVAL_UNAVAILABLE", "approval_unavailable"
)

logger = get_logger("watchlight_langchain.middleware")

#: Seconds a tool-call decision may take; a slower one refuses the call.
DECISION_TIMEOUT_S = 30.0

#: The error a denied, unreachable or timed-out tool call returns to the
#: model. Opaque: the backend's reason stays in its own audit trail.
REFUSED_MESSAGE = "Watchlight refused this action. The tool did not run."

#: The error a tool call that needs a human approval returns to the model.
APPROVAL_MESSAGE = (
    "Watchlight: this action needs human approval, which this agent does not "
    "support yet. The tool did not run. Do not retry it."
)

#: The error a refused spawn returns to the model (Deny, a scope or depth
#: refusal, an unknown agent, no decision). ``{name}`` is the configured
#: tool name, the only variable in any sub-agent message.
SUBAGENT_NOT_STARTED = "Watchlight: the sub-agent '{name}' was not started. Do not retry it."

#: The error a spawn that needs a human approval returns to the model.
SUBAGENT_APPROVAL = (
    "Watchlight: starting this sub-agent needs human approval, which this agent "
    "does not support yet. The sub-agent did not run. Do not retry it."
)

#: The error a sub-agent that stopped for human input returns to the model.
SUBAGENT_INTERRUPTED = (
    "Watchlight: the sub-agent '{name}' asked for human input, which a sub-agent "
    "does not support yet. It was stopped. Do not retry it."
)

#: The error a sub-agent that failed or ran out of time returns to the model.
SUBAGENT_DID_NOT_COMPLETE = (
    "Watchlight: the sub-agent '{name}' did not complete. Its result is not available."
)

#: How a nested agent stays governed, for the escaped-root refusal.
_ESCAPE_HINT = (
    "Wrap an independent run in watchlight_langchain.root_run(), or run the "
    "agents one after the other."
)

#: Errors that end the run: a decision that stops it (quarantine, terminate,
#: sever, revoke) and every Watchlight refusal. One of them escaping a
#: Watchlight wrap closes the run there, so a middleware placed before the
#: gate cannot swallow it and carry on. Any other error (a tool or provider
#: failure) is left to your middleware: a retry or fallback may handle it,
#: and the governed graph closes the run if it leaves the graph.
RUN_ENDING_ERRORS = (
    WatchlightError,
    AgentQuarantinedError,
    ExecutionTerminatedError,
    SubtreeSeveredError,
    AgentRevokedError,
)

#: The decisions that end a run and, raised in a sub-agent, the whole tree:
#: they leave a sub-agent tool as the same exception, never as a message.
TREE_ENDING_ERRORS = lc.TREE_ENDING_ERRORS

#: The run whose governed model or tool call is running in this context.
_CURRENT: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar(
    "watchlight_langchain._current", default=None
)

#: The run a ``declare_intent`` call acts for, set by the gate only around
#: that call.
_DECLARING: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar(
    "watchlight_langchain._declaring", default=None
)


@dataclass(eq=False)
class SpawnGrant:
    """The child run one sub-agent tool call spawned, granted to that call
    only. Minted for one tool instance and one tool call id; the tool body
    starts the child once, the child's lifecycle middleware claims it once,
    and it is revoked when the call ends."""

    tool: Any
    call_id: str
    child: Any
    #: The child graph's lifecycle middleware: only it may claim the grant.
    lifecycle: Any
    #: Loop time the child's local timer ends at, and its length in seconds.
    deadline: Optional[float] = None
    timeout: Optional[float] = None
    started: bool = False
    claimed: bool = False
    revoked: bool = False
    #: The child run's token once claimed.
    token: Optional[str] = None


#: Set by the parent's gate around one sub-agent tool call (in that call's
#: own task), reset when the call ends.
_SPAWN_GRANT: contextvars.ContextVar[Optional[SpawnGrant]] = contextvars.ContextVar(
    "watchlight_langchain._spawn_grant", default=None
)


def current_spawn_grant() -> Optional[SpawnGrant]:
    return _SPAWN_GRANT.get()


def _within_granted_tools(handle: Any, tool_name: str) -> bool:
    """Whether ``handle`` may call ``tool_name`` under its granted scope. A
    root run has no granted scope and is decided by policy alone. A
    sub-agent may call only a tool its spawn granted by name; a sub-agent
    with no readable granted scope may call nothing."""
    if getattr(handle, "spawned_execution_id", None) is None:
        return True
    allowed = getattr(getattr(handle, "granted_scope", None), "allowed_tools", None)
    if not isinstance(allowed, (list, tuple)):
        return False
    return any(isinstance(t, str) and t == tool_name for t in allowed)


def child_timer(child: Any, plugin: Any) -> Tuple[Optional[float], str]:
    """The child's local timer in seconds, or ``(None, reason)`` when the
    spawn must be refused. The smallest of the granted budget (1 or more;
    0 means none was named) and the time left to the granted deadline;
    with neither, the plugin's ``subagent_timeout_seconds``, a local
    ceiling that is never sent. A grant that cannot be read, or a deadline
    already passed, refuses."""
    granted = getattr(child, "granted_scope", None)
    budget = getattr(granted, "time_budget_seconds", None)
    deadline = getattr(granted, "deadline", None)
    limits = []
    if budget is not None:
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
            return None, "unreadable_grant"
        if budget >= 1:
            limits.append(float(budget))
    if deadline is not None:
        if not isinstance(deadline, datetime):
            return None, "unreadable_grant"
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
        left = (deadline - datetime.now(timezone.utc)).total_seconds()
        if left <= 0:
            return None, "deadline_passed"
        limits.append(left)
    if not limits:
        ceiling = getattr(plugin, "subagent_timeout_seconds", None)
        if (
            isinstance(ceiling, bool)
            or not isinstance(ceiling, (int, float))
            or not math.isfinite(ceiling)
            or not ceiling >= 1
        ):
            return None, "unreadable_grant"
        limits.append(float(ceiling))
    return min(limits), ""


def _may_spawn_nested(handle: Any, tool_name: str) -> bool:
    """The local check before a sub-agent spawns one of its own: refused
    without a network call when its granted ``max_depth`` is 0 or its grant
    does not name the nested sub-agent tool. A root is decided by the
    server alone."""
    if getattr(handle, "spawned_execution_id", None) is None:
        return True
    granted = getattr(handle, "granted_scope", None)
    depth = getattr(granted, "max_depth", None)
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < 1:
        return False
    return _within_granted_tools(handle, tool_name)


class root_run(root_admission.RootRun):
    """Declare an independent governed root run.

    While a governed run is live in the process, a governed agent that would
    open a root outside it is refused with
    :class:`watchlight_core.NestedRunEscapedError` before its first model
    call. Independent roots that run at the same time (a web server serving
    one request per run) are declared::

        async with root_run():
            await agent.ainvoke({...})

    The server decides ``Action::"open_declared_root"``. Refused inside a
    live governed run, a tool body included.
    """

    def _in_live_run(self) -> bool:
        return any(
            root_admission.handle_is_live(h)
            for h in (_CURRENT.get(), backstop.tool_body_handle())
        )


def _model_name(request: Any) -> str:
    model = getattr(request, "model", None)
    name = (
        getattr(model, "model_name", None)
        or getattr(model, "model", None)
        or (model if isinstance(model, str) else None)
        or "unknown"
    )
    return str(name)


def _run_not_open(where: str) -> lc.RunNotOpen:
    return lc.RunNotOpen(
        f"Watchlight found no open governed run at {where}: the run was closed, "
        "its pause expired, or it was opened on another thread or in another "
        "process. Nothing ran; start a new invocation."
    )


def _require_invocation(where: str) -> None:
    if not lc.invocation_open():
        raise GovernanceUnavailable(
            f"Watchlight refused the run at {where}: the agent was not built with "
            "watchlight_langchain.create_governed_agent(...), or it was invoked on a "
            "path that bypasses its governed graph."
        )


# ─── Lifecycle middleware (first) ────────────────────────────────────


class WatchlightLifecycleMiddleware(AgentMiddleware):  # type: ignore[misc]
    """Opens, checks and closes the governed run. Placed first."""

    name = "watchlight_lifecycle"
    state_schema = WatchlightRunState

    def __init__(
        self,
        *,
        plugin: Any,
        agent_slug: str,
        goal_id: Optional[str],
        ttl_seconds: int,
    ) -> None:
        super().__init__()
        self._plugin = plugin
        self._agent_slug = agent_slug
        self._goal_id = goal_id
        self._ttl_seconds = ttl_seconds

    async def abefore_agent(self, state: Any, runtime: Any) -> Optional[Dict[str, Any]]:
        _require_invocation("before_agent")
        await lc.sweep_expired()
        # One LangChain-governing plugin per process while a run is live:
        # the claim is held from admission until the run is registered.
        with backstop.owner_claim(lc.OWNER):
            declared = root_admission.declared_root_requested()
            live_roots = root_admission.reserve_root(
                self._agent_slug, declared=declared, hint=_ESCAPE_HINT
            )
            handle: Any = None
            try:
                handle = await self._plugin._open_run(
                    self._agent_slug,
                    goal_id=self._goal_id,
                    ttl_seconds=self._ttl_seconds,
                    declared_root=live_roots if declared else None,
                )
            finally:
                root_admission.release_root(handle)
            try:
                await handle.__aenter__()
                # Counts as live for the provider SDK gate until it closes.
                # A replaced wrap refuses the run here.
                handle._count_live_for_hosted_gate()
            except BaseException as exc:
                try:
                    await handle.__aexit__(type(exc), exc, exc.__traceback__)
                except Exception:  # noqa: BLE001 - the refusal stands
                    logger.debug("closing a refused root failed", exc_info=True)
                raise
            token = lc.register(handle, is_root=True, ttl_seconds=self._ttl_seconds)
            return {lc.STATE_TOKEN_KEY: token}

    async def abefore_model(self, state: Any, runtime: Any) -> Optional[Dict[str, Any]]:
        entry = lc.resolve(state)
        if entry is None:
            raise _run_not_open("before_model")
        handle = entry.handle
        if handle.state is RunHandleState.QUARANTINED:
            decision = handle.quarantine_decision
            exc: BaseException = (
                AgentQuarantinedError.from_decision(decision)
                if decision is not None
                else GovernanceUnavailable("the governed run is quarantined")
            )
            lc.note_tree_ending(handle, exc)
            await lc.close_on_escape(state, exc)
            raise exc
        if handle.state is not RunHandleState.ACTIVE:
            # Ended by a decision (terminate, sever) that a middleware
            # swallowed: nothing more runs under it.
            exc = GovernanceUnavailable(
                f"Watchlight refused a model call: the governed run has ended ({handle.state.value})"
            )
            await lc.close_on_escape(state, exc)
            raise exc
        return None

    async def aafter_agent(self, state: Any, runtime: Any) -> Optional[Dict[str, Any]]:
        entry = lc.resolve(state)
        if entry is None:
            return None
        lc.detach(lc.state_token(state))
        await lc.finish(entry, None)
        return None

    # The synchronous path refuses: it would otherwise run ungoverned.

    def before_agent(self, state: Any, runtime: Any) -> Any:
        raise lc.sync_refused("before_agent")

    def before_model(self, state: Any, runtime: Any) -> Any:
        raise lc.sync_refused("before_model")

    def after_agent(self, state: Any, runtime: Any) -> Any:
        raise lc.sync_refused("after_agent")


class WatchlightChildLifecycleMiddleware(WatchlightLifecycleMiddleware):
    """The lifecycle middleware of a sub-agent graph (child mode). Opens no
    run: it claims the child run its parent's spawn granted to this graph,
    once, and refuses before any model turn without one (a child graph
    invoked directly, a second claim, another graph's grant)."""

    def __init__(self, *, plugin: Any, ttl_seconds: int) -> None:
        super().__init__(plugin=plugin, agent_slug="sub-agent", goal_id=None, ttl_seconds=ttl_seconds)

    async def abefore_agent(self, state: Any, runtime: Any) -> Optional[Dict[str, Any]]:
        _require_invocation("before_agent")
        grant = _SPAWN_GRANT.get()
        if (
            grant is None
            or grant.lifecycle is not self
            or not grant.started
            or grant.claimed
            or grant.revoked
            or getattr(grant.child, "state", None) is not RunHandleState.ACTIVE
        ):
            raise GovernanceUnavailable(
                "Watchlight refused to start a sub-agent outside its own spawn: a "
                "sub-agent graph runs only from its plugin.subagent tool, once per "
                "allowed spawn. Nothing ran."
            )
        grant.claimed = True
        token = lc.register(
            grant.child, is_root=False, ttl_seconds=self._ttl_seconds, deadline=grant.deadline
        )
        grant.token = token
        return {lc.STATE_TOKEN_KEY: token}


# ─── Gate middleware (last) ──────────────────────────────────────────

#: Decides how a tool call is named for policy: ``(tool name, arguments)``
#: to ``(action, resource)``. The default is ``execute`` on the exact name.
ToolResolver = Callable[[str, Any], Tuple[str, str]]


class WatchlightGateMiddleware(AgentMiddleware):  # type: ignore[misc]
    """The innermost tool and model wraps. Placed last."""

    name = "watchlight_gate"
    state_schema = WatchlightRunState

    def __init__(
        self,
        *,
        plugin: Any,
        resolve_tool: ToolResolver = tool_decision,
        subagents: Optional[Mapping[int, Any]] = None,
    ) -> None:
        super().__init__()
        self._plugin = plugin
        self._resolve_tool = resolve_tool
        # The sub-agent tools of this agent, by instance. Filled by the
        # factory before the graph is built.
        self._subagents: Dict[int, Any] = dict(subagents or {})
        self.tools = build_declare_intent_tool(
            mode=plugin.intent_enforcement_mode, handle_getter=_DECLARING.get
        )
        # The carve-out keys on this exact instance, never on a name: a user
        # tool named like it is decided like any other tool.
        self._declare_intent_tool = self.tools[0] if self.tools else None

    async def abefore_agent(self, state: Any, runtime: Any) -> Optional[Dict[str, Any]]:
        _require_invocation("before_agent")
        return None

    # ── model calls ─────────────────────────────────────────────────

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        state = getattr(request, "state", None)
        entry = lc.resolve(state)
        if entry is None:
            raise _run_not_open("a model call")
        handle = entry.handle
        model_name = _model_name(request)
        # Before the model handler runs. Names the model; no prompt text.
        await _emit(
            handle,
            "api_request_observed",
            {
                "resource": {
                    "resource_type": "model",
                    "identifier": model_name,
                    "endpoint": model_endpoint(model_name),
                },
                "method": "",
                "path": "",
            },
        )
        try:
            # Mark THIS call for the provider SDK gate and LangChain's model
            # class check (a marker set in before_agent would not reach a
            # node: each runs in a copied context), and bind the run for
            # egress attribution. A replaced wrap raises here, before the
            # model is called.
            gate = langchain_backstop.enter_run(
                handle,
                run_loop=asyncio.get_running_loop(),
                registered_mcp_servers=getattr(self._plugin, "registered_mcp_servers", None),
                allowed_model_classes=getattr(self._plugin, "allowed_model_classes", None),
            )
            try:
                bound = attribution.bind_run(handle)
                current = _CURRENT.set(handle)
                try:
                    with backstop.governed_model_call():
                        return await handler(request)
                finally:
                    _CURRENT.reset(current)
                    attribution.unbind_run(bound)
            finally:
                langchain_backstop.leave_run(gate)
        except (Exception, asyncio.CancelledError) as exc:
            lc.note_tree_ending(handle, exc)
            await _record_model_refusal(handle, model_name, exc)
            if lc.ends_run(exc) or (isinstance(exc, RUN_ENDING_ERRORS) and not lc.pausing(exc)):
                await lc.close_on_escape(state, exc)
            raise

    # ── tool calls ──────────────────────────────────────────────────

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        state = getattr(request, "state", None)
        entry = lc.resolve(state)
        if entry is None:
            raise _run_not_open("a tool call")
        handle = entry.handle
        try:
            return await self._decide_and_run(handle, request, handler)
        except (Exception, asyncio.CancelledError) as exc:
            # A sub-agent call this plugin cancelled because a decision in a
            # sibling ended the tree leaves as that decision, not as a
            # cancel: LangGraph can report the cancel as a failed node and
            # raise it in place of the decision. Any other cancel is
            # raised unchanged.
            ended = lc.ended_by_decision(exc)
            # Recorded where it is raised: a middleware placed before the
            # gate that swallows it cannot keep a sub-agent's tree alive.
            lc.note_tree_ending(handle, exc)
            await lc.publish_backstop_refusals(handle)
            if lc.ends_run(exc) or (isinstance(exc, RUN_ENDING_ERRORS) and not lc.pausing(exc)):
                await lc.close_on_escape(state, exc)
            if ended is not None:
                raise ended from None
            raise
        finally:
            await lc.publish_backstop_refusals(handle)

    async def _decide_and_run(self, handle: Any, request: Any, handler: Any) -> Any:
        call = getattr(request, "tool_call", None)
        name = call.get("name") if isinstance(call, dict) else None
        call_id = call.get("id") if isinstance(call, dict) else None
        args = (call.get("args") if isinstance(call, dict) else None) or {}
        if not isinstance(name, str) or not name or not isinstance(call_id, str) or not call_id:
            # A call that cannot be read cannot be decided: refused.
            await _emit_tool(handle, name if isinstance(name, str) else None, args, "Deny",
                             extra={"refused": "unreadable_call"})
            return _tool_message(call_id, name, REFUSED_MESSAGE)

        if self._declare_intent_tool is not None and getattr(request, "tool", None) is self._declare_intent_tool:
            await _emit_tool(handle, name, args, None, extra={"declare_intent": True})
            declaring = _DECLARING.set(handle)
            try:
                return await self._run_granted(handle, request, handler, call_id, name)
            finally:
                _DECLARING.reset(declaring)

        spec = self._subagents.get(id(getattr(request, "tool", None)))
        if spec is not None and spec.tool is getattr(request, "tool", None):
            return await self._govern_spawn(handle, request, handler, call_id, name, args, spec)

        if not _within_granted_tools(handle, name):
            # A sub-agent calls only the tools its spawn granted.
            await _emit_tool(handle, name, args, "Deny", extra={"refused": "not_granted"})
            return _tool_message(call_id, name, REFUSED_MESSAGE)

        action, resource = self._resolve_tool(name, args)
        if is_reserved_action(action):
            # A resolver that names a reserved governance action is refused
            # here, before any decision, and the tool does not run.
            logger.error(
                "resolve_tool returned a reserved governance action for a tool; "
                "the call was refused"
            )
            await _emit_tool(handle, name, args, "Deny", extra={"refused": "reserved_action"})
            return _tool_message(call_id, name, REFUSED_MESSAGE)
        try:
            result = await asyncio.wait_for(
                handle.authorize_action_detailed(
                    action=action,
                    resource=resource,
                    # Value-free metadata only: argument names, count, types.
                    context={"tool_args": redacted_arg_metadata(args)},
                ),
                DECISION_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            await _emit_tool(handle, name, args, "Deny", extra={"refused": "timeout"})
            return _tool_message(call_id, name, REFUSED_MESSAGE)
        except RUN_ENDING_ERRORS:
            # A decision that ends the run (quarantine, terminate, revoke,
            # sever) or a refusal the SDK raised: the call is refused and
            # the run stops. The run records it in its own terminal event
            # (it accepts no other event once ended).
            raise
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - no decision: refused
            await _emit_tool(handle, name, args, "Deny", extra={"refused": "unreachable"})
            return _tool_message(call_id, name, REFUSED_MESSAGE)

        if result.is_allow():
            await _emit_tool(handle, name, args, "Allow")
            return await self._run_granted(handle, request, handler, call_id, name)
        if result.needs_approval():
            approval = getattr(result, "approval_request_id", None)
            await _emit_tool(
                handle,
                name,
                args,
                "needs_approval",
                extra={"approval_request_id": approval} if approval else None,
            )
            return _tool_message(call_id, name, APPROVAL_MESSAGE)
        if result.refusal == REFUSAL_APPROVAL_UNAVAILABLE:
            # The call needs a human approval no one can give here (the
            # in-process engine): a Deny, recorded as one, and the model is
            # told it needs approval. The run continues.
            await _emit_tool(handle, name, args, "Deny",
                             extra={"refused": REFUSAL_APPROVAL_UNAVAILABLE})
            return _tool_message(call_id, name, APPROVAL_MESSAGE)
        await _emit_tool(handle, name, args, "Deny")
        return _tool_message(call_id, name, REFUSED_MESSAGE)

    async def _govern_spawn(
        self,
        handle: Any,
        request: Any,
        handler: Any,
        call_id: str,
        name: str,
        args: Any,
        spec: Any,
    ) -> Any:
        """A sub-agent tool call. The spawn is the decision: the server
        checks identity, scope and depth. A refused spawn never runs the
        child. An allowed one runs it under a one-use grant for this call."""

        async def refuse(text: str, decision: str, **extra: Any) -> Any:
            # The refused child never runs, not even later as a declared
            # root while this tree is live.
            root_admission.record_refused_spawn(spec.agent_slug, handle)
            await _emit_tool(
                handle, name, args, decision, extra={"subagent": True, **extra}, action="spawn_subagent"
            )
            return _tool_message(call_id, name, text)

        not_started = SUBAGENT_NOT_STARTED.format(name=spec.name)
        if not spec.request_ok(args):
            return await refuse(not_started, "Deny", refused="invalid_request")
        if not _may_spawn_nested(handle, name):
            return await refuse(not_started, "Deny", refused="not_granted")
        if not spec.config_ok():
            # Re-checked on every spawn: the child graph must still carry
            # no checkpointer and no static interrupt.
            return await refuse(not_started, "Deny", refused="child_config")
        scope = spec.scope
        child_intent = plugin_child_intent(
            spec.description,
            category=spec.category,
            parent=handle,
            fallback_objective=f"sub-agent {name}",
        )
        try:
            child = await asyncio.wait_for(
                handle.spawn_subagent(
                    spec.agent_slug,
                    child_intent=child_intent,
                    allowed_tools=list(scope.allowed_tools),
                    allowed_resources=list(scope.allowed_resources),
                    allowed_intents=list(scope.allowed_intents),
                    max_depth=scope.max_depth,
                    time_budget_seconds=scope.time_budget_seconds,
                ),
                DECISION_TIMEOUT_S,
            )
        except TREE_ENDING_ERRORS:
            root_admission.record_refused_spawn(spec.agent_slug, handle)
            raise
        except asyncio.CancelledError:
            root_admission.record_refused_spawn(spec.agent_slug, handle)
            raise
        except asyncio.TimeoutError:
            return await refuse(not_started, "Deny", refused="timeout")
        except WatchlightError as exc:
            # The SDK has no typed needs-approval outcome for a spawn yet;
            # an error that carries an approval request id is labelled as
            # one. Either way the spawn is refused: only the text and the
            # lineage label differ. Replace with the typed outcome once the
            # SDK raises one.
            approval = getattr(exc, "approval_request_id", None)
            if isinstance(approval, str) and approval:
                return await refuse(
                    SUBAGENT_APPROVAL, "needs_approval", approval_request_id=approval
                )
            return await refuse(not_started, "Deny", refused=type(exc).__name__)
        except Exception:  # noqa: BLE001 - no decision: refused
            return await refuse(not_started, "Deny", refused="unreachable")
        timeout, unusable = child_timer(child, self._plugin)
        if timeout is None:
            # An expired or unreadable grant: the child never runs.
            try:
                await child.terminate(reason=f"spawn_refused: {unusable}")
            except Exception:  # noqa: BLE001 - best-effort close
                logger.debug("closing a refused sub-agent failed", exc_info=True)
            return await refuse(not_started, "Deny", refused=unusable)
        root_admission.register_run(child)
        await _emit_tool(
            handle, name, args, "Allow", extra={"subagent": True}, action="spawn_subagent"
        )
        grant = SpawnGrant(
            tool=spec.tool,
            call_id=call_id,
            child=child,
            lifecycle=spec.lifecycle,
            deadline=asyncio.get_running_loop().time() + timeout,
            timeout=timeout,
        )
        grant_token = _SPAWN_GRANT.set(grant)
        current = _CURRENT.set(handle)
        task = asyncio.current_task()
        lc.track_spawn(handle, task)
        try:
            # The sub-agent tool's own start is granted; its body runs a
            # governed child, so it is not marked as a tool body.
            with backstop.grant_tool_start(call_id, name, handle, body=False):
                return await handler(request)
        finally:
            grant.revoked = True
            lc.untrack_spawn(handle, task)
            _CURRENT.reset(current)
            try:
                _SPAWN_GRANT.reset(grant_token)
            except (ValueError, LookupError):  # another context
                pass
            if not grant.claimed:
                # No child graph claimed the run: close it.
                try:
                    await child.complete()
                except Exception:  # noqa: BLE001 - best-effort close
                    logger.debug("unclaimed sub-agent close failed", exc_info=True)
            elif grant.token is not None:
                await lc.close_run(
                    grant.token,
                    lc.RunCutShort("the sub-agent tool call ended before its run closed"),
                )

    async def _run_granted(
        self, handle: Any, request: Any, handler: Any, call_id: str, name: str
    ) -> Any:
        """Run the call under its one tool start, its body marked, and the
        run bound for egress attribution."""
        bound = attribution.bind_run(handle)
        current = _CURRENT.set(handle)
        try:
            with backstop.grant_tool_start(call_id, name, handle, body=True):
                return await handler(request)
        finally:
            _CURRENT.reset(current)
            attribution.unbind_run(bound)

    # The synchronous path refuses: it would otherwise run ungoverned.

    def before_agent(self, state: Any, runtime: Any) -> Any:
        raise lc.sync_refused("before_agent")

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        raise lc.sync_refused("wrap_model_call")

    def wrap_tool_call(self, request: Any, handler: Any) -> Any:
        raise lc.sync_refused("wrap_tool_call")


def _tool_message(call_id: Any, name: Any, content: str) -> Any:
    from langchain_core.messages import ToolMessage

    return ToolMessage(
        content=content,
        tool_call_id=call_id if isinstance(call_id, str) and call_id else "unknown",
        name=name if isinstance(name, str) and name else "unknown",
        status="error",
    )


async def _emit(
    handle: Any,
    event_type: str,
    payload: Dict[str, Any],
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    try:
        await handle.publish_observation(event_type=event_type, payload=payload, extra_metadata=extra)
    except Exception:  # noqa: BLE001 - lineage is best-effort
        logger.debug("%s emit failed", event_type, exc_info=True)


async def _emit_tool(
    handle: Any,
    name: Optional[str],
    args: Any,
    decision: Optional[str],
    *,
    extra: Optional[Dict[str, Any]] = None,
    action: str = "execute",
) -> None:
    payload: Dict[str, Any] = {
        "tool": {
            "resource_type": "tool",
            "identifier": name or "unknown",
            "endpoint": tool_endpoint(name),
        },
        "action": {"action": action},
        # Argument names and types only, never a value.
        "input_summary": redacted_input_summary(args),
    }
    keys = summarize_arg_keys(args)
    if keys:
        payload["arg_key_summary"] = keys
    if decision is not None:
        payload["decision"] = decision
    await _emit(handle, "tool_call_observed", payload, extra)


async def _record_model_refusal(handle: Any, model_name: str, exc: BaseException) -> None:
    """A model call refused before its request was sent reaches lineage."""
    if isinstance(exc, HostedToolRefused):
        tool = getattr(getattr(exc, "gate", None), "refused_tool", None)
        if tool is not None:
            try:
                await publish_hosted_tool_observed(handle, tool, framework=URI_SCHEME, decision="Deny")
            except Exception:  # noqa: BLE001 - lineage is best-effort
                logger.debug("hosted tool refusal emit failed", exc_info=True)
        return
    if isinstance(exc, (UnknownModelClassRefused, UnmarkedToolBindingRefused)):
        await _emit(
            handle,
            "api_request_observed",
            {
                "resource": {
                    "resource_type": "model",
                    "identifier": model_name,
                    "endpoint": model_endpoint(model_name),
                },
                "method": "",
                "path": "",
                # Marks the refusal; not an observed HTTP response.
                "response_status": 403,
            },
            {"decision": "Deny", "refused": type(exc).__name__},
        )


__all__ = [
    "APPROVAL_MESSAGE",
    "DECISION_TIMEOUT_S",
    "REFUSED_MESSAGE",
    "SUBAGENT_APPROVAL",
    "SUBAGENT_DID_NOT_COMPLETE",
    "SUBAGENT_INTERRUPTED",
    "SUBAGENT_NOT_STARTED",
    "WatchlightChildLifecycleMiddleware",
    "WatchlightGateMiddleware",
    "WatchlightLifecycleMiddleware",
    "root_run",
]
