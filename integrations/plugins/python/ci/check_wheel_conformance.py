#!/usr/bin/env python3
"""Run the conformance suite against each plugin's built wheel, installed alone.

WHY
===
The plugin jobs install every package of this directory into one venv from one
lock, so a plugin that needs a package it never declares still passes there.
A user who runs `pip install <plugin> watchlight-agent-sdk-testing` gets only
what the wheels declare. This check installs what a user installs and runs
what a user runs: `watchlight-conformance <module>`.

The hosted-tool check (invariant 19) sends its probe through whichever
supported provider SDK is installed (anthropic, openai or google-genai). A
plugin does not depend on any of them, so this check also runs it with each
SDK installed by itself, and with none, where it must fail with a clear
message and never be skipped.

WHAT IT CHECKS
==============
For every published plugin (every package of check_dist.PUBLISHED_PLUGINS but
the SDK and its test package), in a fresh venv of its own, installed with no
index from the built wheels of this commit and from the hash-checked wheels of
the locks (ci/plugins.txt, ci/engine.txt):

  * as installed: `pip install <wheel> <watchlight-agent-sdk-testing wheel>`
    and conformance must pass. For a plugin whose hook sends through a
    provider SDK (SDK_PROBE_PLUGINS) with none installed, it must instead
    fail invariant 19 with the no-SDK message and nothing else;
  * for a plugin in SDK_PROBE_PLUGINS, once with each provider SDK installed
    by itself (the others removed) and once with none: each SDK lane must
    pass, the no-SDK lane must fail as above. A lane that cannot be installed
    (a dependency of the plugin requires an SDK the lane removes, as
    `pip check` reports) is reported and not run; every plugin must still
    run at least one lane that passes;
  * a plugin in KNOWN_FAILURES must fail with exactly its known FAIL line
    and nothing else; if it passes, the entry must be removed;
  * a package in TRANSLATOR_ONLY exports no plugin class by design, so the
    plugin conformance runner does not apply to it. Its lane instead
    translates a fixed set of captures with the installed wheel and checks
    every event with the test package's event-level assertions
    (assert_payload_matches_schema, assert_canonical_event).

Every finding is printed. Exit code 0 = every lane as expected, 1 = findings,
2 = the check could not run (no wheel, a download failed, bad usage).
Fail-closed: a check that cannot run has not passed.

USAGE
=====
    # Build the wheels first (check_dist.py keeps them with --out).
    python3 integrations/plugins/python/ci/check_dist.py --build --out DIST
    python3 integrations/plugins/python/ci/check_wheel_conformance.py --dist DIST [--plugin watchlight-langgraph ...]

    # Reuse lock wheels already downloaded to WHEELHOUSE.
    python3 integrations/plugins/python/ci/check_wheel_conformance.py --dist DIST --wheelhouse WHEELHOUSE
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import check_dist as cd

HERE = Path(__file__).resolve().parent
#: Published packages that are not plugins: the SDK and the test package
#: that ships the conformance runner.
NOT_PLUGINS = ("watchlight-core", "watchlight-agent-sdk-testing")
#: Published packages that are pure translators by design: they map a
#: framework's captures to canonical events, enforce nothing, and export no
#: GovernanceTelemetry plugin class, so the plugin conformance runner does
#: not apply. package -> why. Each is checked at the event level instead
#: (TRANSLATOR_CHECKS). Not a pending failure: see KNOWN_FAILURES for those.
TRANSLATOR_ONLY: dict[str, str] = {
    "watchlight-msaf": "pure translator; exports no GovernanceTelemetry plugin by design",
}
#: The event-level check each TRANSLATOR_ONLY package runs from its wheel:
#: a script for the venv's interpreter that prints one OK line and exits 0
#: when every event conforms.
TRANSLATOR_CHECKS: dict[str, str] = {
    "watchlight-msaf": """\
import importlib
import json
import pkgutil

