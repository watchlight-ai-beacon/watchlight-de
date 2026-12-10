"""Shared error hierarchy for Watchlight framework plugins.

All plugin errors derive from :class:`WatchlightError`. Two
fail-closed signals every plugin must surface to its caller:

- :class:`AgentNotRegistered` — slug → UUID resolution failed; the
  agent isn't registered with Watchlight. Caller MUST refuse to run.
- :class:`GovernanceUnavailable` — the server didn't accept the session
  create. Caller MUST refuse to run.

These two are the load-bearing fail-closed states; framework-specific
errors should subclass :class:`WatchlightError` directly rather than
overloading the meaning of these.

Two further typed signals cover the sub-agent scope attenuation lane:

- :class:`ScopeAttenuationDenied` — the server rejected a
  the spawn request because ``requested_scope`` exceeded
  ``parent_effective_scope`` along one or more dimensions.
- :class:`RunHandleInvalidated` — the server rejected the spawn because the
  parent's RunHandle has been invalidated (time budget expired, kill
  signal fired, or the parent itself was quarantined).

Both are deliberately typed (not strings) so plugin call sites can
``except`` the exact signal they want to surface to the agent.
"""

from __future__ import annotations

from enum import Enum
from typing import ClassVar, List, Optional


class WatchlightError(Exception):
    """Base class for all Watchlight plugin errors."""


class WatchlightContractError(WatchlightError):
    """Fail-closed signal that a Watchlight SDK contract was violated.

    Raised when the caller invokes an SDK primitive in a state that
    the contract forbids — typically because a required preceding
    step was skipped or a mutually-exclusive argument was supplied.

    Current uses:

    * Calling :meth:`watchlight_core.BaseRunHandle.authorize_action`
      (or ``authorize_action_detailed``) without first entering the
      handle's ``async with`` block. Per the closed-set lineage
      contract, every
      Cedar evaluation MUST attach to an execution whose
      ``execution_started`` was emitted earlier — and the handle's
      ``__aenter__`` is the only place that emission lands by
      default. Calling ``authorize_action`` outside the
      ``async with`` block silently produces a
      ``policy_decision_made`` event with no corresponding
      ``execution_started``, which the dashboard's ``/lineage`` view
      cannot render (the closed-set allowlist gate
      hides the orphan, so the operator sees no audit row at all —
      the worst observability outcome).

    * Calling :meth:`watchlight_core.BaseRunHandle.publish_observation`
      without first entering the handle's ``async with`` block, OR
      with an explicit ``execution_id`` that does NOT match the
      handle's own ``execution_id``. The wire envelope MUST attribute
      every event to the open handle's execution; a divergent value
      would emit an orphan into a different execution's tree.
      Workloads with a genuine cross-execution observation need use
      the dedicated ``publish_observation_for_execution(...)``
      method. There is NO
      ``allow_no_run_handle`` escape hatch on
      ``publish_observation`` — the contract is locked at the
      boundary.

    Following a fail-closed-on-ambiguity discipline (refuse unsafe
    states at the boundary), the SDK raises this error rather than
    emitting a half-attributed event the operator would have to debug after
    the fact. Customers who legitimately need to call
    ``authorize_action`` outside the ``async with`` block (rare —
    typically bootstrap or setup paths) can pass
    ``allow_no_run_handle=True`` to opt out of the guard; the
    docstring on the kwarg carries the strong warning.
    """


class ReservedActionError(WatchlightContractError, ValueError):
    """A tool was given a reserved governance action name as its action.

    The names in :data:`watchlight_core.GOVERNANCE_ACTIONS`
    (``spawn_subagent``, ``open_declared_root``, ``chat``,
    ``invoke_agent_version``) are the decisions a run needs before it can
    declare its intent; the greenfield sample policy leaves them alone. A
    tool decided under one of them would run before the run declares, so
    the name is refused wherever a tool's action is configured, never
    remapped."""

    def __init__(self, action: str, where: str) -> None:
        self.action = action
        self.where = where
        super().__init__(
            f"{where}: {action!r} is a reserved governance action name and "
            f"cannot be a tool's action"
        )


class AgentNotRegistered(WatchlightError):
    """The agent slug isn't registered with Watchlight.

    Caller MUST fail closed — an unknown agent must not get to make
    tool calls. This is not a transient error; do not retry.
    """


