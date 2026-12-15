"""WatchlightBedrockPlugin — governance for AWS Bedrock Agents.

Bedrock Agents integrate with Watchlight at two surfaces:

1. **Orchestrator-side** — wherever your code calls
   ``bedrock-agent-runtime.invoke_agent(...)``. You open a governed run
   with ``plugin.start_run(agent_slug)`` *before* invoking, and close
   it in a ``finally`` block. The returned :class:`RunHandle` provides
   ``submit_plan`` / ``preflight_step`` / ``authorize_action`` plus the
   Bedrock-specific :meth:`RunHandle.bedrock_agent_runtime` wrapper,
   the only supported way to call ``invoke_agent``: it authorizes the
   agent's hosted capabilities before the call and adds the Watchlight
   session attributes the action-group Lambdas read.

2. **Lambda action-group** — Bedrock orchestrates internally and calls
   out to your action-group Lambdas for tool execution. Wrap the
   Lambda handler with :func:`watchlight_bedrock_action` to get a
   Watchlight decision on every Bedrock-initiated tool call. The
   decorator parses the Bedrock event envelope, maps it to an
   authorization request, and short-circuits with a properly-shaped
   Bedrock refusal response when policy denies.

Why two surfaces, not one: Bedrock's planning happens server-side and
is opaque (no plan handed to plugins). The orchestrator side gives us
session lifecycle and any plan we *do* have visibility into; the
Lambda side gives us authoritative per-action enforcement at the only
place customer code runs. Together they're equivalent in policy reach
to the ADK and LangGraph plugins, just split across two AWS-native
boundaries.

Shared HTTP client + result wrappers + plan normaliser + lifecycle
base class all live in :mod:`watchlight_core`. This module owns only
the Bedrock-specific surface: the plugin class with its
``bedrock_agent_runtime`` wrapper, the Lambda action-group
decorator, the Bedrock event parser, and the Bedrock-shaped deny
response builder.
"""

import asyncio
import concurrent.futures
import functools
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from watchlight_core.backend import RunRef, SessionInfo, egress_binding_for
from watchlight_core import (
    truncate_intent_objective,
    AgentNotRegistered,
    ApdpClient,
    application_id_from_env,
    resolve_application_id,
    BaseRunHandle,
    GovernanceRefused,
    GovernanceTelemetry,
    GovernanceUnavailable,
    IntentProvenance,
    PlanResult,
    PreflightResult,
    RunUncredentialed,
    WatchlightError,
    get_logger,
    governance_mode,
    require_manifest,
    resolve_intent_enforcement_mode,
    should_inject_synthetic_tool,
    load_default_credential,
    wire_intent,
)

from .synthetic_intent_tool import (
    build_synthetic_action_group_schema,
    clear_session_declared_intent,
    get_session_declared_intent,
    handle_synthetic_bedrock_invocation,
    is_synthetic_bedrock_event,
)
from .agent_runtime import install_unwrapped_call_guard
from .traces import translate_bedrock_trace

logger = get_logger("watchlight_bedrock")


# ─── intent_objective extraction helpers ─────────────────────────────


# Tag stamped on the ``execution_started`` event's ``metadata.source``
# field so audit replay can distinguish plugin-derived intent from
# customer-declared intent without re-parsing the payload. Mirrors the
# convention used by ``_QUARANTINE_PROVENANCE_TAG`` in watchlight_core's
# BaseRunHandle.
_INTENT_PROVENANCE_TAG = "watchlight_bedrock.plugin.intent_extraction"


def _normalize_intent_objective(text: Optional[str]) -> Optional[str]:
    """Normalise an objective exactly as every other Watchlight path does:
    :func:`watchlight_core.truncate_intent_objective`.

    Whitespace runs (spaces, tabs, newlines) collapse to one space, the
    ends are stripped, and the result is cut to
    :data:`watchlight_core.INTENT_OBJECTIVE_MAX_BYTES` UTF-8 bytes on a
    character boundary, then stripped again. ``None``, a value that is not
    a string, and a string that is empty once collapsed return ``None``,
    which the caller maps to :attr:`IntentProvenance.ABSENT`.
    """
    return truncate_intent_objective(text)


def _check_intent_objective(
    intent_objective: Any, intent_provenance: Any
) -> Optional[IntentProvenance]:
    """Refuse an ``intent_objective`` / ``intent_provenance`` pair passed to
    ``start_run`` that cannot be recorded as given, before anything is
    sent, and return the provenance as an :class:`IntentProvenance`.

    - ``intent_provenance`` that is not ``None``, an
      :class:`IntentProvenance` or its wire value raises :class:`TypeError`.
    - ``intent_objective`` that is not ``None`` and not a string raises
      :class:`TypeError`.
    - With :attr:`IntentProvenance.DECLARED`, an objective that is ``None``
      or empty once normalised raises :class:`ValueError`: a declared
      provenance is never recorded without its objective.
    - With :attr:`IntentProvenance.ABSENT`, a non-empty objective raises
      :class:`ValueError`: an objective is never recorded as having no
      source.

    Otherwise ``None`` declares no objective, and an extracted objective
    that is blank records none: an empty prompt has no objective."""
    provenance: Optional[IntentProvenance] = None
    if intent_provenance is not None:
        try:
            provenance = IntentProvenance(intent_provenance)
        except (ValueError, TypeError):
            raise TypeError(
                "intent_provenance must be an IntentProvenance or None"
            ) from None
    if intent_objective is None:
        if provenance == IntentProvenance.DECLARED:
            raise ValueError(
                "intent_objective is required when intent_provenance is "
                "DECLARED; pass a non-empty objective, or leave both out"
            )
        return provenance
    if not isinstance(intent_objective, str):
        raise TypeError(
            "intent_objective must be a string or None (got "
            f"{type(intent_objective).__name__})"
        )
    normalised = _normalize_intent_objective(intent_objective)
    if provenance == IntentProvenance.DECLARED and normalised is None:
        raise ValueError(
            "intent_objective must be a non-empty string when "
            "intent_provenance is DECLARED; pass None to declare no objective"
        )
    if provenance == IntentProvenance.ABSENT and normalised is not None:
        raise ValueError(
            "intent_objective must be None or blank when intent_provenance "
            "is ABSENT; pass the provenance the objective came from"
        )
    return provenance


def _resolve_intent_provenance(
    normalized_objective: Optional[str],
    explicit_provenance: Optional[IntentProvenance],
) -> IntentProvenance:
    """Pick the :class:`IntentProvenance` enum to emit on
    ``execution_started``.

    A provenance above ``absent`` is recorded only with an objective
    (the invariant of
    :class:`watchlight_core.events_schema.ExecutionStartedPayload`, read
    in both directions). ``start_run`` has already refused ``DECLARED``
    without an objective and ``ABSENT`` with one
    (:func:`_check_intent_objective`).

    1. No objective → :attr:`IntentProvenance.ABSENT`, whatever was
       passed: a ``PLUGIN_DERIVED`` or ``PROXY_INFERRED`` stamp with no
       objective would read as intent where there is none.
    2. An objective and an explicit provenance → that provenance, so the
       orchestrator-side path stamps ``DECLARED`` directly.
    3. An objective and no provenance →
       :attr:`IntentProvenance.PLUGIN_DERIVED`. This is the Lambda
       decorator's case: the plugin extracted the prompt from
       ``event["inputText"]``.
    """
    if not normalized_objective:
        return IntentProvenance.ABSENT
    if explicit_provenance is not None:
        return explicit_provenance
    return IntentProvenance.PLUGIN_DERIVED


async def _emit_execution_started_event(
    *,
    plugin: "WatchlightBedrockPlugin",
    agent_uuid: str,
    session_id: str,
    execution_id: Optional[str],
    run: Optional[RunRef],
    intent_objective: Optional[str],
    intent_provenance: IntentProvenance,
) -> None:
    """Publish an ``execution_started`` canonical event carrying the
    intent fields.

    The payload follows
    :class:`watchlight_core.events_schema.ExecutionStartedPayload`.
    The plugin only emits this event when intent context is present
    (provenance != ABSENT OR an objective was set); a session without
    intent publishes no such event.

    Best-effort: a transport failure is logged at debug and
    never raises. Observability MUST NOT break the customer's
    session-open path.
    """
    # Skip the emission entirely on the no-intent case. Sessions
    # without intent emit no ``execution_started`` from this plugin, so
    # holding that silent posture for ABSENT-with-no-objective keeps
    # the audit log free of an empty-intent stream when the customer
    # opted out of intent propagation.
    if intent_objective is None and intent_provenance == IntentProvenance.ABSENT:
        return

    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    payload: Dict[str, Any] = {
        "principal": {"principal_type": "agent", "id": agent_uuid},
        # ROOT emitter — depth 0 by definition, NOT a hardcoded sub-agent
        # value. This is the sole ``execution_started`` this plugin emits,
        # fired once at session-open for the top-level Bedrock agent (the
        # Lambda action-group entry). Bedrock collaborator sub-agents are
        # native to Bedrock's multi-agent orchestration; they are not
        # routed through the governed ``spawn_subagent`` chokepoint, so
        # they never flow through this path and no sub-agent depth is ever
        # a literal here.
        "depth": 0,
    }
    if intent_objective is not None:
        payload["intent_objective"] = intent_objective
    # Always stamp the provenance enum on the wire so Cedar reads a
    # typed value rather than relying on the legacy null-as-absent
    # convention. The string form of the enum is the wire value
    # (snake_case per :class:`IntentProvenance`).
    payload["intent_provenance"] = intent_provenance.value

    # Use the execution id the server issued at session create, and
    # publish under the run, so the event carries the id of the run it
    # is published under.
    event: Dict[str, Any] = {
        "event_id": f"evt_{uuid.uuid4()}",
        "event_type": "execution_started",
        "timestamp": timestamp,
        "execution_id": execution_id or f"exec_{uuid.uuid4()}",
        "agent_id": agent_uuid,
        "session_id": session_id,
        "tenant_id": getattr(plugin, "tenant_id", None),
        "metadata": {"source": _INTENT_PROVENANCE_TAG},
        "payload": payload,
    }
    try:
        await plugin.apdp.publish_events(run, [event])
    except Exception:  # noqa: BLE001 — observability is best-effort
        logger.debug(
            "execution_started event emission failed (intent_provenance=%s)",
            intent_provenance.value,
            exc_info=True,
        )


# ─── Plugin ──────────────────────────────────────────────────────────


