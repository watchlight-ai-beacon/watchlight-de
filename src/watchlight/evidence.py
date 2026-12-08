"""The ``watchlight.evidence/v1`` model shared by ``watchlight test --ci`` and
the reports built from its output.

One schema, ``schemas/evidence-v1.json`` (a copy ships inside this package),
describes the file. The producer validates its own output against it before it
writes anything, so a file that fails the schema is never written.

Developer Edition evidence is hashed, not signed: ``digest`` is the SHA-256 of
the canonical JSON of the file without ``digest``. The digest detects accidental
changes; anyone who edits the file can recompute it, so it is not tamper-evident.

Nothing in an item is a value from a fixture, a policy, user code or the
environment. ``subject`` and ``detail_args`` carry names only (tool, policy and
fixture names, counts, detector rule ids), and ``source`` is a file path and a
line, or a fixture id such as ``suite.json#3``.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
from typing import Any, Dict, List, Optional

SCHEMA_ID = "watchlight.evidence/v1"

#: Every ``tested`` item carries this text, word for word.
CAVEAT = (
    "decided by the Watchlight engine with this project's policies; "
    "wiring found by static scan"
)

#: The closed set of detail codes, one template per code. A template is filled
#: with identifiers only: names, counts and detector rule ids.
DETAIL_TEMPLATES: Dict[str, str] = {
    "case_passed": "fixture {fixture} returned {verdict}, as expected",
    "case_failed": "fixture {fixture} expected {expected} and returned {actual}",
    "obligations_mismatch": "fixture {fixture} returned {verdict} with obligations other than the ones expected",
    "deny_case_passed": "tool {tool} was denied in {count} deny case(s)",
    "suite_policy_not_project": "tool {tool} was denied in {count} deny case(s) by suite policies the scan could not tie to a policy file the project loads",
    "deny_case_failed": "tool {tool} was not denied in {failed} of {count} deny case(s)",
    "no_deny_case": "tool {tool} has no deny case in any suite",
    "approval_required": "fixture {fixture}: {tool} needs approval, as expected",
    "approval_not_required": "fixture {fixture}: {tool} expected NeedsApproval and returned {actual}",
    "tool_governed": "tool {tool} is governed ({rule})",
    "tool_ungoverned": "tool {tool} has no Watchlight governance wiring ({rule})",
    "tool_dynamic": "tool {tool}: the static scan cannot resolve its name or wiring ({rule})",
    "no_detector": "{framework} is imported, and this release has no detector for it",
    "parse_error": "the static scan could not parse this file",
    "no_tools": "the static scan found no tools in the scan paths",
    "no_detector_ambiguous": "{framework} is imported, a project module has the same name, and this release has no detector for {framework}",
    "file_too_large": "the static scan skipped this file: it is larger than {limit} bytes",
    "excluded_dir": "the static scan skipped this path, which holds Python files ({rule})",
    "exclude_unmatched": "this exclude entry matches nothing in this checkout ({rule})",
    "agent_governed": "agent built with Watchlight governance ({rule})",
    "agent_ungoverned": "agent built without the Watchlight middleware or handler ({rule})",
    "agent_unresolved": "agent built with middleware or callbacks the scan cannot resolve to Watchlight governance ({rule})",
    "pep_configured": "Watchlight MCP PEP started for {server} ({rule})",
    "mcp_server_governed": "MCP server {server} is started through Watchlight",
    "mcp_server_unlinked": "MCP server {server}: the scan cannot tell whether calls reach it through the Watchlight MCP PEP",
}

_SCHEMA_FILE = pathlib.Path(__file__).with_name("schemas") / "evidence-v1.json"

NAME_RE = re.compile(r"(?!.*://.*@)(?!.*@.*://)[A-Za-z0-9_.:/#@ ()\-]{1,128}\Z")


def is_name(value: Any) -> bool:
    """True for a plain name the evidence may carry: the name characters only,
    no trailing newline, and nothing shaped like a URL with credentials."""
    return isinstance(value, str) and NAME_RE.match(value) is not None


#: Characters a path in the evidence never holds: controls, lone surrogates and
#: the two non-characters XML cannot carry.
_BAD_PATH_CHAR = re.compile("[\x00-\x1f\x7f\ud800-\udfff\ufffe\uffff]")


def is_safe_path(value: str) -> bool:
    return 0 < len(value) <= 512 and not _BAD_PATH_CHAR.search(value)


def safe_path(value: str) -> str:
    """``value`` with every character a path in the evidence cannot hold
    replaced by ``?``."""
    return _BAD_PATH_CHAR.sub("?", value)[:512] or "?"


class SchemaError(ValueError):
    """The document does not match ``watchlight.evidence/v1``."""


def load_schema() -> dict:
    """The packaged copy of ``schemas/evidence-v1.json``."""
    return json.loads(_SCHEMA_FILE.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# Canonical JSON, digest and ids
# --------------------------------------------------------------------------- #

def canonical_json(obj: Any) -> str:
    """Keys sorted, no whitespace, UTF-8 text. The TypeScript lane produces the
    same bytes for the same document (the evidence holds no floats)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_digest(doc: dict) -> str:
    """SHA-256 of the canonical JSON of ``doc`` without its ``digest`` key."""
    body = {k: v for k, v in doc.items() if k != "digest"}
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def verify_digest(doc_or_text: Any) -> bool:
    """True when the document's ``digest`` matches its content. Accepts the
    parsed document, or the file's text or bytes; anything unreadable is False."""
    try:
        if isinstance(doc_or_text, (bytes, bytearray)):
            doc_or_text = doc_or_text.decode("utf-8")
        doc = json.loads(doc_or_text) if isinstance(doc_or_text, str) else doc_or_text
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(doc, dict) or not isinstance(doc.get("digest"), str):
        return False
    if _has_float(doc):
        # The evidence holds no fractional numbers, and their canonical text
        # differs between the two lanes.
        return False
    return compute_digest(doc) == doc["digest"]