#: :attr:`GovernanceHalt.code` of :class:`GovernanceHalt` itself.
GOVERNANCE_HALT = "governance_halt"
#: :attr:`GovernanceHalt.code` of :class:`GovernanceUnavailable`, and the
#: closed reason code (``error_type``) on the ``execution_failed`` event of
#: a run that halted because governance could not be reached.
GOVERNANCE_UNAVAILABLE = "governance_unavailable"


class GovernanceHalt(Exception):
    """The run must stop: governance cannot decide for it.

    The base of every error that ends a run because governance did not
    give a decision. Tell the kinds apart by type, or by :attr:`code`,
    never by the message text. :class:`GovernanceUnavailable` is the one
    the SDK raises.

    A run handle halts its run tree before any of its governed calls
    raises a ``GovernanceHalt``. A framework plugin can also raise a
    subclass of its own (with its own :attr:`code`) outside a run
    handle, for example when it refuses to open a run, so test whether
    a run halted with :meth:`~watchlight_core.BaseRunHandle.is_halted`.

    A policy deny is not a ``GovernanceHalt``, and neither is a refusal
    the server decided (:class:`GovernanceRefused`) or a run refused for
    its missing credential (:class:`RunUncredentialed`): those are
    reported and the run goes on.
    """

    #: A stable, snake_case code for the kind of halt.
    code: ClassVar[Optional[str]] = GOVERNANCE_HALT


class GovernanceUnavailable(GovernanceHalt, WatchlightError):
    """Governance could not be reached, or did not accept the run.

    Raised when the server does not accept the session create, when a
    sub-agent spawn gets no answer from governance, and by
    :meth:`~watchlight_core.BaseRunHandle.ensure_not_halted` and every
    governed call on a run that halted because governance could not be
    reached. :attr:`code` is ``"governance_unavailable"``.

    Caller MUST refuse to proceed: the model takes no further turn and no
    tool runs. This is potentially transient (network hiccup, a server
    restart) but the right behaviour at the plugin layer is still
    fail-closed; let an outer retry layer decide whether to start a new
    run. A halted run stays halted.

    A subclass of :class:`GovernanceHalt` and of :class:`WatchlightError`.
    """

    code: ClassVar[Optional[str]] = GOVERNANCE_UNAVAILABLE


class OtlpConfigurationError(WatchlightError, ValueError):
    """The OpenTelemetry export configuration cannot work.

    Raised when the exporter is built, for example a profile other than
    ``off`` with no endpoint (``WL_OTLP_ENDPOINT``). With the environment
    configuration this is when the Watchlight backend is built, before any
    run starts. A ``ValueError`` too, so a caller that checks
    configuration values sees the usual type. The message never carries a
    header value.
    """


class IntentRefused(WatchlightError, ValueError):
    """An intent the server could not parse or that this SDK will not send.

    Raised before any request goes out when a caller passes an intent that
    is not a typed intent (an objective AND a category the server accepts, an
    optional string justification), or that mixes a caller objective with
    a declared category. Sending nothing in its place would skip the
    server's intent validation (and the approval gates it carries), so the
    action is refused instead. A ``ValueError`` too, so a programmatic
    caller passing a bad argument sees the usual type.
    """


class GovernanceRefused(WatchlightError):
    """The server answered with a definitive refusal (``401`` / ``403``).

    Not an outage: the server decided. Carries the server's typed refusal
    code so a caller can branch on it instead of matching message text:

    - ``status_code`` — the HTTP status.
    - ``error`` / ``reason`` — the snake_case codes the server sent, if any
      (``{"error": "delegation_chain_not_trusted"}``,
      ``{"reason": "..."}``, or ``{"error": {"code": "agent_trust_revoked"}}``).
      Only a bounded snake_case code is kept, never free text from the body.
    - ``code`` — ``reason`` when the server sent one, otherwise ``error``.

    Raised for a refused spawn request and a refused
    constraint-manifest fetch. A refusal is never degraded: it refuses the
    run even when ``WATCHLIGHT_PLAN_GOVERNANCE_MODE=degrade``.

    A subclass of :class:`WatchlightError`, not of
    :class:`GovernanceUnavailable` or :class:`GovernanceHalt`: the server
    answered, so the run tree does not halt. Catch it by its own class
    (or ``WatchlightError``) to refuse on it.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        error: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error = error
        self.reason = reason

    @property
    def code(self) -> Optional[str]:
        """The server's refusal code: ``reason``, else ``error``."""
        return self.reason or self.error


