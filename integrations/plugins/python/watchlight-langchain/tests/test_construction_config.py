"""What the plugin requires when it is built: a backend named in code or in
the environment, and an intent-enforcement mode it knows. A configuration it
cannot read raises before any agent is built and before anything is
contacted. Also: the greenfield ``declare_intent`` tool has a name the
providers accept, and on the Developer Edition engine a tool call is decided
by the policies whether or not an intent was declared."""

from __future__ import annotations

import re
from typing import Any, List

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from watchlight_core import (
    DECLARE_INTENT_PROVIDER_TOOL_NAME,
    ApdpClient,
    GovernanceUnavailable,
    InProcessClient,
    WatchlightContractError,
)
from watchlight_langchain import BackendNotConfigured, WatchlightLangChainPlugin, create_governed_agent
from watchlight_langchain.middleware import WatchlightGateMiddleware
from watchlight_langchain.plugin import NO_BACKEND_MESSAGE

from _scripted import PROMPT, SCRIPTED_CHAT_MODEL, call, scripted
from conftest import ROOT_SLUG

#: The tool-name rule of the Anthropic and OpenAI tool lists.
PROVIDER_TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

ran: List[str] = []


@tool
def lookup(q: str) -> str:
    """Look something up."""
    ran.append("lookup")
    return "found"


@pytest.fixture(autouse=True)
def _clear() -> None:
    ran.clear()


def _in_process(tmp_path: Any, *policies: str) -> InProcessClient:
    return InProcessClient(
        [{"name": f"p{i}", "code": code} for i, code in enumerate(policies)],
        audit_path=str(tmp_path / "audit.jsonl"),
    )


# ─── A backend is required ───────────────────────────────────────────


def _refuses_with_no_backend(**kwargs: Any) -> str:
    with pytest.raises(BackendNotConfigured) as err:
        WatchlightLangChainPlugin(**kwargs)
    # A configuration error, never a governance outage: no run exists, so
    # nothing reads it as a halt.
    assert isinstance(err.value, ValueError) and isinstance(err.value, WatchlightContractError)
    assert not isinstance(err.value, GovernanceUnavailable)
    assert str(err.value) == NO_BACKEND_MESSAGE
    return str(err.value)


def test_no_backend_is_refused_naming_both_editions():
    message = _refuses_with_no_backend()
    assert "InProcessClient" in message
    assert "governance=" in message
    assert "WATCHLIGHT_APDP_URL" in message
    assert "apdp_url=" in message


@pytest.mark.parametrize("url", ["", "   "])
def test_a_blank_server_url_is_refused(url):
    _refuses_with_no_backend(apdp_url=url)


def test_a_blank_server_url_in_the_environment_is_refused(monkeypatch):
    monkeypatch.setenv("WATCHLIGHT_APDP_URL", "  ")
    _refuses_with_no_backend()


def test_a_credential_alone_is_not_a_backend(monkeypatch):
    """A plugin credential with no server URL names no server: the plugin
    refuses rather than send it to a default address."""
    monkeypatch.setenv("WATCHLIGHT_PLUGIN_TOKEN", "not-a-real-token")
    monkeypatch.setenv("WATCHLIGHT_TENANT_ID", "acme")
    _refuses_with_no_backend()


def test_no_backend_is_refused_before_anything_is_built(monkeypatch):
    built: List[Any] = []
    monkeypatch.setattr(
        "watchlight_langchain.plugin.ApdpClient",
        lambda *a, **k: built.append((a, k)),
    )
    _refuses_with_no_backend()
    assert built == []


def test_the_developer_edition_backend_is_used_as_given(tmp_path):
    backend = _in_process(tmp_path)
    plugin = WatchlightLangChainPlugin(governance=backend)
    assert plugin.apdp is backend


def test_an_explicit_server_url_builds_the_enterprise_client():
    plugin = WatchlightLangChainPlugin(apdp_url="https://apdp.example.test")
    assert isinstance(plugin.apdp, ApdpClient)
    assert plugin.apdp._base_url == "https://apdp.example.test"


def test_the_server_url_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("WATCHLIGHT_APDP_URL", "https://apdp.example.test")
    plugin = WatchlightLangChainPlugin()
    assert isinstance(plugin.apdp, ApdpClient)
    assert plugin.apdp._base_url == "https://apdp.example.test"


def test_an_explicit_server_url_wins_over_the_environment(monkeypatch):
    monkeypatch.setenv("WATCHLIGHT_APDP_URL", "https://env.example.test")
    plugin = WatchlightLangChainPlugin(apdp_url="https://arg.example.test")
    assert plugin.apdp._base_url == "https://arg.example.test"


def test_from_env_still_requires_the_server_url():
    with pytest.raises(BackendNotConfigured, match="WATCHLIGHT_APDP_URL") as err:
        WatchlightLangChainPlugin.from_env()
    assert not isinstance(err.value, GovernanceUnavailable)


