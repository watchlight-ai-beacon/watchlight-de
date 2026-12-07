"""Every event encodes as UTF-8 JSON and carries no NUL.

Events are posted in a batch as UTF-8 JSON (``ensure_ascii=False``). A
lone surrogate in one field cannot be encoded and would lose the whole
batch, and the store refuses a NUL. Each free-text value is cleaned
before it is put on an event.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from watchlight_core_testing import assert_canonical_event, assert_payload_matches_schema

from watchlight_msaf._text import clean_text
from watchlight_msaf.traces import translate_msaf_event, translate_msaf_events

#: Hostile fragments: a lone low and a lone high surrogate (not a pair),
#: NUL, ESC and DEL.
BAD = "\udfff" "\ud800" "\x00\x1b\x7f"
TEXT = f"a{BAD}b"


def _encodes(event: Dict[str, Any]) -> str:
    body = json.dumps(event, ensure_ascii=False).encode("utf-8")
    assert b"\x00" not in body
    assert b"\\u0000" not in body
    text = body.decode("utf-8")
    for ch in BAD:
        assert ch not in text
    return text


def _one(capture: Dict[str, Any], **kw: Any) -> Dict[str, Any]:
    event = translate_msaf_event(capture=capture, execution_id="exec", agent_id="agent-1", **kw)
    assert event is not None, capture
    assert_payload_matches_schema(event)
    assert_canonical_event(event, expected_source="msaf.callback", expected_uri_prefix="msaf://")
    _encodes(event)
    return event


def test_clean_text_removes_surrogates_nul_and_controls():
    assert clean_text(TEXT) == "ab"
    assert clean_text("a\tb\nc\rd") == "a\tb\nc\rd"
    assert clean_text("a\tb\nc", name=True) == "abc"
    assert clean_text("café \U0001F600") == "café \U0001F600"


def test_objective_from_the_capture_is_cleaned_and_kept():
    event = _one({"hook": "workflow_run_start", "intent_objective": TEXT})
    assert event["payload"]["intent_objective"] == "ab"
    assert event["payload"]["intent_provenance"] == "plugin_derived"


def test_objective_from_the_latest_user_message_is_cleaned():
    event = _one({"hook": "workflow_run_start", "messages": [{"role": "user", "content": TEXT}]})
    assert event["payload"]["intent_objective"] == "ab"


@pytest.mark.parametrize("objective", [BAD, "\ud800", "\x00", " \x00 "])
def test_an_objective_empty_once_cleaned_is_left_out_and_the_event_kept(objective: str):
    event = _one({"hook": "workflow_run_start", "intent_objective": objective, "intent_category": "research"})
    assert "intent_objective" not in event["payload"]
    assert "intent_provenance" not in event["payload"]
    assert event["payload"]["intent_category"] == "research"


def test_intent_category_is_cleaned():
    assert _one({"hook": "workflow_run_start", "intent_category": TEXT})["payload"]["intent_category"] == "ab"


def test_outcome_and_tools_used_are_cleaned():
    event = _one({
        "hook": "workflow_run_complete", "duration_ms": 1, "actions_taken": 1,
        "outcome": TEXT, "tools_used": ["ok", TEXT, "\ud800"],
    })
    assert event["payload"]["outcome"] == "ab"
    assert event["payload"]["tools_used"] == ["ok"]


def test_tool_call_text_and_argument_keys_are_cleaned():
    event = _one({
        "hook": "tool_invocation_complete",
        "tool_name": f"calc{BAD}",
        "action_verb": TEXT,
        "decision": TEXT,
        "tool_args": {TEXT: 1, "\ud800": 2, "q": "v"},
    })
    payload = event["payload"]
    assert payload["tool"]["identifier"] == "calc"
    assert payload["tool"]["endpoint"] == "msaf://tool/calc"
    assert event["metadata"]["tool_name_cleaned"] is True
    assert payload["action"]["action"] == "ab"
    assert payload["decision"] == "ab"
    assert "ab(int)" in payload["input_summary"]
    assert "ab" in payload["arg_key_summary"].split(",")


def test_a_surrogate_argument_key_keeps_the_plan():
    event = _one({"hook": "tool_invocation_start", "tool_name": "calc", "tool_args": {TEXT: 1, "\ud800": 2}})
    assert event["event_type"] == "plan_observed"
    assert event["payload"]["intended_tools"] == ["calc"]
    assert "rationale" not in event["payload"]


def test_a_tool_name_with_a_surrogate_withholds_the_plan_and_flags_the_call():
    capture = {"hook": "tool_invocation_start", "tool_name": "calc\ud800"}
    assert translate_msaf_event(capture=capture, execution_id="exec", agent_id="agent-1") is None
    call = _one({"hook": "tool_invocation_complete", "tool_name": "calc\ud800"})
    assert call["payload"]["tool"]["identifier"] == "calc"
    assert call["metadata"]["tool_name_cleaned"] is True


@pytest.mark.parametrize("c1", ["\x80", "\x85", "\x9b", "\x9f"])
def test_c1_controls_are_removed_from_text_and_names(c1: str):
    assert clean_text(f"a{c1}b") == "ab"
    assert clean_text(f"a{c1}b", name=True) == "ab"
    event = _one({"hook": "workflow_run_start", "intent_objective": f"a{c1}b", "intent_category": f"c{c1}d"})
    assert event["payload"]["intent_objective"] == "ab"
    assert event["payload"]["intent_category"] == "cd"


#: Format (Cf) characters: bidi embeddings and overrides, isolates,
#: zero-width space/joiners, LRM/RLM, the byte order mark, soft hyphen.
FORMAT = ["\u202a", "\u202b", "\u202c", "\u202d", "\u202e", "\u2066", "\u2067", "\u2068", "\u2069",
          "\u200b", "\u200c", "\u200d", "\u200e", "\u200f", "\ufeff", "\u00ad"]


@pytest.mark.parametrize("cf", FORMAT)
def test_format_characters_are_removed_from_tool_and_model_names(cf: str):
    assert clean_text(f"calc{cf}x", name=True) == "calcx"
    call = _one({"hook": "tool_invocation_complete", "tool_name": f"calc{cf}"})
    assert call["payload"]["tool"]["identifier"] == "calc"
    assert call["metadata"]["tool_name_cleaned"] is True
    plan = translate_msaf_event(
        capture={"hook": "tool_invocation_start", "tool_name": f"{cf}calc"}, execution_id="exec", agent_id="a"
    )
    assert plan is None
    model = _one({"hook": "chat_completion_complete", "model": f"gpt-4o{cf}"})
    assert model["payload"]["resource"]["identifier"] == "gpt-4o"
    assert model["metadata"]["model_name_cleaned"] is True


def test_a_spoofed_tool_name_displays_as_what_it_is():
    # "calc" followed by a right-to-left override and "exe.txt".
    call = _one({"hook": "tool_invocation_complete", "tool_name": "calc\u202etxt.exe"})
    assert call["payload"]["tool"]["identifier"] == "calctxt.exe"
    assert call["metadata"]["tool_name_cleaned"] is True


@pytest.mark.parametrize("cf", ["\u200d", "\u202e", "\ufeff"])
def test_format_characters_are_kept_in_free_text(cf: str):
    assert clean_text(f"a{cf}b") == f"a{cf}b"
    event = _one({"hook": "workflow_run_start", "intent_objective": f"a{cf}b"})
    assert event["payload"]["intent_objective"] == f"a{cf}b"


def test_model_is_cleaned():
    event = _one({"hook": "chat_completion_complete", "model": f"gpt-4o{BAD}"})
    assert event["payload"]["resource"]["identifier"] == "gpt-4o"
    assert event["metadata"]["model_name_cleaned"] is True


@pytest.mark.parametrize("value", [TEXT, "Value\ud800Error", "Value\x00Error"])
def test_an_error_type_with_a_surrogate_or_nul_is_withheld(value: str):
    event = _one({"hook": "workflow_run_error", "error": TEXT, "error_type": value})
    assert "error_type" not in event["payload"]
    assert event["payload"]["error"] == "error_detail_withheld"


def test_an_exception_class_whose_name_is_not_an_identifier_is_withheld():
    # (CPython refuses a class name with a surrogate or NUL, so neither is
    # tried; a class's __name__ can still be set to anything after.)
    for name in ("https://u:pw@h/?q=1", "Bad\x1bName", "Bad Name"):
        cls = type(name, (Exception,), {})
        event = _one({"hook": "workflow_run_error", "error": cls("secret"), "error_type": cls("secret")})
        assert event["payload"]["error"] == "error_detail_withheld"
        assert "error_type" not in event["payload"]
        assert "pw@h" not in _encodes(event)
        event = _one({"hook": "workflow_run_error", "error": cls("secret")})
        assert "error_type" not in event["payload"]


@pytest.mark.parametrize("field", ["execution_id", "agent_id", "session_id", "tenant_id",
                                   "parent_execution_id", "root_execution_id"])
@pytest.mark.parametrize("bad", ["e\ud800", "e\x00", "e\n"])
def test_an_id_with_a_control_character_or_surrogate_raises(field: str, bad: str):
    kwargs: Dict[str, Any] = {"execution_id": "exec", "agent_id": "agent-1", field: bad}
    with pytest.raises(ValueError, match="control characters or surrogates"):
        translate_msaf_event(capture={"hook": "workflow_run_start"}, **kwargs)


def test_a_whole_hostile_batch_encodes():
    captures: List[Dict[str, Any]] = [
        {"hook": "workflow_run_start", "intent_objective": TEXT, "intent_category": TEXT},
        {"hook": "agent_step_start", "messages": [{"role": "user", "content": TEXT}]},
        {"hook": "tool_invocation_start", "tool_name": "calc", "tool_args": {TEXT: TEXT}},
        {"hook": "tool_invocation_complete", "tool_name": TEXT, "action_verb": TEXT, "decision": TEXT,
         "tool_args": {TEXT: TEXT}},
        {"hook": "chat_completion_complete", "model": TEXT},
        {"hook": "workflow_run_error", "error": TEXT, "error_type": TEXT},
        {"hook": "workflow_run_complete", "outcome": TEXT, "tools_used": [TEXT]},
    ]
    events = translate_msaf_events(captures=captures, execution_id="exec", agent_id="agent-1")
    assert len(events) == len(captures)
    json.dumps(events, ensure_ascii=False).encode("utf-8")
    for event in events:
        _encodes(event)