#: The refusal code the server sends when a run is opened without naming an
#: agent and the caller's credential is not bound to one agent.
CREDENTIAL_BINDS_NO_AGENT = "credential_binds_no_agent"


class CredentialBindsNoAgent(GovernanceRefused):
    """A root run was opened without naming an agent, and the credential
    it was opened with is not bound to one agent.

    The server opens a slug-less root run as the agent its caller's verified
    credential is bound to (an agent API key today; an AWS workload role
    mapping once that lands in the server). A credential that binds no
    single agent (a plugin credential shared by a tenant, a service
    credential) gets this refusal: nothing guesses an agent and there is
    no default one. Either name the agent, or use an agent-bound
    credential.

    In the Developer Edition (:class:`~watchlight_core.InProcessClient`)
    there is no credential: the equivalent is the process's configured
    identity (the ``agent=`` argument or ``WATCHLIGHT_AGENT``), and this
    error is raised when neither is set.

    A subclass of :class:`GovernanceRefused`. Not transient; do not retry.
    """

    def __init__(self, message: str, *, status_code: int = 403) -> None:
        super().__init__(
            message, status_code=status_code, error=CREDENTIAL_BINDS_NO_AGENT
        )


#: The refusal codes the server sends for a declared root: Cedar
#: denied ``Action::"open_declared_root"``, or the declaration was malformed
#: or named an id that is not a live root of the caller's tenant.
DECLARED_ROOT_FORBIDDEN = "declared_root_forbidden"
DECLARED_ROOT_INVALID = "declared_root_invalid"
#: Local code: the backend cannot open a declared root, or the server did
#: not confirm that it evaluated the declaration.
DECLARED_ROOT_UNSUPPORTED = "declared_root_unsupported"


class DeclaredRootRefused(GovernanceRefused):
    """A declared root run was not opened.

    ``code`` says why: ``declared_root_forbidden`` (policy denied
    ``Action::"open_declared_root"``), ``declared_root_invalid`` (the
    declaration was refused as given), or ``declared_root_unsupported``
    (this backend cannot open one, or the server answered without
    confirming it evaluated the declaration; any session it opened is
    ended). The agent does not run. Not transient; do not retry.
    """

    def __init__(self, message: str, *, code: str, status_code: int = 403) -> None:
        super().__init__(message, status_code=status_code, error=code)


class NestedRunEscapedError(WatchlightError):
    """An agent run was refused before its first model turn because it
    would open a root outside the governed run it came from.

    A run that resolves to no parent while a governed run is live in the
    process was started from code that lost the run's context (an
    executor, a thread, a fresh ``contextvars.Context``). It is never
    promoted to an independent root. Call the agent from the run (``await``,
    ``iter`` or ``asyncio.to_thread``) so it is spawned as a sub-agent, or
    declare an independent root explicitly where the framework plugin
    offers one.

    ``reason`` is a short code: ``implicit_root_while_run_live``,
    ``declared_root_inside_live_run`` or ``spawn_refused_in_live_tree``.
    """

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class SpawnRefusedRootRunError(NestedRunEscapedError):
    """A declared root was refused for an agent whose sub-agent spawn was
    refused in a governed run tree that is still live. A refused
    child never runs, including as a root of its own."""

    def __init__(self, message: str) -> None:
        super().__init__(message, reason="spawn_refused_in_live_tree")


class RunUncredentialed(WatchlightError):
    """A run without a run credential was refused locally.

    Every call a backend makes for a run carries that run's own
    credential; a run never acts on the shared plugin bearer alone. A
    session the server opened without a run credential is refused when it
    is registered, and no call is sent for a run whose credential is gone.
    A subclass of :class:`WatchlightError`, not of
    :class:`GovernanceUnavailable` or :class:`GovernanceHalt`: the run is
    refused locally and the run tree does not halt. :attr:`code` is
    ``"run_uncredentialed"``.
    """

    code: ClassVar[Optional[str]] = "run_uncredentialed"


class ParentRunUncredentialed(RunUncredentialed):
    """A sub-agent spawn was refused locally: the parent run holds no run
    credential (it never got one, or it was cleared when the run ended or
    was dropped).

    The spawn is authenticated with the parent run's own credential, never
    with the shared tenant bearer, so no request is sent and the child
    never runs. A subclass of :class:`RunUncredentialed`. :attr:`code` is
    ``"parent_run_uncredentialed"``.
    """

    code: ClassVar[Optional[str]] = "parent_run_uncredentialed"


