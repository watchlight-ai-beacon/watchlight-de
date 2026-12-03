"""Invariant 19 is measured through the plugin's own run wiring: with the
plugin's own gate attach disabled, the hosted-tool conformance check must
fail, in every provider SDK lane (the probe uses the installed SDK)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from watchlight_core_testing.conformance import ConformanceFailure, check_hosted_tool_gate_wired

from watchlight_pydantic_ai import WatchlightPydanticAIPlugin


def _check() -> Any:
    def _plugin() -> Any:
        WatchlightPydanticAIPlugin.uninstall_instrumentation()
        return WatchlightPydanticAIPlugin(apdp_url="http://localhost")

    return asyncio.run(check_hosted_tool_gate_wired(_plugin(), "watchlight_pydantic_ai"))


def test_invariant_19_passes_with_the_plugins_own_wiring() -> None:
    assert _check() == "ok"


def test_invariant_19_fails_when_the_plugin_does_not_attach_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    import watchlight_pydantic_ai.instrumentation as instrumentation

    monkeypatch.setattr(instrumentation, "_attach_hosted_gate", lambda *_a, **_kw: None)
    with pytest.raises(ConformanceFailure) as failure:
        _check()
    assert failure.value.args[0] == 19
