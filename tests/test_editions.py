"""The Developer Edition and Enterprise capability table (docs/editions.yaml).

scripts/gen_editions.py renders the table into README.md and docs/editions.md
and copies it into both packages. These tests prove that its --check fails on
each rule it enforces (one negative case per rule, each against a table that
is otherwise valid), that the committed copies are current, and that the copy
the Python package ships is the YAML.
"""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "editions"

_spec = importlib.util.spec_from_file_location("gen_editions", ROOT / "scripts" / "gen_editions.py")
gen = importlib.util.module_from_spec(_spec)
sys.modules["gen_editions"] = gen
_spec.loader.exec_module(gen)

SCHEMA = json.loads((ROOT / gen.SCHEMA).read_text(encoding="utf-8"))


def _load(path: Path):
    return gen.parse_source(path.read_text(encoding="utf-8"))


def _errors(data) -> list:
    return gen.validate(data, SCHEMA, ROOT)


@pytest.fixture
def minimal():
    return _load(FIXTURES / "minimal.yaml")


# ── the committed state ──────────────────────────────────────────────────────


def test_committed_copies_are_current():
    out = io.StringIO()
    assert gen.run(ROOT, check=True, out=out) == 0, out.getvalue()


def test_the_source_is_valid():
    assert _errors(_load(ROOT / gen.SOURCE)) == []


def test_packaged_json_equals_the_yaml():
    source = _load(ROOT / gen.SOURCE)
    assert json.loads((ROOT / gen.PY_JSON).read_text(encoding="utf-8")) == source
    assert json.loads((ROOT / gen.TS_JSON).read_text(encoding="utf-8")) == source


def test_installed_package_ships_the_table():
    # Read through the imported package, not a path into the source tree. The
    # wheel's contents are covered by pyproject.toml's package-data entry.
    import watchlight

    shipped = json.loads((Path(watchlight.__file__).parent / "_editions.json").read_text(encoding="utf-8"))
    assert shipped == _load(ROOT / gen.SOURCE)


def test_minimal_fixture_is_valid(minimal):
    # The positive control for every negative case below.
    assert _errors(minimal) == []


# ── a stale copy fails --check ───────────────────────────────────────────────


def _tree(tmp_path: Path) -> Path:
    """A copy of every file the generator reads and writes. Basis pointers still
    resolve against the real repository."""
    for rel in [gen.SOURCE, gen.SCHEMA, gen.PY_JSON, gen.TS_JSON, *gen.REGIONS]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, tmp_path / rel)
    return tmp_path


def _check(root: Path) -> "tuple[int, str]":
    out = io.StringIO()
    code = gen.run(root, check=True, basis_root=ROOT, out=out)
    return code, out.getvalue()


def test_copied_tree_passes(tmp_path):
    assert _check(_tree(tmp_path)) == (0, f"gen_editions: {len(_load(ROOT / gen.SOURCE)['capabilities'])} capabilities, current\n")


def test_yaml_cell_changed_without_regenerating_fails(tmp_path):
    root = _tree(tmp_path)
    src = root / gen.SOURCE
    text = src.read_text(encoding="utf-8")
    assert text.count("status: in_process") == 1
    src.write_text(text.replace("status: in_process", "status: included"), encoding="utf-8")
    code, out = _check(root)
    assert code == 1
    for rel in (gen.PY_JSON, gen.TS_JSON, "README.md", "docs/editions.md"):
        assert f"  - {rel}\n" in out


def test_yaml_description_changed_without_regenerating_fails(tmp_path):
    root = _tree(tmp_path)
    src = root / gen.SOURCE
    text = src.read_text(encoding="utf-8")
    old = "Commercial support with agreed response times."
    assert text.count(old) == 1
    src.write_text(text.replace(old, "Commercial support with agreed response hours."), encoding="utf-8")
    code, out = _check(root)
    assert code == 1
    assert "  - docs/editions.md\n" in out
    assert "  - README.md\n" not in out  # the compact table has no descriptions


