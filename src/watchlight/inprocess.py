"""In-process governance backend for Watchlight framework plugins.

The Developer Edition runs the Watchlight framework plugins
(``watchlight-langgraph``, ``watchlight-pydantic-ai``, ``watchlight-claude-agent``,
…) against the compiled authorization engine **in-process**, with zero
infrastructure. The seam is one object: a ``GovernanceBackend``.

- **Production**: the plugin talks to a networked policy service over TLS
  (``ApdpClient``).
- **Developer Edition**: the plugin talks to :func:`in_process_backend` — the
  ``watchlight-engine`` (Cedar) embedded in your process, writing a local,
  value-free audit trail.

``WATCHLIGHT_APDP_URL`` selects between the two (see :func:`_select_backend_kwargs`).

**What the in-process backend records.** Every authorization decision a plugin
asks it for (``handle.authorize_action`` and everything built on it) writes one
value-free decision record — the same record, built by the same function
(:func:`watchlight._audit.decision_record`) and written through the same
:class:`~watchlight._audit.AuditTrail`, as :meth:`watchlight.Watchlight.authorize`.
A sub-agent's decision names the sub-agent as ``agent`` and carries the
delegation chain, root first, as ``actor_chain``. The run's
``execution_started`` / ``execution_completed`` lifecycle lines and the
sub-agent ``attenuation`` lines are written by the SDK's client, to the same
file, as before. A ``preflight_step`` is an advisory, read-only what-if (it does
not count toward the run's budget and gates nothing) and writes no record; the
gate is ``authorize_action``.

The plugin's handle refuses some calls itself, without a decision record from
the backend: every call after the run is quarantined, severed, terminated or
revoked; a call whose intent is not a typed intent (an objective and a
category), refused before any request; and a call with a term the backend
refused before deciding, which the handle turns into a deny. A plugin built by
``governed_plugin`` hands out run handles that record those refusals too
(:class:`_AuditedRunHandle`), including the children it spawns and the Claude
Agent SDK's native Task sub-agents. Two routes do not record those self-made
refusals: a handle read from ``watchlight_core.current_subagent_handle()`` (the
SDK's own handle), and a plugin you construct yourself around
:func:`in_process_backend`. Both still record every decision the backend makes.

    from watchlight.inprocess import in_process_backend
    from watchlight_langgraph import WatchlightLangGraphPlugin

    plugin = WatchlightLangGraphPlugin(
        governance=in_process_backend("watchlight.policy.json")
    )

Most users never import this directly — the per-framework helpers
(``watchlight.langgraph.governed_plugin`` etc.) call it for you.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import os
import sys
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple, Union

from . import principals
from ._audit import (
    _SMALL_FIELD_BYTES,
    UNCONFIGURED_AGENT,
    AuditSink,
    AuditTrail,
    _error_kind,
    _marker,
    decision_record,
)

#: How many ended runs the recording backend remembers, so a refusal recorded
#: after a run ends still names its agent. Oldest first out.
_MAX_ENDED_RUNS = 1024

# A local policy source: a path to a JSON policy file, or an in-memory list of
# ``{"name", "code"}`` Cedar policy objects. ``None`` loads no policies —
# fail-closed, so every action is denied until a policy permits it.
Policies = Optional[Union[str, "os.PathLike[str]", List[Dict[str, Any]]]]


def in_process_backend(
    policies: Policies = None,
    *,
    audit_path: Optional[str] = ".watchlight/audit.jsonl",
    audit_sink: Optional[AuditSink] = None,
    audit_sink_batch: Optional[int] = None,
    audit_sink_interval: Optional[float] = None,
) -> Any:
    """Build an in-process ``GovernanceBackend`` over the compiled engine.

    :param policies: a path to a JSON policy file (a list of
        ``{"name", "code"}`` objects, or ``{"policies": [...]}``), or that list
        in memory. ``None`` → no policies (fail-closed: everything denies).
    :param audit_path: local JSONL audit file. Value-free — argument VALUES
        never enter the trail, only the governance decision. Pass ``None`` to
        disable the local audit file.
    :param audit_sink: an additional destination for every DECISION record,
        with exactly the semantics of ``Watchlight(audit_sink=...)``: it receives
        its own copy of the fields the file line carries, after the file append;
        a failure is reported once on stderr and never changes a decision. A
        synchronous sink runs INSIDE the decision and adds its own time to it —
        and on this path the decision is made on the event loop, so a slow
        synchronous sink also blocks every other task on that loop. Use an
        async sink (an awaitable it returns is scheduled on the running loop,
        never awaited inline) or batching. The run lifecycle and attenuation
        lines go to the file only.
    :param audit_sink_batch: as ``Watchlight(audit_sink_batch=...)`` — hand the
        sink lists from a background worker, off the decision path.
    :param audit_sink_interval: as ``Watchlight(audit_sink_interval=...)``.
    :returns: a ``watchlight_core.InProcessClient`` — pass it to any Watchlight
        framework plugin via ``governance=``. Every ``authorize`` it answers
        writes one decision record (see the module docstring).

    Requires the Watchlight SDK (installed transitively by any framework extra,
    e.g. ``pip install 'watchlight[langgraph]>=0.15.1'``).
    """
    trail = AuditTrail(
        audit_path,
        audit_sink,
        sink_batch=audit_sink_batch,
        sink_interval=audit_sink_interval,
        no_destination_message=(
            "watchlight: audit_path is None and no audit_sink is configured — the plugin's "
            "decision records are discarded. Configure `audit_sink`, or pass an `audit_path`."
        ),
    )
    return _audited_client_class()(policies, audit_path=audit_path, trail=trail)


#: Record fields are stored exactly as given, as the direct path stores them:
#: ``json.dumps`` escapes every control character, and U+2028 / U+2029, so no
#: value can break or forge a line, and a field stored in full is one
#: ``counters()`` can match exactly. Agent names — the root's, passed to
#: ``start_run``, and a sub-agent's, often chosen by the framework or the model
#: — are recorded as given.

def _agent_reference(agent_id: str) -> str:
    """The principal recorded for a refusal the handle made itself:
    ``Agent::"<agent id>"``, with the id escaped by :func:`principals.agent`, so
    a quote in it can never make the record name another entity. An id the
    builder refuses is returned as it is; the record's own principal check then
    refuses it too, and the record carries the value-free marker instead."""
    try:
        return principals.agent(agent_id)
    except TypeError:
        return agent_id


def _refused_marker(value: Any) -> Dict[str, Any]:
    """The value-free stand-in for a plugin term that broke a name rule: its
    length in bytes and, as the audit funnel does, a digest only for a value
    longer than 256 bytes — a short name is never digested. A non-string has
    neither.

    Not cached: a cache would keep every distinct refused term in memory, and
    would need the term to be hashable, which a list, a dict or a ``str``
    subclass with a failing ``__hash__`` is not."""
    if not isinstance(value, str):
        return {"omitted": "refused"}
    size = len(str.encode(value, "utf-8", "surrogatepass"))
    if size <= _SMALL_FIELD_BYTES:
        return {"omitted": "refused", "bytes": size}
    return _marker(value, "refused")


def _not_a_decision_errors() -> Tuple[type, ...]:
    """The exceptions a governed call can raise that are NOT a decision: a
    caller bug the SDK refuses before anything is decided (an authorize outside
    ``async with``), raised as itself and never recorded, exactly as on the
    direct path. Every other way a governed call ends without the backend
    having recorded it is a refusal the handle made itself, and is recorded
    (see :class:`_AuditedRunHandle`)."""
    from watchlight_core import WatchlightContractError

    return (WatchlightContractError,)

#: The ``reason_code`` of the Deny appended when the handle refused an Allow
#: that landed after its run tree halted (governance could not be reached).
GOVERNANCE_HALTED = "governance_halted"
#: The ``reason_code`` of the Deny appended when the call was cancelled after
#: the backend answered Allow and before the handle returned it.
CALL_CANCELLED = "cancelled"


def _refused_by_the_halt(exc: BaseException) -> bool:
    """Whether ``exc`` is the SDK's refusal of a call on a halted run tree."""
    try:
        from watchlight_core import GOVERNANCE_UNAVAILABLE, GovernanceHalt
    except ImportError:  # an SDK without the halt
        return False
    return isinstance(exc, GovernanceHalt) and getattr(exc, "code", None) == GOVERNANCE_UNAVAILABLE


