"""Invariant 19 is measured through the plugin's own run wiring: with the
plugin's own gate attach disabled, the hosted-tool conformance check must
fail, in every provider SDK lane (the probe uses the installed SDK)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from watchlight_core_testing.conformance import ConformanceFailure, check_hosted_tool_gate_wired

from watchlight_deepagents import WatchlightDeepAgentsPlugin


def _check() -> Any:
    def _plugin() -> Any:
        return WatchlightDeepAgentsPlugin(apdp_url="http://localhost")

    return asyncio.run(check_hosted_tool_gate_wired(_plugin(), "watchlight_deepagents"))


def test_invariant_19_passes_with_the_plugins_own_wiring() -> None:
    assert _check() == "ok"


def test_invariant_19_fails_when_the_plugin_does_not_attach_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    import watchlight_deepagents.middleware as middleware

    real = middleware.langchain_backstop

    class _NoAttach:
        def enter_run(self, *_a: Any, **_kw: Any) -> None:
            return None

        def leave_run(self, _run: Any) -> None:
            return None

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    monkeypatch.setattr(middleware, "langchain_backstop", _NoAttach())
    with pytest.raises(ConformanceFailure) as failure:
        _check()
    assert failure.value.args[0] == 19
