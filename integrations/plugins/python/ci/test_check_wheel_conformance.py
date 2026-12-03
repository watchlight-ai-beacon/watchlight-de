"""Self-tests for check_wheel_conformance.py.

    python3 -m unittest discover -s integrations/plugins/python/ci -p 'test_check_wheel_conformance.py'
"""

from __future__ import annotations

import ast
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import check_dist as cd
import check_wheel_conformance as cwc

PACKAGES = Path(__file__).resolve().parent.parent
OK_REPORT = "OK   invariant 19 (hosted_tools_authorized_before_model_call)\n\n✓ m PASSES the conformance suite\n"
NO_SDK_REPORT = (
    "OK   invariant 1 (x)\n"
    "FAIL invariant 19 (hosted_tools_authorized_before_model_call): "
    f"{cwc.NO_SDK_MESSAGE}\n\n✗ m FAILED conformance\n"
)


class JudgeTest(unittest.TestCase):
    def test_a_pass_is_expected_with_an_sdk(self) -> None:
        self.assertIsNone(cwc.judge(OK_REPORT, 0, sdk_expected=True, sdk_probe=True))

    def test_a_failure_with_an_sdk_is_a_finding(self) -> None:
        self.assertIn("FAIL invariant 19", cwc.judge(NO_SDK_REPORT, 1, sdk_expected=True, sdk_probe=True))
        # exit status alone counts too
        self.assertIsNotNone(cwc.judge(OK_REPORT, 1, sdk_expected=True, sdk_probe=True))
        # a FAIL line with exit 0 counts too
        self.assertIsNotNone(cwc.judge(NO_SDK_REPORT, 0, sdk_expected=True, sdk_probe=True))

    def test_with_no_sdk_only_the_clear_invariant_19_failure_is_expected(self) -> None:
        self.assertIsNone(cwc.judge(NO_SDK_REPORT, 1, sdk_expected=False, sdk_probe=True))

    def test_with_no_sdk_a_pass_or_a_skip_is_a_finding(self) -> None:
        self.assertIsNotNone(cwc.judge(OK_REPORT, 0, sdk_expected=False, sdk_probe=True))
        skipped = "SKIP invariant 19 (x): plugin does not declare it\n"
        self.assertIsNotNone(cwc.judge(skipped, 0, sdk_expected=False, sdk_probe=True))

    def test_with_no_sdk_another_failure_is_a_finding(self) -> None:
        other = "FAIL invariant 19 (x): with every hosted tool allowed, the hook raised ModuleNotFoundError: openai\n"
        self.assertIsNotNone(cwc.judge(other, 1, sdk_expected=False, sdk_probe=True))
        extra = NO_SDK_REPORT + "FAIL invariant 4 (uri): bad\n"
        self.assertIsNotNone(cwc.judge(extra, 1, sdk_expected=False, sdk_probe=True))

    def test_a_plugin_without_an_sdk_probe_must_pass(self) -> None:
        self.assertIsNone(cwc.judge(OK_REPORT, 0, sdk_expected=False, sdk_probe=False))
        self.assertIsNotNone(cwc.judge(NO_SDK_REPORT, 1, sdk_expected=False, sdk_probe=False))


class KnownFailureTest(unittest.TestCase):
    KNOWN = ("FAIL: could not instantiate plugin: X", "why")

    def test_the_known_failure_alone_is_expected(self) -> None:
        self.assertIsNone(cwc.judge_known("FAIL: could not instantiate plugin: X\n", 1, self.KNOWN))

    def test_a_changed_failure_text_is_a_finding(self) -> None:
        self.assertIsNotNone(cwc.judge_known("FAIL: could not instantiate plugin: X needs y\n", 1, self.KNOWN))

    def test_a_pass_is_a_finding_so_the_entry_is_removed(self) -> None:
        self.assertIn("remove it", cwc.judge_known("PASS: all\n", 0, self.KNOWN))

    def test_another_or_a_second_failure_is_a_finding(self) -> None:
        self.assertIsNotNone(cwc.judge_known("FAIL: something else\n", 1, self.KNOWN))
        self.assertIsNotNone(cwc.judge_known(
            "FAIL: could not instantiate plugin: X\nFAIL: invariant 3\n", 1, self.KNOWN))
        self.assertIsNotNone(cwc.judge_known("Traceback\n", 1, self.KNOWN))

    def test_a_known_failure_on_an_sdk_probe_plugin_cannot_run(self) -> None:
        saved = dict(cwc.KNOWN_FAILURES)
        cwc.KNOWN_FAILURES[cwc.SDK_PROBE_PLUGINS[0]] = ("FAIL: x", "y")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                self.assertEqual(cwc.main(["--dist", tmp]), 2)
        finally:
            cwc.KNOWN_FAILURES.clear()
            cwc.KNOWN_FAILURES.update(saved)

    def test_only_published_plugins_without_an_sdk_probe_are_listed(self) -> None:
        for plugin in cwc.KNOWN_FAILURES:
            self.assertIn(plugin, cwc.PLUGINS)
            self.assertNotIn(plugin, cwc.SDK_PROBE_PLUGINS)


