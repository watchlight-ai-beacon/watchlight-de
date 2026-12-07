"""Conformance invariant #20 — one ``execution_started`` per execution.

``assert_one_start_per_execution`` counts starts by ``event_id`` per
``execution_id``, and ``run_conformance`` applies it to the plugin's
captured lifecycle: a plugin that writes its own start without telling
the run handle (``mark_execution_started_emitted``) writes two.
"""

from __future__ import annotations

import sys
import uuid

import pytest

from watchlight_core import BaseRunHandle
from watchlight_core.telemetry import GovernanceTelemetry
from watchlight_core_testing import ConformanceFailure, MockApdpClient
from watchlight_core_testing.conformance import (
    ONE_START_PER_EXECUTION_INVARIANT_NAME,
    ONE_START_PER_EXECUTION_INVARIANT_NUMBER,
    assert_one_start_per_execution,
    run_conformance,
)

from .test_conformance_invariant_14 import (
    FRAMEWORK_TAG,
    _canonical_event,
    _iso,
    _M47ETaggedHandle,
    _register_synthetic_module,
)


def _start(execution_id: str, event_id: str) -> dict:
    return {"event_type": "execution_started", "execution_id": execution_id, "event_id": event_id}


def test_one_start_per_execution_passes() -> None:
    assert_one_start_per_execution([])
    assert_one_start_per_execution([_start("e1", "evt_1"), _start("e2", "evt_2")])


def test_the_same_event_delivered_twice_is_one_start() -> None:
    assert_one_start_per_execution([_start("e1", "evt_1"), _start("e1", "evt_1")])


def test_two_distinct_starts_fail() -> None:
    with pytest.raises(ConformanceFailure) as failure:
        assert_one_start_per_execution(
            [_start("e1", "evt_1"), _start("e2", "evt_2"), _start("e1", "evt_3")]
        )
    number, reason = failure.value.args
    assert number == ONE_START_PER_EXECUTION_INVARIANT_NUMBER == 20
    assert "'e1'" in reason and "'e2'" not in reason


def _double_start_plugin_cls(mark: bool) -> type:
    class DoubleStartPlugin(GovernanceTelemetry):
        supports_m46_intent_extraction = False

        def __init__(self, apdp_url: str = "http://localhost") -> None:
            super().__init__()
            self.apdp = MockApdpClient()
            self.tenant_id = "t-conf"
            self.log_decisions = False

        async def start_run(self, agent_slug: str) -> BaseRunHandle:
            agent_uuid = self.apdp.known_agents.setdefault(agent_slug, str(uuid.uuid4()))
            exec_id = f"exec_{uuid.uuid4()}"
            started = _canonical_event(
                event_type="execution_started",
                execution_id=exec_id,
                agent_id=agent_uuid,
                timestamp=_iso(0),
                payload={"principal": {"principal_type": "agent", "id": agent_uuid}, "depth": 0},
            )
            await self.apdp.publish_events(None, [started])
            handle = _M47ETaggedHandle(
                plugin=self,
                agent_uuid=agent_uuid,
                session_id=f"ses_{agent_slug}",
                execution_id=exec_id,
            )
            if mark:
                handle.mark_execution_started_emitted(exec_id)
            return handle

    return DoubleStartPlugin


@pytest.mark.asyncio
@pytest.mark.parametrize("mark", [False, True])
async def test_runner_applies_invariant_20(mark: bool) -> None:
    name = f"_stubplugin_double_start_{mark}"
    _register_synthetic_module(name, _double_start_plugin_cls(mark))
    try:
        passed, report = await run_conformance(name, framework_tag=FRAMEWORK_TAG)
    finally:
        sys.modules.pop(name, None)
    if mark:
        assert passed, "\n".join(report)
        assert any("invariant 20" in line for line in report if line.startswith("OK"))
    else:
        assert not passed
        fails = [line for line in report if line.startswith("FAIL")]
        assert any(ONE_START_PER_EXECUTION_INVARIANT_NAME in line for line in fails), fails
