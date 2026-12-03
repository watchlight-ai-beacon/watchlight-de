"""Tests for newest_frameworks.py: what the newest-frameworks lane hands to
``pip install -r`` is a plain requirement or nothing at all."""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import newest_frameworks as nf

HERE = Path(__file__).resolve().parent


class CheckedTest(unittest.TestCase):
    def test_a_plain_requirement_passes(self) -> None:
        for text in ("pydantic-ai>=2.61,<3", "mcp[cli]>=1.30,<2", 'httpx>=0.27 ; python_version >= "3.10"'):
            self.assertEqual(nf.checked(text), text)

    def test_a_pip_option_fails(self) -> None:
        for text in ("-e .", "--index-url https://example.invalid/simple", "-r other.txt"):
            with self.assertRaises(nf.BadRequirement):
                nf.checked(text)

    def test_a_direct_url_fails(self) -> None:
        with self.assertRaises(nf.BadRequirement):
            nf.checked("pydantic-ai @ https://example.invalid/pydantic_ai.whl")

    def test_a_line_that_does_not_parse_fails(self) -> None:
        for text in ("", "pydantic-ai>>2", "not a requirement at all"):
            with self.assertRaises(nf.BadRequirement):
                nf.checked(text)

    def test_watchlight_packages_are_left_out(self) -> None:
        self.assertEqual(
            nf.framework_requirements(["watchlight-agent-sdk>=0.12.2,<0.13", "langgraph>=1.0.10", "langgraph>=1.0.10"]),
            ["langgraph>=1.0.10"],
        )


class MainTest(unittest.TestCase):
    def _run(self, base: Path) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = nf.main(["newest_frameworks.py", str(base)])
        return code, out.getvalue()

    def test_the_repository_plugins_give_their_framework_ranges(self) -> None:
        code, out = self._run(HERE.parent)
        self.assertEqual(code, 0)
        names = {line.split(">")[0].split("<")[0].split("=")[0].split("[")[0] for line in out.split()}
        self.assertTrue({"pydantic-ai", "langchain-core", "deepagents", "strands-agents", "google-adk"} <= names)
        self.assertFalse(any(line.startswith("watchlight-") for line in out.splitlines()))

    def test_a_bad_requirement_in_a_pyproject_stops_the_lane(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for name in nf.PLUGINS:
                (base / f"watchlight-{name}").mkdir()
                deps = '["pkg @ https://example.invalid/pkg.whl"]' if name == "adk" else '["langgraph>=1.0.10"]'
                (base / f"watchlight-{name}" / "pyproject.toml").write_text(f"[project]\ndependencies = {deps}\n")
            code, out = self._run(base)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")


if __name__ == "__main__":
    unittest.main()
