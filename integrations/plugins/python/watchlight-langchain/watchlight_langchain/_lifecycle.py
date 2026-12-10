"""Run lifecycle of a governed LangChain agent: open, pause, close.

Private. Framework-generic: nothing here names a tool, a sub-agent or a
resource, so another LangChain-based plugin can build on it.

* **Registry.** A governed run is registered under a random run token. The
  token lives in graph state (a private field), the handle stays in this
  process: a checkpointer persists the token, never a live client. A run is
  also bound to the thread it was opened on: a token reached from another
  thread names no run.
* **Invocations.** The governed graph class (:func:`governed_graph_class`)
  opens an :class:`_Invocation` around every ``astream``, the path every
  async entry point of a compiled graph takes. It records the runs the
  invocation opened or resumed, so the invocation can close what is still
  open when the graph exits by an exception no governance hook saw (a
  recursion limit, another middleware's error, a cancel, a stream the caller
  stopped reading). The class survives ``copy`` and ``with_config``.
* **Pauses.** An interrupt pauses a run; it does not end it. A paused run
  stays registered (and live) for its resume for at most its TTL; then it
  is closed as failed, it stops counting as live and its owner slot is
  freed. A resume after that, or in another process, finds no run and is
  refused.
* **Closes.** A run leaves the registry and stops counting as live before
  any await; the close itself (refusal lineage, terminal event) runs in a
  task of its own, shielded from a cancel of the caller. A run that closes
  cancels the spawns still running under it, so a tree ends as a whole.
"""

from __future__ import annotations

import asyncio
import contextvars
import time
import uuid
import weakref
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional

from watchlight_core import (
    AgentQuarantinedError,
    AgentRevokedError,
    ExecutionTerminatedError,
    GovernanceUnavailable,
    RunHandleState,
    SubtreeSeveredError,
    get_logger,
    root_admission,
)
from watchlight_core import langchain_tool_backstop as backstop

logger = get_logger("watchlight_langchain.lifecycle")

#: The graph-state key that carries a run's token.
STATE_TOKEN_KEY = "wl_run_token"

#: This plugin's name for the one-LangChain-governing-plugin-per-process rule.
OWNER = "watchlight-langchain"

#: How long a thread's checkpoint is read for, to tell a paused run from an
#: ended one. A slower read counts as not paused, and the run closes.
STATE_READ_TIMEOUT_S = 1.0

#: The clock paused-run deadlines are read on (tests replace it).
_clock = time.monotonic


class RunNotOpen(GovernanceUnavailable):
    """A governed hook found no open run for the graph state it was given:
    the run was closed, its pause expired, it was opened on another thread,
    or in another process. Nothing ran; start a new invocation."""

    code = "run_not_open"


class PausedRunExpired(GovernanceUnavailable):
    """A run paused at an interrupt was not resumed within its TTL; it was
    closed as failed."""

    code = "paused_run_expired"


@dataclass(eq=False)
class _RunEntry:
    handle: Any
    root: bool
    ttl_seconds: float
    thread_id: Optional[str]
    #: Set while the run is paused: the clock reading it expires at.
    paused_until: Optional[float] = None
    timer: Optional[asyncio.TimerHandle] = None
    #: A sub-agent's local time budget: the loop time it ends at.
    deadline: Optional[float] = None


#: Open runs by token.
_REGISTRY: Dict[str, _RunEntry] = {}

#: Runs opened with ``plugin.start_run`` (explicit form), live until they end.
_EXPLICIT: List[Any] = []

#: Closes that run detached from the invocation that started them, kept
#: referenced until they finish.
_BACKGROUND: "set[asyncio.Task[None]]" = set()

#: Runs that expired when no loop was running to publish their close.
_UNCLOSED: List["_RunEntry"] = []


def _expired(entry: _RunEntry) -> bool:
    return entry.paused_until is not None and _clock() >= entry.paused_until


def live_handles() -> List[Any]:
    """The governed runs of this plugin live now (the backstop's and the
    owner rule's source). A paused run past its TTL is expired here, so it
    stops counting everywhere (registry, live count, root admission) even
    when the loop that would have fired its timer has ended."""
    _EXPLICIT[:] = [h for h in _EXPLICIT if root_admission.handle_is_live(h)]
    _expire_due()
    return [e.handle for e in list(_REGISTRY.values()) if not _expired(e)] + list(_EXPLICIT)