@pytest.mark.parametrize("rel", [gen.PY_JSON, gen.TS_JSON, "README.md", "docs/editions.md"])
def test_hand_edited_copy_fails(tmp_path, rel):
    root = _tree(tmp_path)
    path = root / rel
    text = path.read_text(encoding="utf-8")
    edited = text.replace("| Not included |", "| Included |", 1) if rel.endswith(".md") else text.replace('"not_included"', '"included"', 1)
    assert edited != text
    path.write_text(edited, encoding="utf-8")
    code, out = _check(root)
    assert code == 1
    assert f"  - {rel}\n" in out


def test_write_mode_repairs_a_stale_tree(tmp_path):
    root = _tree(tmp_path)
    (root / gen.PY_JSON).write_text("{}\n", encoding="utf-8")
    assert gen.run(root, check=False, basis_root=ROOT, out=io.StringIO()) == 0
    assert _check(root)[0] == 0


@pytest.mark.parametrize("text", ["no markers here\n", f"{gen.START}\n{gen.START}\n{gen.END}\n", f"{gen.END}\n{gen.START}\n"])
def test_missing_or_misplaced_markers_fail(tmp_path, text):
    root = _tree(tmp_path)
    (root / "README.md").write_text(text, encoding="utf-8")
    code, out = _check(root)
    assert code == 1
    assert "README.md" in out and "marker" in out


# ── one negative case per rule ───────────────────────────────────────────────


def _cap(data, i=0):
    return data["capabilities"][i]


def _set(path, value):
    def mutate(d):
        *head, last = path
        target = d
        for key in head:
            target = target[key]
        target[last] = value
    return mutate


def _delete(path):
    def mutate(d):
        *head, last = path
        target = d
        for key in head:
            target = target[key]
        del target[last]
    return mutate


def _duplicate_first_capability(d):
    d["capabilities"].append(copy.deepcopy(d["capabilities"][0]))
    d["capabilities"][-1]["report_row"] = None


C0 = ("capabilities", 0)

NEGATIVE = {
    # schema: shape
    "unknown top-level key": (_set(("extra",), 1), "unexpected key 'extra'"),
    "wrong schema id": (_set(("schema",), "watchlight.editions/v2"), "$.schema: must be"),
    "edition name changed": (_set(("editions", "de"), "Community"), "$.editions.de: must be"),
    "no capabilities": (_set(("capabilities",), []), "needs at least 1"),
    "unknown capability key": (_set((*C0, "tier"), "pro"), "unexpected key 'tier'"),
    "missing description": (_delete((*C0, "description")), "missing required 'description'"),
    "id not snake_case": (_set((*C0, "id"), "Local-Authz"), ".id: does not match"),
    # schema: no roadmap values
    "status planned": (_set((*C0, "enterprise", "status"), "planned"), "is not one of"),
    "status coming": (_set((*C0, "de", "status"), "coming"), "is not one of"),
    "status as a YAML boolean": (_set((*C0, "de", "status"), True), "is not one of"),
    # schema: lengths and form
    "capability over 48 characters": (_set((*C0, "capability"), "A" + "b" * 48), "longer than 48"),
    "capability not sentence case": (_set((*C0, "capability"), "local authorization"), ".capability: does not match"),
    "capability ends with a period": (_set((*C0, "capability"), "Local authorization."), ".capability: does not match"),
    "description over 140 characters": (_set((*C0, "description"), "A" + "b" * 139 + "."), "longer than 140"),
    "description on two lines": (_set((*C0, "description"), "One line.\nTwo lines."), ".description: does not match"),
    "description with a trailing newline": (_set((*C0, "description"), "One line.\n"), ".description: does not match"),
    "description with an exclamation mark": (_set((*C0, "description"), "Fast! And local."), ".description: does not match"),
    "description without a final period": (_set((*C0, "description"), "Decided locally"), ".description: does not match"),
    "note over 80 characters": (_set((*C0, "de", "note"), "n" * 81), "longer than 80"),
    "unknown report row": (_set((*C0, "report_row"), "uptime"), "is not one of"),
    # schema: basis
    "de basis missing": (_delete((*C0, "de", "basis")), "missing required 'basis'"),
    "de basis empty": (_set((*C0, "de", "basis"), []), "needs at least 1"),
    "enterprise basis empty": (_set((*C0, "enterprise", "basis"), []), "needs at least 1"),
    "enterprise basis missing": (_delete((*C0, "enterprise", "basis")), "missing required 'basis'"),
    "basis on a row the edition does not include": (_set(("capabilities", 1, "de", "basis"), ["src/watchlight/__init__.py::authorize"]), "allows at most 0"),
    "de basis not path::symbol": (_set((*C0, "de", "basis"), ["src/watchlight/__init__.py"]), "de.basis[0]: does not match"),
    "de basis repeated": (_set((*C0, "de", "basis"), ["src/watchlight/__init__.py::authorize"] * 2), "repeats an earlier item"),
    "enterprise basis is a path": (_set((*C0, "enterprise", "basis"), ["services/policy/main.rs"]), "enterprise.basis[0]: does not match"),
    # rules beyond the schema
    "duplicate id": (_duplicate_first_capability, "id repeats capabilities[0]"),
    "report row used twice": (_set(("capabilities", 0, "report_row"), "runtime_containment"), "report_row 'runtime_containment' is already used"),
    "de basis path does not exist": (_set((*C0, "de", "basis"), ["src/watchlight/missing.py::authorize"]), "is not a file in this repository"),
    "de basis symbol does not exist": (_set((*C0, "de", "basis"), ["src/watchlight/__init__.py::authorise"]), "symbol 'authorise' is not defined"),
    "de basis symbol only mentioned in a docstring": (_set((*C0, "de", "basis"), ["src/watchlight/__init__.py::Deterministic"]), "is not defined"),
    "de basis symbol only imported": (_set((*C0, "de", "basis"), ["examples/governed_mcp_server.py::watchlight_mcp"]), "symbol 'watchlight_mcp' is not defined"),
    "de basis path leaves the repository": (_set((*C0, "de", "basis"), ["../README.md::Watchlight"]), "without '..'"),
    "de basis is a directory": (_set((*C0, "de", "basis"), ["src/watchlight::authorize"]), "is not a file"),
}
for _row in gen.PLATFORM_ROWS:
    NEGATIVE[f"platform row {_row} unmapped"] = (
        lambda d, row=_row: [c.update(report_row=None) for c in d["capabilities"] if c["report_row"] == row],
        f"report_row {_row!r} is not mapped",
    )
