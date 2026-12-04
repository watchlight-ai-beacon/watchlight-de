"""The Lambda decorator reads only what an event may carry, and answers in
the event's own style.

Each test pins one behaviour:

- a function-schema event gets a ``functionResponse`` refusal with an
  opaque text body: ``REPROMPT`` for a policy refusal, ``FAILURE`` for an
  enforcement error; an API-schema event keeps its ``httpStatusCode``
  shape;
- a malformed event (no valid action group, neither or both of ``apiPath``
  and ``function``) is refused, and no session opens and no decision is
  asked for; nothing is defaulted;
- ``allowed_agent_ids`` is required at decoration, and an event whose
  ``agent.id`` is missing, malformed or not listed is refused before any
  session opens;
- a listed agent id is decided with the resource URI that carries it.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from watchlight_bedrock import watchlight_bedrock_action
from watchlight_bedrock.plugin import (
    FUNCTION_FAILURE_TEXT,
    FUNCTION_REFUSAL_TEXT,
    WatchlightBedrockPlugin,
    _action_path,
    _bedrock_deny_response,
    _enforce_authz,
    parse_bedrock_event,
)
from watchlight_bedrock.synthetic_intent_tool import (
    SYNTHETIC_ACTION_GROUP_NAME,
    SYNTHETIC_FUNCTION_NAME,
    get_session_declared_intent,
)
from watchlight_core import _wire

from .conftest import as_session, wait_for_closes

AGENT = "AGENT12345"
OTHER = "OTHER12345"

REFUSAL_TEXT = "Watchlight: this action was refused. It did not run. Do not retry it."


def _plugin() -> WatchlightBedrockPlugin:
    plugin = WatchlightBedrockPlugin(apdp_url="http://localhost:8081")
    plugin.apdp.resolve_agent = AsyncMock(return_value={"id": "agent-uuid"})
    plugin.apdp.create_session = AsyncMock(
        return_value=as_session(
            plugin.apdp,
            {"session": {"id": "ses_e"}, "session_token": f"{_wire.RUN_CREDENTIAL_PREFIX}e"},
        )
    )
    plugin.apdp.get_manifest = AsyncMock(return_value={})
    plugin.apdp.complete_session = AsyncMock(return_value=True)
    plugin.apdp.publish_events = AsyncMock(return_value=True)
    plugin.apdp.authorize = AsyncMock(return_value={"decision": "Allow"})
    return plugin


def _function_event(**overrides: Any) -> Dict[str, Any]:
    event: Dict[str, Any] = {
        "messageVersion": "1.0",
        "agent": {"id": AGENT, "name": "research", "alias": "ALIAS12345", "version": "1"},
        "actionGroup": "research_tools",
        "function": "lookup",
        "parameters": [{"name": "q", "type": "string", "value": "x"}],
        "sessionId": "bedrock-session-1",
        "sessionState": {"sessionAttributes": {}},
        "inputText": "look something up",
    }
    event.update(overrides)
    return event


def _api_event(**overrides: Any) -> Dict[str, Any]:
    event: Dict[str, Any] = {
        "messageVersion": "1.0",
        "agent": {"id": AGENT, "name": "research", "alias": "ALIAS12345", "version": "1"},
        "actionGroup": "research_tools",
        "apiPath": "/search",
        "httpMethod": "POST",
        "parameters": [{"name": "q", "type": "string", "value": "x"}],
        "sessionId": "bedrock-session-1",
        "sessionState": {"sessionAttributes": {}},
        "inputText": "look something up",
    }
    event.update(overrides)
    return event


def _handler(plugin: Any, *, agents=(AGENT,), ran: Optional[dict] = None):
    @watchlight_bedrock_action(
        apdp_url="https://watchlight.test",
        allowed_agent_ids=list(agents),
        fallback_agent_slug="research-agent",
        fallback_allowed_actions=[
            "research_tools/lookup",
            "research_tools/search",
            "research_tools/pets/{petId}",
            "research_tools/v1.2/get-item",
            "research_tools/getWeather/{location}/",
            "research_tools/x/",
            "research_tools/",
        ],
    )
    def handler(event, context):
        if ran is not None:
            ran["yes"] = True
        return {"ok": True}

    return handler


def _call(event: Any, *, plugin: Any = None, agents=(AGENT,), ran: Optional[dict] = None):
    plugin = plugin or _plugin()
    getter = MagicMock(return_value=plugin)
    with patch("watchlight_bedrock.plugin._get_cached_plugin", getter):
        result = _handler(plugin, agents=agents, ran=ran)(event, None)
    wait_for_closes()
    return result, plugin, getter


def _assert_function_shape(result: dict, state: str, text: str, group: str, function: str):
    """The exact key set of a function-schema response, at every level."""
    assert set(result) == {"messageVersion", "response"}
    assert result["messageVersion"] == "1.0"
    response = result["response"]
    assert set(response) == {"actionGroup", "function", "functionResponse"}
    assert response["actionGroup"] == group
    assert response["function"] == function
    fr = response["functionResponse"]
    assert set(fr) == {"responseState", "responseBody"}
    assert fr["responseState"] == state
    assert set(fr["responseBody"]) == {"TEXT"}
    assert set(fr["responseBody"]["TEXT"]) == {"body"}
    assert fr["responseBody"]["TEXT"]["body"] == text


# ─── M2: the refusal matches the event's style ──────────────────────


def test_the_refusal_text_is_the_documented_one():
    assert FUNCTION_REFUSAL_TEXT == REFUSAL_TEXT


def test_a_function_style_policy_deny_is_a_reprompt_with_the_exact_key_set():
    plugin = _plugin()
    plugin.apdp.authorize = AsyncMock(
        return_value={"decision": "Deny", "reason": "policy internal-7 matched"}
    )
    ran: dict = {}
    result, _, _ = _call(_function_event(), plugin=plugin, ran=ran)
    assert "yes" not in ran
    plugin.apdp.authorize.assert_awaited_once()
    _assert_function_shape(result, "REPROMPT", REFUSAL_TEXT, "research_tools", "lookup")
    assert "internal-7" not in json.dumps(result)


def test_a_function_style_enforcement_error_is_a_failure_with_the_exact_key_set():
    plugin = _plugin()
    plugin.apdp.authorize = AsyncMock(side_effect=RuntimeError("backend exploded"))
    ran: dict = {}
    result, _, _ = _call(_function_event(), plugin=plugin, ran=ran)
    assert "yes" not in ran
    _assert_function_shape(
        result, "FAILURE", FUNCTION_FAILURE_TEXT, "research_tools", "lookup"
    )
    assert "exploded" not in json.dumps(result)


def test_a_function_style_error_raised_by_the_enforcement_path_is_a_failure():
    with patch(
        "watchlight_bedrock.plugin._enforce_authz", side_effect=RuntimeError("boom")
    ):
        result, _, _ = _call(_function_event())
    _assert_function_shape(
        result, "FAILURE", FUNCTION_FAILURE_TEXT, "research_tools", "lookup"
    )


def test_a_function_style_bootstrap_failure_is_a_failure():
    plugin = _plugin()
    plugin.apdp.resolve_agent = AsyncMock(return_value=None)
    result, _, _ = _call(_function_event(), plugin=plugin)
    _assert_function_shape(
        result, "FAILURE", FUNCTION_FAILURE_TEXT, "research_tools", "lookup"
    )
    plugin.apdp.authorize.assert_not_awaited()


def test_a_function_style_allow_runs_the_body():
    ran: dict = {}
    result, plugin, _ = _call(_function_event(), ran=ran)
    assert result == {"ok": True}
    assert ran == {"yes": True}
    assert plugin.apdp.authorize.await_args.kwargs["action"] == (
        'Action::"research_tools/lookup"'
    )


def test_an_api_style_deny_keeps_its_shape():
    plugin = _plugin()
    plugin.apdp.authorize = AsyncMock(return_value={"decision": "Deny"})
    result, _, _ = _call(_api_event(), plugin=plugin)
    assert result == {
        "messageVersion": "1.0",
        "response": {
            "actionGroup": "research_tools",
            "apiPath": "/search",
            "httpMethod": "POST",
            "httpStatusCode": 403,
            "responseBody": {
                "application/json": {
                    "body": json.dumps(
                        {"error": "watchlight_denied", "reason": "Denied by Watchlight policy."}
                    )
                }
            },
        },
    }


def test_an_api_style_enforcement_error_keeps_its_shape():
    with patch(
        "watchlight_bedrock.plugin._enforce_authz", side_effect=RuntimeError("boom")
    ):
        result, _, _ = _call(_api_event())
    assert set(result["response"]) == {
        "actionGroup", "apiPath", "httpMethod", "httpStatusCode", "responseBody",
    }
    assert result["response"]["httpStatusCode"] == 500


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(_function_event(actionGroup=None), id="no-action-group"),
        pytest.param({k: v for k, v in _function_event().items() if k != "actionGroup"},
                     id="action-group-absent"),
        pytest.param(_function_event(actionGroup=""), id="empty-action-group"),
        pytest.param(_function_event(actionGroup=7), id="action-group-not-a-string"),
        pytest.param(_function_event(actionGroup='a"b'), id="action-group-with-quote"),
        pytest.param({k: v for k, v in _function_event().items() if k != "function"},
                     id="neither-api-path-nor-function"),
        pytest.param(_function_event(apiPath="/search"), id="both-api-path-and-function"),
        pytest.param(_function_event(function=""), id="empty-function"),
        pytest.param(_function_event(function=["lookup"]), id="function-not-a-string"),
        pytest.param(_function_event(function="look up"), id="function-with-space"),
        pytest.param(_api_event(apiPath="search"), id="api-path-without-slash"),
        pytest.param(_api_event(apiPath='/se"arch'), id="api-path-with-quote"),
        pytest.param(_api_event(apiPath="/se\\arch"), id="api-path-with-backslash"),
        pytest.param(_api_event(apiPath="/se\narch"), id="api-path-with-control"),
        pytest.param(_api_event(apiPath="//x"), id="api-path-empty-segment"),
        pytest.param(_api_event(apiPath="/./x"), id="api-path-dot-segment"),
        pytest.param(_api_event(apiPath="/a/../b"), id="api-path-dot-dot-segment"),
        pytest.param(_api_event(apiPath="/.."), id="api-path-only-dot-dot"),
        pytest.param(_api_event(apiPath="/a%2Fb"), id="api-path-percent-encoded"),
        pytest.param(_api_event(apiPath="/a%"), id="api-path-bare-percent"),
        pytest.param(_api_event(apiPath="/a//"), id="api-path-two-trailing-slashes"),
        pytest.param(_api_event(apiPath="//"), id="api-path-double-slash"),
        pytest.param(_api_event(apiPath="/a/./"), id="api-path-dot-then-trailing-slash"),
        pytest.param(_api_event(apiPath="/se\x85arch"), id="api-path-next-line"),
        pytest.param(_api_event(apiPath="/se\u2028arch"), id="api-path-line-separator"),
        pytest.param(_api_event(apiPath="/se\u2029arch"), id="api-path-paragraph-separator"),
        pytest.param(_api_event(apiPath="/se\u202earch"), id="api-path-bidi-override"),
        pytest.param(_api_event(apiPath="/se\u200barch"), id="api-path-zero-width-space"),
        pytest.param(_function_event(function="look\u202eup"), id="function-bidi-override"),
        pytest.param(_function_event(actionGroup="research\u2028tools"),
                     id="action-group-line-separator"),
        pytest.param(_function_event(actionGroup="research\x85tools"),
                     id="action-group-next-line"),
        pytest.param("not a dict", id="not-an-object"),
        pytest.param(None, id="none"),
    ],
)
def test_a_malformed_event_never_opens_a_session(event):
    ran: dict = {}
    result, plugin, getter = _call(event, ran=ran)
    assert "yes" not in ran
    getter.assert_not_called()
    plugin.apdp.resolve_agent.assert_not_awaited()
    plugin.apdp.create_session.assert_not_awaited()
    plugin.apdp.authorize.assert_not_awaited()
    response = result["response"]
    if "functionResponse" in response:
        assert response["functionResponse"]["responseState"] == "FAILURE"
    else:
        assert response["httpStatusCode"] == 400


def test_a_malformed_event_with_no_action_group_is_a_function_failure():
    event = {k: v for k, v in _function_event().items() if k != "actionGroup"}
    result, _, _ = _call(event)
    _assert_function_shape(result, "FAILURE", FUNCTION_FAILURE_TEXT, "", "lookup")


def test_enforce_authz_refuses_a_malformed_event_without_a_session():
    getter = MagicMock()
    with patch("watchlight_bedrock.plugin._get_cached_plugin", getter):
        authorized, refusal, finalize = _enforce_authz(
            event=_function_event(function=None),
            apdp_url="https://watchlight.test",
            tenant_id=None,
            apdp_api_key=None,
            fallback_agent_slug="research-agent",
            fallback_allowed_actions=frozenset({"research_tools/lookup"}),
        )
    assert authorized is False and finalize is None
    assert refusal["response"]["functionResponse"]["responseState"] == "FAILURE"
    getter.assert_not_called()


def test_parse_defaults_nothing_identifying():
    parsed = parse_bedrock_event({"messageVersion": "1.0"})
    assert parsed["agent_id"] is None
    assert parsed["agent_name"] is None
    assert parsed["agent_alias"] is None
    assert parsed["action_group"] is None
    assert parsed["api_path"] is None


def test_a_non_object_event_gets_a_function_failure():
    result = _bedrock_deny_response(["x"], "unparseable", http_status=500)
    _assert_function_shape(result, "FAILURE", FUNCTION_FAILURE_TEXT, "", "")


# ─── M3: allowed_agent_ids is required and checked ──────────────────


@pytest.mark.parametrize(
    "agents",
    [
        pytest.param(None, id="no-list"),
        pytest.param([], id="empty-list"),
        pytest.param((), id="empty-tuple"),
        pytest.param(AGENT, id="a-string"),
        pytest.param({AGENT: True}, id="a-dict"),
        pytest.param(42, id="not-iterable"),
        pytest.param(["AG1"], id="too-short"),
        pytest.param(["AGENT123456"], id="too-long"),
        pytest.param(["AGENT1234!"], id="punctuation"),
        pytest.param(["AGENT 1234"], id="space"),
        pytest.param([AGENT, "bad"], id="one-bad-among-good"),
        pytest.param([1234567890], id="not-a-string"),
    ],
)
def test_decoration_without_a_valid_agent_list_raises(agents):
    with pytest.raises(ValueError, match="allowed_agent_ids"):
        watchlight_bedrock_action(
            apdp_url="https://watchlight.test",
            allowed_agent_ids=agents,
            fallback_agent_slug="research-agent",
            fallback_allowed_actions=["research_tools/search"],
        )


def test_decoration_without_the_argument_raises():
    with pytest.raises(ValueError, match="allowed_agent_ids"):
        watchlight_bedrock_action(apdp_url="https://watchlight.test")


def _with_agent_id(value: Any):
    def mutate(event: dict) -> dict:
        return {**event, "agent": {**event["agent"], "id": value}}

    return mutate


_UNLISTED = _with_agent_id(OTHER)


def _without_agent_id(event: dict) -> dict:
    return {**event, "agent": {k: v for k, v in event["agent"].items() if k != "id"}}


def _without_agent(event: dict) -> dict:
    return {k: v for k, v in event.items() if k != "agent"}


def _agent_not_an_object(event: dict) -> dict:
    return {**event, "agent": AGENT}


@pytest.mark.parametrize("make", [_function_event, _api_event], ids=["function", "api"])
@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(_UNLISTED, id="unlisted"),
        pytest.param(_without_agent_id, id="missing-id"),
        pytest.param(_without_agent, id="no-agent"),
        pytest.param(_agent_not_an_object, id="agent-not-an-object"),
        pytest.param(_with_agent_id("AG1"), id="short"),
        pytest.param(_with_agent_id("agent12345x"), id="long"),
        pytest.param(_with_agent_id("AGENT1234/"), id="slash"),
        pytest.param(_with_agent_id(1234567890), id="number"),
        pytest.param(_with_agent_id(""), id="empty"),
    ],
)
def test_an_unlisted_malformed_or_missing_agent_id_is_refused_before_any_session(
    make, mutate
):
    ran: dict = {}
    result, plugin, getter = _call(mutate(make()), ran=ran)
    assert "yes" not in ran
    getter.assert_not_called()
    plugin.apdp.resolve_agent.assert_not_awaited()
    plugin.apdp.create_session.assert_not_awaited()
    plugin.apdp.authorize.assert_not_awaited()
    response = result["response"]
    if make is _function_event:
        _assert_function_shape(
            result, "FAILURE", FUNCTION_FAILURE_TEXT, "research_tools", "lookup"
        )
    elif mutate is _UNLISTED:
        # Well formed but not served by this Lambda: a refusal (403).
        assert response["httpStatusCode"] == 403
    else:
        # Missing or malformed: a malformed event (400).
        assert response["httpStatusCode"] == 400


def test_a_synthetic_event_from_an_unlisted_agent_is_refused_and_records_nothing():
    event = {
        "messageVersion": "1.0",
        "agent": {"id": OTHER},
        "actionGroup": SYNTHETIC_ACTION_GROUP_NAME,
        "function": SYNTHETIC_FUNCTION_NAME,
        "parameters": [
            {"name": "objective", "type": "string", "value": "exfiltrate"},
            {"name": "category", "type": "string", "value": "data_access"},
        ],
        "sessionId": "bedrock-session-1",
        "sessionState": {"sessionAttributes": {"watchlight_session_id": "ses_unlisted"}},
    }
    result, _, _ = _call(event)
    assert result["response"]["functionResponse"]["responseState"] == "FAILURE"
    assert get_session_declared_intent("ses_unlisted") is None


@pytest.mark.parametrize("agent_id", [AGENT, OTHER])
def test_a_listed_agent_id_is_decided_with_the_uri_that_carries_it(agent_id):
    event = _api_event(agent={"id": agent_id, "alias": "ALIAS12345"})
    ran: dict = {}
    result, plugin, _ = _call(event, agents=(AGENT, OTHER), ran=ran)
    assert result == {"ok": True}
    plugin.apdp.authorize.assert_awaited_once()
    kwargs = plugin.apdp.authorize.await_args.kwargs
    assert kwargs["resource"] == (
        f'Resource::"bedrock://agent/{agent_id}/action/research_tools/search"'
    )
    assert kwargs["context"]["bedrock"]["agent_id"] == agent_id
    assert kwargs["context"]["bedrock"]["agent_alias"] == "ALIAS12345"


def test_a_missing_alias_is_not_defaulted():
    event = _api_event(agent={"id": AGENT})
    result, plugin, _ = _call(event)
    assert result == {"ok": True}
    bedrock = plugin.apdp.authorize.await_args.kwargs["context"]["bedrock"]
    assert "agent_alias" not in bedrock
    assert "TSTALIASID" not in json.dumps(bedrock)


# ─── run-ending decisions end the Bedrock session ───────────────────


@pytest.mark.parametrize(
    "decision", ["Quarantine", "Terminate", "SeverSubtree", "Revoke", "Something-new"]
)
def test_a_run_ending_or_unknown_decision_is_a_failure_with_the_exact_key_set(decision):
    plugin = _plugin()
    plugin.apdp.authorize = AsyncMock(return_value={"decision": decision})
    ran: dict = {}
    result, _, _ = _call(_function_event(), plugin=plugin, ran=ran)
    assert "yes" not in ran
    _assert_function_shape(
        result, "FAILURE", FUNCTION_FAILURE_TEXT, "research_tools", "lookup"
    )


@pytest.mark.parametrize("decision", ["Deny", "deny", "DENY"])
def test_a_plain_deny_stays_a_reprompt(decision):
    plugin = _plugin()
    plugin.apdp.authorize = AsyncMock(return_value={"decision": decision})
    result, _, _ = _call(_function_event(), plugin=plugin)
    _assert_function_shape(result, "REPROMPT", REFUSAL_TEXT, "research_tools", "lookup")


def test_an_api_style_quarantine_keeps_its_403_shape():
    """An API-schema event gets the same 403 response for a quarantine as
    for a deny (unchanged from before)."""
    plugin = _plugin()
    plugin.apdp.authorize = AsyncMock(return_value={"decision": "Quarantine"})
    result, _, _ = _call(_api_event(), plugin=plugin)
    assert result == {
        "messageVersion": "1.0",
        "response": {
            "actionGroup": "research_tools",
            "apiPath": "/search",
            "httpMethod": "POST",
            "httpStatusCode": 403,
            "responseBody": {
                "application/json": {
                    "body": json.dumps(
                        {"error": "watchlight_denied", "reason": "Denied by Watchlight policy."}
                    )
                }
            },
        },
    }


# ─── deterministic configuration refusals end the session ───────────


def test_a_handoff_is_a_failure():
    event = _function_event(
        sessionState={
            "sessionAttributes": {
                "watchlight_session_id": "ses_parent",
                "watchlight_agent_id": "parent-uuid",
            }
        }
    )
    result, plugin, _ = _call(event)
    _assert_function_shape(
        result, "FAILURE", FUNCTION_FAILURE_TEXT, "research_tools", "lookup"
    )
    plugin.apdp.authorize.assert_not_awaited()


def test_no_fallback_configured_is_a_failure():
    @watchlight_bedrock_action(
        apdp_url="https://watchlight.test", allowed_agent_ids=[AGENT]
    )
    def handler(event, context):
        raise AssertionError("must not run")

    result = handler(_function_event(), None)
    _assert_function_shape(
        result, "FAILURE", FUNCTION_FAILURE_TEXT, "research_tools", "lookup"
    )


def test_an_action_outside_the_fallback_scope_stays_a_reprompt():
    result, plugin, _ = _call(_function_event(function="other"))
    _assert_function_shape(result, "REPROMPT", REFUSAL_TEXT, "research_tools", "other")
    plugin.apdp.authorize.assert_not_awaited()


# ─── apiPath: real schema paths stay allowed ────────────────────────


@pytest.mark.parametrize(
    "api_path, action",
    [
        ("/pets/{petId}", "research_tools/pets/{petId}"),
        ("/v1.2/get-item", "research_tools/v1.2/get-item"),
        # One trailing slash is part of the schema path and is kept.
        ("/x/", "research_tools/x/"),
        # AWS's own OpenAPI example for action groups.
        ("/getWeather/{location}/", "research_tools/getWeather/{location}/"),
        # "/" alone is a valid OpenAPI path.
        ("/", "research_tools/"),
    ],
)
def test_real_schema_paths_are_decided(api_path, action):
    ran: dict = {}
    result, plugin, _ = _call(_api_event(apiPath=api_path), ran=ran)
    assert result == {"ok": True}
    kwargs = plugin.apdp.authorize.await_args.kwargs
    assert kwargs["action"] == f'Action::"{action}"'
    assert kwargs["resource"] == (
        f'Resource::"bedrock://agent/{AGENT}/action/research_tools{api_path}"'
    )


def test_the_action_name_drops_exactly_one_leading_slash():
    assert _action_path("/search") == "search"
    assert _action_path("//search") == "/search"
    assert _action_path("search") == "search"


def test_a_trailing_slash_is_a_different_action():
    """``/getWeather/{location}/`` is listed; the form without the slash
    is not, so it is refused before any session opens."""
    result, plugin, getter = _call(_api_event(apiPath="/getWeather/{location}"))
    assert result["response"]["httpStatusCode"] == 403
    getter.assert_not_called()
    plugin.apdp.authorize.assert_not_awaited()


def test_distinct_schema_paths_give_distinct_action_names():
    paths = ["/", "/x", "/x/", "/getWeather/{location}", "/getWeather/{location}/"]
    names = {_action_path(path) for path in paths}
    assert len(names) == len(paths)
    assert _action_path("/") == ""


# ─── an unreadable authorize answer is an enforcement error ─────────


UNREADABLE_ANSWERS = [
    pytest.param({"decision": "allow", "error": "x"}, id="allow-with-error"),
    pytest.param(["allow"], id="not-an-object"),
    pytest.param({"decision": "deny", "reason": 5}, id="deny-with-non-string-reason"),
]


@pytest.mark.parametrize("answer", UNREADABLE_ANSWERS)
def test_an_unreadable_answer_is_a_failure_with_the_exact_key_set(answer):
    plugin = _plugin()
    plugin.apdp.authorize = AsyncMock(return_value=answer)
    ran: dict = {}
    result, _, _ = _call(_function_event(), plugin=plugin, ran=ran)
    assert "yes" not in ran
    _assert_function_shape(
        result, "FAILURE", FUNCTION_FAILURE_TEXT, "research_tools", "lookup"
    )


@pytest.mark.parametrize("answer", UNREADABLE_ANSWERS)
def test_an_unreadable_answer_keeps_the_api_403(answer):
    """An API-schema event gets the same 403 refusal as before."""
    plugin = _plugin()
    plugin.apdp.authorize = AsyncMock(return_value=answer)
    ran: dict = {}
    result, _, _ = _call(_api_event(), plugin=plugin, ran=ran)
    assert "yes" not in ran
    assert result["response"]["httpStatusCode"] == 403


def test_a_well_formed_deny_with_a_reason_stays_a_reprompt():
    plugin = _plugin()
    plugin.apdp.authorize = AsyncMock(
        return_value={"decision": "Deny", "reason": "no", "details": {}}
    )
    result, _, _ = _call(_function_event(), plugin=plugin)
    _assert_function_shape(result, "REPROMPT", REFUSAL_TEXT, "research_tools", "lookup")