def item_id(category: str, subject: str, source: str) -> str:
    """Deterministic id: a hash of category, subject and source."""
    raw = "\x00".join((category, subject, source)).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def safe_name(value: Any, fallback: str) -> str:
    """``value`` when it is a plain name the evidence may carry, else ``fallback``."""
    if is_name(value):
        return value
    return fallback


def render_detail(item: dict) -> str:
    """The item's detail text, from its code's template and its arguments."""
    template = DETAIL_TEMPLATES[item["detail_code"]]
    args = {k: str(v) for k, v in (item.get("detail_args") or {}).items()}

    class _Missing(dict):
        def __missing__(self, key: str) -> str:
            return "?"

    return template.format_map(_Missing(args))


def make_item(
    *,
    category: str,
    subject: str,
    basis: str,
    status: str,
    detail_code: str,
    source: str,
    rule: str,
    detail_args: Optional[Dict[str, Any]] = None,
    test_ids: Optional[List[str]] = None,
    policy_ids: Optional[List[str]] = None,
) -> dict:
    """Build one item. Basis is set here once and never promoted later."""
    item = {
        "id": item_id(category, subject, source),
        "category": category,
        "subject": subject,
        "status": status,
        "basis": basis,
        "detail_code": detail_code,
        "detail_args": dict(detail_args or {}),
        "source": source,
        "basis_refs": {
            "test_ids": list(test_ids or []),
            "policy_ids": sorted(set(policy_ids or [])),
            "rule": rule,
        },
    }
    if basis == "tested":
        item["caveat"] = CAVEAT
    return item


# --------------------------------------------------------------------------- #
# A validator for the JSON Schema keywords evidence-v1.json uses
# --------------------------------------------------------------------------- #
#
# The core package takes no JSON Schema dependency, so this interprets the
# schema file itself. It knows a closed list of keywords and refuses any other:
# a keyword it skipped would be a rule the schema states and nobody checks.

_ANNOTATIONS = {"$schema", "$id", "title", "description", "$defs"}
_KEYWORDS = _ANNOTATIONS | {
    "type", "properties", "required", "additionalProperties", "const", "enum",
    "pattern", "$ref", "items", "maxItems", "maxProperties", "propertyNames",
    "anyOf", "allOf", "not", "if", "then", "else", "minimum",
}


def _type_ok(value: Any, name: str) -> bool:
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "null":
        return value is None
    raise SchemaError(f"schema: unsupported type '{name}'")


