"""Hostile and malformed captures.

The translator emits only events the server accepts, built only from
what the capture holds: a value that does not fit its field is left
out (or drops the event whose required field it is), free text is
bounded, and caller errors raise a typed error.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest
from watchlight_core import PLAN_INTENDED_TOOLS_MAX
from watchlight_core.events_schema import ExecutionStartedPayload
from watchlight_core_testing import assert_canonical_event, assert_payload_matches_schema

from watchlight_msaf.intent import extract_intent_from_messages
from watchlight_msaf.traces import translate_msaf_event, translate_msaf_events


def _one(capture: Any, **kw: Any) -> Optional[Dict[str, Any]]:
    event = translate_msaf_event(
        capture=capture, execution_id=kw.pop("execution_id", "exec"), agent_id="agent-1", **kw
    )
    if event is not None:
        assert_payload_matches_schema(event)
        assert_canonical_event(event, expected_source="msaf.callback", expected_uri_prefix="msaf://")
    return event


def _start(**fields: Any) -> Optional[Dict[str, Any]]:
    return _one({"hook": "workflow_run_start", **fields})


# ─── 1. intent objective and provenance ──────────────────────────────


def test_emoji_objective_is_cut_to_256_bytes_on_a_codepoint_boundary():
    event = _start(intent_objective="\U0001F600" * 120)  # 480 bytes
    objective = event["payload"]["intent_objective"]
    assert len(objective.encode("utf-8")) <= 256
    assert objective == "\U0001F600" * 64
    ExecutionStartedPayload.model_validate(event["payload"])


@pytest.mark.parametrize("provenance", ["proxy_inferred", "made_up", "", 7, None])
def test_a_provenance_the_server_refuses_falls_back_to_plugin_derived(provenance: Any):
    fields: Dict[str, Any] = {"intent_objective": "Summarise Q3"}
    if provenance is not None:
        fields["intent_provenance"] = provenance
    event = _start(**fields)
    assert event["payload"]["intent_provenance"] == "plugin_derived"
    ExecutionStartedPayload.model_validate(event["payload"])


def test_absent_provenance_is_respected_and_the_objective_left_out():
    event = _start(
        intent_objective="Summarise Q3",
        intent_provenance="absent",
        messages=[{"role": "user", "content": "from the user"}],
    )
    assert "intent_objective" not in event["payload"]
    assert "intent_provenance" not in event["payload"]


def test_declared_provenance_is_kept():
    event = _start(intent_objective="Summarise Q3", intent_provenance="declared")
    assert event["payload"]["intent_provenance"] == "declared"


@pytest.mark.parametrize("provenance", ["declared", "plugin_derived", "absent", "proxy_inferred"])
def test_no_objective_emits_no_provenance(provenance: str):
    event = _start(intent_provenance=provenance)
    assert "intent_objective" not in event["payload"]
    assert "intent_provenance" not in event["payload"]


@pytest.mark.parametrize("objective", [{"text": "secret"}, ["a"], 42, b"bytes", "   "])
def test_an_objective_that_is_not_a_string_is_dropped_not_stringified(objective: Any):
    event = _start(intent_objective=objective, intent_provenance="declared")
    assert "intent_objective" not in event["payload"]
    assert "intent_provenance" not in event["payload"]
    assert "secret" not in repr(event)


def test_a_message_derived_objective_is_plugin_derived_whatever_the_capture_says():
    event = _start(
        intent_objective={"not": "a string"},
        intent_provenance="declared",
        messages=[{"role": "user", "content": "from the user"}],
    )
    assert event["payload"]["intent_objective"] == "from the user"
    assert event["payload"]["intent_provenance"] == "plugin_derived"


@pytest.mark.parametrize("role", ["superuser", "SuperUser", "power_user", "Role.SUPERUSER", "nonuser"])
def test_only_the_user_role_is_user_authored(role: str):
    assert extract_intent_from_messages([{"role": role, "content": "x"}]) is None


@pytest.mark.parametrize("role", ["user", "USER", "Role.USER"])
def test_the_user_role_is_matched_exactly(role: str):
    assert extract_intent_from_messages([{"role": role, "content": "x"}]) == "x"


def test_intent_category_is_bounded_and_typed():
    assert len(_start(intent_category="c" * 5000)["payload"]["intent_category"]) == 120
    assert "intent_category" not in _start(intent_category={"a": 1})["payload"]


# ─── 2. numeric fields fit the server's types ────────────────────────


@pytest.mark.parametrize("depth", [True, False, -1, 10**30, 2**32, float("nan"), float("inf"), "1_0", "x"])
def test_a_depth_that_is_not_a_u32_is_treated_as_absent(depth: Any):
    assert _start(depth=depth)["payload"]["depth"] == 0
    child = _one({"hook": "agent_step_start", "depth": depth}, parent_execution_id="exec_root")
    assert child["payload"]["depth"] == 1


def test_the_largest_u32_depth_is_kept():
    assert _start(depth=2**32 - 1)["payload"]["depth"] == 2**32 - 1


@pytest.mark.parametrize("duration", [-5, 2**80, True, float("-inf"), "-5", "١٢"])
def test_a_bad_required_duration_is_treated_as_absent(duration: Any):
    event = _one({"hook": "workflow_run_complete", "duration_ms": duration, "actions_taken": 1})
    assert event["payload"]["duration_ms"] == 0
    assert event["payload"]["actions_taken"] == 1


@pytest.mark.parametrize("taken", [-1, 2**32, True])
def test_a_bad_actions_taken_is_treated_as_absent(taken: Any):
    event = _one({"hook": "workflow_run_complete", "duration_ms": 5, "actions_taken": taken})
    assert event["payload"]["actions_taken"] == 0


def test_a_bad_actions_denied_is_treated_as_absent():
    event = _one({"hook": "workflow_run_complete", "duration_ms": 5, "actions_taken": 1, "actions_denied": -1})
    assert event["payload"]["actions_denied"] == 0


@pytest.mark.parametrize("duration", [-5, 2**80, True, float("nan")])
def test_a_bad_optional_duration_is_left_out(duration: Any):
    for capture in (
        {"hook": "tool_invocation_complete", "tool_name": "calc", "duration_ms": duration},
        {"hook": "workflow_run_error", "error": "x", "duration_ms": duration},
        {"hook": "chat_completion_complete", "model": "gpt-4o", "duration_ms": duration},
    ):
        event = _one(capture)
        assert event is not None
        assert "duration_ms" not in event["payload"]


def test_the_largest_u64_duration_is_kept():
    event = _one({"hook": "chat_completion_complete", "model": "m", "duration_ms": 2**64 - 1})
    assert event["payload"]["duration_ms"] == 2**64 - 1


@pytest.mark.parametrize("status", [70000, -1, True, 2**16])
def test_a_response_status_that_is_not_a_u16_is_left_out(status: Any):
    event = _one({"hook": "chat_completion_complete", "model": "gpt-4o", "response_status": status})
    assert "response_status" not in event["payload"]


# ─── 3. non-dict input and caller errors ─────────────────────────────


@pytest.mark.parametrize("capture", [None, [], "workflow_run_start", 42, object()])
def test_a_capture_that_is_not_a_mapping_yields_none(capture: Any):
    assert translate_msaf_event(capture=capture, execution_id="exec", agent_id="agent-1") is None


def test_a_batch_skips_items_that_are_not_mappings_and_keeps_the_rest():
    events = translate_msaf_events(
        captures=[None, {"hook": "workflow_run_start"}, "x", 3, {"hook": "workflow_run_complete"}],
        execution_id="exec",
        agent_id="agent-1",
    )
    assert [e["event_type"] for e in events] == ["execution_started", "execution_completed"]


@pytest.mark.parametrize("captures", [None, {"hook": "workflow_run_start"}, "abc", 5])
def test_captures_that_are_not_a_list_raise_type_error(captures: Any):
    with pytest.raises(TypeError, match="captures must be a list or tuple"):
        translate_msaf_events(captures=captures, execution_id="exec", agent_id="agent-1")


@pytest.mark.parametrize(
    "kwargs, error",
    [
        ({"execution_id": "", "agent_id": "a"}, ValueError),
        ({"execution_id": "e", "agent_id": ""}, ValueError),
        ({"execution_id": None, "agent_id": "a"}, TypeError),
        ({"execution_id": "e", "agent_id": 123}, TypeError),
        ({"execution_id": "e", "agent_id": "a", "tenant_id": 5}, TypeError),
        ({"execution_id": "e", "agent_id": "a", "parent_execution_id": ""}, ValueError),
    ],
)
def test_a_bad_id_raises(kwargs: Dict[str, Any], error: type):
    with pytest.raises(error):
        translate_msaf_event(capture={"hook": "workflow_run_start"}, **kwargs)
    with pytest.raises(error):
        translate_msaf_events(captures=[], **kwargs)


def test_a_mapping_whose_get_raises_yields_none():
    class Hostile(dict):
        def get(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("boom")

    assert translate_msaf_event(capture=Hostile(), execution_id="e", agent_id="a") is None


# ─── 4. free text that leaves the process ────────────────────────────


@pytest.mark.parametrize("name", ["a b", "tool;rm -rf", "tool/path", "caf\u00e9"])
def test_a_tool_name_outside_the_pattern_drops_only_the_plan(name: str):
    assert _one({"hook": "tool_invocation_start", "tool_name": name}) is None
    call = _one({"hook": "tool_invocation_complete", "tool_name": name})
    assert call["payload"]["tool"]["identifier"] == name


@pytest.mark.parametrize("name", ["calc", " calc ", "calc ", "\tcalc\n", None, "mcp_tool", {"n": 1}, 7])
def test_the_planned_tool_is_the_tool_call_identifier(name: Any):
    """The correlator matches each tool call to a planned tool, so the
    plan and the call carry the same name, and neither is flagged."""
    start: Dict[str, Any] = {"hook": "tool_invocation_start"}
    done: Dict[str, Any] = {"hook": "tool_invocation_complete"}
    if name is not None:
        start["tool_name"] = done["tool_name"] = name
    plan, call = _one(start), _one(done)
    assert plan is not None
    assert plan["payload"]["intended_tools"] == [call["payload"]["tool"]["identifier"]]
    assert plan["metadata"]["tool_name"] == call["metadata"]["tool_name"]
    assert "tool_name_cleaned" not in call["metadata"]
    assert "tool_name_cleaned" not in plan["metadata"]


@pytest.mark.parametrize(
    "name, recorded",
    [
        ("read\u200bfile", "readfile"),
        ("\ufeffcalc", "calc"),
        ("\u202egnp.exe", "gnp.exe"),
        ("calc\x00", "calc"),
        ("calc\x85", "calc"),
        ("ca\nlc", "calc"),
        ("\u200b", "unknown"),
        ("x" * 500, "x" * 128),
    ],
)
def test_a_cleaned_tool_name_flags_the_call_and_withholds_the_plan(name: str, recorded: str):
    """A lookalike of a real tool must not plan as that tool: its call is
    recorded cleaned and flagged, and it has no plan, so downstream
    reports a plan/act mismatch."""
    assert _one({"hook": "tool_invocation_start", "tool_name": name}) is None
    call = _one({"hook": "tool_invocation_complete", "tool_name": name})
    assert call["payload"]["tool"]["identifier"] == recorded
    assert call["metadata"]["tool_name"] == recorded
    assert call["metadata"]["tool_name_cleaned"] is True


@pytest.mark.parametrize(
    "model, recorded",
    [
        ("gpt\u200b-4o", "gpt-4o"),
        ("\ufeffgpt-4o", "gpt-4o"),
        ("\u202egpt-4o", "gpt-4o"),
        ("gpt-4o\x00", "gpt-4o"),
        ("gpt-4o\x85", "gpt-4o"),
        ("\u200b", "unknown"),
    ],
)
def test_a_cleaned_model_name_is_flagged(model: str, recorded: str):
    event = _one({"hook": "chat_completion_complete", "model": model})
    assert event["payload"]["resource"]["identifier"] == recorded
    assert event["metadata"]["model"] == recorded
    assert event["metadata"]["model_name_cleaned"] is True


@pytest.mark.parametrize(
    "model, recorded", [("gpt-4o", "gpt-4o"), (" gpt-4o ", "gpt-4o"), (None, "unknown"), ({"m": 1}, "unknown"),
                        ("https://u:pw@h/x", "unknown")]
)
def test_an_uncleaned_model_name_is_not_flagged(model: Any, recorded: str):
    capture: Dict[str, Any] = {"hook": "chat_completion_complete"}
    if model is not None:
        capture["model"] = model
    event = _one(capture)
    assert event["payload"]["resource"]["identifier"] == recorded
    assert "model_name_cleaned" not in event["metadata"]


class _HostileEq(str):
    """A str subclass whose comparison raises."""

    def __eq__(self, other: object) -> bool:
        raise RuntimeError("eq")

    __hash__ = str.__hash__


class _WeirdEq:
    """Not a str; its comparison returns a non-bool."""

    def __eq__(self, other: object) -> Any:
        return [1]


@pytest.mark.parametrize("provenance", [_HostileEq("absent"), _HostileEq("declared"), _WeirdEq(), object()])
def test_a_provenance_that_is_not_a_string_never_drops_the_start(provenance: Any):
    event = _start(intent_objective="Summarise Q3", intent_provenance=provenance)
    assert event["payload"]["intent_objective"] == "Summarise Q3"
    assert event["payload"]["intent_provenance"] == "plugin_derived"


@pytest.mark.parametrize(
    "name, recorded, flagged",
    [
        ({"name": "calc"}, "unknown", False),
        (None, "unknown", False),
        (7, "unknown", False),
        ("", "unknown", False),
        ("\x00\ud800\n", "unknown", True),
        ("calc\n", "calc", False),
        ("a b", "a b", False),
        ("x" * 500, "x" * 128, True),
    ],
)
def test_a_tool_call_is_always_recorded_under_a_bounded_clean_name(name: Any, recorded: str, flagged: bool):
    capture: Dict[str, Any] = {"hook": "tool_invocation_complete"}
    if name is not None:
        capture["tool_name"] = name
    event = _one(capture)
    assert event["event_type"] == "tool_call_observed"
    assert event["payload"]["tool"]["identifier"] == recorded
    assert event["metadata"]["tool_name"] == recorded
    assert event["metadata"].get("tool_name_cleaned", False) is flagged


@pytest.mark.parametrize(
    "model",
    [
        "https://user:hunter2@api.example.com/v1?key=sk-secret",
        "user:hunter2@api.example.com",
        "token@api.example.com/gpt-4o",
        "//api.example.com/gpt",
        "gpt-4o?api_key=sk-secret",
        "gpt-4o#frag",
        "gpt 4o",
        "../../etc",
        "a" * 121,
        {"name": "gpt-4o"},
        "",
    ],
)
def test_a_model_that_is_not_a_plain_name_is_unknown(model: Any):
    event = _one({"hook": "chat_completion_complete", "model": model})
    assert event["payload"]["resource"]["identifier"] == "unknown"
    assert event["payload"]["resource"]["endpoint"] == "msaf://llm/unknown"
    assert event["metadata"]["model"] == "unknown"
    assert "hunter2" not in repr(event) and "sk-secret" not in repr(event)


@pytest.mark.parametrize(
    "model", ["gpt-4o", "openai/gpt-4o", "llama3:8b", "claude-3-5-sonnet@20240620", "models/gemini-2.0-flash"]
)
def test_a_plain_model_name_is_kept(model: str):
    event = _one({"hook": "chat_completion_complete", "model": model})
    assert event["payload"]["resource"]["identifier"] == model


def test_a_100kb_error_type_is_withheld():
    event = _one({"hook": "workflow_run_error", "error": "x", "error_type": "E" * 100_000})
    assert "error_type" not in event["payload"]


@pytest.mark.parametrize("value", ["Bad Type!", "x\ny", {"t": 1}, 5, "9Lives"])
def test_an_error_type_that_is_not_a_class_name_is_withheld(value: Any):
    event = _one({"hook": "workflow_run_error", "error": "x", "error_type": value})
    assert "error_type" not in event["payload"]


def test_an_error_type_is_a_class_name():
    assert _one({"hook": "workflow_run_error", "error_type": "builtins.ValueError"})["payload"][
        "error_type"
    ] == "builtins.ValueError"
    event = _one({"hook": "workflow_run_error", "error_type": KeyError("secret-key")})
    assert event["payload"]["error_type"] == "KeyError"
    assert "secret-key" not in repr(event)
    event = _one({"hook": "workflow_run_error", "error": TimeoutError("secret")})
    assert event["payload"]["error_type"] == "TimeoutError"


def test_tool_complete_free_text_is_bounded_and_typed():
    event = _one(
        {"hook": "tool_invocation_complete", "tool_name": "calc", "action_verb": "v" * 500, "decision": "d" * 500}
    )
    assert len(event["payload"]["action"]["action"]) == 120
    assert len(event["payload"]["decision"]) == 120
    event = _one({"hook": "tool_invocation_complete", "tool_name": "calc", "action_verb": {"a": 1}, "decision": 1})
    assert event["payload"]["action"]["action"] == "invoke"
    assert "decision" not in event["payload"]


def test_completed_free_text_is_bounded_and_typed():
    base = {"hook": "workflow_run_complete", "duration_ms": 1, "actions_taken": 1}
    assert len(_one({**base, "outcome": "o" * 500})["payload"]["outcome"]) == 120
    assert "outcome" not in _one({**base, "outcome": {"secret": 1}})["payload"]
    tools = ["t%d" % i for i in range(200)] + ["bad name", {"x": 1}, "rm;-rf"]
    used = _one({**base, "tools_used": tools})["payload"]["tools_used"]
    assert used == ["t%d" % i for i in range(PLAN_INTENDED_TOOLS_MAX)]


# ─── 5. policy_denied ────────────────────────────────────────────────


@pytest.mark.parametrize("value, expected", [("false", False), ("true", False), (1, False), (True, True)])
def test_policy_denied_is_true_only_for_true(value: Any, expected: bool):
    event = _one({"hook": "workflow_run_error", "error": "x", "policy_denied": value})
    assert event["payload"]["policy_denied"] is expected


# ─── 6. one LLM call, one event ──────────────────────────────────────


def test_one_llm_call_emits_exactly_one_api_request_observed():
    events = translate_msaf_events(
        captures=[
            {"hook": "chat_completion_request", "model": "gpt-4o"},
            {"hook": "chat_completion_complete", "model": "gpt-4o", "response_status": 200, "duration_ms": 9},
        ],
        execution_id="exec",
        agent_id="agent-1",
    )
    assert [e["event_type"] for e in events] == ["api_request_observed"]
    assert events[0]["payload"]["method"] == ""
    assert events[0]["payload"]["path"] == ""
    assert events[0]["payload"]["response_status"] == 200
    assert_payload_matches_schema(events[0])
