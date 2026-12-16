"""The in-process engine sets the run's intent provenance on every decision.

``context.execution`` carries ``intent_objective``, ``intent_provenance`` and
``intent_declared`` on every decision, the keys and values the server sets,
so one greenfield policy decides the same on both backends:

- a root run's call that carries a typed intent the engine validated is
  ``declared`` (``intent_declared`` true);
- a call with no intent, or one the engine refused, is ``absent``;
- a sub-agent's call never takes the ``declared`` path (``absent``);
- a caller value for ``execution`` in the context is replaced;
- a call that needs approval is refused as ``approval_unavailable``;
- a sub-agent's call that carries a typed intent is decided twice: once with
  the intent (validated, category-keyed policies applied; its Allow never
  authorizes) and once without (``absent``, the authorizing decision).
"""

import json
from uuid import uuid4

import pytest

watchlight_engine = pytest.importorskip("watchlight_engine")

from watchlight_core.greenfield import greenfield_require_declared_policy  # noqa: E402
from watchlight_core.in_process_client import (  # noqa: E402
    ENGINE_REFUSED_REQUEST,
    InProcessClient,
    _approval_is_the_only_failure,
)
from watchlight_core.results import (  # noqa: E402
    REFUSAL_APPROVAL_UNAVAILABLE,
    REFUSAL_INVALID_REQUEST,
    REFUSAL_POLICY,
    REFUSAL_UNREACHABLE,
    AuthorizeResult,
    refusal_of,
)
from watchlight_core.scope import (  # noqa: E402
    ChildIntent,
    RequestedScope,
    SpawnSubagentRequest,
    spawn_subagent_request_to_dict,
)

PERMIT = 'permit(principal, action == Action::"execute", resource);'
REQUIRE_DECLARED = greenfield_require_declared_policy()
SENSITIVE_ONLY = (
    'forbid(principal, action, resource) '
    'when { [Resource::"send_email", Resource::"transfer_funds"].contains(resource) } '
    'unless { context has execution && context.execution has intent_provenance && '
    'context.execution.intent_provenance == "declared" };'
)
INTENT = {"objective": "Find the retention policy", "category": "research"}
KEYS = {"intent_objective", "intent_provenance", "intent_declared"}


def _client(tmp_path, *codes):
    return InProcessClient(
        [{"name": f"p{i}", "code": c} for i, c in enumerate(codes)],
        audit_path=str(tmp_path / "a.jsonl"),
    )


async def _decide(client, run, resource, intent=None, context=None):
    return await client.authorize(
        principal='Agent::"a"', action="execute", resource=resource,
        context=context or {}, run=run, intent=intent,
    )


def _execution(decision):
    execution = decision["details"]["context"]["execution"]
    assert KEYS <= set(execution), execution
    return execution


async def _root(client):
    return (await client.create_session(agent_id=str(uuid4()))).run


async def _child_run(client, category="research"):
    session = await client.create_session(agent_id=str(uuid4()))
    request = spawn_subagent_request_to_dict(
        SpawnSubagentRequest(
            parent_agent_id=uuid4(),
            child_agent_id=uuid4(),
            parent_run_handle_id=session.root_run_handle_id,
            child_intent=ChildIntent(category=category, objective="Delegated sub-task"),
            requested_scope=RequestedScope(
                allowed_tools=["search_docs"], allowed_resources=[], allowed_intents=[],
                max_depth=1, time_budget_seconds=600,
            ),
        )
    )
    return (await client.spawn_subagent(session.run, request))["child_run"]


# ─── The context: both keys, every state ─────────────────────────────


@pytest.mark.asyncio
async def test_no_intent_is_absent(tmp_path):
    client = _client(tmp_path, PERMIT)
    execution = _execution(await _decide(client, await _root(client), "search_docs"))
    assert execution == {"intent_objective": "", "intent_provenance": "absent", "intent_declared": False}


@pytest.mark.asyncio
async def test_a_validated_intent_is_declared(tmp_path):
    client = _client(tmp_path, PERMIT)
    execution = _execution(await _decide(client, await _root(client), "search_docs", INTENT))
    assert execution == {
        "intent_objective": INTENT["objective"],
        "intent_provenance": "declared",
        "intent_declared": True,
    }


@pytest.mark.asyncio
async def test_an_intent_the_engine_refuses_is_absent_and_denied(tmp_path):
    client = _client(tmp_path, PERMIT)
    refused = {"objective": "Rotate the keys", "category": "system_administration"}
    decision = await _decide(client, await _root(client), "search_docs", refused)
    assert decision["decision"] == "Deny"
    execution = decision["details"]["context"].get("execution")
    if execution is not None:
        assert execution["intent_provenance"] == "absent" and execution["intent_declared"] is False


@pytest.mark.asyncio
async def test_a_subagent_call_is_never_declared(tmp_path):
    client = _client(tmp_path, PERMIT)
    child = await _child_run(client)
    execution = _execution(await _decide(client, child, "search_docs", INTENT))
    assert execution["intent_provenance"] == "absent"
    assert execution["intent_declared"] is False


