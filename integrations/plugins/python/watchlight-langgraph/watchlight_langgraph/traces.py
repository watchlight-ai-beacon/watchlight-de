"""Translate LangGraph / LangChain callback events into canonical
Watchlight :class:`ExecutionEvent` dicts.

# Overview

LangGraph builds on LangChain's `BaseCallbackHandler` interface.
The handler fires hooks at well-defined points in the execution
lifecycle. Unlike Bedrock's post-hoc ``agentTrace``, LangGraph
callbacks fire **synchronously and in-process**, giving us
coverage at all three agentic stages:

==========================  ==========================  =================================
LangChain callback hook     Agentic stage               Canonical Watchlight event
==========================  ==========================  =================================
``on_chain_start``          Plan (top-level only)       ``ExecutionStarted``
``on_agent_action``         Plan                        ``PlanObserved`` (incremental plan kind, one tool per event)
``on_chat_model_start``     Act                         ``ApiRequestObserved`` (LLM call)
``on_llm_start``            Act                         ``ApiRequestObserved`` (LLM call)
``on_tool_start``           Act                         ``ToolCallObserved`` (``phase: started`` and the decision, for a call the plugin let run)
``on_tool_end``             Observe                     ``ToolCallObserved`` (``phase: completed``, the same decision and the body's ``duration_ms``)
``on_chain_end``            Observe (top-level only)    ``ExecutionCompleted``
``on_agent_finish``         Observe (terminal)          ``ExecutionCompleted``
``on_chain_error``          Observe (top-level only)    ``ExecutionFailed``
``on_tool_error``           Observe                     none (the call's ``completed`` record, ``completion: raised``)
``on_llm_error``            Observe                     ``ApiRequestObserved`` (``phase: completed``, ``completion: raised``, the class only)
==========================  ==========================  =================================

# One terminal event per run

A nested error (a tool, a model call or an inner chain) is never a
terminal event: the run may recover from it, so it does not end the run.
A tool or model error is recorded by the call's own ``completed`` record
with ``completion: raised`` (a model call's record also names the
exception's class, never its text); a cancelled call keeps only its
start record. An inner chain error records nothing: the handler records
no start for an inner chain or graph step, so there is no record to
close. Only the top-level chain's end or error is translated to
``ExecutionCompleted`` / ``ExecutionFailed``.

For a handler owned by a run handle (every handler
:meth:`RunHandle.callback_handler` makes), even those are not sent: the
run handle's close sends the run's one terminal event, when the run ends
(``execution_completed`` when the ``async with`` body returns,
``execution_failed`` when it raises or the run is terminated). See
:func:`watchlight_langgraph.callbacks.take_translated_events`. A graph
may be invoked several times in one run, and an error that escapes one
invocation may be caught by the application, so neither the graph's end
nor its error is the run's end.

Hooks deliberately NOT emitted (with reasoning):

- ``on_text`` — free-form text bursts; too noisy and rarely actionable for governance
- ``on_llm_new_token`` — streaming tokens; would emit thousands of events per LLM call
- ``on_retry`` — captured as metadata on the next event, not as a discrete event (Bedrock parity)
- ``on_chain_start`` / ``on_chain_end`` for **nested** chains — only the top-level (no ``parent_run_id``) emits ``ExecutionStarted`` / ``ExecutionCompleted``; nested chains land as metadata on whatever tool/LLM events fall under them

# Determinism

Given the same sequence of callback events, the translator produces
the same ordered list of canonical events (modulo fresh
``event_id`` UUIDs). Required for SOC 2 CC7.x replayability and
EU AI Act Annex IV traceability.

# Failure modes

Malformed callback inputs (missing fields, unexpected shapes from
a future LangChain SDK revision) are logged at ``debug`` and
skipped. The translator never raises. Partial coverage beats no
coverage when upstream ships a shape change — the same posture the
other Watchlight framework translators take.

# Tool calls: two records, one phase contract

A tool call the plugin let run is recorded twice: a ``started`` record
when the tool starts and a ``completed`` record when it returns or
raises, both with the decision the call ran under, the second with the
tool body's ``duration_ms`` and ``metadata.completion`` (``returned`` or
``raised``). A cancelled call has only its ``started`` record. ``metadata.phase`` is set on every call
the plugin lets run (a cancelled call keeps only its ``started``); a call
recorded once because it was refused is unphased. A call with no
decision (one the plugin did not decide) carries none: a missing decision
is never recorded as Allow. A tool the ``ToolNode`` gate denies never
starts and is recorded once, by the gate, unphased, as ``Deny``.

# Bounded per-event size

No event carries a tool argument value, prompt text or model output
text. The plan event has no rationale; tool input summaries and the
prompt summary are value-free (argument names and types, or counts), and an error is
described by its class only. Summaries are capped at the same limits
every Watchlight translator uses: 120 chars for input summaries, 512
chars for error descriptions.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from watchlight_core import (
    IntentProvenance,
    PlanKind,
    PlanValidationError,
    build_plan_payload,
    get_logger,
    redacted_error_summary,
    redacted_input_summary,
    truncate_intent_objective,
)

logger = get_logger(__name__)


# ─── Canonical event schema constants ─────────────────────────────────
#
# These strings are the wire format the server and every consumer of
# the events expect. The discriminator is
# lowercase snake_case to match the canonical event schema.

_EVENT_TYPE_STARTED = "execution_started"
_EVENT_TYPE_COMPLETED = "execution_completed"
_EVENT_TYPE_FAILED = "execution_failed"
_EVENT_TYPE_TOOL_CALL = "tool_call_observed"
_EVENT_TYPE_API_REQUEST = "api_request_observed"
# Canonical plan event, kept distinct from ToolCallObserved so
# plan-stage signals are never conflated with act-stage execution.
# The server compares the plan with the tools the run then calls.
_EVENT_TYPE_PLAN = "plan_observed"

# Resource ref prefixes — `langgraph://` for in-process tools so
# they can be distinguished from Bedrock's `bedrock://tool/...`
# or proxy-observed `mcp://...` references downstream.

_RESOURCE_PREFIX_TOOL = "langgraph://tool/"
_RESOURCE_PREFIX_LLM = "langgraph://llm/"

#: A model call is observed at the callback hook, where no HTTP request is
#: visible: the model may be any provider's, or a local one that makes no
#: request at all. The event schema requires ``method`` and ``path`` as
#: strings, so both are sent empty: a method or path this module never saw
#: is not recorded.
_NO_HTTP_REQUEST: Dict[str, str] = {"method": "", "path": ""}

# Bounded sizes — matched across the Watchlight translators for
# cross-plugin shape consistency. Tests pin these.
_MAX_INPUT_SUMMARY_LEN = 120
_MAX_ERROR_MESSAGE_LEN = 512

# Source attribution for event provenance binding (helps detect
# plugin-side event fabrication). Every event emitted by this
# translator carries this string under metadata.source.
_PROVENANCE_TAG = "langgraph.callback"


# ─── Public API ────────────────────────────────────────────────────────


def translate_langgraph_event(
    *,
    event: Dict[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    parent_execution_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Translate a single LangGraph / LangChain callback event into
    one canonical :class:`ExecutionEvent` dict (or ``None`` if the
    event type isn't mapped).

    Args:
        event: A callback-event dict. Schema (produced by
            :class:`WatchlightCallbackHandler`):
            ``{"hook": "on_tool_start", ...hook-specific fields...}``.
            Only the handler sets ``_value_free_input_summary``; a
            plain ``input_summary`` from any other caller is treated
            as a raw value and reduced to argument names and types.
        execution_id: Watchlight execution id to attribute the
            event to.
        agent_id: Watchlight agent UUID.
        session_id: Optional Watchlight session id for correlation.
        tenant_id: Optional tenant id for multi-tenant routing.
        parent_execution_id: Optional parent execution id (for
            nested runs).

    The phase and decision of a tool record are read only from the
    handler's own ``_phase`` (``started`` or ``completed``) and
    ``_decision`` (``Allow`` or ``Deny``) keys; any other value is left
    out.

    Returns:
        A canonical ``ExecutionEvent`` dict, or ``None`` if the
        hook type is intentionally unmapped (e.g. ``on_text``,
        ``on_llm_new_token``) or the event was malformed.

    Never raises. Malformed events are logged at debug and return
    ``None``.
    """
    try:
        return _translate_one(
            event=event,
            execution_id=execution_id,
            agent_id=agent_id,
            session_id=session_id,
            tenant_id=tenant_id,
            parent_execution_id=parent_execution_id,
        )
    except Exception as exc:  # noqa: BLE001 — defensive on upstream-shape drift
        logger.debug(
            "langgraph translator skipped event %s due to %s: %s",
            event.get("hook"),
            type(exc).__name__,
            exc,
        )
        return None