for _word in gen.BANNED_WORDS:
    NEGATIVE[f"banned word {_word} in description"] = (
        _set((*C0, "description"), f"Decided locally, the {_word.capitalize()} way."),
        f"description uses the banned word {_word!r}",
    )
NEGATIVE["banned word in capability"] = (_set((*C0, "capability"), "Only local authorization"), "capability uses the banned word 'only'")
NEGATIVE["banned word in note"] = (_set((*C0, "de", "note"), "the best place"), "de.note uses the banned word 'best'")


@pytest.mark.parametrize("name", sorted(NEGATIVE))
def test_rule_violation_fails(minimal, name):
    mutate, expected = NEGATIVE[name]
    mutate(minimal)
    errors = _errors(minimal)
    assert any(expected in e for e in errors), errors


def test_a_word_containing_a_banned_word_is_allowed(minimal):
    # The positive control for the banned-word check: it matches whole words.
    _cap(minimal)["description"] = "Bestowed on each call, onlyness aside, unlikely to be guaranteedly slow."
    assert _errors(minimal) == []


def test_description_of_exactly_140_characters_is_allowed(minimal):
    _cap(minimal)["description"] = "A" + "b" * 138 + "."
    assert _errors(minimal) == []


def test_capability_of_exactly_48_characters_is_allowed(minimal):
    _cap(minimal)["capability"] = "A" + "b" * 47
    assert _errors(minimal) == []


def test_duplicate_yaml_key_fails():
    with pytest.raises(ValueError, match="duplicate key 'status'"):
        _load(FIXTURES / "duplicate_key.yaml")


def test_multiline_description_fixture_fails():
    errors = _errors(_load(FIXTURES / "multiline_description.yaml"))
    assert any(".description: does not match" in e for e in errors), errors


def test_invalid_source_fails_check(tmp_path):
    root = _tree(tmp_path)
    src = root / gen.SOURCE
    src.write_text(src.read_text(encoding="utf-8").replace("status: in_process", "status: planned"), encoding="utf-8")
    code, out = _check(root)
    assert code == 1
    assert "is not valid" in out and "is not one of" in out


