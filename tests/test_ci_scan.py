"""The static coverage scan: the corpus in tests/fixtures/scan, the guarantee
that nothing is imported, and the basis pairing on the evidence it produces."""
import json
import os
import pathlib
import shutil

from watchlight import cli
from watchlight import evidence as ev
from watchlight.scan import scan

HERE = pathlib.Path(__file__).parent
CORPUS = HERE / "fixtures" / "scan"


def _tools(result):
    return {(t.rule, t.subject): t.governed for t in result.tools}


def test_governed_corpus():
    r = scan(CORPUS, ["governed"])
    assert _tools(r) == {
        ("de.gov_tool", "refund"): True,
        ("de.gov_tool", "read_invoice"): True,       # from gov.as_(...)
        ("de.gov_tool", "send_email"): True,         # `govern` imported by name
        ("de.gov_tool", "archive"): True,            # gov.tool("archive")(fn)
        ("de.gov_tool", "restart_service"): True,    # governor imported from another module
        ("langchain.tool", "search_docs"): True,     # create_agent with the middleware
        ("langchain.tool", "lookup_order"): True,
        ("langchain.structured_tool", "get_weather"): True,  # invoked inside a governed run
    }
    agents = {(s.rule, s.governed) for s in r.sites}
    assert agents == {("langchain.create_agent", True), ("langgraph.create_react_agent", True)}
    assert r.findings == []
    assert r.detector_ran and r.governed_tools == len(r.tools)


def test_ungoverned_corpus():
    r = scan(CORPUS, ["ungoverned"])
    assert _tools(r) == {
        ("langchain.tool", "delete_records"): False,
        ("mcp.fastmcp_tool", "read_file"): False,
        ("mcp.fastmcp_tool", "write_file"): False,
    }
    assert [(s.rule, s.governed) for s in r.sites] == [("langchain.create_agent", False)]
    assert r.governed_tools == 0


def test_dynamic_corpus_is_unverified():
    r = scan(CORPUS, ["dynamic"])
    assert _tools(r) == {
        ("de.gov_tool", "by_variable"): None,
        ("langchain.tool", "computed"): None,
    }
    assert [(f.code, f.source) for f in r.findings] == [("parse_error", "dynamic/unparsable.py")]


def test_no_detector_corpus():
    r = scan(CORPUS, ["no_detector"])
    assert r.tools == [] and not r.detector_ran
    assert sorted((f.code, f.framework) for f in r.findings) == [
        ("no_detector", "google-adk"),
        ("no_detector", "pydantic-ai"),
    ]


def test_mcp_config_server_is_unlinked_and_values_stay_out():
    r = scan(CORPUS, ["mcp"])
    assert [(s.rule, s.subject, s.governed, s.source) for s in r.sites] == [
        ("mcp.config", "github", None, "mcp/.mcp.json#0")
    ]


def test_mcp_config_governed_only_by_a_known_pep_launch(tmp_path):
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "files": {"command": "python", "args": ["-m", "my_watchlight_pep"]},
        "stdio": {"command": "python3", "args": ["pep_stdio.py"]},
        "http": {"url": "http://127.0.0.1:9700/mcp"},
        "other": {"url": "http://127.0.0.1:9800/mcp"},
    }}))
    (tmp_path / "pep.py").write_text(
        "import watchlight_mcp\n"
        "watchlight_mcp.serve(listen_addr='127.0.0.1:9700', upstream_server='github')\n"
    )
    (tmp_path / "pep_stdio.py").write_text(
        "from watchlight_mcp import serve_stdio\nserve_stdio(upstream_server='fs')\n"
    )
    shutil.copy(CORPUS / "ungoverned" / "fastmcp_server.py", tmp_path / "server.py")
    r = scan(tmp_path)
    assert sorted((s.rule, s.subject, s.governed) for s in r.sites) == [
        ("mcp.config", "files", None),      # a module name containing "watchlight" proves nothing
        ("mcp.config", "http", True),       # url matches a serve(listen_addr=...) call
        ("mcp.config", "other", None),
        ("mcp.config", "stdio", True),      # python <file> where the file calls serve_stdio
        ("mcp.pep_serve", "fs", True),
        ("mcp.pep_serve", "github", True),
    ]
    # A PEP is present, and the scan cannot link the FastMCP server to it.
    assert {t.governed for t in r.tools} == {None}


