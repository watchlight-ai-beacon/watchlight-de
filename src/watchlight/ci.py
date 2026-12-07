"""``watchlight test --ci``: policy suites, a static coverage scan and a
``watchlight.evidence/v1`` file, in one CI step.

What it does, in order:

1. Reads ``watchlight.toml`` (flags override it).
2. Runs every policy suite listed there through the same code path as
   ``watchlight policy test``: the real in-process engine, no audit written.
   Each fixture becomes a ``policy_regression`` item, and each fixture that
   expects ``NeedsApproval`` also an ``approval_requirement`` item.
3. Scans the source statically (:mod:`watchlight.scan`; nothing is imported or
   run) for tools and the places governance is wired.
4. For every governed tool, looks for a fixture that expects ``Deny`` for it
   (an ``unauthorized_tool`` item, ``tested`` when one exists).
5. Writes the evidence JSON (validated against the schema first), a JUnit XML
   file and a short summary.

Exit codes: 0 when everything passed, 1 when an item failed or coverage is
below ``--min-coverage``, 2 on a usage, config or schema error. ``--strict``
also fails a run with ``not_run`` items, or one in which no detector found a
tool to measure coverage over.

The evidence is hashed, not signed: its ``digest`` is a SHA-256 of its
canonical JSON. Signed evidence is an Enterprise capability.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import pathlib
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from . import evidence as ev
from ._ci_config import CiConfig, ConfigError, check_min_coverage, load_config
from .scan import ScanResult, scan

EVIDENCE_FILE = "watchlight-evidence.json"
JUNIT_FILE = "watchlight-junit.xml"
_VERDICTS = ("Allow", "Deny", "NeedsApproval")


class SuiteError(ValueError):
    """A policy suite that cannot be run as written (exit 2)."""


# --------------------------------------------------------------------------- #
# Policy suites: the `watchlight policy test` code path
# --------------------------------------------------------------------------- #

def suite_governor(file: pathlib.Path, suite: dict) -> Any:
    """A fresh, policy-free governor loaded with exactly what ``suite`` declares.
    Shared by ``watchlight policy test`` and ``watchlight test --ci``. Raises
    :class:`SuiteError` when the suite cannot be run as written."""
    from . import PolicyCompileError, PolicyError, Watchlight
    from ._policy_file import policy_entries

    gov = Watchlight(agent="policy-test")
    policy_file = suite.get("policy_file")
    inline = suite.get("policies")
    if not policy_file and inline is None:
        # Zero policies would deny every fixture, and a suite of Deny fixtures
        # would pass green against nothing.
        raise SuiteError(
            f"suite '{file}' declares no policies: give it a policyFile or inline policies"
        )
    try:
        if policy_file:
            gov.load(file.parent / policy_file)
        if inline is not None:
            for policy in policy_entries(
                inline, f"suite '{file}'", op="policy test", allow_empty=bool(policy_file)
            ):
                gov.allow(policy["code"], policy.get("name"))
    except (PolicyError, PolicyCompileError, OSError, ValueError) as exc:
        # A policy file that is missing, malformed or empty, a policy the engine
        # refused to compile, or a policy it could not honour as written.
        raise SuiteError(str(exc)) from None
    if not (suite.get("tests") or []):
        raise SuiteError(f"suite '{file}' has no tests")
    return gov


def _policy_names(data: Any) -> List[str]:
    """Names of the policies in a policy file or an inline list; names only."""
    if isinstance(data, dict) and isinstance(data.get("policies"), list):
        data = data["policies"]
    elif isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    names = []
    for entry in data:
        if isinstance(entry, dict):
            name = ev.safe_name(entry.get("name"), "")
            if name:
                names.append(name)
    return names


@dataclass
class _Case:
    fixture_id: str
    name: str
    action: Optional[str]
    expected: str
    ok: bool
    suite_policy_ids: List[str]


@dataclass
class _Run:
    root: pathlib.Path
    items: List[dict] = field(default_factory=list)
    inputs: Dict[str, Tuple[str, str]] = field(default_factory=dict)  # path -> (role, sha)
    policy_bytes: Dict[str, bytes] = field(default_factory=dict)
    cases: List[_Case] = field(default_factory=list)

    def add_input(self, rel: str, role: str, data: bytes, policy: bool = False) -> None:
        self.inputs.setdefault(rel, (role, hashlib.sha256(data).hexdigest()))
        if policy:
            self.policy_bytes[rel] = data


def _rel_inside(root: pathlib.Path, path: pathlib.Path, what: str) -> str:
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        raise SuiteError(f"{what} '{path}' is outside the project root") from None


def _verdict(value: Any) -> str:
    return value if value in _VERDICTS else "unrecognised"


def _run_suites(cfg: CiConfig, run: _Run) -> None:
    from .policytest import load_test_suite

    for suite_rel in cfg.suites:
        file = cfg.root / suite_rel
        try:
            raw = file.read_bytes()
            suite = load_test_suite(file)
        except Exception as exc:  # noqa: BLE001 - report and fail the CI step
            raise SuiteError(f"could not read suite '{suite_rel}': {type(exc).__name__}") from None
        rel = _rel_inside(cfg.root, file, "suite")
        inline = suite.get("policies")
        run.add_input(rel, "suite", raw, policy=inline is not None)
        policy_ids = _policy_names(inline) if inline is not None else []
        if suite.get("policy_file"):
            pfile = file.parent / suite["policy_file"]
            prel = _rel_inside(cfg.root, pfile, "policy file")
            try:
                pbytes = pfile.read_bytes()
            except OSError:
                pbytes = None
            if pbytes is not None:
                run.add_input(prel, "policy", pbytes, policy=True)
                try:
                    policy_ids += _policy_names(json.loads(pbytes.decode("utf-8")))
                except (ValueError, UnicodeDecodeError):
                    pass
        gov = suite_governor(file, suite)
        tests = suite.get("tests") or []
        try:
            report = gov.test(tests)
        except ValueError as exc:  # malformed fixture
            raise SuiteError(f"suite '{suite_rel}': {exc}") from None
        except RuntimeError as exc:  # the engine refused a fixture's request
            raise SuiteError(f"suite '{suite_rel}': the engine could not decide a fixture: {exc}") from None
        for index, (case, result) in enumerate(zip(tests, report["results"])):
            fixture_id = f"{rel}#{index}"
            name = ev.safe_name(case.get("name"), f"fixture-{index}")
            action = ev.safe_name(case.get("action"), "") or None
            expected, actual = _verdict(result["expected"]), _verdict(result["actual"])
            if result["ok"]:
                code, args = "case_passed", {"fixture": name, "verdict": actual}
            elif expected == actual:
                code, args = "obligations_mismatch", {"fixture": name, "verdict": actual}
            else:
                code, args = "case_failed", {"fixture": name, "expected": expected, "actual": actual}
            run.items.append(ev.make_item(
                category="policy_regression", subject=name, basis="tested",
                status="pass" if result["ok"] else "fail", detail_code=code,
                detail_args=args, source=fixture_id, rule="policy_test",
                test_ids=[fixture_id], policy_ids=policy_ids,
            ))
            if expected == "NeedsApproval":
                tool = action or "unnamed"
                ok = actual == "NeedsApproval"
                run.items.append(ev.make_item(
                    category="approval_requirement", subject=tool, basis="tested",
                    status="pass" if ok else "fail",
                    detail_code="approval_required" if ok else "approval_not_required",
                    detail_args={"fixture": name, "tool": tool, **({} if ok else {"actual": actual})},
                    source=fixture_id, rule="policy_test",
                    test_ids=[fixture_id], policy_ids=policy_ids,
                ))
            run.cases.append(_Case(fixture_id, name, action, expected, bool(result["ok"]), policy_ids))


# --------------------------------------------------------------------------- #
# Scan-derived items
# --------------------------------------------------------------------------- #

def _scan_items(result: ScanResult, run: _Run) -> None:
    for t in result.tools:
        if t.governed is True:
            code, basis = "tool_governed", "configured"
        elif t.governed is False:
            code, basis = "tool_ungoverned", "configured"
        else:
            code, basis = "tool_dynamic", "unverified"
        run.items.append(ev.make_item(
            category="governance_coverage", subject=t.subject, basis=basis, status="not_run",
            detail_code=code, detail_args={"tool": t.subject, "rule": t.rule},
            source=t.source, rule=t.rule,
        ))
        if t.governed is True:
            _unauthorized_tool_item(t.subject, t.source, run)
    for f in result.findings:
        if f.code == "no_detector":
            args: Dict[str, Any] = {"framework": f.framework}
            rule = "scan.no_detector"
        else:
            args, rule = {}, "scan.parse_error"
        run.items.append(ev.make_item(
            category="governance_coverage", subject=ev.safe_name(f.subject, "file"),
            basis="unverified", status="not_run", detail_code=f.code, detail_args=args,
            source=f.source, rule=rule,
        ))
    for s in result.sites:
        if s.kind == "agent":
            code, basis = ("agent_governed" if s.governed else "agent_ungoverned"), "configured"
            args = {"rule": s.rule}
        elif s.kind == "pep":
            code, basis, args = "pep_configured", "configured", {"server": s.subject, "rule": s.rule}
        elif s.governed:
            code, basis, args = "mcp_server_governed", "configured", {"server": s.subject}
        else:
            code, basis, args = "mcp_server_unlinked", "unverified", {"server": s.subject}
        run.items.append(ev.make_item(
            category="enforcement_point", subject=s.subject, basis=basis, status="not_run",
            detail_code=code, detail_args=args, source=s.source, rule=s.rule,
        ))


def _unauthorized_tool_item(tool: str, source: str, run: _Run) -> None:
    deny = [c for c in run.cases if c.action == tool and c.expected == "Deny"]
    if not deny:
        run.items.append(ev.make_item(
            category="unauthorized_tool", subject=tool, basis="unverified", status="not_run",
            detail_code="no_deny_case", detail_args={"tool": tool}, source=source,
            rule="deny_case",
        ))
        return
    failed = sum(1 for c in deny if not c.ok)
    policy_ids = sorted({p for c in deny for p in c.suite_policy_ids})
    run.items.append(ev.make_item(
        category="unauthorized_tool", subject=tool, basis="tested",
        status="fail" if failed else "pass",
        detail_code="deny_case_failed" if failed else "deny_case_passed",
        detail_args=(
            {"tool": tool, "failed": failed, "count": len(deny)} if failed
            else {"tool": tool, "count": len(deny)}
        ),
        source=source, rule="deny_case",
        test_ids=[c.fixture_id for c in deny], policy_ids=policy_ids,
    ))


def delegation_boundary_items(cfg: CiConfig, run: _Run) -> List[dict]:
    """Extension point for ``delegation_boundary`` items.

    Delegation tests execute a parent and a child governor against the
    project's policies. They are not part of this release, so this returns no
    items; the category is already in the schema so adding them changes no
    reader."""
    return []


# --------------------------------------------------------------------------- #
# The evidence document
# --------------------------------------------------------------------------- #

def _git(root: pathlib.Path) -> Tuple[str, bool]:
    """``(commit, dirty)``, or ``("unknown", False)`` outside a git work tree.
    The repository's fsmonitor hook is switched off, so reading the state runs
    nothing from the repository's own configuration."""
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    try:
        commit = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "rev-parse", "--verify", "HEAD"],
            cwd=str(root), capture_output=True, text=True, timeout=15, env=env, check=False,
        )
        if commit.returncode != 0:
            return "unknown", False
        status = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "status", "--porcelain", "--untracked-files=no"],
            cwd=str(root), capture_output=True, text=True, timeout=30, env=env, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown", False
    sha = commit.stdout.strip()
    if not (len(sha) in (40, 64) and all(c in "0123456789abcdef" for c in sha)):
        return "unknown", False
    return sha, bool(status.returncode == 0 and status.stdout.strip())