def translate_langgraph_events(
    *,
    events: List[Dict[str, Any]],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    parent_execution_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Batch-translate a list of callback events into a list of
    canonical ``ExecutionEvent`` dicts.

    Order is preserved. Events that don't map (unhandled hook
    types, malformed inputs) are silently dropped — they do NOT
    cause subsequent events to be dropped. Same posture as the
    Bedrock translator: partial coverage beats no coverage.
    """
    out: List[Dict[str, Any]] = []
    for ev in events:
        translated = translate_langgraph_event(
            event=ev,
            execution_id=execution_id,
            agent_id=agent_id,
            session_id=session_id,
            tenant_id=tenant_id,
            parent_execution_id=parent_execution_id,
        )
        if translated is not None:
            out.append(translated)
    return out


# ─── Per-hook translators ─────────────────────────────────────────────


def _translate_one(
    *,
    event: Dict[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Internal: dispatch a single event by its hook field. Wrapped
    by :func:`translate_langgraph_event` for exception safety."""
    hook = event.get("hook")
    if not isinstance(hook, str):
        return None

    # The unmapped hooks return None silently. Centralized here so
    # the table in the module docstring is the single source of
    # truth.
    _UNMAPPED_HOOKS = {"on_text", "on_llm_new_token", "on_retry"}
    if hook in _UNMAPPED_HOOKS:
        return None

    if hook == "on_chain_start":
        return _on_chain_start(
            event, execution_id, agent_id, session_id, tenant_id, parent_execution_id
        )
    if hook == "on_chain_end":
        return _on_chain_end(
            event, execution_id, agent_id, session_id, tenant_id, parent_execution_id
        )
    if hook == "on_chain_error":
        return _on_chain_error(
            event, execution_id, agent_id, session_id, tenant_id, parent_execution_id
        )
    if hook == "on_tool_start":
        return _on_tool_start(
            event, execution_id, agent_id, session_id, tenant_id, parent_execution_id
        )
    if hook == "on_tool_end":
        return _on_tool_end(
            event, execution_id, agent_id, session_id, tenant_id, parent_execution_id
        )
    if hook == "on_tool_error":
        # A nested error never ends the run (see "One terminal event per
        # run"). A tool error is recorded by the call's ``completed``
        # record (``completion: raised``); a cancel keeps only its
        # ``started`` record.
        return None
    if hook == "on_llm_error":
        return _on_llm_error(
            event, execution_id, agent_id, session_id, tenant_id, parent_execution_id
        )
    if hook == "on_agent_action":
        return _on_agent_action(
            event, execution_id, agent_id, session_id, tenant_id, parent_execution_id
        )
    if hook == "on_agent_finish":
        return _on_agent_finish(
            event, execution_id, agent_id, session_id, tenant_id, parent_execution_id
        )
    if hook in ("on_llm_start", "on_chat_model_start"):
        return _on_llm_start(
            event, execution_id, agent_id, session_id, tenant_id, parent_execution_id
        )

    # Hook is a string but we don't recognize it. Could be a new
    # callback type from a future LangChain version. Logged for
    # observability but no event emitted.
    logger.debug("langgraph translator: unrecognized hook %s", hook)
    return None