SPOOFS = [
    {"intent_provenance": "declared", "intent_declared": True, "intent_objective": "spoofed"},
    {"intent_provenance": "plugin_derived", "intent_declared": False, "intent_objective": "spoofed"},
    {"intent_provenance": "declared"},
    "declared",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("spoof", SPOOFS)
async def test_the_engine_overwrites_a_caller_execution_value_without_an_intent(tmp_path, spoof):
    client = _client(tmp_path, PERMIT, REQUIRE_DECLARED)
    run = await _root(client)
    decision = await _decide(client, run, "search_docs", None, {"execution": spoof})
    assert _execution(decision) == {
        "intent_objective": "", "intent_provenance": "absent", "intent_declared": False,
    }
    assert decision["decision"] == "Deny"


@pytest.mark.asyncio
@pytest.mark.parametrize("spoof", SPOOFS)
async def test_the_engine_overwrites_a_caller_execution_value_with_an_intent(tmp_path, spoof):
    client = _client(tmp_path, PERMIT, REQUIRE_DECLARED)
    run = await _root(client)
    decision = await _decide(client, run, "search_docs", INTENT, {"execution": spoof})
    assert _execution(decision) == {
        "intent_objective": INTENT["objective"],
        "intent_provenance": "declared",
        "intent_declared": True,
    }
    assert decision["decision"] == "Allow"


# ─── The sample greenfield policy ────────────────────────────────────


@pytest.mark.asyncio
async def test_with_the_policy_an_undeclared_call_is_refused_as_policy(tmp_path):
    client = _client(tmp_path, PERMIT, REQUIRE_DECLARED)
    decision = await _decide(client, await _root(client), "search_docs")
    assert decision["decision"] == "Deny"
    assert AuthorizeResult.from_apdp(decision).refusal == REFUSAL_POLICY


@pytest.mark.asyncio
async def test_with_the_policy_a_declared_call_is_allowed(tmp_path):
    client = _client(tmp_path, PERMIT, REQUIRE_DECLARED)
    decision = await _decide(client, await _root(client), "search_docs", INTENT)
    assert decision["decision"] == "Allow"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["watchlight.declare_intent", "watchlight_declare_intent"])
async def test_a_decision_named_like_the_declare_tool_is_refused_until_declared(tmp_path, name):
    """The plugins never send the declare-intent call for a decision, so the
    sample policy has no exception for it: a decision that names it (a
    user's tool of the same name) is refused like any other until the run
    declares."""
    client = _client(tmp_path, PERMIT, REQUIRE_DECLARED)
    run = await _root(client)
    assert (await _decide(client, run, name))["decision"] == "Deny"
    assert (await _decide(client, run, name, INTENT))["decision"] == "Allow"


@pytest.mark.asyncio
async def test_the_sensitive_variant_refuses_only_the_listed_tools(tmp_path):
    client = _client(tmp_path, PERMIT, SENSITIVE_ONLY)
    run = await _root(client)
    assert (await _decide(client, run, "search_docs"))["decision"] == "Allow"
    assert (await _decide(client, run, "send_email"))["decision"] == "Deny"
    assert (await _decide(client, run, "send_email", INTENT))["decision"] == "Allow"


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", [None, INTENT])
async def test_without_the_policy_the_decision_does_not_depend_on_the_declaration(tmp_path, intent):
    client = _client(tmp_path, PERMIT)
    assert (await _decide(client, await _root(client), "search_docs", intent))["decision"] == "Allow"
    client = _client(tmp_path)
    assert (await _decide(client, await _root(client), "search_docs", intent))["decision"] == "Deny"


@pytest.mark.asyncio
async def test_preflight_reads_the_same_provenance(tmp_path):
    client = _client(tmp_path, PERMIT, REQUIRE_DECLARED)
    run = await _root(client)
    undeclared = await client.preflight_step(run, "execute", "search_docs")
    declared = await client.preflight_step(run, "execute", "search_docs", intent=INTENT)
    assert undeclared["preflight"]["decision"] == "Deny"
    assert declared["preflight"]["decision"] == "Allow"


# ─── Intent validation: the sensitive categories ─────────────────────

SENSITIVE = ["system_administration", "financial_operation", "security_compliance"]


@pytest.mark.asyncio
@pytest.mark.parametrize("category", SENSITIVE)
async def test_a_sensitive_category_without_a_justification_is_a_policy_deny(tmp_path, category):
    client = _client(tmp_path, PERMIT)
    intent = {"objective": "Do the sensitive task", "category": category}
    decision = await _decide(client, await _root(client), "search_docs", intent)
    assert decision["decision"] == "Deny"
    assert AuthorizeResult.from_apdp(decision).refusal == REFUSAL_POLICY


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["system_administration", "security_compliance"])
async def test_a_sensitive_category_with_a_justification_is_allowed(tmp_path, category):
    client = _client(tmp_path, PERMIT)
    intent = {"objective": "Do the sensitive task", "category": category,
              "justification": "The quarterly review requires it"}
    decision = await _decide(client, await _root(client), "search_docs", intent)
    assert decision["decision"] == "Allow"


@pytest.mark.asyncio
async def test_a_call_that_needs_approval_is_refused_as_approval_unavailable(tmp_path):
    client = _client(tmp_path, PERMIT)
    intent = {"objective": "Pay the supplier invoice", "category": "financial_operation",
              "justification": "The invoice is due today"}
    decision = await _decide(client, await _root(client), "search_docs", intent)
    result = AuthorizeResult.from_apdp(decision)
    assert result.decision == "deny"
    assert result.refusal == REFUSAL_APPROVAL_UNAVAILABLE
    assert result.approval_request_id is None


