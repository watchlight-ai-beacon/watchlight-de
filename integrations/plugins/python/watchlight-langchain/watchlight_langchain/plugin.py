"""``WatchlightLangChainPlugin``: governance for LangChain v1 ``create_agent``.

The plugin holds the backend (the Developer Edition engine in process, or
the Watchlight server), the run configuration and the provider-hosted tool
settings. :func:`watchlight_langchain.create_governed_agent` builds an agent
governed by it: every invocation of that agent opens one governed run, every
tool call is decided before it runs, and every model call is checked before
its provider request is sent.

``start_run`` opens a run for code outside an agent
(``async with await plugin.start_run(agent_slug) as handle``), on which
``handle.authorize_action(...)`` asks for a decision.
"""

from __future__ import annotations

import contextvars
import math
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Union
from uuid import UUID

from watchlight_core import (
    AgentNotRegistered,
    ApdpClient,
    BaseRunHandle,
    DeclaredRootRefused,
    GovernanceBackend,
    GovernanceTelemetry,
    GovernanceUnavailable,
    WatchlightContractError,
    application_id_from_env,
    get_logger,
    load_default_credential,
    publish_and_export,
    require_manifest,
    resolve_application_id,
    resolve_intent_enforcement_mode,
)
from watchlight_core import langchain_backstop, provider_sdk_gate, root_admission
from watchlight_core import langchain_tool_backstop as backstop
from watchlight_core.backend import RunRef, egress_binding_for
from watchlight_core.errors import DECLARED_ROOT_UNSUPPORTED
from watchlight_core.otlp import WatchlightOtlpExporter, run_exporter_for
from watchlight_core.scope import ResourceMatcher

from ._lifecycle import OWNER, track_explicit_run

logger = get_logger("watchlight_langchain")

#: ``metadata.source`` of the child lifecycle events a spawn emits.
_SPAWN_PROVENANCE_TAG = "langchain.spawn"

#: ``metadata.source`` of the observation events a run publishes.
_OBSERVATION_SOURCE = "langchain.workload"


#: The default bound of a run's session, and of a run paused at an interrupt.
DEFAULT_TTL_SECONDS = 3600

#: The default local timer of a sub-agent whose grant names no time limit.
DEFAULT_SUBAGENT_TIMEOUT_SECONDS = 600


class BackendNotConfigured(WatchlightContractError, ValueError):
    """The plugin was built with no governance backend.

    A configuration error, raised before anything is built or contacted:
    by the constructor with no ``governance=``, no ``apdp_url=`` and no
    ``WATCHLIGHT_APDP_URL``, and by :meth:`WatchlightLangChainPlugin.from_env`
    with no ``WATCHLIGHT_APDP_URL``. It is a :class:`watchlight_core.WatchlightContractError`
    and a ``ValueError``, never a :class:`GovernanceUnavailable`: no run
    exists, so nothing halts."""


#: Raised as :class:`BackendNotConfigured` when the plugin is built with no
#: backend: no ``governance=``, no ``apdp_url=`` and no
#: ``WATCHLIGHT_APDP_URL``.
NO_BACKEND_MESSAGE = (
    "WatchlightLangChainPlugin needs a governance backend, and none is "
    "configured. For the Developer Edition, pass one built in this process: "
    "WatchlightLangChainPlugin(governance=InProcessClient(policies)), with "
    "InProcessClient from watchlight_core. For Enterprise, pass apdp_url=, or "
    "set WATCHLIGHT_APDP_URL with the plugin credential (WATCHLIGHT_PLUGIN_TOKEN "
    "and WATCHLIGHT_TENANT_ID). Nothing was contacted."
)

#: Raised as :class:`BackendNotConfigured` by
#: :meth:`WatchlightLangChainPlugin.from_env` when ``WATCHLIGHT_APDP_URL``
#: is not set.
FROM_ENV_NO_URL_MESSAGE = (
    "WatchlightLangChainPlugin.from_env() needs WATCHLIGHT_APDP_URL, and it is "
    "not set. For Enterprise, set WATCHLIGHT_APDP_URL with the plugin "
    "credential (WATCHLIGHT_PLUGIN_TOKEN and WATCHLIGHT_TENANT_ID). For the "
    "Developer Edition, build the plugin in code instead: "
    "WatchlightLangChainPlugin(governance=InProcessClient(policies)), with "
    "InProcessClient from watchlight_core. Nothing was contacted."
)


def _check_ttl(ttl_seconds: Any) -> int:
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds < 1:
        raise ValueError("ttl_seconds must be a positive whole number of seconds")
    return ttl_seconds


