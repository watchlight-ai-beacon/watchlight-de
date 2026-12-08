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
        assert "coverage cannot be measured: no tools found in scan paths" in out.splitlines()[-1]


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
        "from watchlight_langgraph import WatchlightLangGraphPlugin\n"
        "@tool\ndef lookup(x: str) -> str:\n    return x\n"
        "graph = create_react_agent('gpt', [lookup])\n"
        "plugin = WatchlightLangGraphPlugin()\n"
        "async def main():\n"
        "    async with await plugin.start_run('a'):\n"
        "        await graph.ainvoke({})\n"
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
    excluded_unverified = 0
    excludes_unmatched: list = []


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
    unverified_codes = {"parse_error", "file_too_large", "excluded_dir", "no_detector", "no_tools",
                        "no_detector_ambiguous",
                        "tool_dynamic",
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


HIDDEN = "from langchain_core.tools import tool\n@tool\ndef hidden(x: str) -> str:\n    return x\n"


def _venv(directory, windows=False):
    site = directory / ("Lib" if windows else "lib/python3.12") / "site-packages"
    site.mkdir(parents=True)
    (directory / "pyvenv.cfg").write_text("home = /usr/bin\n")
    return site


def test_third_party_code_is_excluded_reported_and_configured(tmp_path):
    (_venv(tmp_path / "services" / "api" / ".venv") / "x.py").write_text(HIDDEN)
    (_venv(tmp_path / "services" / "win" / "anyname", windows=True) / "w.py").write_text(HIDDEN)
    vendored = tmp_path / "pkg" / "vendor" / "site-packages"
    vendored.mkdir(parents=True)
    (vendored / "z.py").write_text(HIDDEN)
    nm = tmp_path / "web" / "node_modules" / "lib"
    nm.mkdir(parents=True)
    (nm / "n.py").write_text(HIDDEN)
    r = scan(tmp_path)
    assert r.tools == []
    assert sorted((f.code, f.source, f.rule, f.basis) for f in r.findings) == [
        ("excluded_dir", "pkg/vendor/site-packages", "scan.third_party", "configured"),
        ("excluded_dir", "services/api/.venv", "scan.third_party", "configured"),
        ("excluded_dir", "services/win/anyname", "scan.third_party", "configured"),
        ("excluded_dir", "web/node_modules", "scan.third_party", "configured"),
    ]
    assert r.excluded_unverified == 0


def test_a_bare_pyvenv_cfg_proves_nothing(tmp_path):
    bare = tmp_path / "services" / "worker"
    bare.mkdir(parents=True)
    (bare / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (bare / "tools.py").write_text(HIDDEN)
    r = scan(tmp_path)
    assert [t.subject for t in r.tools] == ["hidden"]
    assert r.findings == []


def test_third_party_items_do_not_fail_strict_or_coverage(project):
    src = project / "src"
    (_venv(src / "services" / "api" / ".venv") / "x.py").write_text(HIDDEN)
    nm = src / "node_modules"
    nm.mkdir()
    (nm / "n.py").write_text(HIDDEN)
    assert _run("--min-coverage", "100") == 0          # the hidden tools are not counted
    items = _by_code(_evidence(project), "excluded_dir")
    assert sorted((i["source"], i["basis"], i["status"]) for i in items) == [
        ("src/node_modules", "configured", "not_run"),
        ("src/services/api/.venv", "configured", "not_run"),
    ]


def test_default_excluded_dir_with_python_is_unverified_and_fails_min_coverage(project, capsys):
    (project / "src" / "build").mkdir()
    (project / "src" / "build" / "gen.py").write_text(HIDDEN)
    assert _run() == 0
    [item] = _by_code(_evidence(project), "excluded_dir")
    assert (item["source"], item["basis"], item["detail_args"]) == (
        "src/build", "unverified", {"rule": "scan.default_exclude"})
    assert _run("--min-coverage", "100") == 1
    last = capsys.readouterr().out.splitlines()[-1]
    assert "1 unverified excluded path(s) hold Python files, so coverage is incomplete" in last


def test_a_default_excluded_dir_holding_only_a_virtualenv_is_not_reported(tmp_path):
    (_venv(tmp_path / ".tox" / "py312") / "x.py").write_text(HIDDEN)
    assert scan(tmp_path).findings == []


def test_configured_excludes_are_reported_as_configured(project):
    (project / "src" / "generated").mkdir()
    (project / "src" / "generated" / "g.py").write_text(HIDDEN)
    _config(project, 'scan = ["src"]\nexclude = ["generated"]\n')
    assert _run("--min-coverage", "100") == 0
    [item] = _by_code(_evidence(project), "excluded_dir")
    assert (item["source"], item["basis"], item["detail_args"]) == (
        "src/generated", "configured", {"rule": "scan.config_exclude"})


def test_out_directory_is_excluded_only_where_it_is(project):
    # out = "reports" skips <root>/reports, never src/reports.
    (project / "src" / "reports").mkdir()
    (project / "src" / "reports" / "t.py").write_text(HIDDEN)
    _config(project, 'scan = ["src"]\nout = "reports"\n')
    _run()
    doc = _evidence(project, "reports")
    assert any(i["subject"] == "hidden" and i["category"] == "governance_coverage" for i in doc["items"])
    assert _by_code(doc, "excluded_dir") == []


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
    docs = (HERE.parent / "docs" / "ci.md").read_text() + (HERE.parent / "docs" / "ci-scan-rules.md").read_text()
    flat = " ".join(docs.split())
    assert ("The digest detects accidental changes. Anyone who edits the file can recompute it, "
            "so it is not tamper-evident") in flat
    assert "proves that the suite's policies deny the call" in flat
    assert "suite_policy_not_project" in docs


# --------------------------------------------------------------------------- #
# Only symbols that gate tool calls govern; uses must all be governed
# --------------------------------------------------------------------------- #

def _agent_file(tmp_path, body, imports=""):
    (tmp_path / "agent.py").write_text(LC + imports + TOOL + body)
    r = scan(tmp_path)
    return {t.subject: t.governed for t in r.tools}, {s.subject: s.governed for s in r.sites}


def test_lifecycle_middleware_alone_does_not_govern(tmp_path):
    tools, sites = _agent_file(
        tmp_path,
        "agent = create_agent('gpt', [delete_everything], middleware=["
        "WatchlightLifecycleMiddleware(plugin=None, agent_slug='a', goal_id=None, ttl_seconds=1)])\n",
        "from watchlight_langchain import WatchlightLifecycleMiddleware\n",
    )
    assert (tools, sites) == ({"delete_everything": False}, {"agent": False})


def test_callback_handlers_record_and_never_govern(tmp_path):
    (tmp_path / "agent.py").write_text(
        "from langchain_core.tools import tool\n"
        "from langgraph.prebuilt import create_react_agent\n"
        "from watchlight_langgraph import WatchlightCallbackHandler\n" + TOOL
        + "agent = create_react_agent('gpt', [delete_everything])\n"
        "def test_path():\n"
        "    return agent.invoke({}, config={'callbacks': [WatchlightCallbackHandler()]})\n"
        "def prod_path(msg):\n"
        "    return agent.invoke({'messages': [msg]})\n"
    )
    r = scan(tmp_path)
    assert {t.subject: t.governed for t in r.tools} == {"delete_everything": False}


def test_every_invoke_must_be_inside_a_governed_run(tmp_path):
    head = (
        "from langchain_core.tools import tool\n"
        "from langgraph.prebuilt import create_react_agent\n"
        "from watchlight_langgraph import WatchlightLangGraphPlugin\n" + TOOL
        + "agent = create_react_agent('gpt', [delete_everything])\n"
        "plugin = WatchlightLangGraphPlugin()\n"
        "async def governed():\n"
        "    async with await plugin.start_run('a'):\n"
        "        return await agent.ainvoke({})\n"
    )
    cases = {
        "": True,
        "async def ungoverned():\n    return await agent.ainvoke({})\n": False,
        "def handoff():\n    return agent\n": None,                       # returned
        "registry = {}\nregistry['a'] = agent\n": None,                   # stored elsewhere
        "def run(f):\n    return f(agent)\n": None,                        # passed on
        "async def later():\n    async with await plugin.start_run('a'):\n"
        "        async def inner():\n            return await agent.ainvoke({})\n": False,
    }
    for extra, want in cases.items():
        (tmp_path / "agent.py").write_text(head + extra)
        assert [s.governed for s in scan(tmp_path).sites] == [want], extra


def test_one_ungoverned_tool_node_makes_the_tool_ungoverned(tmp_path):
    tools, sites = _agent_file(
        tmp_path,
        "governed = create_agent('gpt', [delete_everything], middleware=[WatchlightGateMiddleware(plugin=None)])\n"
        "raw = ToolNode([delete_everything])\n",
        "from langgraph.prebuilt import ToolNode\nfrom watchlight_langchain import WatchlightGateMiddleware\n",
    )
    assert tools == {"delete_everything": False}
    assert sites == {"governed": True, "raw": False}


def test_a_redefined_import_resolves_to_nothing(tmp_path):
    for shadow in (
        "class WatchlightGateMiddleware:\n    pass\n",
        "def WatchlightGateMiddleware():\n    return None\n",
        "WatchlightGateMiddleware = object\n",
        "from lookalike import WatchlightGateMiddleware\n",
    ):
        tools, _ = _agent_file(
            tmp_path,
            shadow + "agent = create_agent('gpt', [delete_everything], middleware=[WatchlightGateMiddleware()])\n",
            "from watchlight_langchain import WatchlightGateMiddleware\n",
        )
        assert tools == {"delete_everything": None}, shadow


def test_a_module_name_resolves_only_through_a_real_import(tmp_path):
    body = "agent = create_agent('gpt', [delete_everything], middleware=[watchlight_langchain.WatchlightGateMiddleware()])\n"
    tools, _ = _agent_file(
        tmp_path,
        "import types\nwatchlight_langchain = types.SimpleNamespace(WatchlightGateMiddleware=lambda: None)\n" + body,
    )
    assert tools == {"delete_everything": None}
    tools, _ = _agent_file(tmp_path, "import watchlight_langchain\nwatchlight_langchain = object()\n" + body)
    assert tools == {"delete_everything": None}
    tools, _ = _agent_file(tmp_path, body, "import watchlight_langchain.middleware\n")
    assert tools == {"delete_everything": True}


# --------------------------------------------------------------------------- #
# No tools found, and frameworks without a detector
# --------------------------------------------------------------------------- #

def test_no_tools_is_an_unverified_item_that_fails_strict(project, capsys):
    (project / "src" / "app.py").write_text(
        "from crewai.tools import tool\n@tool('delete_everything')\ndef d(path: str) -> str:\n    return path\n"
    )
    assert _run() == 0
    doc = _evidence(project)
    [item] = _by_code(doc, "no_tools")
    assert (item["basis"], item["status"], item["source"]) == ("unverified", "not_run", ".")
    [nd] = _by_code(doc, "no_detector")
    assert nd["detail_args"] == {"framework": "crewai"}
    assert _run("--strict") == 1
    assert "unverified item(s) (--strict)" in capsys.readouterr().out.splitlines()[-1]


@pytest.mark.parametrize("module,label", [
    ("crewai", "crewai"), ("agents", "openai-agents"), ("autogen", "autogen"),
    ("autogen_agentchat.agents", "autogen-agentchat"), ("llama_index.core", "llama-index"),
    ("semantic_kernel", "semantic-kernel"), ("strands", "strands-agents"),
    ("google.adk.agents", "google-adk"), ("pydantic_ai", "pydantic-ai"),
])
def test_frameworks_without_a_detector(tmp_path, module, label):
    (tmp_path / "a.py").write_text(f"import {module}\n")
    assert [(f.code, f.framework) for f in scan(tmp_path).findings] == [("no_detector", label)]


def test_a_framework_import_is_always_reported(tmp_path):
    # A deeper module named like the framework never hides it.
    (tmp_path / "src" / "myapp").mkdir(parents=True)
    (tmp_path / "src" / "myapp" / "agents.py").write_text('"""helpers"""\n')
    (tmp_path / "src" / "bot.py").write_text(
        "from agents import Agent, function_tool\n@function_tool\ndef d(x: str) -> str:\n    return x\n"
    )
    assert [(f.code, f.framework) for f in scan(tmp_path, ["src"]).findings] == [
        ("no_detector", "openai-agents")]


@pytest.mark.parametrize("layout", ["agents.py", "agents/__init__.py", "src/agents.py", "src/agents/__init__.py"])
def test_a_top_level_module_named_like_a_framework_is_ambiguous(tmp_path, layout):
    target = tmp_path / layout
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n")
    (tmp_path / "main.py").write_text("from agents import x\n")
    assert [(f.code, f.framework, f.basis) for f in scan(tmp_path).findings] == [
        ("no_detector_ambiguous", "openai-agents", "unverified")]


def test_ambiguous_framework_item_is_unverified_in_the_evidence(project):
    (project / "src" / "agents.py").write_text("x = 1\n")
    (project / "src" / "bot.py").write_text("from agents import x\n")
    assert _run() == 0
    [item] = _by_code(_evidence(project), "no_detector_ambiguous")
    assert (item["basis"], item["detail_args"]) == ("unverified", {"framework": "openai-agents"})
    assert _run("--strict") == 1


# --------------------------------------------------------------------------- #
# Report file mode, and escaped pyproject keys on every interpreter
# --------------------------------------------------------------------------- #

def test_reports_are_written_with_mode_0644(project):
    assert _run() == 0
    for name in ("watchlight-evidence.json", "watchlight-junit.xml"):
        assert (project / ".watchlight" / "ci" / name).stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("text", [
    '[tool."watch\\u006cight"]\nx = 1\n', '[tool]\n"watch\\u006cight" = {x = 1}\n',
    'tool."watch\\u006cight".x = 1\n', '[ tool.  "watchlight" ]\n',
    'tool = { other = 1, watchlight = { x = 1 } }\n', 'tool = {"watch\\U0000006cight" = 1}\n',
    "[tool.'watchlight']\n",
])
def test_line_scanner_reads_quoted_and_escaped_keys(text):
    from watchlight._ci_config import _pyproject_lines_have_watchlight
    assert _pyproject_lines_have_watchlight(text)
    assert pyproject_has_watchlight_table(text)


# --------------------------------------------------------------------------- #
# A governed run counts only calls that run, and are consumed, inside its body
# --------------------------------------------------------------------------- #

RUN_HEAD = (
    "import asyncio\n"
    "from langchain_core.tools import tool\n"
    "from langgraph.prebuilt import create_react_agent\n"
    "from watchlight_langgraph import WatchlightLangGraphPlugin\n"
    "plugin = WatchlightLangGraphPlugin()\n" + TOOL
    + "agent = create_react_agent('gpt', [delete_everything])\n"
)


@pytest.mark.parametrize("body,want", [
    # awaited in the body
    ("async def main(x):\n    async with await plugin.start_run('a') as run:\n"
     + "        return await agent.ainvoke(x)\n", True),
    # in the with items, not the body
    ("async def main(x):\n    async with await plugin.start_run('a', goal_id=await agent.ainvoke(x)):\n"
     + "        pass\n", False),
    # a list comprehension in the body runs there
    ("async def main(x):\n    for _ in range(1):\n        async with await plugin.start_run('a'):\n"
     + "            res = [await agent.ainvoke(x) for _ in range(1)]\n    return res\n", True),
    # a generator expression runs later
    ("async def main(x):\n    async with await plugin.start_run('a'):\n"
     + "        later = (agent.astream(x) for _ in range(1))\n"
     + "    async for chunk in next(later):\n        print(chunk)\n", None),
    ("def main(x):\n    with plugin.start_run('a'):\n        later = (agent.invoke(x) for _ in range(1))\n"
     + "    return next(later)\n", False),
    # wrapped in a task, it runs later
    ("async def main(x):\n    async with await plugin.start_run('a'):\n"
     + "        t = asyncio.ensure_future(agent.ainvoke(x))\n    return await t\n", None),
    ("async def main(x):\n    async with await plugin.start_run('a'):\n"
     + "        await asyncio.gather(agent.ainvoke(x))\n", None),
    # a stream assigned in the block and consumed after it
    ("async def main(x):\n    async with await plugin.start_run('a'):\n        it = agent.astream(x)\n"
     + "    async for c in it:\n        print(c)\n", None),
    # consumed in place
    ("async def main(x):\n    async with await plugin.start_run('a'):\n"
     + "        async for c in agent.astream(x):\n            print(c)\n", True),
    ("def main(x):\n    with plugin.start_run('a'):\n        return [c for c in agent.stream(x)]\n", True),
    ("def main(x):\n    with plugin.start_run('a'):\n        agent.invoke(x)\n", True),
    # a run that is opened but not entered with `with`
    ("async def main(x):\n    run = await plugin.start_run('a')\n    return await agent.ainvoke(x)\n", False),
    # asyncio.wait_for and asyncio.shield, awaited in place, run there
    ("async def main(x):\n    async with await plugin.start_run('a'):\n"
     + "        return await asyncio.wait_for(agent.ainvoke(x), 5)\n", True),
    # a shielded call can outlive the run
    ("async def main(x):\n    async with await plugin.start_run('a'):\n"
     + "        return await asyncio.shield(agent.ainvoke(x))\n", None),
    ("async def main(x):\n    async with await plugin.start_run('a'):\n"
     + "        t = asyncio.wait_for(agent.ainvoke(x), 5)\n    return await t\n", None),
    ("from mylib import wait_for\nasync def main(x):\n    async with await plugin.start_run('a'):\n"
     + "        return await wait_for(agent.ainvoke(x), 5)\n", None),
    ("async def main(x, asyncio):\n    async with await plugin.start_run('a'):\n"
     + "        return await asyncio.wait_for(agent.ainvoke(x), 5)\n", None),
    # a stream held by contextlib.aclosing/closing and iterated in its block
    ("import contextlib\nasync def main(x):\n    async with await plugin.start_run('a'):\n"
     + "        async with contextlib.aclosing(agent.astream(x)) as s:\n            async for c in s:\n"
     + "                pass\n", True),
    ("import contextlib\ndef main(x):\n    with plugin.start_run('a'):\n"
     + "        with contextlib.closing(agent.stream(x)) as s:\n            for c in s:\n"
     + "                pass\n", True),
    ("import contextlib\nasync def main(x):\n    async with await plugin.start_run('a'):\n"
     + "        async with contextlib.aclosing(agent.astream(x)) as s:\n            keep = s\n"
     + "    async for c in keep:\n        pass\n", None),
    ("import contextlib\nasync def main(x):\n    async with await plugin.start_run('a'):\n"
     + "        async with contextlib.aclosing(agent.astream(x)) as s:\n            pass\n", None),
    ("from mylib import aclosing\nasync def main(x):\n    async with await plugin.start_run('a'):\n"
     + "        async with aclosing(agent.astream(x)) as s:\n            async for c in s:\n"
     + "                pass\n", None),
    # an explicit close inside the body leaves every later call unverified
    ("async def main(x):\n    async with await plugin.start_run('a') as run:\n"
     + "        await run.__aexit__(None, None, None)\n        await agent.ainvoke(x)\n", None),
    ("def main(x):\n    with plugin.start_run('a'):\n"
     + "        other.__exit__(None, None, None)\n        agent.invoke(x)\n", None),
    # complete() and terminate() on the run's own name end it
    ("async def main(x):\n    async with await plugin.start_run('a') as run:\n"
     + "        await run.complete()\n        await agent.ainvoke(x)\n", None),
    ("import contextlib\nasync def main(x):\n    async with await plugin.start_run('a') as run:\n"
     + "        await run.terminate()\n"
     + "        async with contextlib.aclosing(agent.astream(x)) as s:\n            async for c in s:\n"
     + "                pass\n", None),
    # calls on other objects, with an `as` name, and calls after the use
    ("def main(x, other):\n    with plugin.start_run('a') as run:\n"
     + "        other.__exit__(None, None, None)\n        agent.invoke(x)\n", True),
    ("async def main(x, other_stream):\n    async with await plugin.start_run('a') as run:\n"
     + "        await other_stream.aclose()\n        await agent.ainvoke(x)\n", True),
    ("async def main(x):\n    async with await plugin.start_run('a') as run:\n"
     + "        await agent.ainvoke(x)\n        await run.complete()\n", True),
    # the handle leaves the scan's view before the call
    ("async def main(x):\n    async with await plugin.start_run('a') as run:\n"
     + "        r2 = run\n        await r2.complete()\n        await agent.ainvoke(x)\n", None),
    ("async def main(x):\n    async with await plugin.start_run('a') as run:\n"
     + "        await getattr(run, 'complete')()\n        await agent.ainvoke(x)\n", None),
    ("async def finish(h):\n    await h.complete()\n"
     + "async def main(x):\n    async with await plugin.start_run('a') as run:\n"
     + "        await finish(run)\n        await agent.ainvoke(x)\n", None),
    ("async def main(x):\n    async with await plugin.start_run('a') as run:\n"
     + "        handles = [run]\n        await handles[0].terminate()\n        await agent.ainvoke(x)\n", None),
    ("async def main(x, finish):\n    async with await plugin.start_run('a') as run:\n"
     + "        await finish(*[run])\n        await agent.ainvoke(x)\n", None),
    ("async def main(x, other):\n    async with await plugin.start_run('a') as run:\n"
     + "        run = other\n        await agent.ainvoke(x)\n", None),
    # control: other methods on the handle keep the run open
    ("async def main(x):\n    async with await plugin.start_run('a') as run:\n"
     + "        await run.authorize_action('read')\n        run.record('x')\n"
     + "        await agent.ainvoke(x)\n", True),
])
def test_a_call_must_run_and_be_consumed_inside_the_run_body(tmp_path, body, want):
    (tmp_path / "graph.py").write_text(RUN_HEAD + body)
    assert [s.governed for s in scan(tmp_path).sites] == [want]


def test_uses_are_matched_by_scope(tmp_path):
    (tmp_path / "graph.py").write_text(
        RUN_HEAD
        + "async def main(x):\n    async with await plugin.start_run('a'):\n        return await agent.ainvoke(x)\n"
        + "async def other(agent):\n    return await agent.ainvoke({})\n"      # a parameter, not the module agent
        + "def build():\n    agent = object()\n    return agent\n"            # a local, not the module agent
    )
    assert [s.governed for s in scan(tmp_path).sites] == [True]
    (tmp_path / "graph.py").write_text(
        RUN_HEAD + "async def other():\n    return await agent.ainvoke({})\n"   # the module agent, ungoverned
    )
    assert [s.governed for s in scan(tmp_path).sites] == [False]


STATEGRAPH = (
    "from langchain_core.tools import tool\n"
    "from langgraph.graph import StateGraph, MessagesState, START\n"
    "from langgraph.prebuilt import ToolNode, tools_condition\n"
    "from watchlight.langgraph import governed_plugin\n" + TOOL
    + "plugin = governed_plugin('watchlight.policy.json')\n"
    "tool_node = ToolNode([delete_everything])\n"
    "builder = StateGraph(MessagesState)\n"
    "builder.add_node('tools', tool_node)\n"
    "builder.add_edge(START, 'tools')\n"
    "graph = builder.compile()\n"
)


@pytest.mark.parametrize("tail,want", [
    ("async def main(x):\n    async with await plugin.start_run('a'):\n        return await graph.ainvoke(x)\n", True),
    ("async def main(x):\n    return await graph.ainvoke(x)\n", False),
    ("def export():\n    return graph\n", None),
    ("", None),        # compiled and never run here: nothing to follow
])
def test_a_tool_node_in_a_compiled_state_graph(tmp_path, tail, want):
    (tmp_path / "graph.py").write_text(STATEGRAPH + tail)
    r = scan(tmp_path)
    assert [s.governed for s in r.sites] == [want]
    assert {t.subject: t.governed for t in r.tools} == {"delete_everything": want}


def test_a_tool_node_added_twice_to_one_builder_is_not_a_cycle(tmp_path):
    # the same ToolNode under two node names, the graph run inside a run.
    (tmp_path / "graph.py").write_text(
        STATEGRAPH + "builder.add_node('again', tool_node)\n"
        + "async def main(x):\n    async with await plugin.start_run('a'):\n        return await graph.ainvoke(x)\n"
    )
    r = scan(tmp_path)
    assert [s.governed for s in r.sites] == [True]
    assert {t.subject: t.governed for t in r.tools} == {"delete_everything": True}


def test_nested_graphs_are_followed_in_linear_time(tmp_path):
    # 20 levels: each graph is added twice to the next builder. Every
    # finished verdict is computed once, so this stays fast.
    import time
    levels = 20
    src = [STATEGRAPH.split("builder = ")[0], "b0 = StateGraph(MessagesState)\n",
           "b0.add_node('a', tool_node)\ng0 = b0.compile()\n"]
    for i in range(1, levels + 1):
        src.append(f"b{i} = StateGraph(MessagesState)\nb{i}.add_node('a', g{i - 1})\n"
                   + f"b{i}.add_node('b', g{i - 1})\ng{i} = b{i}.compile()\n")
    src.append(f"async def main(x):\n    async with await plugin.start_run('a'):\n"
               + f"        return await g{levels}.ainvoke(x)\n")
    (tmp_path / "graph.py").write_text("".join(src))
    began = time.monotonic()
    r = scan(tmp_path)
    assert time.monotonic() - began < 2.0
    assert [s.governed for s in r.sites] == [True]


def test_a_graph_added_back_into_its_own_builder_is_unverified(tmp_path):
    # following the graph must end, never recurse without bound.
    (tmp_path / "graph.py").write_text(STATEGRAPH + "builder.add_node('self', graph)\n")
    r = scan(tmp_path)
    assert [s.governed for s in r.sites] == [None]
    assert {t.subject: t.governed for t in r.tools} == {"delete_everything": None}


# --------------------------------------------------------------------------- #
# Class bodies and attributes
# --------------------------------------------------------------------------- #

S1 = (
    "from langchain_core.tools import tool\n"
    "from langgraph.prebuilt import create_react_agent\n"
    "from watchlight_langgraph import WatchlightLangGraphPlugin\n"
    "plugin = WatchlightLangGraphPlugin()\n" + TOOL
    + "@tool\ndef safe_tool(path: str) -> str:\n    return path\n"
)
GOVERNED_MAIN = "async def main(x):\n    async with await plugin.start_run('a'):\n        await agent.ainvoke(x)\n"


def test_an_agent_bound_in_a_class_body_is_unresolved(tmp_path):
    # the module-level agent is governed; the class-body agent of the
    # same name is a different binding the scan cannot follow.
    (tmp_path / "graph.py").write_text(
        S1 + "class Bot:\n    agent = create_react_agent('gpt', [delete_everything])\n"
        + "    def run(self, x):\n        return self.agent.invoke(x)\n"
        + "agent = create_react_agent('gpt', [safe_tool])\n" + GOVERNED_MAIN
    )
    r = scan(tmp_path)
    assert sorted((s.source, s.governed) for s in r.sites) == [("graph.py:12", None), ("graph.py:15", True)]
    assert {t.subject: t.governed for t in r.tools} == {"delete_everything": None, "safe_tool": True}


def test_a_class_body_read_never_reaches_the_module_binding(tmp_path):
    # A read in the class body sees the class binding, a method body does not.
    (tmp_path / "graph.py").write_text(
        S1 + "agent = create_react_agent('gpt', [delete_everything])\n"
        + "class Bot:\n    agent = 1\n    x = agent\n"
        + "    def run(self, x):\n        return agent.invoke(x)\n" + GOVERNED_MAIN
    )
    assert [s.governed for s in scan(tmp_path).sites] == [False]


def test_an_agent_bound_to_an_attribute_is_unresolved(tmp_path):
    (tmp_path / "graph.py").write_text(
        S1 + "class Bot:\n    def __init__(self):\n"
        + "        self.agent = create_react_agent('gpt', [delete_everything])\n"
        + "obj = Bot()\nobj.agent = create_react_agent('gpt', [safe_tool])\n"
    )
    r = scan(tmp_path)
    assert [s.governed for s in r.sites] == [None, None]
    assert {t.subject: t.governed for t in r.tools} == {"delete_everything": None, "safe_tool": None}


@pytest.mark.parametrize("tail", [
    # a graph compiled in a class body
    "class Holder:\n    g = builder.compile()\ndef unguarded(x):\n    return Holder.g.invoke(x)\n",
    "class Holder:\n    g = builder.compile()\n",
])
def test_a_graph_compiled_in_a_class_body_is_unresolved(tmp_path, tail):
    (tmp_path / "graph.py").write_text(
        STATEGRAPH
        + "async def main(x):\n    async with await plugin.start_run('a'):\n        return await graph.ainvoke(x)\n"
        + tail
    )
    assert [s.governed for s in scan(tmp_path).sites] == [None]


def test_a_builder_bound_in_a_class_body_is_unresolved(tmp_path):
    (tmp_path / "graph.py").write_text(
        STATEGRAPH.split("builder = ")[0]
        + "class G:\n    builder = StateGraph(MessagesState)\n    builder.add_node('tools', tool_node)\n"
        + "    graph = builder.compile()\n"
    )
    assert [s.governed for s in scan(tmp_path).sites] == [None]


# --------------------------------------------------------------------------- #
# Parameters and rebinding resolve to nothing
# --------------------------------------------------------------------------- #

def test_a_parameter_shadowing_an_import_resolves_to_nothing(tmp_path):
    # a parameter of the same name hides the import
    tools, _ = _agent_file(
        tmp_path,
        "def build(WatchlightGateMiddleware):\n"
        "    agent = create_agent('gpt', [delete_everything], middleware=[WatchlightGateMiddleware()])\n"
        "    return agent\n",
        "from watchlight_langchain import WatchlightGateMiddleware\n",
    )
    assert tools == {"delete_everything": None}
    for shadow in ("def f(*WatchlightGateMiddleware): pass\n", "def f(**WatchlightGateMiddleware): pass\n",
                   "def f(*, WatchlightGateMiddleware): pass\n", "def f(WatchlightGateMiddleware, /): pass\n",
                   "for WatchlightGateMiddleware in []: pass\n", "[WatchlightGateMiddleware for WatchlightGateMiddleware in []]\n",
                   "with open('x') as WatchlightGateMiddleware: pass\n",
                   "try:\n    pass\nexcept Exception as WatchlightGateMiddleware:\n    pass\n",
                   "(WatchlightGateMiddleware := 1)\n"):
        tools, _ = _agent_file(
            tmp_path,
            shadow + "agent = create_agent('gpt', [delete_everything], middleware=[WatchlightGateMiddleware()])\n",
            "from watchlight_langchain import WatchlightGateMiddleware\n",
        )
        assert tools == {"delete_everything": None}, shadow


def test_a_name_rebound_to_something_else_has_no_kind(tmp_path):
    # a name bound again to something else has no kind
    head = "from watchlight_langchain import WatchlightGateMiddleware\n"
    tools, _ = _agent_file(
        tmp_path,
        "mw = WatchlightGateMiddleware(plugin=None)\nmw = object()\n"
        "agent = create_agent('gpt', [delete_everything], middleware=[mw])\n", head)
    assert tools == {"delete_everything": None}
    tools, _ = _agent_file(
        tmp_path,
        "mw = WatchlightGateMiddleware(plugin=None)\nfor mw in []: pass\n"
        "agent = create_agent('gpt', [delete_everything], middleware=[mw])\n", head)
    assert tools == {"delete_everything": None}
    tools, _ = _agent_file(
        tmp_path,
        "mw = WatchlightGateMiddleware(plugin=None)\n"
        "agent = create_agent('gpt', [delete_everything], middleware=[mw])\n", head)
    assert tools == {"delete_everything": True}


def test_controls_that_stay_as_they_are(tmp_path):
    # a plugin constructed inline; a factory named like ours from elsewhere;
    # an agent handed to a governed factory leaves the scan's view.
    (tmp_path / "graph.py").write_text(
        "from langchain_core.tools import tool\n"
        "from langgraph.prebuilt import create_react_agent\n"
        "from watchlight_langgraph import WatchlightLangGraphPlugin as P\n" + TOOL
        + "agent = create_react_agent('gpt', [delete_everything])\n"
        "async def main(x):\n    async with await P().start_run('a'):\n        return await agent.ainvoke(x)\n"
    )
    assert [t.governed for t in scan(tmp_path).tools] == [True]
    (tmp_path / "graph.py").write_text(
        "from langchain_core.tools import tool\nfrom mycompany.shim import create_governed_agent\n" + TOOL
        + "agent = create_governed_agent('gpt', [delete_everything])\n"
    )
    assert [t.governed for t in scan(tmp_path).tools] == [False]
    (tmp_path / "graph.py").write_text(
        LC + "from watchlight_langchain import create_governed_agent\n" + TOOL
        + "sub = create_agent('gpt', [delete_everything])\n"
        "agent = create_governed_agent('gpt', [], subagents=[sub])\n"
    )
    assert [t.governed for t in scan(tmp_path).tools] == [None]


# --------------------------------------------------------------------------- #
# Code inside a virtualenv, outside its installation, and exclude matching
# --------------------------------------------------------------------------- #

def test_code_placed_inside_a_virtualenv_is_reported_unverified(project, capsys):
    # pyvenv.cfg plus an (empty) site-packages, and a tool beside them.
    venv = project / "src" / "danger"
    _venv(venv)
    (venv / "tools.py").write_text(HIDDEN)
    (venv / "bin").mkdir()
    (venv / "bin" / "activate_this.py").write_text("x = 1\n")
    (venv / "lib" / "python3.12" / "extra.py").write_text("x = 1\n")
    assert _run() == 0
    items = _by_code(_evidence(project), "excluded_dir")
    assert sorted((i["source"], i["basis"], i["detail_args"]["rule"]) for i in items) == [
        ("src/danger", "configured", "scan.third_party"),        # bin/ is the installation
        ("src/danger/lib/python3.12/extra.py", "unverified", "scan.virtualenv_extra"),
        ("src/danger/tools.py", "unverified", "scan.virtualenv_extra"),
    ]
    assert _run("--min-coverage", "100") == 1
    assert "2 unverified excluded path(s) hold Python files" in capsys.readouterr().out


def test_bare_exclude_matches_only_at_the_top(project, capsys):
    # "scripts" is not directly under the root or a scan path, so it
    # matches nothing: a configured item and one summary line, not an error.
    (project / "src" / "agent" / "scripts").mkdir(parents=True)
    (project / "src" / "agent" / "scripts" / "t.py").write_text(HIDDEN)
    _config(project, 'scan = ["src"]\nexclude = ["scripts", "nope/x", "scripts"]\n')
    assert _run() == 0
    out = capsys.readouterr().out
    assert "  exclude: 'scripts', 'nope/x' match(es) nothing in this checkout" in out
    doc = _evidence(project)
    items = _by_code(doc, "exclude_unmatched")
    assert [(i["source"], i["basis"], i["status"], i["basis_refs"]["rule"]) for i in items] == [
        ("nope/x", "configured", "not_run", "scan.config_exclude_unmatched"),
        ("scripts", "configured", "not_run", "scan.config_exclude_unmatched"),
    ]
    assert ev.render_detail(items[0]) == "this exclude entry matches nothing in this checkout (scan.config_exclude_unmatched)"
    assert any(i["subject"] == "hidden" for i in doc["items"])
    _config(project, 'scan = ["src"]\nexclude = ["src/agent/scripts"]\n')
    assert _run() == 0
    [item] = _by_code(_evidence(project), "excluded_dir")
    assert (item["source"], item["basis"]) == ("src/agent/scripts", "configured")
    # A bare name directly under a scan path matches there, and not deeper.
    (project / "src" / "scripts").mkdir()
    (project / "src" / "scripts" / "s.py").write_text("x = 1\n")
    _config(project, 'scan = ["src"]\nexclude = ["scripts"]\n')
    assert _run() == 0
    doc = _evidence(project)
    assert [i["source"] for i in _by_code(doc, "excluded_dir")] == ["src/scripts"]
    assert any(i["subject"] == "hidden" for i in doc["items"])


def test_an_exclude_that_removes_a_scan_path_is_refused(project, capsys):
    # an exclude that names the scan path itself
    _config(project, 'scan = ["src"]\nexclude = ["src"]\n')
    assert _run() == 2
    assert "exclude 'src' removes the scan path 'src'" in capsys.readouterr().err