class SidecarRunActive(GovernanceUnavailable):
    """A run was refused locally: another governed run in this process
    still owns the egress sidecar.

    One ``wl-sidecar`` carries one run's egress credential, and every HTTP
    library in the process reaches it through the process-wide
    ``HTTP(S)_PROXY``. Starting a second sidecar would move that run's
    traffic onto the new run's credential, so the new run is refused
    before its sidecar is started, and the running one is left as it is.
    Run concurrent governed runs in separate processes. A subclass of
    :class:`GovernanceUnavailable`, with :attr:`code`
    ``"sidecar_run_active"``.
    """

    code: ClassVar[Optional[str]] = "sidecar_run_active"


class EngineVersionUnsupported(WatchlightError):
    """The installed ``watchlight-engine`` is older than this SDK requires.

    Raised when :class:`~watchlight_core.InProcessClient` is constructed, so
    an engine that lacks the SDK's hardening never answers a decision.
    Nothing falls back to a networked backend or to an allow: the client is
    not built. Upgrade with ``pip install "watchlight-engine>=0.2.5,<0.3"``.

    Not a subclass of :class:`ImportError`, so code that falls back when the
    engine is absent does not also fall back when the engine is too old.
    """

    def __init__(self, *, required: str, found: str) -> None:
        super().__init__(
            f"InProcessClient requires watchlight-engine {required} or later; "
            f"found {found}. Upgrade it with "
            f'`pip install "watchlight-engine>={required},<0.3"`.'
        )
        #: The lowest engine version this SDK accepts, e.g. ``"0.2.5"``.
        self.required: str = required
        #: The version the installed engine reported (``"unknown"`` when it
        #: reported none, or one that could not be read).
        self.found: str = found


