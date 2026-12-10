"""Shared fixtures for watchlight-pydantic-ai tests."""

from __future__ import annotations

import pytest

#: Pydantic AI's offline models, which these tests run agents on. Their
#: requests go through no provider SDK, so a governed run may call them
#: only when the plugin allows them (plain chat only); every test plugin
#: allows them unless the test passes ``allowed_model_classes`` itself.
TEST_MODEL_CLASSES = (
    "pydantic_ai.models.test:TestModel",
    "pydantic_ai.models.function:FunctionModel",
    # Recording stand-ins (TestModel subclasses) these tests define.
    "tests.test_fail_closed_entry_points:_RecordingModel",
    "tests.test_nested_run_escape:_CountingModel",
)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "no_test_model_allowance: the plugin's allowed_model_classes are left as the test gives them",
    )


@pytest.fixture(autouse=True)
def _test_models_allowed(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every plugin a test builds allows ``TEST_MODEL_CLASSES`` unless the
    test passes ``allowed_model_classes`` or is marked
    ``no_test_model_allowance``. The gate itself is unchanged."""
    if request.node.get_closest_marker("no_test_model_allowance"):
        return
    from watchlight_pydantic_ai import WatchlightPydanticAIPlugin

    original = WatchlightPydanticAIPlugin.__init__

    def __init__(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        kwargs.setdefault("allowed_model_classes", TEST_MODEL_CLASSES)
        original(self, *args, **kwargs)

    monkeypatch.setattr(WatchlightPydanticAIPlugin, "__init__", __init__)


@pytest.fixture(autouse=True)
def _no_ambient_application_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's shell must never change what these tests assert.

    ``WATCHLIGHT_APPLICATION_ID`` is a deployment default the plugin
    reads at construction. Tests that want it set it explicitly.
    """
    monkeypatch.delenv("WATCHLIGHT_APPLICATION_ID", raising=False)


@pytest.fixture(autouse=True)
def _fresh_live_run_registry():
    """Each test starts with no governed run live in the process.

    Many tests open a handle directly and never close it; without this, the
    next test's root would be refused as an escaped nested run.
    """
    _forget_live_runs()
    yield
    _forget_live_runs()


@pytest.fixture(autouse=True)
def _no_instrumentation_left_installed():
    """Each test starts and ends with no plugin instrumenting ``Agent``.

    One instrumenting plugin per process: a plugin a test constructs would
    otherwise be refused because an earlier test's plugin is still
    installed.
    """
    from watchlight_pydantic_ai import uninstall_instrumentation

    uninstall_instrumentation()
    yield
    uninstall_instrumentation()


def _forget_live_runs() -> None:
    from watchlight_core import root_admission

    with root_admission._lock:
        root_admission._runs.clear()
        root_admission._refused_spawns.clear()
        root_admission._pending_roots = 0


# Every action a decision is sent for must be a known governance or tool
# action (see watchlight_core.greenfield); an unknown one fails the session.
from watchlight_core_testing.action_census import (  # noqa: E402,F401
    pytest_sessionfinish,
    pytest_sessionstart,
)