import watchlight_msaf
from watchlight_core import GovernanceTelemetry
from watchlight_core_testing import assert_canonical_event, assert_payload_matches_schema
from watchlight_msaf import translate_msaf_events

# Translator only, from the installed wheel: no module exports a plugin class.
for info in pkgutil.walk_packages(watchlight_msaf.__path__, "watchlight_msaf."):
    module = importlib.import_module(info.name)
    for name, value in vars(module).items():
        assert not (isinstance(value, type) and issubclass(value, GovernanceTelemetry)), f"{info.name}.{name}"
for name, value in vars(watchlight_msaf).items():
    assert not (isinstance(value, type) and issubclass(value, GovernanceTelemetry)), name

BAD = "\\udfff" "\\ud800" "\\x00"
captures = [
    {"hook": "workflow_run_start", "intent_objective": "Summarise Q3", "intent_category": "research", "depth": 0},
    {"hook": "agent_step_start", "messages": [{"role": "user", "content": "drill in"}], "depth": 1},
    {"hook": "workflow_run_start", "intent_objective": "x", "intent_provenance": "proxy_inferred", "depth": 2**40},
    {"hook": "workflow_run_start", "intent_objective": "x", "intent_provenance": "absent"},
    {"hook": "tool_invocation_start", "tool_name": "fetch_news", "tool_args": {"q": "x", BAD: 1}},
    {"hook": "tool_invocation_complete", "tool_name": "fetch_news", "decision": "Allow", "duration_ms": 5,
     "tool_args": {"q": "x", BAD: 1}},
    {"hook": "tool_invocation_complete", "tool_name": {"not": "a name"}, "duration_ms": -1, "action_verb": BAD},
    {"hook": "chat_completion_request", "model": "gpt-4o"},
    {"hook": "chat_completion_complete", "model": "gpt-4o", "response_status": 200, "duration_ms": 9},
    {"hook": "chat_completion_complete", "model": "https://u:pw@h/?q=1", "response_status": 70000,
     "duration_ms": 2**80},
    {"hook": "agent_step_complete", "duration_ms": 20, "actions_taken": 1, "tools_used": ["fetch_news"]},
    {"hook": "workflow_run_error", "error": "x", "error_type": "TimeoutError", "duration_ms": 30},
    {"hook": "workflow_run_complete", "duration_ms": True, "actions_taken": -3, "outcome": "done" + BAD},
]
events = translate_msaf_events(captures=captures, execution_id="exec-conformance", agent_id="agent-conformance",
                               parent_execution_id="exec-parent", root_execution_id="exec-root")
assert [e["event_type"] for e in events] == [
    "execution_started", "execution_started", "execution_started", "execution_started", "plan_observed",
    "tool_call_observed", "tool_call_observed", "api_request_observed", "api_request_observed",
    "execution_completed", "execution_failed", "execution_completed",
], [e["event_type"] for e in events]
RANGES = {"depth": 2**32 - 1, "actions_taken": 2**32 - 1, "actions_denied": 2**32 - 1,
          "duration_ms": 2**64 - 1, "response_status": 2**16 - 1}
for event in events:
    assert_payload_matches_schema(event)
    assert_canonical_event(event, expected_source="msaf.callback", expected_uri_prefix="msaf://")
    body = json.dumps(event, ensure_ascii=False).encode("utf-8")
    assert b"\\x00" not in body and b"\\\\u0000" not in body, event["event_type"]
    payload = event["payload"]
    for key, top in RANGES.items():
        if key in payload:
            value = payload[key]
            assert type(value) is int and 0 <= value <= top, (event["event_type"], key, value)
    if event["event_type"] == "execution_started":
        has_objective = payload.get("intent_objective") is not None
        provenance = payload.get("intent_provenance")
        assert provenance not in ("proxy_inferred", "absent"), provenance
        assert has_objective == (provenance is not None), payload
