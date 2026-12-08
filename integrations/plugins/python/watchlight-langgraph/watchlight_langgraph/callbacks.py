"""`WatchlightCallbackHandler` — LangChain / LangGraph callback
handler that captures execution events and publishes them as
canonical Watchlight :class:`ExecutionEvent` dicts to the server.

# Design

LangChain's :class:`BaseCallbackHandler` fires hooks at well-
defined points in execution. The customer attaches an instance of
:class:`WatchlightCallbackHandler` to their graph compile or
runnable invocation; the handler captures each hook event,
buffers them internally, and publishes the translated batch on
``flush()``. The customer may call ``flush()`` at any time; a
handler made by ``RunHandle.callback_handler()`` (or built with
``run_handle=``) is also flushed by its run when the run closes:
on ``async with`` exit, whether the body returned, raised or was
cancelled, and on an explicit ``complete()`` or ``terminate()``.
That close-time flush is bounded (see
:func:`deliver_buffered_events`), and events an earlier ``flush()``
delivered are not sent again.

We deliberately buffer + flush rather than POST per-callback for
two reasons:

1. **Audit-log efficiency** — a single LangGraph execution can
   generate dozens of callback events. Posting each one would
   send one request per event. Buffering them into a single
   request keeps a run's events together.
2. **Atomicity per execution** — flushing once at the end of an
   execution lets downstream consumers reason about an execution
   as a unit. Drift detection, in particular, runs per
   completed execution; receiving events in batches that
   correspond to executions makes the consumer's job simpler.

If a customer needs near-real-time emission, they can call
``flush()`` periodically (e.g. after every tool invocation). The
buffer is reset on flush, so partial flushes don't lose events.

# Two handler classes

LangChain exposes both ``BaseCallbackHandler`` (sync) and
``AsyncCallbackHandler`` (async). We export both with identical
buffering behavior so customers can use whichever matches their
runtime. Sync handlers used in async code work (LangChain bridges
them), but async-native is cleaner.

# Failure modes

Hook methods MUST NOT raise. LangChain's callback machinery is
permissive about handler exceptions in some versions and strict
in others; either way, an exception thrown from our handler
would interrupt customer code. Every hook catches and logs
broadly.

``flush()`` never raises (except :class:`asyncio.CancelledError`).
A publish that fails returns ``0`` and logs a warning with the
number of events that were not delivered; it never falls back to
another route. A failed lineage report never stops the run.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterable, Iterator, List, Optional, cast

# `langchain_core.callbacks.BaseCallbackHandler` is the public
# interface; LangGraph transits this dependency. If a customer's
# environment is missing langchain_core, the import will fail at
# plugin load — which is fine, because they'd also be unable to
# use LangGraph at all.
try:
    from langchain_core.callbacks import (
        AsyncCallbackHandler,
        BaseCallbackHandler,
    )
except ImportError as exc:  # pragma: no cover — defensive only
    raise ImportError(
        "watchlight_langgraph.callbacks requires langchain_core; "
        "install via `pip install langchain-core` or use the plugin "
        "with the langgraph extra (already a transitive dep)."
    ) from exc

from watchlight_core import (
    BaseRunHandle,
    WatchlightContractError,
    get_logger,
    publish_and_export,
    redacted_input_summary,
    summarize_arg_keys,
    truncate_intent_objective,
)
from watchlight_core.otlp import WatchlightOtlpExporter, run_exporter_for

from . import tool_phase
from .traces import translate_langgraph_events

logger = get_logger("watchlight_langgraph.callbacks")


# Internal: a buffered-events container shared between the sync
# and async handlers. Keeping the buffering logic out of the
# callback methods keeps both handler classes thin.
class _EventBuffer:
    """Thread-safe buffer for callback events.

    LangChain callback methods fire from worker threads (a sync graph
    runs tools in a thread pool) while the run's close drains the buffer
    on the event loop. ``append`` and ``drain`` hold one lock: without
    it an ``append`` could read the old list, lose the race with the
    swap in ``drain``, and add its event to a list that has already been
    translated, so the event would be lost with no warning. A list is
    used rather than a queue because ``flush`` takes the whole batch.
    """

    def __init__(self) -> None:
        self._events: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        # Tool calls started and not yet ended, by LangChain run id.
        self._open_tools: "OrderedDict[str, _OpenToolCall]" = OrderedDict()
        # Model calls started and not yet ended, by LangChain run id: an
        # error closes one with a ``completed`` record (``raised``).
        self._open_models: "OrderedDict[str, _OpenToolCall]" = OrderedDict()

    def append(self, event: Dict[str, Any]) -> None:
        with self._lock:
            self._events.append(event)

    def drain(self) -> List[Dict[str, Any]]:
        """Swap the buffer for an empty list, returning the prior
        contents. Each drained event is marked, so a later tool end
        never changes a start record that has already been sent."""
        with self._lock:
            prior = self._events
            self._events = []
            for event in prior:
                event["_drained"] = True
        return prior

    def open_tool(self, run_id: str, call: "_OpenToolCall") -> None:
        with self._lock:
            self._open_tools[run_id] = call
            while len(self._open_tools) > _MAX_OPEN_TOOL_CALLS:
                self._open_tools.popitem(last=False)

    def close_tool(self, run_id: Optional[str]) -> Optional["_OpenToolCall"]:
        """The open call ``run_id``, removed; ``None`` when it was never
        opened or has already ended."""
        if run_id is None:
            return None
        with self._lock:
            return self._open_tools.pop(run_id, None)

    def open_model(self, run_id: str, call: "_OpenToolCall") -> None:
        with self._lock:
            self._open_models[run_id] = call
            while len(self._open_models) > _MAX_OPEN_TOOL_CALLS:
                self._open_models.popitem(last=False)

    def close_model(self, run_id: Optional[str]) -> Optional["_OpenToolCall"]:
        """The open model call ``run_id``, removed; ``None`` when it was
        never opened or has already ended."""
        if run_id is None:
            return None
        with self._lock:
            return self._open_models.pop(run_id, None)

    def phase_start(self, call: "_OpenToolCall") -> bool:
        """Whether ``call`` has a two-record shape: its start record
        already says ``started``, or that record is still held here and is
        now marked ``started``. A start record already sent unphased stays
        unphased, and so does its end."""
        with self._lock:
            if call.phased:
                return True
            if call.event.get("_drained"):
                return False
            call.event["_phase"] = "started"
            call.phased = True
            return True

    def __len__(self) -> int:
        with self._lock:
            return len(self._events)


#: Tool calls a handler tracks between their start and end. Beyond it the
#: oldest is forgotten: its end is then recorded as a single, unphased
#: record with no duration.
_MAX_OPEN_TOOL_CALLS = 1024


class _OpenToolCall:
    """A tool call whose start was recorded and whose end was not yet."""

    __slots__ = ("name", "decision", "started", "phased", "event")

    def __init__(
        self, name: str, decision: Optional[str], phased: bool, event: Dict[str, Any]
    ) -> None:
        self.name = name
        self.decision = decision
        self.started = time.monotonic()
        self.phased = phased
        self.event = event


def _capture_chain_start(
    buffer: _EventBuffer,
    serialized: Dict[str, Any],
    inputs: Dict[str, Any],
    *,
    run_id: Any = None,
    parent_run_id: Any = None,
    tags: Optional[List[str]] = None,
    metadata: Optional[Dict[str, Any]] = None,
    declared_intent_objective: Optional[str] = None,
    **kwargs: Any,
) -> None:
    # Only an objective the operator declared is recorded. Nothing is
    # derived from the graph's input: prompt text never becomes the
    # run's objective, and with no declared objective the run's
    # ``execution_started`` carries no intent fields at all.
    buffer.append(
        {
            "hook": "on_chain_start",
            "serialized": serialized or {},
            "name": (serialized or {}).get("name"),
            # Internal key (single-underscore prefix), read only by the
            # translator.
            "_intent_declared": declared_intent_objective,
            "run_id": str(run_id) if run_id is not None else None,
            "parent_run_id": str(parent_run_id) if parent_run_id is not None else None,
            "tags": list(tags or []),
            "_start_time": time.monotonic(),
        }
    )


def _capture_chain_end(
    buffer: _EventBuffer,
    outputs: Dict[str, Any],
    *,
    run_id: Any = None,
    parent_run_id: Any = None,
    **kwargs: Any,
) -> None:
    buffer.append(
        {
            "hook": "on_chain_end",
            "outputs_summary": _summarize(outputs),
            "run_id": str(run_id) if run_id is not None else None,
            "parent_run_id": str(parent_run_id) if parent_run_id is not None else None,
        }
    )


def _capture_chain_error(
    buffer: _EventBuffer,
    error: BaseException,
    *,
    run_id: Any = None,
    parent_run_id: Any = None,
    **kwargs: Any,
) -> None:
    buffer.append(
        {
            "hook": "on_chain_error",
            "error": error,
            "run_id": str(run_id) if run_id is not None else None,
            "parent_run_id": str(parent_run_id) if parent_run_id is not None else None,
        }
    )


def _capture_tool_start(
    buffer: _EventBuffer,
    serialized: Dict[str, Any],
    input_str: str,
    *,
    run_id: Any = None,
    parent_run_id: Any = None,
    inputs: Optional[Dict[str, Any]] = None,
    tool_call_id: Any = None,
    **kwargs: Any,
) -> None:
    # langchain-core >= 0.2 passes the STRUCTURED tool arguments as the
    # ``inputs`` kwarg (a dict) alongside the string ``input_str``. That
    # dict is the only place the argument KEYS are available in a
    # structured form — ``input_str`` is a flat rendering. Compute the
    # sorted-key summary HERE and buffer only the resulting string, so
    # argument VALUES are never retained beyond this callback frame.
    # Absent on older langchain-core → arg_key_summary stays None
    # (back-compat: the event simply omits the field).
    # The buffered ``_value_free_input_summary`` is value-free (argument names and
    # value types only); the raw ``input_str`` is never retained.
    arg_key_summary = summarize_arg_keys(inputs)
    name = (serialized or {}).get("name")
    # The decision this call runs under, from the grant site that let it
    # run (the ToolNode gate, governed_tool_call or the declare_intent
    # carve-out). A start no grant site marked records no decision: it is
    # never taken to be Allow.
    mark = tool_phase.current()
    claimed = mark is not None and mark.claim(
        name, tool_call_id if isinstance(tool_call_id, str) else None
    )
    decision = mark.decision if claimed and mark is not None else None
    rid = str(run_id) if run_id is not None else None
    event: Dict[str, Any] = {
        "hook": "on_tool_start",
        "serialized": serialized or {},
        "name": name,
        # Named for what it is: the translator trusts only this key
        # and redacts a plain ``input_summary`` as a raw value.
        "_value_free_input_summary": redacted_input_summary(
            inputs if isinstance(inputs, dict) else input_str
        ),
        "arg_key_summary": arg_key_summary,
        # A granted call gets its end record from on_tool_end or
        # on_tool_error, so its start is the ``started`` half of a
        # two-record call. A cancelled call never gets one.
        "_phase": "started" if claimed else None,
        "_decision": decision,
        "run_id": rid,
        "parent_run_id": str(parent_run_id) if parent_run_id is not None else None,
    }
    buffer.append(event)
    if rid is None:
        return
    buffer.open_tool(rid, _OpenToolCall(str(name or "unknown"), decision, claimed, event))
    if claimed and mark is not None:
        # On a cancel neither end hook runs: the open call is discarded and
        # nothing is recorded for its end.
        mark.on_close(lambda: buffer.close_tool(rid))


def _record_tool_end(
    buffer: _EventBuffer, run_id: Optional[str], *, completion: str
) -> Optional[Dict[str, Any]]:
    """Append the end record of the open tool call ``run_id``: its
    duration (the tool body, from its start to its end), and, when the
    call has both records, ``completed`` with the decision of its start
    and ``completion`` (``returned`` or ``raised``). ``None`` (nothing
    appended) when the call is not open."""
    call = buffer.close_tool(run_id)
    if call is None:
        return None
    event: Dict[str, Any] = {
        "hook": "on_tool_end",
        "name": call.name,
        "duration_ms": max(0, int((time.monotonic() - call.started) * 1000)),
        "run_id": run_id,
    }
    if buffer.phase_start(call):
        event["_phase"] = "completed"
        event["_decision"] = call.decision
        event["_completion"] = completion
    buffer.append(event)
    return event


def _capture_tool_end(
    buffer: _EventBuffer,
    output: str,
    *,
    run_id: Any = None,
    parent_run_id: Any = None,
    name: Optional[str] = None,
    **kwargs: Any,
) -> None:
    rid = str(run_id) if run_id is not None else None
    if _record_tool_end(buffer, rid, completion="returned") is not None:
        return
    # An end with no recorded start: a single, unphased record.
    buffer.append(
        {
            "hook": "on_tool_end",
            "name": name,
            "run_id": rid,
            "parent_run_id": str(parent_run_id) if parent_run_id is not None else None,
        }
    )


def _capture_tool_error(
    buffer: _EventBuffer,
    error: BaseException,
    *,
    run_id: Any = None,
    parent_run_id: Any = None,
    **kwargs: Any,
) -> None:
    rid = str(run_id) if run_id is not None else None
    if isinstance(error, asyncio.CancelledError):
        # A cancelled call returned nothing to the agent: it keeps only its
        # ``started`` record. Newer langchain-core reports a cancel through
        # this hook, so discard the open call instead of completing it.
        buffer.close_tool(rid)
    else:
        # The tool call's own end record first, then the error as before.
        _record_tool_end(buffer, rid, completion="raised")
    buffer.append(
        {
            "hook": "on_tool_error",
            "error": error,
            "run_id": str(run_id) if run_id is not None else None,
            "parent_run_id": str(parent_run_id) if parent_run_id is not None else None,
        }
    )


def _capture_llm_start(
    buffer: _EventBuffer,
    serialized: Dict[str, Any],
    prompts: List[str],
    *,
    run_id: Any = None,
    parent_run_id: Any = None,
    invocation_params: Optional[Dict[str, Any]] = None,
    **kwargs: Any,
) -> None:
    event: Dict[str, Any] = {
        "hook": "on_llm_start",
        "serialized": serialized or {},
        "name": (serialized or {}).get("name"),
        "model": (invocation_params or {}).get("model"),
        "invocation_params": invocation_params or {},
        "prompts": prompts,
        "run_id": str(run_id) if run_id is not None else None,
        "parent_run_id": str(parent_run_id) if parent_run_id is not None else None,
    }
    buffer.append(event)
    _open_model_call(buffer, run_id, event)


def _capture_chat_model_start(
    buffer: _EventBuffer,
    serialized: Dict[str, Any],
    messages: List[List[Any]],
    *,
    run_id: Any = None,
    parent_run_id: Any = None,
    invocation_params: Optional[Dict[str, Any]] = None,
    **kwargs: Any,
) -> None:
    event: Dict[str, Any] = {
        "hook": "on_chat_model_start",
        "serialized": serialized or {},
        "name": (serialized or {}).get("name"),
        "model": (invocation_params or {}).get("model"),
        "invocation_params": invocation_params or {},
        "messages": messages,
        "run_id": str(run_id) if run_id is not None else None,
        "parent_run_id": str(parent_run_id) if parent_run_id is not None else None,
    }
    buffer.append(event)
    _open_model_call(buffer, run_id, event)


def _open_model_call(buffer: _EventBuffer, run_id: Any, event: Dict[str, Any]) -> None:
    """Track the model call whose start record is ``event``, so an error
    can close it with a ``completed`` record."""
    if run_id is None:
        return
    buffer.open_model(str(run_id), _OpenToolCall("model", None, False, event))


def _capture_llm_end(
    buffer: _EventBuffer,
    response: Any,
    *,
    run_id: Any = None,
    **kwargs: Any,
) -> None:
    # A model call that returned keeps its single record: only an error
    # closes it with a second one.
    buffer.close_model(str(run_id) if run_id is not None else None)


def _capture_llm_error(
    buffer: _EventBuffer,
    error: BaseException,
    *,
    run_id: Any = None,
    parent_run_id: Any = None,
    **kwargs: Any,
) -> None:
    """A model call raised. Not the end of the run (the graph may retry,
    fall back or recover): the call gets a ``completed`` record with
    ``completion`` ``raised`` and the exception's class only, never its
    text, and never a terminal event. A cancelled call keeps only its
    start record."""
    rid = str(run_id) if run_id is not None else None
    call = buffer.close_model(rid)
    if isinstance(error, asyncio.CancelledError):
        return
    start = call.event if call is not None else {}
    event: Dict[str, Any] = {
        "hook": "on_llm_error",
        "name": start.get("name"),
        "model": start.get("model"),
        "invocation_params": start.get("invocation_params") or {},
        # The class name only: the exception object, which can carry a
        # response body or a credential, is not kept.
        "_error_type": type(error).__name__,
        "_completion": "raised",
        "run_id": rid,
        "parent_run_id": str(parent_run_id) if parent_run_id is not None else None,
    }
    if call is not None:
        event["duration_ms"] = max(0, int((time.monotonic() - call.started) * 1000))
        if buffer.phase_start(call):
            event["_phase"] = "completed"
    buffer.append(event)


def _capture_agent_action(
    buffer: _EventBuffer,
    action: Any,
    *,
    run_id: Any = None,
    parent_run_id: Any = None,
    **kwargs: Any,
) -> None:
    # action is typically an AgentAction with .tool and .tool_input.
    # Use getattr for defensive shape handling — if the upstream
    # changes the type, we degrade to a generic event with no
    # tool/tool_input populated.
    buffer.append(
        {
            "hook": "on_agent_action",
            "tool": getattr(action, "tool", None),
            "tool_input": getattr(action, "tool_input", None),
            "log": getattr(action, "log", None),
            "run_id": str(run_id) if run_id is not None else None,
            "parent_run_id": str(parent_run_id) if parent_run_id is not None else None,
        }
    )


def _capture_agent_finish(
    buffer: _EventBuffer,
    finish: Any,
    *,
    run_id: Any = None,
    parent_run_id: Any = None,
    **kwargs: Any,
) -> None:
    buffer.append(
        {
            "hook": "on_agent_finish",
            "return_values": getattr(finish, "return_values", None),
            "log": getattr(finish, "log", None),
            "run_id": str(run_id) if run_id is not None else None,
            "parent_run_id": str(parent_run_id) if parent_run_id is not None else None,
        }
    )


def _summarize(value: Any) -> Optional[str]:
    """Render arbitrary callback payload (dict/list/str/etc.)
    as a bounded str for capture. The actual size-bound is applied
    by the translator (120 chars); here we just coerce. Returns
    None for None to keep capture rows compact."""
    if value is None:
        return None
    rendered = str(value)
    return rendered or None


#: The run's terminal lifecycle events.
_TERMINAL_EVENT_TYPES = frozenset({"execution_completed", "execution_failed"})

#: The events a run handle writes for its own execution, never its
#: handlers: its one ``execution_started`` and its one terminal event.
_RUN_HANDLE_OWNED_EVENT_TYPES = _TERMINAL_EVENT_TYPES | {"execution_started"}


def take_translated_events(handler: Any) -> List[Dict[str, Any]]:
    """Drain ``handler``'s buffer and return its events translated to
    canonical event dicts. Synchronous: the SDK calls it (through the run
    handle) when a decision ends the run, before anything awaits.

    A handler owned by a run handle returns no ``execution_started`` for
    that run's execution: the run handle writes the run's one start, with
    the objective the handler declared (see ``RunHandle.callback_handler``).
    Nor does it return one for an execution whose start the run's tree
    already wrote (a spawned sub-agent's): each execution has one start. It also returns no terminal
    event for that run's execution: the run handle's close sends the run's
    one terminal event when the run ends (``execution_completed`` when the ``async
    with`` body returns, ``execution_failed`` when it raises or the run
    is terminated). The graph's own end or error is not the run's end: a
    run may invoke a graph more than once, and may catch an error that
    escaped one invocation and go on."""
    raw = handler._buffer.drain()  # noqa: SLF001 - the handler's own buffer
    if not raw:
        return []
    events = translate_langgraph_events(
        events=raw,
        execution_id=handler._execution_id,  # noqa: SLF001
        agent_id=handler._agent_id,  # noqa: SLF001
        session_id=handler._session_id,  # noqa: SLF001
        tenant_id=handler._tenant_id,  # noqa: SLF001
        parent_execution_id=handler._parent_execution_id,  # noqa: SLF001
    )
    handle = handler._run_handle  # noqa: SLF001
    if isinstance(handle, BaseRunHandle):
        own = handle.execution_id
        events = [
            e
            for e in events
            if not (
                e.get("execution_id") == own
                and e.get("event_type") in _RUN_HANDLE_OWNED_EVENT_TYPES
            )
            and not (
                e.get("event_type") == "execution_started"
                and handle._start_known_in_tree(e.get("execution_id"))  # noqa: SLF001
            )
        ]
    return events


def _own_root_start_handle(handler: Any, hook_kwargs: Dict[str, Any]) -> Optional[BaseRunHandle]:
    """The owning run handle when this ``on_chain_start`` is the graph's
    top-level chain for the handle's own execution (the run handle's
    trigger for its deferred start), else ``None``."""
    if hook_kwargs.get("parent_run_id") is not None:
        return None
    handle = getattr(handler, "_run_handle", None)
    if not isinstance(handle, BaseRunHandle):
        return None
    if handler._execution_id != handle.execution_id:  # noqa: SLF001
        return None
    return handle


def _drop_undelivered(handler: Any, cause: str) -> None:
    """Drain ``handler``'s buffer without sending it, logging the count at
    WARNING as the run's close does for events it cannot deliver."""
    count = len(handler._buffer.drain())  # noqa: SLF001 - the handler's own buffer
    if count:
        logger.warning(
            "callback events not delivered: %s; %d captured callback event(s) "
            "are missing from the run's lineage",
            cause,
            count,
        )


