"""``DRAFT`` runs only when the working draft is the prepared draft.

``DRAFT`` (what the test alias ``TSTALIASID`` routes to) runs the draft
Bedrock last *prepared*, while the definition read is the *working* draft.
So a call that resolves to ``DRAFT`` is refused (``draft_not_prepared``)
unless the agent is ``PREPARED`` and its ``preparedAt`` is at or after the
``updatedAt`` of the agent, of every action group (enabled or not) and of
every knowledge-base association. Every value comes from the reads the
capability check already makes, on every call.
"""

from __future__ import annotations

import datetime
import io
import json
from typing import Any, Dict, List

import pytest
from botocore.awsrequest import AWSResponse
from urllib3.response import HTTPResponse

from watchlight_bedrock import BedrockRequestRefused

from .test_agent_runtime import (  # noqa: F401 - fixtures
    AGENT,
    ALIAS,
    KB,
    T0,
    _agent,
    _alias,
    _definition,
    _groups,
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

LATER = T0 + datetime.timedelta(hours=1)
REFUSED = "draft_not_prepared"


async def _refused(governed: Any, rt: Any) -> BedrockRequestRefused:
    with pytest.raises(BedrockRequestRefused) as refused:
        await _invoke(governed)
    with pytest.raises(AssertionError):
        rt.assert_no_pending_responses()  # invoke_agent was never made
    return refused.value


# ── refused ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_draft_that_is_not_prepared_is_refused(governed, rt, ag, apdp):
    _alias(ag, "DRAFT")
    _definition(ag, "DRAFT", agentStatus="NOT_PREPARED")
    _invoke_ok(rt)

    assert (await _refused(governed, rt)).reason == REFUSED


@pytest.mark.asyncio
async def test_an_agent_changed_after_it_was_prepared_is_refused(governed, rt, ag, apdp):
    _alias(ag, "DRAFT")
    _definition(ag, "DRAFT", updatedAt=LATER)
    _invoke_ok(rt)

    assert (await _refused(governed, rt)).reason == REFUSED


@pytest.mark.parametrize("state", ["ENABLED", "DISABLED"])
@pytest.mark.asyncio
async def test_an_action_group_changed_after_the_agent_was_prepared_is_refused(governed, rt, ag, apdp, state):
    """A disabled group counts too: the prepared draft may still have it
    enabled."""
    _alias(ag, "DRAFT")
    _definition(ag, "DRAFT", groups=[("G1", None, state, LATER)])
    _invoke_ok(rt)

    assert (await _refused(governed, rt)).reason == REFUSED


@pytest.mark.parametrize("state", ["ENABLED", "DISABLED"])
@pytest.mark.asyncio
async def test_a_knowledge_base_association_changed_after_the_agent_was_prepared_is_refused(
    governed, rt, ag, apdp, state
):
    _alias(ag, "DRAFT")
    _definition(ag, "DRAFT", kbs=[(KB, state, LATER)])
    _invoke_ok(rt)

    assert (await _refused(governed, rt)).reason == REFUSED


@pytest.mark.parametrize(
    "prepared_at",
    [None, "2026-10-01T00:00:00Z", datetime.datetime(2026, 10, 1)],
    ids=["missing", "a_string", "a_naive_datetime"],
)
@pytest.mark.asyncio
async def test_a_missing_or_unreadable_prepared_at_is_refused(governed, rt, ag, apdp, prepared_at):
    _alias(ag, "DRAFT")
    _definition(ag, "DRAFT", preparedAt=prepared_at)
    _invoke_ok(rt)

    assert (await _refused(governed, rt)).reason == REFUSED


@pytest.mark.parametrize("where", ["agent", "action_group", "knowledge_base"])
@pytest.mark.asyncio
async def test_an_unreadable_updated_at_is_refused(governed, rt, ag, apdp, where):
    naive = datetime.datetime(2026, 9, 1)
    _alias(ag, "DRAFT")
    _agent(ag, "DRAFT", **({"updatedAt": naive} if where == "agent" else {}))
    _groups(ag, "DRAFT", [("G1", None, "ENABLED", naive if where == "action_group" else T0)])
    _kbs(ag, "DRAFT", [(KB, "ENABLED", naive if where == "knowledge_base" else T0)])
    _invoke_ok(rt)

    assert (await _refused(governed, rt)).reason == REFUSED


@pytest.mark.asyncio
async def test_every_page_of_action_groups_is_compared(governed, rt, ag, apdp):
    """A group on the second page that changed after the agent was
    prepared refuses the call."""
    _alias(ag, "DRAFT")
    _agent(ag, "DRAFT")
    page = {"agentId": AGENT, "agentVersion": "DRAFT"}
    summary = {"actionGroupName": "g", "actionGroupState": "DISABLED"}
    ag.add_response(
        "list_agent_action_groups",
        {"actionGroupSummaries": [{**summary, "actionGroupId": "G1", "updatedAt": T0}], "nextToken": "p2"},
        page,
    )
    ag.add_response(
        "list_agent_action_groups",
        {"actionGroupSummaries": [{**summary, "actionGroupId": "G2", "updatedAt": LATER}]},
        {**page, "nextToken": "p2"},
    )
    _kbs(ag, "DRAFT", [])
    _invoke_ok(rt)

    assert (await _refused(governed, rt)).reason == REFUSED


@pytest.mark.asyncio
async def test_every_page_of_knowledge_bases_is_compared(governed, rt, ag, apdp):
    _alias(ag, "DRAFT")
    _agent(ag, "DRAFT")
    _groups(ag, "DRAFT", [])
    page = {"agentId": AGENT, "agentVersion": "DRAFT"}
    ag.add_response(
        "list_agent_knowledge_bases",
        {
            "agentKnowledgeBaseSummaries": [{"knowledgeBaseId": KB, "knowledgeBaseState": "DISABLED", "updatedAt": T0}],
            "nextToken": "p2",
        },
        page,
    )
    ag.add_response(
        "list_agent_knowledge_bases",
        {
            "agentKnowledgeBaseSummaries": [
                {"knowledgeBaseId": "KB87654321", "knowledgeBaseState": "DISABLED", "updatedAt": LATER}
            ]
        },
        {**page, "nextToken": "p2"},
    )
    _invoke_ok(rt)

    assert (await _refused(governed, rt)).reason == REFUSED


@pytest.mark.asyncio
async def test_a_page_that_cannot_be_read_refuses_the_call(governed, rt, ag, apdp):
    _alias(ag, "DRAFT")
    _agent(ag, "DRAFT")
    page = {"agentId": AGENT, "agentVersion": "DRAFT"}
    ag.add_response(
        "list_agent_action_groups",
        {
            "actionGroupSummaries": [
                {"actionGroupId": "G1", "actionGroupName": "g", "actionGroupState": "DISABLED", "updatedAt": T0}
            ],
            "nextToken": "p2",
        },
        page,
    )
    ag.add_client_error("list_agent_action_groups", service_error_code="ThrottlingException", http_status_code=429)
    _invoke_ok(rt)

    assert (await _refused(governed, rt)).reason == "agent_definition_unreadable"


# ── allowed ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_prepared_at_equal_to_every_updated_at_is_allowed(governed, rt, ag, apdp):
    _alias(ag, "DRAFT")
    _definition(
        ag,
        "DRAFT",
        groups=[("G1", None, "ENABLED", T0), ("G2", None, "DISABLED", T0)],
        kbs=[(KB, "ENABLED", T0)],
        preparedAt=T0,
        updatedAt=T0,
    )
    _invoke_ok(rt)

    await _invoke(governed)
    rt.assert_no_pending_responses()


@pytest.mark.asyncio
async def test_a_prepared_draft_in_step_is_allowed(governed, rt, ag, apdp):
    _alias(ag, "DRAFT")
    _definition(
        ag,
        "DRAFT",
        groups=[("G1", None, "ENABLED"), ("G2", None, "DISABLED")],
        kbs=[(KB, "ENABLED"), ("KB87654321", "DISABLED")],
        preparedAt=LATER,
    )
    _invoke_ok(rt)

    await _invoke(governed)
    rt.assert_no_pending_responses()
    ag.assert_no_pending_responses()


@pytest.mark.asyncio
async def test_a_numbered_version_is_unaffected(governed, rt, ag, apdp):
    """A numbered version is immutable: the working draft's prepared state
    does not decide it (its policy grant does)."""
    _permit(apdp, "3")
    _alias(ag, "3")
    _definition(
        ag,
        "3",
        groups=[("G1", None, "ENABLED", LATER)],
        kbs=[(KB, "ENABLED", LATER)],
        agentStatus="NOT_PREPARED",
        preparedAt=None,
        updatedAt=LATER,
    )
    _invoke_ok(rt)

    await _invoke(governed)
    rt.assert_no_pending_responses()


# ── parsed by the installed botocore ────────────────────────────────


class _Answers:
    """An ``http_session`` answering the definition reads with JSON, so
    botocore parses the timestamps as it does for AWS."""

    def __init__(self, bodies: List[Dict[str, Any]]) -> None:
        self.bodies = list(bodies)

    def send(self, request: Any) -> AWSResponse:
        data = json.dumps(self.bodies.pop(0)).encode()
        raw = HTTPResponse(body=io.BytesIO(data), preload_content=False, status=200)
        return AWSResponse(request.url, 200, {"content-type": "application/json"}, raw)

    def close(self) -> None:
        pass


def _wire_definition(group_updated: str) -> List[Dict[str, Any]]:
    agent = {
        "agentId": AGENT,
        "agentName": "research",
        "agentArn": f"arn:aws:bedrock:us-east-1:111122223333:agent/{AGENT}",
        "agentVersion": "DRAFT",
        "agentStatus": "PREPARED",
        "idleSessionTTLInSeconds": 600,
        "agentResourceRoleArn": "arn:aws:iam::111122223333:role/agent",
        "createdAt": "2026-10-01T00:00:00Z",
        "updatedAt": "2026-10-01T00:00:00Z",
        "preparedAt": "2026-10-01T01:00:00Z",
        "agentCollaboration": "DISABLED",
    }
    return [
        {"agentAlias": {"agentId": AGENT, "agentAliasId": ALIAS, "routingConfiguration": [{"agentVersion": "DRAFT"}]}},
        {"agent": agent},
        {
            "actionGroupSummaries": [
                {"actionGroupId": "G1", "actionGroupName": "g", "actionGroupState": "DISABLED",
                 "updatedAt": group_updated}
            ]
        },
        {"agentKnowledgeBaseSummaries": []},
    ]


@pytest.mark.parametrize(
    "group_updated, allowed",
    [("2026-10-01T00:30:00Z", True), ("2026-10-01T01:00:00Z", True), ("2026-10-01T01:00:01Z", False)],
    ids=["before", "equal", "after"],
)
@pytest.mark.asyncio
async def test_timestamps_parsed_by_botocore_are_compared(handle, rt_client, rt, group_updated, allowed):
    """The definition is answered as JSON and parsed by the installed
    botocore (at the floor, 1.35.74, too), which yields timezone-aware
    datetimes."""
    import boto3
    from botocore import UNSIGNED
    from botocore.config import Config

    agents = boto3.client("bedrock-agent", region_name="us-east-1", config=Config(signature_version=UNSIGNED))
    agents._endpoint.http_session = _Answers(_wire_definition(group_updated))
    governed = handle.bedrock_agent_runtime(rt_client, agent_client=agents, authorize_timeout_seconds=0.5)
    _invoke_ok(rt)

    if allowed:
        await _invoke(governed)
        rt.assert_no_pending_responses()
    else:
        with pytest.raises(BedrockRequestRefused) as refused:
            await _invoke(governed)
        assert refused.value.reason == REFUSED