def install_backstop() -> None:
    """Once per process: refuse tool and model starts no governed agent
    authorized while a governed run of any plugin is live, and register
    this plugin for the owner rule."""
    backstop.install(live_handles, owner=OWNER)


def track_explicit_run(handle: Any) -> None:
    install_backstop()
    _EXPLICIT.append(handle)


def current_thread_id() -> Optional[str]:
    """The LangGraph thread the calling node runs on, or ``None`` (no
    checkpointer, or not inside a graph)."""
    try:
        from langgraph.config import get_config

        config = get_config()
    except Exception:  # noqa: BLE001 - outside a runnable context
        return None
    configurable = config.get("configurable") if isinstance(config, dict) else None
    thread = configurable.get("thread_id") if isinstance(configurable, dict) else None
    return None if thread is None else str(thread)


def state_token(state: Any) -> Optional[str]:
    token = state.get(STATE_TOKEN_KEY) if isinstance(state, dict) else getattr(
        state, STATE_TOKEN_KEY, None
    )
    return token if isinstance(token, str) and token else None


# ─── Invocations ─────────────────────────────────────────────────────


@dataclass(eq=False)
class _Invocation:
    tokens: List[str] = field(default_factory=list)
    live: bool = True
    #: True once an interrupt passed through this invocation.
    interrupted: bool = False

    def note(self, token: Optional[str]) -> None:
        """Record a run this invocation acts for (opened, or resumed). A
        run another live invocation acts for is never recorded, so one
        invocation never closes another's run."""
        if token is None or token not in _REGISTRY:
            return
        owner = _RUN_OWNERS.get(token)
        if owner is not None and owner is not self and owner.live:
            return
        _RUN_OWNERS[token] = self
        if token not in self.tokens:
            self.tokens.append(token)

    def end(self) -> None:
        self.live = False
        for token in self.tokens:
            if _RUN_OWNERS.get(token) is self:
                del _RUN_OWNERS[token]


_RUN_OWNERS: Dict[str, _Invocation] = {}

_INVOCATION: contextvars.ContextVar[Optional[_Invocation]] = contextvars.ContextVar(
    "watchlight_langchain._invocation", default=None
)


def invocation_open() -> bool:
    return _INVOCATION.get() is not None


def open_invocation() -> "tuple[_Invocation, contextvars.Token]":
    invocation = _Invocation()
    return invocation, _INVOCATION.set(invocation)


def end_invocation(invocation: _Invocation, token: contextvars.Token) -> None:
    invocation.end()
    try:
        _INVOCATION.reset(token)
    except (ValueError, LookupError):  # ended in another context
        pass


def note_interrupt() -> None:
    invocation = _INVOCATION.get()
    if invocation is not None:
        invocation.interrupted = True


def is_graph_control_flow(exc: BaseException) -> bool:
    """LangGraph's control-flow exceptions (an interrupt, a ``Command`` to
    the parent graph) pause or redirect a run; they never close it."""
    try:
        from langgraph.errors import GraphBubbleUp
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, GraphBubbleUp)


def is_interrupt(exc: BaseException) -> bool:
    """An interrupt: the only control flow that pauses a run."""
    try:
        from langgraph.errors import GraphInterrupt
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, GraphInterrupt)


def ends_run(exc: BaseException) -> bool:
    """Control flow that is not an interrupt (a handoff, a drain): the
    run does not pause, so it closes at once."""
    return is_graph_control_flow(exc) and not is_interrupt(exc)


def is_handoff(exc: BaseException) -> bool:
    """A ``Command`` to the parent graph: the agent's turn is over and the
    run closes as completed. Any other control flow that ends the run (a
    drain) closes it as failed."""
    try:
        from langgraph.errors import ParentCommand
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, ParentCommand)


class RunCutShort(GovernanceUnavailable):
    """The graph stopped the run before it finished (for example a
    cooperative drain on shutdown); the run is closed as failed."""

    code = "run_cut_short"


class SubagentTimedOut(GovernanceUnavailable):
    """A sub-agent ran past its granted time budget and was stopped; its
    run is closed as failed."""

    code = "subagent_timed_out"