def _unran_allow_code(exc: BaseException) -> Optional[str]:
    """The ``reason_code`` for an Allow the call ended without returning, or
    ``None`` when ``exc`` is not such an end."""
    if _refused_by_the_halt(exc):
        return GOVERNANCE_HALTED
    if isinstance(exc, asyncio.CancelledError):
        return CALL_CANCELLED
    return None


#: The decisions the SDK's handle acts on as a halt, whatever the answer's
#: ``decision`` string says.
_HALTING_KINDS = frozenset({"quarantine", "terminate", "sever_subtree", "revoke"})


def _sdk_allows(result: Any) -> bool:
    """Whether the SDK's handle lets the action proceed on this backend answer,
    decided by the SDK's own functions in the order the handle applies them:
    the answer must pass ``authorize_response_problem``, parse with
    ``parse_authorization_decision`` into a decision that is not a halt, and
    reduce with ``AuthorizeResult.from_apdp`` to exactly ``allow``. Any doubt
    (an exception included) is ``False``: the record then says Deny."""
    try:
        from watchlight_core.decision import parse_authorization_decision
        from watchlight_core.results import AuthorizeResult, authorize_response_problem

        if authorize_response_problem(result) is not None:
            return False
        if parse_authorization_decision(result).kind in _HALTING_KINDS:
            return False
        return AuthorizeResult.from_apdp(result).is_allow()
    except Exception:  # noqa: BLE001 — an answer that cannot be read is a refusal
        return False


#: Set by the handle wrapper for the duration of one call. The backend marks
#: it when it writes the call's decision record; a call that ends with no
#: record written is one the handle decided itself, and the wrapper records it.
_CALL_MARKER: "contextvars.ContextVar[Optional[Dict[str, Any]]]" = contextvars.ContextVar(
    "watchlight_plugin_call", default=None
)


