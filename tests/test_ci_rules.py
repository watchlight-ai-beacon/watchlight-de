"""`watchlight test --ci`: the rules for coverage, governance detection, strict
mode, report writing and input handling, one test per rule, each built from a
concrete project that exercises it."""
import json
import os
import pathlib
import shutil

import pytest

from watchlight import ci, cli
from watchlight import evidence as ev
from watchlight._ci_config import ConfigError, pyproject_has_watchlight_table
from watchlight.scan import MAX_FILE_BYTES, scan

HERE = pathlib.Path(__file__).parent
PROJECT = HERE / "fixtures" / "ci" / "project"
EVIDENCE = HERE / "fixtures" / "evidence"


@pytest.fixture
def project(tmp_path, monkeypatch):
    dest = tmp_path / "project"
    shutil.copytree(PROJECT, dest)
    monkeypatch.chdir(dest)
    return dest


def _run(*args):
    return cli.main(["test", "--ci", *args])


def _evidence(project, out=".watchlight/ci"):
    return json.loads((project / out / "watchlight-evidence.json").read_text())


def _config(project, body):
    (project / "watchlight.toml").write_text('[test]\nsuites = ["policies/suite.json"]\n' + body)


def _by_code(doc, code):
    return [i for i in doc["items"] if i["detail_code"] == code]


# --------------------------------------------------------------------------- #
# Coverage: every file counted, every scan path real
# --------------------------------------------------------------------------- #

def test_file_over_the_size_limit_is_an_item_and_fails_min_coverage(project, capsys):
    (project / "src" / "big.py").write_bytes(b"#" * (MAX_FILE_BYTES + 1))
    assert _run() == 0
    out = capsys.readouterr().out
    assert f"skipped: 1 file(s) larger than {MAX_FILE_BYTES} bytes" in out
    [item] = _by_code(_evidence(project), "file_too_large")
    assert (item["basis"], item["status"], item["source"]) == ("unverified", "not_run", "src/big.py")
    assert item["detail_args"] == {"limit": MAX_FILE_BYTES}
    # 3 of 3 tools are governed, and one file was never read: min_coverage fails.
    assert _run("--min-coverage", "100") == 1
    last = capsys.readouterr().out.splitlines()[-1]
    assert last == "FAIL: 1 file(s) too large to scan, so coverage is incomplete"
    assert _run("--strict") == 1


def test_missing_or_symlinked_scan_path_is_a_config_error(project, capsys):
    _config(project, 'scan = ["scr"]\nmin_coverage = 100\n')
    assert _run() == 2
    assert "scan path 'scr' does not exist" in capsys.readouterr().err
    assert not (project / ".watchlight").exists()
    os.symlink(project / "src", project / "linked")
    _config(project, 'scan = ["linked"]\n')
    assert _run() == 2
    assert "symlink" in capsys.readouterr().err
    (project / "real").mkdir()
    os.symlink(project / "src", project / "real" / "inner")
    _config(project, 'scan = ["real/inner"]\n')
    assert _run() == 2


def test_min_coverage_with_no_tools_fails_in_every_mode(project, capsys):
    (project / "src" / "app.py").write_text("print('no tools here')\n")
    for extra in ((), ("--strict",), ("--no-strict",)):
        assert _run("--min-coverage", "0", *extra) == 1
        out = capsys.readouterr().out
        assert "coverage: no tools found in scan paths" in out
        assert out.splitlines()[-1].endswith("coverage cannot be measured: no tools found in scan paths")


# --------------------------------------------------------------------------- #
# Governance is decided by known symbols, never by a substring
# --------------------------------------------------------------------------- #

LC = (
    "from langchain_core.tools import tool\n"
    "from langchain.agents import create_agent\n"
)
TOOL = "@tool\ndef delete_everything(path: str) -> str:\n    return path\n"


def _sites(r):
    return {(s.rule, s.subject): s.governed for s in r.sites}