class WatchlightBedrockPlugin(GovernanceTelemetry):
    """Governance plugin for AWS Bedrock Agents.

    Usage (orchestrator side)::

        wl = WatchlightBedrockPlugin(apdp_url="https://watchlight.example.com")

        async def run_research(question: str) -> dict:
            async with await wl.start_run("research-analyst") as handle:
                if outline:
                    result = await handle.submit_plan(outline)
                    if result.is_deny():
                        raise PermissionError(result.violations)

                agents = handle.bedrock_agent_runtime(
                    boto3.client("bedrock-agent-runtime"),
                    agent_client=boto3.client("bedrock-agent"),
                )
                response = await agents.invoke_agent(
                    agentId=...,
                    agentAliasId=...,
                    sessionId=handle.session_id,
                    inputText=question,
                )
                return _consume(response)

    Args:
        apdp_url: Watchlight server URL (default ``http://localhost:8081``).
        tenant_id: Multi-tenant scope identifier.
        apdp_api_key: Optional API key for the server.
        log_decisions: Log Allow/Deny decisions to stdout.
        otlp_exporter: Optional OTLP exporter for customer observability.
        connect_proxy_url: Watchlight proxy URL for the CONNECT sidecar.
            ``None`` disables.
        intent_enforcement_mode: Operator opt-in for greenfield
            intent enforcement. When ``"greenfield"`` (or env
            ``WATCHLIGHT_INTENT_ENFORCEMENT_MODE=greenfield``), the
            plugin surfaces :meth:`synthetic_action_group_schema` for
            the operator to add the Watchlight-managed action group to
            the Bedrock Agent at setup time (one-line IaC opt-in —
            Bedrock's tool surface is server-side and cannot be
            runtime-mutated). The Lambda decorator then handles calls
            to the synthetic action group itself, without an
            authorization request. Brownfield (the default) keeps the
            Bedrock Agent surface untouched.
    """

    #: The plugin gates provider-hosted tools before every model call
    #: (``bedrock_runtime``) and every agent invocation
    #: (``bedrock_agent_runtime``). Conformance invariant 19.
    supports_hosted_tools = True
    hosted_tool_provider = "bedrock"

    def __init__(
        self,
        apdp_url: str = "http://localhost:8081",
        tenant_id: Optional[str] = None,
        apdp_api_key: Optional[str] = None,
        log_decisions: bool = True,
        otlp_exporter: Optional[Any] = None,
        connect_proxy_url: Optional[str] = None,
        intent_enforcement_mode: Optional[str] = None,
        application_id: Optional[str] = None,
    ):
        # GovernanceTelemetry.__init__ initialises the seven last_* attrs.
        super().__init__()
        # A bedrock-agent-runtime client nobody wrapped is refused too:
        # agent, flow, model and retrieval operations go through only when
        # bedrock_agent_runtime() makes them.
        install_unwrapped_call_guard()
        # With no key, load the default Watchlight credential. A
        # configured credential that cannot be loaded raises here; with
        # nothing configured the client runs unauthenticated and the server
        # refuses it.
        credential = load_default_credential("watchlight_bedrock") if apdp_api_key is None else None
        if credential is not None:
            self.apdp = ApdpClient(apdp_url, credential=credential)
        else:
            self.apdp = ApdpClient(apdp_url, api_key=apdp_api_key)
        self.tenant_id = tenant_id
        self.log_decisions = log_decisions
        # Optional OTLP exporter — opt-in customer observability.
        # Bedrock-flavoured `RunHandle.publish_trace()` reads this off
        # the plugin and routes translated events through it after the
        # events are published.
        self.otlp = otlp_exporter
        # Watchlight proxy CONNECT mode. When set AND the server issues
        # a proxy token for the session, the plugin auto-installs the
        # local sidecar CONNECT proxy in `start_run`. From that point
        # on, EVERY Python HTTP library that honors `HTTPS_PROXY` —
        # including boto3 (via botocore via urllib3), requests, and
        # httpx — auto-routes its outbound HTTPS through the Watchlight
        # proxy with `Proxy-Authorization: Bearer <token>`. **Zero customer
        # agent-code touches.** Env-var fallback: `WATCHLIGHT_PROXY_URL`.
        # `None` (default): CONNECT mode OFF; outbound HTTPS goes
        # direct, same posture as before.
        import os as _os
        self.connect_proxy_url = connect_proxy_url or _os.getenv(
            "WATCHLIGHT_PROXY_URL"
        )
        # AI application attribution. The application every run
        # opened by this plugin belongs to; forwarded on session create
        # so the server binds it to the run credential. Explicit
        # configuration only — never inferred from prompts or names.
        # ``start_run(application_id=...)`` overrides per run. Env
        # fallback: ``WATCHLIGHT_APPLICATION_ID``. ``None`` / empty /
        # whitespace ⇒ unset, the field is not sent. A non-UUID raises
        # ``ValueError`` here (client-side format check only — the
        # server decides membership).
        self.application_id = (
            resolve_application_id(application_id) or application_id_from_env()
        )
        # Kill-signal registry. Defaults ON: in-process cancellation
        # is free until an interceptor registers a request, whereas
        # leaving it unwired makes the BaseRunHandle quarantine
        # transition a SILENT no-op. Proxy-side hard-kill escalation
        # stays opt-in — assign a registry built with
        # ``httpx_hard_kill_escalator`` to enable it. Set to ``None``
        # to disable interruption entirely.
        from watchlight_core import default_kill_signal_registry

        self.kill_signal_registry = default_kill_signal_registry()

        # Intent-enforcement mode resolution. Reads the
        # constructor kwarg first, then the
        # ``WATCHLIGHT_INTENT_ENFORCEMENT_MODE`` env var, then falls
        # back to the locked ``"brownfield"`` default. Resolved ONCE
        # at construction so the synthetic-action-group decision is
        # stable across the plugin's lifetime; operators don't get to
        # flip modes mid-run.
        #
        # Bedrock's tool surface is server-side (configured on the
        # Bedrock Agent resource via AWS), not in-process. The plugin
        # exposes ``synthetic_action_group_schema()`` for operators to
        # consume at agent setup time — a one-line opt-in that Bedrock's
        # server-side tool model requires.
        self.intent_enforcement_mode = resolve_intent_enforcement_mode(
            explicit=intent_enforcement_mode
        )

    # ─── synthetic action-group surface ──────────────────────────────

    def synthetic_action_group_schema(self) -> Optional[Dict[str, Any]]:
        """Return the AWS-shape dict the operator splats into
        ``bedrock-agent.create_agent_action_group(...)`` to wire the
        synthetic ``watchlight.declare_intent`` tool onto a Bedrock
        Agent.

        Returns ``None`` in brownfield mode — the operator's IaC can
        use the truthy-check to skip the action-group creation
        entirely when the deployment defaults to brownfield. In
        greenfield mode the dict carries:

        - ``actionGroupName`` — :data:`SYNTHETIC_ACTION_GROUP_NAME`
          (``"watchlight_intent"``)
        - ``description`` — operator-facing description
        - ``functionSchema`` — exactly one function (``declare_intent``)
          carrying the canonical
          :data:`watchlight_core.WATCHLIGHT_DECLARE_INTENT_TOOL`
          shape
        - ``actionGroupState`` — ``"ENABLED"``

        This is the **one-line opt-in** that lets Bedrock surface the
        synthetic tool to the LLM. Bedrock's tool surface is
        server-side (configured on the Bedrock Agent resource), so the
        plugin cannot mutate it at runtime; the operator wires the
        action group ONCE at agent setup time (IaC / boto3 /
        CloudFormation / Terraform). From that point on, ZERO customer
        agent-code touches — the plugin's
        :func:`watchlight_bedrock_action` decorator detects calls to
        the synthetic action group via
        :func:`is_synthetic_bedrock_event` and processes them inline
        (the synthetic-tool carve-out).

        Honest architectural note: this is a partial zero-touch — the
        operator's first-time setup needs one line of IaC. Bedrock's
        structural model does not support runtime action-group
        injection.
        """
        return build_synthetic_action_group_schema(
            mode=self.intent_enforcement_mode
        )

    async def start_run(
        self,
        agent_slug: str,
        goal_id: Optional[str] = None,
        max_actions: Optional[int] = None,
        ttl_seconds: int = 3600,
        intent_objective: Optional[str] = None,
        intent_provenance: Optional[IntentProvenance] = None,
        application_id: Optional[str] = None,
    ) -> "RunHandle":
        """Open a governed run for the named agent.

        Resolves the slug to the agent's UUID, opens a session and
        fetches the constraint manifest. Returns a
        :class:`RunHandle` carrying the Bedrock session-attributes
        helper.

        ``application_id``: the AI application this run belongs to.
        The server checks the agent is a member of it and refuses
        the session otherwise; an agent in exactly one application needs
        nothing here. Defaults to the plugin-level ``application_id``
        (constructor kwarg, else ``WATCHLIGHT_APPLICATION_ID``). The
        application is bound to the run credential and to every
        sub-agent the run spawns.

        Fail-closed:
          - Unknown slug → raises :class:`AgentNotRegistered`
          - Server unreachable → raises :class:`GovernanceUnavailable`

        **intent_objective propagation**: when the caller
        passes a non-empty ``intent_objective``, the plugin emits an
        ``execution_started`` canonical event carrying the truncated
        objective and the :class:`IntentProvenance` enum. ``None``
        ``intent_provenance`` is inferred:

        - non-empty ``intent_objective`` →
          :attr:`IntentProvenance.PLUGIN_DERIVED` (the
          :func:`watchlight_bedrock_action` Lambda decorator passes
          extracted ``event["inputText"]`` here; customer code that
          wants to declare intent explicitly should pass
          :attr:`IntentProvenance.DECLARED`).
        - ``None`` / empty ``intent_objective`` →
          :attr:`IntentProvenance.ABSENT`, whatever provenance was
          passed: a provenance is recorded only with an objective.

        An ``intent_objective`` that is not ``None`` must be a string,
        and ``intent_provenance`` must be ``None``, an
        :class:`IntentProvenance` or its wire value (anything else
        raises :class:`TypeError`). With
        ``intent_provenance=IntentProvenance.DECLARED`` the objective
        must be a non-empty string once normalised: ``None``, ``""`` or
        a whitespace-only string raises :class:`ValueError`. With
        ``IntentProvenance.ABSENT``, a non-empty objective raises
        :class:`ValueError`. All of these are raised before the agent is
        resolved or a session is opened, so nothing is sent. The objective is normalised as
        :func:`watchlight_core.truncate_intent_objective` does it:
        whitespace runs collapse to one space, then it is cut to 256
        UTF-8 bytes.

        Event emission is best-effort: a transport failure on
        the ``execution_started`` publish is logged at debug and
        swallowed; the session itself remains live.
        """
        # A declared objective that cannot be recorded is refused before
        # anything is sent; ``None`` declares none.
        intent_provenance = _check_intent_objective(intent_objective, intent_provenance)

        # Reset per-run telemetry.
        self._reset_telemetry()

        resolved = await self.apdp.resolve_agent(agent_slug)
        if resolved is None:
            raise AgentNotRegistered(
                f"Agent '{agent_slug}' is not registered with Watchlight. "
                f"Register the agent before invoking it."
            )
        agent_uuid = resolved["id"]

        # Empty / whitespace ⇒ unset (the plugin default applies); a
        # non-UUID raises before any session is opened.
        app_id = resolve_application_id(application_id) or self.application_id
        session = await self.apdp.create_session(
            agent_id=agent_uuid,
            goal_id=goal_id,
            max_actions=max_actions,
            ttl_seconds=ttl_seconds,
            metadata={"framework": "aws_bedrock", "tenant_id": self.tenant_id},
            # Only when set, so an older watchlight-agent-sdk still works.
            **({"application_id": app_id} if app_id is not None else {}),
        )
        if session is None:
            raise GovernanceUnavailable(
                "The server did not accept the session create. Check that "
                "the server is reachable and the data plane is configured."
            )
        session_id = session.session_id
        # Server-minted ROOT run-handle id, if the server minted one for
        # this root run. Presented on every authorize so runtime
        # Attenuate applies to the root run; ``None`` from an older
        # server → prior behaviour (client-minted id, never presented).
        root_run_handle_id = session.root_run_handle_id

        # Everything after the session create fails closed: if the run
        # cannot be set up completely (missing manifest, egress that
        # cannot be governed, or any other error, including
        # cancellation), the session it opened is closed and the
        # failure propagates. It never proceeds ungoverned.
        try:
            return await self._open_run_handle(
                agent_uuid=agent_uuid,
                session=session,
                session_id=session_id,
                goal_id=goal_id,
                root_run_handle_id=root_run_handle_id,
                intent_objective=intent_objective,
                intent_provenance=intent_provenance,
            )
        except BaseException as exc:
            try:
                await self.apdp.complete_session(session.run)
            except Exception as e:  # noqa: BLE001 — best-effort close
                logger.warning(
                    "closing refused session %s failed: %s (%s)",
                    session_id,
                    type(e).__name__,
                    type(exc).__name__,
                )
            raise

    async def _open_run_handle(
        self,
        *,
        agent_uuid: str,
        session: SessionInfo,
        session_id: str,
        goal_id: Optional[str],
        root_run_handle_id: Optional[str],
        intent_objective: Optional[str],
        intent_provenance: Any,
    ) -> "RunHandle":
        """The fail-closed tail of :meth:`start_run`: the manifest gate,
        governed egress and the handle. The caller closes the session on
        any exception raised here."""
        # The run credential bounds the manifest by the run's grant.
        manifest = await self.apdp.get_manifest(agent_uuid, goal_id=goal_id, run=session.run)
        # A missing manifest refuses the run (before any egress is set
        # up) unless the operator explicitly opted into
        # WATCHLIGHT_PLAN_GOVERNANCE_MODE=degrade.
        governance_level = require_manifest(manifest, agent_id=agent_uuid)

        # Auto-install the local CONNECT sidecar for the Watchlight
        # proxy. The sidecar
        # uses standard HTTPS_PROXY so boto3 (botocore's urllib3 client)
        # intercepts cleanly without any boto3-specific code. **Zero
        # customer agent-code touches.**
        #
        # Fail closed: when a Watchlight proxy URL is configured, egress MUST go
        # through it. A session without an issued proxy token, or a
        # sidecar that fails to come up, refuses the run — it never
        # proceeds with direct egress.
        egress = egress_binding_for(self.apdp, session.run)
        if self.connect_proxy_url:
            if egress is None:
                raise GovernanceUnavailable(
                    "A Watchlight proxy URL is configured but the server issued no proxy "
                    "token for this session; refusing to run with direct egress."
                )
            from watchlight_core import SidecarRunActive, install_connect_proxy

            try:
                install_connect_proxy(
                    self.connect_proxy_url,
                    egress.proxy_authorization(),
                    egress=egress,
                )
            except SidecarRunActive:
                raise
            except Exception as e:  # noqa: BLE001 — any failure refuses
                raise GovernanceUnavailable(
                    "The CONNECT sidecar for the Watchlight proxy could not be installed "
                    f"({type(e).__name__}); refusing to run with direct egress."
                ) from None

        # Bedrock has no plan-time hook (planning is opaque); a
        # successful handle.submit_plan() keeps the run "strong".
        self.last_governance_mode = governance_level
        self.last_session_id = session_id
        self.last_manifest = manifest

        if self.log_decisions:
            logger.info(
                "[GOVERNANCE-MODE] %s — session=%s manifest=%s agent=%s",
                self.last_governance_mode,
                session_id,
                bool(manifest),
                agent_uuid,
            )

        handle = RunHandle(
            plugin=self,
            agent_uuid=agent_uuid,
            session_id=session_id,
            run_handle_id=root_run_handle_id,
            server_run_handle=root_run_handle_id is not None,
            # The run (its run credential stays in the backend), its
            # egress binding, and the execution id the server issued, so
            # emitted events carry the id of the run they are published
            # under.
            run=session.run,
            egress=egress,
            execution_id=session.execution_id,
        )

        # intent_objective propagation. Truncate the caller-supplied
        # objective on the UTF-8 byte boundary (256 bytes per the
        # canonical schema), infer the provenance when not given,
        # and emit an ``execution_started`` canonical event carrying
        # both. Best-effort: a transport failure on this publish
        # is logged at debug and never propagates — the session is
        # already open and the intent payload is observability data,
        # not a control-plane gate.
        normalized_objective = _normalize_intent_objective(intent_objective)
        resolved_provenance = _resolve_intent_provenance(
            normalized_objective, intent_provenance
        )
        await _emit_execution_started_event(
            plugin=self,
            agent_uuid=agent_uuid,
            session_id=session_id,
            # Publish under the run, with the execution id the server
            # issued for it.
            execution_id=handle.execution_id,
            run=handle.run,
            intent_objective=normalized_objective,
            intent_provenance=resolved_provenance,
        )

        return handle


    async def conformance_hosted_tool_call(self, probe: Any) -> None:
        """Invariant 19: one governed model call of ``probe.request``
        through the gate every ``bedrock_runtime`` model call uses."""
        from .runtime import gate_hosted_request

        turn = await gate_hosted_request(
            probe.wrap(_ConformanceHandle()),
            probe.request,
            provider=self.hosted_tool_provider,
            registered_mcp_servers=probe.registered_mcp_servers,
            timeout_seconds=None,
        )
        await probe.model_client.call(probe.request)
        turn.seal()