class RunHandle(BaseRunHandle):
    """A governed LangChain run.

    Inherits the lifecycle (``authorize_action``, ``complete``,
    ``terminate``, the async context manager) from
    :class:`watchlight_core.BaseRunHandle`. ``spawn_subagent`` resolves the
    child's registry slug and emits the child's ``execution_started``; the
    server decides the spawn and records it.
    """

    _observation_source = _OBSERVATION_SOURCE

    #: Set on a spawned child; ``None`` on a root run.
    spawned_execution_id: Optional[str] = None
    spawn_started_at: Optional[float] = None
    #: The root run's live count for the provider SDK gate (see
    #: :meth:`_count_live_for_hosted_gate`); ``None`` once released.
    _hosted_gate_live: Optional[Any] = None

    def _count_live_for_hosted_gate(self) -> None:
        """Count this run as a live governed run for the provider SDK gate
        until it closes. While it counts, a provider request made outside a
        governed model call that binds a tool is refused. Raises
        :class:`GovernanceUnavailable` when a Watchlight wrap was replaced.

        The attachment is made in a throwaway copy of the context: its run
        marker is visible to no code, so the release is safe from any
        context. Each governed model call marks itself (the gate
        middleware's model wrap)."""
        if self._hosted_gate_live is not None:
            return
        langchain_backstop.install()
        if not langchain_backstop.intact():
            raise GovernanceUnavailable(
                "the Watchlight LangChain model-call wrap was replaced; refusing the run"
            )
        self._hosted_gate_live = contextvars.copy_context().run(
            provider_sdk_gate.attach_run,
            self,
            registered_mcp_servers=getattr(self._plugin, "registered_mcp_servers", None),
        )

    def _release_hosted_gate(self) -> None:
        """Stop counting this run as live. Idempotent, synchronous and safe
        from any context, so a close that is cancelled still releases it."""
        attachment, self._hosted_gate_live = self._hosted_gate_live, None
        if attachment is not None:
            provider_sdk_gate.detach_run(attachment)

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        try:
            return await super().__aexit__(exc_type, exc_val, exc_tb)
        finally:
            self._release_hosted_gate()

    async def spawn_subagent(  # type: ignore[override]
        self,
        child_agent_slug: Union[str, UUID],
        *,
        child_intent: Any,
        allowed_tools: Optional[List[str]] = None,
        allowed_resources: Optional[List[Union[ResourceMatcher, str]]] = None,
        allowed_intents: Optional[List[str]] = None,
        max_depth: Optional[int] = None,
        time_budget_seconds: Optional[int] = None,
    ) -> "RunHandle":
        """Open a governed sub-agent run under this run.

        Resolves ``child_agent_slug`` to the agent's id, then asks the
        server for the child run. A requested scope that is not within this
        run's is refused with :class:`ScopeAttenuationDenied`. Omitted scope
        arguments grant the child nothing. Raises
        :class:`AgentNotRegistered` for an unknown slug.
        """
        if isinstance(child_agent_slug, UUID):
            child_uuid = child_agent_slug
        else:
            try:
                child_uuid = UUID(str(child_agent_slug))
            except (ValueError, TypeError):
                resolved = await self._plugin.apdp.resolve_agent(str(child_agent_slug))
                if resolved is None:
                    raise AgentNotRegistered(
                        f"Sub-agent {child_agent_slug!r} is not registered "
                        f"with Watchlight. Register it before spawning."
                    )
                child_uuid = UUID(resolved["id"])
        child = await super().spawn_subagent(
            child_uuid,
            child_intent=child_intent,
            allowed_tools=allowed_tools,
            allowed_resources=allowed_resources,
            allowed_intents=allowed_intents,
            max_depth=max_depth,
            time_budget_seconds=time_budget_seconds,
        )
        if not isinstance(child, RunHandle):  # pragma: no cover - the base mints type(self)
            raise GovernanceUnavailable("the sub-agent run handle has an unexpected type")
        child.spawned_execution_id = child.execution_id
        child.spawn_started_at = time.monotonic()
        await _emit_child_lifecycle(
            plugin=self._plugin,
            event_type="execution_started",
            execution_id=child.execution_id,
            agent_id=child.agent_uuid,
            session_id=child.session_id,
            parent_execution_id=self.execution_id,
            root_execution_id=child.root_execution_id,
            payload={
                "principal": {"principal_type": "agent", "id": child.agent_uuid},
                "depth": child.depth,
            },
            run=child.run,
        )
        child.mark_execution_started_emitted(child.execution_id)
        return child

    def _spawn_duration_ms(self) -> int:
        if self.spawn_started_at is None:
            return 0
        return max(0, int((time.monotonic() - self.spawn_started_at) * 1000))

    async def complete(self) -> None:
        try:
            if not self._completed and self.spawned_execution_id is not None:
                self.mark_execution_completed_emitted()
                await _emit_child_lifecycle(
                    plugin=self._plugin,
                    event_type="execution_completed",
                    execution_id=self.spawned_execution_id,
                    agent_id=self.agent_uuid,
                    session_id=self.session_id,
                    parent_execution_id=self.parent_execution_id,
                    root_execution_id=self.root_execution_id,
                    payload={
                        "duration_ms": self._spawn_duration_ms(),
                        "actions_taken": self._plugin.last_actions_allowed,
                        "actions_denied": self._plugin.last_actions_denied,
                    },
                    run=self.run,
                )
            await super().complete()
        finally:
            self._release_hosted_gate()

    async def terminate(self, reason: str = "manual") -> None:
        try:
            if not self._completed and self.spawned_execution_id is not None:
                self.mark_execution_failed_emitted()
                await _emit_child_lifecycle(
                    plugin=self._plugin,
                    event_type="execution_failed",
                    execution_id=self.spawned_execution_id,
                    agent_id=self.agent_uuid,
                    session_id=self.session_id,
                    parent_execution_id=self.parent_execution_id,
                    root_execution_id=self.root_execution_id,
                    payload={"error": reason[:240], "policy_denied": False},
                    run=self.run,
                )
            await super().terminate(reason=reason)
        finally:
            self._release_hosted_gate()