class CredentialProbeFailed(WatchlightError):
    """The startup probe (``GET /health`` with credential headers) did
    not return a healthy 200.

    Raised by :meth:`ApdpClient.probe` and (when ``auto_probe=True``,
    the default) by the first authenticated method call after
    construction. Carries the HTTP status code so callers can branch:

    - ``401`` — credential is invalid, missing, expired, or revoked.
    - ``403`` — credential doesn't satisfy the server's required claims.
    - ``404`` — the server isn't running at this URL.
    - ``None`` — transport failure (connection refused, DNS, TLS handshake).

    Follows the design rule that client construction fails on
    misconfiguration rather than silently producing 401s on every
    subsequent call.
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class InsecureChannelError(WatchlightError):
    """The configured server URL would send credentials over an insecure
    channel.

    Plain ``http://`` is rejected for any host that is not loopback
    (``localhost`` / ``127.0.0.1`` / ``::1``). The channel guard runs
    at :class:`ApdpClient` construction so misconfiguration fails
    fast at startup rather than leaking a bearer token over a single
    plaintext request.

    Matches the same rule enforced on the Rust server side.

    Operators who need a non-TLS channel for genuine local-dev /
    sidecar deployments should use ``http://localhost`` (the loopback
    exemption); production-style customer plugins must use
    ``https://``.
    """


# ─── sub-agent scope attenuation typed errors ────────────────


class ScopeViolationDimension(str, Enum):
    """Canonical dimension labels that the strict-subset validator
    stamps on each violation.

    The string values are the wire spelling — the server returns them inside
    the 403 response's ``violations`` array so the Python lane can
    deserialise without an extra mapping table. Parity with the Rust
    enum of the same name is asserted by a cross-lane fixture.

    v1 dimensions:

    - ``allowed_tools`` — tool name not in parent's allowlist.
    - ``allowed_resources`` — resource matcher not in parent's
      allowlist (set-membership via the rendered string form).
    - ``allowed_intents`` — declared intent objective not in parent's
      allowlist (exact-string match).
    - ``max_depth`` — requested depth would exceed
      ``parent_effective.max_depth - 1``.
    - ``time_budget_seconds`` — requested time budget exceeds the
      tenant-configured ceiling OR the parent's remaining budget.
    - ``cross_tenant`` — child's principal record lives in a different
      tenant than the parent.
    - ``parent_handle_invalidated`` — parent's RunHandle is no longer
      valid (a spawn-time race; surfaced as a violation rather than its
      own typed exception when the server folded both signals into one error
      envelope).
    """

    ALLOWED_TOOLS = "allowed_tools"
    ALLOWED_RESOURCES = "allowed_resources"
    ALLOWED_INTENTS = "allowed_intents"
    MAX_DEPTH = "max_depth"
    TIME_BUDGET_SECONDS = "time_budget_seconds"
    CROSS_TENANT = "cross_tenant"
    PARENT_HANDLE_INVALIDATED = "parent_handle_invalidated"

    @classmethod
    def from_wire(cls, value: object) -> "ScopeViolationDimension":
        """Decode a wire string into the enum, falling back to a
        best-effort match when the server grew a new dimension before the
        SDK was updated. Unknown strings raise ``ValueError`` — the
        caller's intent is to surface the violation to the agent, not
        to silently downgrade.
        """
        if isinstance(value, cls):
            return value
        if not isinstance(value, str):
            raise ValueError(
                f"ScopeViolationDimension wire value must be str, "
                f"got {type(value).__name__}"
            )
        for member in cls:
            if member.value == value:
                return member
        # Wire-spelling aliases: the engine/validator emits the shorter
        # ``time_budget`` for what the SDK enum spells ``time_budget_seconds``.
        # Accept both so a time-budget overreach surfaces the typed dimension
        # (not just the ``reason`` string) on the in-process and networked paths.
        if value in _WIRE_ALIASES:
            return _WIRE_ALIASES[value]
        raise ValueError(
            f"unknown ScopeViolationDimension wire value {value!r}; "
            f"the SDK may be older than the server that returned it"
        )


#: Accepted wire spellings that differ from the canonical enum ``value``.
_WIRE_ALIASES = {"time_budget": ScopeViolationDimension.TIME_BUDGET_SECONDS}


class ScopeAttenuationDenied(WatchlightError):
    """The server rejected the spawn request because the requested
    scope exceeded the parent's effective scope along one or more
    dimensions.

    The strict-subset validator returns this when, at spawn
    time, ``requested_scope ⊄ parent_effective_scope``. The
    ``violations`` list carries one
    :class:`ScopeViolationDimension` per offending axis so the agent's
    runtime can render a precise diagnostic — operator-grade detail,
    not a stringly-typed error.

    The corresponding wire shape is the 403 response:

    .. code-block:: json

        {
          "reason": "scope_attenuation_violation",
          "violations": ["allowed_tools", "max_depth"]
        }

    The error message is deliberately concise; the structured
    ``violations`` list is the canonical data carrier. The governing
    invariant is "fail closed + raise anomaly + show in lineage."
    """

    def __init__(
        self,
        reason: str,
        violations: Optional[List[ScopeViolationDimension]] = None,
        *,
        reason_code: Optional[str] = None,
        observed_depth: Optional[int] = None,
        max_delegation_depth: Optional[int] = None,
        message: Optional[str] = None,
    ) -> None:
        # ``reason`` is the stable code; ``message`` an optional sentence
        # for humans (the code when absent).
        super().__init__(message or reason or "scope_attenuation_violation")
        self.reason: str = reason or "scope_attenuation_violation"
        self.violations: List[ScopeViolationDimension] = list(violations or [])
        #: ``"DELEGATION_DEPTH_EXCEEDED"`` when the spawn was refused because the
        #: tree is already at its depth limit (a governance control, not a
        #: widening request); ``None`` for a scope that is not a strict subset.
        self.reason_code: Optional[str] = reason_code
        #: With ``reason_code``: the depth the refused child would have had
        #: (the root agent is depth 0).
        self.observed_depth: Optional[int] = observed_depth
        #: With ``reason_code``: the depth limit in force for the tree.
        self.max_delegation_depth: Optional[int] = max_delegation_depth

    def __repr__(self) -> str:  # pragma: no cover — diagnostic
        return (
            f"ScopeAttenuationDenied(reason={self.reason!r}, "
            f"violations={[v.value for v in self.violations]!r})"
        )


class RunHandleInvalidated(WatchlightError):
    """The server rejected the spawn because the parent's RunHandle is no
    longer valid.

    Surfaces the race condition where the parent's scope was revoked
    between spawn-issuance and spawn-time, AND the kill-signal cascade
    (parent was quarantined; descendants are bagged with it).

    Carries an operator-facing reason string. The SDK does NOT retry —
    a parent whose handle is invalidated cannot delegate; the agent's
    framework MUST surface the failure to the orchestrator and let it
    decide whether to re-establish a parent run.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason or "run_handle_invalidated")
        self.reason: str = reason or "run_handle_invalidated"