def _mark_terminal_on_handle(handle: Any, events: List[Dict[str, Any]]) -> None:
    """Tell ``handle`` which of its terminal events ``events`` carried, so
    its close does not send a second one. Only an event for the handle's
    own execution counts: a terminal event for another execution never
    suppresses this run's. No-op without a handle."""
    if handle is None:
        return
    own = getattr(handle, "execution_id", None)
    for event in events:
        if own is not None and event.get("execution_id") != own:
            continue
        etype = event.get("event_type")
        try:
            if etype == "execution_completed":
                handle.mark_execution_completed_emitted()
            elif etype == "execution_failed":
                handle.mark_execution_failed_emitted()
        except Exception:  # noqa: BLE001 — defensive
            logger.debug("mark_execution_*_emitted raised", exc_info=True)


def _check_otlp_exporter(otlp_exporter: Any) -> None:
    """Refuse an ``otlp_exporter`` that is neither ``None`` nor a
    :class:`watchlight_core.WatchlightOtlpExporter`, when it is passed."""
    if otlp_exporter is not None and not isinstance(otlp_exporter, WatchlightOtlpExporter):
        raise TypeError("otlp_exporter must be a watchlight_core.WatchlightOtlpExporter or None")


def _check_declared_objective(declared_intent_objective: Any) -> None:
    """Refuse a ``declared_intent_objective`` that was passed but is not a
    non-empty string once normalised (an empty or whitespace-only string,
    a dict, a number), when it is passed. ``None`` declares no objective.
    Raises :class:`watchlight_core.WatchlightContractError`: a declared
    objective is never dropped without a word."""
    if declared_intent_objective is None:
        return
    if truncate_intent_objective(declared_intent_objective) is None:
        got = (
            "a blank string"
            if isinstance(declared_intent_objective, str)
            else type(declared_intent_objective).__name__
        )
        raise WatchlightContractError(
            f"declared_intent_objective must be a non-empty string (got {got}); "
            "pass None to declare no objective"
        )