class SubagentInterrupted(GovernanceUnavailable):
    """A sub-agent stopped for human input, which a sub-agent does not
    support; its run is closed as failed."""

    code = "subagent_interrupted"


#: The decisions that end a run and, raised in a sub-agent, the whole tree.
TREE_ENDING_ERRORS = (
    AgentQuarantinedError,
    ExecutionTerminatedError,
    SubtreeSeveredError,
    AgentRevokedError,
)

#: The attribute on a run handle that holds the first tree-ending decision
#: raised under it, recorded where it was raised. A middleware that later
#: swallows the exception cannot hide it.
TREE_ENDED_ATTR = "_watchlight_tree_ended"


def note_tree_ending(handle: Any, exc: BaseException) -> None:
    """Record ``exc`` on ``handle`` when it is a tree-ending decision (the
    first one wins)."""
    if handle is None or not isinstance(exc, TREE_ENDING_ERRORS):
        return
    if getattr(handle, TREE_ENDED_ATTR, None) is None:
        try:
            setattr(handle, TREE_ENDED_ATTR, exc)
        except Exception:  # noqa: BLE001 - pragma: a handle always takes it
            logger.warning("a tree-ending decision could not be recorded on its run")


def tree_ended(handle: Any) -> Optional[BaseException]:
    """The tree-ending decision raised under ``handle``, or ``None``."""
    exc = getattr(handle, TREE_ENDED_ATTR, None)
    return exc if isinstance(exc, TREE_ENDING_ERRORS) else None


#: The attribute a tree-ending exception raised in a sub-agent carries:
#: the sub-agent's execution id, recorded as the origin when its parent
#: closes.
SUBAGENT_ORIGIN_ATTR = "_watchlight_subagent_origin"


# ─── Spawns in flight ────────────────────────────────────────────────

#: The tool-call tasks running a sub-agent, by the parent handle's id.
_SPAWNS: Dict[int, "set[asyncio.Task[Any]]"] = {}


def track_spawn(parent: Any, task: Optional["asyncio.Task[Any]"]) -> None:
    if task is not None:
        _SPAWNS.setdefault(id(parent), set()).add(task)


def untrack_spawn(parent: Any, task: Optional["asyncio.Task[Any]"]) -> None:
    tasks = _SPAWNS.get(id(parent))
    if tasks is None or task is None:
        return
    tasks.discard(task)
    if not tasks:
        _SPAWNS.pop(id(parent), None)


#: The spawn tasks this plugin cancelled because a decision ended their
#: parent's tree, with that decision. Read by :func:`ended_by_decision`.
_CANCELLED_BY_DECISION: "weakref.WeakKeyDictionary[asyncio.Task[Any], BaseException]" = (
    weakref.WeakKeyDictionary()
)


def _cancel_spawns(parent: Any) -> None:
    """Cancel the sub-agent calls still running under ``parent``, which has
    closed: nothing of its tree keeps running. When a decision ended the
    tree, each cancelled task records it, so the cancel can surface as that
    decision (:func:`ended_by_decision`)."""
    current = None
    try:
        current = asyncio.current_task()
    except RuntimeError:  # no running loop
        pass
    ended = tree_ended(parent)
    for task in list(_SPAWNS.pop(id(parent), ())):
        if task is not current and not task.done():
            task.cancel()
            if ended is not None:
                _CANCELLED_BY_DECISION.setdefault(task, ended)


def ended_by_decision(exc: BaseException) -> Optional[BaseException]:
    """The tree-ending decision to raise in place of ``exc``, or ``None``.

    Only when ``exc`` is the cancel this plugin itself sent to the current
    task because a decision ended its parent's tree, and nothing else asked
    to cancel the task too. The cancel is then taken back (``uncancel``) and
    the caller raises the decision instead: the task still stops, and the
    caller sees the documented error rather than a cancel the framework may
    report as a failed node. Any other cancel returns ``None`` and
    propagates unchanged, as does every cancel on Python 3.10, which cannot
    count cancel requests."""
    if not isinstance(exc, asyncio.CancelledError):
        return None
    try:
        task = asyncio.current_task()
    except RuntimeError:  # no running loop
        return None
    if task is None:
        return None
    ended = _CANCELLED_BY_DECISION.pop(task, None)
    cancelling = getattr(task, "cancelling", None)
    if ended is None or cancelling is None or cancelling() != 1:
        return None
    task.uncancel()
    return ended


