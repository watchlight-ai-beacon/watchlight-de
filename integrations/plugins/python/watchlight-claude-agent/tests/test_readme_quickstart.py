"""The README quickstart runs as written.

A README sample is an instruction: a reader copies it. This test reads the
first ``python`` block under ``## Quickstart`` in the package README, runs
it against the Developer Edition engine, and compares what it prints with
the ``text`` block the README shows after it.

The engine is required here. Without it the test fails; it never skips.
"""

from __future__ import annotations

import contextlib
import io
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


def test_the_quickstart_is_short():
    code, _ = _quickstart_blocks()
    lines = [line for line in code.splitlines() if line.strip()]
    assert 5 <= len(lines) <= 10, lines


def test_the_quickstart_prints_what_the_readme_says(tmp_path, monkeypatch):
    code, shown = _quickstart_blocks()
    monkeypatch.chdir(tmp_path)  # the quickstart writes .watchlight/audit.jsonl
    script = tmp_path / "readme_quickstart.py"
    script.write_text(code, encoding="utf-8")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        runpy.run_path(str(script), run_name="__readme__")
    assert out.getvalue().split() == shown.split()
    assert shown.split() == ["True", "False"]
    assert (tmp_path / ".watchlight" / "audit.jsonl").is_file()
