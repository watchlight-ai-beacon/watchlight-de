"""``scripts/check-scope-wording.sh`` — the preflight step that keeps docs/,
examples/ and llms.txt from saying a delegated scope is skipped when a call is
authorized. It passes on the repository and fails on the fixture pages in
``tests/fixtures/scope-wording/``, one of them wrapped across lines, one across
comment lines and one split by code spans and underscores. It also fails on a
phrase near the top of a page larger than 128 KB (a piped ``grep -q`` would
lose that match to SIGPIPE under ``pipefail``), and it fails closed on a
missing path."""

from __future__ import annotations

import pathlib
import shutil
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "check-scope-wording.sh"
FIXTURES = REPO / "tests" / "fixtures" / "scope-wording"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _run(*paths: pathlib.Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(SCRIPT), *map(str, paths)], capture_output=True, text=True, timeout=60)


def test_the_repository_passes():
    out = _run()
    assert out.returncode == 0, out.stderr


def test_the_fixture_pages_fail():
    out = _run(FIXTURES)
    assert out.returncode == 1
    assert "wrong.md" in out.stderr and "wrong.mjs" in out.stderr
    for name in ("wrong-code-spans.md", "wrong-british.md", "wrong-not-consulted-when.md",
                 "wrong-never-at.md", "wrong-checked-at-delegate.md"):
        assert name in out.stderr, name


@pytest.mark.parametrize("name", [
    "wrong.md", "wrong.mjs", "wrong-code-spans.md", "wrong-british.md",
    "wrong-not-consulted-when.md", "wrong-never-at.md", "wrong-checked-at-delegate.md",
])
def test_each_fixture_page_fails_on_its_own(name):
    assert _run(FIXTURES / name).returncode == 1


def test_a_phrase_near_the_top_of_a_large_page_fails(tmp_path):
    page = tmp_path / "large.md"
    filler = "A line of ordinary documentation text that says nothing wrong.\n" * 4096
    page.write_text("# Large\n\nIt is never when a call is authorized.\n\n" + filler)
    assert page.stat().st_size > 128 * 1024
    out = _run(page)
    assert out.returncode == 1, out.stderr
    assert "large.md" in out.stderr


def test_a_large_clean_page_passes(tmp_path):
    page = tmp_path / "large.md"
    page.write_text("# Large\n\n" + "Every call is checked against the scope.\n" * 4096)
    assert _run(page).returncode == 0


def test_a_missing_path_fails_closed(tmp_path):
    out = _run(tmp_path / "missing")
    assert out.returncode == 2
    assert "does not exist" in out.stderr
