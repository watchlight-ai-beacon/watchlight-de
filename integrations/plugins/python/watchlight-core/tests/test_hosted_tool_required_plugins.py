"""Invariant 19 for every plugin in ``HOSTED_TOOL_PLUGINS_REQUIRED``.

Some required plugins never call ``run_conformance``, so the required list
is checked here directly: each listed plugin is imported, built and driven
through ``check_hosted_tool_gate_wired``. A plugin still in
``HOSTED_TOOL_PLUGINS_PENDING`` reports PENDING; every other listed plugin
must pass.

The CI ``python-plugins`` job runs these tests in the venv that installs
every plugin, with ``WATCHLIGHT_REQUIRE_ENGINE`` set. There, and in any
venv where one required plugin is installed, a plugin that cannot be
imported is a FAILURE, never a skip. Only a core-only venv (no required
plugin installed, no CI signal) skips, so the core suite still runs on
its own locally.
"""

from __future__ import annotations

import importlib.util
import os

import pytest

from watchlight_core_testing.conformance import (
    HOSTED_TOOL_PENDING,
    HOSTED_TOOL_PLUGINS_PENDING,
    HOSTED_TOOL_PLUGINS_REQUIRED,
    check_required_hosted_tool_plugin,
)


def _module(dist: str) -> str:
    return dist.replace("-", "_")


def _installed(dist: str) -> bool:
    return importlib.util.find_spec(_module(dist)) is not None


def _plugins_required() -> bool:
    """True in the python-plugins CI job, or wherever any required plugin
    is installed: then a missing plugin fails instead of skipping."""
    signal = os.environ.get("WATCHLIGHT_REQUIRE_ENGINE", "").strip() not in ("", "0")
    return signal or any(_installed(d) for d in HOSTED_TOOL_PLUGINS_REQUIRED)


@pytest.mark.asyncio
@pytest.mark.parametrize("dist", HOSTED_TOOL_PLUGINS_REQUIRED)
async def test_a_required_plugin_passes_or_is_pending(dist: str) -> None:
    if not _plugins_required():
        pytest.skip("core-only venv: no required plugin installed")
    result = await check_required_hosted_tool_plugin(_module(dist))
    if dist in HOSTED_TOOL_PLUGINS_PENDING:
        assert result in (HOSTED_TOOL_PENDING, "ok")
    else:
        assert result == "ok"


# ─── The probe's provider SDK ─────────────────────────────────────────

#: Required plugins whose hook sends the probe through a provider SDK
#: client (``probe.provider_sdk_client()``).
SDK_PROBE_PLUGINS = (
    "watchlight-deepagents",
    "watchlight-langchain",
    "watchlight-langgraph",
    "watchlight-pydantic-ai",
)


def _only(monkeypatch: pytest.MonkeyPatch, keep: str | None) -> list:
    """Make the probe see only the SDK ``keep`` (or none), and record the
    provider of each probe client it builds."""
    from watchlight_core_testing import conformance

    real = conformance._module_installed
    sdk_modules = {module for _p, module, _d in conformance.HOSTED_TOOL_PROBE_SDKS}
    monkeypatch.setattr(
        conformance,
        "_module_installed",
        lambda name: real(name) if name not in sdk_modules else name == keep and real(name),
    )
    used: list = []
    init = conformance.ProviderSdkProbeClient.__init__

    def spy(self, probe, provider):  # type: ignore[no-untyped-def]
        used.append(provider)
        init(self, probe, provider)

    monkeypatch.setattr(conformance.ProviderSdkProbeClient, "__init__", spy)
    return used


@pytest.mark.asyncio
@pytest.mark.parametrize("dist", SDK_PROBE_PLUGINS)
@pytest.mark.parametrize(
    "provider, module",
    [("anthropic", "anthropic"), ("openai", "openai"), ("gemini", "google.genai")],
)
async def test_the_probe_passes_through_each_provider_sdk(
    monkeypatch: pytest.MonkeyPatch, dist: str, provider: str, module: str
) -> None:
    if not _plugins_required():
        pytest.skip("core-only venv: no required plugin installed")
    used = _only(monkeypatch, module)
    assert await check_required_hosted_tool_plugin(_module(dist)) == "ok"
    # The allow and the deny pass each sent through that SDK alone.
    assert used == [provider, provider]


@pytest.mark.asyncio
@pytest.mark.parametrize("dist", SDK_PROBE_PLUGINS)
async def test_with_no_provider_sdk_the_probe_fails_never_skips(
    monkeypatch: pytest.MonkeyPatch, dist: str
) -> None:
    from watchlight_core_testing.conformance import HOSTED_TOOL_PROBE_NO_SDK, ConformanceFailure

    if not _plugins_required():
        pytest.skip("core-only venv: no required plugin installed")
    _only(monkeypatch, None)
    with pytest.raises(ConformanceFailure) as failed:
        await check_required_hosted_tool_plugin(_module(dist))
    assert failed.value.args == (19, HOSTED_TOOL_PROBE_NO_SDK)
    assert HOSTED_TOOL_PROBE_NO_SDK == (
        "the hosted-tool conformance check needs one provider SDK installed "
        "(anthropic, openai or google-genai)"
    )