@functools.lru_cache(maxsize=None)
def _audited_client_class() -> Any:
    """The SDK's ``InProcessClient``, with one decision record per decision.

    Built on first use, because the SDK is an optional dependency: ``import
    watchlight`` must never require it."""
    try:
        from watchlight_core import InProcessClient
    except ImportError as exc:  # pragma: no cover - import-guard message
        raise ImportError(
            "in_process_backend requires the Watchlight SDK. Install a framework "
            "extra, e.g. `pip install 'watchlight[langgraph]>=0.15.1'`, or the SDK "
            "directly: `pip install 'watchlight-agent-sdk>=0.12.5,<0.13'`."
        ) from exc

    class AuditedInProcessClient(InProcessClient):  # type: ignore[misc, valid-type]
        """``InProcessClient`` that records every decision it makes.

        Only PUBLIC ``GovernanceBackend`` methods are overridden, and each calls
        the SDK's own implementation for the behaviour — the decision itself is
        never computed here. The overrides only observe: the agent's name
        (``resolve_agent``), which agent a session belongs to
        (``create_session``, ``spawn_subagent``), and the verdict
        (``authorize``). ``tests/integrations/test_plugin_decision_audit.py``
        lists the SDK client's public methods, so one added in a later SDK
        release fails a test until it is classified here."""

        def __init__(self, policies: Any = None, *, audit_path: Optional[str], trail: AuditTrail) -> None:
            super().__init__(policies, audit_path=audit_path)
            self._wl_trail = trail
            # agent id -> the name the run was started with, so a record names
            # the agent as the developer did ("research-agent"), like the direct
            # path's `agent`, rather than as its derived id.
            self._wl_agent_names: Dict[str, str] = {}
            # session id -> the delegation chain of agent ids, root first. A
            # root run's chain is its own agent; a sub-agent's is its parent
            # run's chain plus itself.
            self._wl_sessions: Dict[str, Tuple[str, ...]] = {}
            # run reference -> its session id. The SDK names a run by an opaque
            # reference; this is how a decision, a spawn or an end finds the
            # run's session and chain. Never the ids a request names.
            self._wl_runs: Dict[Any, str] = {}
            # Ended runs, bounded, so a refusal recorded after a run ends still
            # names its agent: run -> session id, and session id -> chain.
            self._wl_ended_runs: "OrderedDict[Any, str]" = OrderedDict()
            self._wl_ended_sessions: "OrderedDict[str, Tuple[str, ...]]" = OrderedDict()
            self._wl_warned_record = False

        # ── observation: who is acting ───────────────────────────────

        async def resolve_agent(self, slug: str) -> Optional[Dict[str, Any]]:
            agent = await super().resolve_agent(slug)
            if isinstance(agent, dict) and agent.get("id"):
                self._wl_agent_names[str(agent["id"])] = slug
            return agent

        async def create_session(self, agent_id: Optional[str] = None, *args: Any, **kwargs: Any) -> Any:
            # The SDK returns a ``SessionInfo``: the run reference, the session
            # id, the agent the run was opened as and a non-secret session
            # record. Since SDK 0.11 ``agent_id`` may be omitted (the run then
            # opens as the agent the backend is bound to); the record names
            # the agent the backend reports, never only the caller's words.
            info = await super().create_session(agent_id, *args, **kwargs)
            try:
                session_id = getattr(info, "session_id", None)
                opened_as = getattr(info, "agent_id", None) or agent_id
                if not opened_as:
                    raise LookupError("the session's agent is unknown")
                if session_id:
                    self._wl_sessions[str(session_id)] = (str(opened_as),)
                    self._wl_runs[info.run] = str(session_id)
            except Exception as exc:  # noqa: BLE001 — observing never changes the run
                self._wl_report_record_failure(exc)
            return info

        async def spawn_subagent(self, parent: Any, request: Dict[str, Any]) -> Dict[str, Any]:
            response = await super().spawn_subagent(parent, request)
            try:
                # The chain comes from the PARENT RUN the SDK spawned under,
                # never from the handle or agent ids the request names: the
                # SDK validated the spawn against that run, so its chain is
                # the one the child extends.
                parent_session = self._wl_session_of(parent)
                parent_chain = self._wl_chain_of(parent_session)
                if not parent_chain:
                    raise LookupError("the parent run's chain is unknown")
                # The child's agent as the backend resolved it: since SDK 0.11
                # a child can be spawned by its label alone, and it then runs
                # as a mapped agent or as its parent's agent, which only the
                # response names. The request's id is used only when the
                # response names none (an older SDK).
                child_agent = response.get("child_agent_id") or request.get("child_agent_id")
                if not child_agent:
                    raise LookupError("the child's agent is unknown")
                chain = parent_chain + (str(child_agent),)
                child_handle = str(response["child_run_handle_id"])
                # The session the SDK's handle uses for the child: the one the
                # backend returned, else `ses_<child run handle>` — the SDK's
                # own derivation, in the base handle and in every plugin.
                child_session = str(response.get("child_session_id") or f"ses_{child_handle}")
                self._wl_sessions[child_session] = chain
                child_run = response.get("child_run")
                if child_run is not None:
                    self._wl_runs[child_run] = child_session
            except Exception as exc:  # noqa: BLE001 — observing never changes the spawn
                self._wl_report_record_failure(exc)
            return response

        async def complete_session(self, run: Any) -> bool:
            self._wl_forget(run)
            return await super().complete_session(run)

        async def terminate_session(self, run: Any, reason: str = "manual") -> bool:
            self._wl_forget(run)
            return await super().terminate_session(run, reason)

        def _wl_session_of(self, run: Any) -> Optional[str]:
            """The session of a live or recently ended run; ``None`` for a run
            this backend never opened."""
            try:
                return self._wl_runs.get(run) or self._wl_ended_runs.get(run)
            except TypeError:  # an unhashable value names no run we know
                return None

        def _wl_chain_of(self, session_id: Optional[str]) -> Tuple[str, ...]:
            if not session_id:
                return ()
            return self._wl_sessions.get(session_id) or self._wl_ended_sessions.get(session_id) or ()

        def _wl_forget(self, run: Any) -> None:
            """A run ended: its live entries are dropped, and its chain is kept
            in a bounded list of ended runs, so a refusal recorded after the
            end still names its agent."""
            try:
                session_id = self._wl_runs.pop(run, None)
            except TypeError:  # an unhashable value names no run we know
                return
            if session_id is None:
                return
            chain = self._wl_sessions.pop(session_id, None)
            self._wl_ended_runs[run] = session_id
            if chain:
                self._wl_ended_sessions[session_id] = chain
            while len(self._wl_ended_runs) > _MAX_ENDED_RUNS:
                _, old_session = self._wl_ended_runs.popitem(last=False)
                self._wl_ended_sessions.pop(old_session, None)

        # ── the decision ─────────────────────────────────────────────

        async def authorize(
            self,
            principal: str,
            action: str,
            resource: str,
            context: Optional[Dict[str, Any]] = None,
            execution_id: Optional[str] = None,
            session_id: Optional[str] = None,
            intent: Optional[Dict[str, Any]] = None,
            run: Any = None,
        ) -> Dict[str, Any]:
            # The direct path's bounds (see watchlight.principals), applied
            # before the engine and before the trail: a term that breaks a rule
            # is refused and nothing is decided or recorded here. Only here, at
            # the decision — never in start_run or resolve_agent, where a
            # framework's instrumentation could swallow the error. The refusal
            # is an invalid-request Deny (value-free), which the SDK's handle
            # reports without halting the run: governance answered. The handle
            # wrapper records the deny with a value-free marker (see
            # _AuditedRunHandle).
            try:
                principal = principals.assert_principal(principal)
                action = principals.assert_name(action, "action")
                resource = principals.assert_name(resource, "resource")
                if execution_id is not None:
                    execution_id = principals.assert_name(execution_id, "execution_id")
            except TypeError:
                from watchlight_core.results import invalid_request_deny

                return invalid_request_deny(
                    "a principal, action, resource or execution id breaks a naming rule"
                )
            # The session the record is filed under: the run's own, when the
            # call names a run (the SDK's handle always does); the caller's
            # `session_id` only for a call that names no run.
            record_session = self._wl_session_of(run) if run is not None else session_id
            try:
                result = await super().authorize(
                    principal,
                    action,
                    resource,
                    context,
                    execution_id=execution_id,
                    session_id=session_id,
                    intent=intent,
                    run=run,
                )
            except Exception:
                # The direct path's rule: a request the engine cannot evaluate
                # is a refusal like any other — recorded, then raised as itself.
                self._wl_record(record_session, None, principal, action, resource, "Deny", execution_id)
                raise
            # The verdict the plugin acts on, reduced exactly as the SDK's
            # handle reduces it (see _sdk_allows): anything but an Allow there
            # is a refusal (a Deny, a Quarantine, a Terminate, a SeverSubtree,
            # an answer the SDK will not trust, …), and is recorded as a Deny.
            allowed = _sdk_allows(result)
            self._wl_record(
                record_session, None, principal, action, resource,
                "Allow" if allowed else "Deny", execution_id,
            )
            return result

        def _wl_record_refusal(
            self,
            handle: Any,
            action: Any,
            resource: Any,
            principal: Any,
            decision: str = "Deny",
            reason_code: Optional[str] = None,
        ) -> None:
            """Record a decision the plugin's handle made without a record
            from us: a refusal (the default), or, should a handle ever let an
            action proceed without asking, that Allow, so no decision escapes
            the trail. ``reason_code`` is a value-free code for why the
            handle refused (``governance_halted``)."""
            try:
                agent_id = str(getattr(handle, "agent_uuid", "") or "")
                run = getattr(handle, "run", None)
                # The handle's run names its session, as in `authorize`.
                session_id = (
                    self._wl_session_of(run) if run is not None
                    else getattr(handle, "session_id", None)
                )
                execution_id = getattr(handle, "execution_id", None)
            except Exception as exc:  # noqa: BLE001
                # The handle could not be read: the decision is still recorded,
                # under no run (the record then names no agent).
                self._wl_report_record_failure(exc, placeholder=False)
                agent_id, session_id, execution_id = "", None, None
            self._wl_record(
                session_id,
                agent_id or None,
                principal or (_agent_reference(agent_id) if agent_id else ""),
                action,
                resource,
                "Allow" if decision == "Allow" else "Deny",
                execution_id,
                reason_code=reason_code,
            )

        def _wl_record(
            self,
            session_id: Optional[str],
            agent_id: Optional[str],
            principal: Any,
            action: Any,
            resource: Any,
            decision: str,
            execution_id: Optional[str],
            reason_code: Optional[str] = None,
        ) -> None:
            # Names only: the principal, the action and the resource label, as
            # the engine received them. The Cedar `context` and the declared
            # `intent` — where a call's values travel — are never read here.
            # Everything, the lookups included, is inside the try: building the
            # record must never alter, delay or replace a decision.
            try:
                record = self._wl_build_record(
                    session_id, agent_id, principal, action, resource, decision, execution_id
                )
                if reason_code:
                    record["reason_code"] = reason_code
            except Exception as exc:  # noqa: BLE001 — never let auditing alter a decision
                self._wl_report_record_failure(exc)
                # The decision is still recorded: a placeholder that holds no
                # name at all, marked oversized, so it counts toward every
                # query (whose decision it was cannot be read from it).
                record = _placeholder_record(decision)
            try:
                self._wl_trail.write(record)
            except Exception as exc:  # noqa: BLE001 — the trail is designed never to raise
                self._wl_report_record_failure(exc, placeholder=False)
                return
            except BaseException:
                # A synchronous sink that raises a cancellation or an interrupt
                # does so after the file line is written: the call has its
                # record, so it is marked before the exception goes on.
                _mark_recorded(decision)
                raise
            # The wrapper's call (if any) now has its record, so it must not
            # write a second one. Set only once the record is written.
            _mark_recorded(decision)

        def _wl_build_record(
            self,
            session_id: Optional[str],
            agent_id: Optional[str],
            principal: Any,
            action: Any,
            resource: Any,
            decision: str,
            execution_id: Optional[str],
        ) -> Dict[str, Any]:
            chain = self._wl_chain_of(session_id) or ((agent_id,) if agent_id else ())
            # Stored IN FULL, as the direct path stores them: a quota matches
            # these fields exactly, so a cut or rewritten term would be a
            # decision no count could find. A term that breaks the direct
            # path's bounds is never written: it is replaced by a value-free
            # marker. (`authorize` refuses such terms before deciding; this
            # covers the refusals the handle records itself.) How the record is
            # then marked decides how the counters treat it:
            #
            # * only the action, resource or execution id was refused, on a
            #   Deny: `"refused_term": true`. The principal is intact, so the
            #   counters count it as a denied decision of that principal,
            #   inside its window, and let its marker match any filter on the
            #   refused field;
            # * the principal was refused, on a Deny: `"refused_principal":
            #   true`. Whose decision it was cannot be read, so the counters
            #   count it as a denied decision of EVERY principal — but only as
            #   denied, and only inside its window;
            # * an agent name was refused, or the decision is not a Deny:
            #   `"oversized": true`, which the counters count toward every
            #   query, since whose decision it is (or that it was a refusal)
            #   cannot be read from it.
            broken: set = set()

            def bounded(value: Any, check: Any, field: str) -> Any:
                try:
                    return check(value)
                except Exception:  # noqa: BLE001 — any rule broken
                    broken.add(field)
                    return _refused_marker(value)

            # Agent names come from `start_run` / `spawn_subagent` and are
            # never refused (a framework's instrumentation could swallow the
            # error); they are recorded as given, JSON escaping what needs
            # escaping, and only bounded in length.
            names = [
                bounded(
                    str(self._wl_agent_names.get(a, a)),
                    lambda v: principals.assert_name_length(
                        v, "agent", TypeError, principals.MAX_AGENT_NAME_BYTES
                    ),
                    "agent",
                )
                for a in chain
            ]
            record = decision_record(
                agent=names[-1] if names else UNCONFIGURED_AGENT,
                actor_chain=names if len(names) > 1 else None,
                principal=bounded(principal, principals.assert_principal, "principal"),
                intent=bounded(action, lambda v: principals.assert_name(v, "action"), "action"),
                resource=bounded(resource, lambda v: principals.assert_name(v, "resource"), "resource"),
                decision=decision,
                execution_id=(
                    bounded(
                        execution_id,
                        lambda v: principals.assert_name(v, "execution_id"),
                        "execution_id",
                    )
                    if execution_id
                    else None
                ),
            )
            if broken:
                if decision != "Deny" or "agent" in broken:
                    record["oversized"] = True
                elif "principal" in broken:
                    record["refused_principal"] = True
                else:
                    record["refused_term"] = True
            return record

        def _wl_report_record_failure(self, exc: BaseException, placeholder: bool = True) -> None:
            # A record that could not be built is a hole in the trail; said
            # once, by error type only, the way a failing sink is reported.
            if self._wl_warned_record:
                return
            self._wl_warned_record = True
            print(
                f"watchlight: a framework-plugin decision could not be recorded in full "
                f"({_error_kind(exc)})"
                + ("; a value-free placeholder was written in its place" if placeholder else "")
                + "; further failures are suppressed",
                file=sys.stderr,
            )

    return AuditedInProcessClient