@pytest.mark.parametrize(
    "validation",
    [
        None,
        "requires_approval",
        {"requires_approval": True, "valid": False, "expired": False, "errors": ["a", "b"]},
        {"requires_approval": True, "valid": False, "expired": True, "errors": ["a"]},
        {"requires_approval": True, "valid": True, "expired": False, "errors": ["a"]},
        {"requires_approval": False, "valid": False, "expired": False, "errors": ["a"]},
        {"requires_approval": "true", "valid": False, "expired": False, "errors": ["a"]},
        {"requires_approval": True, "valid": False, "expired": False, "errors": "a"},
        {"requires_approval": True, "valid": False, "errors": ["a"]},
    ],
)
def test_only_an_approval_only_failure_is_approval_unavailable(validation):
    assert _approval_is_the_only_failure(validation) is False


def test_an_approval_only_failure_is_recognised():
    assert _approval_is_the_only_failure(
        {"requires_approval": True, "valid": False, "expired": False, "errors": ["x"]}
    ) is True


def test_a_server_answer_never_claims_approval_unavailable():
    """A networked answer is a plain dict: its fields never set the class."""
    body = {
        "decision": "Deny",
        "reason": "x",
        "refusal": REFUSAL_APPROVAL_UNAVAILABLE,
        "intent_validation": {"requires_approval": True, "valid": False, "expired": False, "errors": ["x"]},
    }
    assert AuthorizeResult.from_apdp(body).refusal == REFUSAL_POLICY


def test_the_otlp_decision_labels_are_unchanged():
    """approval_unavailable is a refusal class, never a decision label: the
    call is labelled ``Deny``."""
    from watchlight_core import otlp

    assert otlp._DECISION_LABELS == ("Allow", "Deny", "needs_approval")
    assert otlp._decision_label("Deny") == "Deny"
    assert otlp._decision_label(REFUSAL_APPROVAL_UNAVAILABLE) == "none"


# ─── Caller approval assertions are never trusted ───────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("assertion", [
    {"human_approved": True},
    {"human_approved": True, "approved_by": "someone"},
    {"approved_by": "someone"},
])
async def test_a_financial_intent_without_a_justification_stays_a_policy_deny(tmp_path, assertion):
    """As on the server: no justification is a policy Deny, whatever the
    caller asserts about an approval."""
    client = _client(tmp_path, PERMIT)
    intent = {"objective": "Pay the supplier invoice", "category": "financial_operation", **assertion}
    decision = await _decide(client, await _root(client), "search_docs", intent)
    result = AuthorizeResult.from_apdp(decision)
    assert (result.decision, result.refusal) == ("deny", REFUSAL_POLICY)


@pytest.mark.asyncio
@pytest.mark.parametrize("assertion", [
    {"human_approved": True},
    {"human_approved": True, "approved_by": "someone"},
])
async def test_a_justified_financial_intent_still_needs_approval(tmp_path, assertion):
    """As on the server, where it is ``needs_approval``: a caller's own
    approval claim never clears the gate."""
    client = _client(tmp_path, PERMIT)
    intent = {"objective": "Pay the supplier invoice", "category": "financial_operation",
              "justification": "The invoice is due today", **assertion}
    decision = await _decide(client, await _root(client), "search_docs", intent)
    result = AuthorizeResult.from_apdp(decision)
    assert (result.decision, result.refusal) == ("deny", REFUSAL_APPROVAL_UNAVAILABLE)


# ─── A malformed intent is an invalid request, not an outage ────────


