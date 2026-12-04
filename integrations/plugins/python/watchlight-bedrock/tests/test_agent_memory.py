"""Agent memory is refused (``memory_unsupported``).

Bedrock agent memory stores content that crosses sessions, which the
plugin cannot scope to a run. So an agent version whose definition enables
memory (``memoryConfiguration.enabledMemoryTypes`` not empty) is refused,
on ``DRAFT`` and on a numbered version, and so is a call that passes
``memoryId``. Memory not configured is allowed.
"""

from __future__ import annotations

from typing import Any

import pytest

from watchlight_bedrock import BedrockRequestRefused
from watchlight_bedrock.agent_runtime import _refuse_memory

from .test_agent_runtime import (  # noqa: F401 - fixtures
    AGENT,
    ALIAS,
    _agent,
    _alias,
    _definition,
    _invoke,
    _invoke_ok,
    _permit,
    ag,
    agent_client,
    apdp,
    governed,
    handle,
    rt,
    rt_client,
)

REFUSED = "memory_unsupported"
MEMORY_ON = {"enabledMemoryTypes": ["SESSION_SUMMARY"], "storageDays": 30}


def _invoke_agent_was_not_made(rt: Any) -> None:
    # The queued answer is still there, and the call was never built.
    with pytest.raises(AssertionError):
        rt.assert_no_pending_responses()
    assert "InvokeAgent" not in rt._params


async def _refused(governed: Any, rt: Any, **extra: Any) -> BedrockRequestRefused:
    _invoke_ok(rt)
    with pytest.raises(BedrockRequestRefused) as refused:
        await _invoke(governed, **extra)
    _invoke_agent_was_not_made(rt)
    return refused.value


# ── the definition ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_draft_with_memory_enabled_is_refused(governed, rt, ag, apdp):
    _alias(ag, "DRAFT")
    _agent(ag, "DRAFT", memoryConfiguration=MEMORY_ON)
    refused = await _refused(governed, rt)
    assert refused.reason == REFUSED
    assert apdp.authorize_calls == []


@pytest.mark.asyncio
async def test_a_numbered_version_with_memory_enabled_is_refused(governed, rt, ag, apdp):
    _permit(apdp, "3")
    _alias(ag, "3")
    _agent(ag, "3", memoryConfiguration=MEMORY_ON)
    refused = await _refused(governed, rt)
    assert refused.reason == REFUSED
    assert apdp.authorize_calls == []


@pytest.mark.asyncio
async def test_an_agent_without_memory_is_allowed(governed, rt, ag, apdp):
    _alias(ag, "DRAFT")
    _definition(ag, "DRAFT")
    _invoke_ok(rt)
    await _invoke(governed)
    rt.assert_no_pending_responses()


@pytest.mark.asyncio
async def test_a_numbered_version_without_memory_is_allowed(governed, rt, ag, apdp):
    _permit(apdp, "3")
    _alias(ag, "3")
    _definition(ag, "3")
    _invoke_ok(rt)
    await _invoke(governed)
    rt.assert_no_pending_responses()


@pytest.mark.asyncio
async def test_memory_enabled_on_draft_after_an_allowed_call_is_refused(governed, rt, ag, apdp):
    """DRAFT is read on every call, so enabling memory after an allowed
    call is seen by the next one."""
    _alias(ag, "DRAFT")
    _definition(ag, "DRAFT")
    _invoke_ok(rt)
    await _invoke(governed)
    rt.assert_no_pending_responses()
    rt._params.clear()

    _alias(ag, "DRAFT")
    _agent(ag, "DRAFT", memoryConfiguration=MEMORY_ON)
    refused = await _refused(governed, rt)
    assert refused.reason == REFUSED


@pytest.mark.parametrize(
    "source",
    [
        pytest.param({}, id="absent"),
        pytest.param({"memoryConfiguration": {"enabledMemoryTypes": []}}, id="empty-list"),
        pytest.param({"memoryConfiguration": {"enabledMemoryTypes": ()}}, id="empty-tuple"),
    ],
)
def test_memory_not_enabled_passes(source):
    _refuse_memory(source)


@pytest.mark.parametrize(
    "source",
    [
        pytest.param({"memoryConfiguration": MEMORY_ON}, id="enabled"),
        pytest.param({"memoryConfiguration": None}, id="null"),
        pytest.param({"memoryConfiguration": "SESSION_SUMMARY"}, id="not-a-mapping"),
        pytest.param({"memoryConfiguration": {}}, id="no-enabled-types"),
        pytest.param({"memoryConfiguration": {"enabledMemoryTypes": None}}, id="types-null"),
        pytest.param({"memoryConfiguration": {"enabledMemoryTypes": "SESSION_SUMMARY"}},
                     id="types-not-a-list"),
    ],
)
def test_memory_enabled_or_unreadable_is_refused(source):
    with pytest.raises(BedrockRequestRefused) as refused:
        _refuse_memory(source)
    assert refused.value.reason == REFUSED


# ── the call ────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("memory_id", ["user-123", "", None])
async def test_a_call_with_memory_id_is_refused_before_any_read(governed, rt, ag, apdp, memory_id):
    # Nothing is stubbed on the bedrock-agent client: a read would fail
    # with a Stubber error instead of memory_unsupported.
    refused = await _refused(governed, rt, memoryId=memory_id)
    assert refused.reason == REFUSED
    assert apdp.authorize_calls == []
    ag.assert_no_pending_responses()


@pytest.mark.asyncio
async def test_a_collaborator_call_with_memory_id_is_refused(governed, rt, ag, apdp):
    _invoke_ok(rt)
    with pytest.raises(BedrockRequestRefused) as refused:
        await governed.invoke_agent(
            collaborator=True, agentId=AGENT, agentAliasId=ALIAS, sessionId="s1",
            inputText="go", memoryId="user-123",
        )
    assert refused.value.reason == REFUSED
    _invoke_agent_was_not_made(rt)
