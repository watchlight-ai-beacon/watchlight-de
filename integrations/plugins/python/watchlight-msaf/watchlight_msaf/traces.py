"""Translate Microsoft Agent Framework (MAF) lifecycle events into
canonical Watchlight :class:`ExecutionEvent` dicts.

# Overview

MAF exposes a middleware + observability hook surface around three
primitives:

- **ChatAgent** — single-turn or multi-turn conversation agent
- **Workflow** — orchestration of one or more agents + tools
- **Tool** — invokable capability surfaced to the agent

Like the other framework plugins (``watchlight-langgraph``,
``watchlight-adk``, ``watchlight-bedrock``), this translator is a
pure function that takes a capture dict and returns at most one
canonical event. It enforces nothing. No middleware shim ships with
this package: the caller builds the capture dicts from MAF's hook
callbacks.

# Hook mapping

==============================  ==========================  =================================
MAF observability hook          Agentic stage               Canonical Watchlight event
==============================  ==========================  =================================
``workflow_run_start``          Plan (top-level only)       ``ExecutionStarted``
``workflow_run_complete``       Observe (terminal)          ``ExecutionCompleted``
``workflow_run_error``          Observe (failure)           ``ExecutionFailed``
``agent_step_start``            Plan                        ``ExecutionStarted`` (sub-agent; see below)
``agent_step_complete``         Observe                     ``ExecutionCompleted`` (sub-agent)
``tool_invocation_start``       Plan                        ``PlanObserved`` (incremental kind, one tool per event)
``tool_invocation_complete``    Observe                     ``ToolCallObserved`` with ``input_summary`` + ``duration_ms``
``chat_completion_request``     Act                         none (the call is recorded once, on completion)
``chat_completion_complete``    Observe                     ``ApiRequestObserved`` with ``response_status`` + ``duration_ms``
==============================  ==========================  =================================

The translator reads no parent pointer from the capture. An
``agent_step_*`` event is a sub-agent's only because of the ids the
caller passes: for each agent step, pass that step's own
``execution_id`` and the ``parent_execution_id`` of the run that
started it (and the tree's ``root_execution_id``). Called with the
root run's ids, an agent step's events duplicate the root's.

Hooks deliberately NOT emitted (with reasoning):

- ``chat_completion_request`` — one LLM call is one
  ``ApiRequestObserved``, emitted from ``chat_completion_complete``.
- ``token_stream`` — streaming-token events; would emit hundreds per
  completion.
- ``durable_checkpoint`` — DurableExecution checkpoints; deferred
  until MAF GA-locks the schema.
- ``multi_agent_handoff`` — fanned-out delegation FSM; deferred
  until there is user feedback on which fields need to be surfaced
  (the raw payload changes between MAF minor versions).

# Determinism

Given the same sequence of captures, the translator produces the
same ordered list of canonical events (modulo fresh ``event_id``
UUIDs and timestamps).

# Failure modes

The translator emits only events the server accepts, built only from
what the capture holds:

- A capture that is not a mapping, has no mapped hook, or lacks a
  value its event requires is skipped (logged at ``debug``); the
  translator does not raise for it.
- A value that is present but cannot be carried faithfully (a number
  outside its field's range, a bool where a number belongs, a tool
  name outside the tool-name pattern, a provenance the server does not
  accept on ``execution_started``) is never coerced or clamped: an
  optional field is left out, and an event whose required field it is
  is dropped.
- A caller error is raised: ``execution_id`` and ``agent_id`` must be
  non-empty strings, the optional ids ``None`` or non-empty strings
  (``TypeError`` for a wrong type, ``ValueError`` for an empty
  string), and ``captures`` must be a list or tuple (``TypeError``).

# Bounded per-event size

Free text is capped: 120 characters for input summaries, outcomes,
intent categories, action verbs and decisions; 256 bytes (UTF-8) for
the intent objective; 512 characters for error summaries; 120
characters for a model or error-type name; 1024 bytes for plan
rationale; at most 64 tool names, each matching the tool-name
pattern. Tool arguments reach an event only as a summary (argument
names and value types), so their size does not set the size of the
event.

# What leaves the process

The intent objective, up to 256 bytes of it, is the one free text an
event carries: a pre-resolved ``intent_objective`` from the capture,
or else the text of the latest user message in ``messages``. It is
sent as the run's objective on ``execution_started``. No argument
value, prompt body other than that objective, or error message is
sent.
"""

