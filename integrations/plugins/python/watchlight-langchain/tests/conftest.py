"""Shared fixtures for watchlight-langchain tests."""

from __future__ import annotations

from typing import Any, Iterable, List

import pytest

from watchlight_core import langchain_tool_backstop as backstop
from watchlight_core import provider_sdk_gate, root_admission
from watchlight_core_testing import MockApdpClient

from watchlight_langchain import WatchlightLangChainPlugin
from watchlight_langchain import _lifecycle as lc

ROOT_SLUG = "research-agent"
ROOT_UUID = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(autouse=True)
def _no_ambient_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's shell must never change what these tests assert."""
    for name in (
        "WATCHLIGHT_APPLICATION_ID",
        "WATCHLIGHT_PROXY_URL",
        "WATCHLIGHT_PLUGIN_TOKEN",
        "WATCHLIGHT_INTENT_ENFORCEMENT_MODE",
        "WATCHLIGHT_APDP_URL",
    ):
        monkeypatch.delenv(name, raising=False)


def forget_live_runs() -> None:
    """Forget every run a test left open, in this plugin and in root
    admission, and the live counts they hold."""
    for entry in list(lc._REGISTRY.values()):
        lc.release_hosted_gate(entry.handle)
        if entry.timer is not None:
            entry.timer.cancel()
    lc._REGISTRY.clear()
    lc._RUN_OWNERS.clear()
    for handle in lc._EXPLICIT:
        lc.release_hosted_gate(handle)
    lc._EXPLICIT.clear()
    lc._UNCLOSED.clear()
    with root_admission._lock:
        root_admission._runs.clear()
        root_admission._refused_spawns.clear()
        root_admission._pending_roots = 0
    with backstop._lock:
        backstop._pending.clear()


@pytest.fixture(autouse=True)
def _fresh_process_state():
    forget_live_runs()
    yield
    forget_live_runs()


@pytest.fixture
def mock_apdp() -> MockApdpClient:
    client = MockApdpClient()
    client.known_agents[ROOT_SLUG] = ROOT_UUID
    return client


def allowed_models(classes: Iterable[Any]) -> List[str]:
    return [
        c if isinstance(c, str) else f"{c.__module__}:{c.__qualname__}" for c in classes
    ]


@pytest.fixture
def plugin(mock_apdp: MockApdpClient) -> WatchlightLangChainPlugin:
    from _scripted import SCRIPTED_CHAT_MODEL

    p = WatchlightLangChainPlugin(
        apdp_url="http://localhost",
        tenant_id="acme",
        log_decisions=False,
        allowed_model_classes=[SCRIPTED_CHAT_MODEL],
    )
    p.apdp = mock_apdp
    return p


def events(mock_apdp: MockApdpClient, event_type: str) -> List[dict]:
    return [e for e in mock_apdp.published_events if e.get("event_type") == event_type]


def terminals(mock_apdp: MockApdpClient) -> List[str]:
    return [
        e["event_type"]
        for e in mock_apdp.published_events
        if e.get("event_type") in ("execution_completed", "execution_failed")
    ]


def nothing_open() -> bool:
    return not lc._REGISTRY and not provider_sdk_gate.live()


# Every action a decision is sent for must be a known governance or tool
# action (see watchlight_core.greenfield); an unknown one fails the session.
from watchlight_core_testing.action_census import (  # noqa: E402,F401
    pytest_sessionfinish,
    pytest_sessionstart,
)
