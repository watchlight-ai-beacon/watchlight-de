"""Return of control is refused (``return_control_unsupported``).

An action group whose executor is ``customControl`` (``RETURN_CONTROL``)
hands the tool call back to the caller's code, which this plugin does not
govern yet. So an agent version with such an enabled group, or an inline
request with such a group, is refused before anything is decided or sent,
and a ``returnControl`` event in the response stream ends the run.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from botocore.stub import Stubber

from watchlight_bedrock import BedrockRequestRefused
from watchlight_bedrock.agent_runtime import _refuse_return_control

from .test_agent_runtime import (  # noqa: F401 - fixtures
    AGENT,
    ALIAS,
    T0,
    _agent,
    _alias,
    _definition,
    _inline,
    _inline_ok,
    _invoke,
    _invoke_ok,
    _kbs,
    _permit,
    ag,
    agent_client,
    apdp,
    governed,
    handle,
    rt,
    rt_client,
)

REFUSED = "return_control_unsupported"
LAMBDA_ARN = "arn:aws:lambda:us-east-1:111122223333:function:tools"
RETURN_CONTROL = {"customControl": "RETURN_CONTROL"}
LAMBDA = {"lambda": LAMBDA_ARN}


def _group(ag: Stubber, version: str, executor: dict, state: str = "ENABLED") -> None:
    """One action group with ``executor``, read in full when enabled."""
    ag.add_response(
        "list_agent_action_groups",
        {"actionGroupSummaries": [
            {"actionGroupId": "GROUP12345", "actionGroupName": "tools", "actionGroupState": state, "updatedAt": T0}
        ]},
        {"agentId": AGENT, "agentVersion": version},
    )
    if state != "ENABLED":
        return
    ag.add_response(
        "get_agent_action_group",
        {"agentActionGroup": {
            "agentId": AGENT, "agentVersion": version, "actionGroupId": "GROUP12345",
            "actionGroupName": "tools", "createdAt": T0, "updatedAt": T0,
            "actionGroupState": state, "actionGroupExecutor": executor,
        }},
        {"agentId": AGENT, "agentVersion": version, "actionGroupId": "GROUP12345"},
    )


def _not_sent(rt: Any, op: str = "InvokeAgent") -> None:
    with pytest.raises(AssertionError):
        rt.assert_no_pending_responses()
    assert op not in rt._params


# ── the definition ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_numbered_version_with_return_control_is_refused_and_read_again(governed, rt, ag, apdp):
    _permit(apdp, "3")
    for _ in range(2):
        _alias(ag, "3")
        _agent(ag, "3")
        _group(ag, "3", RETURN_CONTROL)
        _invoke_ok(rt)
        with pytest.raises(BedrockRequestRefused) as refused:
            await _invoke(governed)
        assert refused.value.reason == REFUSED
        _not_sent(rt)
        rt._queue.clear()
    # Not cached: the second call read the definition again.
    ag.assert_no_pending_responses()
    assert apdp.authorize_calls == []


@pytest.mark.asyncio
async def test_a_draft_with_return_control_is_refused(governed, rt, ag, apdp):
    _alias(ag, "DRAFT")
    _agent(ag, "DRAFT")
    _group(ag, "DRAFT", RETURN_CONTROL)
    _invoke_ok(rt)
    with pytest.raises(BedrockRequestRefused) as refused:
        await _invoke(governed)
    assert refused.value.reason == REFUSED
    _not_sent(rt)
    assert apdp.authorize_calls == []


@pytest.mark.asyncio
async def test_a_disabled_return_control_group_is_allowed(governed, rt, ag, apdp):
    _alias(ag, "DRAFT")
    _agent(ag, "DRAFT")
    _group(ag, "DRAFT", RETURN_CONTROL, state="DISABLED")
    _kbs(ag, "DRAFT", [])
    _invoke_ok(rt)
    await _invoke(governed)
    rt.assert_no_pending_responses()


@pytest.mark.asyncio
async def test_a_lambda_group_is_unaffected(governed, rt, ag, apdp):
    _permit(apdp, "3")
    _alias(ag, "3")
    _agent(ag, "3")
    _group(ag, "3", LAMBDA)
    _kbs(ag, "3", [])
    _invoke_ok(rt)
    await _invoke(governed)
    rt.assert_no_pending_responses()


@pytest.mark.parametrize(
    "group",
    [
        pytest.param({"actionGroupExecutor": RETURN_CONTROL}, id="return-control"),
        pytest.param({"actionGroupExecutor": {"customControl": "SOMETHING_NEW"}}, id="unknown-value"),
        pytest.param({"actionGroupExecutor": {"customControl": None}}, id="null-value"),
        pytest.param({"actionGroupExecutor": {"customControl": "", "lambda": LAMBDA_ARN}}, id="both-members"),
    ],
)
def test_any_custom_control_is_refused(group):
    with pytest.raises(BedrockRequestRefused) as refused:
        _refuse_return_control(group)
    assert refused.value.reason == REFUSED


@pytest.mark.parametrize("executor", ["RETURN_CONTROL", ["customControl"], 1])
def test_an_executor_that_is_not_a_mapping_is_malformed(executor):
    with pytest.raises(BedrockRequestRefused) as refused:
        _refuse_return_control({"actionGroupExecutor": executor})
    assert refused.value.reason == "malformed"


@pytest.mark.parametrize(
    "group",
    [
        pytest.param({}, id="no-executor"),
        pytest.param({"actionGroupExecutor": None}, id="null-executor"),
        pytest.param({"actionGroupExecutor": LAMBDA}, id="lambda"),
        pytest.param({"parentActionSignature": "AMAZON.CodeInterpreter"}, id="hosted"),
    ],
)
def test_groups_without_custom_control_pass(group):
    _refuse_return_control(group)


@pytest.mark.asyncio
async def test_an_unknown_custom_control_value_on_a_read_definition_is_refused(governed, rt, ag, apdp):
    # The model's enum has one value; a value it does not know is refused too.
    _alias(ag, "DRAFT")
    _agent(ag, "DRAFT")
    _group(ag, "DRAFT", {"customControl": "SOMETHING_NEW"})
    _invoke_ok(rt)
    with pytest.raises(BedrockRequestRefused) as refused:
        await _invoke(governed)
    assert refused.value.reason == REFUSED
    _not_sent(rt)


# ── inline ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("executor", [RETURN_CONTROL, {"customControl": "SOMETHING_NEW"}])
async def test_an_inline_request_with_return_control_is_refused_with_nothing_sent(governed, rt, apdp, executor):
    _inline_ok(rt)
    with pytest.raises(BedrockRequestRefused) as refused:
        await _inline(governed, actionGroups=[
            {"actionGroupName": "ci", "parentActionGroupSignature": "AMAZON.CodeInterpreter"},
            {"actionGroupName": "rc", "actionGroupExecutor": executor,
             "functionSchema": {"functions": [{"name": "f"}]}},
        ])
    assert refused.value.reason == REFUSED
    _not_sent(rt, "InvokeInlineAgent")
    assert apdp.authorize_calls == []


@pytest.mark.asyncio
async def test_an_inline_lambda_group_is_unaffected(governed, rt, apdp):
    _inline_ok(rt)
    await _inline(governed, actionGroups=[
        {"actionGroupName": "tools", "actionGroupExecutor": LAMBDA,
         "functionSchema": {"functions": [{"name": "f"}]}},
    ])
    rt.assert_no_pending_responses()


# ── the response stream ─────────────────────────────────────────────


def _chunk(text: str) -> dict:
    return {"chunk": {"bytes": text.encode()}}


RETURN_EVENT = {"returnControl": {"invocationId": "i1", "invocationInputs": []}}


async def _read_until_refused(response: Any) -> list:
    seen = []
    with pytest.raises(BedrockRequestRefused) as refused:
        for event in response["completion"]:
            seen.append(event)
    assert refused.value.reason == REFUSED
    return seen


async def _run_ended(handle: Any) -> None:
    await asyncio.sleep(0)  # the run is ended on its own loop
    await asyncio.sleep(0)
    assert handle._completed is True
    assert "execution_failed" in handle._execution_lifecycle_emitted


@pytest.mark.asyncio
async def test_a_return_control_event_is_withheld_and_ends_the_run(governed, rt, ag, apdp, handle):
    _alias(ag, "DRAFT")
    _definition(ag, "DRAFT")
    rt.add_response(
        "invoke_agent",
        {"completion": [_chunk("a"), RETURN_EVENT, _chunk("b")], "contentType": "application/json",
         "sessionId": "s1"},
    )
    response = await _invoke(governed)
    assert await _read_until_refused(response) == [_chunk("a")]
    await _run_ended(handle)

    _alias(ag, "DRAFT")
    _invoke_ok(rt)
    with pytest.raises(BedrockRequestRefused) as again:
        await _invoke(governed)
    assert again.value.reason == REFUSED


@pytest.mark.asyncio
async def test_a_return_control_event_on_an_inline_agent_is_withheld_and_ends_the_run(governed, rt, apdp, handle):
    rt.add_response(
        "invoke_inline_agent",
        {"completion": [_chunk("a"), RETURN_EVENT, _chunk("b")], "contentType": "application/json",
         "sessionId": "s1"},
    )
    response = await _inline(governed)
    assert await _read_until_refused(response) == [_chunk("a")]
    await _run_ended(handle)

    _inline_ok(rt)
    with pytest.raises(BedrockRequestRefused) as again:
        await _inline(governed)
    assert again.value.reason == REFUSED


@pytest.mark.asyncio
async def test_an_inline_stream_without_return_control_is_passed_through(governed, rt, apdp, handle):
    events = [_chunk("a"), _chunk("b")]
    rt.add_response(
        "invoke_inline_agent", {"completion": events, "contentType": "application/json", "sessionId": "s1"}
    )
    response = await _inline(governed)
    assert list(response["completion"]) == events
    assert handle._completed is False


# ── a trace that shows an action-group invocation ───────────────────
#
# Bedrock reports the tool request in the trace before it sends the
# ``returnControl`` event. A trace whose action-group invocation does not
# run as a Lambda is withheld and ends the run the same way.


def _trace(execution: Any, container: str = "orchestrationTrace") -> dict:
    action = {"actionGroupName": "tools", "function": "f", "invocationId": "i1"}
    if execution is not None:
        action["executionType"] = execution
    return {"trace": {
        "agentId": AGENT, "agentAliasId": ALIAS, "sessionId": "s1",
        "trace": {container: {"invocationInput": {"traceId": "t1", "actionGroupInvocationInput": action}}},
    }}


@pytest.mark.asyncio
@pytest.mark.parametrize("container", ["orchestrationTrace", "routingClassifierTrace"])
async def test_a_return_control_trace_is_withheld_and_ends_the_run(governed, rt, ag, apdp, handle, container):
    _alias(ag, "DRAFT")
    _definition(ag, "DRAFT")
    rt.add_response(
        "invoke_agent",
        {"completion": [_chunk("a"), _trace("RETURN_CONTROL", container), _chunk("b")],
         "contentType": "application/json", "sessionId": "s1"},
    )
    response = await _invoke(governed)
    assert await _read_until_refused(response) == [_chunk("a")]
    await _run_ended(handle)

    _alias(ag, "DRAFT")
    _invoke_ok(rt)
    with pytest.raises(BedrockRequestRefused) as again:
        await _invoke(governed)
    assert again.value.reason == REFUSED


@pytest.mark.asyncio
async def test_a_return_control_trace_on_an_inline_agent_is_withheld_and_ends_the_run(governed, rt, apdp, handle):
    rt.add_response(
        "invoke_inline_agent",
        {"completion": [_chunk("a"), _trace("RETURN_CONTROL"), _chunk("b")],
         "contentType": "application/json", "sessionId": "s1"},
    )
    response = await _inline(governed)
    assert await _read_until_refused(response) == [_chunk("a")]
    await _run_ended(handle)

    _inline_ok(rt)
    with pytest.raises(BedrockRequestRefused) as again:
        await _inline(governed)
    assert again.value.reason == REFUSED


@pytest.mark.asyncio
@pytest.mark.parametrize("execution", ["SOMETHING_NEW", "lambda", "", None])
async def test_an_unknown_or_missing_execution_type_ends_the_run(governed, rt, apdp, handle, execution):
    rt.add_response(
        "invoke_inline_agent",
        {"completion": [_chunk("a"), _trace(execution)], "contentType": "application/json", "sessionId": "s1"},
    )
    response = await _inline(governed)
    assert await _read_until_refused(response) == [_chunk("a")]
    await _run_ended(handle)


@pytest.mark.asyncio
@pytest.mark.parametrize("container", ["orchestrationTrace", "routingClassifierTrace"])
async def test_a_lambda_trace_is_passed_through(governed, rt, ag, apdp, handle, container):
    events = [_chunk("a"), _trace("LAMBDA", container), _chunk("b")]
    _alias(ag, "DRAFT")
    _definition(ag, "DRAFT")
    rt.add_response("invoke_agent", {"completion": events, "contentType": "application/json", "sessionId": "s1"})
    response = await _invoke(governed)
    assert list(response["completion"]) == events
    assert handle._completed is False

    rt.add_response("invoke_inline_agent", {"completion": events, "contentType": "application/json", "sessionId": "s1"})
    response = await _inline(governed)
    assert list(response["completion"]) == events
    assert handle._completed is False


# ── a call that answers a return of control ─────────────────────────


RESULTS = [{"functionResult": {"actionGroup": "tools", "function": "f", "responseBody": {"TEXT": {"body": "ok"}}}}]
ANSWERS = [
    {"returnControlInvocationResults": RESULTS},
    {"invocationId": "i1"},
    {"invocationId": "i1", "returnControlInvocationResults": RESULTS},
    # A user confirmation answer.
    {"invocationId": "i1", "returnControlInvocationResults": [
        {"functionResult": {"actionGroup": "tools", "function": "f", "confirmationState": "CONFIRM"}},
    ]},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ANSWERS)
async def test_invoke_agent_answering_a_return_of_control_is_refused_with_nothing_sent(governed, rt, ag, apdp, state):
    _invoke_ok(rt)
    with pytest.raises(BedrockRequestRefused) as refused:
        await _invoke(governed, sessionState={"sessionAttributes": {"k": "v"}, **state})
    assert refused.value.reason == REFUSED
    _not_sent(rt)
    ag.assert_no_pending_responses()
    assert apdp.authorize_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ANSWERS)
async def test_an_inline_call_answering_a_return_of_control_is_refused_with_nothing_sent(governed, rt, apdp, state):
    _inline_ok(rt)
    with pytest.raises(BedrockRequestRefused) as refused:
        await _inline(governed, inlineSessionState=state, actionGroups=[
            {"actionGroupName": "ci", "parentActionGroupSignature": "AMAZON.CodeInterpreter"},
        ])
    assert refused.value.reason == REFUSED
    _not_sent(rt, "InvokeInlineAgent")
    assert apdp.authorize_calls == []


# ── user confirmation ───────────────────────────────────────────────
#
# An action with user confirmation enabled (``requireConfirmation`` or
# ``x-requireConfirmation``) returns control for the confirmation, even in
# a Lambda action group. In 0.4.0 that ends the run, and the answer is
# refused.


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["USER_CONFIRMATION", "USER_CONFIRMATION_AND_RESULT"])
async def test_a_user_confirmation_on_a_lambda_group_ends_the_run_and_its_answer_is_refused(
    governed, rt, ag, apdp, handle, kind
):
    _permit(apdp, "3")
    _alias(ag, "3")
    _agent(ag, "3")
    _group(ag, "3", LAMBDA)
    _kbs(ag, "3", [])
    confirmation = {"returnControl": {"invocationId": "i1", "invocationInputs": [
        {"functionInvocationInput": {"actionGroup": "tools", "function": "f", "actionInvocationType": kind}},
    ]}}
    rt.add_response(
        "invoke_agent",
        {"completion": [_chunk("a"), confirmation, _chunk("b")], "contentType": "application/json",
         "sessionId": "s1"},
    )
    response = await _invoke(governed)
    assert await _read_until_refused(response) == [_chunk("a")]
    await _run_ended(handle)

    rt._params.clear()
    _invoke_ok(rt)
    answer = {"invocationId": "i1", "returnControlInvocationResults": [
        {"functionResult": {"actionGroup": "tools", "function": "f", "confirmationState": "CONFIRM"}},
    ]}
    with pytest.raises(BedrockRequestRefused) as refused:
        await _invoke(governed, sessionState=answer)
    assert refused.value.reason == REFUSED
    _not_sent(rt)