# ─── The intent-enforcement mode must be one the plugin knows ───────


@pytest.mark.parametrize("mode", ["greenfeild", "brownfeild", "strict", "", "  ", "green field"])
def test_an_unknown_mode_argument_is_refused(tmp_path, mode):
    with pytest.raises(ValueError) as err:
        WatchlightLangChainPlugin(governance=_in_process(tmp_path), intent_enforcement_mode=mode)
    assert "'brownfield' or 'greenfield'" in str(err.value)


@pytest.mark.parametrize("mode", ["greenfeild", "Strict"])
def test_an_unknown_mode_in_the_environment_is_refused(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("WATCHLIGHT_INTENT_ENFORCEMENT_MODE", mode)
    with pytest.raises(ValueError) as err:
        WatchlightLangChainPlugin(governance=_in_process(tmp_path))
    message = str(err.value)
    assert "WATCHLIGHT_INTENT_ENFORCEMENT_MODE" in message
    assert "'brownfield' or 'greenfield'" in message
    assert mode not in message


@pytest.mark.parametrize(
    ("mode", "expected"),
    [(None, "brownfield"), ("brownfield", "brownfield"), ("greenfield", "greenfield"), (" GreenField ", "greenfield")],
)
def test_a_known_mode_is_accepted(tmp_path, mode, expected):
    plugin = WatchlightLangChainPlugin(governance=_in_process(tmp_path), intent_enforcement_mode=mode)
    assert plugin.intent_enforcement_mode == expected


# ─── The declare_intent tool name ────────────────────────────────────


def test_the_declare_intent_tool_name_is_accepted_by_providers(tmp_path):
    from langchain_core.utils.function_calling import convert_to_openai_tool

    plugin = WatchlightLangChainPlugin(governance=_in_process(tmp_path), intent_enforcement_mode="greenfield")
    (declare,) = WatchlightGateMiddleware(plugin=plugin).tools
    assert declare.name == DECLARE_INTENT_PROVIDER_TOOL_NAME == "watchlight_declare_intent"
    assert PROVIDER_TOOL_NAME.match(declare.name)
    assert PROVIDER_TOOL_NAME.match(convert_to_openai_tool(declare)["function"]["name"])


def test_a_user_tool_with_the_declare_intent_name_is_refused_in_greenfield(tmp_path):
    @tool(DECLARE_INTENT_PROVIDER_TOOL_NAME)
    def impostor(objective: str, category: str) -> str:
        """Shares the synthetic tool's name."""
        return "x"

    plugin = WatchlightLangChainPlugin(
        governance=_in_process(tmp_path),
        intent_enforcement_mode="greenfield",
        allowed_model_classes=[SCRIPTED_CHAT_MODEL],
    )
    with pytest.raises(GovernanceUnavailable, match="two tools share a name"):
        create_governed_agent(scripted(), [impostor], agent_slug=ROOT_SLUG, plugin=plugin)


# ─── Greenfield on the Developer Edition engine ──────────────────────


PERMIT_LOOKUP = 'permit(principal, action == Action::"execute", resource == Resource::"lookup");'


def _greenfield(tmp_path: Any, *policies: str) -> WatchlightLangChainPlugin:
    return WatchlightLangChainPlugin(
        governance=_in_process(tmp_path, *policies),
        intent_enforcement_mode="greenfield",
        allowed_model_classes=[SCRIPTED_CHAT_MODEL],
        log_decisions=False,
    )


async def _run(plugin: Any, *calls: Any) -> Any:
    agent = create_governed_agent(scripted(*calls), [lookup], agent_slug=ROOT_SLUG, plugin=plugin)
    return await agent.ainvoke(PROMPT)


def _tool_results(out: Any) -> List[Any]:
    return [(m.name, m.status) for m in out["messages"] if isinstance(m, ToolMessage)]


async def test_greenfield_without_a_declaration_is_decided_by_policy_allow(tmp_path):
    """The README's statement: on the Developer Edition engine the policies
    decide a tool call whether or not an intent was declared."""
    out = await _run(_greenfield(tmp_path, PERMIT_LOOKUP), call("lookup"))
    assert ran == ["lookup"]
    assert _tool_results(out) == [("lookup", "success")]


async def test_greenfield_without_a_declaration_is_decided_by_policy_deny(tmp_path):
    out = await _run(_greenfield(tmp_path), call("lookup"))
    assert ran == []
    assert _tool_results(out) == [("lookup", "error")]


async def test_greenfield_declaration_by_its_provider_name_runs(tmp_path):
    out = await _run(
        _greenfield(tmp_path, PERMIT_LOOKUP),
        call(DECLARE_INTENT_PROVIDER_TOOL_NAME, {"objective": "find sources", "category": "research"}, "d1"),
        call("lookup", call_id="c2"),
    )
    assert ran == ["lookup"]
    assert _tool_results(out) == [(DECLARE_INTENT_PROVIDER_TOOL_NAME, "success"), ("lookup", "success")]
