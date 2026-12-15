"""Result wrappers for plan validation and preflight checks.

The HTTP wire format for ``/sessions/:id/plan`` and
``/sessions/:id/preflight`` is shared across every framework plugin,
so the result-shape parsing is consolidated here.

Both wrappers tolerate a ``None`` (transport-failure) construction
path via the ``deny_transport_failure`` / ``transport_failure`` class
methods so the calling plugin never has to invent its own
fail-closed sentinel.
"""

from typing import Any, Dict, List, Optional

#: ``AuthorizeResult.refusal`` for a Deny the server's policy decided.
REFUSAL_POLICY = "policy"
#: ``AuthorizeResult.refusal`` for a fail-closed Deny: no decision was
#: made (the server or connector could not be reached, timed out, or gave
#: an answer that could not be read).
REFUSAL_UNREACHABLE = "unreachable"
#: ``AuthorizeResult.refusal`` for a request refused before any evaluation
#: (an unknown, ended or uncredentialed run; a malformed intent).
REFUSAL_INVALID_REQUEST = "invalid_request"
#: ``AuthorizeResult.refusal`` for a Deny of a call that needs human
#: approval where no one can approve it: the in-process engine has no
#: approver, so a call a networked policy service would hold for approval
#: (``needs_approval``) is refused.
REFUSAL_APPROVAL_UNAVAILABLE = "approval_unavailable"

#: The server's stable codes for an agent it refuses to run. A refusal with
#: one of these codes is a policy refusal on every backend.
TRUST_REFUSAL_CODES = frozenset({"agent_trust_revoked", "agent_quarantined", "agent_unverified"})
_REFUSALS = frozenset(
    {REFUSAL_POLICY, REFUSAL_UNREACHABLE, REFUSAL_INVALID_REQUEST, REFUSAL_APPROVAL_UNAVAILABLE}
)


# The Denies a backend builds itself are marked by their TYPE, never by
# their text: a server's JSON body is a plain ``dict`` and can never be
# one of these, so a body cannot claim a cause.
class _MarkedDeny(dict):
    refusal: Optional[str] = None


class _UnreachableDeny(_MarkedDeny):
    """No decision was made: the server or connector could not be reached,
    timed out, or gave an answer that could not be read."""

    refusal = REFUSAL_UNREACHABLE


class _InvalidRequestDeny(_MarkedDeny):
    """Refused before any evaluation: an unknown, ended or uncredentialed
    run."""

    refusal = REFUSAL_INVALID_REQUEST


class _PolicyDeny(_MarkedDeny):
    """A governance or trust refusal core knows by its typed code."""

    refusal = REFUSAL_POLICY


class _ApprovalUnavailableDeny(_MarkedDeny):
    """The call needs human approval and no one can approve it."""

    refusal = REFUSAL_APPROVAL_UNAVAILABLE


class _UnknownCauseDeny(_MarkedDeny):
    """A refusal whose typed code core does not know: the cause is not
    stated (``refusal`` None)."""

    refusal = None


_MARKED_DENIES = (
    _UnreachableDeny,
    _InvalidRequestDeny,
    _PolicyDeny,
    _ApprovalUnavailableDeny,
    _UnknownCauseDeny,
)


def unreachable_deny(reason: str) -> Dict[str, Any]:
    """A fail-closed ``{"decision": "Deny", "reason": reason}`` that
    :meth:`AuthorizeResult.from_apdp` reads as ``refusal="unreachable"``."""
    return _UnreachableDeny(decision="Deny", reason=reason)


def invalid_request_deny(reason: str, **extra: Any) -> Dict[str, Any]:
    """A Deny refused before any evaluation, read as
    ``refusal="invalid_request"``."""
    return _InvalidRequestDeny(decision="Deny", reason=reason, **extra)


def policy_deny(reason: str) -> Dict[str, Any]:
    """A Deny for a governance or trust code core knows, read as
    ``refusal="policy"``."""
    return _PolicyDeny(decision="Deny", reason=reason)


def approval_unavailable_deny(reason: str, **extra: Any) -> Dict[str, Any]:
    """A Deny of a call that needs human approval where no one can approve
    it, read as ``refusal="approval_unavailable"``."""
    return _ApprovalUnavailableDeny(decision="Deny", reason=reason, **extra)


def unknown_cause_deny(reason: str) -> Dict[str, Any]:
    """A Deny whose cause core cannot state, read as ``refusal=None``."""
    return _UnknownCauseDeny(decision="Deny", reason=reason)


def refusal_of(payload: Any) -> Optional[str]:
    """The refusal a backend's own Deny carries by its type; ``policy``
    for any other (a server answer). Never read from the payload's text or
    fields."""
    if type(payload) in _MARKED_DENIES:
        return type(payload).refusal
    return REFUSAL_POLICY


