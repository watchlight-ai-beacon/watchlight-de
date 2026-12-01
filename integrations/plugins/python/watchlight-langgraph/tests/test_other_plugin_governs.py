"""While another LangChain-governing Watchlight plugin has a run live,
``start_run`` and ``adopt_run`` refuse with ``OtherPluginGoverns`` before
anything is sent or registered; a run of the other plugin that has ended
does not block."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import Any, List

import httpx
import pytest

from watchlight_core import ApdpClient, PluginCredential, RunGrant, _wire
from watchlight_core import langchain_tool_backstop as backstop
from watchlight_langgraph import OtherPluginGoverns, WatchlightLangGraphPlugin
from watchlight_langgraph import tool_gate

OTHER = "other-langchain-plugin"
AGENT = "5a952498-72e6-48d9-b3f5-7701b1e52aea"


@pytest.fixture
def other_runs(monkeypatch) -> List[Any]:
    runs: List[Any] = []
    sources = {k: list(v) for k, v in backstop._owner_sources.items()}  # noqa: SLF001
    sources[OTHER] = [lambda: list(runs)]
    monkeypatch.setattr(backstop, "_owner_sources", sources)
    monkeypatch.setattr(backstop, "_owner_pending", {})
    return runs


def _recording_client(credential: Any, seen: list) -> ApdpClient:
    client = ApdpClient("https://apdp.test", credential=credential)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    client._probed = True
    client._client = httpx.AsyncClient(
        base_url="https://apdp.test",
        headers=client._build_auth_headers(),
        transport=httpx.MockTransport(handler),
    )
    return client


def _grant() -> RunGrant:
    body = {"sid": "ses_1", "aid": AGENT, "iat": 1, "exp": 2**40, "eid": "exec_1", "tid": "t"}
    raw = base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode()
    return RunGrant(session_token=f"sst_{raw}.c2ln", root_run_handle_id="h1")


def _live_count() -> int:
    return len(tool_gate._live_handles())  # noqa: SLF001


@pytest.mark.asyncio
async def test_start_run_is_refused_and_sends_nothing(other_runs):
    other_runs.append(SimpleNamespace(state=SimpleNamespace(value="active")))
    seen: list = []
    credential = PluginCredential.new(
        bearer_token=f"{_wire.PLUGIN_CREDENTIAL_PREFIX}{'a' * 40}", tenant_id="acme"
    )
    plugin = WatchlightLangGraphPlugin(governance=_recording_client(credential, seen), log_decisions=False)
    before = _live_count()
    with pytest.raises(OtherPluginGoverns) as err:
        await plugin.start_run(agent_slug="research-agent")
    assert err.value.owner == tool_gate.OWNER
    assert err.value.governing == OTHER
    assert seen == [], "no request may be sent for a refused run"
    assert _live_count() == before, "a refused run is never registered"


@pytest.mark.asyncio
async def test_adopt_run_is_refused_too(other_runs):
    other_runs.append(SimpleNamespace(state=SimpleNamespace(value="active")))
    grant = _grant()
    seen: list = []
    plugin = WatchlightLangGraphPlugin(governance=_recording_client(grant.credential(), seen), log_decisions=False)
    before = _live_count()
    with pytest.raises(OtherPluginGoverns):
        await plugin.adopt_run(grant)
    assert seen == []
    assert _live_count() == before


@pytest.mark.parametrize("state", ["active", "quarantined", None])
def test_a_run_that_has_not_ended_blocks(other_runs, state):
    other_runs.append(SimpleNamespace(state=SimpleNamespace(value=state)) if state else object())
    with pytest.raises(OtherPluginGoverns):
        backstop.refuse_other_owner(tool_gate.OWNER)


@pytest.mark.parametrize("state", ["completed", "severed"])
def test_a_run_that_has_ended_does_not_block(other_runs, state):
    other_runs.append(SimpleNamespace(state=SimpleNamespace(value=state)))
    backstop.refuse_other_owner(tool_gate.OWNER)


def test_a_source_that_fails_refuses_and_says_so(monkeypatch, caplog):
    def broken() -> list:
        raise RuntimeError("cannot list")

    monkeypatch.setattr(backstop, "_owner_sources", {OTHER: [broken]})
    monkeypatch.setattr(backstop, "_owner_pending", {})
    with pytest.raises(OtherPluginGoverns) as err:
        backstop.refuse_other_owner(tool_gate.OWNER)
    assert "could not tell" in str(err.value)
    assert any("RuntimeError" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_an_adopted_run_is_seen_by_the_other_plugin_before_it_is_entered(monkeypatch):
    # A fresh process whose first langgraph call is adopt_run: the adopted
    # run is listed for the rule at once, not only when it is entered.
    monkeypatch.setattr(backstop, "_owner_sources", {})
    monkeypatch.setattr(backstop, "_owner_pending", {})
    grant = _grant()
    plugin = WatchlightLangGraphPlugin(governance=_manifest_client(grant.credential()), log_decisions=False)
    handle = await plugin.adopt_run(grant)
    try:
        with pytest.raises(OtherPluginGoverns) as err:
            backstop.refuse_other_owner(OTHER)
        assert err.value.governing == tool_gate.OWNER
    finally:
        await handle.complete()
    backstop.refuse_other_owner(OTHER)


def _manifest_client(credential: Any) -> ApdpClient:
    client = ApdpClient("https://apdp.test", credential=credential)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/constraints/manifest":
            return httpx.Response(200, json={"manifest": {"agent_id": AGENT}})
        return httpx.Response(200, json={})

    client._probed = True
    client._client = httpx.AsyncClient(
        base_url="https://apdp.test",
        headers=client._build_auth_headers(),
        transport=httpx.MockTransport(handler),
    )
    return client