def test_watchlight_in_a_name_or_argument_proves_nothing(tmp_path):
    (tmp_path / "agent.py").write_text(
        LC + TOOL
        + "WATCHLIGHT_DISABLED = True\n"
        + "agent = create_agent('gpt', [delete_everything], debug=WATCHLIGHT_DISABLED)\n"
    )
    (tmp_path / ".mcp.json").write_text(json.dumps(
        {"mcpServers": {"fs": {"command": "npx", "args": ["fs-server", "--not-behind-watchlight"]}}}
    ))
    r = scan(tmp_path)
    assert _sites(r) == {("langchain.create_agent", "agent"): False, ("mcp.config", "fs"): None}
    assert [t.governed for t in r.tools] == [False]


def test_middleware_counts_only_when_imported_from_watchlight(tmp_path):
    (tmp_path / "lookalike.py").write_text("class WatchlightGateMiddleware:\n    pass\n")
    (tmp_path / "a.py").write_text(
        LC + "from lookalike import WatchlightGateMiddleware\n" + TOOL
        + "agent = create_agent('gpt', [delete_everything], middleware=[WatchlightGateMiddleware()])\n"
    )
    (tmp_path / "b.py").write_text(
        LC + "from watchlight_langchain.middleware import WatchlightGateMiddleware\n"
        + "@tool\ndef refund(x: str) -> str:\n    return x\n"
        + "gate = WatchlightGateMiddleware()\n"
        + "agent2 = create_agent('gpt', [refund], middleware=[gate])\n"
    )
    (tmp_path / "c.py").write_text(
        "from langchain_core.tools import tool\n"
        "from langgraph.prebuilt import create_react_agent\n"
        "from watchlight_langgraph import WatchlightCallbackHandler\n"
        "@tool\ndef lookup(x: str) -> str:\n    return x\n"
        "graph = create_react_agent('gpt', [lookup])\n"
        "graph.invoke({}, config={'callbacks': [WatchlightCallbackHandler()]})\n"
    )
    r = scan(tmp_path)
    tools = {t.subject: t.governed for t in r.tools}
    # An unrecognised middleware leaves the agent and its tool unverified.
    assert tools == {"delete_everything": None, "refund": True, "lookup": True}


def test_a_tool_is_governed_only_when_every_site_is(tmp_path):
    # Unknown middleware symbol, the same tool in an ungoverned ToolNode, and an
    # unrelated name in another module.
    src = tmp_path / "src"
    src.mkdir()
    (src / "agent.py").write_text(
        LC + "from langgraph.prebuilt import ToolNode\n"
        "from watchlight_langchain import WatchlightMiddleware\n" + TOOL
        + "governed = create_agent('gpt', [delete_everything], middleware=[WatchlightMiddleware()])\n"
        "raw = ToolNode([delete_everything])\n"
    )
    (src / "other.py").write_text(
        LC + "@tool\ndef wipe_disk(x: str) -> str:\n    return x\n"
        "ungoverned = create_agent('gpt', [wipe_disk])\n"
    )
    (src / "third.py").write_text(
        "from langchain.agents import create_agent\n"
        "from watchlight_langchain.middleware import WatchlightGateMiddleware\n"
        "wipe_disk = object()\n"
        "a = create_agent('gpt', [wipe_disk], middleware=[WatchlightGateMiddleware()])\n"
    )
    r = scan(tmp_path)
    assert {t.subject: t.governed for t in r.tools} == {"delete_everything": False, "wipe_disk": False}
    sites = {s.subject: (s.governed, [t.subject for t in s.tools]) for s in r.sites}
    assert sites["governed"] == (None, ["delete_everything"])   # WatchlightMiddleware is not a known symbol
    assert sites["raw"] == (False, ["delete_everything"])
    assert sites["a"] == (True, [])                              # third.py's wipe_disk is not other.py's


def test_a_tool_imported_by_name_links_across_modules(tmp_path):
    (tmp_path / "tools.py").write_text(
        "from langchain_core.tools import tool\n@tool\ndef refund(x: str) -> str:\n    return x\n"
    )
    (tmp_path / "agent.py").write_text(
        "from langchain.agents import create_agent\n"
        "from watchlight_langchain.middleware import WatchlightGateMiddleware\n"
        "from tools import refund\n"
        "agent = create_agent('gpt', [refund], middleware=[WatchlightGateMiddleware()])\n"
    )
    assert {t.subject: t.governed for t in scan(tmp_path).tools} == {"refund": True}