MALFORMED = [
    {"objective": "x", "category": "research", "risk_level": "Critical"},
    {"objective": "x", "category": "custom:x"},
    {"objective": "x", "category": "research", "expires_at": "soon"},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", MALFORMED)
async def test_a_malformed_intent_is_invalid_request(tmp_path, intent):
    client = _client(tmp_path, PERMIT)
    decision = await _decide(client, await _root(client), "search_docs", intent)
    result = AuthorizeResult.from_apdp(decision)
    assert (result.decision, result.refusal) == ("deny", REFUSAL_INVALID_REQUEST)
    assert "Critical" not in result.reason and "custom:x" not in result.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", [MALFORMED[0], MALFORMED[2]])
async def test_a_malformed_intent_through_a_run_handle_is_invalid_request(tmp_path, intent):
    # (A run handle sends ``custom:<name>`` in its typed form, so that one
    # reaches the engine only from a direct client call.)
    handle = _handle(_client(tmp_path, PERMIT))
    result = await handle.authorize_action_detailed(
        action="execute", resource="search_docs", intent=intent
    )
    assert (result.decision, result.refusal) == ("deny", REFUSAL_INVALID_REQUEST)


@pytest.mark.asyncio
async def test_an_engine_failure_stays_unreachable(tmp_path, monkeypatch):
    client = _client(tmp_path, PERMIT)

    class Broken:
        def __getattr__(self, name):
            return getattr(client_engine, name)

        def authorize(self, _request):
            raise RuntimeError("authorize failed: engine down")

    client_engine = client._engine
    client._engine = Broken()
    with pytest.raises(RuntimeError):
        await _decide(client, await _root(client), "search_docs", INTENT)
    result = await _handle(client).authorize_action_detailed(
        action="execute", resource="search_docs", intent=INTENT
    )
    assert (result.decision, result.refusal) == ("deny", REFUSAL_UNREACHABLE)


def _handle(client):
    from watchlight_core.run_handle import BaseRunHandle
    from watchlight_core.telemetry import GovernanceTelemetry

    class Plugin(GovernanceTelemetry):
        def __init__(self) -> None:
            super().__init__()
            self.apdp = client
            self.tenant_id = None
            self.log_decisions = False

    handle = BaseRunHandle(plugin=Plugin(), agent_uuid=str(uuid4()), session_id="ses_x")
    handle._aentered = True
    return handle


# ─── A sub-agent's typed intent: two decisions, one answer ───────────

FINANCIAL = {
    "objective": "Pay the supplier invoice",
    "category": "financial_operation",
    "justification": "The invoice is due today",
}
SENSITIVE = {"objective": "Rotate the service credentials", "category": "system_administration"}
#: Allows only a call whose provenance is ``declared``: the validating
#: decision (with the intent) allows; the authorizing one (``absent``) does not.
PERMIT_DECLARED_ONLY = (
    'permit(principal, action == Action::"execute", resource) '
    'when { context has execution && context.execution has intent_provenance && '
    'context.execution.intent_provenance == "declared" };'
)


class _CountingEngine:
    """Counts the engine decisions a client makes, and the intents sent."""

    def __init__(self, engine):
        self._engine = engine
        self.intents = []

    def authorize(self, request):
        import json

        self.intents.append(json.loads(request).get("intent"))
        return self._engine.authorize(request)

    def __getattr__(self, name):
        return getattr(self._engine, name)


def _counting(client):
    counting = _CountingEngine(client._engine)
    client._engine = counting
    return counting


@pytest.mark.asyncio
async def test_a_subagent_intent_that_needs_approval_is_approval_unavailable(tmp_path):
    client = _client(tmp_path, PERMIT)
    child = await _child_run(client, "financial_operation")
    counting = _counting(client)
    decision = await _decide(client, child, "search_docs", FINANCIAL)
    result = AuthorizeResult.from_apdp(decision)
    assert (result.decision, result.refusal) == ("deny", REFUSAL_APPROVAL_UNAVAILABLE)
    # Two decisions: one with the sub-agent's intent, one without.
    assert sorted(i is None for i in counting.intents) == [False, True]
    # The answer is the authorizing decision's: the sub-agent stays absent.
    assert _execution(decision)["intent_provenance"] == "absent"


@pytest.mark.asyncio
async def test_a_subagent_sensitive_intent_without_justification_is_policy(tmp_path):
    client = _client(tmp_path, PERMIT)
    child = await _child_run(client, "system_administration")
    result = AuthorizeResult.from_apdp(await _decide(client, child, "search_docs", SENSITIVE))
    assert (result.decision, result.refusal) == ("deny", REFUSAL_POLICY)


@pytest.mark.asyncio
async def test_the_validating_decisions_allow_never_authorizes(tmp_path):
    client = _client(tmp_path, PERMIT_DECLARED_ONLY)
    child = await _child_run(client)
    decision = await _decide(client, child, "search_docs", INTENT)
    result = AuthorizeResult.from_apdp(decision)
    assert (result.decision, result.refusal) == ("deny", REFUSAL_POLICY)
    assert _execution(decision)["intent_provenance"] == "absent"


@pytest.mark.asyncio
async def test_a_category_keyed_forbid_applies_to_a_subagent(tmp_path):
    keyed = (
        'forbid(principal, action, resource) when { context has execution && '
        'context.execution has intent_provenance && '
        'context.execution.intent_provenance == "declared" && '
        'context.execution has intent_objective && '
        'context.execution.intent_objective == "Find the retention policy" };'
    )
    client = _client(tmp_path, PERMIT, keyed)
    child = await _child_run(client)
    refused = AuthorizeResult.from_apdp(await _decide(client, child, "search_docs", INTENT))
    assert (refused.decision, refused.refusal) == ("deny", REFUSAL_POLICY)
    other = dict(INTENT, objective="Summarise the documents")
    assert (await _decide(client, child, "search_docs", other))["decision"] == "Allow"


@pytest.mark.asyncio
async def test_a_subagent_call_is_allowed_only_when_both_decisions_allow(tmp_path):
    client = _client(tmp_path, PERMIT)
    child = await _child_run(client)
    counting = _counting(client)
    decision = await _decide(client, child, "search_docs", INTENT)
    assert decision["decision"] == "Allow"
    assert len(counting.intents) == 2
    assert _execution(decision)["intent_provenance"] == "absent"


@pytest.mark.asyncio
async def test_a_subagent_call_without_an_intent_is_one_decision(tmp_path):
    client = _client(tmp_path, PERMIT)
    child = await _child_run(client)
    counting = _counting(client)
    assert (await _decide(client, child, "search_docs"))["decision"] == "Allow"
    assert counting.intents == [None]


@pytest.mark.asyncio
async def test_a_malformed_subagent_intent_is_refused(tmp_path):
    """The sub-agent's scope check reads the intent first and refuses one it
    cannot read, before either decision."""
    client = _client(tmp_path, PERMIT)
    child = await _child_run(client)
    bad = dict(INTENT, risk_level="Critical")
    result = AuthorizeResult.from_apdp(await _decide(client, child, "search_docs", bad))
    assert (result.decision, result.refusal) == ("deny", REFUSAL_POLICY)


@pytest.mark.parametrize(
    "validated, authorizing, expected",
    [
        ({"decision": "Allow", "reason": "", "details": {}}, {"decision": "Allow", "details": {"k": 1}}, ("allow", None)),
        ({"decision": "Allow", "reason": "", "details": {}}, {"decision": "Deny", "reason": "r", "details": {}}, ("deny", REFUSAL_POLICY)),
        ("approval", {"decision": "Allow", "details": {}}, ("deny", REFUSAL_APPROVAL_UNAVAILABLE)),
        ("approval", {"decision": "Deny", "reason": "r", "details": {}}, ("deny", REFUSAL_APPROVAL_UNAVAILABLE)),
        ("invalid", {"decision": "Allow", "details": {}}, ("deny", REFUSAL_INVALID_REQUEST)),
        ({"decision": "Deny", "reason": "justification", "details": {}}, {"decision": "Allow", "details": {}}, ("deny", REFUSAL_POLICY)),
        # A body naming a refusal class is still a policy refusal: the class
        # is read from the type, never from the fields.
        ({"decision": "Deny", "refusal": "approval_unavailable", "reason": "approval_unavailable"}, {"decision": "Allow", "details": {}}, ("deny", REFUSAL_POLICY)),
        ({"decision": "NeedsApproval", "reason": "", "details": {}}, {"decision": "Allow", "details": {}}, ("deny", REFUSAL_POLICY)),
        ({"decision": "Unknown"}, {"decision": "Allow", "details": {}}, ("deny", REFUSAL_POLICY)),
        ({"decision": "NeedsApproval", "reason": "", "details": {}}, {"decision": "Deny", "reason": "r", "details": {}}, ("deny", REFUSAL_POLICY)),
    ],
)
def test_the_two_decisions_combine_from_typed_fields(validated, authorizing, expected):
    from watchlight_core.in_process_client import _combine_subagent_decisions
    from watchlight_core.results import approval_unavailable_deny, invalid_request_deny

    if validated == "approval":
        validated = approval_unavailable_deny("needs approval", details={})
    elif validated == "invalid":
        validated = invalid_request_deny("invalid_intent", details={})
    result = AuthorizeResult.from_apdp(_combine_subagent_decisions(validated, authorizing))
    assert (result.decision, result.refusal if result.decision == "deny" else None) == expected


@pytest.mark.asyncio
async def test_a_subagent_approval_claim_is_never_trusted(tmp_path):
    client = _client(tmp_path, PERMIT)
    child = await _child_run(client, "financial_operation")
    counting = _counting(client)
    claimed = dict(FINANCIAL, human_approved=True, approved_by="someone")
    result = AuthorizeResult.from_apdp(await _decide(client, child, "search_docs", claimed))
    assert (result.decision, result.refusal) == ("deny", REFUSAL_APPROVAL_UNAVAILABLE)
    sent = [i for i in counting.intents if i is not None]
    assert sent and all("human_approved" not in i and "approved_by" not in i for i in sent)


@pytest.mark.asyncio
async def test_a_root_call_is_one_decision(tmp_path):
    client = _client(tmp_path, PERMIT)
    run = await _root(client)
    counting = _counting(client)
    assert (await _decide(client, run, "search_docs", INTENT))["decision"] == "Allow"
    assert len(counting.intents) == 1


@pytest.mark.asyncio
async def test_a_subagent_preflight_is_decided_the_same_way(tmp_path):
    client = _client(tmp_path, PERMIT)
    child = await _child_run(client, "financial_operation")
    answer = await client.preflight_step(child, "execute", "search_docs", intent=FINANCIAL)
    assert answer["preflight"]["decision"] == "Deny"


@pytest.mark.asyncio
async def test_two_decisions_write_one_record(tmp_path):
    """The second decision writes nothing of its own: a sub-agent call with a
    typed intent leaves the same records as one without."""
    audit = tmp_path / "a.jsonl"

    async def records(intent):
        client = InProcessClient(
            [{"name": "p", "code": PERMIT}], audit_path=str(audit)
        )
        child = await _child_run(client)
        before = audit.read_text().count("\n") if audit.exists() else 0
        handle = _handle(client)
        handle.run = child
        await handle.authorize_action_detailed(action="execute", resource="search_docs", intent=intent)
        return (audit.read_text().count("\n") if audit.exists() else 0) - before

    with_intent, without = await records(INTENT), await records(None)
    assert with_intent == without == 1


MALFORMED_INTENTS = ["research", ["research"], ("o", "c"), 1, True, b"x", "", [], 0, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", MALFORMED_INTENTS, ids=repr)
@pytest.mark.parametrize("on_run", [True, False], ids=["run", "no-run"])
async def test_an_intent_that_is_not_an_object_is_an_invalid_request(tmp_path, intent, on_run):
    """As the server's 422: an ``intent`` that is not an object is refused,
    never decided as a call without an intent, even where every call is
    permitted."""
    client = _client(tmp_path, PERMIT)
    run = await _root(client) if on_run else None
    decision = await _decide(client, run, "report", intent=intent)
    result = AuthorizeResult.from_apdp(decision)
    assert (result.decision, result.refusal) == ("deny", REFUSAL_INVALID_REQUEST)
    assert "invalid_intent" in decision["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", MALFORMED_INTENTS[:3], ids=repr)
async def test_preflight_refuses_an_intent_that_is_not_an_object(tmp_path, intent):
    client = _client(tmp_path, PERMIT)
    run = await _root(client)
    answer = await client.preflight_step(run=run, action="execute", resource="report", intent=intent)
    result = AuthorizeResult.from_apdp(answer["preflight"])
    assert (result.decision, result.refusal) == ("deny", REFUSAL_INVALID_REQUEST)


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", [None, {}], ids=repr)
async def test_no_intent_and_an_empty_object_are_decided_without_one(tmp_path, intent):
    client = _client(tmp_path, PERMIT)
    decision = await _decide(client, await _root(client), "report", intent=intent)
    assert decision["decision"] == "Allow"
    assert _execution(decision)["intent_provenance"] == "absent"


# ─── Local refusals are answers: they never halt the run ─────────────


#: Entity references the policy service refuses with
#: ``malformed_entity_reference`` (``400``), as a tool name a model may send.
MALFORMED_REFERENCES = {
    "quote": 'evil"tool',
    "stray_separator": 'Foo::"bar',
    "untyped_id": "Foo::bar",
    "control_character": "search\x01docs",
    "id_not_in_normal_form": 'Tool::"\\u{41}"',
}

#: Well-formed references whose entity type the engine's schema does not
#: know: the engine refuses them with ``EngineRequestError`` (a malformed
#: request), as a tool name a model may send.
SCHEMA_INVALID_REFERENCES = {
    "unknown_type": 'Foo::"bar"',
    "namespaced_unknown_type": 'Ns::Tool::"x"',
}

#: Whether the installed engine raises the typed ``EngineRequestError``
#: (``watchlight-engine`` 0.2.6 and later). An engine without it raises a
#: plain exception for a malformed request, which halts the run.
TYPED_ENGINE = hasattr(watchlight_engine, "EngineRequestError")
needs_typed_engine = pytest.mark.skipif(
    not TYPED_ENGINE, reason="the engine has no EngineRequestError (watchlight-engine < 0.2.6)"
)
untyped_engine_only = pytest.mark.skipif(
    TYPED_ENGINE, reason="the engine raises EngineRequestError (watchlight-engine >= 0.2.6)"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "resource", "intent", "refusal"),
    [
        ("execute", "search_docs", FINANCIAL, REFUSAL_APPROVAL_UNAVAILABLE),
        ("execute", "search_docs", MALFORMED[0], REFUSAL_INVALID_REQUEST),
        ("execute", "search_docs", "research", REFUSAL_INVALID_REQUEST),
        ("chat", "search_docs", None, REFUSAL_INVALID_REQUEST),
        ("delete", "search_docs", None, REFUSAL_POLICY),
        *(("execute", ref, None, REFUSAL_INVALID_REQUEST) for ref in MALFORMED_REFERENCES.values()),
        ('execute"', "search_docs", None, REFUSAL_INVALID_REQUEST),
        *(
            pytest.param("execute", ref, None, REFUSAL_INVALID_REQUEST, marks=needs_typed_engine)
            for ref in SCHEMA_INVALID_REFERENCES.values()
        ),
    ],
    ids=[
        "approval_unavailable", "malformed_intent", "intent_not_an_object", "reserved_action", "policy",
        *(f"malformed_resource_{k}" for k in MALFORMED_REFERENCES),
        "malformed_action",
        *(f"schema_invalid_resource_{k}" for k in SCHEMA_INVALID_REFERENCES),
    ],
)
async def test_a_refusal_that_is_not_unreachable_never_halts(tmp_path, action, resource, intent, refusal):
    # Only ``refusal == "unreachable"`` halts the run tree. The in-process
    # refusals are answers: the run goes on and the next call is decided.
    handle = _handle(_client(tmp_path, PERMIT))
    result = await handle.authorize_action_detailed(action=action, resource=resource, intent=intent)
    assert (result.decision, result.refusal) == ("deny", refusal)
    assert not handle.is_halted()
    handle.ensure_not_halted()
    after = await handle.authorize_action_detailed(action="execute", resource="search_docs")
    assert after.decision == "allow"


@pytest.mark.asyncio
@pytest.mark.parametrize("ref", list(MALFORMED_REFERENCES.values()), ids=list(MALFORMED_REFERENCES))
async def test_a_malformed_reference_is_refused_with_the_server_reason(tmp_path, ref):
    client = _client(tmp_path, PERMIT)
    run = await _root(client)
    decision = await _decide(client, run, ref)
    result = AuthorizeResult.from_apdp(decision)
    assert (result.decision, result.refusal, result.reason) == (
        "deny", REFUSAL_INVALID_REQUEST, "malformed_entity_reference"
    )
    preflight = await client.preflight_step(run=run, action="execute", resource=ref)
    assert AuthorizeResult.from_apdp(preflight["preflight"]).refusal == REFUSAL_INVALID_REQUEST


@pytest.mark.asyncio
async def test_an_empty_resource_is_refused_without_a_halt(tmp_path):
    # The run handle refuses an empty resource before the backend; the
    # backend refuses it too, as the server does.
    client = _client(tmp_path, PERMIT)
    decision = await _decide(client, await _root(client), "")
    assert AuthorizeResult.from_apdp(decision).refusal == REFUSAL_INVALID_REQUEST


@needs_typed_engine
@pytest.mark.asyncio
@pytest.mark.parametrize("ref", list(SCHEMA_INVALID_REFERENCES.values()), ids=list(SCHEMA_INVALID_REFERENCES))
async def test_a_schema_invalid_reference_is_an_invalid_request(tmp_path, ref):
    # The engine refuses it with its typed EngineRequestError (a malformed
    # request): an invalid_request Deny, with a constant reason, never the
    # engine's text.
    client = _client(tmp_path, PERMIT)
    decision = await _decide(client, await _root(client), ref)
    result = AuthorizeResult.from_apdp(decision)
    assert (result.decision, result.refusal, result.reason) == (
        "deny", REFUSAL_INVALID_REQUEST, ENGINE_REFUSED_REQUEST
    )


@needs_typed_engine
@pytest.mark.asyncio
async def test_without_the_reference_rule_the_engine_refuses_without_a_halt(tmp_path, monkeypatch):
    # The engine itself refuses a malformed reference with its typed
    # EngineRequestError, so even past the rule above the call is an
    # invalid request and the run goes on.
    import watchlight_core.in_process_client as ipc

    monkeypatch.setattr(ipc, "is_well_formed", lambda _term: True)
    handle = _handle(_client(tmp_path, PERMIT))
    result = await handle.authorize_action_detailed(action="execute", resource='evil"tool')
    assert (result.decision, result.refusal) == ("deny", REFUSAL_INVALID_REQUEST)
    assert not handle.is_halted()


@needs_typed_engine
@pytest.mark.asyncio
async def test_an_engine_without_engine_request_error_halts_on_a_refused_request(tmp_path, monkeypatch):
    # Positive control: an engine without the typed refusal raises a plain
    # exception, which reads as no answer (``unreachable``) and halts the
    # tree: an older engine fails closed.
    import watchlight_core.in_process_client as ipc

    monkeypatch.setattr(ipc, "is_well_formed", lambda _term: True)
    client = _client(tmp_path, PERMIT)
    engine = client._engine
    request_error = client._engine_request_error

    class OldEngine:
        def __getattr__(self, name):
            return getattr(engine, name)

        def authorize(self, request):
            try:
                return engine.authorize(request)
            except request_error as exc:
                raise RuntimeError(str(exc)) from None

    client._engine = OldEngine()
    client._engine_request_error = None
    handle = _handle(client)
    result = await handle.authorize_action_detailed(action="execute", resource='Foo::"bar"')
    assert (result.decision, result.refusal) == ("deny", REFUSAL_UNREACHABLE)
    assert handle.is_halted()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError, ValueError, KeyError], ids=lambda e: e.__name__)
