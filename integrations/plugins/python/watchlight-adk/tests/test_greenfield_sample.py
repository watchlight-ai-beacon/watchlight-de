"""The greenfield sample policy on a governed ADK agent (in-process engine).

The plugin decides a tool call with the verb ``resolve_action`` derives from
the tool name (``delete``, ``update``, ``create``, ``read``, ``search``, else
``execute``) and a model turn as ``chat``. Under
``greenfield_require_declared_policy()`` every tool-call shape is refused until
the run declares its intent through ``watchlight.declare_intent``, and allowed
once it has; the model turns (``chat``, a governance action) run either way.
Without the engine the tests skip; with ``WATCHLIGHT_REQUIRE_ENGINE`` set (CI)
a missing engine fails here.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest

try:
    import watchlight_engine  # noqa: F401
except ImportError:
    if os.environ.get("WATCHLIGHT_REQUIRE_ENGINE", "").strip() not in ("", "0"):
        raise
    pytest.skip("the Developer Edition engine is not installed", allow_module_level=True)

from google.adk.agents import LlmAgent
from google.adk.runners import InMemoryRunner
from google.genai import types

from watchlight_core import (
    DECLARE_INTENT_TOOL_NAME,
    GOVERNANCE_ACTIONS,
    InProcessClient,
    greenfield_require_declared_policy,
    resolve_action,
)
from watchlight_adk import WatchlightPlugin

from .test_subagent_time_budget import _call, _final, _RecordingScriptedLlm

ROOT_NAME = "research_agent"
ROOT_SLUG = "agent-research-agent"
APP_NAME = "research"
USER_ID = "user-1"
PERMIT_ALL = "permit(principal is Agent, action, resource);"

RAN: List[str] = []


def delete_report(name: str) -> dict:
    """Delete a report."""
    RAN.append("delete_report")
    return {"ok": True}


def update_report(name: str) -> dict:
    """Update a report."""
    RAN.append("update_report")
    return {"ok": True}


def create_report(name: str) -> dict:
    """Create a report."""
    RAN.append("create_report")
    return {"ok": True}


def read_report(name: str) -> dict:
    """Read a report."""
    RAN.append("read_report")
    return {"text": name}


def search_reports(name: str) -> dict:
    """Search the reports."""
    RAN.append("search_reports")
    return {"hits": [name]}


TOOLS: List[Callable[..., Any]] = [
    delete_report, update_report, create_report, read_report, search_reports
]
#: The action each tool is decided as.
SHAPES: Dict[str, str] = {
    "delete_report": "delete",
    "update_report": "update",
    "create_report": "create",
    "read_report": "read",
    "search_reports": "search",
}


@pytest.fixture(autouse=True)
def _clean() -> None:
    RAN.clear()


async def _run(
    tmp_path: Path,
    *,
    declare: bool,
    policies: List[str],
    action_map: Optional[Dict[str, str]] = None,
) -> None:
    turns = []
    if declare:
        turns.append(
            _call(DECLARE_INTENT_TOOL_NAME, {"objective": "tidy the reports", "category": "research"})
        )
    turns += [_call(tool.__name__, {"name": "q3"}) for tool in TOOLS]
    turns.append(_final("Done."))
    plugin = WatchlightPlugin(
        agent_slug=ROOT_SLUG,
        root_agent_name=ROOT_NAME,
        log_decisions=False,
        intent_enforcement_mode="greenfield",
    )
    if action_map is not None:
        # Set after construction, which refuses a reserved name: the
        # call-time refusal is what is under test.
        plugin.action_map = action_map
    plugin.apdp = InProcessClient(
        [{"name": f"p{i}", "code": code} for i, code in enumerate(policies)],
        audit_path=str(tmp_path / "audit.jsonl"),
    )
    agent = LlmAgent(
        name=ROOT_NAME,
        model=_RecordingScriptedLlm(model="scripted").script(ROOT_NAME, [], turns),
        instruction="Do the work.",
        tools=list(TOOLS),
    )
    runner = InMemoryRunner(agent=agent, app_name=APP_NAME, plugins=[plugin])
    session = await runner.session_service.create_session(app_name=APP_NAME, user_id=USER_ID)
    message = types.Content(role="user", parts=[types.Part.from_text(text="Go.")])
    events: List[Any] = []
    try:
        async for event in runner.run_async(user_id=USER_ID, session_id=session.id, new_message=message):
            events.append(event)
    finally:
        await plugin.close()


def test_the_tools_cover_every_action_shape() -> None:
    for name, verb in SHAPES.items():
        assert resolve_action(name) == verb


@pytest.mark.asyncio
async def test_every_action_shape_is_refused_until_the_run_declares(tmp_path: Path) -> None:
    await _run(tmp_path, declare=False, policies=[PERMIT_ALL, greenfield_require_declared_policy()])
    assert RAN == []


@pytest.mark.asyncio
async def test_every_action_shape_runs_once_the_run_has_declared(tmp_path: Path) -> None:
    await _run(tmp_path, declare=True, policies=[PERMIT_ALL, greenfield_require_declared_policy()])
    assert RAN == list(SHAPES)


@pytest.mark.asyncio
async def test_without_the_sample_every_action_shape_runs(tmp_path: Path) -> None:
    await _run(tmp_path, declare=False, policies=[PERMIT_ALL])
    assert RAN == list(SHAPES)


@pytest.mark.asyncio
@pytest.mark.parametrize("reserved", sorted(GOVERNANCE_ACTIONS))
async def test_a_tool_mapped_to_a_reserved_name_is_refused_at_call_time(
    tmp_path: Path, reserved: str
) -> None:
    """Every action is permitted and there is no greenfield policy: the tool
    mapped to a governance name still does not run, while the model turns
    (``chat``, decided by the plugin itself) and the other tools do."""
    await _run(
        tmp_path,
        declare=False,
        policies=[PERMIT_ALL],
        action_map={"read_report": reserved},
    )
    assert RAN == [name for name in SHAPES if name != "read_report"]