# ── the pointer resolver and the validator itself ────────────────────────────


@pytest.mark.parametrize(
    "pointer",
    [
        "src/watchlight/__init__.py::authorize",       # a method
        "src/watchlight/__init__.py::NeedsApproval",   # a class
        "src/watchlight/__init__.py::__all__",         # a module-level assignment
        "examples/governed_mcp_server.py::main",       # a function
        "pyproject.toml::watchlight-mcp",              # a word outside TOML comments
        "integrations/plugins/python/watchlight-langchain/README.md::otlp_exporter",  # Markdown
    ],
)
def test_pointer_resolves(pointer):
    assert gen.resolve_pointer(pointer, ROOT) is None


def test_every_de_basis_pointer_in_the_source_resolves():
    for cap in _load(ROOT / gen.SOURCE)["capabilities"]:
        for pointer in cap["de"].get("basis", []):
            assert gen.resolve_pointer(pointer, ROOT) is None, pointer


def test_delegation_row_points_at_delegate_and_spawn_subagent():
    caps = {c["id"]: c for c in _load(ROOT / gen.SOURCE)["capabilities"]}
    row = caps["delegation_attenuation"]
    assert row["capability"] == "Delegation attenuation"
    assert row["report_row"] == "delegation_restrictions"
    symbols = {p.split("::")[1] for p in row["de"]["basis"]}
    assert {"delegate", "spawn_subagent"} <= symbols


# A pointer must name a definition, or a word outside comments. Each case is a
# small file written to tmp_path, so the rule does not depend on repository text.
RESOLVER_CASES = {
    # file, contents, symbol, expected reason (None: resolves)
    "python def": ("m.py", "def run():\n    pass\n", "run", None),
    "python async def": ("m.py", "async def run():\n    pass\n", "run", None),
    "python class": ("m.py", "class Run:\n    pass\n", "Run", None),
    "python method": ("m.py", "class A:\n    def run(self):\n        pass\n", "run", None),
    "python module assignment": ("m.py", "RUN: int = 1\n", "RUN", None),
    "python class attribute": ("m.py", "class A:\n    run = 1\n", "run", None),
    "python import only": ("m.py", "import run\nfrom x import run as go\n", "run", "is not defined"),
    "python from-import only": ("m.py", "from pkg import run\n", "run", "is not defined"),
    "python comment only": ("m.py", "# def run(): see the docs\nx = 1\n", "run", "is not defined"),
    "python docstring only": ("m.py", '"""def run(): in a docstring."""\nx = 1\n', "run", "is not defined"),
    "python call only": ("m.py", "x = run()\n", "run", "is not defined"),
    "python local variable only": ("m.py", "def f():\n    run = 1\n    return run\n", "run", "is not defined"),
    "python syntax error": ("m.py", "def (:\n", "run", "does not parse"),
    "toml word": ("p.toml", 'deps = ["run-tool"]\n', "run-tool", None),
    "toml comment only": ("p.toml", "# run-tool is optional\nx = 1\n", "run-tool", "is not defined"),
    "markdown word": ("r.md", "Pass `run_tool` to it.\n", "run_tool", None),
    "markdown comment only": ("r.md", "<!-- run_tool\nlater -->\nText.\n", "run_tool", "is not defined"),
    "typescript word": ("m.ts", "export const runTool = 1;\n", "runTool", None),
    "typescript comment only": ("m.ts", "// runTool\n/* runTool */\nexport const x = 1;\n", "runTool", "is not defined"),
    "unknown file type": ("data.bin", "run\n", "run", "cannot name a .bin file"),
    "partial word": ("p.toml", 'deps = ["run-tool-extra"]\n', "run-tool", "is not defined"),
}


@pytest.mark.parametrize("name", sorted(RESOLVER_CASES))
def test_resolver(tmp_path, name):
    filename, contents, symbol, expected = RESOLVER_CASES[name]
    (tmp_path / filename).write_text(contents, encoding="utf-8")
    why = gen.resolve_pointer(f"{filename}::{symbol}", tmp_path)
    if expected is None:
        assert why is None
    else:
        assert why is not None and expected in why, why