class _ConformanceHandle:
    """The run the conformance probe wraps: the probe answers every
    hosted-tool decision, so any other call is a failure."""

    async def authorize_action_detailed(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the conformance probe answers hosted-tool decisions only")


# ─── RunHandle ────────────────────────────────────────────────────────


class RunHandle(BaseRunHandle):
    """Bedrock-flavoured run handle.

    Inherits the lifecycle (``submit_plan``, ``preflight_step``,
    ``authorize_action``, ``complete``, ``terminate``, async context
    manager) from :class:`watchlight_core.BaseRunHandle`. Adds two
    Bedrock-specific helpers:

    1. :meth:`bedrock_agent_runtime` — the governed
       ``invoke_agent``: hosted capabilities are authorized before the
       call, and the Watchlight session and agent ids are passed
       across the Bedrock orchestrator → Lambda action-group boundary.
    2. :meth:`publish_trace` — translates the ``InvokeAgent``
       response's ``agentTrace`` into canonical
       :class:`ExecutionEvent` payloads and publishes them on the
       run for downstream observability.

    Provenance: ad-hoc observation events emitted via
    :meth:`watchlight_core.BaseRunHandle.publish_observation` carry
    ``metadata.source = "bedrock.workload"`` via the per-class
    :attr:`_observation_source` override below.
    """

    #: Provenance tag stamped on every ad-hoc observation event emitted
    #: via :meth:`watchlight_core.BaseRunHandle.publish_observation`.
    #: Identifies Bedrock workloads on the canonical event stream.
    _observation_source = "bedrock.workload"

    def _bedrock_session_attributes(self) -> Dict[str, str]:
        """The dict :meth:`bedrock_agent_runtime` adds under
        ``sessionState.sessionAttributes`` on ``invoke_agent``. Internal:
        a raw ``invoke_agent`` call is not governed.

        Carries the Watchlight session+agent IDs across the AWS
        boundary, where the :func:`watchlight_bedrock_action` decorator
        reads them.
        """
        return {
            "watchlight_session_id": self.session_id,
            "watchlight_agent_id": self.agent_uuid,
        }

    def bedrock_agent_runtime(
        self, client: Any, *, agent_client: Any, **kwargs: Any
    ) -> "GovernedBedrockAgentRuntime":
        """Govern a boto3 ``bedrock-agent-runtime`` client on this run:
        ``invoke_agent`` and ``invoke_inline_agent`` are made only
        after every hosted capability the agent enables (code interpreter,
        user input, computer, bash, text editor, knowledge bases) is
        allowed. ``agent_client`` is a boto3 ``bedrock-agent`` client used
        to read agent definitions. This is the only supported way to
        invoke a Bedrock agent under governance. ``kwargs`` go to
        :class:`~watchlight_bedrock.agent_runtime.GovernedBedrockAgentRuntime`."""
        from .agent_runtime import GovernedBedrockAgentRuntime

        return GovernedBedrockAgentRuntime(client, self, agent_client=agent_client, **kwargs)

    def bedrock_runtime(self, client: Any, **kwargs: Any) -> "GovernedBedrockRuntime":
        """Govern a boto3 ``bedrock-runtime`` client on this run:
        Converse, ConverseStream and InvokeModel tool use outside Bedrock
        Agents. ``kwargs`` go to
        :class:`~watchlight_bedrock.runtime.GovernedBedrockRuntime`."""
        from .runtime import GovernedBedrockRuntime

        return GovernedBedrockRuntime(client, self, **kwargs)

    def _bedrock_collaborator_session_attributes(self) -> Dict[str, str]:
        """Session attributes for invoking a Bedrock multi-agent
        COLLABORATOR under this run (cross-process pattern).

        A collaborator is a separate Bedrock agent in its own Lambda; the
        orchestrator cannot govern it in-process. This threads a
        NON-SENSITIVE reference to this run across the Bedrock boundary via
        ``sessionState.sessionAttributes`` so the collaborator's Lambda can
        identify its parent run (see :mod:`watchlight_bedrock.collaborator`).
        Internal: ``bedrock_agent_runtime().invoke_agent(collaborator=True)``
        adds it.

        Superset of :meth:`_bedrock_session_attributes`: it adds
        :data:`~watchlight_bedrock.collaborator.SESSION_ATTR_PARENT_RUN_HANDLE_ID`
        — the parent run-handle id, a non-sensitive identifier that cannot
        authenticate anything on its own.

        Security — NO credential crosses the boundary. A governed spawn
        is authenticated with the parent run's credential, and this
        method deliberately does **not** place that (or any) credential
        into session attributes, which pass through the AWS control
        plane. Consequently a *governed* cross-process spawn is not
        available today — it is deferred to a planned single-use,
        spawn-only, short-TTL spawn-authorization token. Until then the
        orchestrator does not fabricate a spawn, and
        :func:`watchlight_bedrock_action` refuses an invocation that
        carries this reference. See "Multi-agent collaborators are
        refused" in the plugin README.
        """
        # Local import avoids a module-load cycle (collaborator imports
        # nothing from plugin at module load; this method imports the key
        # constant eagerly only at call time).
        from .collaborator import SESSION_ATTR_PARENT_RUN_HANDLE_ID

        attrs = self._bedrock_session_attributes()
        attrs[SESSION_ATTR_PARENT_RUN_HANDLE_ID] = self.run_handle_id
        return attrs

    async def publish_trace(
        self,
        bedrock_response: Dict[str, Any],
        *,
        execution_id: Optional[str] = None,
        parent_execution_id: Optional[str] = None,
        root_execution_id: Optional[str] = None,
    ) -> int:
        """Translate the Bedrock ``InvokeAgent`` response's
        ``agentTrace`` payload into canonical ``ExecutionEvent``
        dicts and publish them on the run for downstream observability
        (drift detection, dashboards, SIEM export).

        Args:
            bedrock_response: The dict returned by
                ``bedrock-agent-runtime.invoke_agent``. For streaming
                responses, the caller is responsible for collecting
                the ``EventStream`` chunks into ``response["completion"]``
                before invoking this method.
            execution_id: Watchlight execution id to attribute the
                events to. Defaults to the execution id the server
                issued for this run, so emitted events carry the id of
                the run they are published under; pass an explicit value
                only to correlate with a different execution id.
            parent_execution_id: For nested runs (agent spawned by
                a parent agent), the parent's execution id.
            root_execution_id: The workflow root's execution id, used
                for lineage linkage. When the caller spawned this
                Bedrock agent under an orchestrator, pass the
                orchestrator's root execution id here so every event
                the Bedrock invocation emits belongs to the same
                lineage tree.
                Optional (top-level Bedrock runs are their own root).

        Returns:
            Number of events successfully emitted (``>= 0``). Zero
            indicates either the response carried no trace data
            (likely ``enableTrace`` was not set on the
            ``invoke_agent`` call) or the publish failed
            (transport error, server unreachable — logged at debug).

        Never raises. This method is best-effort lineage telemetry,
        not a control-plane operation. Failures must not block the
        caller's success path.

        Typical usage::

            async with await wl.start_run(slug) as handle:
                agents = handle.bedrock_agent_runtime(runtime_client, agent_client=agent_client)
                response = await agents.invoke_agent(
                    agentId=...,
                    agentAliasId=...,
                    enableTrace=True,  # required: traces are off by default
                    ...
                )
                # ... consume the streaming response ...
                await handle.publish_trace(response)
        """
        # Default to the execution id the server issued for the run,
        # and publish under the run.
        exec_id = execution_id or self.execution_id or f"exec_{uuid.uuid4()}"
        tenant_id = getattr(self._plugin, "tenant_id", None)
        events = translate_bedrock_trace(
            response=bedrock_response,
            execution_id=exec_id,
            agent_id=self.agent_uuid,
            session_id=self.session_id,
            tenant_id=tenant_id,
            parent_execution_id=parent_execution_id,
            root_execution_id=root_execution_id,
        )
        if not events:
            return 0
        try:
            ok = await self._plugin.apdp.publish_events(self.run, events)
        except Exception as exc:  # noqa: BLE001 - best-effort lineage
            logger.debug("publish_trace failed: %s", exc)
            return 0
        # Optional OTLP export — runs only if customer wired an exporter
        # on the plugin. OTLP failure does not affect the publish
        # outcome we report back. Tool arguments and prompts are already
        # absent from the canonical event shape, and the exporter in
        # watchlight_core.otlp redacts each event before it exports it.
        otlp = getattr(self._plugin, "otlp", None)
        if otlp is not None:
            try:
                otlp.export_events(events)
            except Exception as exc:  # noqa: BLE001
                logger.debug("publish_trace OTLP export failed: %s", exc)
        return len(events) if ok else 0


# ─── Lambda action-group decorator ────────────────────────────────────


def watchlight_bedrock_action(
    *,
    apdp_url: Optional[str] = None,
    tenant_id: Optional[str] = None,
    apdp_api_key: Optional[str] = None,
    fallback_agent_slug: Optional[str] = None,
    fallback_allowed_actions: Optional[Sequence[str]] = None,
    allowed_agent_ids: Optional[Sequence[str]] = None,
):
    """Decorator that puts a Watchlight authorization decision in
    front of a Bedrock action-group Lambda.

    Wrap your Lambda handler::

        @watchlight_bedrock_action(
            apdp_url=os.environ["APDP_URL"],
            allowed_agent_ids=["AGENT12345"],
            fallback_agent_slug="research-agent",
            fallback_allowed_actions=["research_tools/search"],
        )
        def lambda_handler(event, context):
            return _do_real_work(event)

    ``allowed_agent_ids`` is required: the explicit, non-empty list of
    the ten-character Bedrock agent ids this Lambda serves. Anything
    else (no list, an empty list, a string, an id that is not ten
    letters and digits) raises :class:`ValueError` at decoration time.
    The ``agent.id`` in a Bedrock event is not authenticated, so the
    list bounds which agent an event can name; the Lambda resource
    policy (only ``bedrock.amazonaws.com``, with an ``AWS:SourceArn``
    condition naming the agent) controls who can deliver an event.

    Behavior on each invocation:

    1. Check the event's shape and agent before anything else. An event
       whose ``actionGroup`` is missing or not a valid name, that names
       neither or both of ``apiPath`` and ``function``, or whose
       ``agent.id`` is missing, malformed or not in
       ``allowed_agent_ids`` is refused before any session opens.
       Parse the event for ``actionGroup``, ``apiPath`` or
       ``function``, ``httpMethod``, ``sessionAttributes``,
       ``parameters``.
    2. Read the Watchlight attributes from ``sessionAttributes``.
       An orchestrator hand-off (``watchlight_session_id`` /
       ``watchlight_agent_id``, set by
       :meth:`RunHandle.bedrock_agent_runtime`) carries no run
       credential across the AWS boundary, so it is **refused** until a
       scoped hand-off token exists. Any Watchlight parent reference —
       complete or partial — is never replaced by a fresh root. Only an
       invocation with NO Watchlight attributes may use the fallback root
       (``fallback_agent_slug``), and only for actions listed in
       ``fallback_allowed_actions``.
    3. Ask Watchlight for a decision on action ``{actionGroup}/{apiPath}``,
       resource ``Resource::"bedrock://..."``, with a context carrying the
       names, count and types of the Bedrock parameters (never values).
    4. **Allow** → invoke the wrapped function, return its response.
       **Deny** → return a Bedrock-shaped refusal without invoking the
       wrapped function. **Transport failure** → fail-closed (refusal).

    The refusal matches the event's style. An API-schema event (one with
    ``apiPath``) gets an ``httpStatusCode`` response whose JSON body says
    why: 400 for a malformed event (a missing or malformed ``agent.id``
    included), 403 for any refusal of a well-formed event (a policy
    deny, a run-ending decision such as quarantine, an agent id that is
    well formed but not listed), 500 for an enforcement error. A
    function-schema event (one with ``function``) gets a
    ``functionResponse`` whose text body is opaque. A plain policy deny,
    or an action outside ``fallback_allowed_actions``, uses
    ``responseState: "REPROMPT"``, so the agent continues knowing the
    action did not run. Everything else uses ``"FAILURE"``, which ends
    the Bedrock session: a decision that ends the run (quarantine,
    terminate, sever_subtree, revoke, or one the plugin does not know),
    an authorization answer that cannot be read, an enforcement error, a run that cannot be opened, a Watchlight
    hand-off, no fallback root configured, a malformed event, or an
    agent outside ``allowed_agent_ids``.

    ``fallback_agent_slug`` opens a fresh root run for the named agent
    for each invocation (no plan, no budget tracking across calls) and
    closes it when the invocation ends. It requires an explicit
    ``fallback_allowed_actions`` scope — the ``"{actionGroup}/{apiPath}"``
    names this Lambda may serve under that root (``apiPath`` without its
    leading slash, otherwise exactly as the schema writes it: a trailing
    ``/`` is kept, so ``"weather/getWeather/{location}/"`` and
    ``"weather/getWeather/{location}"`` are different actions, and the
    schema path ``/`` is the action ``"weather/"``). An action outside that scope is refused before any
    session opens; an action inside it is still decided by Watchlight
    policy.
    Passing ``fallback_agent_slug`` without a non-empty scope raises
    :class:`ValueError` at decoration time.

    The decorator caches the :class:`WatchlightBedrockPlugin` across
    Lambda warm starts via a module-level dict, so its HTTP client is
    reused. Two decorated handlers in one process share a plugin only
    when their ``apdp_url``, ``tenant_id`` and ``apdp_api_key`` are all
    the same.

    Each step of an invocation runs on one event loop per process, owned
    by a background thread, so the handler works from any thread, from
    several threads at once, and from code that already runs an event
    loop. Each step waits at most the Lambda's remaining time
    (``context.get_remaining_time_in_millis()``) less 0.5 s, and at most
    30 s; a step that does not finish in time is cancelled and the call
    is refused without running the handler. A call made on that loop's
    own thread is refused at once. After the call the decorator closes
    the fallback run and waits for the close within the remaining time
    less the margin; a close that does not finish in time is not
    cancelled and completes in the background, or at the next thaw.
    With ``WATCHLIGHT_PROXY_URL`` set, one run per process holds the
    Watchlight proxy: a concurrent invocation is refused
    (``SidecarRunActive``), and a new invocation first waits, within its
    step bound, for the previous invocation's close, and is refused when
    that run is still closing.
    """
    base_url = apdp_url or os.environ.get("APDP_URL", "http://localhost:8081")
    agent_scope = _validated_agent_ids(allowed_agent_ids)
    fallback_scope: Optional[frozenset] = None
    if fallback_agent_slug:
        if isinstance(fallback_allowed_actions, str) or not fallback_allowed_actions:
            raise ValueError(
                "fallback_agent_slug requires an explicit, non-empty "
                "fallback_allowed_actions list (\"{actionGroup}/{apiPath}\" "
                "names). A fallback root without an explicit scope is refused."
            )
        fallback_scope = frozenset(str(a) for a in fallback_allowed_actions)

    def decorator(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(event: dict, context: Any = None):
            # The event's shape and its agent are checked first: a
            # malformed event, or one from an agent this Lambda does not
            # serve, opens no session and reaches no handler (the
            # synthetic one included).
            try:
                screened = _screen_event(event, agent_scope)
            except Exception as e:  # noqa: BLE001 — fail-closed wrapper
                logger.exception("watchlight event check raised; failing closed: %s", e)
                return _bedrock_deny_response(
                    event,
                    f"Watchlight enforcement error: {type(e).__name__}",
                    http_status=500,
                )
            if screened is not None:
                return screened
            # ─── synthetic ``watchlight.declare_intent`` short-circuit ──
            # Synthetic-tool carve-out: when the Bedrock invocation
            # targets the synthetic action group, process the call
            # here, without an authorization request. The declaration
            # is what later authorization requests in the session carry.
            #
            # The synthetic-tool handler:
            #   1. Extracts the ``objective`` argument from the
            #      Bedrock event (function-style ``parameters`` OR
            #      REST-style ``requestBody``).
            #   2. Stamps the truncated objective on the warm-start
            #      session cache so the NEXT non-synthetic Lambda
            #      invocation against the same session sends the
            #      declared intent with its authorization request.
            #   3. Returns the Bedrock-shaped ``intent_declared``
            #      response which Bedrock surfaces back into the
            #      agent's reasoning trace.
            #
            # The customer's wrapped ``fn`` is NEVER invoked for a
            # synthetic-tool call — Bedrock will route the LLM's
            # ``watchlight_intent/declare_intent`` invocation to the
            # action group, but the customer's Lambda body (which only
            # handles real tools) is bypassed. Operators using the
            # ``actionGroupExecutor.lambda`` model can stand up the
            # synthetic action group's executor with
            # :func:`render_synthetic_lambda_handler` from
            # ``synthetic_intent_tool``, which itself just calls
            # :func:`handle_synthetic_bedrock_invocation`.
            if is_synthetic_bedrock_event(event):
                try:
                    return handle_synthetic_bedrock_invocation(event)
                except Exception as e:  # noqa: BLE001 — synthetic
                    # tool MUST NOT crash the Lambda. Surface a
                    # canonical "rejected" payload instead so the
                    # agent can retry; the audit trail still captures
                    # the failure via the operator's CloudWatch lane.
                    logger.exception(
                        "synthetic declare_intent handler raised; "
                        "returning rejected payload: %s",
                        e,
                    )
                    return _bedrock_deny_response(
                        event,
                        f"Synthetic declare_intent handler error: "
                        f"{type(e).__name__}",
                        http_status=500,
                    )

            try:
                authorized, deny_response, finalize = _enforce_authz(
                    event=event,
                    apdp_url=base_url,
                    tenant_id=tenant_id,
                    apdp_api_key=apdp_api_key,
                    fallback_agent_slug=fallback_agent_slug,
                    fallback_allowed_actions=fallback_scope,
                    context=context,
                )
            except Exception as e:  # noqa: BLE001 — fail-closed wrapper
                logger.exception("watchlight enforcement raised; failing closed: %s", e)
                return _bedrock_deny_response(
                    event,
                    f"Watchlight enforcement error: {type(e).__name__}",
                    http_status=500,
                )
            try:
                if not authorized:
                    return deny_response
                return fn(event, context)
            finally:
                if finalize is not None:
                    finalize()

        return wrapper

    return decorator


#: One entry per distinct ``(apdp_url, tenant_id, credential)`` a decorated
#: handler in this process is configured with.
_PLUGIN_CACHE: Dict[Tuple[str, Optional[str], str], WatchlightBedrockPlugin] = {}

#: Guards :data:`_PLUGIN_CACHE`, so handlers invoked from several threads
#: at once build one plugin per configuration.
_PLUGIN_CACHE_LOCK = threading.Lock()

#: Keys the fingerprint of an explicit ``apdp_api_key``. Random per process,
#: so a fingerprint means nothing outside it.
_PLUGIN_CACHE_SALT = secrets.token_bytes(32)

#: The fingerprint of a handler that passes no ``apdp_api_key`` (the plugin
#: then loads the default Watchlight credential). Never equal to the
#: fingerprint of an explicit key, which is 64 hex digits.
_DEFAULT_CREDENTIAL_FINGERPRINT = "default"


def _credential_fingerprint(apdp_api_key: Optional[str]) -> str:
    """What stands for the credential in a cache key: a keyed hash of an
    explicit key, never the key itself."""
    if apdp_api_key is None:
        return _DEFAULT_CREDENTIAL_FINGERPRINT
    return hmac.new(
        _PLUGIN_CACHE_SALT, apdp_api_key.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _get_cached_plugin(
    apdp_url: str,
    tenant_id: Optional[str],
    apdp_api_key: Optional[str],
    context: Any = None,
) -> WatchlightBedrockPlugin:
    """Reuse a plugin instance across Lambda warm starts.

    The cache key is every argument the plugin is built from: the server
    URL, the tenant id as given, and a fingerprint of the credential.
    Two handlers share a plugin only when all three are the same, so each
    handler's requests carry the credential that handler was given.

    A new plugin's HTTP client is built on the decorator's event loop
    (see :func:`_run`), with the keep-alive expiry of
    :data:`_KEEPALIVE_EXPIRY_S`, before the plugin is cached.
    """
    # Start (or, after a fork, rebuild) the loop first: rebuilding it
    # empties the cache.
    _loop_runner()
    key = (apdp_url, tenant_id, _credential_fingerprint(apdp_api_key))
    with _PLUGIN_CACHE_LOCK:
        cached = _PLUGIN_CACHE.get(key)
    if cached is not None:
        return cached
    # Built outside the lock (``_run`` takes the loop lock, which is
    # always taken before this one). Two threads that miss at once each
    # build one; the first cached is kept by both.
    plugin = WatchlightBedrockPlugin(
        apdp_url=apdp_url,
        tenant_id=tenant_id,
        apdp_api_key=apdp_api_key,
        log_decisions=True,
    )

    async def _build_client() -> None:
        _apply_keepalive_expiry(plugin.apdp.client)

    _run(_build_client(), context)
    with _PLUGIN_CACHE_LOCK:
        return _PLUGIN_CACHE.setdefault(key, plugin)


_WATCHLIGHT_ATTR_PREFIX = "watchlight_"


#: A Bedrock agent id, as the bedrock-agent service model defines it
#: (shape ``Id``, pattern ``[0-9a-zA-Z]{10}``).
_BEDROCK_AGENT_ID_RE = re.compile(r"[0-9a-zA-Z]{10}")

#: An action group or function name, as the bedrock-agent service model
#: defines it (shape ``Name``, pattern ``([0-9a-zA-Z][_-]?){1,100}``).
_BEDROCK_NAME_RE = re.compile(r"(?:[0-9a-zA-Z][_-]?){1,100}")

#: The text a function-schema event gets when Watchlight refuses its
#: action (``responseState: "REPROMPT"``). Opaque: the reason stays in
#: the audit trail.
FUNCTION_REFUSAL_TEXT = (
    "Watchlight: this action was refused. It did not run. Do not retry it."
)

#: The text a function-schema event gets when the action could not be
#: checked, or the event itself is refused (``responseState: "FAILURE"``,
#: which ends the Bedrock session).
FUNCTION_FAILURE_TEXT = "Watchlight: this action could not be checked. It did not run."


def _validated_agent_ids(allowed_agent_ids: Any) -> frozenset:
    """The decorator's ``allowed_agent_ids`` as a frozenset, or
    :class:`ValueError` unless it is an explicit, non-empty list of
    ten-character Bedrock agent ids."""
    if (
        allowed_agent_ids is None
        or isinstance(allowed_agent_ids, (str, bytes))
        or isinstance(allowed_agent_ids, dict)
    ):
        raise ValueError(
            "watchlight_bedrock_action requires allowed_agent_ids: an explicit, "
            "non-empty list of the Bedrock agent ids this Lambda serves."
        )
    try:
        ids = list(allowed_agent_ids)
    except TypeError:
        raise ValueError(
            "allowed_agent_ids must be a list of Bedrock agent ids."
        ) from None
    if not ids:
        raise ValueError(
            "allowed_agent_ids is empty: list the Bedrock agent ids this "
            "Lambda serves."
        )
    for agent_id in ids:
        if not isinstance(agent_id, str) or not _BEDROCK_AGENT_ID_RE.fullmatch(agent_id):
            raise ValueError(
                f"allowed_agent_ids holds {agent_id!r}, which is not a Bedrock "
                "agent id (ten letters and digits)."
            )
    return frozenset(ids)


def _event_shape_problem(event: Any) -> Optional[str]:
    """Why a Bedrock action-group event is malformed, or ``None``.

    The event must name a valid ``actionGroup`` and exactly one of
    ``apiPath`` and ``function`` (a valid name). Nothing is defaulted.
    ``apiPath`` must be a normal schema path, which Bedrock passes as
    written in the schema: it is ``/`` alone, or it starts with ``/`` and
    every segment after it is non-empty and is not ``.`` or ``..``, except
    that one trailing ``/`` is allowed (so ``//x``, ``/a//`` and ``//``
    are refused, and ``/getWeather/{location}/`` is accepted); and it has
    no ``%`` (no percent encoding), no quote, no backslash, and no
    character of Unicode category Cc, Cf, Zl or Zp (controls, format
    characters such as U+202E, line and paragraph separators).
    ``/pets/{petId}`` and ``/v1.2/get-item`` are allowed.
    """
    if not isinstance(event, dict):
        return "The Bedrock event is not an object."
    group = event.get("actionGroup")
    if (
        not isinstance(group, str)
        or any(_is_forbidden_char(c) for c in group)
        or not _BEDROCK_NAME_RE.fullmatch(group)
    ):
        return "The Bedrock event names no valid action group."
    api_path = event.get("apiPath")
    function = event.get("function")
    if (api_path is None) == (function is None):
        return "The Bedrock event must name exactly one of apiPath and function."
    if function is not None:
        if (
            not isinstance(function, str)
            or any(_is_forbidden_char(c) for c in function)
            or not _BEDROCK_NAME_RE.fullmatch(function)
        ):
            return "The Bedrock event names no valid function."
        return None
    if not isinstance(api_path, str) or not api_path.startswith("/"):
        return "The Bedrock event names no valid apiPath."
    if any(c in '%"\\' or _is_forbidden_char(c) for c in api_path):
        return "The Bedrock event names no valid apiPath."
    if api_path != "/":
        segments = api_path[1:].split("/")
        if len(segments) > 1 and segments[-1] == "":
            # One trailing "/" is part of the schema path as written
            # (AWS's own examples use one); it is kept in the action name
            # and the resource URI.
            segments.pop()
        if any(seg in ("", ".", "..") for seg in segments):
            return "The Bedrock event names no valid apiPath."
    return None


#: Unicode categories never accepted in an event's names or path:
#: controls, format characters (such as U+202E), line and paragraph
#: separators.
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def _is_forbidden_char(c: str) -> bool:
    return unicodedata.category(c) in _FORBIDDEN_CATEGORIES


def _action_path(api_path: str) -> str:
    """``api_path`` without exactly one leading ``/``.

    Removing exactly one ``/`` from paths that all start with one is
    one-to-one, so distinct schema paths give distinct action names:
    ``/`` gives ``""`` (the action ``"<group>/"``), and
    ``/getWeather/{location}/`` keeps its trailing ``/``, distinct from
    ``/getWeather/{location}``.
    """
    return api_path[1:] if api_path.startswith("/") else api_path


def _screen_event(event: Any, allowed_agent_ids: frozenset) -> Optional[dict]:
    """The refusal for an event the decorator must not act on, or
    ``None``. Runs before any session opens or any handler runs.

    The event must be well formed (:func:`_event_shape_problem`), and its
    ``agent.id`` must be a Bedrock agent id in ``allowed_agent_ids``.
    Nothing is defaulted. Every refusal here ends the Bedrock session
    (``FAILURE``) for a function-schema event. For an API-schema event a
    malformed event or agent id gets 400, and a well-formed agent id
    that is not listed gets 403.
    """
    problem = _event_shape_problem(event)
    if problem is not None:
        return _bedrock_deny_response(event, problem, http_status=400)
    agent = event.get("agent")
    agent_id = agent.get("id") if isinstance(agent, dict) else None
    if not isinstance(agent_id, str) or not _BEDROCK_AGENT_ID_RE.fullmatch(agent_id):
        return _bedrock_deny_response(
            event,
            "The Bedrock event carries no valid agent id; refusing tool call.",
            http_status=400,
        )
    if agent_id not in allowed_agent_ids:
        return _bedrock_deny_response(
            event,
            "This Lambda does not serve the agent named in the Bedrock event "
            "(allowed_agent_ids); refusing tool call.",
            failure=True,
        )
    return None


def _enforce_authz(
    event: dict,
    apdp_url: str,
    tenant_id: Optional[str],
    apdp_api_key: Optional[str],
    fallback_agent_slug: Optional[str],
    fallback_allowed_actions: Optional[frozenset] = None,
    context: Any = None,
) -> Tuple[bool, Optional[dict], Optional[Callable[[], None]]]:
    """Returns ``(authorized, deny_response, finalize)``.

    On Deny, ``deny_response`` is the Bedrock-formatted 403 the Lambda
    should return verbatim. ``finalize`` (when not ``None``) closes the
    fallback root this invocation opened; the decorator calls it once the
    invocation ends, whether the call was allowed or denied.

    Fail-closed rules:

    * Any Watchlight attribute in ``sessionAttributes`` means a parent
      run handed this invocation off. That hand-off carries no run
      credential across the AWS boundary, so it is refused — and it is
      NEVER replaced by a fresh root (a collaborator must not run as a
      full-scope root of its own).
    * Only an invocation with no Watchlight attributes may open the
      fallback root, and only for an action in the explicit
      ``fallback_allowed_actions`` scope.
    """
    problem = _event_shape_problem(event)
    if problem is not None:
        return False, _bedrock_deny_response(event, problem, http_status=400), None
    parsed = parse_bedrock_event(event)
    session_attrs = parsed["session_attributes"]
    action_name = f"{parsed['action_group']}/{_action_path(parsed['api_path'])}"
    finalize: Optional[Callable[[], None]] = None

    handoff_keys = sorted(
        str(k)
        for k in session_attrs
        if str(k).startswith(_WATCHLIGHT_ATTR_PREFIX)
        and session_attrs.get(k) not in (None, "")
    )
    if handoff_keys:
        from .collaborator import SESSION_ATTR_PARENT_RUN_HANDLE_ID

        if SESSION_ATTR_PARENT_RUN_HANDLE_ID in handoff_keys:
            reason = (
                "This invocation is a collaborator of a governed Watchlight "
                "run. A governed cross-process spawn is not available yet, so "
                "the collaborator is refused rather than run as an "
                "unattenuated root."
            )
        else:
            reason = (
                "This invocation carries a Watchlight run hand-off, but no run "
                "credential crosses the Bedrock boundary, so it cannot act "
                "under that run. Refusing the tool call."
            )
        # Deterministic: the same event is refused every time, so the
        # Bedrock session ends (FAILURE) instead of re-prompting.
        return False, _bedrock_deny_response(event, reason, failure=True), None

    if not fallback_agent_slug:
        return False, _bedrock_deny_response(
            event,
            "Watchlight session attributes missing and no fallback root is "
            "configured (fallback_agent_slug + fallback_allowed_actions); "
            "refusing tool call.",
            failure=True,
        ), None
    if not fallback_allowed_actions or action_name not in fallback_allowed_actions:
        return False, _bedrock_deny_response(
            event,
            f"Action {action_name!r} is outside this Lambda's fallback scope; "
            "refusing tool call.",
        ), None

    # Fresh root for this invocation, closed by ``finalize``.
    plugin = _get_cached_plugin(apdp_url, tenant_id, apdp_api_key, context)

    # When the Lambda decorator bootstraps a fresh session via
    # ``fallback_agent_slug``, thread the parsed
    # ``event["inputText"]`` through ``start_run`` as the
    # intent_objective. The plugin's ``start_run`` byte-truncates
    # at 256 UTF-8 bytes and stamps :attr:`IntentProvenance.PLUGIN_DERIVED`
    # on the resulting ``execution_started`` event.
    fallback_intent_objective = parsed.get("input_text") or None

    async def _bootstrap() -> Optional["RunHandle"]:
        try:
            return await plugin.start_run(
                fallback_agent_slug,
                intent_objective=fallback_intent_objective,
            )
        # GovernanceRefused and RunUncredentialed are not kinds of
        # GovernanceUnavailable (watchlight-agent-sdk 0.12.7): each still
        # refuses the fallback run.
        except (
            AgentNotRegistered,
            GovernanceUnavailable,
            GovernanceRefused,
            RunUncredentialed,
        ) as e:
            logger.warning("fallback start_run failed: %s", type(e).__name__)
            return None

    def _close_unused(late_handle: Optional["RunHandle"]) -> Any:
        # The run opened after the wait ran out: nobody will use it, so
        # close it (without waiting).
        if late_handle is None:
            return None
        return late_handle.complete()

    runner = _loop_runner()
    refusal = _admit_new_run(plugin, context)
    if refusal is not None:
        return False, _bedrock_deny_response(event, refusal, failure=True), None
    handle = _run(
        _bootstrap(), context, runner=runner, on_abandoned=_close_unused, owner=plugin
    )
    if handle is None or not handle.session_id or not handle.agent_uuid:
        return False, _bedrock_deny_response(
            event,
            "Fallback Watchlight session bootstrap failed; refusing tool call.",
            failure=True,
        ), None

    def _finalize() -> None:
        # Started on the run's loop, then waited for within the remaining
        # time less the margin, so on Lambda the close and its
        # ``execution_completed`` are normally sent before the
        # environment freezes. The close is never refused for lack of
        # time and never cancelled: one that does not finish in time (a
        # refusal or a body may leave less than the margin) continues in
        # the background, or at the next thaw. The decorator's response
        # never depends on it. A failure is logged.
        try:
            close = _schedule(
                handle.complete(),
                f"closing fallback session {handle.session_id}",
                runner,
                owner=plugin,
            )
            _wait_for_close(close, context)
        except Exception as e:  # noqa: BLE001 — closing must not mask the result
            logger.warning(
                "closing fallback session %s failed: %s",
                handle.session_id,
                type(e).__name__,
            )

    finalize = _finalize
    session_id: str = handle.session_id
    agent_uuid: str = handle.agent_uuid
    run: Optional[RunRef] = handle.run

    try:
        authorized, deny = _authorize_on_session(
            plugin=plugin,
            event=event,
            parsed=parsed,
            action_name=action_name,
            tenant_id=tenant_id,
            session_id=session_id,
            agent_uuid=agent_uuid,
            run=run,
            execution_id=handle.execution_id,
            context=context,
        )
    except BaseException:
        _finalize()
        raise
    return authorized, deny, finalize


def _authorize_on_session(
    *,
    plugin: "WatchlightBedrockPlugin",
    event: dict,
    parsed: dict,
    action_name: str,
    tenant_id: Optional[str],
    session_id: str,
    agent_uuid: str,
    run: Optional[RunRef],
    execution_id: Optional[str] = None,
    context: Any = None,
) -> Tuple[bool, Optional[dict]]:
    resource_uri = (
        f"bedrock://agent/{parsed['agent_id']}/action/{parsed['action_group']}"
        f"{parsed['api_path']}"
    )

    # Send the declared intent with the authorization request when the
    # agent has called ``watchlight.declare_intent`` earlier in this
    # session. The session-keyed warm-start cache lives in
    # :mod:`watchlight_bedrock.synthetic_intent_tool`; the read is a
    # plain dict lookup. With no declaration, no intent is sent.
    #
    # Honest limitation: the cache is per-Lambda-container. Cold-start
    # invocations and cross-container fan-outs lose the declaration.
    # The orchestrator-side ``handle.record_declared_intent()`` path is
    # the reliable end-to-end signal; this cache is the zero-touch
    # convenience optimisation for the warm-container case.
    declared = get_session_declared_intent(session_id) or {}
    # Typed (objective AND category) or nothing: the server requires
    # both.
    intent_payload: Optional[Dict[str, Any]] = wire_intent(
        None, declared.get("objective"), declared.get("category"), declared.get("justification")
    )

    import uuid as _uuid

    async def _do_authz() -> dict:
        return await plugin.apdp.authorize(
            principal=f'Agent::"{agent_uuid}"',
            action=f'Action::"{action_name}"',
            resource=f'Resource::"{resource_uri}"',
            context={
                "tenant_id": tenant_id,
                "bedrock": {
                    "agent_id": parsed["agent_id"],
                    # Sent only when the event carries one; never defaulted.
                    **(
                        {"agent_alias": parsed["agent_alias"]}
                        if isinstance(parsed["agent_alias"], str)
                        else {}
                    ),
                    "action_group": parsed["action_group"],
                    "api_path": parsed["api_path"],
                    "http_method": parsed["http_method"],
                    # Value-free argument metadata only: names, count and
                    # declared types. Raw values may carry secrets or PII
                    # and never reach the authorize context or audit trail.
                    "parameters": redacted_parameter_metadata(
                        parsed["parameters"]
                    ),
                },
            },
            execution_id=execution_id or f"exec_{_uuid.uuid4()}",
            session_id=session_id,
            intent=intent_payload,
            # The run this decision belongs to; the backend attaches its
            # credential.
            run=run,
        )

    decision_payload = _run(_do_authz(), context)
    decision = _clean_decision(decision_payload)
    if decision == "allow":
        plugin.last_actions_allowed += 1
        return True, None
    plugin.last_actions_denied += 1
    # Opaque deny: the agent sees a generic refusal; the server's reason
    # stays in its audit trail.
    reason = "Denied by Watchlight policy."
    # Bedrock action-group Lambdas do not go through BaseRunHandle
    # (they authorize on the plugin's client directly because the
    # lifecycle is split across
    # orchestrator + Lambda boundaries). Fire the kill signal
    # here too so an in-flight LLM call originating from the Lambda's
    # process (uncommon but possible if the customer chains an LLM
    # call inside the Lambda) is aborted on Quarantine.
    if decision == "quarantine":
        _fire_kill_signal_best_effort(plugin, context)
    # Only a plain, well-formed deny lets the agent continue (REPROMPT). A
    # decision that ends the run (quarantine, terminate, sever_subtree,
    # revoke), an answer that cannot be read (_MALFORMED_DECISION), or any
    # decision this plugin does not know ends the Bedrock session
    # (FAILURE). An API-schema event gets 403 for all of them, as before.
    return False, _bedrock_deny_response(
        event, reason, failure=decision != "deny"
    )


#: What :func:`_clean_decision` returns for an answer it cannot read. It
#: is never ``"allow"`` or ``"deny"``, so the call is refused as an
#: enforcement error (``FAILURE`` for a function-schema event; 403 for an
#: API-schema event, as before), never as a policy deny.
_MALFORMED_DECISION = "<malformed-answer>"


def _clean_decision(payload: Any) -> str:
    """The lower-cased decision of an authorization answer, or
    :data:`_MALFORMED_DECISION` when the answer is not a well-formed
    decision.

    The Lambda path reads the backend's answer itself (it bypasses
    :class:`BaseRunHandle`), so it checks the shape itself and fails
    closed: the answer must be an object whose ``decision`` is a string,
    whose ``reason`` (when present) is a string, whose ``details`` (when
    present) is an object, and which carries no ``error``. An answer
    that carries an ``error`` alongside a decision contradicts itself
    and is unreadable too.
    """
    if not isinstance(payload, dict):
        return _MALFORMED_DECISION
    decision = payload.get("decision")
    if not isinstance(decision, str):
        return _MALFORMED_DECISION
    if payload.get("error") is not None:
        return _MALFORMED_DECISION
    if payload.get("reason") is not None and not isinstance(payload.get("reason"), str):
        return _MALFORMED_DECISION
    if payload.get("details") is not None and not isinstance(payload.get("details"), dict):
        return _MALFORMED_DECISION
    return decision.lower()


def _fire_kill_signal_best_effort(plugin: Any, context: Any = None) -> None:
    """Fire the plugin's kill-signal registry if one is wired.

    Bedrock's Lambda decorator is the one path that bypasses
    :class:`BaseRunHandle` (the orchestrator side uses BaseRunHandle as
    normal; the Lambda side runs in a separate process with its own
    plugin instance). The decorator must therefore invoke the kill
    signal explicitly when the decision is Quarantine.

    Best-effort — a missing registry is a no-op so this works for the
    common case (Lambda without an in-flight LLM call) without forcing
    every Bedrock deployment to wire a registry.
    """
    from watchlight_core import LLM_CALL_INTERRUPTED_REASON_QUARANTINE

    registry = getattr(plugin, "kill_signal_registry", None)
    if registry is None:
        return
    try:
        _run(registry.cancel(LLM_CALL_INTERRUPTED_REASON_QUARANTINE), context)
    except Exception:  # noqa: BLE001 — kill-signal is best-effort
        # the AgentQuarantinedError envelope is the customer-visible
        # signal that the agent is quarantined; the kill-signal is
        # the in-flight LLM-call abort. We log + continue.
        logger.warning(
            "Bedrock Lambda kill-signal cancel failed",
            exc_info=True,
        )


def parse_bedrock_event(event: dict) -> dict:
    """Extract the fields the decorator cares about from a Bedrock event.

    Bedrock action-group event format reference:
    https://docs.aws.amazon.com/bedrock/latest/userguide/agents-lambda.html

    Reads both REST-style (``apiPath`` + ``httpMethod``) and
    function-style (``function`` + ``parameters``) action groups; the
    function-style form is reported with apiPath ``/<function>`` and
    httpMethod ``POST`` to keep the authz call consistent.

    Nothing identifying is defaulted: a missing agent id, name, alias or
    action group reads as ``None``, and an event with neither ``apiPath``
    nor ``function`` has ``api_path`` ``None``. The decorator refuses
    such an event before it parses it (see :func:`_screen_event`).
    """
    agent_block = event.get("agent")
    if not isinstance(agent_block, dict):
        agent_block = {}
    session_state = event.get("sessionState") or {}
    session_attrs = (
        session_state.get("sessionAttributes")
        or event.get("sessionAttributes")
        or {}
    )

    api_path = event.get("apiPath")
    http_method = event.get("httpMethod") or "POST"
    if not api_path:
        # function-style action group
        function_name = event.get("function")
        api_path = f"/{function_name}" if function_name else None

    parameters: List[Dict[str, Any]] = event.get("parameters") or []
    if not parameters and isinstance(event.get("requestBody"), dict):
        # Some Bedrock variants put params under requestBody.content.
        content = event["requestBody"].get("content") or {}
        for media in content.values():
            if isinstance(media, dict) and isinstance(media.get("properties"), list):
                parameters = media["properties"]
                break

    return {
        "agent_id": agent_block.get("id"),
        "agent_name": agent_block.get("name"),
        "agent_alias": agent_block.get("alias"),
        "action_group": event.get("actionGroup"),
        "api_path": api_path,
        "http_method": http_method,
        "parameters": parameters,
        "session_id_bedrock": event.get("sessionId"),
        "session_attributes": session_attrs,
        "input_text": event.get("inputText") or "",
        "message_version": event.get("messageVersion") or "1.0",
    }


_MAX_ARG_NAMES = 32
_MAX_TYPE_LEN = 32


def redacted_parameter_metadata(parameters: Any) -> Dict[str, Any]:
    """Return **value-free** metadata for a Bedrock call's parameters.

    Bedrock passes action-group arguments as a list of
    ``{"name", "type", "value"}`` dicts. Raw values may carry bearer
    tokens, API keys or PII, and truncation is not redaction, so this
    surfaces only the argument *shape*: names, count and the declared
    Bedrock type (or the Python type when none is declared). It never
    returns a value. Safe for the authorization context and the audit
    trail.
    """
    names: List[str] = []
    types: Dict[str, str] = {}
    if isinstance(parameters, list):
        for p in parameters:
            if not isinstance(p, dict) or not p.get("name"):
                continue
            name = str(p["name"])
            names.append(name)
            declared = p.get("type")
            if isinstance(declared, str) and declared:
                types[name] = declared[:_MAX_TYPE_LEN]
            else:
                types[name] = type(p.get("value")).__name__
    elif isinstance(parameters, dict):
        for k, v in parameters.items():
            names.append(str(k))
            types[str(k)] = type(v).__name__
    else:
        return {"arg_count": 0 if parameters is None else 1, "arg_names": []}

    shown = sorted(names)[:_MAX_ARG_NAMES]
    meta: Dict[str, Any] = {
        "arg_count": len(names),
        "arg_names": shown,
        "arg_types": {k: types[k] for k in shown if k in types},
    }
    if len(names) > _MAX_ARG_NAMES:
        meta["arg_names_truncated"] = True
    return meta


def _is_api_style(event: Any) -> bool:
    """Whether a refusal for ``event`` takes the API-schema shape: the
    event names an ``apiPath`` and no ``function``. Every other event,
    malformed ones included, gets the function-schema shape."""
    return (
        isinstance(event, dict)
        and isinstance(event.get("apiPath"), str)
        and bool(event.get("apiPath"))
        and event.get("function") is None
    )


def _bedrock_deny_response(
    event: Any,
    reason: str,
    http_status: int = 403,
    *,
    failure: Optional[bool] = None,
) -> dict:
    """Bedrock-shaped refusal response, in the event's own style.

    Customer's Lambda returns this verbatim when authorization denies.

    * An API-schema event (``apiPath``) gets ``httpStatusCode``
      ``http_status`` and a JSON body carrying ``reason``.
    * A function-schema event (``function``), or a malformed event, gets
      a ``functionResponse`` with an opaque text body.
      ``responseState`` is ``"REPROMPT"`` for a refusal (``http_status``
      403) and ``"FAILURE"`` for an error or a malformed event (any
      other status), or as ``failure`` says when it is given.
    """
    ev = event if isinstance(event, dict) else {}
    group = ev.get("actionGroup")
    group = group if isinstance(group, str) else ""
    if _is_api_style(ev):
        method = ev.get("httpMethod")
        body_payload = json.dumps({"error": "watchlight_denied", "reason": reason})
        return {
            "messageVersion": "1.0",
            "response": {
                "actionGroup": group,
                "apiPath": ev["apiPath"],
                "httpMethod": method if isinstance(method, str) and method else "POST",
                "httpStatusCode": http_status,
                "responseBody": {"application/json": {"body": body_payload}},
            },
        }
    if failure is None:
        failure = http_status != 403
    # The agent sees only the opaque text; the reason stays in the log.
    logger.info("watchlight refused a Bedrock function action: %s", reason)
    function = ev.get("function")
    return {
        "messageVersion": "1.0",
        "response": {
            "actionGroup": group,
            "function": function if isinstance(function, str) else "",
            "functionResponse": {
                "responseState": "FAILURE" if failure else "REPROMPT",
                "responseBody": {
                    "TEXT": {
                        "body": FUNCTION_FAILURE_TEXT if failure else FUNCTION_REFUSAL_TEXT
                    }
                },
            },
        },
    }


# ─── The decorator's event loop ───────────────────────────────────────
#
# The decorator is synchronous, and the plugin is async. Every coroutine
# the decorator runs goes to ONE event loop per process, owned by a
# daemon thread. The cached plugin's HTTP client is built on that loop and
# used only there, so its pooled keep-alive connections stay valid across
# invocations (a fresh loop per call left them bound to a closed loop).
# The calling thread waits for a bounded time; anything that cannot
# finish in that time is refused.

#: The longest a decorated invocation waits for one step (opening the
#: run, the decision, closing the run) when no Lambda context gives a
#: remaining time. The same as the client's default request timeout.
_DEFAULT_STEP_TIMEOUT_S = 30.0

#: Kept back from the Lambda's remaining time, so a refusal is returned
#: before Lambda ends the invocation.
_LAMBDA_TIME_MARGIN_S = 0.5

#: How long an idle pooled connection to the server may be reused. A
#: connection left idle while the Lambda environment was frozen is
#: dropped once it is older than this, instead of being reused. Below
#: common load-balancer idle timeouts.
_KEEPALIVE_EXPIRY_S = 30.0


class StepTimeout(TimeoutError):
    """A step of a decorated invocation did not finish within its bound
    (the Lambda's remaining time less a margin, or the default step
    timeout). The step is cancelled and the invocation is refused."""


class LoopReentryRefused(RuntimeError):
    """A decorated handler was called on the decorator's own event loop
    thread. Waiting there would wait on itself, so the call is refused."""


class LoopStoppedRefused(RuntimeError):
    """The decorator's event loop thread stopped while a step waited for
    it. The call is refused; the next call builds a new loop."""


class _LoopRunner:
    """One daemon thread running one event loop, for one process."""

    def __init__(self) -> None:
        self.pid = os.getpid()
        self.loop = asyncio.new_event_loop()
        started = threading.Event()

        def _main() -> None:
            asyncio.set_event_loop(self.loop)
            started.set()
            self.loop.run_forever()

        self.thread = threading.Thread(
            target=_main, name="watchlight-bedrock-loop", daemon=True
        )
        self.thread.start()
        started.wait()

    def usable(self) -> bool:
        return (
            self.pid == os.getpid()
            and self.thread.is_alive()
            and not self.loop.is_closed()
        )


_LOOP_RUNNER: Optional[_LoopRunner] = None
_LOOP_LOCK = threading.Lock()


def _loop_runner() -> _LoopRunner:
    """The process's loop runner, built on first use.

    A process whose pid differs from the one the runner was built in is a
    forked child: it builds its own loop thread and drops every cached
    plugin, so it never uses a client (or a pooled connection) of its
    parent. A runner whose thread has stopped is replaced the same way.
    """
    global _LOOP_RUNNER
    with _LOOP_LOCK:
        runner = _LOOP_RUNNER
        if runner is None or not runner.usable():
            if runner is not None:
                # The cached plugins' clients belong to the old loop (or
                # to the parent process): never reuse them.
                with _PLUGIN_CACHE_LOCK:
                    _PLUGIN_CACHE.clear()
            runner = _LoopRunner()
            _LOOP_RUNNER = runner
        return runner


def _reset_after_fork() -> None:
    """In a forked child: forget the parent's loop thread (it does not
    exist in the child), its cached plugins and its locks, which another
    parent thread may have held at the fork."""
    global _LOOP_RUNNER, _LOOP_LOCK, _PLUGIN_CACHE_LOCK, _PENDING_LOCK
    _LOOP_LOCK = threading.Lock()
    _PLUGIN_CACHE_LOCK = threading.Lock()
    _PENDING_LOCK = threading.Lock()
    _PENDING.clear()
    _LOOP_RUNNER = None
    _PLUGIN_CACHE.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def _step_timeout(context: Any) -> float:
    """How long the caller may wait for one step, in seconds.

    The smaller of :data:`_DEFAULT_STEP_TIMEOUT_S` and the Lambda's
    remaining time (``context.get_remaining_time_in_millis()``) less
    :data:`_LAMBDA_TIME_MARGIN_S`. A context with no such method uses the
    default. A remaining time that cannot be read (the method raises, or
    returns something that is not a finite number) gives ``0``, so the
    step is refused.
    """
    getter = getattr(context, "get_remaining_time_in_millis", None)
    if getter is None or not callable(getter):
        return _DEFAULT_STEP_TIMEOUT_S
    try:
        remaining_ms = getter()
    except Exception:  # noqa: BLE001 — unreadable means no time left
        return 0.0
    if isinstance(remaining_ms, bool) or not isinstance(remaining_ms, (int, float)):
        return 0.0
    if not math.isfinite(remaining_ms):
        return 0.0
    return max(0.0, min(_DEFAULT_STEP_TIMEOUT_S, remaining_ms / 1000.0 - _LAMBDA_TIME_MARGIN_S))


#: How often a waiting caller checks that the loop thread is still alive.
_LIVENESS_CHECK_S = 0.25


class _Handoff:
    """Hands a step's result to exactly one side: the caller still
    waiting for it, or, once the caller has given up, ``on_abandoned``.

    Both sides decide under one lock, so a result that arrives just as
    the wait runs out is never dropped: whichever side comes second sees
    what the first did.
    """

    def __init__(
        self,
        on_abandoned: Optional[Callable[[Any], Any]],
        runner: Optional["_LoopRunner"] = None,
        owner: Any = None,
    ) -> None:
        self.lock = threading.Lock()
        self.on_abandoned = on_abandoned
        # The loop the step ran on: a cleanup runs there, never on a
        # loop rebuilt since (whose clients are other objects).
        self.runner = runner
        self.owner = owner
        self.abandoned = False
        self.delivered = False
        self.result: Any = None

    async def guard(self, coro) -> Any:
        result = await coro
        with self.lock:
            if not self.abandoned:
                self.delivered = True
                self.result = result
                return result
        # The caller already gave up: clean up here, on the loop.
        self._clean_up(result)
        return result

    def abandon(self) -> Tuple[bool, Any]:
        """Called by the caller when it stops waiting. Returns
        ``(delivered, result)``: whether the step had already finished."""
        with self.lock:
            self.abandoned = True
            return self.delivered, self.result

    def _clean_up(self, result: Any) -> None:
        if self.on_abandoned is None:
            return
        try:
            cleanup = self.on_abandoned(result)
        except Exception as e:  # noqa: BLE001 — cleanup is best-effort
            logger.warning("cleaning up an abandoned Watchlight step failed: %s", type(e).__name__)
            return
        if cleanup is not None:
            _schedule(
                cleanup,
                "cleaning up an abandoned Watchlight step",
                self.runner,
                owner=self.owner,
            )


#: Closes started by :func:`_schedule` that have not finished yet, oldest
#: first, each mapped to the plugin whose run it closes. Each removes
#: itself when it finishes.
_PENDING: "Dict[concurrent.futures.Future, Any]" = {}
_PENDING_LOCK = threading.Lock()

#: The most closes that may be in flight at once. Over it, a new
#: invocation waits for the oldest within its step bound, or is refused.
_MAX_PENDING = 64


def _pending(owner: Any = None) -> List[concurrent.futures.Future]:
    """The closes still in flight, oldest first; only ``owner``'s when
    given."""
    with _PENDING_LOCK:
        return [f for f, o in _PENDING.items() if owner is None or o is owner]


def _wait_for_close(future: Optional[concurrent.futures.Future], context: Any) -> None:
    """Wait for a run's close within the invocation's remaining time less
    the margin (at most :data:`_DEFAULT_STEP_TIMEOUT_S`; no wait when no
    time is left). The close is never cancelled: one that has not
    finished by then continues in the background, or, on Lambda, at the
    next thaw. Never raises and never changes the response."""
    if future is None:
        return
    try:
        runner = _LOOP_RUNNER
        if runner is not None and threading.get_ident() == runner.thread.ident:
            return  # waiting on the loop thread would wait on itself
        timeout = _step_timeout(context)
        if timeout > 0:
            concurrent.futures.wait([future], timeout=timeout)
        if not future.done():
            logger.warning(
                "the Watchlight run did not close within the invocation's "
                "remaining time; the close continues in the background"
            )
    except Exception as e:  # noqa: BLE001 — the response stands
        logger.warning("waiting for the Watchlight run to close failed: %s", type(e).__name__)


def _admit_new_run(plugin: Any, context: Any) -> Optional[str]:
    """Before a new run opens: the refusal reason, or ``None`` to go on.

    * With :data:`_MAX_PENDING` closes in flight, wait for the oldest
      within the step bound; refuse when they are still in flight.
    * With a Watchlight proxy configured, one run per process holds the
      proxy, so a previous invocation's close of this plugin must finish
      first: wait for it within the step bound; refuse when it is still
      closing.
    """
    runner = _LOOP_RUNNER
    if runner is not None and threading.get_ident() == runner.thread.ident:
        return None  # the step itself refuses a call on the loop thread
    deadline = time.monotonic() + _step_timeout(context)
    pending = _pending()
    if len(pending) >= _MAX_PENDING:
        oldest = pending[: len(pending) - _MAX_PENDING + 1]
        concurrent.futures.wait(oldest, timeout=max(0.0, deadline - time.monotonic()))
        if len(_pending()) >= _MAX_PENDING:
            logger.warning(
                "%d Watchlight run closes are still in flight; refusing a new run",
                len(_pending()),
            )
            return (
                "Too many earlier Watchlight runs of this process are still "
                "closing; refusing tool call."
            )
    if getattr(plugin, "connect_proxy_url", None):
        mine = _pending(plugin)
        if mine:
            concurrent.futures.wait(mine, timeout=max(0.0, deadline - time.monotonic()))
            if any(not f.done() for f in mine):
                logger.warning(
                    "the previous invocation's Watchlight run is still closing; "
                    "refusing a new run (one run per process holds the proxy)"
                )
                return (
                    "The previous invocation's Watchlight run is still closing; "
                    "refusing tool call."
                )
    return None


def _wait_for_pending(timeout: float) -> bool:
    """Wait up to ``timeout`` seconds for every close started by
    :func:`_schedule` to finish. Returns whether they all did."""
    deadline = time.monotonic() + timeout
    while True:
        with _PENDING_LOCK:
            pending = list(_PENDING)
        if not pending:
            return True
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        concurrent.futures.wait(pending, timeout=left)


def _schedule(
    coro,
    what: str,
    runner: Optional[_LoopRunner] = None,
    *,
    owner: Any = None,
) -> Optional[concurrent.futures.Future]:
    """Start ``coro`` on the decorator loop and return its future without
    waiting.

    Used to close a run: the close is never refused for lack of time and
    never cancelled. The caller may wait for it (see
    :func:`_wait_for_close`); otherwise it finishes in the background,
    or, on Lambda, when the environment thaws for the next invocation. A
    failure is logged. ``owner`` is the plugin whose run it closes.
    ``runner`` names the loop the run
    belongs to; when that loop is no longer usable (its thread stopped,
    or this is a forked child) the close is not attempted there and that
    is logged.
    """
    try:
        target = runner if runner is not None else _loop_runner()
        if not target.usable():
            coro.close()
            logger.warning("%s skipped: the loop it belongs to has stopped", what)
            return None
        future = asyncio.run_coroutine_threadsafe(coro, target.loop)
    except Exception as e:  # noqa: BLE001 — scheduling must not raise into the decorator
        coro.close()
        logger.warning("%s could not be started: %s", what, type(e).__name__)
        return None

    def _report(f: concurrent.futures.Future) -> None:
        with _PENDING_LOCK:
            _PENDING.pop(f, None)
        if f.cancelled():
            logger.warning("%s was cancelled", what)
        elif f.exception() is not None:
            logger.warning("%s failed: %s", what, type(f.exception()).__name__)

    with _PENDING_LOCK:
        _PENDING[future] = owner
    future.add_done_callback(_report)
    return future


def _run(
    coro,
    context: Any = None,
    *,
    runner: Optional[_LoopRunner] = None,
    on_abandoned: Optional[Callable[[Any], Any]] = None,
    owner: Any = None,
):
    """Run an async coroutine from the sync Lambda handler.

    The coroutine runs on the process's decorator loop (see
    :func:`_loop_runner`), and this thread waits at most
    :func:`_step_timeout` seconds for it. Fail closed:

    * on the loop thread itself it raises :class:`LoopReentryRefused`
      at once, without running the coroutine;
    * with no time left it raises :class:`StepTimeout` without
      running the coroutine;
    * when the wait runs out, the coroutine is cancelled and it raises
      :class:`StepTimeout`;
    * when the loop thread stops while it waits, it raises
      :class:`LoopStoppedRefused`.

    ``on_abandoned(result)`` is called with the result of a step that
    finished after the caller stopped waiting (it may finish between the
    end of the wait and the cancel). It may return a coroutine, which is
    started on the same loop without waiting (see :func:`_schedule`): the
    bootstrap uses it to close a run nobody will use.

    It works whether or not the calling thread has a running event loop
    of its own, and from any number of threads at once.
    """
    if runner is None:
        runner = _loop_runner()
    if threading.get_ident() == runner.thread.ident:
        coro.close()
        raise LoopReentryRefused(
            "a decorated handler was called on the Watchlight decorator's "
            "event loop thread; refusing instead of waiting on itself"
        )
    timeout = _step_timeout(context)
    if timeout <= 0:
        coro.close()
        raise StepTimeout(
            "no time is left in this invocation for the Watchlight step; refusing"
        )
    if not runner.usable():
        coro.close()
        raise LoopStoppedRefused("the Watchlight decorator's event loop has stopped; refusing")
    handoff = _Handoff(on_abandoned, runner, owner)
    future = asyncio.run_coroutine_threadsafe(handoff.guard(coro), runner.loop)
    deadline = time.monotonic() + timeout
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                return future.result(timeout=min(left, _LIVENESS_CHECK_S))
            except concurrent.futures.TimeoutError:
                if future.done():
                    # It finished as this slice of the wait ended: its
                    # result, or the step's own error, as it is.
                    return future.result()
                if not runner.usable():
                    _give_up(future, handoff, runner)
                    raise LoopStoppedRefused(
                        "the Watchlight decorator's event loop stopped during the "
                        "step; refusing"
                    ) from None
    except BaseException:
        if not future.done():
            _give_up(future, handoff, runner)
        raise
    # The wait ran out. The step may have finished in the meantime; it
    # is refused either way, and a finished result goes to on_abandoned.
    late = _give_up(future, handoff, runner)
    raise StepTimeout(
        f"the Watchlight step did not finish within {timeout:.3f}s"
        + (" (it finished just after)" if late else "; it was cancelled")
        + " and the call is refused"
    )


def _give_up(future: concurrent.futures.Future, handoff: _Handoff, runner: _LoopRunner) -> bool:
    """Stop waiting for ``future``: cancel it, and pass a result that
    already arrived to ``on_abandoned``. Returns whether one had."""
    delivered, result = handoff.abandon()
    future.cancel()
    if delivered:
        handoff._clean_up(result)
    return delivered


def _apply_keepalive_expiry(client: Any) -> None:
    """Set the idle expiry of ``client``'s pooled connections to
    :data:`_KEEPALIVE_EXPIRY_S`.

    httpx takes the expiry only when the client is built, and the client
    is built inside ``watchlight-agent-sdk``, so it is set on the
    client's connection pool. When the pool is not the expected shape
    (no pool, or no ``_keepalive_expiry`` attribute holding a number or
    ``None``) nothing is set and that is logged; the client keeps
    httpx's own expiry (5 s, shorter). A stale connection then still
    fails as a transport error, which refuses the call.
    """
    pool = getattr(getattr(client, "_transport", None), "_pool", None)
    if pool is None or not hasattr(pool, "_keepalive_expiry"):
        logger.warning(
            "could not set the keep-alive expiry of the Watchlight client "
            "(unexpected connection pool); it keeps the httpx default"
        )
        return
    current = pool._keepalive_expiry
    if isinstance(current, bool) or not (current is None or isinstance(current, (int, float))):
        logger.warning(
            "could not set the keep-alive expiry of the Watchlight client "
            "(unexpected expiry value); it keeps the httpx default"
        )
        return
    pool._keepalive_expiry = _KEEPALIVE_EXPIRY_S


# ─── Re-exports from core for backwards-compat ────────────────────────

__all__ = [
    "WatchlightBedrockPlugin",
    "RunHandle",
    "watchlight_bedrock_action",
    "parse_bedrock_event",
    "PlanResult",
    "PreflightResult",
    "WatchlightError",
    "AgentNotRegistered",
    "GovernanceUnavailable",
    "governance_mode",
]