def pausing(exc: BaseException) -> bool:
    """Whether ``exc`` escaping a governance wrap pauses the run: an
    interrupt, or a cancel after an interrupt of this invocation. Any other
    control flow (a handoff) does not pause."""
    if is_interrupt(exc):
        note_interrupt()
        return True
    if is_graph_control_flow(exc):
        return False
    invocation = _INVOCATION.get()
    return (
        isinstance(exc, asyncio.CancelledError)
        and invocation is not None
        and invocation.interrupted
    )


# ─── Registry ────────────────────────────────────────────────────────


def register(
    handle: Any, *, is_root: bool, ttl_seconds: float, deadline: Optional[float] = None
) -> str:
    """Register an opened run; returns its token for graph state."""
    install_backstop()
    token = f"wlrun_{uuid.uuid4().hex}"
    _REGISTRY[token] = _RunEntry(
        handle,
        root=is_root,
        ttl_seconds=float(ttl_seconds),
        thread_id=current_thread_id(),
        deadline=deadline,
    )
    invocation = _INVOCATION.get()
    if invocation is not None:
        invocation.note(token)
    return token


def resolve(state: Any) -> Optional[_RunEntry]:
    """The open run ``state`` names, recorded in the current invocation, or
    ``None``: no token, a closed or expired run, or one opened on another
    thread. A run whose pause has expired is closed here. Callers MUST
    refuse on ``None``."""
    token = state_token(state)
    if token is None:
        return None
    entry = _REGISTRY.get(token)
    if entry is None:
        return None
    if entry.thread_id != current_thread_id():
        return None
    owner = _RUN_OWNERS.get(token)
    if owner is not None and owner.live and owner is not _INVOCATION.get():
        # Another live invocation acts for this run: a token carried into
        # this graph's state (a tool's ``Command(update=...)``) names no run
        # here.
        logger.warning("a run token owned by another live invocation was refused")
        return None
    if entry.paused_until is not None:
        if _expired(entry):
            _expire(token, entry)
            return None
        _resume(entry)
    invocation = _INVOCATION.get()
    if invocation is not None:
        invocation.note(token)
    return entry


def _resume(entry: _RunEntry) -> None:
    entry.paused_until = None
    if entry.timer is not None:
        entry.timer.cancel()
        entry.timer = None


def detach(token: Optional[str]) -> Optional[_RunEntry]:
    """Take a run out of the registry and stop it counting as live for the
    provider SDK gate. Synchronous, so a close that is itself cancelled has
    still done both."""
    entry = _REGISTRY.pop(token, None) if token else None
    if entry is None:
        return None
    _resume(entry)
    release_hosted_gate(entry.handle)
    _cancel_spawns(entry.handle)
    return entry


def release_hosted_gate(handle: Any) -> None:
    release = getattr(handle, "_release_hosted_gate", None)
    if callable(release):
        release()


async def publish_backstop_refusals(handle: Any) -> None:
    """Publish, value-free, what the backstop refused under ``handle``. The
    refusal itself already held; a publish failure is logged and counted."""
    for refusal in backstop.take_refusals(handle):
        try:
            if refusal.kind == "tool":
                await handle.publish_observation(
                    event_type="tool_call_observed",
                    payload={
                        "tool": {
                            "resource_type": "tool",
                            "identifier": refusal.name,
                            "endpoint": f"langchain://tool/{refusal.name}",
                        },
                        "action": {"action": "execute"},
                        "decision": "Deny",
                    },
                    extra_metadata={"backstop": True},
                )
            else:
                await handle.publish_observation(
                    event_type="api_request_observed",
                    payload={
                        "resource": {
                            "resource_type": "model",
                            "identifier": refusal.name,
                            "endpoint": f"langchain://model/{refusal.name}",
                        },
                        "method": "",
                        "path": "",
                        "response_status": 403,
                    },
                    extra_metadata={"backstop": True, "decision": "Deny"},
                )
        except Exception:  # noqa: BLE001 - the refusal itself already held
            backstop.record_emit_failure()
            logger.warning(
                "backstop refusal could not be published to lineage (kind=%s)",
                refusal.kind,
                exc_info=True,
            )