def _versions() -> Tuple[str, str]:
    from importlib.metadata import PackageNotFoundError, version

    out = []
    for dist in ("watchlight", "watchlight-engine"):
        try:
            out.append(version(dist))
        except PackageNotFoundError:
            out.append("unknown")
    return out[0], out[1]


def policy_set_sha256(policy_bytes: Dict[str, bytes]) -> str:
    """SHA-256 over the sorted policy paths and their bytes. Each entry is the
    path, a NUL, the byte length, a NUL and the bytes, so no two different sets
    hash alike."""
    h = hashlib.sha256()
    for path in sorted(policy_bytes):
        data = policy_bytes[path]
        h.update(f"{path}\x00{len(data)}\x00".encode("utf-8"))
        h.update(data)
    return h.hexdigest()


def build_document(run: _Run, now: Optional[_dt.datetime] = None) -> dict:
    commit, dirty = _git(run.root)
    version, engine_version = _versions()
    now = now or _dt.datetime.now(_dt.timezone.utc)
    unique: Dict[str, dict] = {}
    for item in run.items:
        unique.setdefault(item["id"], item)
    items = sorted(unique.values(), key=lambda i: (i["category"], i["source"], i["subject"], i["id"]))
    doc = {
        "schema": ev.SCHEMA_ID,
        "generated_at": now.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "edition": "de",
        "tool": {"name": "watchlight", "version": version, "engine_version": engine_version},
        "source": {"git_commit": commit, "git_dirty": dirty},
        "policy_set_sha256": policy_set_sha256(run.policy_bytes),
        "inputs": [
            {"path": p, "role": role, "sha256": sha}
            for p, (role, sha) in sorted(run.inputs.items())
        ],
        "items": items,
    }
    doc["digest"] = ev.compute_digest(doc)
    return doc


