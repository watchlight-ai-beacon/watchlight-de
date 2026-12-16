"""Plugin construction and configuration refuse what they cannot govern."""

from __future__ import annotations

import pytest

from watchlight_core import GovernanceUnavailable, WatchlightContractError
from watchlight_langchain import BackendNotConfigured, WatchlightLangChainPlugin, create_governed_agent
from watchlight_langchain.plugin import FROM_ENV_NO_URL_MESSAGE

from _scripted import scripted
from conftest import ROOT_SLUG


def _is_a_configuration_error(error: BaseException) -> None:
    # No run exists yet, so it is never read as governance being unavailable.
    assert isinstance(error, ValueError) and isinstance(error, WatchlightContractError)
    assert not isinstance(error, GovernanceUnavailable)
    assert str(error) == FROM_ENV_NO_URL_MESSAGE


@pytest.mark.parametrize("value", [None, "", "   "])
def test_from_env_requires_the_server_url(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("WATCHLIGHT_APDP_URL", raising=False)
    else:
        monkeypatch.setenv("WATCHLIGHT_APDP_URL", value)
    with pytest.raises(BackendNotConfigured) as err:
        WatchlightLangChainPlugin.from_env()
    _is_a_configuration_error(err.value)


def test_the_factory_without_a_plugin_reads_the_environment(monkeypatch):
    monkeypatch.delenv("WATCHLIGHT_APDP_URL", raising=False)
    with pytest.raises(BackendNotConfigured) as err:
        create_governed_agent(scripted(), [], agent_slug=ROOT_SLUG)
    _is_a_configuration_error(err.value)


@pytest.mark.parametrize("slug", ["", "   ", None, 3])
def test_an_empty_agent_slug_is_refused(plugin, slug):
    with pytest.raises(ValueError):
        create_governed_agent(scripted(), [], agent_slug=slug, plugin=plugin)


@pytest.mark.parametrize("ttl", [0, -1, 1.5, True, "60"])
def test_a_bad_ttl_is_refused(plugin, ttl):
    with pytest.raises(ValueError):
        create_governed_agent(scripted(), [], agent_slug=ROOT_SLUG, plugin=plugin, ttl_seconds=ttl)


def test_the_plugin_declares_hosted_tool_support():
    plugin = WatchlightLangChainPlugin(apdp_url="https://apdp.test")
    assert plugin.supports_hosted_tools is True
    # The probe sets the provider from the SDK it sends through.
    assert plugin.hosted_tool_provider is None


def test_the_run_token_is_private_to_the_graph(plugin):
    agent = create_governed_agent(scripted(), [], agent_slug=ROOT_SLUG, plugin=plugin)
    assert "wl_run_token" not in agent.get_input_jsonschema().get("properties", {})
    assert "wl_run_token" not in agent.get_output_jsonschema().get("properties", {})
