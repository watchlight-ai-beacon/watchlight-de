"""The README quickstart runs as written.

The test reads the Python block under ``## Quickstart`` in ``README.md`` and
runs it. It supplies the three names the README says are the reader's own:
``model`` (a scripted model here), ``search_web`` and ``send_email``. The
policy in the block lets the agent read and nothing else, so ``search_web``
runs and ``send_email`` is refused, as the README says. Skips when
``deepagents`` is not installed; the compiled ``watchlight-engine`` is
required."""

from __future__ import annotations

import ast
import json
import pathlib
import re
from typing import Any

import pytest

pytest.importorskip("deepagents", reason="deepagents not installed")
# CI installs the engine, so a missing engine fails here instead of skipping.
import watchlight_engine  # noqa: E402,F401

from langchain_core.language_models.fake_chat_models import (  # noqa: E402
    GenericFakeChatModel,
)
from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402

import watchlight_deepagents  # noqa: E402
from conftest import allowed_models  # noqa: E402

README = pathlib.Path(__file__).resolve().parents[1] / "README.md"
PYTHON_BLOCK = re.compile(r"^```python\n(.*?)^```[ \t]*$", re.S | re.M)


# In-process stand-in for unit tests only: replays scripted turns.
class _ScriptedModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


class _QuickstartPlugin(watchlight_deepagents.WatchlightDeepAgentsPlugin):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(
            *args, allowed_model_classes=allowed_models([_ScriptedModel]), **kwargs
        )


def _quickstart() -> str:
    text = README.read_text(encoding="utf-8")
    start = text.index("\n## Quickstart\n")
    section = text[start : text.index("\n## ", start + 1)]
    blocks = PYTHON_BLOCK.findall(section)
    assert len(blocks) == 1, "the quickstart is one Python block"
    return blocks[0]


def test_the_readme_quickstart_is_five_to_ten_lines():
    lines = [
        line
        for line in _quickstart().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert 5 <= len(lines) <= 10, lines


async def test_the_readme_quickstart_decides_as_the_readme_says(tmp_path, monkeypatch):
    ran = []

    @tool
    def search_web(query: str) -> str:
        """Search the web."""
        ran.append("search_web")
        return "results"

    @tool
    def send_email(to: str, body: str) -> str:
        """Send an email."""
        ran.append("send_email")
        return "sent"

    model = _ScriptedModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "search_web", "args": {"query": "q"}, "id": "c1"},
                        {"name": "send_email", "args": {"to": "a", "body": "b"}, "id": "c2"},
                    ],
                ),
                AIMessage(content="done"),
            ]
        )
    )
    monkeypatch.chdir(tmp_path)  # the quickstart writes .watchlight/audit.jsonl
    # The README's `model` is the reader's provider chat model, a known
    # class. The scripted stand-in is not, so the plugin the quickstart
    # builds allows it (as plain chat), as the README says to.
    monkeypatch.setattr(watchlight_deepagents, "WatchlightDeepAgentsPlugin", _QuickstartPlugin)
    namespace = {"model": model, "search_web": search_web, "send_email": send_email}
    # The block awaits at the top level, as a notebook or an async REPL does.
    code = compile(_quickstart(), str(README), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    await eval(code, namespace)  # noqa: S307 - this repository's own README

    assert ran == ["search_web"]
    results = {
        m.name: m for m in namespace["result"]["messages"] if isinstance(m, ToolMessage)
    }
    assert results["search_web"].status == "success"
    assert results["send_email"].status == "error"
    audit = (tmp_path / ".watchlight" / "audit.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line) for line in audit.splitlines() if line.strip()]
    # One event per model call (the scripted model takes two turns). The
    # scripted model makes no HTTP request, so none is recorded.
    model_calls = [e for e in events if e["event_type"] == "api_request_observed"]
    assert len(model_calls) == 2
    for event in model_calls:
        assert event["payload"]["resource"]["resource_type"] == "model"
        assert event["payload"]["method"] == ""
        assert event["payload"]["path"] == ""
        assert "response_status" not in event["payload"]
    decisions = {
        e["payload"]["tool"]["identifier"]: e["payload"]["decision"]
        for e in events
        if e["event_type"] == "tool_call_observed"
    }
    assert decisions == {"search_web": "Allow", "send_email": "Deny"}
