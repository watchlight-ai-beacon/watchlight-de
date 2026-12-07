"""docs/ci.md, the `watchlight test --help` texts of both lanes and the
evidence schema state the same facts: these tests keep them from drifting."""
import json
import pathlib
import re
import shutil

import pytest

from watchlight import ci, cli
from watchlight.scan import scan

ROOT = pathlib.Path(__file__).parent.parent
DOCS = (ROOT / "docs" / "ci.md").read_text(encoding="utf-8")
RULES = (ROOT / "docs" / "ci-scan-rules.md").read_text(encoding="utf-8")
SCHEMA = json.loads((ROOT / "schemas" / "evidence-v1.json").read_text(encoding="utf-8"))
TS_CI = (ROOT / "ts" / "src" / "ci.ts").read_text(encoding="utf-8")


def _headings(doc=DOCS):
    """(level, title, line index) of every heading outside code fences."""
    found, fenced = [], False
    for i, line in enumerate(doc.splitlines()):
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced:
            m = re.match(r"(#+) (.+)$", line)
            if m:
                found.append((len(m.group(1)), m.group(2), i))
    return found


def _section(title, doc=DOCS):
    """The text under a heading, up to the next heading of the same or a higher level."""
    lines = doc.splitlines()
    heads = _headings(doc)
    [(level, _, start)] = [h for h in heads if h[1] == title]
    end = next((i for lv, _, i in heads if i > start and lv <= level), len(lines))
    return "\n".join(lines[start + 1:end]) + "\n"


def _table_rows(text):
    return [
        [c.strip() for c in line.strip().strip("|").split("|")]
        for line in text.splitlines()
        if line.startswith("| `") and not line.startswith("| `detail_code`")
    ]


def _schema_codes():
    return set(SCHEMA["$defs"]["item"]["properties"]["detail_code"]["enum"])


def _doc_codes():
    return {row[0].strip("`"): row for row in _table_rows(_section("Detail codes"))}


def test_the_detail_code_table_lists_exactly_the_schema_enum():
    rows = _doc_codes()
    assert set(rows) == _schema_codes()
    assert len(_table_rows(_section("Detail codes"))) == len(_schema_codes())   # no duplicates
    for code, row in rows.items():
        assert len(row) == 4 and all(row), code                   # basis, meaning and what to do


def _codes_in(text):
    return {c for c in _schema_codes() if re.search(r"(?<![a-z_])" + c + r"(?![a-z_])", text)}


def test_strict_mode_codes_agree_everywhere():
    unverified = {code for code, row in _doc_codes().items() if "`unverified`" in row[1]}
    ungoverned = {"tool_ungoverned", "agent_ungoverned"}
    ts_help = TS_CI.split("export const STRICT_HELP", 1)[1].split("exit codes", 1)[0]
    for text in (_section("Strict mode"), ci.STRICT_HELP.split("exit codes:")[0], ts_help):
        listed, caution = text.split("does not fail on", 1)
        assert _codes_in(listed) == unverified
        # Every lane says plainly that --strict lets ungoverned tools through.
        assert _codes_in(caution) == ungoverned and "--min-coverage 100" in caution


def test_the_flag_table_matches_the_python_help(capsys):
    documented = {row[0].strip("`").split()[0] for row in _table_rows(_section("Command-line flags"))}
    with pytest.raises(SystemExit):
        cli.main(["test", "--help"])
    out = capsys.readouterr().out
    shown = set(re.findall(r"^  (--[a-z-]+)", out, re.M))
    assert documented == shown == {"--ci", "--out", "--min-coverage", "--strict", "--config"}
    # Every --min-coverage condition is in the flag table and the help.
    [row] = [r for r in _table_rows(_section("Command-line flags")) if r[0].startswith("`--min-coverage")]
    flat = " ".join(out.split())
    for words in ("no tool is found", "a file is too large to read", "excluded_dir"):
        assert words in row[1] and words in flat, words
    usage = re.search(r"```text\n(watchlight test --ci[^\n]*)\n```", DOCS).group(1)
    for flag in ("--out DIR", "--min-coverage N", "--strict | --no-strict", "--config PATH"):
        assert flag in usage and flag.split(" |")[0] in " ".join(out.split())


def test_both_help_texts_give_the_exit_codes_and_the_guide():
    exit_rows = {row[0] for row in (
        [c.strip() for c in line.strip("|").split("|")]
        for line in _section("Exit codes").splitlines() if re.match(r"\| [0-9] \|", line)
    )}
    assert exit_rows == {"0", "1", "2"}
    ts_help = TS_CI.split("export const STRICT_HELP", 1)[1].split("`;", 1)[0]
    for text in (ci.STRICT_HELP, ts_help):
        assert "guide: docs/ci.md" in text
        for code in exit_rows:
            assert re.search(r"^  " + code + "  ", text, re.M), code


def test_the_guide_is_linked_from_the_indexes():
    assert "](ci.md)" in (ROOT / "docs" / "README.md").read_text(encoding="utf-8")
    assert "](ci-scan-rules.md)" in (ROOT / "docs" / "README.md").read_text(encoding="utf-8")
    assert "](ci-scan-rules.md)" in DOCS
    assert "docs/ci.md" in (ROOT / "ts" / "README.md").read_text(encoding="utf-8")
    assert "](ci.md)" in (ROOT / "docs" / "typescript.md").read_text(encoding="utf-8")
    assert "](docs/ci.md)" in (ROOT / "README.md").read_text(encoding="utf-8")
    assert "](ci.md" in (ROOT / "docs" / "glossary.md").read_text(encoding="utf-8")


