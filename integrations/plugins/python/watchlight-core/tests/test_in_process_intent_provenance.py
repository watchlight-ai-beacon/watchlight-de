"""The in-process engine sets the run's intent provenance on every decision.

``context.execution`` carries ``intent_objective``, ``intent_provenance`` and
``intent_declared`` on every decision, the keys and values the server sets,
so one greenfield policy decides the same on both backends:

- a root run's call that carries a typed intent the engine validated is
  ``declared`` (``intent_declared`` true);
- a call with no intent, or one the engine refused, is ``absent``;
- a sub-agent's call never takes the ``declared`` path (``absent``);
- a caller value for ``execution`` in the context is replaced;
- a call that needs approval is refused as ``approval_unavailable``.
"""

from uuid import uuid4

import pytest

pytest.importorskip("watchlight_engine")

from watchlight_core.greenfield import greenfield_require_declared_policy  # noqa: E402
from watchlight_core.in_process_client import (  # noqa: E402
    InProcessClient,
    _approval_is_the_only_failure,
)
from watchlight_core.results import (  # noqa: E402
    REFUSAL_APPROVAL_UNAVAILABLE,
    REFUSAL_INVALID_REQUEST,
    REFUSAL_POLICY,
    REFUSAL_UNREACHABLE,
    AuthorizeResult,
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


async def _child_run(client):
    session = await client.create_session(agent_id=str(uuid4()))
    request = spawn_subagent_request_to_dict(
        SpawnSubagentRequest(
            parent_agent_id=uuid4(),
            child_agent_id=uuid4(),
            parent_run_handle_id=session.root_run_handle_id,
            child_intent=ChildIntent(category="research", objective="Delegated sub-task"),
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
