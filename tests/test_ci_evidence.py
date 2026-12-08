"""The `watchlight.evidence/v1` schema, its validator, the digest and the ids."""
import copy
import json
import pathlib
import re

import pytest

from watchlight import evidence as ev

HERE = pathlib.Path(__file__).parent
FIXTURES = HERE / "fixtures" / "evidence"
REPO = HERE.parent


def _load(name):
    return json.loads((FIXTURES / name).read_text())


def test_valid_file_passes():
    doc = _load("valid.json")
    assert ev.schema_errors(doc) == []
    ev.validate(doc)


@pytest.mark.parametrize(
    "name, expected",
    [
        ("invalid-pass-with-configured-basis.json", "status"),
        ("invalid-unknown-detail-code.json", "detail_code"),
        ("invalid-missing-digest.json", "digest"),
    ],
)
def test_negative_fixtures_fail(name, expected):
    doc = _load(name)
    errors = ev.schema_errors(doc)
    assert errors, name
    assert any(expected in e for e in errors), errors
    with pytest.raises(ev.SchemaError):
        ev.validate(doc)


@pytest.mark.parametrize("basis", ["configured", "unverified"])
@pytest.mark.parametrize("status", ["pass", "fail"])
def test_only_tested_items_may_pass_or_fail(basis, status):
    doc = _load("valid.json")
    item = next(i for i in doc["items"] if i["basis"] != "tested")
    item["basis"], item["status"] = basis, status
    doc["digest"] = ev.compute_digest(doc)
    assert ev.schema_errors(doc)


def test_tested_item_cannot_be_not_run_and_needs_the_caveat():
    doc = _load("valid.json")
    item = next(i for i in doc["items"] if i["basis"] == "tested")
    item["status"] = "not_run"
    doc["digest"] = ev.compute_digest(doc)
    assert ev.schema_errors(doc)

    doc = _load("valid.json")
    item = next(i for i in doc["items"] if i["basis"] == "tested")
    del item["caveat"]
    doc["digest"] = ev.compute_digest(doc)
    assert any("caveat" in e for e in ev.schema_errors(doc))


def test_untested_item_cannot_carry_the_caveat():
    doc = _load("valid.json")
    item = next(i for i in doc["items"] if i["basis"] != "tested")
    item["caveat"] = ev.CAVEAT
    doc["digest"] = ev.compute_digest(doc)
    assert ev.schema_errors(doc)


def test_detail_args_hold_names_and_counts_only():
    doc = _load("valid.json")
    doc["items"][0]["detail_args"]["fixture"] = 'User::"alice" {"amount": 5}'
    doc["digest"] = ev.compute_digest(doc)
    assert ev.schema_errors(doc)


def test_digest_recomputes_to_the_same_value():
    doc = _load("valid.json")
    assert ev.compute_digest(doc) == doc["digest"]
    assert ev.compute_digest(copy.deepcopy(doc)) == doc["digest"]
    assert ev.verify_digest(doc)
    text = (FIXTURES / "valid.json").read_text()
    assert ev.verify_digest(text)
    # Key order and whitespace do not change the canonical form.
    assert ev.verify_digest(json.dumps(json.loads(text)))


def test_verify_digest_is_false_after_a_one_byte_edit():
    raw = (FIXTURES / "valid.json").read_bytes()
    assert ev.verify_digest(raw)
    # One byte: the first letter of the first subject.
    at = raw.index(b'"subject": "') + len(b'"subject": "')
    flipped = b"Z" if raw[at:at + 1] != b"Z" else b"Y"
    edited = raw[:at] + flipped + raw[at + 1:]
    assert len(edited) == len(raw)
    assert sum(1 for a, b in zip(raw, edited) if a != b) == 1
    assert not ev.verify_digest(edited)
    # A single changed hex digit of the digest itself.
    doc = json.loads(raw)
    d = doc["digest"]
    doc["digest"] = ("0" if d[0] != "0" else "1") + d[1:]
    assert not ev.verify_digest(doc)
    assert not ev.verify_digest(b"{not json")


def test_item_id_is_deterministic_and_depends_on_each_part():
    a = ev.item_id("unauthorized_tool", "refund", "src/app.py:7")
    assert a == ev.item_id("unauthorized_tool", "refund", "src/app.py:7")
    assert re.fullmatch(r"[0-9a-f]{32}", a)
    assert a != ev.item_id("governance_coverage", "refund", "src/app.py:7")
    assert a != ev.item_id("unauthorized_tool", "refunds", "src/app.py:7")
    assert a != ev.item_id("unauthorized_tool", "refund", "src/app.py:8")


def test_every_detail_code_has_a_template_and_the_schema_lists_exactly_them():
    schema = ev.load_schema()
    codes = schema["$defs"]["item"]["properties"]["detail_code"]["enum"]
    assert sorted(codes) == sorted(ev.DETAIL_TEMPLATES)
    for code, template in ev.DETAIL_TEMPLATES.items():
        fields = re.findall(r"{(\w+)}", template)
        rendered = ev.render_detail(
            {"detail_code": code, "detail_args": {f: "x" for f in fields}}
        )
        assert "{" not in rendered and "?" not in rendered


def test_the_packaged_schema_matches_the_published_one():
    published = (REPO / "schemas" / "evidence-v1.json").read_bytes()
    packaged = (REPO / "src" / "watchlight" / "schemas" / "evidence-v1.json").read_bytes()
    assert packaged == published
    ts_copy = REPO / "ts" / "src" / "evidence-v1.json"
    assert ts_copy.read_bytes() == published


def test_validator_refuses_a_keyword_it_does_not_implement():
    schema = ev.load_schema()
    schema["properties"]["edition"] = {"const": "de", "format": "x"}
    with pytest.raises(ev.SchemaError, match="unsupported keyword"):
        ev.schema_errors(_load("valid.json"), schema)


def test_duplicate_item_ids_are_refused():
    doc = _load("valid.json")
    doc["items"].append(copy.deepcopy(doc["items"][0]))
    doc["digest"] = ev.compute_digest(doc)
    assert any("unique" in e for e in ev.schema_errors(doc))