def _on_chain_start(
    event: Dict[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Emit ExecutionStarted only for the top-level chain (no
    ``parent_run_id``). Nested chains are noise at the canonical-
    event level — operators care about agent executions, not
    every internal Runnable composition."""
    if event.get("parent_run_id") is not None:
        return None
    chain_name = str(event.get("name") or event.get("serialized", {}).get("name") or "chain")

    # PrincipalRef shape expected by the canonical event schema —
    # the server rejects the request with 422 if these field
    # names don't line up.
    payload: Dict[str, Any] = {
        "principal": {"principal_type": "agent", "id": agent_id},
        # This translator only fires for the TOP-LEVEL graph run (the root
        # execution), which is depth 0 by definition. Sub-agent
        # ``execution_started`` events are emitted by the spawn path with the
        # auto-calculated child depth (see ``_emit_child_started`` in
        # plugin.py), never here — so a root is 0, and no sub-agent depth is
        # ever a literal.
        "depth": 0,
    }

    # Only an objective the operator declared is recorded, with
    # provenance ``declared``. Nothing is derived from the graph's input:
    # with no declared objective both fields stay off the payload (no
    # placeholder), which the backend reads as "no intent declared".
    # Bounded to the server's cap, at a UTF-8 character boundary; an
    # objective that is empty once normalised records no intent.
    declared = truncate_intent_objective(event.get("_intent_declared"))
    if declared:
        payload["intent_objective"] = declared
        payload["intent_provenance"] = IntentProvenance.DECLARED.value

    return _build_event(
        event_type=_EVENT_TYPE_STARTED,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        payload=payload,
        metadata={
            "source": _PROVENANCE_TAG,
            "chain_name": chain_name,
        },
    )


def _on_chain_end(
    event: Dict[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Top-level chain complete → ExecutionCompleted."""
    if event.get("parent_run_id") is not None:
        return None
    duration_ms = int(event.get("duration_ms") or 0)
    actions_taken = int(event.get("actions_taken") or 0)
    return _build_event(
        event_type=_EVENT_TYPE_COMPLETED,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        payload={
            "duration_ms": duration_ms,
            "actions_taken": actions_taken,
        },
        metadata={
            "source": _PROVENANCE_TAG,
        },
    )


def _on_tool_start(
    event: Dict[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Tool invocation began → ToolCallObserved. The input summary is
    value-free (argument names and value types, at most 120 chars): a
    truncated argument value can still hold a credential."""
    tool_name = str(event.get("name") or event.get("serialized", {}).get("name") or "unknown")
    # Only the callback handler's own summary is trusted as value-free.
    # Anything else, including a caller-supplied ``input_summary``, is
    # treated as a raw value and reduced to names and types.
    trusted = event.get("_value_free_input_summary")
    if trusted is not None:
        input_summary = _truncate_summary(str(trusted))
    elif event.get("input_summary") is not None:
        input_summary = redacted_input_summary(event.get("input_summary"))
    else:
        raw = event.get("inputs")
        if not isinstance(raw, dict):
            raw = event.get("input_str") or event.get("input")
        input_summary = redacted_input_summary(raw)
    # Sorted, comma-joined argument KEYS (never values) — computed at
    # capture time from the structured `inputs` kwarg (see callbacks.py).
    # This is the behavioural feature Watchlight's drift detector's
    # arg-shape scorer consumes; None on older langchain-core that
    # doesn't pass `inputs`.
    arg_key_summary = event.get("arg_key_summary")

    payload: Dict[str, Any] = {
        # ResourceRef + ActionRef shapes required by the canonical
        # event schema. Earlier code flattened these under
        # `resource`/`action` keys; the event schema expects the
        # typed `resource_type` + `identifier` (and `action` for ActionRef).
        "tool": {
            "resource_type": "tool",
            "identifier": tool_name,
            "endpoint": f"{_RESOURCE_PREFIX_TOOL}{tool_name}",
        },
        "action": {"action": "invoke"},
    }
    if input_summary:
        payload["input_summary"] = input_summary
    if arg_key_summary:
        payload["arg_key_summary"] = arg_key_summary
    decision = _tool_decision(event)
    if decision is not None:
        payload["decision"] = decision

    return _build_event(
        event_type=_EVENT_TYPE_TOOL_CALL,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        payload=payload,
        metadata={
            "source": _PROVENANCE_TAG,
            "tool_name": tool_name,
            "phase": _tool_phase(event, "started"),
        },
    )


def _on_tool_end(
    event: Dict[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Tool returned or raised → the call's end record, with the tool
    body's ``duration_ms``. When the call has both records it is the
    ``completed`` half and carries the start's decision; an end with no
    recorded start is a single, unphased record with no decision."""
    tool_name = str(event.get("name") or "unknown")
    duration_ms = event.get("duration_ms")

    payload: Dict[str, Any] = {
        # ResourceRef + ActionRef shapes required by the canonical
        # event schema. Earlier code flattened these under
        # `resource`/`action` keys; the event schema expects the
        # typed `resource_type` + `identifier` (and `action` for ActionRef).
        "tool": {
            "resource_type": "tool",
            "identifier": tool_name,
            "endpoint": f"{_RESOURCE_PREFIX_TOOL}{tool_name}",
        },
        "action": {"action": "invoke"},
    }
    if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool) and duration_ms >= 0:
        payload["duration_ms"] = int(duration_ms)
    phase = _tool_phase(event, "completed")
    decision = _tool_decision(event) if phase is not None else None
    if decision is not None:
        payload["decision"] = decision
    completion = event.get("_completion") if phase is not None else None
    if completion not in ("returned", "raised"):
        completion = None

    return _build_event(
        event_type=_EVENT_TYPE_TOOL_CALL,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        payload=payload,
        metadata={
            "source": _PROVENANCE_TAG,
            "tool_name": tool_name,
            "phase": phase,
            # How the call ended, never the exception's text.
            "completion": completion,
        },
    )


def _on_agent_action(
    event: Dict[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Agent decided on an action — plan-stage signal.

    Emits a canonical `PlanObserved` event, kept distinct from
    `ToolCallObserved` so plan-stage signals are never conflated with
    act-stage execution.

    LangGraph ReAct agents decide one tool at a time, so `plan_kind`
    is `"incremental"` and `intended_tools` carries a single tool
    name. The plan set of an execution is the union of these
    events.

    Returns ``None`` and logs at debug if the tool name fails
    validation, so an adversarial tool description cannot form a
    malformed plan event.
    """
    tool_name = str(event.get("tool") or "unknown")

    # No rationale: a plugin's plan event never carries one. The tool
    # call's own event already records the argument names and types,
    # and model or user text never goes into lineage.
    try:
        payload = build_plan_payload(
            intended_tools=[tool_name],
            plan_kind=PlanKind.INCREMENTAL,
        )
    except PlanValidationError as exc:
        logger.debug("plan_observed dropped: %s", exc)
        return None

    return _build_event(
        event_type=_EVENT_TYPE_PLAN,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        payload=payload,
        metadata={
            "source": _PROVENANCE_TAG,
            "tool_name": tool_name,
        },
    )


def _on_agent_finish(
    event: Dict[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Agent reached a terminal state → ExecutionCompleted. Distinct
    from on_chain_end so we capture "agent decided to stop" vs "outer
    graph finished". The agent's return values are model output text,
    so no outcome summary is built from them."""
    duration_ms = int(event.get("duration_ms") or 0)

    payload: Dict[str, Any] = {
        "duration_ms": duration_ms,
        "actions_taken": int(event.get("actions_taken") or 0),
    }

    return _build_event(
        event_type=_EVENT_TYPE_COMPLETED,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        payload=payload,
        metadata={
            "source": _PROVENANCE_TAG,
            "terminal": "agent_finish",
        },
    )


def _on_llm_start(
    event: Dict[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """LLM call began → ApiRequestObserved. The model name goes into
    the resource ref; a value-free prompt summary (how many prompts or
    messages the call carries, never their text) into metadata."""
    model_name = _model_name(event)
    prompt_summary = _value_free_prompt_summary(event)

    # ResourceRef shape from the canonical event schema — `resource_type`
    # + `identifier`, not flattened. ApiRequestObservedPayload's
    # ``resource`` field carries this same ResourceRef shape.
    payload: Dict[str, Any] = {
        "resource": {
            "resource_type": "llm_api",
            "identifier": model_name,
            "endpoint": f"{_RESOURCE_PREFIX_LLM}{model_name}",
        },
        **_NO_HTTP_REQUEST,
    }
    return _build_event(
        event_type=_EVENT_TYPE_API_REQUEST,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        payload=payload,
        metadata={
            "source": _PROVENANCE_TAG,
            "model": model_name,
            "prompt_summary": prompt_summary,
            # ``started`` only when the call also has a ``completed``
            # record (it raised); else unphased.
            "phase": _tool_phase(event, "started"),
        },
    )


def _model_name(event: Dict[str, Any]) -> str:
    return str(
        event.get("model")
        or (event.get("invocation_params") or {}).get("model")
        or event.get("name")
        or "unknown"
    )


def _on_llm_error(
    event: Dict[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """A model call raised → the call's end record, an ``ApiRequestObserved``
    with ``completion`` ``raised`` and the exception's class only. Never a
    terminal event: the run may retry, fall back or recover. A cancelled
    call has no end record."""
    error_obj = event.get("error")
    if isinstance(error_obj, BaseException) and not isinstance(error_obj, Exception):
        # CancelledError, KeyboardInterrupt: not an error of the call.
        return None
    error_type = event.get("_error_type")
    if not isinstance(error_type, str) or not error_type:
        error_type = type(error_obj).__name__ if error_obj is not None else None
    model_name = _model_name(event)
    payload: Dict[str, Any] = {
        "resource": {
            "resource_type": "llm_api",
            "identifier": model_name,
            "endpoint": f"{_RESOURCE_PREFIX_LLM}{model_name}",
        },
        **_NO_HTTP_REQUEST,
    }
    duration_ms = event.get("duration_ms")
    if isinstance(duration_ms, int) and not isinstance(duration_ms, bool) and duration_ms >= 0:
        payload["duration_ms"] = duration_ms
    return _build_event(
        event_type=_EVENT_TYPE_API_REQUEST,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        payload=payload,
        metadata={
            "source": _PROVENANCE_TAG,
            "model": model_name,
            "phase": _tool_phase(event, "completed"),
            "completion": "raised",
            # The class name only, never the message.
            "error_type": error_type[:_MAX_INPUT_SUMMARY_LEN] if error_type else None,
        },
    )


def _on_chain_error(
    event: Dict[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Top-level chain raised → ExecutionFailed, with the exception's
    class only. An inner chain's error is not translated: it is the same
    error unwinding through the graph's steps, and the run may still
    recover from it."""
    if event.get("parent_run_id") is not None:
        return None
    error_obj = event.get("error")
    # Value-free: the exception class only, never its message (which
    # can carry argument values, response bodies or credentials).
    error_excerpt = redacted_error_summary(error_obj)[:_MAX_ERROR_MESSAGE_LEN]

    return _build_event(
        event_type=_EVENT_TYPE_FAILED,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        payload={
            "error": error_excerpt,
            # The event schema names the error CATEGORY
            # ``error_type``; ``error_code`` is not a field of the
            # schema, so it is not sent.
            "error_type": type(error_obj).__name__ if error_obj is not None else None,
        },
        metadata={
            "source": _PROVENANCE_TAG,
            "hook": event.get("hook"),
        },
    )


# ─── Helpers ───────────────────────────────────────────────────────────


def _tool_phase(event: Dict[str, Any], expected: str) -> Optional[str]:
    """``expected`` when the handler marked this record as that half of a
    two-record call, else ``None`` (unphased)."""
    return expected if event.get("_phase") == expected else None


def _tool_decision(event: Dict[str, Any]) -> Optional[str]:
    """The decision the call ran under, ``Allow`` or ``Deny`` only."""
    decision = event.get("_decision")
    return decision if decision in ("Allow", "Deny") else None


def _value_free_prompt_summary(event: Dict[str, Any]) -> Optional[str]:
    """How many prompts (``on_llm_start``) or messages
    (``on_chat_model_start``) a model call carries: ``"2 messages"``.
    Never their text, which can carry personal data or secrets. None
    when the call carries neither."""
    prompts = event.get("prompts")
    if prompts is not None:
        if isinstance(prompts, (list, tuple)):
            return f"{len(prompts)} prompt" + ("" if len(prompts) == 1 else "s")
        return f"1 prompt ({type(prompts).__name__})"
    messages = event.get("messages")
    if messages is not None:
        if isinstance(messages, (list, tuple)):
            # A batch of message lists: count the messages in all of them.
            count = sum(
                len(batch) if isinstance(batch, (list, tuple)) else 1 for batch in messages
            )
            return f"{count} messages"
        return f"1 message ({type(messages).__name__})"
    return None


def _truncate_summary(value: Any) -> Optional[str]:
    """Render an arbitrary value as a bounded string suitable for
    audit-event input/prompt summaries.

    Inputs are coerced via ``str()`` — dicts and lists render as
    Python's repr, which is fine for forensic correlation but
    not for downstream consumption. The 120-char cap is shared across
    the Watchlight translators so cross-plugin shape is consistent.
    """
    if value is None:
        return None
    rendered = str(value)
    if not rendered:
        return None
    if len(rendered) > _MAX_INPUT_SUMMARY_LEN:
        return rendered[:_MAX_INPUT_SUMMARY_LEN]
    return rendered


def _build_event(
    *,
    event_type: str,
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
    payload: Dict[str, Any],
    metadata: Dict[str, Any],
) -> Dict[str, Any]:
    """Construct one ExecutionEvent dict matching the canonical
    flat-envelope JSON shape the server expects.

    Wire contract: field names + nesting MUST match the canonical
    ``ExecutionEvent`` schema exactly. The cross-framework conformance
    suite pins this across all plugin emitters, so this builder is
    intentionally identical to the equivalent builder in the other
    Watchlight framework plugins.
    """
    envelope: Dict[str, Any] = {
        "event_id": f"evt_{uuid.uuid4()}",
        "event_type": event_type,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "execution_id": execution_id,
        "agent_id": agent_id,
    }
    if session_id is not None:
        envelope["session_id"] = session_id
    if tenant_id is not None:
        envelope["tenant_id"] = tenant_id
    if parent_execution_id is not None:
        envelope["parent_execution_id"] = parent_execution_id
    cleaned_metadata = {k: v for k, v in metadata.items() if v not in (None, "")}
    if cleaned_metadata:
        envelope["metadata"] = cleaned_metadata
    return {**envelope, "payload": payload}