def test_tools_list_named_after_watchlight_does_not_govern_the_agent(tmp_path):
    (tmp_path / "a.py").write_text(
        "from langchain.agents import create_agent\n"
        "from langchain_core.tools import tool\n"
        "@tool\n"
        "def watchlight_lookup(q: str) -> str:\n"
        "    return q\n"
        "agent = create_agent('model', tools=[watchlight_lookup])\n"
    )
    r = scan(tmp_path)
    assert [s.governed for s in r.sites] == [False]
    assert _tools(r) == {("langchain.tool", "watchlight_lookup"): False}


def test_scan_never_imports_or_runs_a_file(tmp_path, monkeypatch):
    sentinel = tmp_path / "sentinel.txt"
    monkeypatch.setenv("WL_SCAN_SENTINEL", str(sentinel))
    monkeypatch.chdir(tmp_path)
    r = scan(CORPUS)
    # The scan read the file: it found the tool the module declares.
    assert ("de.gov_tool", "side_effect_tool") in _tools(r)
    assert not sentinel.exists()
    assert not (tmp_path / "wl-scan-sentinel.txt").exists()
    assert not (CORPUS / "side_effect" / "__pycache__").exists()


def test_symlinks_and_excluded_directories_are_not_followed(tmp_path):
    (tmp_path / "node_modules").mkdir()
    shutil.copy(CORPUS / "governed" / "de_core.py", tmp_path / "node_modules" / "x.py")
    (tmp_path / "skip" / "me").mkdir(parents=True)
    shutil.copy(CORPUS / "governed" / "de_core.py", tmp_path / "skip" / "me" / "y.py")
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    shutil.copy(CORPUS / "governed" / "de_core.py", outside / "z.py")
    try:
        os.symlink(outside, tmp_path / "link")
    except OSError:
        pass
    r = scan(tmp_path, ["."], ["skip/me"])
    assert r.tools == []


def _corpus_evidence(tmp_path, monkeypatch, strict=False):
    project = tmp_path / "project"
    shutil.copytree(CORPUS, project / "src")
    shutil.copytree(HERE / "fixtures" / "ci" / "project" / "policies", project / "policies")
    (project / "watchlight.toml").write_text(
        '[test]\nsuites = ["policies/suite.json"]\nscan = ["src"]\n'
    )
    monkeypatch.chdir(project)
    monkeypatch.setenv("WL_SCAN_SENTINEL", str(tmp_path / "sentinel.txt"))
    code = cli.main(["test", "--ci"] + (["--strict"] if strict else []))
    doc = json.loads((project / ".watchlight" / "ci" / "watchlight-evidence.json").read_text())
    return code, doc


def test_basis_pairing_holds_for_every_item_the_corpus_produces(tmp_path, monkeypatch):
    code, doc = _corpus_evidence(tmp_path, monkeypatch)
    assert code == 0
    assert ev.schema_errors(doc) == []
    assert doc["items"]
    seen = set()
    for item in doc["items"]:
        seen.add((item["basis"], item["status"]))
        if item["basis"] != "tested":
            assert item["status"] == "not_run", item
            assert "caveat" not in item
        else:
            assert item["status"] in ("pass", "fail")
            assert item["caveat"] == ev.CAVEAT
    # The corpus exercises every basis.
    assert {b for b, _ in seen} == {"tested", "configured", "unverified"}
    codes = {i["detail_code"] for i in doc["items"]}
    assert {"no_detector", "parse_error", "tool_dynamic", "tool_ungoverned", "tool_governed",
            "no_deny_case", "suite_policy_not_project", "agent_ungoverned",
            "mcp_server_unlinked"} <= codes
    # A no_detector item never counts toward coverage: coverage items are tools only.
    nd = [i for i in doc["items"] if i["detail_code"] == "no_detector"]
    assert all(i["basis"] == "unverified" for i in nd) and len(nd) == 2
    assert not (tmp_path / "sentinel.txt").exists()


def test_two_runs_on_the_same_tree_give_identical_ids(tmp_path, monkeypatch):
    _, first = _corpus_evidence(tmp_path / "a", monkeypatch)
    _, second = _corpus_evidence(tmp_path / "b", monkeypatch)
    assert [i["id"] for i in first["items"]] == [i["id"] for i in second["items"]]
    assert first["items"] == second["items"]
    assert first["policy_set_sha256"] == second["policy_set_sha256"]