# Every schema below is refused before any value is validated, wherever the bad
# keyword sits: a malformed or unimplemented keyword is exit 2, never skipped.
BAD_SCHEMAS = {
    "type given as a list": ({"type": ["string", "null"]}, "#/type must be"),
    "unknown keyword at the root": ({"oneOf": [{"type": "string"}]}, "does not implement: oneOf"),
    "unknown keyword under an absent property": (
        {"type": "string", "properties": {"absent": {"format": "uri"}}}, "#/properties/absent uses keyword(s) this validator does not implement: format"),
    "unknown keyword in an untaken else": (
        {"if": {"const": "x"}, "then": {}, "else": {"format": "uri"}}, "#/else uses keyword(s) this validator does not implement: format"),
    "unknown keyword in an untaken then": (
        {"if": {"const": "y"}, "then": {"format": "uri"}}, "#/then uses keyword(s)"),
    "unknown keyword under items of an empty list": (
        {"items": {"minContains": 1}}, "#/items uses keyword(s) this validator does not implement: minContains"),
    "unknown keyword under additionalProperties": (
        {"additionalProperties": {"format": "uri"}}, "#/additionalProperties uses keyword(s)"),
    "pattern that does not compile": ({"pattern": "("}, "#/pattern does not compile"),
    "maxLength not an integer": ({"maxLength": "48"}, "#/maxLength must be a non-negative integer"),
    "required not a list": ({"required": "id"}, "#/required must be a list of strings"),
    "subschema not an object": ({"properties": {"id": True}}, "#/properties/id is not an object"),
}


@pytest.mark.parametrize("name", sorted(BAD_SCHEMAS))
def test_bad_schema_is_refused(name):
    schema, expected = BAD_SCHEMAS[name]
    value = [] if "items" in name else "x"
    with pytest.raises(gen.EditionsError) as excinfo:
        gen.validate_schema(schema, value)
    assert expected in str(excinfo.value)


def test_bad_schema_file_exits_2(tmp_path, capsys):
    root = _tree(tmp_path)
    schema = json.loads((root / gen.SCHEMA).read_text(encoding="utf-8"))
    schema["properties"]["capabilities"]["items"]["properties"]["report_row"]["type"] = ["string", "null"]
    (root / gen.SCHEMA).write_text(json.dumps(schema), encoding="utf-8")
    assert gen.main(["--check", "--root", str(root)]) == 2
    assert "#/properties/capabilities/items/properties/report_row/type must be" in capsys.readouterr().err


def test_validator_refuses_a_schema_keyword_it_does_not_implement():
    with pytest.raises(gen.EditionsError, match="does not implement: oneOf"):
        gen.validate_schema({"oneOf": [{"type": "string"}]}, "x")


def test_schema_uses_only_implemented_keywords():
    # Validating the real source walks every branch of the real schema.
    assert gen.validate_schema(SCHEMA, _load(ROOT / gen.SOURCE)) == []


def test_labels():
    assert gen.label({"status": "included"}) == "Included"
    assert gen.label({"status": "not_included"}) == "Not included"
    assert gen.label({"status": "in_process"}) == "In-process"
    assert gen.label({"status": "in_process", "note": "no server"}) == "In-process (no server)"


# ── the rows are true of the code ────────────────────────────────────────────


def test_delegation_attenuation_row_holds(tmp_path):
    # The "Delegation attenuation" row says each of a sub-agent's calls is
    # checked against its scope. Even under a policy that permits everything, a
    # sub-agent scoped to "search" must be denied "book".
    from watchlight import Watchlight

    g = Watchlight(agent="editions-probe", audit_dir=str(tmp_path / ".watchlight"))
    g.allow("permit(principal, action, resource);", "permit-all")
    # The positive control first: a call outside the scope may invalidate it.
    inside = g.delegate(g.scope(tools=["search"]), "child", tools=["search"])
    assert inside.authorize(action="search", resource="flight/1")["decision"] == "Allow"
    assert g.delegate(g.scope(tools=["search"]), "child", tools=["search"]).authorize(
        action="book", resource="flight/1"
    )["decision"] == "Deny"
