"""The greenfield sample policy on an AWS Bedrock action-group call
(in-process engine).

The Lambda decorator decides an action-group call as
``Action::"<action group>/<API path>"``. Under
``greenfield_require_declared_policy()`` that shape is refused until the
session has declared its intent through the synthetic
``watchlight_intent/declare_intent`` tool, and allowed once it has. Without
the engine the tests skip (the boto3-variant jobs install none); with
``WATCHLIGHT_REQUIRE_ENGINE`` set (the plugin matrix) a missing engine fails
here.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from typing import Any, Dict, List

import pytest

try:
    import watchlight_engine  # noqa: F401
except ImportError:
    if os.environ.get("WATCHLIGHT_REQUIRE_ENGINE", "").strip() not in ("", "0"):
        raise
    pytest.skip("the Developer Edition engine is not installed", allow_module_level=True)

from watchlight_core import (
    INTENT_ENFORCEMENT_MODE_ENV_VAR,
    InProcessClient,
    greenfield_require_declared_policy,
)
from watchlight_core.greenfield import classify_action

from watchlight_bedrock import WatchlightBedrockPlugin
from watchlight_bedrock.plugin import _action_path, _authorize_on_session, parse_bedrock_event
from watchlight_bedrock.synthetic_intent_tool import (
    _DECLARED_INTENT_CACHE,
    handle_synthetic_bedrock_invocation,
)

from .test_declare_intent_injection import _real_tool_event, _synthetic_event

PERMIT_ALL = "permit(principal is Agent, action, resource);"
SESSION = "ses_greenfield_sample"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(INTENT_ENFORCEMENT_MODE_ENV_VAR, raising=False)
    _DECLARED_INTENT_CACHE.clear()
    yield
    _DECLARED_INTENT_CACHE.clear()


def _decide(policies: List[str]) -> bool:
    backend = InProcessClient(
        [{"name": f"p{i}", "code": c} for i, c in enumerate(policies)], audit_path=None
    )
    agent_uuid = str(uuid.uuid4())
    session = asyncio.run(backend.create_session(agent_id=agent_uuid))
    plugin = WatchlightBedrockPlugin(apdp_url="https://watchlight.test", log_decisions=False)
    plugin.apdp = backend
    plugin.last_actions_allowed = 0
    plugin.last_actions_denied = 0
    event = _real_tool_event(session_id=SESSION, agent_uuid=agent_uuid)
    parsed = parse_bedrock_event(event)
    action_name = f"{parsed['action_group']}/{_action_path(parsed['api_path'])}"
    assert action_name == "research_tools/write_ledger_entry"
    assert classify_action(action_name) == "tool"
    authorized, _ = _authorize_on_session(
        plugin=plugin,
        event=event,
        parsed=parsed,
        action_name=action_name,
        tenant_id=None,
        session_id=SESSION,
        agent_uuid=agent_uuid,
        run=session.run,
        execution_id=session.execution_id,
    )
    return authorized


def _declare() -> None:
    response = handle_synthetic_bedrock_invocation(
        _synthetic_event(session_id=SESSION, objective="record the audit", category="research"),
        log_decisions=False,
    )
    body: Dict[str, Any] = json.loads(
        response["response"]["responseBody"]["application/json"]["body"]
    )
    assert body["status"] == "intent_declared"


def test_an_action_group_call_is_refused_until_the_session_declares() -> None:
    assert _decide([PERMIT_ALL, greenfield_require_declared_policy()]) is False


def test_an_action_group_call_is_allowed_once_the_session_has_declared() -> None:
    _declare()
    assert _decide([PERMIT_ALL, greenfield_require_declared_policy()]) is True


def test_without_the_sample_the_call_is_allowed() -> None:
    assert _decide([PERMIT_ALL]) is True