class TranslatorOnlyTest(unittest.TestCase):
    def test_msaf_is_translator_only_not_a_known_failure(self) -> None:
        self.assertEqual(cwc.TRANSLATOR_ONLY["watchlight-msaf"],
                         "pure translator; exports no GovernanceTelemetry plugin by design")
        self.assertNotIn("watchlight-msaf", cwc.KNOWN_FAILURES)

    def test_the_adk_known_failure_is_unchanged(self) -> None:
        self.assertIn("watchlight-adk", cwc.KNOWN_FAILURES)

    def test_translator_only_packages_are_published_and_each_has_a_check(self) -> None:
        self.assertEqual(set(cwc.TRANSLATOR_ONLY), set(cwc.TRANSLATOR_CHECKS))
        for package in cwc.TRANSLATOR_ONLY:
            self.assertIn(package, cwc.PLUGINS)
            self.assertNotIn(package, cwc.SDK_PROBE_PLUGINS)
            self.assertNotIn(package, cwc.KNOWN_FAILURES)
            ast.parse(cwc.TRANSLATOR_CHECKS[package])

    def test_translator_only_packages_export_no_plugin_class(self) -> None:
        for package in cwc.TRANSLATOR_ONLY:
            module = cd.PUBLISHED_PLUGINS[package][1]
            for path in (PACKAGES / package / module).rglob("*.py"):
                self.assertNotIn("GovernanceTelemetry", path.read_text(encoding="utf-8"), path)

    def test_the_event_level_check_covers_the_wheel_and_the_server_contract(self) -> None:
        """The check asserts, from the installed wheel, that no module
        exports a GovernanceTelemetry subclass; that execution_started
        never pairs an objective with proxy_inferred or absent; that the
        integer fields fit u16/u32/u64; and that each event encodes as
        UTF-8 with no NUL."""
        script = cwc.TRANSLATOR_CHECKS["watchlight-msaf"]
        for needle in ("pkgutil.walk_packages", "issubclass(value, GovernanceTelemetry)",
                       '("proxy_inferred", "absent")', "2**16 - 1", "2**32 - 1", "2**64 - 1",
                       "ensure_ascii=False", 'b"\\x00" not in body'):
            self.assertIn(needle, script)

    def test_the_event_level_check_is_judged_on_its_ok_line_and_exit(self) -> None:
        self.assertIsNone(cwc.judge_translator("OK translator events: 8 conform\n", 0))
        self.assertIsNotNone(cwc.judge_translator("OK translator events: 8 conform\n", 1))
        self.assertIsNotNone(cwc.judge_translator("OK translator events: 0 conform\n", 0))
        self.assertIsNotNone(cwc.judge_translator("", 0))
        self.assertIsNotNone(cwc.judge_translator("Traceback ...\nConformanceFailure: x\n", 1))

    def test_the_event_level_check_passes_on_this_checkout(self) -> None:
        """Runs each check against the packages of this checkout, when
        they are importable (the plugin jobs install them)."""
        for package, script in cwc.TRANSLATOR_CHECKS.items():
            module = cd.PUBLISHED_PLUGINS[package][1]
            if importlib.util.find_spec(module) is None or importlib.util.find_spec(
                    "watchlight_core_testing") is None:
                self.skipTest(f"{module} or watchlight_core_testing is not installed")
            with tempfile.TemporaryDirectory() as tmp:
                # nosemgrep: community.python.lang.security.audit.dangerous-subprocess-use-audit an argument list, no shell; the interpreter running this test and a script fixed in check_wheel_conformance.py
                proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                                      cwd=tmp, timeout=120, env={**os.environ, "OTEL_SDK_DISABLED": "true"})
            self.assertIsNone(cwc.judge_translator(proc.stdout + proc.stderr, proc.returncode),
                              proc.stdout + proc.stderr)

    def test_a_misfiled_translator_cannot_run(self) -> None:
        saved = dict(cwc.KNOWN_FAILURES)
        cwc.KNOWN_FAILURES["watchlight-msaf"] = ("FAIL: x", "y")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                self.assertEqual(cwc.main(["--dist", tmp]), 2)
        finally:
            cwc.KNOWN_FAILURES.clear()
            cwc.KNOWN_FAILURES.update(saved)
        saved_checks = dict(cwc.TRANSLATOR_CHECKS)
        cwc.TRANSLATOR_CHECKS.clear()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                self.assertEqual(cwc.main(["--dist", tmp]), 2)
        finally:
            cwc.TRANSLATOR_CHECKS.update(saved_checks)