def _mark_recorded(decision: Optional[str] = None) -> None:
    """Mark the innermost wrapped call as recorded, with the decision its
    record holds. The mark reaches an
    enclosing call only while that call is a decorated tool whose body has not
    started: a record written then is the tool's own guard decision (made
    through a nested wrapped call). Once the body runs, its calls are separate
    decisions, and their records never stand in for the tool's."""
    marker = _CALL_MARKER.get()
    while marker is not None:
        marker["recorded"] = True
        marker["decision"] = decision
        parent = marker["parent"]
        if parent is None or parent["body"] is None or parent["body"].ran:
            return
        marker = parent


def _placeholder_record(decision: str) -> Dict[str, Any]:
    """The record written when a decision's own record cannot be built: no
    name at all, only the verdict, marked oversized so the counters count it
    toward every query. Built here, by hand, so it does not depend on the code
    that just failed."""
    import datetime

    unrecorded = {"omitted": "unrecorded"}
    return {
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "agent": UNCONFIGURED_AGENT,
        "principal": dict(unrecorded),
        "intent": dict(unrecorded),
        "event": "decision",
        "resource": dict(unrecorded),
        "decision": "Allow" if decision == "Allow" else "Deny",
        "oversized": True,
    }


def _bool_outcome(result: Any) -> bool:
    """``authorize_action``'s result: only ``True`` lets the action proceed."""
    return result is True


