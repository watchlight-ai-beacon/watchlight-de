"""Shared fixtures for watchlight-bedrock tests."""

from __future__ import annotations

import os

import pytest

#: Set by the CI lane that installs no boto3 or botocore
#: (ci/bedrock-no-boto3.txt). The modules that drive real boto3 clients are
#: left out there; test_no_boto3.py checks that the lane really has neither.
NO_BOTO3 = os.environ.get("WATCHLIGHT_BEDROCK_NO_BOTO3") == "1"

collect_ignore = (
    [
        "test_agent_memory.py",
        "test_agent_runtime.py",
        "test_return_control.py",
        "test_agent_version_grant.py",
        "test_runtime.py",
        "test_sdk_model.py",
        "test_draft_prepared.py",
        "test_transport_bound.py",
    ]
    if NO_BOTO3
    else []
)


@pytest.fixture(autouse=True)
def _no_ambient_application_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's shell must never change what these tests assert.

    ``WATCHLIGHT_APPLICATION_ID`` is a deployment default the plugin
    reads at construction. Tests that want it set it explicitly.
    """
    monkeypatch.delenv("WATCHLIGHT_APPLICATION_ID", raising=False)


def as_session(apdp, payload):
    """A ``SessionInfo`` for a stubbed ``create_session``, built from the
    wire-shaped session-create body a test describes. Any run
    credential in it goes into the client's run table (as ``ApdpClient``
    does), so the plugin only ever sees the run reference."""
    from watchlight_core import _wire
    from watchlight_core.backend import SessionInfo
    from watchlight_core_testing import register_test_run

    if payload is None or isinstance(payload, SessionInfo):
        return payload
    sid = payload["session"]["id"]
    run = register_test_run(
        apdp,
        payload.get("session_token") or f"{_wire.RUN_CREDENTIAL_PREFIX}{sid}",
        sid,
        proxy_token=payload.get("proxy_token") or None,
    )
    return SessionInfo(
        run=run,
        session_id=sid,
        agent_id=str(payload["session"].get("agent_id") or ""),
        execution_id=payload.get("execution_id"),
        root_run_handle_id=payload.get("root_run_handle_id"),
        session=payload["session"],
    )


def wait_for_closes(timeout: float = 5.0) -> None:
    """Wait for the runs a decorated handler closes in the background.

    The decorator starts the close of its fallback run without waiting
    for it (the close is never refused for lack of time), so a test that
    checks the close waits for it first."""
    from watchlight_bedrock import plugin as plugin_module

    assert plugin_module._wait_for_pending(timeout), "a background close did not finish"


# Every action a decision is sent for must be a known governance or tool
# action (see watchlight_core.greenfield); an unknown one fails the session.
from watchlight_core_testing.action_census import (  # noqa: E402,F401
    pytest_sessionfinish,
    pytest_sessionstart,
)
