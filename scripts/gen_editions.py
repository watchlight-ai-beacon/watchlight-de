#!/usr/bin/env python3
"""Render the Developer Edition and Enterprise capability table from one source.

    python3 scripts/gen_editions.py           write every rendered copy
    python3 scripts/gen_editions.py --check   fail unless every copy is current

The source is ``docs/editions.yaml``; its schema is ``schemas/editions-v1.json``.
This script writes:

* the table between ``<!-- editions:start -->`` and ``<!-- editions:end -->`` in
  ``README.md`` (Capability, Developer Edition, Enterprise) and in
  ``docs/editions.md`` (the same columns plus each description);
* ``src/watchlight/_editions.json``, the Python package's copy of the source;
* ``ts/src/editions.json``, the TypeScript package's copy.

``--check`` writes nothing. It fails (exit 1) when:

* the source does not match the schema, or a YAML mapping repeats a key;
* an id or a ``report_row`` is used twice;
* a description is not one line, is over 140 characters, contains ``!``, or
  contains a banned word (a capability name or note is held to the same words);
* a basis list is empty where the status needs one;
* a Developer Edition basis pointer ``path::symbol`` does not resolve: the path
  is a file in this repository and the symbol is defined or named in it;
* one of the four platform report rows is not mapped to a capability;
* a rendered region or a packaged JSON copy differs from a fresh render.

It exits 2 when it cannot run: PyYAML is missing, a file cannot be read, or the
schema uses a keyword this validator does not implement. The validator is a
small, strict subset of JSON Schema, written here so the check needs nothing
but PyYAML on every Python the package supports; an unknown keyword is refused,
never ignored.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent

SOURCE = "docs/editions.yaml"
SCHEMA = "schemas/editions-v1.json"
PY_JSON = "src/watchlight/_editions.json"
TS_JSON = "ts/src/editions.json"
#: Markdown files that carry a rendered region, and which table each one gets.
REGIONS = {"README.md": "compact", "docs/editions.md": "full"}

START = "<!-- editions:start -->"
END = "<!-- editions:end -->"
GENERATED_NOTE = (
    "<!-- Generated from docs/editions.yaml by scripts/gen_editions.py. "
    "Edit the YAML and re-run the script; do not edit this table by hand. -->"
)

LABELS = {"included": "Included", "in_process": "In-process", "not_included": "Not included"}
BANNED_WORDS = ("best", "only", "unlike", "revolutionary", "guaranteed", "unbreakable")
#: The readiness report rows that describe platform controls. Each must be
#: mapped to a capability, so the report can always say where it lives.
PLATFORM_ROWS = (
    "independent_enforcement",
    "runtime_containment",
    "fleet_wide_revocation",
    "signed_execution_evidence",
)
MAX_DESCRIPTION = 140


class EditionsError(Exception):
    """The check could not run (exit 2)."""


# ── loading ──────────────────────────────────────────────────────────────────


def _yaml():
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError as exc:  # pragma: no cover - exercised by hand
        raise EditionsError(
            "PyYAML is needed to read docs/editions.yaml. Install it:\n\n"
            "    python3 -m pip install pyyaml"
        ) from exc
    return yaml


def _loader():
    yaml = _yaml()

    class StrictLoader(yaml.SafeLoader):
        """A safe loader that refuses a mapping with a repeated key."""

    def construct_mapping(loader, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r}", key_node.start_mark
                )
            seen.add(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)

    StrictLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_mapping
    )
    return StrictLoader


def parse_source(text: str) -> Any:
    """Parse the YAML source. A YAML error is a check failure, so it is returned
    to the caller as ValueError rather than EditionsError."""
    yaml = _yaml()
    try:
        return yaml.load(text, Loader=_loader())  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as exc:
        raise ValueError(f"{SOURCE}: not valid YAML: {exc}") from exc


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise EditionsError(f"cannot read {path}: {exc}") from exc


# ── schema ───────────────────────────────────────────────────────────────────

_ANNOTATIONS = {"$schema", "$id", "$comment", "title", "description"}
_KEYWORDS = _ANNOTATIONS | {
    "type", "properties", "required", "additionalProperties", "enum", "const",
    "pattern", "minLength", "maxLength", "items", "minItems", "maxItems",
    "uniqueItems", "if", "then", "else",
}
_TYPES = {"object", "array", "string", "boolean", "null", "integer", "number"}


def _is_type(kind: str, value: Any) -> bool:
    if kind == "object":
        return isinstance(value, dict)
    if kind == "array":
        return isinstance(value, list)
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "null":
        return value is None
    if isinstance(value, bool):
        return False
    if kind == "integer":
        return isinstance(value, int)
    return isinstance(value, (int, float))


def _same(a: Any, b: Any) -> bool:
    """JSON equality: 1 is not true, and "1" is not 1."""
    if isinstance(a, bool) or isinstance(b, bool) or a is None or b is None:
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    return a == b


def _pattern_matches(pattern: str, value: str) -> bool:
    return re.search(_ecma_pattern(pattern), value) is not None


def _ecma_pattern(pattern: str) -> str:
    """JSON Schema patterns are ECMA-262 regular expressions, where ``$`` matches
    only at the end of the string. Python's ``$`` also matches before a final
    newline, so "Text.\\n" would pass ``\\.$``. Each ``$`` outside a character
    class becomes ``\\Z``, which has the ECMA meaning."""
    out, escaped, in_class = [], False, False
    for ch in pattern:
        if escaped:
            out.append(ch)
            escaped = False
        elif ch == "\\":
            out.append(ch)
            escaped = True
        elif in_class:
            out.append(ch)
            in_class = ch != "]"
        elif ch == "[":
            out.append(ch)
            in_class = True
        else:
            out.append(r"\Z" if ch == "$" else ch)
    return "".join(out)


def check_schema(schema: Any, path: str = "#") -> None:
    """Walk the whole schema once, before any validation, and raise
    EditionsError (exit 2) on anything this validator does not implement or on
    a malformed keyword value: a keyword under a property the document lacks,
    in a branch it never takes, or under ``items`` of an empty list is refused
    as surely as one on the path the document exercises."""
    if not isinstance(schema, dict):
        raise EditionsError(f"schema at {path} is not an object")
    unknown = set(schema) - _KEYWORDS
    if unknown:
        raise EditionsError(
            f"schema at {path} uses keyword(s) this validator does not implement: "
            f"{', '.join(sorted(unknown))}"
        )

    def bad(keyword: str, want: str) -> EditionsError:
        return EditionsError(f"schema at {path}/{keyword} must be {want}, got {schema[keyword]!r}")

    for key in _ANNOTATIONS & set(schema):
        if not isinstance(schema[key], str):
            raise bad(key, "a string")
    if "type" in schema and not (isinstance(schema["type"], str) and schema["type"] in _TYPES):
        raise bad("type", f"one of {sorted(_TYPES)} (a single type name)")
    if "required" in schema and not (
        isinstance(schema["required"], list) and all(isinstance(k, str) for k in schema["required"])
    ):
        raise bad("required", "a list of strings")
    if "enum" in schema and not isinstance(schema["enum"], list):
        raise bad("enum", "a list")
    for key in ("minLength", "maxLength", "minItems", "maxItems"):
        if key in schema and not (
            isinstance(schema[key], int) and not isinstance(schema[key], bool) and schema[key] >= 0
        ):
            raise bad(key, "a non-negative integer")
    if "uniqueItems" in schema and not isinstance(schema["uniqueItems"], bool):
        raise bad("uniqueItems", "a boolean")
    if "pattern" in schema:
        if not isinstance(schema["pattern"], str):
            raise bad("pattern", "a string")
        try:
            re.compile(_ecma_pattern(schema["pattern"]))
        except re.error as exc:
            raise EditionsError(f"schema at {path}/pattern does not compile: {exc}") from exc
    if "properties" in schema:
        if not isinstance(schema["properties"], dict):
            raise bad("properties", "an object")
        for name, sub in schema["properties"].items():
            check_schema(sub, f"{path}/properties/{name}")
    if "additionalProperties" in schema and not isinstance(schema["additionalProperties"], bool):
        check_schema(schema["additionalProperties"], f"{path}/additionalProperties")
    for key in ("items", "if", "then", "else"):
        if key in schema:
            check_schema(schema[key], f"{path}/{key}")


def validate_schema(schema: Dict[str, Any], value: Any, path: str = "$") -> List[str]:
    check_schema(schema)
    errors: List[str] = []
    _validate(schema, value, path, errors)
    return errors


def _validate(schema: Any, value: Any, path: str, errors: List[str]) -> None:
    if not isinstance(schema, dict):
        raise EditionsError(f"schema at {path} is not an object")
    unknown = set(schema) - _KEYWORDS
    if unknown:
        raise EditionsError(
            f"schema at {path} uses keyword(s) this validator does not implement: "
            f"{', '.join(sorted(unknown))}"
        )
    if "type" in schema:
        kind = schema["type"]
        if not isinstance(kind, str) or kind not in _TYPES:
            raise EditionsError(f"schema at {path} names an unknown type {kind!r}")
        if not _is_type(kind, value):
            errors.append(f"{path}: expected {kind}, got {type(value).__name__}")
            return
    if "const" in schema and not _same(value, schema["const"]):
        errors.append(f"{path}: must be {json.dumps(schema['const'])}")
    if "enum" in schema and not any(_same(value, option) for option in schema["enum"]):
        errors.append(f"{path}: {json.dumps(value)} is not one of {json.dumps(schema['enum'])}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: shorter than {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: longer than {schema['maxLength']} characters ({len(value)})")
        if "pattern" in schema and not _pattern_matches(schema["pattern"], value):
            errors.append(f"{path}: does not match {schema['pattern']}")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: needs at least {schema['minItems']} item(s)")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: allows at most {schema['maxItems']} item(s)")
        if schema.get("uniqueItems"):
            for i, item in enumerate(value):
                if any(_same(item, other) for other in value[:i]):
                    errors.append(f"{path}[{i}]: repeats an earlier item")
        if "items" in schema:
            for i, item in enumerate(value):
                _validate(schema["items"], item, f"{path}[{i}]", errors)
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing required {key!r}")
        properties = schema.get("properties", {})
        for key, item in value.items():
            if key in properties:
                _validate(properties[key], item, f"{path}.{key}", errors)
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: unexpected key {key!r}")
            elif isinstance(schema.get("additionalProperties"), dict):
                _validate(schema["additionalProperties"], item, f"{path}.{key}", errors)
    if "if" in schema:
        probe: List[str] = []
        _validate(schema["if"], value, path, probe)
        branch = schema.get("then") if not probe else schema.get("else")
        if branch is not None:
            _validate(branch, value, path, errors)


# ── rules a schema cannot express ────────────────────────────────────────────

_BANNED = re.compile(r"\b(" + "|".join(BANNED_WORDS) + r")\b", re.IGNORECASE)
#: Comment syntax of the non-Python files a basis pointer may name. A symbol
#: must appear outside comments; a file type not listed here is refused.
_COMMENTS = {
    ".md": (r"<!--.*?-->",),
    ".toml": (r"#[^\n]*",),
    ".yaml": (r"#[^\n]*",),
    ".yml": (r"#[^\n]*",),
    ".sh": (r"#[^\n]*",),
    ".ts": (r"/\*.*?\*/", r"//[^\n]*"),
    ".js": (r"/\*.*?\*/", r"//[^\n]*"),
    ".mjs": (r"/\*.*?\*/", r"//[^\n]*"),
}


def _python_defines(source: str, symbol: str) -> bool:
    """True when ``symbol`` is a def or a class anywhere in the module, or an
    assignment target at module or class level. An import, a comment, a
    docstring, a call or a local variable does not count."""
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == symbol:
            return True
    bodies = [tree.body] + [n.body for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
    for body in bodies:
        for stmt in body:
            if isinstance(stmt, ast.Assign):
                targets = stmt.targets
            elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
                targets = [stmt.target]
            else:
                continue
            for target in targets:
                if any(isinstance(n, ast.Name) and n.id == symbol for n in ast.walk(target)):
                    return True
    return False


def resolve_pointer(pointer: str, root: Path) -> Optional[str]:
    """Return why ``path::symbol`` does not resolve under ``root``, or None.

    The path is relative to the repository and must name a file inside it. In a
    Python file the symbol must be defined there: a def, a class or an
    assignment, never only an import or a mention. In another file it must appear
    as a whole word outside comments, and the file type must be one whose
    comment syntax is known.
    """
    if pointer.count("::") != 1:
        return "is not path::symbol"
    rel, symbol = pointer.split("::")
    if not rel or not symbol:
        return "is not path::symbol"
    parts = Path(rel).parts
    if Path(rel).is_absolute() or ".." in parts or "\\" in rel:
        return "path must be relative to the repository, without '..'"
    target = root / rel
    try:
        target.resolve().relative_to(root.resolve())
    except ValueError:
        return "path leaves the repository"
    if not target.is_file():
        return f"{rel} is not a file in this repository"
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"{rel} cannot be read: {exc}"
    if target.suffix == ".py":
        try:
            found = _python_defines(text, symbol)
        except SyntaxError as exc:
            return f"{rel} does not parse: {exc.msg}"
    elif target.suffix in _COMMENTS:
        for comment in _COMMENTS[target.suffix]:
            text = re.sub(comment, " ", text, flags=re.DOTALL)
        found = re.search(r"(?<![\w-])" + re.escape(symbol) + r"(?![\w-])", text) is not None
    else:
        return f"{rel}: a basis pointer cannot name a {target.suffix or 'extensionless'} file"
    if not found:
        return f"symbol {symbol!r} is not defined in {rel}"
    return None


def check_rules(data: Dict[str, Any], basis_root: Path) -> List[str]:
    """The rules beyond the schema. Assumes the schema already passed."""
    errors: List[str] = []
    ids: Dict[str, int] = {}
    rows: Dict[str, str] = {}
    for i, cap in enumerate(data["capabilities"]):
        where = f"capabilities[{i}] ({cap['id']})"
        if cap["id"] in ids:
            errors.append(f"{where}: id repeats capabilities[{ids[cap['id']]}]")
        ids.setdefault(cap["id"], i)

        description = cap["description"]
        if "\n" in description or "\r" in description:
            errors.append(f"{where}: description must be one line")
        if len(description) > MAX_DESCRIPTION:
            errors.append(f"{where}: description is over {MAX_DESCRIPTION} characters ({len(description)})")
        if "!" in description:
            errors.append(f"{where}: description contains '!'")
        for field, text in (
            ("capability", cap["capability"]),
            ("description", description),
            ("de.note", cap["de"].get("note", "")),
        ):
            for word in sorted({m.group(1).lower() for m in _BANNED.finditer(text)}):
                errors.append(f"{where}: {field} uses the banned word {word!r}")

        for side in ("de", "enterprise"):
            cell = cap[side]
            if cell["status"] != "not_included" and not cell.get("basis"):
                errors.append(f"{where}: {side}.basis is empty, and status {cell['status']} needs one")
        for pointer in cap["de"].get("basis", []):
            why = resolve_pointer(pointer, basis_root)
            if why:
                errors.append(f"{where}: de.basis {pointer!r} does not resolve: {why}")

        row = cap["report_row"]
        if row is not None:
            if row in rows:
                errors.append(f"{where}: report_row {row!r} is already used by {rows[row]}")
            else:
                rows[row] = cap["id"]
    for row in PLATFORM_ROWS:
        if row not in rows:
            errors.append(f"report_row {row!r} is not mapped to any capability")
    return errors


def validate(data: Any, schema: Dict[str, Any], basis_root: Path) -> List[str]:
    errors = validate_schema(schema, data)
    if errors:
        # The rules below read fields the schema guarantees; run them only on a
        # document that has the shape.
        return [f"schema: {e}" for e in errors]
    return check_rules(data, basis_root)


# ── rendering ────────────────────────────────────────────────────────────────


def label(cell: Dict[str, Any]) -> str:
    text = LABELS[cell["status"]]
    if cell["status"] == "in_process" and cell.get("note"):
        text += f" ({cell['note']})"
    return text


def _cell(text: str) -> str:
    return text.replace("|", "\\|")


def render_table(data: Dict[str, Any], variant: str) -> str:
    names = data["editions"]
    if variant == "compact":
        lines = [
            f"| Capability | {names['de']} | {names['enterprise']} |",
            "|---|---|---|",
        ]
        for cap in data["capabilities"]:
            lines.append(
                f"| {_cell(cap['capability'])} | {_cell(label(cap['de']))} "
                f"| {_cell(label(cap['enterprise']))} |"
            )
    elif variant == "full":
        lines = [
            f"| Capability | What it is | {names['de']} | {names['enterprise']} |",
            "|---|---|---|---|",
        ]
        for cap in data["capabilities"]:
            lines.append(
                f"| {_cell(cap['capability'])} | {_cell(cap['description'])} "
                f"| {_cell(label(cap['de']))} | {_cell(label(cap['enterprise']))} |"
            )
    else:
        raise EditionsError(f"unknown table variant {variant!r}")
    return "\n".join(lines)


def render_region(data: Dict[str, Any], variant: str) -> str:
    return f"{START}\n{GENERATED_NOTE}\n\n{render_table(data, variant)}\n\n{END}"


def replace_region(text: str, region: str, name: str) -> str:
    """Return ``text`` with its editions region replaced. Exactly one start and
    one end marker, in that order, or ValueError."""
    if text.count(START) != 1 or text.count(END) != 1:
        raise ValueError(f"{name}: needs exactly one {START} and one {END} marker")
    head, rest = text.split(START, 1)
    if END not in rest:
        raise ValueError(f"{name}: the {END} marker comes before the {START} marker")
    _, tail = rest.split(END, 1)
    return head + region + tail


def render_json(data: Dict[str, Any]) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def render_all(data: Dict[str, Any], root: Path) -> Dict[str, str]:
    """Every output file, rendered fresh: relative path -> full text."""
    out = {PY_JSON: render_json(data), TS_JSON: render_json(data)}
    for name, variant in REGIONS.items():
        current = _read(root / name)
        out[name] = replace_region(current, render_region(data, variant), name)
    return out


# ── driver ───────────────────────────────────────────────────────────────────


def run(root: Path, check: bool, basis_root: Optional[Path] = None, out=sys.stdout) -> int:
    basis_root = basis_root or root
    schema_text = _read(root / SCHEMA)
    try:
        schema = json.loads(schema_text)
    except json.JSONDecodeError as exc:
        raise EditionsError(f"{SCHEMA} is not valid JSON: {exc}") from exc
    try:
        data = parse_source(_read(root / SOURCE))
        errors = validate(data, schema, basis_root)
    except ValueError as exc:
        errors = [str(exc)]
    if errors:
        print(f"gen_editions: {SOURCE} is not valid:", file=out)
        for e in errors:
            print(f"  - {e}", file=out)
        return 1
    try:
        rendered = render_all(data, root)
    except ValueError as exc:
        print(f"gen_editions: cannot render the table: {exc}", file=out)
        return 1

    stale = []
    for rel, text in rendered.items():
        path = root / rel
        current = path.read_text(encoding="utf-8") if path.is_file() else None
        if current == text:
            continue
        stale.append(rel)
        if not check:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    if check and stale:
        print(f"gen_editions: these copies differ from {SOURCE}:", file=out)
        for rel in stale:
            print(f"  - {rel}", file=out)
        print("Run: python3 scripts/gen_editions.py", file=out)
        return 1
    verb = "current" if check else ("wrote " + ", ".join(stale) if stale else "already current")
    print(f"gen_editions: {len(data['capabilities'])} capabilities, {verb}", file=out)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="write nothing; fail if any copy is stale or the source is invalid")
    parser.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        return run(args.root, args.check)
    except EditionsError as exc:
        print(f"gen_editions: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