# --------------------------------------------------------------------------- #
# Reports
# --------------------------------------------------------------------------- #

def _xml_attr(value: str) -> str:
    """``value`` escaped for a double-quoted XML attribute. Item text is names,
    counts and paths only, so this is the whole of the escaping it needs; a
    control character other than tab, newline and return is dropped, since XML
    1.0 cannot carry one."""
    out = []
    for ch in value:
        if ch == "&":
            out.append("&amp;")
        elif ch == "<":
            out.append("&lt;")
        elif ch == ">":
            out.append("&gt;")
        elif ch == '"':
            out.append("&quot;")
        elif ch in "\t\n\r":
            out.append(f"&#{ord(ch)};")
        elif ord(ch) >= 0x20:
            out.append(ch)
    return "".join(out)


def _element(name: str, attrs: List[Tuple[str, str]], body: Optional[str] = None) -> str:
    text = "<" + name + "".join(" " + k + '="' + _xml_attr(v) + '"' for k, v in attrs)
    return text + (" />" if body is None else ">" + body + "</" + name + ">")


def junit_xml(doc: dict) -> bytes:
    """One test case per item: ``fail`` is a failure, ``not_run`` is skipped."""
    items = doc["items"]

    def counts(group: List[dict]) -> List[Tuple[str, str]]:
        return [
            ("tests", str(len(group))),
            ("failures", str(sum(1 for i in group if i["status"] == "fail"))),
            ("skipped", str(sum(1 for i in group if i["status"] == "not_run"))),
        ]

    by_cat: Dict[str, List[dict]] = {}
    for item in items:
        by_cat.setdefault(item["category"], []).append(item)
    suites = []
    for cat in sorted(by_cat):
        group = by_cat[cat]
        cases = []
        for item in group:
            attrs = [("classname", f"watchlight.{cat}"), ("name", f"{item['subject']} [{item['source']}]")]
            detail = ev.render_detail(item)
            if item["status"] == "fail":
                body = _element("failure", [("message", detail), ("type", item["detail_code"])])
            elif item["status"] == "not_run":
                body = _element("skipped", [("message", f"{item['basis']}: {detail}")])
            else:
                body = None
            cases.append(_element("testcase", attrs, body))
        suites.append(_element("testsuite", [("name", f"watchlight.{cat}")] + counts(group), "".join(cases)))
    root = _element("testsuites", [("name", "watchlight")] + counts(items), "".join(suites))
    return ('<?xml version="1.0" encoding="UTF-8"?>\n' + root + "\n").encode("utf-8")


