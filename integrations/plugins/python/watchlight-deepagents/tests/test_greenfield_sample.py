"""The greenfield sample policy on a governed deep agent (in-process engine).

The plugin decides a tool call as ``read``, ``write`` or ``execute``
(``resolve_action_verb``). Under ``greenfield_require_declared_policy()`` each
of those shapes is refused until the run declares its intent through
``watchlight.declare_intent``, and allowed once it has. Skips when
``deepagents`` is not installed; the compiled ``watchlight-engine`` is
required."""

from __future__ import annotations

import pytest

pytest.importorskip("deepagents", reason="deepagents not installed")
import watchlight_engine  # noqa: E402,F401

from langchain_core.language_models.fake_chat_models import (  # noqa: E402
    GenericFakeChatModel,
)
from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402
from watchlight_core import (  # noqa: E402
    DECLARE_INTENT_TOOL_NAME,
    InProcessClient,
    greenfield_require_declared_policy,
)

from conftest import allowed_models  # noqa: E402

from watchlight_deepagents import (  # noqa: E402
    WatchlightDeepAgentsPlugin,
    create_governed_deep_agent,
)
from watchlight_deepagents.traces import resolve_action_verb  # noqa: E402

PERMIT_ALL = "permit(principal is Agent, action, resource);"

#: One tool per action shape the plugin sends.
SHAPES = {"read_notes": "read", "write_notes": "write", "send_email": "execute"}


class _ScriptedModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def _tools(ran):
    @tool
    def read_notes(path: str) -> str:
        """Read the notes."""
        ran.append("read_notes")
        return "notes"

    @tool
    def write_notes(path: str, text: str) -> str:
        """Write the notes."""
        ran.append("write_notes")
        return "written"

    @tool
    def send_email(to: str, body: str) -> str:
        """Send an email."""
        ran.append("send_email")
        return "sent"

    return [read_notes, write_notes, send_email]


_CALLS = [
    {"name": "read_notes", "args": {"path": "a"}, "id": "c1"},
    {"name": "write_notes", "args": {"path": "a", "text": "b"}, "id": "c2"},
    {"name": "send_email", "args": {"to": "a", "body": "b"}, "id": "c3"},
]
_DECLARE = {
    "name": DECLARE_INTENT_TOOL_NAME,
    "args": {"objective": "update the notes", "category": "research"},
    "id": "d1",
}


async def _run(tmp_path, *, declare: bool, policies):
    ran = []
    turns = []
    if declare:
        turns.append(AIMessage(content="", tool_calls=[_DECLARE]))
    turns += [AIMessage(content="", tool_calls=_CALLS), AIMessage(content="done")]
    backend = InProcessClient(
        [{"name": f"p{i}", "code": c} for i, c in enumerate(policies)],
        audit_path=str(tmp_path / "audit.jsonl"),
    )
    plugin = WatchlightDeepAgentsPlugin(
        governance=backend,
        intent_enforcement_mode="greenfield",
        allowed_model_classes=allowed_models([_ScriptedModel]),
    )
    agent = create_governed_deep_agent(
        model=_ScriptedModel(messages=iter(turns)),
        tools=_tools(ran),
        agent_slug="research-orchestrator",
        plugin=plugin,
    )
    out = await agent.ainvoke({"messages": [{"role": "user", "content": "go"}]})
    results = {m.name: m for m in out["messages"] if isinstance(m, ToolMessage)}
    return ran, results


def test_the_tools_cover_every_action_shape():
    assert {resolve_action_verb(n) for n in SHAPES} == {"read", "write", "execute"}
    for name, verb in SHAPES.items():
        assert resolve_action_verb(name) == verb


async def test_every_action_shape_is_refused_until_the_run_declares(tmp_path):
    ran, results = await _run(
        tmp_path, declare=False, policies=[PERMIT_ALL, greenfield_require_declared_policy()]
    )
    assert ran == []
    for name in SHAPES:
        assert results[name].status == "error", name


async def test_every_action_shape_runs_once_the_run_has_declared(tmp_path):
    ran, results = await _run(
        tmp_path, declare=True, policies=[PERMIT_ALL, greenfield_require_declared_policy()]
    )
    assert results[DECLARE_INTENT_TOOL_NAME].status == "success"
    assert sorted(ran) == sorted(SHAPES)


async def test_without_the_sample_every_action_shape_runs(tmp_path):
    ran, _ = await _run(tmp_path, declare=False, policies=[PERMIT_ALL])
    assert sorted(ran) == sorted(SHAPES)