def _declare_on_run_handle(
    run_handle: Any, execution_id: Any, declared_intent_objective: Any
) -> None:
    """Record a hand-built handler's objective on its run handle, as
    :meth:`RunHandle.callback_handler` does. The run handle writes the
    run's one ``execution_started`` and the handler's own start for that
    execution is filtered out, so the objective must ride on the handle.

    For the handle's own execution this calls
    ``run_handle._declare_start_objective``, which raises
    :class:`watchlight_core.WatchlightContractError` when the run's start
    was already written or the objective conflicts with the run's. For
    another execution it raises the same error: a sub-agent's intent
    comes from its spawn. Nothing is recorded when it raises."""
    if declared_intent_objective is None or not isinstance(run_handle, BaseRunHandle):
        return
    if execution_id != run_handle.execution_id:
        raise WatchlightContractError(
            "declared_intent_objective applies to this run's own "
            "execution only; a sub-agent's intent comes from its spawn"
        )
    run_handle._declare_start_objective(declared_intent_objective)  # noqa: SLF001


def _flush_exporter(handler: Any) -> Optional[WatchlightOtlpExporter]:
    """The exporter a handler's flush exports to: the one passed to the
    handler; else its run's (the plugin's ``otlp_exporter``, else the one
    built from ``WL_OTLP_*``); else, for a handler with no run, the one
    built from ``WL_OTLP_*``. Never raises: an exporter that cannot be
    resolved exports nothing."""
    explicit = handler._otlp  # noqa: SLF001 - the handler's own exporter
    if explicit is not None:
        return cast(WatchlightOtlpExporter, explicit)
    try:
        handle = handler._run_handle  # noqa: SLF001
        if isinstance(handle, BaseRunHandle):
            resolved = handle.otlp_exporter()
        else:
            resolved = run_exporter_for(None)
    except Exception:  # noqa: BLE001 - export never affects governance
        return None
    return resolved if isinstance(resolved, WatchlightOtlpExporter) else None


