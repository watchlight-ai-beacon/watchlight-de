"""The README quickstart runs as written.

The test reads the Python block under ``## Quickstart`` in ``README.md`` and
runs it with the real ``ChatAnthropic`` the block names, its provider
endpoint a local scripted server (``ANTHROPIC_BASE_URL``) and a dummy key.
The section has two Python blocks: the two tools, then the agent; both run
as written, in that order. The policy in the block lets the agent search and
nothing else, so ``search_web`` runs and ``send_email`` is refused, and the
printed lines are the ones the README shows. The compiled
``watchlight-engine`` is required."""

from __future__ import annotations

import contextlib
import io
import json
import pathlib
import re

import pytest

pytest.importorskip("langchain_anthropic")
# CI installs the engine, so a missing engine fails here instead of skipping.
import watchlight_engine  # noqa: E402,F401

from langchain_core.messages import AIMessage  # noqa: E402

from _scripted import ScriptedEndpoint  # noqa: E402

README = pathlib.Path(__file__).resolve().parents[1] / "README.md"
BLOCK = re.compile(r"^```(python|text)\n(.*?)^```[ \t]*$", re.S | re.M)


def _section() -> list:
    text = README.read_text(encoding="utf-8")
    start = text.index("\n## Quickstart\n")
    return BLOCK.findall(text[start : text.index("\n## ", start + 1)])


def _tools_block() -> str:
    tools, _agent = [body for kind, body in _section() if kind == "python"]
    return tools


def _quickstart() -> str:
    _tools, agent = [body for kind, body in _section() if kind == "python"]
    return agent


def _expected_output() -> list:
    (out,) = [body for kind, body in _section() if kind == "text"]
    return out.strip().splitlines()


def test_the_readme_quickstart_is_at_most_ten_lines():
    lines = [ln for ln in _quickstart().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    assert 5 <= len(lines) <= 10, lines


def test_the_readme_quickstart_runs_as_written(tmp_path, monkeypatch):
    ran = []
    namespace: dict = {}
    # nosemgrep: community.python.lang.security.audit.exec-detected runs this repository's own README quickstart, a checked-in file under review, in a test only
    exec(compile(_tools_block(), str(README), "exec"), namespace)  # noqa: S102 - this repository's own README
    for name in ("search_web", "send_email"):
        body = namespace[name].func

        def recorded(*args, _name=name, _body=body, **kwargs):
            ran.append(_name)
            return _body(*args, **kwargs)

        namespace[name].func = recorded

    endpoint = ScriptedEndpoint(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_web", "args": {"query": "Q3 filings"}, "id": "toolu_1"},
                    {"name": "send_email", "args": {"to": "a@example.com", "body": "b"}, "id": "toolu_2"},
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    try:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", endpoint.url)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-key")
        monkeypatch.chdir(tmp_path)  # the quickstart writes .watchlight/audit.jsonl
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            # nosemgrep: community.python.lang.security.audit.exec-detected runs this repository's own README quickstart, a fixed file under review, in a test only
            exec(compile(_quickstart(), str(README), "exec"), namespace)  # noqa: S102 - this repository's own README
    finally:
        endpoint.close()

    assert ran == ["search_web"]
    lines = printed.getvalue().strip().splitlines()
    assert lines == _expected_output()
    assert lines[0] == "search_web success results for Q3 filings"
    assert len(endpoint.requests) == 2, "two model turns, both sent to the provider"

    audit = (tmp_path / ".watchlight" / "audit.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line) for line in audit.splitlines() if line.strip()]
    decisions = {
        e["payload"]["tool"]["identifier"]: e["payload"]["decision"]
        for e in events
        if e["event_type"] == "tool_call_observed"
    }
    assert decisions == {"search_web": "Allow", "send_email": "Deny"}
    model_calls = [e for e in events if e["event_type"] == "api_request_observed"]
    assert len(model_calls) == 2
    assert all(e["payload"]["resource"]["resource_type"] == "model" for e in model_calls)
    assert "Q3 filings" not in audit and "a@example.com" not in audit
