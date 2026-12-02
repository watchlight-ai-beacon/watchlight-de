"""Resource names, value-free summaries, and the canonical event translator.

* A tool call is decided as ``Action::"execute"`` on the tool's exact name
  (no namespace and no normalisation), the resource ``watchlight-langgraph``
  uses, so a policy written for one package carries over to the other.
* Events carry namespaced endpoints: ``langchain://tool/<name>`` and
  ``langchain://model/<name>``, with ``metadata.source`` starting with
  :data:`SOURCE_TAG`.
* Nothing here reads an argument value: summaries carry argument names,
  count and types only.
"""

from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from watchlight_core import (
    EventType,
    get_logger,
    redacted_arg_metadata,
    truncate_summary,
)

logger = get_logger("watchlight_langchain.traces")

#: ``metadata.source`` prefix of every event this plugin emits.
SOURCE_TAG: str = "langchain"

#: URI scheme of the endpoints on this plugin's events.
URI_SCHEME: str = "langchain"

#: The action every tool call is decided as.
TOOL_ACTION = "execute"

#: Cap on the argument names in a summary.
_MAX_ARG_NAMES = 32

_drops: Dict[str, int] = {}
_drops_lock = threading.Lock()


def _count_drop(reason: str) -> None:
    with _drops_lock:
        _drops[reason] = _drops.get(reason, 0) + 1


def dropped_event_counts() -> Dict[str, int]:
    """How many events this process dropped, by reason (a copy)."""
    with _drops_lock:
        return dict(_drops)


def tool_decision(tool_name: str, tool_args: Any) -> Tuple[str, str]:
    """The ``(action, resource)`` a tool call is decided as: ``execute`` on
    the exact tool name. ``tool_args`` is not read."""
    del tool_args
    return TOOL_ACTION, tool_name


def tool_endpoint(tool_name: Optional[str]) -> str:
    return f"{URI_SCHEME}://tool/{tool_name or 'unknown'}"


def model_endpoint(model_name: Optional[str]) -> str:
    return f"{URI_SCHEME}://model/{model_name or 'unknown'}"


def redacted_input_summary(tool_args: Any) -> str:
    """``"<n> args: name(type), ..."``: argument names and value types only,
    bounded to the 120-character conformance cap."""
    if isinstance(tool_args, dict):
        parts = [f"{k}({type(v).__name__})" for k, v in list(tool_args.items())[:_MAX_ARG_NAMES]]
        summary = f"{len(tool_args)} args: " + ", ".join(parts) if parts else "0 args"
    else:
        summary = f"1 arg: ({type(tool_args).__name__})"
    return truncate_summary(summary) or summary[:120]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _envelope(
    event_type: EventType,
    *,
    execution_id: str,
    agent_id: str,
    session_id: Optional[str],
    tenant_id: Optional[str],
    parent_execution_id: Optional[str],
) -> Dict[str, Any]:
    event: Dict[str, Any] = {
        "event_id": f"evt_{uuid.uuid4()}",
        "event_type": event_type.value,
        "timestamp": _now_iso(),
        "execution_id": execution_id,
        "agent_id": agent_id,
        "metadata": {"source": f"{SOURCE_TAG}.workload"},
    }
    if session_id is not None:
        event["session_id"] = session_id
    if tenant_id is not None:
        event["tenant_id"] = tenant_id
    if parent_execution_id is not None:
        event["parent_execution_id"] = parent_execution_id
    return event


def translate_langchain_event(
    hook_dict: Dict[str, Any],
    *,
    execution_id: str,
    agent_id: str,
    session_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    parent_execution_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Map one governance-hook record to one canonical event, or ``None``
    for a hook this plugin does not translate.

    Hooks: ``tool_call`` (``tool_name``, ``args``, optional ``decision``),
    ``model_call`` (``model``) and ``execution_started`` (``depth``)."""
    hook = hook_dict.get("hook")
    envelope = dict(
        execution_id=execution_id,
        agent_id=agent_id,
        session_id=session_id,
        tenant_id=tenant_id,
        parent_execution_id=parent_execution_id,
    )
    if hook == "tool_call":
        name = hook_dict.get("tool_name")
        name = name if isinstance(name, str) and name else "unknown"
        event = _envelope(EventType.TOOL_CALL_OBSERVED, **envelope)
        payload: Dict[str, Any] = {
            "tool": {"resource_type": "tool", "identifier": name, "endpoint": tool_endpoint(name)},
            "action": {"action": TOOL_ACTION},
            "input_summary": redacted_input_summary(hook_dict.get("args") or {}),
        }
        decision = hook_dict.get("decision")
        if isinstance(decision, str):
            payload["decision"] = decision
        event["payload"] = payload
        return event
    if hook == "model_call":
        model = hook_dict.get("model")
        model = model if isinstance(model, str) and model else "unknown"
        event = _envelope(EventType.API_REQUEST_OBSERVED, **envelope)
        event["payload"] = {
            "resource": {
                "resource_type": "model",
                "identifier": model,
                "endpoint": model_endpoint(model),
            },
            "method": "",
            "path": "",
        }
        return event
    if hook == "execution_started":
        event = _envelope(EventType.EXECUTION_STARTED, **envelope)
        event["payload"] = {
            "principal": {"principal_type": "agent", "id": agent_id},
            "depth": int(hook_dict.get("depth") or 0),
        }
        return event
    return None


def translate_langchain_events(
    events: List[Dict[str, Any]],
    *,
    execution_id: str,
    agent_id: str,
    session_id: Optional[str] = None,
    tenant_id: Optional[str] = None,
    parent_execution_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Batch form of :func:`translate_langchain_event`. A record the
    translator raises on is dropped, logged at ERROR and counted."""
    out: List[Dict[str, Any]] = []
    for ev in events:
        try:
            translated = translate_langchain_event(
                ev,
                execution_id=execution_id,
                agent_id=agent_id,
                session_id=session_id,
                tenant_id=tenant_id,
                parent_execution_id=parent_execution_id,
            )
        except Exception:  # noqa: BLE001 - translation must never crash
            _count_drop("translator_error")
            logger.exception("event dropped: the translator raised")
            continue
        if translated is not None:
            out.append(translated)
    return out


__all__ = [
    "SOURCE_TAG",
    "URI_SCHEME",
    "TOOL_ACTION",
    "dropped_event_counts",
    "model_endpoint",
    "redacted_arg_metadata",
    "redacted_input_summary",
    "tool_decision",
    "tool_endpoint",
    "translate_langchain_event",
    "translate_langchain_events",
]