async def _flush_handler(handler: Any, flavour: str) -> int:
    """The body of both handlers' ``flush()``: drain, translate, publish.

    Returns the number of events delivered. A publish that fails (the
    backend answers ``False`` or raises) is logged at WARNING with the
    number of events lost, and returns ``0``. A cancelled publish logs
    the same way and re-raises.
    """
    handle = handler._run_handle  # noqa: SLF001
    if (
        isinstance(handle, BaseRunHandle)
        and handler._execution_id == handle.execution_id  # noqa: SLF001
        and handler.buffered_count()
    ):
        if getattr(handle, "_completed", False):
            # The run has ended and its terminal event was sent: no start is
            # written after it, and these events are not sent.
            _drop_undelivered(handler, "the run had already ended")
            return 0
        # The run's own start is written before any event of the run, and
        # before the buffer is drained.
        try:
            await handle._mint_deferred_start(direct=False)  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001 - a lineage report never stops the run
            if getattr(handle, "_closing", False):
                # The run's close is the last flush: its events are dropped.
                _drop_undelivered(
                    handler,
                    f"the flush at the run's close failed ({type(exc).__name__})",
                )
                return 0
            # Before the close the events stay buffered for the next flush
            # or the run's close.
            logger.warning(
                "flush()%s deferred (%s): the run's execution_started could "
                "not be written; %d callback event(s) stay buffered for the "
                "next flush or the run's close",
                flavour,
                type(exc).__name__,
                handler.buffered_count(),
            )
            return 0
    events = take_translated_events(handler)
    if not events:
        return 0
    # Execution-lineage integrity. Name the owning run, so the backend
    # attaches that run's credential and the server binds these
    # translated events to the run's session (it refuses events for
    # another run). ``None`` when no handle is wired.
    run = getattr(handler._run_handle, "run", None)  # noqa: SLF001
    # The batch goes through core's ``publish_and_export``: it is exported
    # to OpenTelemetry only once the backend accepted it, an exporter that
    # fails never changes the publish result, and an event the exporter
    # already exported is skipped.
    try:
        ok = await publish_and_export(
            handler._apdp, run, events, _flush_exporter(handler)  # noqa: SLF001
        )
    except asyncio.CancelledError:
        logger.warning(
            "flush()%s cancelled: %d callback event(s) not delivered; the "
            "run's lineage is missing them",
            flavour,
            len(events),
        )
        raise
    except Exception as exc:  # noqa: BLE001 - a lineage report never stops the run
        logger.warning(
            "flush()%s publish failed (%s): %d callback event(s) not "
            "delivered; the run's lineage is missing them",
            flavour,
            type(exc).__name__,
            len(events),
        )
        return 0
    if not ok:
        logger.warning(
            "flush()%s publish was not accepted: %d callback event(s) not "
            "delivered; the run's lineage is missing them",
            flavour,
            len(events),
        )
        return 0
    # Tell the owning handle which of its terminal lifecycle events landed
    # (none for a run handle's own execution: its close sends that one),
    # only now that the publish was accepted, so its close skips its own
    # execution_completed / execution_failed. A publish that failed,
    # raised or was cancelled marks nothing, and the close sends its own
    # terminal event: the run never stays "started". (The run's close
    # flushes before it completes, in sequence. Only a caller's own
    # flush() racing the close could now send a terminal event twice; a
    # duplicate is visible, a missing one is not.)
    handler._mark_lifecycle_on_handle(events)  # noqa: SLF001
    return len(events)


