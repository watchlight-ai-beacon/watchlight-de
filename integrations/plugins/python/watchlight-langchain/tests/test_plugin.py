"""Plugin construction and configuration refuse what they cannot govern."""

from __future__ import annotations

import pytest

from watchlight_core import GovernanceUnavailable
from watchlight_langchain import WatchlightLangChainPlugin, create_governed_agent

from _scripted import scripted
from conftest import ROOT_SLUG


def test_from_env_requires_the_server_url():
    with pytest.raises(GovernanceUnavailable):
        WatchlightLangChainPlugin.from_env()


def test_the_factory_without_a_plugin_reads_the_environment():
    with pytest.raises(GovernanceUnavailable):
        create_governed_agent(scripted(), [], agent_slug=ROOT_SLUG)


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