def _errors(value: Any, schema: Any, root: dict, where: str) -> List[str]:
    if schema is True:
        return []
    if schema is False:
        return [f"{where}: not allowed"]
    unknown = set(schema) - _KEYWORDS
    if unknown:
        raise SchemaError(f"schema: unsupported keyword '{sorted(unknown)[0]}'")
    errs: List[str] = []
    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/$defs/"):
            raise SchemaError(f"schema: unsupported $ref '{ref}'")
        errs += _errors(value, root["$defs"][ref[len("#/$defs/"):]], root, where)
    if "type" in schema and not _type_ok(value, schema["type"]):
        return errs + [f"{where}: expected {schema['type']}"]
    if "const" in schema and not _same(value, schema["const"]):
        errs.append(f"{where}: must be {json.dumps(schema['const'])}")
    if "enum" in schema and not any(_same(value, e) for e in schema["enum"]):
        errs.append(f"{where}: not one of the allowed values")
    if "pattern" in schema and isinstance(value, str):
        if not re.search(_anchored(schema["pattern"]), value):
            errs.append(f"{where}: does not match the required pattern")
    if "minimum" in schema and _type_ok(value, "number") and value < schema["minimum"]:
        errs.append(f"{where}: below {schema['minimum']}")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                errs.append(f"{where}: missing '{key}'")
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            errs.append(f"{where}: too many properties")
        for key, sub in value.items():
            path = f"{where}.{key}"
            if "propertyNames" in schema:
                errs += _errors(key, schema["propertyNames"], root, f"{path} (name)")
            if key in props:
                errs += _errors(sub, props[key], root, path)
            elif "additionalProperties" in schema:
                errs += _errors(sub, schema["additionalProperties"], root, path)
    if isinstance(value, list):
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errs.append(f"{where}: too many items")
        if "items" in schema:
            for i, sub in enumerate(value):
                errs += _errors(sub, schema["items"], root, f"{where}[{i}]")
    if "allOf" in schema:
        for sub in schema["allOf"]:
            errs += _errors(value, sub, root, where)
    if "anyOf" in schema:
        if not any(not _errors(value, sub, root, where) for sub in schema["anyOf"]):
            errs.append(f"{where}: matches none of the allowed forms")
    if "not" in schema and not _errors(value, schema["not"], root, where):
        errs.append(f"{where}: matches a form that is not allowed")
    if "if" in schema:
        branch = "then" if not _errors(value, schema["if"], root, where) else "else"
        if branch in schema:
            errs += _errors(value, schema[branch], root, where)
    return errs


def _anchored(pattern: str) -> str:
    """Python's ``$`` also matches before a final newline; JSON Schema's (the
    ECMA-262 one) does not. End-anchor with ``\\Z`` so both lanes agree."""
    if pattern.endswith("$") and not pattern.endswith("\\$"):
        return pattern[:-1] + "\\Z"
    return pattern


def _has_float(value: Any) -> bool:
    if isinstance(value, float):
        return True
    if isinstance(value, dict):
        return any(_has_float(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_float(v) for v in value)
    return False


def _same(a: Any, b: Any) -> bool:
    return type(a) is type(b) and a == b


def schema_errors(doc: Any, schema: Optional[dict] = None) -> List[str]:
    """Every way ``doc`` fails ``watchlight.evidence/v1`` (empty when valid).
    Also checks what JSON Schema cannot state: the digest and unique item ids."""
    schema = schema or load_schema()
    errs = _errors(doc, schema, schema, "$")
    if not errs:
        if doc["digest"] != compute_digest(doc):
            errs.append("$.digest: does not match the document")
        ids = [it["id"] for it in doc["items"]]
        if len(ids) != len(set(ids)):
            errs.append("$.items: item ids are not unique")
        for i, it in enumerate(doc["items"]):
            if it["detail_code"] not in DETAIL_TEMPLATES:
                errs.append(f"$.items[{i}].detail_code: no template")
    return errs


def validate(doc: Any, schema: Optional[dict] = None) -> None:
    """Raise :class:`SchemaError` naming the first problems when ``doc`` is not
    a valid ``watchlight.evidence/v1`` document."""
    errs = schema_errors(doc, schema)
    if errs:
        shown = "; ".join(errs[:5])
        more = f" (and {len(errs) - 5} more)" if len(errs) > 5 else ""
        raise SchemaError(f"evidence does not match {SCHEMA_ID}: {shown}{more}")