from __future__ import annotations

import math
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from watchlight_core import (
    PLAN_INTENDED_TOOLS_MAX,
    PLAN_TOOL_NAME_RE,
    IntentProvenance,
    PlanKind,
    PlanValidationError,
    build_plan_payload,
    get_logger,
    redacted_error_summary,
    redacted_input_summary,
    summarize_arg_keys,
)

from .intent import extract_intent_from_messages, truncate_intent_objective

logger = get_logger(__name__)


# ─── Canonical event schema constants ─────────────────────────────────
#
# Wire-format discriminator strings — lowercase snake_case, matching
# the canonical event schema.

_EVENT_TYPE_STARTED = "execution_started"
_EVENT_TYPE_COMPLETED = "execution_completed"
_EVENT_TYPE_FAILED = "execution_failed"
_EVENT_TYPE_TOOL_CALL = "tool_call_observed"
_EVENT_TYPE_API_REQUEST = "api_request_observed"
# MAF's per-tool pre-invocation hook becomes a canonical PlanObserved
# event — the same mapping the LangGraph, Bedrock, and ADK plugins use.
_EVENT_TYPE_PLAN = "plan_observed"

# Resource ref prefixes — namespaced by framework so downstream
# consumers can distinguish ``msaf://tool/...`` from
# ``langgraph://tool/...``, ``adk://tool/...``, or
# ``bedrock://tool/...`` without special-casing.

_RESOURCE_PREFIX_TOOL = "msaf://tool/"
_RESOURCE_PREFIX_LLM = "msaf://llm/"
_RESOURCE_PREFIX_WORKFLOW = "msaf://workflow/"

#: A model call is observed at the hook, where no HTTP request is
#: visible: the model may be any provider's, or a local one that makes
#: no request at all. The event schema requires ``method`` and ``path``
#: as strings, so both are sent empty: a method or path this module
#: never saw is not recorded.
_NO_HTTP_REQUEST: Dict[str, str] = {"method": "", "path": ""}

# Bounded sizes — matched to the LangGraph, Bedrock, and ADK plugins
# for cross-plugin shape consistency. Cross-plugin conformance tests
# pin these.
_MAX_INPUT_SUMMARY_LEN = 120
_MAX_ERROR_MESSAGE_LEN = 512
_MAX_NAME_LEN = 120

# The ranges of the server's integer fields: ``depth``,
# ``actions_taken`` and ``actions_denied`` are u32, ``duration_ms`` is
# u64 and ``response_status`` is u16. A value outside its range is
# refused by the server, so the translator never sends one.
_U16_MAX = 2**16 - 1
_U32_MAX = 2**32 - 1
_U64_MAX = 2**64 - 1

#: The provenances the server accepts for an ``execution_started``
#: objective. ``absent`` contradicts an objective and
#: ``proxy_inferred`` is the proxy's alone.
_ACCEPTED_PROVENANCES = frozenset(
    {IntentProvenance.DECLARED.value, IntentProvenance.PLUGIN_DERIVED.value}
)

#: A model name: letters, digits and ``. _ : / @ -``. Further checks in
#: :func:`_model_name` refuse URL and credential forms.
_MODEL_NAME_RE = re.compile(r"[A-Za-z0-9._:/@-]{1,120}")
#: The version suffix a model name may carry after ``@`` (Vertex AI
#: style, ``claude-3-5-sonnet@20240620``).
_MODEL_VERSION_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
#: An exception class name, optionally dotted with its module.
_ERROR_TYPE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,119}")
#: An integer captured as a string: ASCII digits only.
_DIGITS_RE = re.compile(r"[0-9]{1,20}")

# Source attribution for provenance binding. Every event carries this
# tag under metadata.source so downstream consumers can attribute
# events (and detect fabrication). Distinct from the other plugins'
# tags — the value is part of the cross-plugin contract.
_PROVENANCE_TAG = "msaf.callback"