def test_governed_factory_and_unknown_factory_import(tmp_path):
    (tmp_path / "a.py").write_text(
        "from langchain_core.tools import tool\n"
        "from watchlight_langchain import create_governed_agent\n"
        "@tool\ndef refund(x: str) -> str:\n    return x\n"
        "agent = create_governed_agent('gpt', [refund], agent_slug='billing')\n"
    )
    r = scan(tmp_path)
    assert {t.subject: t.governed for t in r.tools} == {"refund": True}


# --------------------------------------------------------------------------- #
# Strict mode
# --------------------------------------------------------------------------- #

def _doc(*items):
    return {"items": list(items)}


def _item(basis, status):
    return {"basis": basis, "status": status, "category": "governance_coverage",
            "detail_code": "tool_governed", "detail_args": {"tool": "t", "rule": "r"}, "source": "a.py:1"}


class _Scan:
    tools = [object()]
    governed_tools = 1
    skipped_large = 0


def test_strict_fails_on_unverified_and_failed_items_only():
    configured = _item("configured", "not_run")
    unverified = _item("unverified", "not_run")
    failed = dict(_item("tested", "fail"), detail_code="case_failed",
                  detail_args={"fixture": "f", "expected": "Deny", "actual": "Allow"})
    assert ci.evaluate(_doc(configured), _Scan(), None, True).exit_code == 0
    assert ci.evaluate(_doc(configured, unverified), _Scan(), None, False).exit_code == 0
    out = ci.evaluate(_doc(configured, unverified), _Scan(), None, True)
    assert out.exit_code == 1 and out.lines[-1] == "FAIL: 1 unverified item(s) (--strict)"
    assert ci.evaluate(_doc(failed), _Scan(), None, False).exit_code == 1
    assert ci.evaluate(_doc(failed), _Scan(), None, True).exit_code == 1


def test_strict_help_lists_the_unverified_detail_codes(capsys):
    with pytest.raises(SystemExit):
        cli.main(["test", "--help"])
    out = capsys.readouterr().out
    assert "strict mode (--strict)" in out
    unverified_codes = {"parse_error", "file_too_large", "excluded_dir", "no_detector", "tool_dynamic",
                        "agent_unresolved", "mcp_server_unlinked", "no_deny_case"}
    for code in unverified_codes:
        assert code in out
    docs = (HERE.parent / "docs" / "ci.md").read_text()
    assert all(code in docs.split("## Strict mode", 1)[1] for code in unverified_codes)


# --------------------------------------------------------------------------- #
# Report writes never follow a symlink
# --------------------------------------------------------------------------- #

def test_report_writes_refuse_symlinks(project, tmp_path, capsys):
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched\n")
    (project / ".watchlight" / "ci").mkdir(parents=True)
    os.symlink(victim, project / ".watchlight" / "ci" / "watchlight-junit.xml")
    assert _run() == 2
    assert "symlink" in capsys.readouterr().err
    assert victim.read_text() == "untouched\n"
    assert not (project / ".watchlight" / "ci" / "watchlight-evidence.json").exists()


def test_out_directory_through_a_symlink_is_refused(project, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, project / ".watchlight")
    assert _run() == 2
    assert list(elsewhere.iterdir()) == []


def test_config_out_stays_inside_the_root_and_flag_may_not(project, tmp_path):
    _config(project, 'out = "../escape"\n')
    assert _run() == 2
    assert not (tmp_path / "escape").exists()
    _config(project, "")
    assert _run("--out", str(tmp_path / "reports")) == 0
    assert (tmp_path / "reports" / "watchlight-evidence.json").exists()
    leftovers = [p.name for p in (tmp_path / "reports").iterdir() if p.name.startswith(".wl-")]
    assert leftovers == []


# --------------------------------------------------------------------------- #
# Validator and names
# --------------------------------------------------------------------------- #

def test_prototype_named_keys_are_refused():
    doc = json.loads((EVIDENCE / "invalid-prototype-keys.json").read_text())
    errs = ev.schema_errors(doc)
    assert any(".constructor" in e for e in errs) and any("$.toString" in e for e in errs), errs


