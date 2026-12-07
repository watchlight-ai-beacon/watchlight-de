"""Shared fixtures for the suite."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _one_pydantic_ai_instrumentation_per_test():
    """``watchlight-pydantic-ai`` (0.5.0 and later) instruments
    ``pydantic_ai.Agent`` once per process and refuses a second plugin while
    the first one's instrumentation is installed. Each test builds its own
    plugin, so the instrumentation is removed before and after every test."""
    try:
        from watchlight_pydantic_ai import uninstall_instrumentation
    except ImportError:
        yield
        return
    uninstall_instrumentation()
    yield
    uninstall_instrumentation()
