"""`watchlight test --ci`: exit codes, outputs, config, and what never leaves
the run (the canary)."""
import json
import pathlib
import shutil
import re

import pytest

from watchlight import cli
from watchlight import evidence as ev
from watchlight._ci_config import ConfigError, parse_toml_subset, pyproject_has_watchlight_table

HERE = pathlib.Path(__file__).parent
PROJECT = HERE / "fixtures" / "ci" / "project"
CANARY = "WLCANARY9f3ee1d0"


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


def _suite(project):
    return json.loads((project / "policies" / "suite.json").read_text())


def _write_suite(project, suite):
    (project / "policies" / "suite.json").write_text(json.dumps(suite))


# --------------------------------------------------------------------------- #
# Exit codes
# --------------------------------------------------------------------------- #

def test_exit_0_on_a_passing_project(project, capsys):
    assert _run() == 0
    out = capsys.readouterr().out
    assert "PASS" in out and "hashed, not signed" in out
    doc = _evidence(project)
    ev.validate(doc)
    by = {(i["category"], i["subject"]): i for i in doc["items"]}
    assert by[("unauthorized_tool", "refund")]["status"] == "pass"
    assert by[("unauthorized_tool", "refund")]["basis"] == "tested"
    assert by[("unauthorized_tool", "read_invoice")]["detail_code"] == "no_deny_case"
    assert by[("unauthorized_tool", "read_invoice")]["basis"] == "unverified"
    assert by[("approval_requirement", "wire")]["status"] == "pass"
    assert by[("policy_regression", "large refund denies")]["basis_refs"]["test_ids"] == [
        "policies/suite.json#1"
    ]
    assert [i["path"] for i in doc["inputs"]] == [
        "policies/policy.json", "policies/suite.json", "watchlight.toml"
    ]
    assert doc["edition"] == "de" and doc["schema"] == "watchlight.evidence/v1"
    assert doc["source"] == {"git_commit": "unknown", "git_dirty": False}


def test_exit_1_on_a_failed_case(project, capsys):
    suite = _suite(project)
    suite["tests"][1]["expect"] = "Allow"   # the large refund is denied, not allowed
    _write_suite(project, suite)
    assert _run() == 1
    out = capsys.readouterr().out
    assert "FAIL" in out
    doc = _evidence(project)
    by = {(i["category"], i["subject"]): i for i in doc["items"]}
    assert by[("policy_regression", "large refund denies")]["status"] == "fail"
    assert by[("policy_regression", "large refund denies")]["detail_code"] == "case_failed"


def test_exit_1_when_a_deny_case_for_a_governed_tool_allows(project):
    suite = _suite(project)
    suite["tests"].append(
        {"name": "read invoice must deny", "action": "read_invoice", "expect": "Deny"}
    )
    _write_suite(project, suite)
    assert _run() == 1
    by = {(i["category"], i["subject"]): i for i in _evidence(project)["items"]}
    item = by[("unauthorized_tool", "read_invoice")]
    assert (item["basis"], item["status"], item["detail_code"]) == ("tested", "fail", "deny_case_failed")
    assert item["detail_args"] == {"tool": "read_invoice", "failed": 1, "count": 1}


def test_exit_1_on_a_failed_approval_requirement(project):
    suite = _suite(project)
    suite["tests"][3]["context"] = {"amount": 10}
    _write_suite(project, suite)
    assert _run() == 1
    by = {(i["category"], i["subject"]): i for i in _evidence(project)["items"]}
    assert by[("approval_requirement", "wire")]["detail_code"] == "approval_not_required"


def test_exit_2_on_a_config_error(project, capsys):
    (project / "watchlight.toml").write_text('[test]\nsuitez = ["policies/suite.json"]\n')
    assert _run() == 2
    assert "unknown key 'suitez'" in capsys.readouterr().err
    assert not (project / ".watchlight" / "ci" / "watchlight-evidence.json").exists()


def test_exit_2_on_a_suite_that_cannot_run(project, capsys):
    suite = _suite(project)
    suite["tests"][0]["expcet"] = "Allow"
    _write_suite(project, suite)
    assert _run() == 2
    assert "unknown key" in capsys.readouterr().err