print(f"OK translator events: {len(events)} conform")
""",
}
TESTING = "watchlight-agent-sdk-testing"
PLUGINS = tuple(p for p in cd.PUBLISHED_PLUGINS if p not in NOT_PLUGINS)
#: Plugins whose hosted-tool hook sends the probe through a provider SDK.
SDK_PROBE_PLUGINS = (
    "watchlight-deepagents",
    "watchlight-langchain",
    "watchlight-langgraph",
    "watchlight-pydantic-ai",
)
#: The provider SDKs the probe can send through (distribution names).
PROVIDER_SDKS = ("anthropic", "openai", "google-genai")
#: The provider the probe reports for each SDK distribution.
PROBE_PROVIDER = {"anthropic": "anthropic", "openai": "openai", "google-genai": "gemini"}
_PROBE_PROVIDER_LINE = re.compile(r"^OK\s+invariant 19 \(.*\) probe provider: (\S+)\s*$", re.M)


def probe_provider(output: str) -> str | None:
    """The provider a passing invariant 19 reports its probe sent through."""
    found = _PROBE_PROVIDER_LINE.findall(output)
    return found[-1] if found else None
#: The invariant 19 failure with no provider SDK installed (the text of
#: watchlight_core_testing.conformance.HOSTED_TOOL_PROBE_NO_SDK).
NO_SDK_MESSAGE = (
    "the hosted-tool conformance check needs one provider SDK installed "
    "(anthropic, openai or google-genai)"
)
#: Plugins whose conformance from the wheel fails today for a known reason:
#: plugin -> (its one FAIL line, exactly; why). Such a plugin's lane must
#: fail with exactly that line and nothing else. Any other result is a
#: finding, a pass included, so an entry is removed once the plugin passes.
#: A plugin in SDK_PROBE_PLUGINS is never listed: its no-SDK lane must
#: always fail invariant 19 as it must. Every known failure is printed, and
#: written to the job summary, on every run.
KNOWN_FAILURES: dict[str, tuple[str, str]] = {
    "watchlight-adk": (
        "FAIL: could not instantiate plugin: WatchlightPlugin requires an explicit governed identity. "
        "Pass agent_slug='<registered-slug>' (the ROOT agent's registered Watchlight slug) and "
        "root_agent_name='<the root ADK agent.name>', plus subagent_slugs={'<adk agent.name>': "
        "'<registered-slug>'} for every other agent in the tree. The slug is never derived from an ADK "
        "agent's display name: a derived slug that resolves would run the agent under another registered "
        "agent's identity, trust state and policies.",
        "the plugin needs its governed identity at construction, which the conformance runner does not pass",
    ),
}
#: The locks the third-party wheels come from.
LOCKS = (HERE / "plugins.txt", HERE / "engine.txt")
#: Lines of a failed step's output that are printed.
TAIL = 40
#: Seconds one pip or conformance step may take.
STEP_TIMEOUT = 900
_NOT_INSTALLED = re.compile(r"^(\S+) \S+ requires (\S+), which is not installed\.$", re.M)


class CheckError(Exception):
    pass


@dataclass(frozen=True)
class Lane:
    """One installed state of a plugin: ``keep`` names the one provider SDK
    left installed (``None``: none), or the lane is ``as_installed``."""

    name: str
    keep: str | None = None
    as_installed: bool = False


def judge_translator(output: str, returncode: int) -> str | None:
    """The finding for a TRANSLATOR_ONLY package's event-level check, or
    ``None`` when it passed (exit 0 and its OK line)."""
    if returncode == 0 and re.search(r"^OK translator events: [1-9][0-9]* conform$", output, re.M):
        return None
    return "event-level conformance failed:\n" + _tail(output)


def lanes(plugin: str) -> list[Lane]:
    out = [Lane("as installed", as_installed=True)]
    if plugin in SDK_PROBE_PLUGINS:
        out += [Lane(f"only {sdk}", keep=sdk) for sdk in PROVIDER_SDKS]
        out.append(Lane("no provider SDK"))
    return out


def _tail(text: str) -> str:
    return "\n".join(text.splitlines()[-TAIL:])


def find_wheel(dist_dir: Path, plugin: str) -> Path:
    """The one wheel of ``plugin`` in ``dist_dir``; none or several is an error."""
    dist = cd.PUBLISHED_PLUGINS[plugin][0]
    wheels = sorted(dist_dir.glob(f"{cd._underscored(dist)}-*.whl"))
    if len(wheels) != 1:
        raise CheckError(f"{dist_dir}: expected one {dist} wheel, found {len(wheels)}")
    return wheels[0]


def report_failures(output: str) -> list[str]:
    """The FAIL lines of a conformance report."""
    return [line.strip() for line in output.splitlines() if line.lstrip().startswith("FAIL")]


def missing_requirements(pip_check: str) -> list[tuple[str, str]]:
    """``(distribution, requirement)`` for each requirement `pip check`
    reports as not installed."""
    return _NOT_INSTALLED.findall(pip_check)


def judge_known(output: str, returncode: int, known: tuple[str, str]) -> str | None:
    """The finding for a plugin in KNOWN_FAILURES, or ``None`` when it
    failed with exactly its known FAIL line."""
    fails = report_failures(output)
    if returncode != 0 and fails == [known[0]]:
        return None
    if returncode == 0 and not fails:
        return "passes now; remove it from KNOWN_FAILURES"
    return (f"expected only the known failure ({known[1]}); it reported:\n"
            + ("\n".join(fails) if fails else _tail(output)))


def judge(output: str, returncode: int, *, sdk_expected: bool, sdk_probe: bool) -> str | None:
    """The finding for one conformance run, or ``None`` when it is as
    expected: a pass, or (a plugin in SDK_PROBE_PLUGINS with no provider
    SDK) exactly one FAIL, invariant 19's no-SDK message."""
    fails = report_failures(output)
    if sdk_expected or not sdk_probe:
        if returncode == 0 and not fails:
            return None
        return "conformance failed:\n" + ("\n".join(fails) if fails else _tail(output))
    if returncode != 0 and len(fails) == 1 and "invariant 19" in fails[0] and NO_SDK_MESSAGE in fails[0]:
        return None
    return (
        "with no provider SDK installed, conformance must fail invariant 19 with "
        f"{NO_SDK_MESSAGE!r} and nothing else; it reported:\n"
        + ("\n".join(fails) if fails else _tail(output))
    )