async def finish(entry: _RunEntry, exc: Optional[BaseException]) -> None:
    """Record the refusals and the terminal event of a detached run under
    its own handle: completed when ``exc`` is ``None``, else failed.
    Best-effort."""
    handle = entry.handle
    if exc is not None and is_handoff(exc):
        exc = None  # a handoff ends the agent's turn: completed
    elif exc is not None and ends_run(exc):
        # Cut short (a drain): failed, with a value-free reason.
        exc = RunCutShort(f"the graph stopped the run before it finished ({type(exc).__name__})")
    elif isinstance(exc, asyncio.CancelledError) and _past_deadline(entry):
        exc = SubagentTimedOut("the sub-agent ran past its time budget")
    origin = getattr(exc, SUBAGENT_ORIGIN_ATTR, None) if exc is not None else None
    try:
        await publish_backstop_refusals(handle)
        if exc is not None and handle.state is RunHandleState.QUARANTINED:
            # The quarantined completion is its terminal event.
            await handle.complete()
        if isinstance(origin, str) and origin and origin != getattr(handle, "execution_id", None):
            # A decision in a sub-agent ended this tree: the record names
            # the sub-agent it came from. The first close wins.
            await handle.terminate(
                reason=f"subagent_ended_run: {type(exc).__name__} in {origin}"[:240]
            )
        if entry.root:
            if exc is None:
                await handle.__aexit__(None, None, None)
            else:
                await handle.__aexit__(type(exc), exc, exc.__traceback__)
        elif exc is None:
            await handle.complete()
        else:
            await handle.terminate(reason=f"run_failed: {type(exc).__name__}")
    except Exception:  # noqa: BLE001 - teardown must not mask the error
        logger.debug("run close failed", exc_info=True)
    finally:
        release_hosted_gate(handle)


def _past_deadline(entry: _RunEntry) -> bool:
    if entry.deadline is None:
        return False
    try:
        return asyncio.get_running_loop().time() >= entry.deadline
    except RuntimeError:  # pragma: no cover - always inside the loop here
        return False


def run_open(token: Optional[str]) -> bool:
    return token is not None and token in _REGISTRY


async def close_run(token: Optional[str], exc: Optional[BaseException]) -> None:
    """Close the run ``token`` names, when it is still open: out of the
    registry before any await, then its close shielded from a cancel."""
    entry = detach(token)
    if entry is not None:
        await asyncio.shield(_spawn_close([entry], exc))


async def close_on_escape(state: Any, exc: BaseException) -> None:
    """Close the run ``state`` names when ``exc`` escapes a governance hook
    and ends the run (LangGraph never runs ``after_agent`` for a run that
    raised). Only the run found by the state's own token is closed. An
    interrupt leaves it open; a handoff closes it as completed."""
    if is_interrupt(exc):
        return
    token = state_token(state)
    entry = _REGISTRY.get(token) if token else None
    if entry is None or entry.thread_id != current_thread_id():
        return
    detach(token)
    await finish(entry, exc)


def _spawn_close(entries: List[_RunEntry], exc: Optional[BaseException]) -> "asyncio.Task[None]":
    async def _finish_all() -> None:
        for entry in entries:
            await finish(entry, exc)

    task = asyncio.get_running_loop().create_task(_finish_all())
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)
    return task


async def close_invocation(invocation: _Invocation, exc: BaseException) -> None:
    """Close every run ``invocation`` acts for that is still open, after
    the graph exited with ``exc``. Each leaves the registry before any
    await; the closes run shielded from a cancel of the caller. An
    interrupt leaves them open; a handoff closes them as completed."""
    if is_interrupt(exc):
        return
    entries = [e for e in (detach(t) for t in reversed(invocation.tokens)) if e is not None]
    if entries:
        await asyncio.shield(_spawn_close(entries, exc))


# ─── Paused runs ─────────────────────────────────────────────────────


def _expire(token: str, entry: _RunEntry) -> None:
    """Close a paused run whose TTL passed: synchronously out of the
    registry and the live count, then its close in the background."""
    if _REGISTRY.get(token) is not entry:
        return
    detach(token)
    _forget_root(entry.handle)
    exc = PausedRunExpired(
        f"Watchlight closed a run paused at an interrupt: it was not resumed "
        f"within its TTL ({entry.ttl_seconds:g} seconds)"
    )
    logger.warning("a paused governed run was not resumed within its TTL; closed as failed")
    try:
        _spawn_close([entry], exc)
    except RuntimeError:  # no running loop: closed by the next sweep
        _UNCLOSED.append(entry)


