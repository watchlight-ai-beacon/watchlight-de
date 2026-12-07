"""The README quickstart runs as written.

A README sample is an instruction: a reader copies it. This test reads the
first ``python`` block under ``## Quickstart`` in the package README, runs
it against the Developer Edition engine, and compares what it prints with
the ``text`` block the README shows after it. The program drives a
``StateGraph`` whose ``ToolNode`` holds two tools: the policy allows
``search_web``, so it runs, and denies ``send_email``, so ``ToolDenied`` is
raised before its body runs.

The engine is required here. Without it the test fails; it never skips.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import runpy
from pathlib import Path

_README = Path(__file__).resolve().parent.parent / "README.md"
_FENCE = re.compile(r"^(`{3,})([^\s`]*)[^\n]*\n(.*?)^\1[ \t]*$", re.S | re.M)


def _quickstart_blocks() -> tuple[str, str]:
    text = _README.read_text(encoding="utf-8")
    start = text.index("## Quickstart")
    end = text.index("\n## ", start + 1)
    blocks = list(_FENCE.finditer(text, start, end))
    code = next(m.group(3) for m in blocks if m.group(2) == "python")
    shown = next(m.group(3) for m in blocks if m.group(2) == "text")
    return code, shown


def test_the_quickstart_is_one_complete_program():
    code, _ = _quickstart_blocks()
    for needed in (
        "StateGraph(",
        "ToolNode(",
        "async with await plugin.start_run(",
        "handle.callback_handler(declared_intent_objective=",
        'config={"callbacks": [cb]}',
        "except ToolDenied",
    ):
        assert needed in code, needed


def test_the_quickstart_prints_what_the_readme_says(tmp_path, monkeypatch):
    code, shown = _quickstart_blocks()
    monkeypatch.chdir(tmp_path)  # the quickstart writes .watchlight/audit.jsonl
    script = tmp_path / "readme_quickstart.py"
    script.write_text(code, encoding="utf-8")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        runpy.run_path(str(script), run_name="__readme__")
    assert out.getvalue().splitlines() == shown.strip().splitlines()
    assert shown.strip().splitlines() == ["search_web ran: Q3 filings", "denied: send_email"]
    events = [
        json.loads(line)
        for line in (tmp_path / ".watchlight" / "audit.jsonl").read_text().splitlines()
        if line.strip()
    ]
    starts = [e for e in events if e["event_type"] == "execution_started"]
    assert len(starts) == 1
    assert starts[0]["payload"]["intent_objective"] == "Collect the Q3 filings"
    assert starts[0]["payload"]["intent_provenance"] == "declared"
    decisions = {
        (e["payload"]["tool"]["identifier"], e["payload"]["decision"])
        for e in events
        if e["event_type"] == "tool_call_observed"
    }
    assert decisions == {("search_web", "Allow"), ("send_email", "Deny")}
