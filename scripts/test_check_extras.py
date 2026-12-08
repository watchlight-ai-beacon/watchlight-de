"""Tests for check_extras.py: the rules it applies to a resolution, offline.

    cd scripts && python -m unittest -v test_check_extras
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from packaging.version import Version

import check_extras as ce

BASE = ["watchlight-engine>=0.2.4,<0.3"]


def releases(*versions, requires_python=">=3.10"):
    return [ce.Release(Version(v), requires_python) for v in versions]


RELEASES = {
    "watchlight-engine": releases("0.2.4", "0.2.5", requires_python=">=3.9"),
    "watchlight-langgraph": releases("0.5.1", "0.5.5", "0.5.6"),
    "watchlight-agent-sdk": releases("0.10.1", "0.11.0", "0.12.3", "0.12.4"),
}


def resolved(**pins):
    return {name.replace("_", "-"): Version(v) for name, v in pins.items()}


class EvaluateTest(unittest.TestCase):
    def test_the_current_releases_pass(self) -> None:
        extra = ["watchlight-langgraph>=0.5.6,<0.6", "watchlight-agent-sdk>=0.12.4,<0.13"]
        pins = resolved(watchlight_engine="0.2.5", watchlight_langgraph="0.5.6", watchlight_agent_sdk="0.12.4")
        self.assertEqual(ce.evaluate("langgraph", BASE, extra, pins, RELEASES, "3.12"), [])

    def test_a_stale_plugin_in_its_line_fails(self) -> None:
        # The 0.15.0 shape: the SDK cap holds the plugin at 0.5.1.
        extra = ["watchlight-langgraph>=0.5.1,<0.6", "watchlight-agent-sdk>=0.10.1,<0.11"]
        pins = resolved(watchlight_engine="0.2.5", watchlight_langgraph="0.5.1", watchlight_agent_sdk="0.10.1")
        problems = ce.evaluate("langgraph", BASE, extra, pins, RELEASES, "3.12")
        self.assertTrue(any("watchlight-langgraph resolved 0.5.1, but 0.5.6" in p for p in problems), problems)
        self.assertTrue(any("watchlight-agent-sdk 0.12.4 is published" in p for p in problems), problems)

    def test_a_newer_minor_outside_the_declared_range_fails(self) -> None:
        published = dict(RELEASES, **{"watchlight-langgraph": releases("0.5.6", "0.6.0")})
        extra = ["watchlight-langgraph>=0.5.6,<0.6", "watchlight-agent-sdk>=0.12.4,<0.13"]
        pins = resolved(watchlight_engine="0.2.5", watchlight_langgraph="0.5.6", watchlight_agent_sdk="0.12.4")
        problems = ce.evaluate("langgraph", BASE, extra, pins, published, "3.12")
        # The range now also admits only an older line than the newest.
        self.assertEqual(
            problems,
            [
                "[langgraph] watchlight-langgraph: the declared <0.6,>=0.5.6 admits 0.5.6, older than the 0.6 line of the newest release 0.6.0",
                "[langgraph] watchlight-langgraph 0.6.0 is published for Python 3.12, but the extra declares <0.6,>=0.5.6",
            ],
        )

    def test_a_stale_transitive_package_fails(self) -> None:
        extra = ["watchlight-langgraph>=0.5.6,<0.6"]
        pins = resolved(watchlight_engine="0.2.5", watchlight_langgraph="0.5.6", watchlight_agent_sdk="0.12.3")
        problems = ce.evaluate("langgraph", BASE, extra, pins, RELEASES, "3.12")
        self.assertEqual(
            problems,
            ["[langgraph] watchlight-agent-sdk resolved 0.12.3, but 0.12.4 is the newest 0.12 release for Python 3.12"],
        )

    def test_an_extra_without_a_watchlight_package_fails(self) -> None:
        # The old [deepagents] extra: the framework only.
        problems = ce.evaluate("deepagents", BASE, ["deepagents>=0.7"], resolved(watchlight_engine="0.2.5"), RELEASES, "3.12")
        self.assertEqual(problems, ["[deepagents] resolves no watchlight-* package of its own"])

    def test_a_declared_package_that_was_not_resolved_fails(self) -> None:
        extra = ["watchlight-langgraph>=0.5.6,<0.6"]
        problems = ce.evaluate("langgraph", BASE, extra, resolved(watchlight_engine="0.2.5"), RELEASES, "3.12")
        self.assertIn("[langgraph] watchlight-langgraph is declared (<0.6,>=0.5.6) but was not resolved", problems)

    def test_a_resolution_outside_the_declared_range_fails(self) -> None:
        extra = ["watchlight-langgraph>=0.5.6,<0.6"]
        pins = resolved(watchlight_engine="0.2.5", watchlight_langgraph="0.5.5")
        problems = ce.evaluate("langgraph", BASE, extra, pins, RELEASES, "3.12")
        self.assertIn("[langgraph] watchlight-langgraph resolved 0.5.5, outside the declared <0.6,>=0.5.6", problems)

    def test_a_package_without_a_release_list_fails(self) -> None:
        extra = ["watchlight-mcp>=0.4.4"]
        pins = resolved(watchlight_engine="0.2.5", watchlight_mcp="0.4.4")
        problems = ce.evaluate("mcp", BASE, extra, pins, RELEASES, "3.12")
        self.assertEqual(problems, ["[mcp] watchlight-mcp: no published release list was read"])

    def test_a_floor_that_admits_an_older_line_fails(self) -> None:
        # pip resolves the newest release, so the resolution passes; the
        # floor still lets 0.5.x in.
        published = dict(RELEASES, **{"watchlight-langgraph": releases("0.5.1", "0.5.6", "0.6.0")})
        extra = ["watchlight-langgraph>=0.5.1,<0.7", "watchlight-agent-sdk>=0.12.4,<0.13"]
        pins = resolved(watchlight_engine="0.2.5", watchlight_langgraph="0.6.0", watchlight_agent_sdk="0.12.4")
        problems = ce.evaluate("langgraph", BASE, extra, pins, published, "3.12")
        self.assertEqual(
            problems,
            ["[langgraph] watchlight-langgraph: the declared <0.7,>=0.5.1 admits 0.5.1, older than the 0.6 line of the newest release 0.6.0"],
        )

    def test_an_sdk_floor_below_the_newest_line_fails(self) -> None:
        extra = ["watchlight-langgraph>=0.5.6,<0.6", "watchlight-agent-sdk>=0.10.1,<0.13"]
        pins = resolved(watchlight_engine="0.2.5", watchlight_langgraph="0.5.6", watchlight_agent_sdk="0.12.4")
        problems = ce.evaluate("langgraph", BASE, extra, pins, RELEASES, "3.12")
        self.assertEqual(
            problems,
            ["[langgraph] watchlight-agent-sdk: the declared <0.13,>=0.10.1 admits 0.10.1, older than the 0.12 line of the newest release 0.12.4"],
        )

    def test_a_floor_is_checked_for_every_python(self) -> None:
        # A release only another Python can install still counts: the floor
        # is a property of the declared range, not of one interpreter.
        published = dict(RELEASES, **{"watchlight-langgraph": releases("0.5.6", requires_python=">=3.9") + releases("0.6.0", requires_python=">=3.13")})
        extra = ["watchlight-langgraph>=0.5.6,<0.7"]
        pins = resolved(watchlight_engine="0.2.5", watchlight_langgraph="0.5.6")
        problems = ce.evaluate("langgraph", BASE, extra, pins, published, "3.12")
        self.assertIn(
            "[langgraph] watchlight-langgraph: the declared <0.7,>=0.5.6 admits 0.5.6, older than the 0.6 line of the newest release 0.6.0",
            problems,
        )

    def test_a_range_that_admits_no_release_fails(self) -> None:
        extra = ["watchlight-langgraph>=0.9,<1"]
        pins = resolved(watchlight_engine="0.2.5", watchlight_langgraph="0.5.6")
        problems = ce.evaluate("langgraph", BASE, extra, pins, RELEASES, "3.12")
        self.assertIn("[langgraph] watchlight-langgraph: the declared <1,>=0.9 admits no published release", problems)

    def test_releases_for_another_python_do_not_count(self) -> None:
        published = dict(RELEASES, **{"watchlight-langgraph": releases("0.5.5") + releases("0.5.6", requires_python=">=3.13")})
        extra = ["watchlight-langgraph>=0.5.5,<0.6"]
        pins = resolved(watchlight_engine="0.2.5", watchlight_langgraph="0.5.5")
        self.assertEqual(ce.evaluate("langgraph", BASE, extra, pins, published, "3.12"), [])
        self.assertTrue(ce.evaluate("langgraph", BASE, extra, pins, published, "3.13"))


class ReleaseListTest(unittest.TestCase):
    def test_prereleases_yanked_and_sdist_only_releases_are_ignored(self) -> None:
        wheel = {"packagetype": "bdist_wheel", "requires_python": ">=3.10", "yanked": False}
        document = {
            "releases": {
                "0.5.6": [wheel],
                "0.6.0rc1": [wheel],
                "0.6.0": [dict(wheel, yanked=True)],
                "0.7.0": [{"packagetype": "sdist", "yanked": False}],
                "not-a-version": [wheel],
            }
        }
        self.assertEqual([r.version for r in ce.releases_from_pypi_json(document)], [Version("0.5.6")])

    def test_an_unreadable_release_list_is_an_error(self) -> None:
        for document in ({}, {"releases": None}, {"releases": {"1.0": None}}):
            with self.assertRaises(ce.CheckError):
                ce.releases_from_pypi_json(document)

    def test_an_unreadable_requires_python_is_not_support(self) -> None:
        self.assertFalse(ce.supports(ce.Release(Version("1.0"), "not a specifier"), "3.12"))
        self.assertTrue(ce.supports(ce.Release(Version("1.0"), None), "3.12"))


class RequirementTest(unittest.TestCase):
    def test_only_plain_requirements_are_accepted(self) -> None:
        for text in ("-e .", "--index-url https://example.invalid/simple", "", "x @ https://example.invalid/x.whl", "watchlight[all]", "a>>1"):
            with self.assertRaises(ce.CheckError, msg=text):
                ce.checked_requirement(text)

    def test_a_pyproject_with_an_option_in_an_extra_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pyproject.toml"
            path.write_text(
                '[project]\nname = "watchlight"\ndependencies = []\n'
                '[project.optional-dependencies]\nx = ["--extra-index-url https://example.invalid"]\n',
                encoding="utf-8",
            )
            with self.assertRaises(ce.CheckError):
                ce.read_extras(path)

    def test_the_report_is_read_for_watchlight_packages_only(self) -> None:
        report = {
            "install": [
                {"metadata": {"name": "Watchlight_LangGraph", "version": "0.5.6"}},
                {"metadata": {"name": "langgraph", "version": "1.2.15"}},
            ]
        }
        self.assertEqual(ce.resolved_from_report(report), {"watchlight-langgraph": Version("0.5.6")})
        with self.assertRaises(ce.CheckError):
            ce.resolved_from_report({"install": [{"metadata": {"name": "watchlight-x"}}]})


#: The releases published when the extras last moved, as the newest PyPI
#: lists for every watchlight-* package the extras name (offline).
CURRENT = {
    "watchlight-engine": releases("0.2.4", "0.2.5", requires_python=">=3.9"),
    "watchlight-agent-sdk": releases("0.10.1", "0.11.0", "0.12.4", "0.12.5", "0.12.6"),
    "watchlight-langgraph": releases("0.5.1", "0.5.6", "0.6.0", "0.7.0"),
    "watchlight-pydantic-ai": releases("0.4.1", "0.5.0", "0.5.1", requires_python=">=3.11"),
    "watchlight-claude-agent": releases("0.2.1", "0.3.2"),
    "watchlight-deepagents": releases("0.1.2", "0.2.1", requires_python=">=3.11"),
    "watchlight-mcp": releases("0.4.4"),
}


class RepositoryTest(unittest.TestCase):
    def test_the_real_pyproject_passes_against_the_current_releases(self) -> None:
        base, extras = ce.read_extras(ce.ROOT / "pyproject.toml")
        for name, requirements in extras.items():
            # What pip resolves: the newest release of every declared package.
            pins = {
                package: max(r.version for r in CURRENT[package])
                for package in ce.declared_ranges([*base, *requirements])
            }
            if "watchlight-agent-sdk" not in pins and name != "mcp":
                pins["watchlight-agent-sdk"] = Version("0.12.6")
            self.assertEqual(ce.evaluate(name, base, requirements, pins, CURRENT, "3.12"), [], name)


class RepositoryExtrasTest(unittest.TestCase):
    def test_every_extra_of_this_repository_reads(self) -> None:
        base, extras = ce.read_extras(ce.ROOT / "pyproject.toml")
        self.assertTrue(base)
        for name in ("langgraph", "pydantic-ai", "claude-agent", "deepagents", "sdk", "all"):
            self.assertIn(name, extras)
            self.assertTrue(ce.declared_ranges(extras[name]), name)


if __name__ == "__main__":
    unittest.main()