def _detailed_outcome(result: Any) -> bool:
    """``authorize_action_detailed``'s result: only an ``allow`` lets the
    action proceed (``deny`` and ``needs_approval`` do not)."""
    return str(getattr(result, "decision", "")).strip().lower() == "allow"


class _AuditedRunHandle:
    """The run handle a governed plugin hands out, recording every refusal.

    A plugin's handle refuses some calls ITSELF, without a decision record from
    the backend: once a run is quarantined, severed, terminated or revoked,
    every later ``authorize_action`` raises at once; an intent that is not a
    typed intent (an objective and a category) is refused before any request;
    and a term the backend refused before deciding comes back as a deny. Those
    refusals are not recorded by :class:`AuditedInProcessClient`, so this
    wrapper records them. Everything else is the SDK's handle, unchanged: every
    attribute and method is delegated, and the decision is always the handle's.

    A decision is recorded here only when the backend wrote no record for the
    call — one it answered is already recorded — so each decision is recorded
    once. The rule does not depend on knowing each refusal path in advance, so
    a path a later SDK release adds is recorded too.

    It is a wrapper, not a subclass: ``isinstance(handle, BaseRunHandle)`` is
    ``False`` for a handle a governed plugin hands out. The SDK's own handle is
    never exposed by name, and code that needs the handle's type should use the
    handle's methods instead.

    One route is not covered. ``watchlight_core.current_subagent_handle()``
    returns the SDK's own child handle, set inside the SDK, not this wrapper. A
    refusal that handle makes on its own after a quarantine or a sever is not
    recorded; use the handle ``spawn_subagent`` returned instead."""

    __slots__ = ("_wl_inner", "_wl_backend", "__weakref__")

    def __init__(self, inner: Any, backend: Any) -> None:
        object.__setattr__(self, "_wl_inner", inner)
        object.__setattr__(self, "_wl_backend", backend)

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._wl_inner, name)
        if name == "guarded_tool" and callable(value):
            return self._wl_guarded_tool(value)
        return value

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._wl_inner, name, value)

    def __repr__(self) -> str:
        return repr(self._wl_inner)

    async def __aenter__(self) -> "_AuditedRunHandle":
        await self._wl_inner.__aenter__()
        return self

    async def __aexit__(self, *exc_info: Any) -> Any:
        return await self._wl_inner.__aexit__(*exc_info)

    async def authorize_action(self, *args: Any, **kwargs: Any) -> Any:
        method = self._wl_inner.authorize_action
        return await self._wl_watch(method, args, kwargs, _bool_outcome)

    async def authorize_action_detailed(self, *args: Any, **kwargs: Any) -> Any:
        method = self._wl_inner.authorize_action_detailed
        return await self._wl_watch(method, args, kwargs, _detailed_outcome)

    async def spawn_subagent(self, *args: Any, **kwargs: Any) -> Any:
        child = await self._wl_inner.spawn_subagent(*args, **kwargs)
        return _AuditedRunHandle(child, self._wl_backend)

    async def _wl_watch(self, method: Any, args: tuple, kwargs: dict, outcome: Any) -> Any:
        try:
            bound = inspect.signature(method).bind(*args, **kwargs).arguments
        except (TypeError, ValueError):
            bound = {}
        return await self._wl_run(
            method(*args, **kwargs),
            bound.get("action"),
            bound.get("resource"),
            bound.get("principal"),
            outcome,
        )

    async def _wl_run(
        self,
        call: Any,
        action: Any,
        resource: Any,
        principal: Any,
        outcome: Any,
    ) -> Any:
        """Run one governed call and record it if the backend did not.

        The backend records every call it answers, and marks the call when the
        record is written. A call that ends with no record written was decided
        by the handle itself, and is recorded here, once: as an Allow only when
        the call let the action proceed, and as a Deny otherwise. That covers
        every refusal the SDK's handle makes without a backend record: after a
        quarantine, a sever, a Terminate or a Revoke; a malformed intent
        refused locally (``intent_refused``); a term the backend refused before
        deciding, which the handle turns into a deny; a call that is cancelled
        (an ``asyncio.wait_for`` timeout, say) or interrupted before the
        backend answered; and any such path a later SDK release adds.

        ``outcome(result)`` says whether the call let the action proceed. When
        the call raises, it did not, unless ``outcome`` is a
        :class:`_BodyRan` that saw the decorated tool's body start. The only
        exception that is not recorded is a caller bug the SDK raises before
        anything is decided (see :func:`_not_a_decision_errors`)."""
        # Each wrapped call has its own marker. A record written for an inner
        # call marks an outer one only while the outer call is a decorated
        # tool still deciding whether its body may run (see _mark_recorded).
        marker: Dict[str, Any] = {
            "recorded": False,
            "parent": _CALL_MARKER.get(),
            "body": outcome if isinstance(outcome, _BodyRan) else None,
        }
        token = _CALL_MARKER.set(marker)
        try:
            result = await call
        except BaseException as exc:
            # BaseException: a cancelled call (asyncio.CancelledError) is a
            # refusal too — the action did not run on this call's decision.
            if not marker["recorded"] and not isinstance(exc, _not_a_decision_errors()):
                ran = isinstance(outcome, _BodyRan) and outcome.ran
                self._wl_backend._wl_record_refusal(
                    self._wl_inner, action, resource, principal,
                    decision="Allow" if ran else "Deny",
                )
            elif marker.get("decision") == "Allow" and _unran_allow_code(exc) is not None:
                # The backend answered Allow, but the call did not return it:
                # the run tree halted first, or the call was cancelled. The
                # action did not run, so a Deny is appended and the trail
                # never reads as an Allow that ran.
                self._wl_backend._wl_record_refusal(
                    self._wl_inner, action, resource, principal,
                    decision="Deny", reason_code=_unran_allow_code(exc),
                )
            raise
        finally:
            _CALL_MARKER.reset(token)
        if not marker["recorded"]:
            try:
                allowed = outcome(result) is True
            except Exception:  # noqa: BLE001 — an unreadable outcome is a refusal
                allowed = False
            self._wl_backend._wl_record_refusal(
                self._wl_inner, action, resource, principal,
                decision="Allow" if allowed else "Deny",
            )
        return result

    def _wl_guarded_tool(self, guarded_tool: Any) -> Any:
        """A framework's tool decorator (Pydantic AI's ``guarded_tool``) calls
        the SDK handle's own ``authorize_action``, not this wrapper's, so the
        decorated tool is watched here instead. Whether the call was allowed
        is read from whether the tool's body started, never guessed from its
        return value."""

        @functools.wraps(guarded_tool)
        def factory(*args: Any, **kwargs: Any) -> Any:
            try:
                action = inspect.signature(guarded_tool).bind(*args, **kwargs).arguments.get(
                    "action", "execute"
                )
            except (TypeError, ValueError):
                action = None
            inner_decorator = guarded_tool(*args, **kwargs)

            def decorator(fn: Any) -> Any:
                @functools.wraps(fn)
                async def body(*a: Any, **k: Any) -> Any:
                    state = _BODY_RAN.get()
                    if state is not None:
                        state.ran = True
                    value = fn(*a, **k)
                    if inspect.isawaitable(value):
                        value = await value
                    return value

                governed = inner_decorator(body)
                resource = getattr(fn, "__name__", None)

                @functools.wraps(governed)
                async def watched(*a: Any, **k: Any) -> Any:
                    state = _BodyRan()
                    token = _BODY_RAN.set(state)
                    try:
                        return await self._wl_run(governed(*a, **k), action, resource, None, state)
                    finally:
                        _BODY_RAN.reset(token)

                return watched

            return decorator

        return factory


