"""The greenfield sample policy on a governed Pydantic AI agent (in-process
engine).

A guarded tool is decided as ``execute`` or as the ``action=`` its
``guarded_tool`` names. Under ``greenfield_require_declared_policy()`` each
shape is refused until the run declares its intent through
``watchlight.declare_intent``, and allowed once it has. The engine is
required: without it these tests fail; they never skip.
"""

from __future__ import annotations

import asyncio
from typing import Any, List

import pytest

pytest.importorskip("pydantic_ai")

from pydantic_ai import Agent  # noqa: E402
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart  # noqa: E402
from pydantic_ai.models.function import FunctionModel  # noqa: E402

from watchlight_core import (  # noqa: E402
    DECLARE_INTENT_TOOL_NAME,
    GOVERNANCE_ACTIONS,
    INTENT_ENFORCEMENT_MODE_ENV_VAR,
    InProcessClient,
    ReservedActionError,
    greenfield_require_declared_policy,
)
from watchlight_pydantic_ai import (  # noqa: E402
    WatchlightPydanticAIPlugin,
    guarded_tool,
    uninstall_instrumentation,
)
from watchlight_core_testing.action_census import register_tool_actions  # noqa: E402
from watchlight_pydantic_ai.instrumentation import (  # noqa: E402
    _reset_contextvar_for_tests,
)

PERMIT_ALL = "permit(principal is Agent, action, resource);"

# ``archive`` is a custom tool action: the action census reads it as one.
register_tool_actions("archive")

#: Each tool and the ``action=`` it is guarded with (``None``: the default,
#: ``execute``).
SHAPES = {"web_search": None, "archive_report": "archive", "fetch_page": "read"}


@pytest.fixture(autouse=True)
def _clean_instrumentation(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(INTENT_ENFORCEMENT_MODE_ENV_VAR, "greenfield")
    uninstall_instrumentation()
    _reset_contextvar_for_tests()
    yield
    uninstall_instrumentation()
    _reset_contextvar_for_tests()


def _model(declare: bool, tool: str) -> FunctionModel:
    turns: List[Any] = []
    if declare:
        turns.append((DECLARE_INTENT_TOOL_NAME, {"objective": "file the report", "category": "research"}))
    turns += [(tool, {"text": "q"}), "done"]
    script = iter(turns)

    def respond(messages: Any, info: Any) -> ModelResponse:
        turn = next(script)
        if isinstance(turn, str):
            return ModelResponse(parts=[TextPart(turn)])
        return ModelResponse(parts=[ToolCallPart(tool_name=turn[0], args=turn[1])])

    return FunctionModel(respond)


def _run(tool: str, *, declare: bool, policies: List[str]) -> List[str]:
    """Run an agent whose model calls ``tool`` once; a refusal raises
    ``PermissionError`` from the guarded tool."""
    ran: List[str] = []
    WatchlightPydanticAIPlugin(
        governance=InProcessClient(
            [{"name": f"p{i}", "code": c} for i, c in enumerate(policies)], audit_path=None
        ),
    )
    agent = Agent(_model(declare, tool), name="research-agent")
    action = SHAPES[tool]
    guard = guarded_tool() if action is None else guarded_tool(action=action)

    async def body(text: str) -> str:
        ran.append(tool)
        return "ok"

    body.__name__ = tool
    agent.tool_plain(guard(body))
    asyncio.run(agent.run("go"))
    return ran


@pytest.mark.parametrize("tool", sorted(SHAPES))
def test_every_action_shape_is_refused_until_the_run_declares(tool: str) -> None:
    ran: List[str] = []
    with pytest.raises(PermissionError, match="Watchlight denied"):
        ran = _run(tool, declare=False, policies=[PERMIT_ALL, greenfield_require_declared_policy()])
    assert ran == []


@pytest.mark.parametrize("tool", sorted(SHAPES))
def test_every_action_shape_runs_once_the_run_has_declared(tool: str) -> None:
    ran = _run(tool, declare=True, policies=[PERMIT_ALL, greenfield_require_declared_policy()])
    assert ran == [tool]


@pytest.mark.parametrize("tool", sorted(SHAPES))
def test_without_the_sample_every_action_shape_runs(tool: str) -> None:
    assert _run(tool, declare=False, policies=[PERMIT_ALL]) == [tool]


RESERVED_FORMS = [
    form for name in sorted(GOVERNANCE_ACTIONS) for form in (name, f'Action::"{name}"')
]


@pytest.mark.parametrize("form", RESERVED_FORMS)
def test_guarded_tool_refuses_a_reserved_action_when_decorating(form: str) -> None:
    with pytest.raises(ReservedActionError):
        guarded_tool(action=form)
    # The deprecated ``RunHandle.guarded_tool`` goes through the same check.
    from watchlight_pydantic_ai.plugin import RunHandle

    with pytest.warns(DeprecationWarning), pytest.raises(ReservedActionError):
        RunHandle.guarded_tool(None, action=form)  # type: ignore[arg-type]


@pytest.mark.parametrize("reserved", sorted(GOVERNANCE_ACTIONS))
def test_a_reserved_action_is_refused_at_call_time_too(
    reserved: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the decoration check switched off, the run handle still refuses
    the call, even with every action permitted."""
    import watchlight_core

    monkeypatch.setattr(watchlight_core, "ensure_tool_action", lambda action, **_: action)
    monkeypatch.setitem(SHAPES, "web_search", reserved)
    ran: List[str] = []
    with pytest.raises(PermissionError, match="Watchlight denied"):
        ran = _run("web_search", declare=False, policies=[PERMIT_ALL])
    assert ran == []