# ─── Public API ────────────────────────────────────────────────────────


def translate_msaf_event(
    *,
    capture: Mapping[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    parent_execution_id: Optional[str] = None,
    root_execution_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Translate a single MAF capture into one canonical
    :class:`ExecutionEvent` dict (or ``None`` if the hook isn't
    mapped or the capture cannot be translated).

    Args:
        capture: A capture mapping built by the caller from a MAF hook.
            Schema: ``{"hook": "<hook_name>", ...hook-specific fields...}``.
            Anything that is not a mapping yields ``None``.
        execution_id: Watchlight execution id. For an ``agent_step_*``
            capture, the agent step's own execution id.
        agent_id: Watchlight agent UUID.
        session_id: Optional Watchlight session id.
        tenant_id: Optional tenant id for multi-tenant routing.
        parent_execution_id: Optional parent execution id. Pass it for
            every capture of an agent step (a sub-agent run).
        root_execution_id: Optional root of the execution tree.

    Returns:
        Canonical ``ExecutionEvent`` dict, or ``None`` if the hook
        is intentionally unmapped or the capture cannot be translated.

    Raises:
        TypeError: ``execution_id`` or ``agent_id`` is not a string, or
            an optional id is neither ``None`` nor a string.
        ValueError: one of those ids is an empty string.

    Never raises for the content of ``capture``; a capture that
    cannot be translated is logged at debug and yields ``None``.
    """
    _check_ids(
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        root_execution_id=root_execution_id,
    )
    return _translate_checked(
        capture=capture,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        root_execution_id=root_execution_id,
    )


def translate_msaf_events(
    *,
    captures: Sequence[Mapping[str, Any]],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    parent_execution_id: Optional[str] = None,
    root_execution_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Batch-translate a list of MAF captures. Order preserved;
    unmapped captures, captures that cannot be translated and items
    that are not mappings are dropped, and the rest are kept.

    Raises:
        TypeError: ``captures`` is not a list or tuple (``None``
            included), or an id has the wrong type (see
            :func:`translate_msaf_event`).
        ValueError: an id is an empty string.
    """
    if not isinstance(captures, (list, tuple)):
        raise TypeError(
            "captures must be a list or tuple of capture mappings, "
            f"not {type(captures).__name__}"
        )
    _check_ids(
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        root_execution_id=root_execution_id,
    )
    out: List[Dict[str, Any]] = []
    for cap in captures:
        translated = _translate_checked(
            capture=cap,
            execution_id=execution_id,
            agent_id=agent_id,
            session_id=session_id,
            tenant_id=tenant_id,
            parent_execution_id=parent_execution_id,
            root_execution_id=root_execution_id,
        )
        if translated is not None:
            out.append(translated)
    return out


def _check_ids(
    *,
    execution_id: Any,
    agent_id: Any,
    session_id: Any,
    tenant_id: Any,
    parent_execution_id: Any,
    root_execution_id: Any,
) -> None:
    """Raise for an id the caller passed that no event can carry."""
    for name, value, required in (
        ("execution_id", execution_id, True),
        ("agent_id", agent_id, True),
        ("session_id", session_id, False),
        ("tenant_id", tenant_id, False),
        ("parent_execution_id", parent_execution_id, False),
        ("root_execution_id", root_execution_id, False),
    ):
        if value is None and not required:
            continue
        if not isinstance(value, str):
            kind = "a non-empty string" if required else "None or a non-empty string"
            raise TypeError(f"{name} must be {kind}, not {type(value).__name__}")
        if not value:
            raise ValueError(f"{name} must not be empty")


def _translate_checked(
    *,
    capture: Any,
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
    root_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Translate one capture whose ids are already checked."""
    if not isinstance(capture, Mapping):
        logger.debug(
            "msaf translator skipped a capture that is not a mapping (%s)",
            type(capture).__name__,
        )
        return None
    try:
        return _translate_one(
            capture=capture,
            execution_id=execution_id,
            agent_id=agent_id,
            session_id=session_id,
            tenant_id=tenant_id,
            parent_execution_id=parent_execution_id,
            root_execution_id=root_execution_id,
        )
    except Exception as exc:  # noqa: BLE001 — defensive on upstream-shape drift
        # The handler reads nothing more from the capture: a capture
        # that raised once may raise again.
        logger.debug("msaf translator skipped a capture due to %s", type(exc).__name__)
        return None


# ─── Per-hook dispatch ────────────────────────────────────────────────


# Hooks that are deliberately unmapped — see module docstring for the
# rationale on each.
_UNMAPPED_HOOKS = {
    "chat_completion_request",
    "token_stream",
    "durable_checkpoint",
    "multi_agent_handoff",
}


def _translate_one(
    *,
    capture: Mapping[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
    root_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    hook = capture.get("hook")
    if not isinstance(hook, str):
        return None
    if hook in _UNMAPPED_HOOKS:
        return None

    args = (
        capture,
        execution_id,
        agent_id,
        session_id,
        tenant_id,
        parent_execution_id,
        root_execution_id,
    )

    if hook in ("workflow_run_start", "agent_step_start"):
        return _on_run_start(*args)
    if hook in ("workflow_run_complete", "agent_step_complete"):
        return _on_run_complete(*args)
    if hook == "workflow_run_error":
        return _on_run_error(*args)
    if hook == "tool_invocation_start":
        return _on_tool_start(*args)
    if hook == "tool_invocation_complete":
        return _on_tool_complete(*args)
    if hook == "chat_completion_complete":
        return _on_chat_complete(*args)

    return None


# ─── Per-hook translators ─────────────────────────────────────────────


def _on_run_start(
    capture: Mapping[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
    root_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """workflow_run_start / agent_step_start → ExecutionStarted.

    An agent_step_start event is a sub-agent's when the caller passes
    the step's own ``execution_id`` and a ``parent_execution_id`` (the
    translator reads no parent pointer from the capture).

    Intent precedence (declared > plugin_derived > absent). The
    capture may carry:

    - ``intent_objective``: a pre-resolved string the caller extracted
      from the user's ``ChatAgent`` invocation. Only a string is read;
      it is cut to 256 UTF-8 bytes.
    - ``intent_provenance``: ``declared`` or ``plugin_derived``, the
      two provenances the server accepts here. Any other value, or
      none, is read as ``plugin_derived``. It applies only to the
      capture's own ``intent_objective``.
    - ``messages``: an MSAF message list. When there is no usable
      ``intent_objective``, the text of the latest user message
      (:func:`.intent.extract_intent_from_messages`) is the objective,
      with provenance ``plugin_derived``.

    With no objective, the payload omits both fields, which is read as
    :attr:`IntentProvenance.ABSENT`.
    """
    raw_objective = capture.get("intent_objective")
    intent_objective: Optional[str] = None
    intent_provenance: Optional[str] = None
    if isinstance(raw_objective, str):
        intent_objective = truncate_intent_objective(raw_objective)
    if intent_objective:
        explicit = capture.get("intent_provenance")
        if isinstance(explicit, str) and explicit in _ACCEPTED_PROVENANCES:
            intent_provenance = explicit
        else:
            intent_provenance = IntentProvenance.PLUGIN_DERIVED.value
    else:
        intent_objective = extract_intent_from_messages(capture.get("messages"))
        if intent_objective:
            intent_provenance = IntentProvenance.PLUGIN_DERIVED.value

    # Spawn-tree depth, from the capture — never a literal. The
    # translator is stateless, so the caller stamps the real depth: 0
    # for the root run, +1 per nested agent step. A capture without
    # it is the root (0), or depth 1 when the caller passed a
    # ``parent_execution_id``. A depth that is present but not a u32
    # drops the event rather than be replaced.
    depth: Optional[int] = 1 if parent_execution_id else 0
    if capture.get("depth") is not None:
        depth = _to_uint(capture.get("depth"), _U32_MAX)
        if depth is None:
            logger.debug("msaf execution_started dropped: depth is not a u32")
            return None
    payload: Dict[str, Any] = {
        # Canonical ``PrincipalRef`` shape — ``principal_type`` + ``id``.
        # ``PrincipalRef`` requires BOTH. A pre-rendered Cedar string here
        # does not match the event schema, and the server rejects an event
        # that does not match it.
        "principal": {"principal_type": "agent", "id": agent_id},
        "depth": depth,
    }
    if intent_objective and intent_provenance:
        payload["intent_objective"] = intent_objective
        payload["intent_provenance"] = intent_provenance
    intent_category = _bounded_str(capture.get("intent_category"), _MAX_INPUT_SUMMARY_LEN)
    if intent_category:
        payload["intent_category"] = intent_category

    return _build_event(
        event_type=_EVENT_TYPE_STARTED,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        root_execution_id=root_execution_id,
        payload=payload,
        metadata={
            "source": _PROVENANCE_TAG,
            "hook": capture.get("hook"),
        },
    )


def _on_run_complete(
    capture: Mapping[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
    root_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """workflow_run_complete / agent_step_complete → ExecutionCompleted.

    ``duration_ms`` and ``actions_taken`` are required by the event: a
    capture without them reports 0, and one whose value does not fit
    the field drops the event.
    """
    payload: Dict[str, Any] = {}
    for key, max_value in (("duration_ms", _U64_MAX), ("actions_taken", _U32_MAX)):
        if capture.get(key) is None:
            payload[key] = 0
            continue
        value = _to_uint(capture.get(key), max_value)
        if value is None:
            logger.debug("msaf execution_completed dropped: %s out of range", key)
            return None
        payload[key] = value
    # Optional in the event (it defaults to 0): a capture without it
    # reports 0, and a value that does not fit a u32 is left out.
    if capture.get("actions_denied") is None:
        payload["actions_denied"] = 0
    else:
        actions_denied = _to_uint(capture.get("actions_denied"), _U32_MAX)
        if actions_denied is not None:
            payload["actions_denied"] = actions_denied
    outcome = _bounded_str(capture.get("outcome"), _MAX_INPUT_SUMMARY_LEN)
    if outcome:
        payload["outcome"] = outcome
    tools_used = capture.get("tools_used")
    if isinstance(tools_used, (list, tuple)):
        payload["tools_used"] = [
            t for t in tools_used if isinstance(t, str) and PLAN_TOOL_NAME_RE.fullmatch(t)
        ][:PLAN_INTENDED_TOOLS_MAX]

    return _build_event(
        event_type=_EVENT_TYPE_COMPLETED,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        root_execution_id=root_execution_id,
        payload=payload,
        metadata={
            "source": _PROVENANCE_TAG,
            "hook": capture.get("hook"),
        },
    )


def _on_run_error(
    capture: Mapping[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
    root_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """workflow_run_error → ExecutionFailed."""
    error_obj = capture.get("error")
    # Value-free: the exception class only, never its message.
    error_msg = redacted_error_summary(error_obj)[:_MAX_ERROR_MESSAGE_LEN] or "unknown"

    payload: Dict[str, Any] = {
        "error": error_msg,
        # Only a real ``True`` is a policy denial; the string "false"
        # is not.
        "policy_denied": capture.get("policy_denied") is True,
    }
    error_type = _error_type(capture.get("error_type"))
    if error_type is None and "error_type" not in capture:
        error_type = _error_type(error_obj) if isinstance(error_obj, BaseException) else None
    if error_type:
        payload["error_type"] = error_type
    duration_ms = _to_uint(capture.get("duration_ms"), _U64_MAX)
    if duration_ms is not None:
        payload["duration_ms"] = duration_ms

    return _build_event(
        event_type=_EVENT_TYPE_FAILED,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        root_execution_id=root_execution_id,
        payload=payload,
        metadata={
            "source": _PROVENANCE_TAG,
            "hook": capture.get("hook"),
        },
    )


def _on_tool_start(
    capture: Mapping[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
    root_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """tool_invocation_start → PlanObserved (incremental).

    MAF's tool middleware fires once per tool invocation, so this
    emits a single-tool plan event. A missing tool name, or one that
    is not a string matching the tool-name pattern (e.g. names with
    shell metacharacters), drops the event, the same as the other
    plugins.
    """
    tool_name = _tool_name(capture.get("tool_name"))
    if tool_name is None:
        logger.debug("msaf plan_observed dropped: no valid tool name")
        return None
    tool_args = capture.get("tool_args")
    rationale: Optional[str] = None
    if tool_args is not None:
        # Value-free: argument names and value types only.
        rationale = redacted_input_summary(tool_args)

    try:
        payload = build_plan_payload(
            intended_tools=[tool_name],
            plan_kind=PlanKind.INCREMENTAL,
            rationale=rationale,
        )
    except PlanValidationError as exc:
        logger.debug("msaf plan_observed dropped: %s", exc)
        return None

    return _build_event(
        event_type=_EVENT_TYPE_PLAN,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        root_execution_id=root_execution_id,
        payload=payload,
        metadata={
            "source": _PROVENANCE_TAG,
            "tool_name": tool_name,
        },
    )


def _on_tool_complete(
    capture: Mapping[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
    root_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """tool_invocation_complete → ToolCallObserved with duration.

    A missing tool name, or one that is not a string matching the
    tool-name pattern, drops the event.
    """
    tool_name = _tool_name(capture.get("tool_name"))
    if tool_name is None:
        logger.debug("msaf tool_call_observed dropped: no valid tool name")
        return None
    action_verb = _bounded_str(capture.get("action_verb"), _MAX_INPUT_SUMMARY_LEN) or "invoke"
    duration_ms = _to_uint(capture.get("duration_ms"), _U64_MAX)
    decision = _bounded_str(capture.get("decision"), _MAX_INPUT_SUMMARY_LEN)

    payload: Dict[str, Any] = {
        # Canonical ``ResourceRef`` — typed ``resource_type`` + ``identifier``,
        # with the framework-namespaced URI on ``endpoint``. A flattened
        # ``{"resource": "<uri>"}`` is not a ``ResourceRef`` and is rejected
        # at ingest.
        "tool": {
            "resource_type": "tool",
            "identifier": tool_name,
            "endpoint": f"{_RESOURCE_PREFIX_TOOL}{tool_name}",
        },
        "action": {"action": action_verb},
    }
    if decision:
        payload["decision"] = decision
    if duration_ms is not None:
        payload["duration_ms"] = duration_ms
    tool_args = capture.get("tool_args")
    if tool_args is not None:
        # Value-free: argument names and value types, never a value.
        summary = redacted_input_summary(tool_args)
        if summary:
            payload["input_summary"] = summary
        # Sorted, comma-joined argument KEYS (never values) — the
        # behavioural feature Watchlight's argument-shape drift
        # detection consumes. None when tool_args isn't a structured
        # mapping.
        arg_key_summary = summarize_arg_keys(tool_args)
        if arg_key_summary:
            payload["arg_key_summary"] = arg_key_summary

    return _build_event(
        event_type=_EVENT_TYPE_TOOL_CALL,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        root_execution_id=root_execution_id,
        payload=payload,
        metadata={
            "source": _PROVENANCE_TAG,
            "tool_name": tool_name,
            "phase": "completed",
        },
    )


def _on_chat_complete(
    capture: Mapping[str, Any],
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
    root_execution_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    """chat_completion_complete → ApiRequestObserved, once per LLM call
    (``chat_completion_request`` emits nothing).

    Models are addressed under the ``msaf://llm/`` scheme by model
    name (so a call to Azure OpenAI gpt-4o lands as
    ``msaf://llm/gpt-4o`` whatever the endpoint URL). A model value
    that is not a plain model name (a URL, a credential form, a query
    string) is recorded as ``unknown``. ``method`` and ``path`` are
    empty: the hook sees no HTTP request.
    """
    model = _model_name(capture.get("model")) or "unknown"
    duration_ms = _to_uint(capture.get("duration_ms"), _U64_MAX)
    response_status = _to_uint(capture.get("response_status"), _U16_MAX)

    payload: Dict[str, Any] = {
        # ``ApiRequestObservedPayload.resource`` carries the same canonical
        # ``ResourceRef`` shape as ``tool`` above.
        "resource": {
            "resource_type": "llm_api",
            "identifier": model,
            "endpoint": f"{_RESOURCE_PREFIX_LLM}{model}",
        },
        **_NO_HTTP_REQUEST,
        "fields_scrubbed": 0,
        "pii_redacted": 0,
    }
    if duration_ms is not None:
        payload["duration_ms"] = duration_ms
    if response_status is not None:
        payload["response_status"] = response_status

    return _build_event(
        event_type=_EVENT_TYPE_API_REQUEST,
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
        root_execution_id=root_execution_id,
        payload=payload,
        metadata={
            "source": _PROVENANCE_TAG,
            "model": model,
            "phase": "completed",
        },
    )


# ─── Helpers ──────────────────────────────────────────────────────────


def _build_event(
    *,
    event_type: str,
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
    root_execution_id: Optional[str],
    payload: Dict[str, Any],
    metadata: Dict[str, Any],
) -> Dict[str, Any]:
    """Assemble the canonical envelope. Cross-plugin contract —
    every event must carry:
    event_id, event_type, timestamp, execution_id, agent_id, payload.

    Optional envelope fields included when set: session_id,
    tenant_id, parent_execution_id, root_execution_id, metadata.
    """
    event: Dict[str, Any] = {
        "event_id": f"evt_{uuid.uuid4()}",
        "event_type": event_type,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "execution_id": execution_id,
        "agent_id": agent_id,
        "payload": payload,
        "metadata": metadata,
    }
    if session_id is not None:
        event["session_id"] = session_id
    if tenant_id is not None:
        event["tenant_id"] = tenant_id
    if parent_execution_id is not None:
        event["parent_execution_id"] = parent_execution_id
    if root_execution_id is not None:
        event["root_execution_id"] = root_execution_id
    return event


def _bounded_str(value: Any, max_chars: int) -> Optional[str]:
    """A string value cut to ``max_chars``; ``None`` for anything that
    is not a non-empty string. Never ``str()``s another type."""
    if not isinstance(value, str) or not value:
        return None
    return value[:max_chars]


def _tool_name(value: Any) -> Optional[str]:
    """A tool name that matches the tool-name pattern, else ``None``."""
    if isinstance(value, str) and PLAN_TOOL_NAME_RE.fullmatch(value):
        return value
    return None


def _model_name(value: Any) -> Optional[str]:
    """A plain model name, else ``None``.

    Letters, digits and ``. _ : / @ -``, at most 120 characters. A
    URL (``://`` or a leading ``//``), an empty or dot path segment, or
    an ``@`` that is not a version suffix (``name@20240620``) is
    refused, so neither a URL with credentials nor a query string is
    ever recorded.
    """
    if not isinstance(value, str) or not _MODEL_NAME_RE.fullmatch(value):
        return None
    if "://" in value:
        return None
    if any(seg in ("", ".", "..") for seg in value.split("/")):
        return None
    if "@" in value:
        head, _, version = value.partition("@")
        if ":" in head or not _MODEL_VERSION_RE.fullmatch(version):
            return None
    return value


def _error_type(value: Any) -> Optional[str]:
    """An exception class name: the class of an exception object, or
    a string that is an identifier (optionally dotted). Anything else
    is withheld (``None``)."""
    if isinstance(value, BaseException):
        return type(value).__name__[:_MAX_NAME_LEN]
    if isinstance(value, type) and issubclass(value, BaseException):
        return value.__name__[:_MAX_NAME_LEN]
    if isinstance(value, str) and _ERROR_TYPE_RE.fullmatch(value):
        return value
    return None


def _to_uint(value: Any, max_value: int) -> Optional[int]:
    """A captured unsigned integer in ``0..=max_value``, else ``None``.

    Accepts an int, a finite float (truncated toward zero) or a string
    of ASCII digits (MAF callback payloads sometimes carry ints as
    strings). A bool (an ``int`` subclass), a negative number, a
    non-finite float or a value above ``max_value`` is refused: the
    server's field could not hold it.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            return None
        number = int(value)
    elif isinstance(value, str) and _DIGITS_RE.fullmatch(value):
        number = int(value)
    else:
        return None
    if number < 0 or number > max_value:
        return None
    return number