class PlanResult:
    """Outcome of ``ApdpClient.submit_plan``.

    Mirrors the server ``PlanValidationResult`` shape with helper
    predicates so the caller can branch cleanly:
    ``if result.is_allow(): ...``.

    Defensive against three legacy / drift shapes the server has emitted
    over the life of the validator:

    - ``decision`` as a typed dict ``{"decision": "allow", ...}`` (current)
    - ``decision`` as a bare string ``"allow"`` (a very early server)
    - missing ``violations``/``escalations`` (early validators)
    """

    def __init__(self, validation: Dict[str, Any]):
        self.raw: Dict[str, Any] = validation
        decision_block = validation.get("decision") or {}
        if isinstance(decision_block, dict):
            self.decision: str = (decision_block.get("decision") or "").lower()
            self.modified_plan: List[Dict[str, Any]] = (
                decision_block.get("modified_plan") or []
            )
            self.modifications: List[Dict[str, Any]] = (
                decision_block.get("modifications") or []
            )
        else:
            # Defensive: legacy shape where decision is a bare string.
            self.decision = str(decision_block).lower()
            self.modified_plan = []
            self.modifications = []
        self.violations: List[Dict[str, Any]] = validation.get("violations") or []
        self.escalations: List[Dict[str, Any]] = validation.get("escalations") or []
        self.plan_hash: Optional[str] = validation.get("plan_hash")

    def is_allow(self) -> bool:
        return self.decision == "allow"

    def is_modify(self) -> bool:
        return self.decision == "modify"

    def is_deny(self) -> bool:
        return self.decision == "deny"

    @classmethod
    def deny_transport_failure(cls) -> "PlanResult":
        """Synthetic Deny when the server is unreachable.

        Forces fail-closed behaviour in the caller without conflating
        it with a policy-driven Deny. Carries a single violation with
        ``code: apdp_unreachable`` so plugin code can distinguish
        transport failure from a policy decision.
        """
        return cls(
            {
                "decision": {"decision": "deny"},
                "violations": [
                    {
                        "rule_family": "transport",
                        "code": "apdp_unreachable",
                        "message": (
                            "The server did not respond to plan submission. "
                            "Treating as Deny per fail-closed semantics."
                        ),
                    }
                ],
                "escalations": [],
                "plan_hash": None,
            }
        )


def authorize_response_problem(body: Any) -> Optional[str]:
    """Why an authorize answer cannot be trusted as a decision, or ``None``.

    The server answers with an object whose ``decision`` is a string, whose
    ``details`` (when present) is an object, whose ``reason`` (when present)
    is a string, and which never carries ``error`` next to a decision. An
    answer that breaks any of these was truncated, rewritten in transit or
    produced by a broken backend; it is refused (a Deny), never read as the
    decision it appears to name.
    """
    if not isinstance(body, dict):
        return f"the answer is a {type(body).__name__}, not an object"
    if not isinstance(body.get("decision"), str):
        return "the answer carries no decision string"
    details = body.get("details")
    if details is not None and not isinstance(details, dict):
        return "the answer's details are not an object"
    reason = body.get("reason")
    if reason is not None and not isinstance(reason, str):
        return "the answer's reason is not a string"
    if body.get("error") is not None:
        return "the answer reports an error alongside its decision"
    return None