@dataclass
class Outcome:
    exit_code: int
    lines: List[str]


def evaluate(doc: dict, scan_result: ScanResult, min_coverage: Optional[float], strict: bool) -> Outcome:
    items = doc["items"]
    failed = [i for i in items if i["status"] == "fail"]
    not_run = [i for i in items if i["status"] == "not_run"]
    lines = ["watchlight test --ci"]
    cats = sorted({i["category"] for i in items})
    for cat in cats:
        group = [i for i in items if i["category"] == cat]
        counts = {s: sum(1 for i in group if i["status"] == s) for s in ("pass", "fail", "not_run")}
        lines.append(
            f"  {cat:<22} {counts['pass']} pass, {counts['fail']} fail, {counts['not_run']} not run"
        )
    if not items:
        lines.append("  no items: no suites are configured and the scan found nothing")
    for item in failed[:20]:
        lines.append(f"  FAIL {item['category']}: {ev.render_detail(item)} [{item['source']}]")
    if len(failed) > 20:
        lines.append(f"  ... and {len(failed) - 20} more failures (see the JUnit report)")
    reasons: List[str] = []
    if failed:
        reasons.append(f"{len(failed)} failed item(s)")
    total = len(scan_result.tools)
    governed = scan_result.governed_tools
    if scan_result.detector_ran:
        pct = 100.0 * governed / total
        line = f"  coverage: {governed} of {total} tool(s) governed ({pct:.1f}%)"
        if min_coverage is not None:
            line += f", minimum {min_coverage:g}%"
            if pct < min_coverage:
                reasons.append(f"coverage {pct:.1f}% is below {min_coverage:g}%")
        lines.append(line)
    else:
        note = "  coverage: no detector found a tool"
        if min_coverage is not None:
            note += ", so --min-coverage was not applied"
        lines.append(note)
        if strict:
            reasons.append("no detector found a tool (--strict)")
    if not_run:
        lines.append(
            f"  not run: {len(not_run)} item(s) are configured or unverified, not tested"
            + ("" if strict else " (--strict fails them)")
        )
        if strict:
            reasons.append(f"{len(not_run)} not-run item(s) (--strict)")
    code = 1 if reasons else 0
    lines.append(("FAIL: " + "; ".join(reasons)) if reasons else "PASS")
    return Outcome(code, lines)