class _BodyRan:
    """Whether a decorated tool's body started on this call: the decorator ran
    it, so the call was allowed. Read as the call's outcome."""

    __slots__ = ("ran",)

    def __init__(self) -> None:
        self.ran = False

    def __call__(self, _result: Any) -> bool:
        return self.ran


_BODY_RAN: "contextvars.ContextVar[Optional[_BodyRan]]" = contextvars.ContextVar(
    "watchlight_tool_body", default=None
)


def _rebind_subagent_registry(inner: Any, wrapped: "_AuditedRunHandle") -> None:
    """Point a run's native sub-agent registry at the wrapped handle.

    The Claude Agent SDK plugin attaches a ``SubagentRegistry`` to the root
    handle inside ``start_run``, so it spawns every native Task sub-agent from
    the SDK's own handle and hands back unwrapped children. Rebuilt here with
    the wrapped handle as its root, it spawns through the wrapper, and every
    child it returns — from ``on_subagent_start`` and ``resolve_subagent`` — is
    wrapped too. ``start_run`` returns the registry before anything has been
    spawned through it, so nothing is lost by rebuilding it."""
    registry = getattr(inner, "subagent_registry", None)
    if registry is None:
        return
    from watchlight_core import SubagentRegistry

    if type(registry) is not SubagentRegistry:
        # A registry type this code does not know: leave it as the plugin
        # built it rather than replace it with something it is not.
        return
    wrapped.subagent_registry = SubagentRegistry(
        wrapped, default_subagent_scope=registry.default_subagent_scope
    )