def _on_timer(token: str, entry: _RunEntry) -> None:
    entry.timer = None
    if _REGISTRY.get(token) is not entry or entry.paused_until is None:
        return  # closed, or resumed
    owner = _RUN_OWNERS.get(token)
    if owner is not None and owner.live:
        return
    _expire(token, entry)


def start_pause_clocks(invocation: _Invocation) -> None:
    """Start the TTL of every run the ended invocation leaves open (a run
    paused at an interrupt)."""
    for token in invocation.tokens:
        entry = _REGISTRY.get(token)
        if entry is None or entry.paused_until is not None:
            continue
        owner = _RUN_OWNERS.get(token)
        if owner is not None and owner.live:
            continue
        entry.paused_until = _clock() + entry.ttl_seconds
        try:
            entry.timer = asyncio.get_running_loop().call_later(
                entry.ttl_seconds, _on_timer, token, entry
            )
        except RuntimeError:  # pragma: no cover - always inside the loop here
            entry.timer = None


def _forget_root(handle: Any) -> None:
    """Stop root admission counting a run that expired: it can no longer
    govern anything, and its close may have to wait for a loop."""
    with root_admission._lock:  # noqa: SLF001 - the run can never resume
        root_admission._runs.discard(handle)  # noqa: SLF001


def _expire_due() -> None:
    """Expire, synchronously, every paused run past its TTL that no live
    invocation acts for."""
    for token, entry in list(_REGISTRY.items()):
        owner = _RUN_OWNERS.get(token)
        if _expired(entry) and not (owner is not None and owner.live):
            _expire(token, entry)


async def sweep_expired() -> None:
    """Close every paused run past its TTL that no timer closed (its loop
    has ended), before a new run is admitted; and publish the closes of
    runs that expired with no loop to publish them."""
    pending, _UNCLOSED[:] = list(_UNCLOSED), []
    if pending:
        exc = PausedRunExpired("Watchlight closed a paused run that was not resumed within its TTL")
        await asyncio.shield(_spawn_close(pending, exc))
    expired = [
        (t, e)
        for t, e in list(_REGISTRY.items())
        if _expired(e) and not (_RUN_OWNERS.get(t) is not None and _RUN_OWNERS[t].live)
    ]
    entries = []
    for token, entry in expired:
        if detach(token) is entry:
            _forget_root(entry.handle)
            entries.append(entry)
    if entries:
        exc = PausedRunExpired("Watchlight closed a paused run that was not resumed within its TTL")
        await asyncio.shield(_spawn_close(entries, exc))


# ─── The governed graph class ────────────────────────────────────────


_GOVERNED_CLASSES: Dict[type, type] = {}

_SYNC_REFUSED = (
    "Watchlight governs LangChain agents on the async runtime only: call "
    "`await agent.ainvoke(...)` or `agent.astream(...)` (for example "
    "`asyncio.run(agent.ainvoke(...))`). The synchronous invoke, stream and "
    "batch are refused rather than run ungoverned."
)


def sync_refused(where: str) -> GovernanceUnavailable:
    return GovernanceUnavailable(f"{_SYNC_REFUSED} (refused at {where})")


def governed_graph_class(base: type) -> type:
    """A subclass of the compiled graph's class whose ``astream`` tracks the
    invocation and closes the runs it leaves open, and whose synchronous
    ``stream`` (behind ``invoke`` and ``batch``) is refused. Only the
    returned graph object is given this class; copies LangGraph makes of it
    (``copy``, ``with_config``) keep it."""
    cached = _GOVERNED_CLASSES.get(base)
    if cached is not None:
        return cached

    class _Governed(base):  # type: ignore[valid-type,misc]
        def stream(self, *args: Any, **kwargs: Any) -> Any:
            raise sync_refused("stream")

        def invoke(self, *args: Any, **kwargs: Any) -> Any:
            raise sync_refused("invoke")

        async def astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            invocation, token = open_invocation()
            config = _config_of(args, kwargs)
            try:
                async for part in super().astream(*args, **kwargs):
                    if _carries_interrupt(part):
                        note_interrupt()
                    yield part
            except BaseException as exc:
                await _close_unless_paused(self, invocation, exc, config)
                raise
            else:
                await _settle_after_return(self, invocation, config)
            finally:
                end_invocation(invocation, token)
                start_pause_clocks(invocation)

    _Governed.__name__ = f"Governed{base.__name__}"
    _Governed.__qualname__ = _Governed.__name__
    _Governed.__module__ = "watchlight_langchain.factory"
    _GOVERNED_CLASSES[base] = _Governed
    return _Governed


