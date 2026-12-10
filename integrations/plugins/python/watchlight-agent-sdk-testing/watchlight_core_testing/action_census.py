"""A pytest plugin that records every action name a test session sends for a
decision, and fails the session when one is not classified.

The greenfield sample policy (:func:`watchlight_core.greenfield_require_declared_policy`)
forbids every action but :data:`watchlight_core.GOVERNANCE_ACTIONS` until the
run has declared. That set is only right while every action a plugin sends is
known: a governance decision a run needs before it can declare, or a tool
call. This plugin keeps that true. It records the action of every decision
sent to the in-process engine (``InProcessClient``), to ``MockApdpClient``
and to ``ApdpClient``, and at the end of the session checks each name with
:func:`watchlight_core.greenfield.classify_action`. A name that is neither
fails the session, with the list of names.

Enable it from a test suite's ``conftest.py``::

    from watchlight_core_testing.action_census import (  # noqa: F401
        pytest_sessionfinish,
        pytest_sessionstart,
    )

:func:`recorded_actions` returns what the session has recorded so far. A
suite that gives a tool a custom action name (Pydantic AI's
``guarded_tool(action=...)``, for example) names it with
:func:`register_tool_actions`, so the census reads it as a tool call.
"""

from __future__ import annotations

import functools
from typing import Any, Dict, Set

import pytest

_RECORDED: Set[str] = set()
_CUSTOM_TOOL_ACTIONS: Set[str] = set()
_INSTALLED: Dict[str, Any] = {}


def _record(action: Any) -> None:
    if isinstance(action, str):
        _RECORDED.add(action)
    else:
        _RECORDED.add(repr(action))


def _wrap_sync(owner: Any, name: str) -> None:
    original = getattr(owner, name)

    @functools.wraps(original)
    def recorded(self: Any, principal: Any, action: Any, *args: Any, **kwargs: Any) -> Any:
        _record(action)
        return original(self, principal, action, *args, **kwargs)

    setattr(owner, name, recorded)
    _INSTALLED[f"{owner.__name__}.{name}"] = original


def _wrap_async(owner: Any, name: str) -> None:
    original = getattr(owner, name)

    @functools.wraps(original)
    async def recorded(self: Any, *args: Any, **kwargs: Any) -> Any:
        _record(kwargs["action"] if "action" in kwargs else (args[1] if len(args) > 1 else None))
        return await original(self, *args, **kwargs)

    setattr(owner, name, recorded)
    _INSTALLED[f"{owner.__name__}.{name}"] = original


def install() -> None:
    """Start recording (idempotent)."""
    if _INSTALLED:
        return
    from watchlight_core.apdp_client import ApdpClient
    from watchlight_core.in_process_client import InProcessClient

    from ._doubles import MockApdpClient

    # Every in-process decision goes through ``_decide`` (authorize and
    # preflight); a networked or mocked one through ``authorize``.
    _wrap_sync(InProcessClient, "_decide")
    _wrap_async(MockApdpClient, "authorize")
    _wrap_async(ApdpClient, "authorize")


def recorded_actions() -> Set[str]:
    """The action names recorded so far (a copy)."""
    return set(_RECORDED)


def register_tool_actions(*names: str) -> None:
    """Read each of ``names`` as a tool-call action for this session: the
    custom action names a suite gives its tools. A governance action name is
    refused, so a registration can never hide one."""
    from watchlight_core.greenfield import GOVERNANCE_ACTIONS

    for name in names:
        if not isinstance(name, str) or not name or name in GOVERNANCE_ACTIONS:
            raise ValueError(f"not a custom tool action: {name!r}")
        _CUSTOM_TOOL_ACTIONS.add(name)


def unclassified(actions: Set[str]) -> Set[str]:
    """The names in ``actions`` that are neither a governance action, a tool
    action nor a registered custom tool action."""
    import re

    from watchlight_core.greenfield import classify_action

    def custom(action: str) -> bool:
        match = re.fullmatch(r'Action::"(.*)"', action)
        return (match.group(1) if match else action) in _CUSTOM_TOOL_ACTIONS

    return {a for a in actions if classify_action(a) is None and not custom(a)}


def pytest_sessionstart(session: pytest.Session) -> None:
    install()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    missing = sorted(unclassified(recorded_actions()))
    if not missing:
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    message = (
        "action census: these actions reached a decision and are neither in "
        "GOVERNANCE_ACTIONS nor a known tool action: "
        + ", ".join(m[:64] for m in missing[:20])
    )
    if reporter is not None:
        reporter.write_line(message, red=True)
    session.exitstatus = pytest.ExitCode.TESTS_FAILED


__all__ = [
    "install",
    "pytest_sessionfinish",
    "pytest_sessionstart",
    "recorded_actions",
    "register_tool_actions",
    "unclassified",
]