@functools.lru_cache(maxsize=None)
def _audited_plugin_class(plugin_cls: type) -> type:
    """``plugin_cls``, handing out run handles that record every refusal.

    A subclass, not a patch: nothing in the SDK or the plugin is modified. Its
    one override, ``start_run``, wraps the handle the plugin returns in
    :class:`_AuditedRunHandle` when the plugin is governed by the in-process
    backend; with any other backend the handle is returned as it is."""

    class AuditedPlugin(plugin_cls):  # type: ignore[misc, valid-type]
        async def start_run(self, *args: Any, **kwargs: Any) -> Any:
            handle = await super().start_run(*args, **kwargs)
            backend = getattr(self, "apdp", None)
            if not callable(getattr(backend, "_wl_record_refusal", None)):
                return handle
            wrapped = _AuditedRunHandle(handle, backend)
            _rebind_subagent_registry(handle, wrapped)
            return wrapped

    AuditedPlugin.__name__ = plugin_cls.__name__
    AuditedPlugin.__qualname__ = plugin_cls.__qualname__
    AuditedPlugin.__doc__ = plugin_cls.__doc__
    return AuditedPlugin


# Terms a ``governed_plugin`` factory cannot take, and what to do instead. A
# framework plugin is constructed once and then governs many calls, so a term
# that belongs to ONE call is not a constructor argument. All three ARE
# expressible — on the run handle, per call. Forwarded blindly, each would
# surface as a TypeError naming a plugin constructor the caller never wrote;
# named here, the message says where the term actually goes.
_PER_CALL_TERMS: Dict[str, str] = {
    "principal": (
        "the acting subject is a per-call term: pass it on the run handle — "
        "`await handle.authorize_action(action, resource, "
        "principal='User::\"u-1\"')`. Omitted, it defaults to the agent that "
        "runs. Requires watchlight-agent-sdk 0.7.0 or later."
    ),
    "context": (
        "Cedar `context` is a per-call term: pass it on the run handle — "
        "`await handle.authorize_action(action, resource, context={...})` — "
        "and the policy reads it as `context.*`."
    ),
    "resource": (
        "the resource is a per-call term: pass it on the run handle — "
        "`await handle.authorize_action(action, resource)`."
    ),
}