def test_exit_2_when_the_engine_cannot_decide_a_fixture(project, capsys):
    suite = _suite(project)
    suite["tests"][0]["resource"] = 'Unknown::"x"'
    _write_suite(project, suite)
    assert _run() == 2
    assert "could not decide a fixture" in capsys.readouterr().err


def test_exit_2_on_tool_watchlight_in_pyproject(project, capsys):
    (project / "pyproject.toml").write_text('[project]\nname = "x"\n\n[tool.watchlight]\nstrict = true\n')
    assert _run() == 2
    assert "[tool.watchlight]" in capsys.readouterr().err


def test_exit_2_on_usage_errors(project):
    assert cli.main(["test"]) == 2
    assert _run("--min-coverage", "120") == 2
    assert _run("--config", "missing.toml") == 2
    with pytest.raises(SystemExit) as exc:
        _run("--min-coverage", "lots")
    assert exc.value.code == 2


def test_exit_2_on_a_path_outside_the_project(project):
    (project / "watchlight.toml").write_text('[test]\nsuites = ["../elsewhere/suite.json"]\n')
    assert _run() == 2


def test_strict_fails_on_unverified_items(project, capsys):
    assert _run() == 0
    assert _run("--strict") == 1
    assert "unverified item(s) (--strict)" in capsys.readouterr().out
    (project / "watchlight.toml").write_text(
        '[test]\nsuites = ["policies/suite.json"]\nscan = ["src"]\nstrict = true\n'
    )
    assert _run() == 1
    assert _run("--no-strict") == 0


def test_min_coverage(project, capsys):
    assert _run("--min-coverage", "100") == 0
    (project / "src" / "extra.py").write_text(
        "from langchain_core.tools import tool\n"
        "@tool\n"
        "def unguarded(q: str) -> str:\n"
        "    return q\n"
    )
    assert _run("--min-coverage", "80") == 1     # 3 of 4 governed: 75%
    assert "coverage 75.0% is below 80%" in capsys.readouterr().out
    assert _run("--min-coverage", "75") == 0


def test_min_coverage_with_no_tools_found_fails(project, capsys):
    (project / "src" / "app.py").unlink()
    (project / "src" / "agent.py").write_text("from pydantic_ai import Agent\nagent = Agent('m')\n")
    suite = _suite(project)
    _write_suite(project, suite)
    assert _run() == 0
    assert "coverage: no tools found in scan paths" in capsys.readouterr().out
    for extra in ((), ("--no-strict",), ("--strict",)):
        assert _run("--min-coverage", "90", *extra) == 1
        out = capsys.readouterr().out
        assert "no tools found in scan paths" in out.splitlines()[-1]


# --------------------------------------------------------------------------- #
# Outputs
# --------------------------------------------------------------------------- #

def test_junit_and_custom_out_dir(project, tmp_path):
    out = tmp_path / "reports"
    assert _run("--out", str(out)) == 0
    text = (out / "watchlight-junit.xml").read_text()
    doc = json.loads((out / "watchlight-evidence.json").read_text())
    top = re.search(r'<testsuites name="watchlight" tests="(\d+)" failures="(\d+)" skipped="(\d+)">', text)
    assert top, text[:200]
    assert int(top.group(1)) == len(doc["items"]) == text.count("<testcase ")
    assert int(top.group(2)) == 0
    assert int(top.group(3)) == sum(1 for i in doc["items"] if i["status"] == "not_run")
    assert int(top.group(3)) == text.count("<skipped ")
    assert '<testsuite name="watchlight.policy_regression"' in text
    assert text.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    assert ev.verify_digest((out / "watchlight-evidence.json").read_bytes())


def test_junit_escapes_attribute_text():
    from watchlight.ci import _xml_attr

    assert _xml_attr('a<b>&"c\n\x01') == "a&lt;b&gt;&amp;&quot;c&#10;"


def test_policy_set_hash_covers_the_policy_bytes(project):
    _run()
    first = _evidence(project)["policy_set_sha256"]
    policy = project / "policies" / "policy.json"
    policy.write_text(policy.read_text().replace("refunds up to the limit", "refunds up to the cap"))
    _run()
    assert _evidence(project)["policy_set_sha256"] != first