async def _emit_child_lifecycle(
    *,
    plugin: Any,
    event_type: str,
    execution_id: str,
    agent_id: str,
    session_id: str,
    parent_execution_id: Optional[str],
    root_execution_id: Optional[str],
    payload: Dict[str, Any],
    run: Optional[RunRef],
) -> None:
    """Publish a spawned child's lifecycle event with the child's own run
    credential. The plugin emits no spawn event: the server records the
    spawn. Best-effort: a lost event never stops the run.

    It goes through core's ``publish_and_export``, with the plugin's
    exporter or, with none, the one built from ``WL_OTLP_*``: the event is
    exported only once the backend accepted it, and never twice (the
    exporter skips an ``event_id`` it already exported)."""
    event = {
        "event_id": f"evt_{uuid.uuid4()}",
        "event_type": event_type,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "execution_id": execution_id,
        "agent_id": agent_id,
        "session_id": session_id,
        "tenant_id": getattr(plugin, "tenant_id", None),
        "parent_execution_id": parent_execution_id,
        "root_execution_id": root_execution_id,
        "metadata": {
            "source": _SPAWN_PROVENANCE_TAG,
            "kind": f"child_{event_type.split('_', 1)[1]}",
        },
        "payload": dict(payload),
    }
    try:
        await publish_and_export(plugin.apdp, run, [event], run_exporter_for(plugin))
    except Exception:  # noqa: BLE001 - observability is best-effort
        logger.debug("child lifecycle emission failed", exc_info=True)