class ProbeProviderTest(unittest.TestCase):
    def test_the_provider_is_read_from_the_invariant_19_line(self) -> None:
        out = "OK   invariant 18 (x)\nOK   invariant 19 (hosted_tools_authorized) probe provider: gemini\n"
        self.assertEqual(cwc.probe_provider(out), "gemini")

    def test_no_line_reads_as_none(self) -> None:
        self.assertIsNone(cwc.probe_provider("OK   invariant 19 (hosted_tools_authorized)\n"))

    def test_every_sdk_names_its_provider(self) -> None:
        self.assertEqual(set(cwc.PROBE_PROVIDER), set(cwc.PROVIDER_SDKS))


class LanesTest(unittest.TestCase):
    def test_an_sdk_probe_plugin_runs_each_sdk_alone_and_none(self) -> None:
        names = [lane.name for lane in cwc.lanes("watchlight-langgraph")]
        self.assertEqual(names, ["as installed", "only anthropic", "only openai", "only google-genai",
                                 "no provider SDK"])

    def test_another_plugin_runs_as_installed(self) -> None:
        self.assertEqual([lane.name for lane in cwc.lanes("watchlight-adk")], ["as installed"])

    def test_every_published_plugin_is_checked(self) -> None:
        self.assertEqual(set(cwc.PLUGINS), set(cd.PUBLISHED_PLUGINS) - set(cwc.NOT_PLUGINS))

    def test_the_sdk_probe_plugins_are_the_ones_whose_hook_uses_the_sdk_client(self) -> None:
        using = set()
        for plugin in cwc.PLUGINS:
            module = cd.PUBLISHED_PLUGINS[plugin][1]
            for path in (PACKAGES / plugin / module).rglob("*.py"):
                if "provider_sdk_client(" in path.read_text(encoding="utf-8"):
                    using.add(plugin)
        self.assertEqual(using, set(cwc.SDK_PROBE_PLUGINS))

    def test_the_no_sdk_message_is_the_test_package_s(self) -> None:
        source = (PACKAGES / "watchlight-agent-sdk-testing" / "watchlight_core_testing" / "conformance.py").read_text(
            encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "HOSTED_TOOL_PROBE_NO_SDK" for t in node.targets
            ):
                self.assertEqual(ast.literal_eval(node.value), cwc.NO_SDK_MESSAGE)
                return
        self.fail("HOSTED_TOOL_PROBE_NO_SDK not found")


class PipCheckTest(unittest.TestCase):
    def test_missing_requirements_are_read(self) -> None:
        out = (
            "langchain-anthropic 1.7.6 requires anthropic, which is not installed.\n"
            "pydantic-ai-slim 2.61.0 has requirement openai>=1, but you have openai 0.1.\n"
            "google-adk 2.5.0 requires google-genai, which is not installed.\n"
        )
        self.assertEqual(
            cwc.missing_requirements(out),
            [("langchain-anthropic", "anthropic"), ("google-adk", "google-genai")],
        )
        self.assertEqual(cwc.missing_requirements("No broken requirements found.\n"), [])


class FindWheelTest(unittest.TestCase):
    def test_exactly_one_wheel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            with self.assertRaises(cwc.CheckError):
                cwc.find_wheel(d, "watchlight-langgraph")
            (d / "watchlight_langgraph-1.0.0-py3-none-any.whl").write_bytes(b"")
            self.assertEqual(cwc.find_wheel(d, "watchlight-langgraph").name,
                             "watchlight_langgraph-1.0.0-py3-none-any.whl")
            (d / "watchlight_langgraph-1.0.1-py3-none-any.whl").write_bytes(b"")
            with self.assertRaises(cwc.CheckError):
                cwc.find_wheel(d, "watchlight-langgraph")


class UsageTest(unittest.TestCase):
    def test_an_unknown_plugin_or_missing_dist_cannot_run(self) -> None:
        self.assertEqual(cwc.main(["--dist", ".", "--plugin", "watchlight-core"]), 2)
        self.assertEqual(cwc.main(["--dist", "/nonexistent-dist-dir"]), 2)


if __name__ == "__main__":
    unittest.main()