def _carries_interrupt(part: Any) -> bool:
    if isinstance(part, tuple) and part:
        part = part[-1]
    return isinstance(part, dict) and "__interrupt__" in part


def _config_of(args: tuple, kwargs: Dict[str, Any]) -> Any:
    if "config" in kwargs:
        return kwargs["config"]
    return args[1] if len(args) > 1 else None


async def _read_state(graph: Any, config: Any) -> "tuple[Any, Optional[BaseException]]":
    """The thread's checkpoint, bounded; ``(None, cancel)`` when it cannot
    be read (no checkpointer, unreadable, slow, or cancelled)."""
    try:
        return await asyncio.wait_for(graph.aget_state(config), STATE_READ_TIMEOUT_S), None
    except Exception:  # noqa: BLE001 - not paused
        return None, None
    except BaseException as exc:  # a cancel: not paused, re-raised after the close
        return None, exc


def _paused_snapshot(snapshot: Any, *, static_pause: bool) -> bool:
    if snapshot is None:
        return False
    if getattr(snapshot, "interrupts", None):
        return True
    return bool(static_pause and getattr(snapshot, "next", None))


async def _settle_after_return(graph: Any, invocation: _Invocation, config: Any) -> None:
    """After the graph returned: a run it left open is paused when an
    interrupt was seen or the thread's checkpoint shows a pending interrupt
    or node; otherwise it ended without its close hook and is closed as
    failed (fail closed)."""
    open_tokens = [t for t in invocation.tokens if t in _REGISTRY]
    if not open_tokens or invocation.interrupted:
        return
    snapshot, cancelled = await _read_state(graph, config)
    if not _paused_snapshot(snapshot, static_pause=True):
        await close_invocation(
            invocation,
            RunNotOpen("the governed graph returned without closing its run"),
        )
    if cancelled is not None:
        raise cancelled


async def _close_unless_paused(
    graph: Any, invocation: _Invocation, exc: BaseException, config: Any
) -> None:
    """Close the runs the invocation acts for after the graph raised
    ``exc``, unless the run is paused (an interrupt is pending: streamed,
    passed through a wrap, or held in the thread's checkpoint). The runs
    stop counting as live while the checkpoint is read, and count again
    only when it shows the run paused. A run another live invocation acts
    for is never closed. A handoff closes the runs at once, as completed."""
    if is_interrupt(exc):
        return
    if ends_run(exc):
        await close_invocation(invocation, exc)
        return
    if invocation.interrupted and isinstance(exc, (GeneratorExit, asyncio.CancelledError)):
        return
    handles = [_REGISTRY[t].handle for t in invocation.tokens if t in _REGISTRY]
    for handle in handles:
        release_hosted_gate(handle)
    snapshot, cancelled = await _read_state(graph, config)
    if _paused_snapshot(snapshot, static_pause=False):
        if _count_again(handles):
            return
    elif snapshot is not None:
        values = getattr(snapshot, "values", None)
        if isinstance(values, dict):
            token = state_token(values)
            entry = _REGISTRY.get(token) if token else None
            if entry is not None and entry.thread_id == _thread_of(config):
                invocation.note(token)
    await close_invocation(invocation, exc)
    if cancelled is not None:
        raise cancelled


def _thread_of(config: Any) -> Optional[str]:
    configurable = config.get("configurable") if isinstance(config, dict) else None
    thread = configurable.get("thread_id") if isinstance(configurable, dict) else None
    return None if thread is None else str(thread)


def _count_again(handles: List[Any]) -> bool:
    try:
        for handle in handles:
            count = getattr(handle, "_count_live_for_hosted_gate", None)
            if callable(count):
                count()
    except Exception:  # noqa: BLE001 - fail closed: close the run
        return False
    return True