class WatchlightLangChainPlugin(GovernanceTelemetry):
    """Governance plugin for LangChain v1 ``create_agent`` agents.

    Build agents with :func:`watchlight_langchain.create_governed_agent`.

    The plugin needs a backend, named at construction: ``governance=`` (a
    backend such as :class:`watchlight_core.InProcessClient`, the Developer
    Edition engine in this process), or the Enterprise server's URL in
    ``apdp_url=`` or ``WATCHLIGHT_APDP_URL``. With none of the three,
    construction raises :class:`BackendNotConfigured` (a ``ValueError``)
    and nothing is contacted. ``intent_enforcement_mode`` (or
    ``WATCHLIGHT_INTENT_ENFORCEMENT_MODE``) must be ``brownfield`` or
    ``greenfield``; any other value raises ``ValueError``.

    ``registered_mcp_servers`` maps a remote MCP server URL to the name
    policy sees (``Resource::"mcp://<name>/"``); a server not listed is
    refused before any decision. ``allowed_model_classes``
    (``"module:ClassName"``) names chat model classes a governed run may use
    beyond the known provider classes; an allowed class is plain chat only
    and may not bind tools.

    ``otlp_exporter`` (a :class:`watchlight_core.WatchlightOtlpExporter`)
    exports every event the plugin's runs publish, once the backend
    accepted it, to an OTLP/HTTP receiver. With ``None`` (the default) the
    process's exporter built from ``WL_OTLP_*`` is used, which is off unless
    ``WL_OTLP_PROFILE`` and ``WL_OTLP_ENDPOINT`` are set. Export never
    changes a decision or lineage.
    """

    #: Invariant 19: every provider-hosted tool a model call in a governed
    #: run sends is authorized before the request is sent. The conformance
    #: hook sends its probe through the first supported provider SDK that is
    #: installed (``anthropic``, ``openai`` or ``google-genai``); the probe
    #: sets the provider from it, so none is named here.
    supports_hosted_tools = True
    hosted_tool_provider: Optional[str] = None

    async def conformance_hosted_tool_call(self, probe: Any) -> None:
        """Invariant 19: one governed model call of ``probe.request``
        through the gate middleware's own model-call wrap."""
        from ._hosted_tool_probe import hosted_tool_call

        await hosted_tool_call(self, probe)

    def __init__(
        self,
        apdp_url: Optional[str] = None,
        tenant_id: Optional[str] = None,
        apdp_api_key: Optional[str] = None,
        log_decisions: bool = True,
        connect_proxy_url: Optional[str] = None,
        intent_enforcement_mode: Optional[str] = None,
        application_id: Optional[str] = None,
        governance: Optional[GovernanceBackend] = None,
        registered_mcp_servers: Optional[Dict[str, str]] = None,
        allowed_model_classes: Optional[List[str]] = None,
        child_intent_category: Optional[str] = None,
        subagent_timeout_seconds: float = DEFAULT_SUBAGENT_TIMEOUT_SECONDS,
        otlp_exporter: Optional[WatchlightOtlpExporter] = None,
    ) -> None:
        super().__init__()
        if otlp_exporter is not None and not isinstance(otlp_exporter, WatchlightOtlpExporter):
            raise TypeError("otlp_exporter must be a watchlight_core.WatchlightOtlpExporter or None")
        #: The OpenTelemetry exporter every event of this plugin's runs goes
        #: to once the backend accepted it. ``None``: the process's exporter
        #: built from ``WL_OTLP_*`` (off unless ``WL_OTLP_PROFILE`` and
        #: ``WL_OTLP_ENDPOINT`` are set).
        self.otlp_exporter: Optional[WatchlightOtlpExporter] = otlp_exporter
        if (
            isinstance(subagent_timeout_seconds, bool)
            or not isinstance(subagent_timeout_seconds, (int, float))
            or not math.isfinite(subagent_timeout_seconds)
            or not subagent_timeout_seconds >= 1
        ):
            raise ValueError("subagent_timeout_seconds must be a finite number of seconds of 1 or more")
        #: The local timer of a sub-agent whose grant names neither a
        #: budget nor a deadline. A ceiling in this process only: it is
        #: never sent as a named budget.
        self.subagent_timeout_seconds = subagent_timeout_seconds
        if child_intent_category is not None and (
            not isinstance(child_intent_category, str) or not child_intent_category.strip()
        ):
            raise ValueError("child_intent_category must be a non-empty string or None")
        #: The intent category a spawned sub-agent declares when its
        #: ``plugin.subagent`` names none.
        self.child_intent_category = child_intent_category
        self.registered_mcp_servers: Optional[Dict[str, str]] = (
            dict(registered_mcp_servers) if registered_mcp_servers is not None else None
        )
        # A malformed entry raises ValueError here.
        self.allowed_model_classes = sorted(
            langchain_backstop.model_class_names(allowed_model_classes)
        )
        # Backend: never a default server. With no ``governance=``, the
        # server URL is ``apdp_url=``, else ``WATCHLIGHT_APDP_URL``; with
        # neither, construction refuses before anything is contacted.
        if governance is None:
            if apdp_url is None:
                apdp_url = os.getenv("WATCHLIGHT_APDP_URL")
            if not isinstance(apdp_url, str) or not apdp_url.strip():
                raise BackendNotConfigured(NO_BACKEND_MESSAGE)
            apdp_url = apdp_url.strip()
        # Credential: an explicit key wins; else the default credential
        # (WATCHLIGHT_PLUGIN_TOKEN and friends). One that is present but
        # incomplete raises CredentialNotFound; with none, the client sends
        # none and the server refuses. A caller-supplied backend (Developer
        # Edition) reads no credential.
        credential = (
            load_default_credential("watchlight_langchain")
            if apdp_api_key is None and governance is None
            else None
        )
        if governance is not None:
            # SECURITY: a supplied backend bypasses ApdpClient's channel
            # check. InProcessClient makes no network calls; a custom
            # networked backend must secure its own transport.
            self.apdp = governance
        elif credential is not None:
            self.apdp = ApdpClient(apdp_url, credential=credential)
        else:
            self.apdp = ApdpClient(apdp_url, api_key=apdp_api_key)
        self.tenant_id = tenant_id
        self.log_decisions = log_decisions
        self.connect_proxy_url = connect_proxy_url or os.getenv("WATCHLIGHT_PROXY_URL")
        # Explicit configuration only, never inferred from prompts. A
        # non-UUID raises ValueError.
        self.application_id = (
            resolve_application_id(application_id) or application_id_from_env()
        )
        self.intent_enforcement_mode = resolve_intent_enforcement_mode(
            intent_enforcement_mode
        )
        from watchlight_core import default_kill_signal_registry

        self.kill_signal_registry = default_kill_signal_registry()

    def subagent(
        self,
        agent: Any,
        *,
        name: str,
        description: str,
        agent_slug: str,
        scope: Any,
        child_intent: Optional[str] = None,
    ) -> Any:
        """A governed sub-agent tool: the governed form of a sub-agent
        called as a tool.

        Args:
            agent: A graph built by
                :func:`watchlight_langchain.create_governed_subagent` for
                this plugin. Anything else is refused.
            name: The tool name the model calls (letters, digits, ``_``,
                ``-``).
            description: What the sub-agent does. The model reads it, and it
                is the sub-agent's declared objective (never the model's
                request text).
            agent_slug: The registered agent the sub-agent runs as.
            scope: Required. A ``RequestedScope`` (or a mapping of its five
                fields): what the sub-agent may do. ``RequestedScope()``
                grants nothing. Refused at construction when it names a tool
                the sub-agent does not have.
            child_intent: The sub-agent's intent category. Defaults to the
                plugin's ``child_intent_category``, then to the parent's.

        Each call asks the server to spawn the sub-agent with this scope. A
        refused spawn never runs it. The tool takes one string,
        ``request`` (at most 32 KiB), the sub-agent's only message, and
        returns the text of its last answer. Raises
        :class:`GovernanceUnavailable` for a refused configuration.
        """
        from .subagents import build_subagent_tool

        return build_subagent_tool(
            self,
            agent,
            name=name,
            description=description,
            agent_slug=agent_slug,
            scope=scope,
            child_intent=child_intent,
        )

    @classmethod
    def from_env(cls) -> "WatchlightLangChainPlugin":
        """Build the plugin from the environment.

        ``WATCHLIGHT_APDP_URL`` (the server URL) is required; a missing one
        raises :class:`BackendNotConfigured` (a ``ValueError``) rather than
        defaulting to localhost. ``WATCHLIGHT_TENANT_ID`` and ``WATCHLIGHT_PROXY_URL`` are
        read when set; the credential, ``WATCHLIGHT_APPLICATION_ID`` and
        ``WATCHLIGHT_INTENT_ENFORCEMENT_MODE`` are read by the constructor.
        """
        apdp_url = os.getenv("WATCHLIGHT_APDP_URL")
        if not apdp_url or not apdp_url.strip():
            raise BackendNotConfigured(FROM_ENV_NO_URL_MESSAGE)
        return cls(
            apdp_url=apdp_url,
            tenant_id=os.getenv("WATCHLIGHT_TENANT_ID"),
            connect_proxy_url=os.getenv("WATCHLIGHT_PROXY_URL"),
        )

    async def start_run(
        self,
        agent_slug: str,
        goal_id: Optional[str] = None,
        max_actions: Optional[int] = None,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        application_id: Optional[str] = None,
    ) -> RunHandle:
        """Open a governed run for code outside an agent::

            async with await plugin.start_run("research-agent") as handle:
                allowed = await handle.authorize_action("read", "dataset")

        While another LangChain-governing Watchlight plugin has a run live
        or opening in this process, the run is refused with
        :class:`OtherPluginGoverns`. Until it completes, the run counts as a
        live governed run of this plugin: another plugin's run is refused, a
        governed agent started outside it is refused (declare independent
        roots with ``root_run()``), and a LangChain tool start or
        tool-binding model call in the process that no governed agent
        authorized is refused.

        Fail-closed: an unknown slug raises :class:`AgentNotRegistered`; a
        backend that does not open the session, a missing manifest or egress
        that cannot be governed raises :class:`GovernanceUnavailable`.
        """
        with backstop.owner_claim(OWNER):
            handle = await self._open_run(
                agent_slug,
                goal_id=goal_id,
                max_actions=max_actions,
                ttl_seconds=ttl_seconds,
                application_id=application_id,
            )
            root_admission.register_run(handle)
            track_explicit_run(handle)
            return handle

    async def _open_run(
        self,
        agent_slug: str,
        *,
        goal_id: Optional[str] = None,
        max_actions: Optional[int] = None,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        application_id: Optional[str] = None,
        declared_root: Optional[Sequence[str]] = None,
    ) -> RunHandle:
        """Resolve the slug, open the session, fetch the pre-flight
        manifest and, when configured, install the egress sidecar. Any
        failure after the session opened closes it and propagates."""
        _check_ttl(ttl_seconds)
        if not isinstance(agent_slug, str) or not agent_slug.strip():
            raise ValueError("agent_slug must be a non-empty string")
        self._reset_telemetry()

        resolved = await self.apdp.resolve_agent(agent_slug)
        if resolved is None:
            raise AgentNotRegistered(
                f"Agent '{agent_slug}' is not registered with Watchlight. "
                f"Register the agent before invoking it."
            )
        agent_uuid = resolved["id"]
        app_id = resolve_application_id(application_id) or self.application_id
        session = await self.apdp.create_session(
            agent_id=agent_uuid,
            goal_id=goal_id,
            max_actions=max_actions,
            ttl_seconds=ttl_seconds,
            metadata={"framework": "langchain", "tenant_id": self.tenant_id},
            **({"application_id": app_id} if app_id is not None else {}),
            **({"declared_root": list(declared_root)} if declared_root is not None else {}),
        )
        if session is None:
            raise GovernanceUnavailable(
                "The server did not accept the session create. Check that the "
                "server is reachable and fully configured."
            )
        try:
            if declared_root is not None and not session.declared_root:
                raise DeclaredRootRefused(
                    "The server opened the session without confirming the "
                    "declared root (it may not support declared roots), so "
                    "the session was closed and the agent was not started.",
                    code=DECLARED_ROOT_UNSUPPORTED,
                )
            manifest = await self.apdp.get_manifest(agent_uuid, goal_id=goal_id, run=session.run)
            governance_level = require_manifest(manifest, agent_id=agent_uuid)
            egress = egress_binding_for(self.apdp, session.run)
            if self.connect_proxy_url:
                if egress is None:
                    raise GovernanceUnavailable(
                        "A Watchlight proxy URL is configured but the server issued no "
                        "proxy token for this session; refusing to run with direct egress."
                    )
                from watchlight_core import SidecarRunActive, install_sidecar

                try:
                    install_sidecar(
                        self.connect_proxy_url,
                        egress.proxy_authorization(),
                        governed_proxy_hosts=(manifest or {}).get("governed_proxy_hosts"),
                        ca_cert=os.getenv("WATCHLIGHT_PROXY_CA_CERT"),
                        egress=egress,
                    )
                except SidecarRunActive:
                    raise
                except Exception as e:  # noqa: BLE001 - any failure refuses
                    raise GovernanceUnavailable(
                        "The Watchlight proxy CONNECT sidecar could not be installed "
                        f"({type(e).__name__}); refusing to run with direct egress."
                    ) from None
            self.last_governance_mode = governance_level
            self.last_session_id = session.session_id
            self.last_manifest = manifest
            if self.log_decisions:
                logger.info(
                    "[GOVERNANCE-MODE] %s - session=%s manifest=%s agent=%s",
                    self.last_governance_mode,
                    session.session_id,
                    bool(manifest),
                    agent_uuid,
                )
            return RunHandle(
                plugin=self,
                agent_uuid=agent_uuid,
                session_id=session.session_id,
                run_handle_id=session.root_run_handle_id,
                server_run_handle=session.root_run_handle_id is not None,
                run=session.run,
                egress=egress,
                execution_id=session.execution_id,
                goal_id=goal_id,
            )
        except BaseException as exc:
            try:
                await self.apdp.complete_session(session.run)
            except Exception as e:  # noqa: BLE001 - best-effort close
                logger.warning(
                    "closing refused session %s failed: %s (%s)",
                    session.session_id,
                    type(e).__name__,
                    type(exc).__name__,
                )
            raise


__all__ = ["WatchlightLangChainPlugin", "RunHandle", "OWNER", "DEFAULT_TTL_SECONDS"]