#: Time a run's close allows for its callback events, beyond the lineage
#: retry budget of the client (``WATCHLIGHT_LINEAGE_RETRY_MAX_WAIT_SECONDS``,
#: default 30 seconds), which bounds a publish to a server that answers.
#: The margin bounds a publish that never returns.
CLOSE_FLUSH_MARGIN_SECONDS = 10.0


def close_flush_timeout_seconds() -> float:
    """How long a run's close waits for its callback events in total."""
    try:
        from watchlight_core._lineage_retry import LineageRetryPolicy

        budget = float(LineageRetryPolicy.from_env().max_wait_seconds)
    except Exception:  # noqa: BLE001 - fall back to the client's default
        budget = 30.0
    return budget + CLOSE_FLUSH_MARGIN_SECONDS


async def deliver_buffered_events(
    handlers: Iterable[Any], *, timeout_s: Optional[float] = None
) -> None:
    """Flush every handler in ``handlers`` that still holds events.

    Called by the owning run when it closes. Bounded: once ``timeout_s``
    (default :func:`close_flush_timeout_seconds`) has passed, the flush in
    progress is cancelled and the close goes on. Events not delivered are
    logged at WARNING with their count; this never raises, except
    :class:`asyncio.CancelledError` when the caller itself is cancelled.
    A handler that an explicit ``flush()`` already emptied sends nothing.
    """
    pending = [h for h in handlers if h.buffered_count()]
    if not pending:
        return
    budget = close_flush_timeout_seconds() if timeout_s is None else timeout_s
    # Captured (untranslated) event counts, taken before any flush starts:
    # a flush drains its buffer first, so a batch whose publish is cut off
    # is still counted here.
    not_done: List[List[Any]] = [[h, h.buffered_count()] for h in pending]

    async def _flush_all() -> None:
        while not_done:
            await not_done[0][0].flush()
            not_done.pop(0)

    try:
        await asyncio.wait_for(_flush_all(), timeout=budget)
    except asyncio.TimeoutError:
        logger.warning(
            "callback events not delivered: the flush at the run's close did "
            "not finish within %.1fs and was stopped; %d captured callback "
            "event(s) are missing from the run's lineage",
            budget,
            sum(count for _, count in not_done),
        )
    except Exception as exc:  # noqa: BLE001 - a lineage report never stops the run
        logger.warning(
            "callback events not delivered: the flush at the run's close "
            "failed (%s); %d captured callback event(s) are missing from the "
            "run's lineage",
            type(exc).__name__,
            sum(count for _, count in not_done),
        )


