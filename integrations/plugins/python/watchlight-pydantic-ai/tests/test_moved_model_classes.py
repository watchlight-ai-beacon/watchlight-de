"""Pydantic AI 2.78 defines ``OpenAIChatModel`` and ``OpenAIResponsesModel``
in private submodules of ``pydantic_ai.models.openai`` and re-exports them.
A real ``Agent`` run under the plugin, with each of those classes and a
provider-hosted tool, is decided as before: an allowed tool is decided once
and sent once, a denied one is decided once and never sent. The decisions
are read from the authorize calls and the lineage events the plugin made.

These run on the locked Pydantic AI release and, in the newest-frameworks
CI lane, on the newest release the plugin allows, where the classes are
defined in the private submodules (asserted below)."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Iterator, List, Optional

import httpx
import openai
import pydantic_ai
import pytest
from packaging.version import Version
from pydantic_ai import Agent, WebSearchTool
from pydantic_ai.capabilities import NativeTool
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
from pydantic_ai.providers.openai import OpenAIProvider
from watchlight_core import provider_sdk_gate
from watchlight_core.hosted_tools import HostedToolRefused
from watchlight_core_testing import MockApdpClient

from watchlight_pydantic_ai import WatchlightPydanticAIPlugin

ROOT_UUID = "22222222-2222-4222-8222-aaaaaaaaaaaa"
#: The first Pydantic AI release that defines these classes in private
#: submodules.
MOVED_IN = Version("2.78.0")

CHAT = {
    "id": "chat_1",
    "object": "chat.completion",
    "created": 0,
    "model": "gpt-4o-search-preview",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
}
RESPONSES = {
    "id": "resp_1",
    "object": "response",
    "created_at": 0,
    "model": "gpt-4o",
    "status": "completed",
    "output": [
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "ok", "annotations": []}],
        }
    ],
    "parallel_tool_calls": True,
    "tool_choice": "auto",
    "tools": [],
}
MOVED = {
    OpenAIChatModel: ("gpt-4o-search-preview", CHAT, "web_search_options"),
    OpenAIResponsesModel: ("gpt-4o", RESPONSES, "tools"),
}


@pytest.fixture(autouse=True)
def _one_plugin_and_no_live_run_left() -> Iterator[None]:
    WatchlightPydanticAIPlugin.uninstall_instrumentation()
    yield
    WatchlightPydanticAIPlugin.uninstall_instrumentation()
    assert not provider_sdk_gate.live(), "a governed run leaked its live count"


def _plugin(deny: bool) -> MockApdpClient:
    plugin = WatchlightPydanticAIPlugin(apdp_url="http://localhost")
    apdp = MockApdpClient(default_decision="Allow")
    apdp.known_agents["root-agent"] = ROOT_UUID
    if deny:
        apdp.decisions[("execute", "web_search")] = "Deny"
    plugin.apdp = apdp  # type: ignore[assignment]
    return apdp


def _agent(cls: type, sent: List[Dict[str, Any]]) -> Agent:
    model_name, reply, _ = MOVED[cls]

    async def provider(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content or b"{}"))
        return httpx.Response(200, json=reply)

    client = openai.AsyncOpenAI(
        api_key="test", max_retries=0, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider))
    )
    model = cls(model_name, provider=OpenAIProvider(openai_client=client))
    return Agent(model, name="root-agent", capabilities=[NativeTool(WebSearchTool())])


def _hosted_decisions(apdp: MockApdpClient) -> List[Dict[str, Any]]:
    return [c for c in apdp.authorize_calls if c["resource"] == 'Tool::"web_search"']


def _decision(apdp: MockApdpClient, call: Dict[str, Any]) -> str:
    action = call["action"].split('"')[1]
    resource = call["resource"].split('"')[1]
    return apdp.decisions.get((action, resource), apdp.default_decision)


def _terminal(apdp: MockApdpClient) -> Optional[str]:
    kinds = [e.get("event_type") for e in apdp.published_events]
    assert kinds[0] == "execution_started", kinds
    return kinds[-1]


@pytest.mark.parametrize("cls", list(MOVED), ids=lambda c: c.__name__)
def test_on_the_newest_release_the_class_is_defined_in_a_private_submodule(cls: type) -> None:
    if Version(pydantic_ai.__version__) < MOVED_IN:
        assert cls.__module__ == "pydantic_ai.models.openai"
    else:
        assert cls.__module__.startswith("pydantic_ai.models.openai._"), cls.__module__


@pytest.mark.parametrize("cls", list(MOVED), ids=lambda c: c.__name__)
def test_an_allowed_hosted_tool_of_a_moved_class_is_decided_once_and_sent(cls: type) -> None:
    apdp = _plugin(deny=False)
    sent: List[Dict[str, Any]] = []

    result = asyncio.run(_agent(cls, sent).run("find it"))

    assert result.output == "ok"
    (call,) = _hosted_decisions(apdp)
    assert call["principal"] == f'Agent::"{ROOT_UUID}"'
    assert _decision(apdp, call) == "Allow"
    assert len(sent) == 1 and MOVED[cls][2] in sent[0]
    assert _terminal(apdp) == "execution_completed"


@pytest.mark.parametrize("cls", list(MOVED), ids=lambda c: c.__name__)
def test_a_denied_hosted_tool_of_a_moved_class_is_decided_once_and_never_sent(cls: type) -> None:
    apdp = _plugin(deny=True)
    sent: List[Dict[str, Any]] = []

    with pytest.raises(HostedToolRefused):
        asyncio.run(_agent(cls, sent).run("find it"))

    (call,) = _hosted_decisions(apdp)
    assert call["principal"] == f'Agent::"{ROOT_UUID}"'
    assert _decision(apdp, call) == "Deny"
    assert sent == []
    assert _terminal(apdp) == "execution_failed"