def test_names_refuse_a_trailing_newline_and_credentials():
    assert not ev.is_name("ok\n")
    assert not ev.is_name("https://user:pw@host")
    assert not ev.is_name("user@host://x")
    assert ev.is_name("refund (large)")
    doc = json.loads((EVIDENCE / "valid.json").read_text())
    doc["items"][0]["subject"] += "\n"
    doc["digest"] = ev.compute_digest(doc)
    assert any("subject" in e for e in ev.schema_errors(doc))


def test_suite_names_with_a_newline_fall_back(project):
    suite = json.loads((project / "policies" / "suite.json").read_text())
    suite["tests"][0]["name"] = "small refund allows\n"
    (project / "policies" / "suite.json").write_text(json.dumps(suite))
    assert _run() == 0
    assert any(i["subject"] == "fixture-0" for i in _evidence(project)["items"])


def test_integers_written_as_floats_do_not_verify():
    text = (EVIDENCE / "valid.json").read_text()
    floaty = text.replace('"count": 1,', '"count": 1.0,', 1)
    assert floaty != text
    assert not ev.verify_digest(floaty.encode())


# --------------------------------------------------------------------------- #
# Errors are one line and exit 2
# --------------------------------------------------------------------------- #

def test_engine_refusal_is_one_line_and_exit_2(project, capsys):
    suite = json.loads((project / "policies" / "suite.json").read_text())
    suite["tests"][0]["principal"] = "PRINCIPAL\u0000bad"
    suite["tests"][0]["context"] = {"token": {"__entity": "CTXVALUE"}}
    (project / "policies" / "suite.json").write_text(json.dumps(suite))
    assert _run() == 2
    err = capsys.readouterr().err
    assert len(err.strip().splitlines()) == 1 and "Traceback" not in err
    assert "PRINCIPAL" not in err and "CTXVALUE" not in err


def test_unexpected_error_is_one_line_and_exit_2(project, monkeypatch, capsys):
    def boom(*_a, **_k):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(ci, "scan", boom)
    assert _run() == 2
    err = capsys.readouterr().err
    assert len(err.strip().splitlines()) == 1 and "Traceback" not in err and "RuntimeError" in err


def test_deeply_nested_file_is_a_parse_error(tmp_path):
    (tmp_path / "deep.py").write_text("x = " + "(" * 100000 + ")" * 100000 + "\n")
    r = scan(tmp_path)
    assert [(f.code, f.source) for f in r.findings] == [("parse_error", "deep.py")]


@pytest.mark.parametrize("name", ["a\x01b.py", "a￾b.py"])
def test_path_the_evidence_cannot_carry_is_a_parse_error(tmp_path, name):
    try:
        (tmp_path / name).write_text("x = 1\n")
    except OSError:
        pytest.skip("this filesystem refuses the name")
    r = scan(tmp_path)
    assert [(f.code, f.source) for f in r.findings] == [("parse_error", "a?b.py")]


def test_bad_path_characters_are_replaced_and_dropped():
    assert ev.safe_path("a\udc80b") == "a?b"
    assert ci._xml_attr("a\ud800b￾c￿") == "abc"


# --------------------------------------------------------------------------- #
# pyproject.toml
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("text", [
    '[tool."watchlight"]\nx=1', 'tool = {watchlight = {x = 1}}', '[tool]\n"watchlight" = {x=1}',
    "[tool . watchlight]", "[tool.'watchlight']", "[tool]\nwatchlight.x = 1", "tool.watchlight.x = 1",
])
def test_pyproject_forms_are_detected(text):
    assert pyproject_has_watchlight_table(text)


def test_pyproject_lookalikes_and_undecodable_bytes(project, capsys):
    assert not pyproject_has_watchlight_table('[project]\nname = "watchlight"\n')
    assert not pyproject_has_watchlight_table("[tool.ruff]\nwatchlight = 1\n")
    (project / "pyproject.toml").write_bytes(b"[t\xff\xfe]\n")
    assert _run() == 2
    assert "pyproject.toml" in capsys.readouterr().err