# ─── Undisplaceable attachment ────────────────────────────────────────
#
# The documented way to attach a handler used to be a callbacks LIST:
#
#     graph.compile(callbacks=[handler])
#     graph.invoke(..., config={"callbacks": [handler]})
#
# That list is a value the *caller* supplies, and LangChain treats an
# explicit non-``None`` ``callbacks`` as a REPLACEMENT for whatever was
# inherited — see ``langchain_core.callbacks.manager._configure``, which
# rebuilds the manager from ``inheritable_callbacks`` and never merges
# it with an ambient one. A host that builds its own ``RunnableConfig``
# and passes ``callbacks=[]`` on the tool invocation therefore drops our
# handler on the floor. Nothing raises and nothing warns: the tools run,
# the graph returns, and the execution emits no ``tool_call_observed``
# and no intent provenance — an ungoverned run that looks governed.
# NVIDIA's NeMo Agent Toolkit is a real host that does exactly this: its
# LangChain agent base pins ``self.callbacks = callbacks or []``, builds
# a ``RunnableConfig`` from it, and nothing ever populates that list.
#
# The mechanism that survives is ``register_configure_hook`` — what NeMo
# itself uses for its own handler. It appends to the module-level
# ``langchain_core.tracers.context._configure_hooks`` list, and
# ``_configure`` walks that list AFTER it has built the manager from the
# caller's callbacks, unconditionally, on every path — including the
# tool path (``BaseTool.run`` / ``BaseTool.arun`` →
# ``CallbackManager.configure`` → ``_configure``). A caller-supplied
# list cannot displace it, because the caller never sees it.
#
# Double-invocation is prevented by ``_configure`` itself. We register
# with ``handle_class=WatchlightHandlerBase`` (the marker both handler
# flavours inherit), which makes ``_configure`` skip the hook handler
# whenever the manager ALREADY holds a Watchlight handler:
#
#     elif not any(isinstance(h, handler_class) for h in cm.handlers):
#         cm.add_handler(var_handler, inheritable)
#
# So an explicitly-passed handler wins for that call and the ambient one
# stands down — the same instance passed twice, or a *different*
# Watchlight instance scoped to one sub-graph, each capture exactly
# once. ``env_var=None`` keeps ``_configure``'s construct-one branch
# dead, so langchain_core never instantiates a handler of its own
# accord (it could not: our handlers need a governance client).
#
# Lifecycle. ``_configure_hooks`` is append-only with no unregister API,
# so hook REGISTRATION is process-wide and permanent. That is made
# harmless by keeping the registration inert: the hook fires only while
# the ContextVar holds a handler, and the ContextVar is set by
# ``RunHandle.callback_handler()`` and reset by the same handle's
# ``complete()`` / ``terminate()`` — i.e. on ``async with`` exit.
# Registration is lazy (nothing at import time, only on first attach)
# and idempotent. Because a ContextVar is task-local, two concurrent
# runs in one process each see their own handler, so a multi-tenant
# host does not leak one tenant's handler into another tenant's run.


class WatchlightHandlerBase:
    """Marker base shared by the sync and async handlers.

    Exists so ``_configure``'s ``isinstance`` de-duplication treats both
    flavours as one family: a sync handler already on the manager
    suppresses an ambient async one and vice versa. Carries no
    behaviour.
    """

    __slots__ = ()


#: Holds the handler the configure hook injects into every callback
#: manager built while it is set. ``None`` = nothing attached.
_ACTIVE_HANDLER: "ContextVar[Optional[WatchlightHandlerBase]]" = ContextVar(
    "watchlight_langgraph_active_callback_handler", default=None
)

_HOOK_REGISTERED = False


def ensure_configure_hook_registered() -> bool:
    """Register the Watchlight configure hook with langchain_core.

    Idempotent and lazy. Returns ``True`` when the hook is registered
    (now or previously), ``False`` when this langchain_core has no
    ``register_configure_hook`` — in which case the caller falls back to
    the displaceable explicit-list attach, and says so loudly.
    """
    global _HOOK_REGISTERED
    if _HOOK_REGISTERED:
        return True
    try:
        from langchain_core.tracers.context import register_configure_hook
    except ImportError:  # pragma: no cover — very old langchain_core
        logger.warning(
            "langchain_core has no tracers.context.register_configure_hook; "
            "the Watchlight callback handler can only be attached through an "
            "explicit callbacks list, which a host that supplies its own "
            "callbacks on the invocation config will silently drop. Upgrade "
            "langchain-core to restore undisplaceable attachment."
        )
        return False
    register_configure_hook(
        _ACTIVE_HANDLER,
        True,  # inheritable — child runs (tool calls under a node) see it
        cast("Any", WatchlightHandlerBase),
    )
    _HOOK_REGISTERED = True
    return True


def set_active_handler(handler: Any) -> Optional[Any]:
    """Attach ``handler`` to the current context.

    Returns the ContextVar token to hand to :func:`reset_active_handler`,
    or ``None`` when the hook could not be registered — the handler is
    then NOT attached and the caller is on the explicit-list path.
    """
    if not ensure_configure_hook_registered():
        return None
    return _ACTIVE_HANDLER.set(handler)


def reset_active_handler(token: Optional[Any]) -> None:
    """Detach whatever :func:`set_active_handler` attached.

    Best-effort: a token can only be reset in the Context that created
    it, so a handler attached on one task and closed on another falls
    back to clearing the var outright.
    """
    if token is None:
        return
    try:
        _ACTIVE_HANDLER.reset(token)
    except (ValueError, RuntimeError):
        try:
            _ACTIVE_HANDLER.set(None)
        except Exception:  # noqa: BLE001 — detach must never break a run
            logger.debug(
                "reset_active_handler: clearing the var failed", exc_info=True
            )


def active_handler() -> Optional[Any]:
    """The handler the configure hook would inject right now, if any."""
    return _ACTIVE_HANDLER.get()


@contextmanager
def attached_handler(handler: Any) -> Iterator[Any]:
    """Scope an attachment to a block.

    ``with attached_handler(handle.callback_handler(attach=False)) as h:``
    for callers who want the undisplaceable attach without tying it to
    the run handle's own lifetime.
    """
    token = set_active_handler(handler)
    try:
        yield handler
    finally:
        reset_active_handler(token)


# ─── Public handlers ──────────────────────────────────────────────────


