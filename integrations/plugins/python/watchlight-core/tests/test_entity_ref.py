"""The entity-reference rule ``InProcessClient`` applies before the engine
matches the rule the policy service (and the engine built from it) applies:
a reference one accepts, the other accepts."""

from __future__ import annotations

import json
import random

import pytest

from watchlight_core.entity_ref import MALFORMED_ENTITY_REFERENCE, is_well_formed

WELL_FORMED = [
    "search_docs",
    "tool name with spaces",
    "mcp://server/tool",
    "x​y",
    'Tool::"x"',
    'Ns::Tool::"x"',
    'Agent::"research-agent"',
    'Tool::"a\\nb"',
    'Tool::"it\\\'s"',
    'Tool::"\\0"',
    'Tool::"\\u{200b}"',
    'Tool::"\\u{301}x"',
    'Tool::"x́"',
    'Tool::"é"',
    'Tool::" "',
    'Tool::"\\u{a0}"',
]

MALFORMED = [
    "",
    'evil"tool',
    "a\x01b",
    "x\x85y",
    "Foo::bar",
    'Foo::"bar',
    'Tool::""',
    'Tool :: "x"',
    ' Tool::"x"',
    'Tool::"x" ',
    'Tool::"x"//c',
    'Tool::"x"extra',
    'Tool::{"x"}',
    'if::"x"',
    'true::"x"',
    '__cedar::"x"',
    '1a::"x"',
    "a::b",
    'Tool::"a\\qb"',
    'Tool::"\\*"',
    'Tool::"\\u{41}"',
    'Tool::"\\u{D800}"',
    'Tool::"a\nb"',
    'Tool::"\t"',
    'Tool::"it\'s"',
    'Tool::"​"',
    'Tool::"́x"',
    'Tool::" "',
    None,
    3,
]


@pytest.mark.parametrize("ref", WELL_FORMED, ids=repr)
def test_a_well_formed_reference_is_accepted(ref):
    assert is_well_formed(ref)


@pytest.mark.parametrize("ref", MALFORMED, ids=repr)
def test_a_malformed_reference_is_refused(ref):
    assert not is_well_formed(ref)


def test_the_reason_is_the_server_reason():
    assert MALFORMED_ENTITY_REFERENCE == "malformed_entity_reference"


# ─── Differential: the rule against the engine ───────────────────────

_ALPHABET = [
    "a", "Z", "_", "1", ":", '"', "\\", "n", "t", "u", "{", "}", "0", "4", "'", " ",
    "\n", "\t", "\x01", "\x7f", "\x85", "​", " ", "é", "́", "⃝",
    "\U0001F3FB", "‌", "া", "::", '::"', "\\u{", "Ns", "if", "true", "__cedar",
    "\U0010ffff", "\U000e0001", " ", "\U0001F600",
]


def _engine():
    engine_module = pytest.importorskip("watchlight_engine")
    engine = engine_module.PolicyEngine()
    engine.add_policy(json.dumps({
        "id": "p", "name": "p", "code": "permit(principal, action, resource);",
        "description": "", "active": True,
        "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z",
    }))
    return engine


def _engine_accepts(engine, ref):
    """Whether the engine reads ``ref`` as an action. Only this test reads the
    engine's error text, to tell a refused reference from any other error."""
    request = {"principal": 'Agent::"a"', "action": ref, "resource": "r", "context": {}}
    try:
        engine.authorize(json.dumps(request))
        return True
    except RuntimeError as error:
        text = str(error)
        assert MALFORMED_ENTITY_REFERENCE in text or "cannot be empty" in text, text
        return False


def test_the_rule_matches_the_engine():
    engine = _engine()
    rng = random.Random(20261210)
    cases = [r for r in WELL_FORMED + MALFORMED if isinstance(r, str)]
    for _ in range(4000):
        text = "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(1, 8)))
        cases.append(f'Tool::"{text}"' if rng.random() < 0.6 else text)
    mismatches = [ref for ref in cases if _engine_accepts(engine, ref) != is_well_formed(ref)]
    assert mismatches == []
