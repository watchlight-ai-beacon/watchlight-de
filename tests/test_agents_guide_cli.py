"""`watchlight agents-guide` prints the integration guide that ships in the package.

The guide is generated from docs/agents/integrate.md by scripts/gen_llms.py
(whose --check keeps the copy current); these tests pin that the command
prints the packaged file and that the wheel is told to include it.
"""

import pathlib
import re

import pytest

from watchlight import cli

ROOT = pathlib.Path(__file__).resolve().parents[1]
PACKAGED = ROOT / "src" / "watchlight" / "_agent_guide.md"


def test_agents_guide_prints_the_packaged_guide(capsys):
    assert cli.main(["agents-guide"]) == 0
    out = capsys.readouterr().out
    assert out == PACKAGED.read_text(encoding="utf-8")
    assert "# Integrate Watchlight into an AI agent" in out
    assert "## Fail-closed rules" in out


def test_the_packaged_guide_links_absolutely():
    # Read outside the repository, a relative link leads nowhere.
    text = PACKAGED.read_text(encoding="utf-8")
    relative = re.findall(r"\]\((?!https://|#)([^)]+)\)", text)
    assert relative == []


def test_the_wheel_includes_the_guide():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    section = pyproject.split("[tool.setuptools.package-data]", 1)
    assert len(section) == 2, "pyproject.toml must declare the package data"
    assert re.search(r'^watchlight = \[[^\]]*"_agent_guide\.md"', section[1], re.M)


@pytest.mark.parametrize("kind", ["missing", "directory", "not utf-8"])
def test_an_unreadable_guide_exits_2_with_one_line(kind, tmp_path, monkeypatch, capsys):
    guide = tmp_path / "_agent_guide.md"
    if kind == "directory":
        guide.mkdir()
    elif kind == "not utf-8":
        guide.write_bytes(b"# Guide \xff\xfe\n")
    monkeypatch.setattr(cli, "_AGENT_GUIDE", guide)
    assert cli.main(["agents-guide"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.count("\n") == 1
    assert captured.err.startswith("watchlight agents-guide: ")