def test_pyproject_invalid_toml_is_a_config_error_where_tomllib_exists():
    pytest.importorskip("tomllib")
    with pytest.raises(ConfigError):
        pyproject_has_watchlight_table("[tool\nwatchlight = ")


# --------------------------------------------------------------------------- #
# Default excludes apply at the scan root only, and are reported
# --------------------------------------------------------------------------- #

def test_default_excludes_at_the_root_only_and_reported(tmp_path):
    (tmp_path / ".venv" / "lib").mkdir(parents=True)
    (tmp_path / ".venv" / "lib" / "x.py").write_text("x = 1\n")
    (tmp_path / "build").mkdir()                       # no Python files: no item
    (tmp_path / "build" / "notes.txt").write_text("n\n")
    nested = tmp_path / "pkg" / "build"
    nested.mkdir(parents=True)
    (nested / "tools.py").write_text(
        "from langchain_core.tools import tool\n@tool\ndef hidden(x: str) -> str:\n    return x\n"
    )
    r = scan(tmp_path)
    assert [t.subject for t in r.tools] == ["hidden"]  # a nested "build" is scanned
    assert [(f.code, f.source, f.rule) for f in r.findings] == [
        ("excluded_dir", ".venv", "scan.default_exclude")
    ]


def test_nested_virtualenvs_and_site_packages_are_excluded_and_reported(tmp_path):
    hidden = "from langchain_core.tools import tool\n@tool\ndef hidden(x: str) -> str:\n    return x\n"
    venv = tmp_path / "services" / "api" / ".venv"
    site = venv / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (site / "x.py").write_text(hidden)
    other = tmp_path / "services" / "worker" / "env2"      # any name: pyvenv.cfg marks it
    other.mkdir(parents=True)
    (other / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (other / "y.py").write_text(hidden)
    vendored = tmp_path / "pkg" / "vendor" / "site-packages"
    vendored.mkdir(parents=True)
    (vendored / "z.py").write_text(hidden)
    r = scan(tmp_path)
    assert r.tools == []
    assert sorted((f.code, f.source, f.rule) for f in r.findings) == [
        ("excluded_dir", "pkg/vendor/site-packages", "scan.virtualenv"),
        ("excluded_dir", "services/api/.venv", "scan.virtualenv"),
        ("excluded_dir", "services/worker/env2", "scan.virtualenv"),
    ]


def test_nested_virtualenv_item_is_unverified_in_the_evidence(project):
    site = project / "src" / "services" / "api" / ".venv" / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True)
    (site.parents[2] / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (site / "x.py").write_text(
        "from langchain_core.tools import tool\n@tool\ndef hidden(x: str) -> str:\n    return x\n"
    )
    assert _run("--min-coverage", "100") == 0          # the hidden tool is not counted
    [item] = _by_code(_evidence(project), "excluded_dir")
    assert (item["basis"], item["status"], item["source"]) == (
        "unverified", "not_run", "src/services/api/.venv")
    assert _run("--strict") == 1


# --------------------------------------------------------------------------- #
# A deny case and the project's own policy file
# --------------------------------------------------------------------------- #

def test_deny_case_says_when_the_suite_policy_is_not_the_projects(project):
    assert _run() == 0
    [item] = [i for i in _evidence(project)["items"]
              if i["category"] == "unauthorized_tool" and i["subject"] == "refund"]
    assert (item["detail_code"], item["basis"], item["status"]) == ("deny_case_passed", "tested", "pass")
    app = project / "src" / "app.py"
    app.write_text(app.read_text().replace('gov.load("policies/policy.json")\n', ""))
    assert _run() == 0
    [item] = [i for i in _evidence(project)["items"]
              if i["category"] == "unauthorized_tool" and i["subject"] == "refund"]
    assert (item["detail_code"], item["basis"], item["status"]) == ("suite_policy_not_project", "tested", "pass")


def test_docs_state_the_digest_and_deny_case_rules():
    docs = (HERE.parent / "docs" / "ci.md").read_text()
    flat = " ".join(docs.split())
    assert ("detects accidental changes; anyone who edits the file can recompute it, "
            "so it is not tamper-evident") in flat
    assert "proves that the suite's policies deny the call" in flat
    assert "suite_policy_not_project" in docs