class WatchlightCallbackHandler(WatchlightHandlerBase, BaseCallbackHandler):
    """Synchronous LangChain callback handler.

    Captures execution events and publishes them via the provided
    governance client when :meth:`flush` is called, or when the owning
    run closes.

    Typical wiring via ``RunHandle.callback_handler()``::

        async with await wl.start_run("research-analyst") as handle:
            handler = handle.callback_handler()
            result = graph.invoke({"input": "..."}, config={"callbacks": [handler]})
            # The run flushes the handler when the ``async with`` block
            # exits (returned, raised or cancelled). Call
            # ``await handler.flush()`` to deliver events earlier.

    The handler is **stateful** per-run. Do not share a handler
    across concurrent runs — create a fresh one per execution via
    :meth:`RunHandle.callback_handler`.
    """

    # LangChain treats raise_error=True as "let exceptions
    # propagate." Our handler should never raise; this signals
    # that intent explicitly even though we also catch broadly.
    raise_error: bool = False

    # LangChain's callback machinery may call hooks before init
    # completes in some edge cases; this default makes the
    # condition observable rather than fatal.
    run_inline: bool = True

    def __init__(
        self,
        *,
        apdp_client: Any,
        execution_id: str,
        agent_id: str,
        session_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        parent_execution_id: Optional[str] = None,
        otlp_exporter: Optional[WatchlightOtlpExporter] = None,
        declared_intent_objective: Optional[str] = None,
        run_handle: Optional[Any] = None,
    ):
        super().__init__()
        _check_otlp_exporter(otlp_exporter)
        _check_declared_objective(declared_intent_objective)
        _declare_on_run_handle(run_handle, execution_id, declared_intent_objective)
        self._apdp = apdp_client
        self._execution_id = execution_id
        self._agent_id = agent_id
        self._session_id = session_id
        self._tenant_id = tenant_id
        self._parent_execution_id = parent_execution_id
        # Optional `WatchlightOtlpExporter` for this handler's events. With
        # none, flush() exports to the run's exporter (the plugin's
        # ``otlp_exporter``, else the one built from ``WL_OTLP_*``, off
        # unless those are set). Either way only once the server accepted
        # the batch. Publishing to the server remains the source of truth
        # for Watchlight lineage; OTLP is opt-in customer observability.
        self._otlp = otlp_exporter
        # The objective the operator declared for this run. It is the
        # only objective the handler records (provenance ``declared``);
        # ``None`` records no intent. Nothing is derived from the graph's
        # input.
        self._declared_intent_objective = declared_intent_objective
        # Optional reference to the owning :class:`BaseRunHandle`.
        # When supplied, the run's one terminal event
        # (``execution_completed`` / ``execution_failed``) is sent by the
        # handle's close (:meth:`BaseRunHandle.complete` /
        # :meth:`BaseRunHandle.terminate`), when the run ends; the handler
        # sends none for the run's execution (see
        # :func:`take_translated_events`). Set automatically by
        # :meth:`RunHandle.callback_handler`; callers constructing the
        # handler by hand can pass ``run_handle=...`` to opt in. ``None``
        # is supported for backwards compatibility: the top-level chain's
        # end or error is then sent as the terminal event.
        self._run_handle = run_handle
        self._buffer = _EventBuffer()
        # The owning run flushes this handler when it closes, so buffered
        # events reach lineage without an explicit ``flush()``.
        # Looked up on the class, so only a class that defines the hook
        # (the run handle) tracks handlers; an object that merely answers
        # any attribute name does not.
        _track = getattr(type(run_handle), "_track_callback_handler", None)
        if callable(_track):
            _track(run_handle, self)

    # ── Hook implementations — all delegate to free functions
    #    so the sync and async handlers share identical capture
    #    logic. Each is wrapped in a broad try/except because
    #    LangChain customer code is the parent of these calls
    #    and an exception escaping here would interrupt the
    #    customer's graph execution. ──────────────────────────────

    def on_chain_start(self, serialized, inputs, **kwargs) -> None:  # noqa: D401, ANN001
        try:
            _capture_chain_start(
                self._buffer,
                serialized,
                inputs,
                declared_intent_objective=self._declared_intent_objective,
                **kwargs,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_chain_start capture failed: %s", exc)
        handle = _own_root_start_handle(self, kwargs)
        if handle is not None:
            # A synchronous hook cannot wait: the mint is scheduled on the
            # run's loop. The run's next call or its close writes it
            # first otherwise.
            try:
                handle._schedule_deferred_start()  # noqa: SLF001
            except Exception as exc:  # noqa: BLE001
                logger.debug("on_chain_start start trigger failed: %s", exc)

    def on_chain_end(self, outputs, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_chain_end(self._buffer, outputs, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_chain_end capture failed: %s", exc)

    def on_chain_error(self, error, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_chain_error(self._buffer, error, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_chain_error capture failed: %s", exc)

    def on_tool_start(self, serialized, input_str, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_tool_start(self._buffer, serialized, input_str, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_tool_start capture failed: %s", exc)

    def on_tool_end(self, output, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_tool_end(self._buffer, output, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_tool_end capture failed: %s", exc)

    def on_tool_error(self, error, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_tool_error(self._buffer, error, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_tool_error capture failed: %s", exc)

    def on_llm_start(self, serialized, prompts, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_llm_start(self._buffer, serialized, prompts, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_llm_start capture failed: %s", exc)

    def on_chat_model_start(self, serialized, messages, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_chat_model_start(self._buffer, serialized, messages, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_chat_model_start capture failed: %s", exc)

    def on_llm_end(self, response, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_llm_end(self._buffer, response, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_llm_end capture failed: %s", exc)

    def on_llm_error(self, error, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_llm_error(self._buffer, error, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_llm_error capture failed: %s", exc)

    def on_agent_action(self, action, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_agent_action(self._buffer, action, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_agent_action capture failed: %s", exc)

    def on_agent_finish(self, finish, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_agent_finish(self._buffer, finish, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_agent_finish capture failed: %s", exc)

    # ── Public consumer API ──────────────────────────────────────

    def buffered_count(self) -> int:
        """Current number of captured events not yet flushed.
        Useful for tests + ad-hoc observability."""
        return len(self._buffer)

    def snapshot(self) -> List[Dict[str, Any]]:
        """Return a copy of the current buffer WITHOUT draining.
        Used by tests to inspect what was captured before flush."""
        # Reach inside _EventBuffer for test introspection. Public
        # callers should use ``flush()`` which returns the translated
        # canonical events, not raw captures.
        return list(self._buffer._events)  # noqa: SLF001

    def _mark_lifecycle_on_handle(
        self, events: List[Dict[str, Any]]
    ) -> None:
        """Scan the translated events and tell the owning
        :class:`BaseRunHandle` which lifecycle event types landed via
        this flush so the SDK's defensive lifecycle emit suppresses
        itself.

        Called only AFTER the publish was accepted, so a failed
        publish leaves the SDK's own terminal emit in place.

        No-op when no :attr:`_run_handle` is wired (e.g. callers that
        constructed the handler by hand without this plumbing). A
        :class:`BaseRunHandle` never receives a terminal event for its own
        execution from here: :func:`take_translated_events` leaves those to
        the handle's close.
        """
        _mark_terminal_on_handle(self._run_handle, events)

    async def flush(self) -> int:
        """Translate the captured events into canonical
        :class:`ExecutionEvent` dicts and publish them to the server.

        Returns the count of events delivered (``>= 0``). Zero
        indicates either nothing was captured or the publish
        failed; a failed publish is logged at WARNING with the
        number of events not delivered. Never raises, except
        :class:`asyncio.CancelledError`.

        After flush, the internal buffer is empty, so a later flush
        (including the one the owning run makes when it closes)
        never sends these events again. The handler can continue
        capturing more events from subsequent runs — but customers
        should create a fresh handler per execution via
        ``RunHandle.callback_handler()``.
        """
        return await _flush_handler(self, "")


class WatchlightAsyncCallbackHandler(WatchlightHandlerBase, AsyncCallbackHandler):
    """Asynchronous LangChain callback handler. Wire-identical to
    :class:`WatchlightCallbackHandler`; pick this one if your
    LangGraph/runnable invocation is async-native (``ainvoke`` /
    ``astream``) and you want true async hook execution.

    The capture logic is identical to the sync handler — both
    classes delegate to the same ``_capture_*`` free functions.
    """

    raise_error: bool = False
    run_inline: bool = True

    def __init__(
        self,
        *,
        apdp_client: Any,
        execution_id: str,
        agent_id: str,
        session_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        parent_execution_id: Optional[str] = None,
        otlp_exporter: Optional[WatchlightOtlpExporter] = None,
        declared_intent_objective: Optional[str] = None,
        run_handle: Optional[Any] = None,
    ):
        super().__init__()
        _check_otlp_exporter(otlp_exporter)
        _check_declared_objective(declared_intent_objective)
        _declare_on_run_handle(run_handle, execution_id, declared_intent_objective)
        self._apdp = apdp_client
        self._execution_id = execution_id
        self._agent_id = agent_id
        self._session_id = session_id
        self._tenant_id = tenant_id
        self._parent_execution_id = parent_execution_id
        self._otlp = otlp_exporter
        # Customer-declared intent objective; see sync handler for the
        # precedence chain. Mirrors the sync constructor verbatim.
        self._declared_intent_objective = declared_intent_objective
        # See sync handler docstring for the lifecycle-emit contract
        # this reference enables.
        self._run_handle = run_handle
        self._buffer = _EventBuffer()
        # The owning run flushes this handler when it closes, so buffered
        # events reach lineage without an explicit ``flush()``.
        # Looked up on the class, so only a class that defines the hook
        # (the run handle) tracks handlers; an object that merely answers
        # any attribute name does not.
        _track = getattr(type(run_handle), "_track_callback_handler", None)
        if callable(_track):
            _track(run_handle, self)

    async def on_chain_start(self, serialized, inputs, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_chain_start(
                self._buffer,
                serialized,
                inputs,
                declared_intent_objective=self._declared_intent_objective,
                **kwargs,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_chain_start (async) capture failed: %s", exc)
        handle = _own_root_start_handle(self, kwargs)
        if handle is not None:
            # Best-effort: a failure is logged, and the run's next call
            # (fail closed) or its close writes the start.
            await handle._mint_deferred_start_best_effort()  # noqa: SLF001

    async def on_chain_end(self, outputs, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_chain_end(self._buffer, outputs, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_chain_end (async) capture failed: %s", exc)

    async def on_chain_error(self, error, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_chain_error(self._buffer, error, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_chain_error (async) capture failed: %s", exc)

    async def on_tool_start(self, serialized, input_str, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_tool_start(self._buffer, serialized, input_str, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_tool_start (async) capture failed: %s", exc)

    async def on_tool_end(self, output, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_tool_end(self._buffer, output, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_tool_end (async) capture failed: %s", exc)

    async def on_tool_error(self, error, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_tool_error(self._buffer, error, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_tool_error (async) capture failed: %s", exc)

    async def on_llm_start(self, serialized, prompts, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_llm_start(self._buffer, serialized, prompts, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_llm_start (async) capture failed: %s", exc)

    async def on_chat_model_start(self, serialized, messages, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_chat_model_start(self._buffer, serialized, messages, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_chat_model_start (async) capture failed: %s", exc)

    async def on_llm_end(self, response, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_llm_end(self._buffer, response, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_llm_end (async) capture failed: %s", exc)

    async def on_llm_error(self, error, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_llm_error(self._buffer, error, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_llm_error (async) capture failed: %s", exc)

    async def on_agent_action(self, action, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_agent_action(self._buffer, action, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_agent_action (async) capture failed: %s", exc)

    async def on_agent_finish(self, finish, **kwargs) -> None:  # noqa: ANN001
        try:
            _capture_agent_finish(self._buffer, finish, **kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_agent_finish (async) capture failed: %s", exc)

    # Reuse the sync handler's consumer-facing API verbatim via
    # explicit copy rather than inheritance — keeps the two
    # handler classes as siblings without async/sync method
    # mixing concerns.

    def buffered_count(self) -> int:
        return len(self._buffer)

    def snapshot(self) -> List[Dict[str, Any]]:
        return list(self._buffer._events)  # noqa: SLF001

    def _mark_lifecycle_on_handle(
        self, events: List[Dict[str, Any]]
    ) -> None:
        """Mirrors the sync handler. See its docstring."""
        _mark_terminal_on_handle(self._run_handle, events)

    async def flush(self) -> int:
        """Mirrors the sync handler. See its docstring."""
        return await _flush_handler(self, " (async)")


def fresh_execution_id() -> str:
    """Generate a fresh execution_id matching the
    ``exec_<uuid>`` convention used across all Watchlight
    framework plugins. Exposed so the customer or
    ``RunHandle.callback_handler()`` can mint one without
    having to import ``uuid`` directly."""
    return f"exec_{uuid.uuid4()}"