def _slug(heading):
    s = heading.strip().lower()
    s = re.sub(r"[^\w\- ]", "", s)
    return s.replace(" ", "-")


@pytest.mark.parametrize("name", ["ci.md", "ci-scan-rules.md"])
def test_every_link_in_the_pages_resolves(name):
    pages = {"ci.md": DOCS, "ci-scan-rules.md": RULES}
    doc = pages[name]
    for page, anchor in re.findall(r"\]\(((?!https?:)[^)#]*)#([^)]+)\)", doc):
        target = pages[page or name]
        assert anchor in {_slug(t) for _, t, _ in _headings(target)}, (page, anchor)
    for path in re.findall(r"\]\((?!https?:|#)([^)#]+)", doc):
        assert (ROOT / "docs" / path).resolve().exists(), path


def _blocks(text, lang):
    return re.findall(r"```" + lang + r"\n(.*?)```", text, re.S)


@pytest.mark.parametrize("title", ["Watchlight decorators", "LangChain", "LangGraph"])
def test_each_governed_example_scans_as_governed(tmp_path, title):
    [code] = _blocks(_section(title, RULES), "python")
    compile(code, title, "exec")
    (tmp_path / "example.py").write_text(code)
    r = scan(tmp_path)
    assert r.tools and all(t.governed is True for t in r.tools)
    assert all(s.governed is True for s in r.sites)


def test_the_mcp_example_scans_as_governed(tmp_path):
    section = _section("MCP", RULES)
    [code] = _blocks(section, "python")
    policy, config = _blocks(section, "json")
    assert json.loads(policy)["policies"]
    (tmp_path / "pep.py").write_text(code)
    (tmp_path / ".mcp.json").write_text(config)
    r = scan(tmp_path)
    assert sorted((s.rule, s.governed) for s in r.sites) == [("mcp.config", True), ("mcp.pep_serve", True)]


def test_the_quickstart_runs_as_shown(tmp_path, monkeypatch, capsys):
    qs = _section("Quickstart (five minutes)")
    [toml] = _blocks(qs, "toml")
    policy, suite = _blocks(qs, "json")
    [code] = _blocks(qs, "python")
    (tmp_path / "policies").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "watchlight.toml").write_text(toml)
    (tmp_path / "policies" / "policy.json").write_text(policy)
    (tmp_path / "policies" / "suite.json").write_text(suite)
    (tmp_path / "src" / "billing.py").write_text(code)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["test", "--ci", "--min-coverage", "100"]) == 0
    out = capsys.readouterr().out
    shown = _blocks(qs, "console")[0]
    for line in shown.splitlines():
        if line.startswith("  ") and not line.lstrip().startswith(("evidence:", "junit:")):
            assert line in out.splitlines(), line
    (tmp_path / "policies" / "suite.json").write_text(suite.replace('"amount": 900', '"amount": 300'))
    assert cli.main(["test", "--ci", "--min-coverage", "100"]) == 1
    shutil.rmtree(tmp_path / ".watchlight")


def _shown_lines(console):
    return [ln for ln in console.splitlines()
            if ln.startswith("  ") and not ln.lstrip().startswith(("evidence:", "junit:"))]


def test_the_failure_walkthrough_runs_as_shown(tmp_path, monkeypatch, capsys):
    qs = _section("Quickstart (five minutes)")
    [toml] = _blocks(qs, "toml")
    policy, suite = _blocks(qs, "json")
    [code] = _blocks(qs, "python")
    (tmp_path / "policies").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "watchlight.toml").write_text(toml)
    (tmp_path / "policies" / "policy.json").write_text(policy)
    (tmp_path / "src" / "billing.py").write_text(code)
    monkeypatch.chdir(tmp_path)
    run = ["test", "--ci", "--min-coverage", "100"]

    deny = _section("A deny case is allowed")
    (tmp_path / "policies" / "suite.json").write_text(suite.replace('"amount": 900', '"amount": 300'))
    capsys.readouterr()
    assert cli.main(run) == 1
    out = capsys.readouterr().out.splitlines()
    [console] = _blocks(deny, "console")
    for line in _shown_lines(console):
        assert line in out, line
    assert "FAIL: 2 failed item(s)" in out

    cov = _section("Coverage is below the minimum")
    ungoverned, governed = _blocks(cov, "python")
    shown, query = _blocks(cov, "console")
    (tmp_path / "policies" / "suite.json").write_text(suite)
    (tmp_path / "src" / "support.py").write_text(ungoverned)
    capsys.readouterr()
    assert cli.main(run) == 1
    out = capsys.readouterr().out.splitlines()
    for line in _shown_lines(shown):
        assert line in out, line
    assert "FAIL: coverage 50.0% is below 100%" in out
    doc = json.loads((tmp_path / ".watchlight/ci/watchlight-evidence.json").read_text())
    assert [(i["subject"], i["source"]) for i in doc["items"] if i["detail_code"] == "tool_ungoverned"] \
        == [tuple(query.strip().splitlines()[-1].split())]

    (tmp_path / "src" / "support.py").write_text(governed)
    [case] = _blocks(cov, "json")
    data = json.loads(suite)
    data["tests"].append(json.loads(case))
    (tmp_path / "policies" / "suite.json").write_text(json.dumps(data))
    capsys.readouterr()
    assert cli.main(run) == 0
    assert "  coverage: 2 of 2 tool(s) governed (100.0%), minimum 100%" in capsys.readouterr().out