def _reject_per_call_terms(plugin_kwargs: Dict[str, Any]) -> None:
    """Refuse a governance term a plugin constructor cannot carry.

    Fail loudly and by name rather than forward it: a term the caller believes
    is reaching the decision, and is not, is a policy that silently never
    matches.
    """
    for term, guidance in _PER_CALL_TERMS.items():
        if term in plugin_kwargs:
            raise TypeError(f"governed_plugin() does not take `{term}` — {guidance}")


def _select_backend_kwargs(
    policies: Policies,
    audit_path: Optional[str],
    plugin_kwargs: Dict[str, Any],
) -> Dict[str, Any]:
    """Compute the constructor kwargs for a framework plugin: production when
    ``WATCHLIGHT_APDP_URL`` is set (networked APDP), in-process otherwise.

    One environment variable flips dev↔prod with no code change — the shared
    logic behind every ``watchlight.<framework>.governed_plugin`` helper.

    Governance terms that belong to a single call — ``principal``, ``context``,
    ``resource`` — are refused here rather than forwarded into a constructor
    that has no place for them (see :data:`_PER_CALL_TERMS`).
    """
    _reject_per_call_terms(plugin_kwargs)
    # The audit-sink options configure OUR trail, not the plugin: they are taken
    # out here and never forwarded to a constructor that has no place for them.
    remaining = dict(plugin_kwargs)
    audit_options = {key: remaining.pop(key) for key in _AUDIT_SINK_KEYS if key in remaining}
    apdp_url = os.getenv("WATCHLIGHT_APDP_URL")
    if apdp_url:
        # Production: the plugin builds its own networked ApdpClient (which
        # enforces channel safety). We only pass the URL through. Decisions are
        # recorded by the policy service; there is no local trail to sink.
        if any(value is not None for value in audit_options.values()):
            _warn_sink_unused_networked()
        return {"apdp_url": apdp_url, **remaining}
    # Developer Edition: in-process engine, zero infra.
    return {
        "governance": in_process_backend(policies, audit_path=audit_path, **audit_options),
        **remaining,
    }


#: Keywords a ``governed_plugin`` factory accepts for its audit trail, with the
#: meaning they have on :class:`watchlight.Watchlight`. Consumed by
#: :func:`_select_backend_kwargs`, never forwarded to the plugin.
_AUDIT_SINK_KEYS = ("audit_sink", "audit_sink_batch", "audit_sink_interval")

_warned_sink_unused = False


def _warn_sink_unused_networked() -> None:
    global _warned_sink_unused
    if _warned_sink_unused:
        return
    _warned_sink_unused = True
    print(
        "watchlight: WATCHLIGHT_APDP_URL is set, so this plugin is governed by the networked "
        "policy service, which records its decisions itself — the audit_sink options passed "
        "to governed_plugin() are not used.",
        file=sys.stderr,
    )