def test_delegation_items_are_not_emitted_yet(project):
    _run()
    assert not [i for i in _evidence(project)["items"] if i["category"] == "delegation_boundary"]


# --------------------------------------------------------------------------- #
# The canary: values never reach the evidence or the JUnit report
# --------------------------------------------------------------------------- #

def test_canary_never_appears_in_evidence_or_junit(project, monkeypatch, capsys):
    monkeypatch.setenv("WL_TEST_SECRET", CANARY)
    monkeypatch.setenv(CANARY, "1")
    suite = _suite(project)
    suite["tests"][0]["context"] = {"amount": 100, "note": CANARY}
    suite["tests"][2]["principal"] = f'User::"{CANARY}"'
    suite["tests"][2]["expect"] = "Deny"     # a failing case still carries no value
    suite["tests"].append({"action": "refund", "principal": f'User::"{CANARY}"',
                           "context": {"amount": 900, "memo": CANARY}, "expect": "Deny"})
    _write_suite(project, suite)
    policy = project / "policies" / "policy.json"
    policy.write_text(policy.read_text().replace("refunds up to the limit", f"refunds {CANARY}"))
    app = project / "src" / "app.py"
    app.write_text(app.read_text() + (
        f'\nAPI_KEY = "{CANARY}"\n\n'
        f'@gov.tool("lookup", context={{"token": "{CANARY}"}}, resource="Doc::\\"{CANARY}\\"")\n'
        "def lookup(q):\n"
        f'    return "{CANARY}"\n'
    ))
    (project / ".mcp.json").write_text(json.dumps({"mcpServers": {"files": {
        "command": "run", "args": [CANARY], "env": {"TOKEN": CANARY}, "url": CANARY}}}))
    (project / "watchlight.toml").write_text(
        f'# {CANARY}\n[test]\nsuites = ["policies/suite.json"]\nscan = ["src", ".mcp.json"]\n'
    )
    assert _run() == 1
    capsys.readouterr()
    evidence_text = (project / ".watchlight/ci/watchlight-evidence.json").read_text()
    junit_text = (project / ".watchlight/ci/watchlight-junit.xml").read_text()
    assert CANARY not in evidence_text
    assert CANARY not in junit_text
    # The run did read the places the canary sits.
    doc = json.loads(evidence_text)
    subjects = {i["subject"] for i in doc["items"]}
    assert {"lookup", "files", "fixture-4"} <= subjects


# --------------------------------------------------------------------------- #
# watchlight.toml
# --------------------------------------------------------------------------- #

def test_toml_subset_parser():
    tables = parse_toml_subset(
        '# comment\n[test]\nsuites = [\n  "a.json", # one\n  \'b.json\',\n]\n'
        'min_coverage = 80.5\nstrict = true\nout = "o\\u0041"\n'
    )
    assert tables["test"] == {
        "suites": ["a.json", "b.json"], "min_coverage": 80.5, "strict": True, "out": "oA"
    }
    for bad in ('[test]\nx = 1\nx = 2\n', '[test]\nx = """a"""\n', '[test]\nx = 1 2\n',
                '[test]\nx = {a = 1}\n', '[test]\n[test]\n', '[test]\nx = "a\n'):
        with pytest.raises(ConfigError):
            parse_toml_subset(bad)


def test_pyproject_detection():
    assert pyproject_has_watchlight_table('[tool.watchlight]\nx = 1\n')
    assert pyproject_has_watchlight_table('[tool.watchlight.test]\nx = 1\n')
    assert pyproject_has_watchlight_table('[tool]\nwatchlight = { strict = true }\n')
    assert not pyproject_has_watchlight_table('[tool.watchlightish]\n[tool.ruff]\n')
    assert not pyproject_has_watchlight_table('[project]\nname = "watchlight"\n')


def test_no_config_scans_the_working_directory(tmp_path, monkeypatch, capsys):
    shutil.copy(PROJECT / "src" / "app.py", tmp_path / "app.py")
    monkeypatch.chdir(tmp_path)
    assert _run() == 0
    doc = _evidence(tmp_path)
    assert doc["inputs"] == []
    assert {i["category"] for i in doc["items"]} == {"governance_coverage", "unauthorized_tool"}