# --------------------------------------------------------------------------- #
# The command
# --------------------------------------------------------------------------- #

def _write(path: pathlib.Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def cmd_test(args: argparse.Namespace) -> int:
    if not args.ci:
        print("watchlight test: pass --ci (the only mode in this release)", file=sys.stderr)
        return 2
    try:
        cfg = load_config(pathlib.Path(args.config) if args.config else None, pathlib.Path.cwd())
        if args.out is not None:
            if not args.out.strip():
                raise ConfigError("--out must not be empty")
            cfg.out = args.out
        if args.min_coverage is not None:
            cfg.min_coverage = check_min_coverage(args.min_coverage, "--min-coverage")
        if args.strict is not None:
            cfg.strict = args.strict
    except ConfigError as exc:
        print(f"watchlight: {exc}", file=sys.stderr)
        return 2

    out_dir = pathlib.Path(cfg.out)
    if not out_dir.is_absolute():
        out_dir = cfg.root / out_dir
    excludes = list(cfg.exclude)
    try:
        excludes.append(out_dir.resolve().relative_to(cfg.root).as_posix())
    except ValueError:
        pass

    run = _Run(root=cfg.root)
    if cfg.config_path is not None:
        run.add_input(cfg.config_path.relative_to(cfg.root).as_posix(), "config",
                      cfg.config_path.read_bytes())
    try:
        _run_suites(cfg, run)
    except SuiteError as exc:
        print(f"watchlight: {exc}", file=sys.stderr)
        return 2
    scan_result = scan(cfg.root, cfg.scan, excludes)
    _scan_items(scan_result, run)
    run.items.extend(delegation_boundary_items(cfg, run))

    doc = build_document(run)
    try:
        ev.validate(doc)
    except ev.SchemaError as exc:
        print(f"watchlight: {exc}; nothing was written", file=sys.stderr)
        return 2

    evidence_path = out_dir / EVIDENCE_FILE
    junit_path = out_dir / JUNIT_FILE
    try:
        _write(evidence_path, (json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))
        _write(junit_path, junit_xml(doc))
    except OSError as exc:
        print(f"watchlight: cannot write reports to '{out_dir}': {type(exc).__name__}", file=sys.stderr)
        return 2

    outcome = evaluate(doc, scan_result, cfg.min_coverage, cfg.strict)
    for line in outcome.lines[:-1]:
        print(line)
    print(f"  evidence: {evidence_path} (hashed, not signed; digest {doc['digest'][:12]})")
    print(f"  junit:    {junit_path}")
    print(outcome.lines[-1])
    return outcome.exit_code


def add_parser(sub: Any) -> None:
    t = sub.add_parser("test", help="run policy suites and the coverage scan for CI (--ci)")
    t.add_argument("--ci", action="store_true", help="run in CI mode (required)")
    t.add_argument("--out", default=None, help="report directory (default: .watchlight/ci)")
    t.add_argument("--min-coverage", type=float, default=None, dest="min_coverage",
                   help="fail when fewer than N percent of found tools are governed")
    t.add_argument("--strict", action=argparse.BooleanOptionalAction, default=None,
                   help="fail on not-run items and when no detector found a tool")
    t.add_argument("--config", default=None, help="path to watchlight.toml (default: ./watchlight.toml)")
    t.set_defaults(func=cmd_test)
