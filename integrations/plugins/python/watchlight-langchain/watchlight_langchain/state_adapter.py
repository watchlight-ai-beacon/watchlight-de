"""Adapter from :class:`WatchlightLangChainPlugin` to ``GovernanceState``."""

from __future__ import annotations

from typing import Any

from watchlight_core import GovernanceState, state_from_attrs


def state_from_langchain_plugin(
    plugin: Any, dashboard_base_url: str = "http://localhost:3000"
) -> GovernanceState:
    """``state_from_attrs`` with ``framework="langchain"``."""
    return state_from_attrs(plugin, framework="langchain", dashboard_base_url=dashboard_base_url)


__all__ = ["state_from_langchain_plugin"]