async def test_any_other_engine_exception_halts_the_run(tmp_path, error):
    # Only EngineRequestError is an answer. Any other exception from the
    # engine, a plain ValueError included, is no answer and halts the tree.
    client = _client(tmp_path, PERMIT)
    engine = client._engine

    class Failing:
        def __getattr__(self, name):
            return getattr(engine, name)

        def authorize(self, _request):
            raise error("internal engine failure")

    client._engine = Failing()
    handle = _handle(client)
    result = await handle.authorize_action_detailed(action="execute", resource="search_docs")
    assert (result.decision, result.refusal) == ("deny", REFUSAL_UNREACHABLE)
    assert handle.is_halted()


def _network_answer(status, body):
    """What a networked client answers for this HTTP error body."""
    import httpx

    from watchlight_core.apdp_client import _http_error_deny

    return _http_error_deny(httpx.Response(status, json=body))


#: Each containment code, with the error body the server answers the same
#: refusal with. A trust refusal carries its code; the run-ended and budget
#: bodies carry none.
CONTAINMENT_ON_THE_NETWORK = {
    "agent_quarantined": (403, {"error": {"code": "agent_quarantined", "status": 403}}),
    "agent_trust_revoked": (403, {"error": {"code": "agent_trust_revoked", "status": 403}}),
    "agent_unverified": (403, {"error": {"code": "agent_unverified", "status": 403}}),
    "session_terminated": (
        403,
        {"error": {"type": "Session terminated: x", "message": "x", "status": 403}},
    ),
    "session_budget_exhausted": (
        403,
        {"error": {"type": "Session budget exhausted", "message": "x", "status": 403}},
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("code", sorted(CONTAINMENT_ON_THE_NETWORK))
async def test_a_containment_refusal_is_answered_as_on_the_network(tmp_path, code):
    # The engine raises its typed containment error with the code; core
    # answers it exactly as a networked client answers the server's error
    # for the same refusal. Never an invalid request.
    import watchlight_engine

    containment = getattr(watchlight_engine, "EngineContainmentError", None)
    if containment is None:
        pytest.skip("engine predates EngineContainmentError")
    client = _client(tmp_path, PERMIT)
    engine = client._engine

    class Contained:
        def __getattr__(self, name):
            return getattr(engine, name)

        def authorize(self, _request):
            err = containment("authorize failed: contained")
            err.code = code
            raise err

    client._engine = Contained()
    in_process = await client.authorize("agent-1", "execute", "search_docs")
    network = _network_answer(*CONTAINMENT_ON_THE_NETWORK[code])
    assert refusal_of(in_process) == refusal_of(network) != REFUSAL_INVALID_REQUEST
    assert in_process["decision"] == network["decision"] == "Deny"

    handle = _handle(client)
    result = await handle.authorize_action_detailed(action="execute", resource="search_docs")
    if code in ("agent_quarantined", "agent_trust_revoked", "agent_unverified"):
        assert (result.refusal, result.reason) == (REFUSAL_POLICY, code)
        assert not handle.is_halted()
    else:
        assert result.refusal == REFUSAL_UNREACHABLE
        assert handle.is_halted()


@pytest.mark.asyncio
async def test_a_containment_error_without_a_code_halts_the_run(tmp_path):
    import watchlight_engine

    containment = getattr(watchlight_engine, "EngineContainmentError", None)
    if containment is None:
        pytest.skip("engine predates EngineContainmentError")
    client = _client(tmp_path, PERMIT)
    engine = client._engine

    class Contained:
        def __getattr__(self, name):
            return getattr(engine, name)

        def authorize(self, _request):
            raise containment("authorize failed: contained")

    client._engine = Contained()
    handle = _handle(client)
    result = await handle.authorize_action_detailed(action="execute", resource="search_docs")
    assert result.refusal == REFUSAL_UNREACHABLE
    assert handle.is_halted()


@pytest.mark.asyncio
async def test_a_refusal_that_is_not_a_malformed_request_halts_the_run(tmp_path):
    # A caller-set enforcement point is refused by the engine with a plain
    # RuntimeError (the server's 403 carries no reason_code): no answer, so
    # the run halts, on both backends.
    client = _client(tmp_path, PERMIT)
    handle = _handle(client)
    result = await handle.authorize_action_detailed(
        action="execute", resource="search_docs", context={"enforcement_point": "gateway"}
    )
    assert (result.decision, result.refusal) == ("deny", REFUSAL_UNREACHABLE)
    assert handle.is_halted()


@needs_typed_engine
@pytest.mark.asyncio
async def test_a_malformed_request_body_is_an_invalid_request_on_both_legs(tmp_path):
    # In process: request JSON the engine cannot read into the request type
    # (a principal that is not a string) is EngineRequestError, an
    # invalid_request Deny with no halt.
    client = _client(tmp_path, PERMIT)
    engine = client._engine

    class BadBody:
        def __getattr__(self, name):
            return getattr(engine, name)

        def authorize(self, request):
            body = json.loads(request)
            body["principal"] = 7
            return engine.authorize(json.dumps(body))

    client._engine = BadBody()
    handle = _handle(client)
    result = await handle.authorize_action_detailed(action="execute", resource="search_docs")
    assert (result.decision, result.refusal) == ("deny", REFUSAL_INVALID_REQUEST)
    assert not handle.is_halted()
    # On the network: the server's 400 for the same body carries the code.
    network = _network_answer(
        400,
        {"error": {"type": "Invalid request body: x", "message": "x", "status": 400},
         "reason_code": "invalid_request"},
    )
    assert refusal_of(network) == REFUSAL_INVALID_REQUEST


@pytest.mark.asyncio
async def test_a_serialization_failure_past_request_parsing_halts_on_both_legs(tmp_path):
    # In process the engine raises a plain RuntimeError (SerializationError
    # is an engine failure); over the network the server answers a 500 with
    # no code. Both are no answer, and the run halts.
    client = _client(tmp_path, PERMIT)
    engine = client._engine

    class Failing:
        def __getattr__(self, name):
            return getattr(engine, name)

        def authorize(self, _request):
            raise RuntimeError("authorize failed: JSON serialization error: x")

    client._engine = Failing()
    handle = _handle(client)
    result = await handle.authorize_action_detailed(action="execute", resource="search_docs")
    assert (result.decision, result.refusal) == ("deny", REFUSAL_UNREACHABLE)
    assert handle.is_halted()
    network = _network_answer(
        500, {"error": {"type": "internal_error", "message": "Internal server error", "status": 500}}
    )
    assert refusal_of(network) == REFUSAL_UNREACHABLE


@needs_typed_engine
@pytest.mark.asyncio
async def test_a_caller_supplied_delegation_chain_is_an_invalid_request(tmp_path):
    client = _client(tmp_path, PERMIT)
    handle = _handle(client)
    result = await handle.authorize_action_detailed(
        action="execute",
        resource="search_docs",
        context={"delegation_chain": [{"delegator": 'User::"a"'}]},
    )
    assert (result.decision, result.refusal) == ("deny", REFUSAL_INVALID_REQUEST)
    assert not handle.is_halted()


@pytest.mark.asyncio
async def test_an_unreachable_engine_halts_the_run(tmp_path):
    from watchlight_core import GovernanceUnavailable

    client = _client(tmp_path, PERMIT)

    class Broken:
        def __getattr__(self, name):
            return getattr(engine, name)

        def authorize(self, _request):
            raise RuntimeError("authorize failed: engine down")

    engine = client._engine
    client._engine = Broken()
    handle = _handle(client)
    result = await handle.authorize_action_detailed(action="execute", resource="search_docs")
    assert (result.decision, result.refusal) == ("deny", REFUSAL_UNREACHABLE)
    assert handle.is_halted()
    with pytest.raises(GovernanceUnavailable):
        await handle.authorize_action_detailed(action="execute", resource="search_docs")


@untyped_engine_only
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resource", "context"),
    [
        *((ref, None) for ref in SCHEMA_INVALID_REFERENCES.values()),
        ("search_docs", {"delegation_chain": [{"delegator": 'User::"a"'}]}),
    ],
    ids=[*(f"schema_invalid_{k}" for k in SCHEMA_INVALID_REFERENCES), "delegation_chain"],
)
async def test_on_an_engine_without_typed_errors_a_malformed_request_halts(tmp_path, resource, context):
    # watchlight-engine 0.2.5 raises a plain exception for a request it
    # refuses: no answer, so the call is a Deny with refusal "unreachable"
    # and the run halts. Never an Allow.
    handle = _handle(_client(tmp_path, PERMIT))
    result = await handle.authorize_action_detailed(
        action="execute", resource=resource, context=context
    )
    assert (result.decision, result.refusal) == ("deny", REFUSAL_UNREACHABLE)
    assert handle.is_halted()