def _run(cmd: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    try:
        # nosemgrep: community.python.lang.security.audit.dangerous-subprocess-use-audit an argument list, no shell; every command is built in this file from fixed tools and paths this check created
        return subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, timeout=STEP_TIMEOUT,
                              env={"PATH": "/usr/bin:/bin", "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                                   "PYTHONDONTWRITEBYTECODE": "1", "OTEL_SDK_DISABLED": "true"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError(f"{cmd[0]} {' '.join(cmd[1:4])}...: {exc}") from exc


def download_wheelhouse(python: str, dest: Path) -> None:
    """Download every wheel the locks pin, hash-checked, without dependencies."""
    cmd = [python, "-m", "pip", "download", "--quiet", "--require-hashes", "--only-binary", ":all:",
           "--no-deps", "--dest", str(dest)]
    for lock in LOCKS:
        cmd += ["-r", str(lock)]
    proc = _run(cmd)
    if proc.returncode != 0:
        raise CheckError(f"downloading the lock wheels failed:\n{_tail(proc.stdout + proc.stderr)}")


class _Venv:
    def __init__(self, python: str, path: Path, sources: list[Path]) -> None:
        proc = _run([python, "-m", "venv", str(path)])
        if proc.returncode != 0:
            raise CheckError(f"creating a venv failed:\n{_tail(proc.stdout + proc.stderr)}")
        self.py = str(path / "bin" / "python")
        self.bin = path / "bin"
        self._links = [arg for src in sources for arg in ("--find-links", str(src))]

    def install(self, *reqs: str) -> subprocess.CompletedProcess[str]:
        return _run([self.py, "-m", "pip", "install", "--quiet", "--no-index", "--only-binary", ":all:",
                     *self._links, *reqs])

    def uninstall(self, *dists: str) -> None:
        proc = _run([self.py, "-m", "pip", "uninstall", "--quiet", "--yes", *dists])
        if proc.returncode != 0:
            raise CheckError(f"pip uninstall failed:\n{_tail(proc.stdout + proc.stderr)}")

    def installed(self, dist: str) -> bool:
        return _run([self.py, "-m", "pip", "show", "--quiet", dist]).returncode == 0

    def check(self) -> str:
        proc = _run([self.py, "-m", "pip", "check"])
        return proc.stdout + proc.stderr


def check_plugin(plugin: str, dist_dir: Path, wheelhouse: Path, python: str, work: Path) -> list[str]:
    """Every lane of ``plugin``. Returns the findings."""
    dist, module = cd.PUBLISHED_PLUGINS[plugin]
    wheel, testing = find_wheel(dist_dir, plugin), find_wheel(dist_dir, TESTING)
    probe = plugin in SDK_PROBE_PLUGINS
    findings: list[str] = []
    passed = 0
    for i, lane in enumerate(lanes(plugin)):
        venv = _Venv(python, work / f"{plugin}-{i}", [dist_dir, wheelhouse])
        proc = venv.install(str(wheel), str(testing))
        if proc.returncode != 0:
            return [f"{dist}: `pip install {wheel.name} {testing.name}` failed:\n{_tail(proc.stdout + proc.stderr)}"]
        if lane.as_installed:
            sdk_expected = any(venv.installed(s) for s in PROVIDER_SDKS)
        else:
            present = [s for s in PROVIDER_SDKS if s != lane.keep and venv.installed(s)]
            if present:
                venv.uninstall(*present)
            if lane.keep is not None and not venv.installed(lane.keep):
                proc = venv.install(lane.keep)
                if proc.returncode != 0:
                    findings.append(f"{dist} ({lane.name}): installing {lane.keep} failed:\n"
                                    f"{_tail(proc.stdout + proc.stderr)}")
                    continue
            broken = [(d, r) for d, r in missing_requirements(venv.check())
                      if r.split("[")[0].lower() in PROVIDER_SDKS]
            if broken:
                why = ", ".join(f"{d} requires {r}" for d, r in broken)
                print(f"{dist} ({lane.name}): not installable ({why}); not run")
                continue
            sdk_expected = lane.keep is not None
        run_dir = work / f"{plugin}-{i}-run"
        run_dir.mkdir()
        if plugin in TRANSLATOR_ONLY:
            # Run from an empty directory, isolated (-I), so nothing of this
            # checkout is importable.
            out = _run([venv.py, "-I", "-c", TRANSLATOR_CHECKS[plugin]], cwd=run_dir)
            finding = judge_translator(out.stdout + out.stderr, out.returncode)
            if finding is not None:
                findings.append(f"{dist} ({lane.name}): {finding}")
                continue
            print(f"{dist} ({lane.name}): translator only ({TRANSLATOR_ONLY[plugin]}); its events conform")
            passed += 1
            continue
        # Run from an empty directory, so nothing of this checkout is importable.
        out = _run([str(venv.bin / "watchlight-conformance"), module], cwd=run_dir)
        known = KNOWN_FAILURES.get(plugin)
        if known is not None:
            finding = judge_known(out.stdout + out.stderr, out.returncode, known)
            if finding is not None:
                findings.append(f"{dist} ({lane.name}): {finding}")
            else:
                print(f"{dist} ({lane.name}): fails as known ({known[1]})")
                passed += 1
            continue
        finding = judge(out.stdout + out.stderr, out.returncode, sdk_expected=sdk_expected, sdk_probe=probe)
        if finding is not None:
            findings.append(f"{dist} ({lane.name}): {finding}")
            continue
        expected = "passes" if sdk_expected or not probe else "fails invariant 19 as it must"
        if probe and sdk_expected:
            used = probe_provider(out.stdout + out.stderr)
            if lane.keep is not None and used != PROBE_PROVIDER[lane.keep]:
                findings.append(f"{dist} ({lane.name}): the probe sent through {used!r}, "
                                f"not {PROBE_PROVIDER[lane.keep]!r}")
                continue
            expected += f" (probe provider: {used})"
        print(f"{dist} ({lane.name}): {expected}")
        passed += sdk_expected or not probe
    if not findings and passed == 0:
        findings.append(f"{dist}: no lane ran conformance to a pass")
    return findings


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dist", type=Path, required=True,
                    help="the built wheels (check_dist.py --build --out DIR)")
    ap.add_argument("--plugin", action="append", default=[],
                    help="a plugin directory under integrations/plugins/python (repeatable; default: every plugin)")
    ap.add_argument("--python", default=sys.executable, help="interpreter the venvs are made from")
    ap.add_argument("--wheelhouse", type=Path,
                    help="lock wheels already downloaded (default: download them to a scratch directory)")
    args = ap.parse_args(argv)
    unknown = [p for p in args.plugin if p not in PLUGINS]
    if unknown:
        print(f"check_wheel_conformance: not a published plugin: {', '.join(unknown)}", file=sys.stderr)
        return 2
    plugins = args.plugin or list(PLUGINS)
    covered = sorted(set(KNOWN_FAILURES) & set(SDK_PROBE_PLUGINS))
    if covered:
        print(f"check_wheel_conformance: a known failure may not cover the no-SDK invariant: {', '.join(covered)}",
              file=sys.stderr)
        return 2
    misfiled = sorted((set(TRANSLATOR_ONLY) & (set(KNOWN_FAILURES) | set(SDK_PROBE_PLUGINS)))
                      | (set(TRANSLATOR_ONLY) ^ set(TRANSLATOR_CHECKS)))
    if misfiled:
        print("check_wheel_conformance: a translator-only package needs an event-level check and may not be "
              f"a known failure or an SDK probe plugin: {', '.join(misfiled)}", file=sys.stderr)
        return 2
    findings: list[str] = []
    try:
        if not args.dist.is_dir():
            raise CheckError(f"{args.dist}: not a directory")
        dist_dir = args.dist.resolve()
        with tempfile.TemporaryDirectory(prefix="plugin-conformance-") as tmp:
            work = Path(tmp)
            if args.wheelhouse is not None:
                if not args.wheelhouse.is_dir():
                    raise CheckError(f"{args.wheelhouse}: not a directory")
                wheelhouse = args.wheelhouse.resolve()
            else:
                wheelhouse = work / "wheelhouse"
                download_wheelhouse(args.python, wheelhouse)
            for plugin in plugins:
                findings += check_plugin(plugin, dist_dir, wheelhouse, args.python, work)
    except CheckError as exc:
        print(f"::error::check_wheel_conformance could not run: {exc}", file=sys.stderr)
        return 2
    known = [p for p in plugins if p in KNOWN_FAILURES]
    for plugin in known:
        print(f"::warning::{plugin}: known conformance failure: {KNOWN_FAILURES[plugin][1]}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and known:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("### Known conformance failures from the wheel\n\n")
            for plugin in known:
                fh.write(f"- `{plugin}`: {KNOWN_FAILURES[plugin][1]}\n")
    for f in findings:
        print(f"::error::{f}")
    if findings:
        print(f"check_wheel_conformance: {len(findings)} finding(s).", file=sys.stderr)
        return 1
    print(f"check_wheel_conformance: {len(plugins)} plugin(s) run conformance from their wheel as expected.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