class AuthorizeResult:
    """Rich-result variant of a server authorize call.

    ``BaseRunHandle.authorize_action`` collapses the server's response to a
    bool for backwards compat. ``authorize_action_detailed`` returns
    this object so callers can branch on three distinct outcomes:

    * ``allow``       — proceed with the action.
    * ``deny``        — halt; ``reason`` carries the policy id or
                        validation message.
    * ``needs_approval`` — the server signalled escalation_required + minted
                        an approval_request_id. The caller's framework
                        chooses how to pause: LangGraph plugins use
                        :func:`langgraph.types.interrupt`; ADK plugins
                        surface a HumanApprovalRequired exception;
                        bare CLI scripts can poll
                        ``GET /approvals/:id`` until the operator
                        decides, then retry with
                        ``intent.approval_token = approval_request_id``.

    Security model — the ``approval_request_id`` is the secret used
    to satisfy the server's intent-approval gate on retry. Treat it like a
    bearer credential: never log it at info; never include it in
    error messages surfaced to untrusted callers. The approval is
    single-use and bound to the request it was minted for; the server
    does not expire it on a TTL, so do not keep it longer than the
    retry needs.

    ``refusal`` says why a Deny happened, from a closed set:

    * ``policy``: a decision denied it (a server answer that parses as a
      decision, an in-process governance check, or a governance or trust
      refusal code core knows);
    * ``unreachable``: a fail-closed Deny, no decision was made (transport
      failure, timeout, an unreadable answer, an HTTP error with no code);
    * ``invalid_request``: refused before any evaluation (an unknown, ended
      or uncredentialed run, a malformed intent, an invalid execution id,
      or a request the connector protocol rejects);
    * ``approval_unavailable``: the call needs human approval and no one can
      approve it (the in-process engine, where a networked policy service
      would answer ``needs_approval``);
    * ``None``: on Allow and ``needs_approval``, and on a Deny whose cause
      core cannot state (a refusal code it does not know).

    It comes from the code path or a typed code, never from reason text.
    """

    __slots__ = ("decision", "reason", "approval_request_id", "escalation_required", "refusal")

    def __init__(
        self,
        decision: str,
        reason: str = "",
        approval_request_id: Optional[str] = None,
        escalation_required: bool = False,
        refusal: Optional[str] = None,
    ):
        # Decision is canonicalized to one of the three states; any
        # unknown response from the server fails closed to ``deny`` rather
        # than passing through a string we never tested against.
        canonical = decision.lower()
        if canonical not in ("allow", "deny", "needs_approval"):
            canonical = "deny"
        self.decision: str = canonical
        self.reason: str = reason
        self.approval_request_id: Optional[str] = approval_request_id
        self.escalation_required: bool = escalation_required
        # Only a Deny has a refusal, and only one of the closed set.
        self.refusal: Optional[str] = (
            refusal
            if canonical == "deny" and type(refusal) is str and refusal in _REFUSALS
            else None
        )

    @classmethod
    def from_apdp(cls, payload: Dict[str, Any]) -> "AuthorizeResult":
        """Build from the JSON response of ``ApdpClient.authorize``.

        The server surfaces ``escalation_required`` and the freshly-minted
        ``approval_request_id`` inside ``response.details`` when the
        intent-validator says approval is needed (see
        the server's request evaluation). We pluck both
        here and synthesize the ``needs_approval`` decision so the
        caller doesn't have to introspect the JSON shape.

        ``refusal`` is ``unreachable`` when the backend built the Deny
        itself because it got no decision (:func:`unreachable_deny`), and
        ``policy`` for any other Deny.
        """
        decision_str = (payload.get("decision") or "").lower()
        reason = payload.get("reason") or ""
        details = payload.get("details") or {}
        escalation_required = bool(details.get("escalation_required"))
        approval_request_id = details.get("approval_request_id")

        # An approval-request response from the server is technically a
        # Deny, but distinguishing "deny — needs approval" from
        # "deny — policy forbids" is the whole point of this type.
        if decision_str == "deny" and escalation_required and approval_request_id:
            return cls(
                "needs_approval",
                reason=reason,
                approval_request_id=approval_request_id,
                escalation_required=True,
            )
        return cls(
            decision_str,
            reason=reason,
            approval_request_id=approval_request_id if isinstance(approval_request_id, str) else None,
            escalation_required=escalation_required,
            refusal=refusal_of(payload),
        )

    @classmethod
    def deny_transport_failure(cls) -> "AuthorizeResult":
        """Fail-closed when the server is unreachable / returns malformed."""
        return cls(
            "deny",
            reason="server unreachable — authorize defaulted to deny",
            refusal=REFUSAL_UNREACHABLE,
        )

    def is_allow(self) -> bool:
        return self.decision == "allow"

    def is_deny(self) -> bool:
        return self.decision == "deny"

    def needs_approval(self) -> bool:
        return self.decision == "needs_approval"


class PreflightResult:
    """Outcome of ``ApdpClient.preflight_step``.

    Read-only check (does not consume budget or write to audit). Used
    by plugin code to surface diagnostics before invoking a tool.
    """

    def __init__(self, preflight: Dict[str, Any]):
        self.allowed: bool = bool(preflight.get("allowed", False))
        self.reason: str = preflight.get("explanation") or preflight.get("reason_code") or ""
        self.escalation_required: bool = preflight.get("escalation_required") is not None

    @classmethod
    def transport_failure(cls) -> "PreflightResult":
        """Synthetic deny when the server is unreachable. Same fail-closed
        semantics as :meth:`PlanResult.deny_transport_failure` — the
        caller sees a deterministic ``allowed=False`` rather than
        having to handle a separate transport-failure sentinel.
        """
        r = cls.__new__(cls)
        r.allowed = False
        r.reason = "server unreachable — preflight defaulted to deny"
        r.escalation_required = False
        return r
