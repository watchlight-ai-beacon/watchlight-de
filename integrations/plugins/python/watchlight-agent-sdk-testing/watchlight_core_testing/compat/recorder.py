"""Record what a backend decided, step by step.

:class:`Recorder` wraps any governance backend (``InProcessClient``,
``ApdpClient`` or another object with the same methods) and is handed to
the plugin in its place. It passes every call through unchanged and
records, under the current step:

* each ``authorize`` and ``preflight_step`` answer, as the
  ``AuthorizeResult`` verdict and ``refusal`` the SDK reads from it, plus
  any typed scope code;
* each ``spawn_subagent``: granted or refused, and what it granted;
* each ``publish_events`` call: the events and the result;
* every other coroutine method called on the backend (``resolve_agent``,
  ``create_session``, ``complete_session`` and so on): its name, and its
  result class: the class of the exception it raised
  (:func:`exception_class`), ``none`` when it returned ``None``, ``false``
  when it returned ``False``, else ``ok``.

An exception from the backend is recorded and raised again, unchanged.
A ``publish_events`` call that raises or returns anything but ``True`` is
recorded as a failed publish, and :func:`~.compare.recording_problems`
reports it, so a comparison that includes it fails.
"""

from __future__ import annotations

import copy
import inspect
import re
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Tuple, cast

from watchlight_core.results import AuthorizeResult

from .adapter import StepOutcome

#: A typed code: bounded snake_case, never free text.
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")

#: The typed codes a backend puts at the start of a scope refusal's reason.
#: Only these are read from a reason; the rest of the reason is text and is
#: never compared.
SCOPE_CODES: FrozenSet[str] = frozenset(
    {
        "scope_attenuation_violation",
        "subagent_run_handle_required",
        "subagent_scope_unenforceable",
        "subagent_scope_unreadable",
        "time_budget_exceeded",
        "run_handle_not_found",
        "run_handle_principal_mismatch",
        "run_handle_invalidated",
    }
)


def _typed_code(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else None


def _known_or_marked(code: str) -> str:
    """A known scope code as it is; any other typed code as
    ``unknown:<code>``, so two different unknown codes never compare
    equal."""
    return code if code in SCOPE_CODES else f"unknown:{code}"


def scope_code_of(answer: Any) -> Optional[str]:
    """The typed code of a Deny, or ``None`` when it carries none.

    Read from ``details.reason_code`` when it is a typed code, else from a
    ``reason`` that is a typed code, alone or followed by ``(`` or ``:``
    and its detail (``scope_attenuation_violation (resource ...)``). A
    known scope code (:data:`SCOPE_CODES`) is returned as it is; any other
    typed code as ``unknown:<code>``. A reason in prose (``Policy
    evaluation completed``) carries no code."""
    if not isinstance(answer, Mapping):
        return None
    details = answer.get("details")
    if isinstance(details, Mapping):
        code = _typed_code(details.get("reason_code"))
        if code is not None:
            return _known_or_marked(code)
    reason = answer.get("reason")
    if not isinstance(reason, str):
        return None
    match = _CODE.match(reason)
    if match is None:
        return None
    rest = reason[match.end():]
    if rest and not (rest[0] in "(:" or rest.startswith(" (")):
        return None
    return _known_or_marked(match.group(0))


@dataclass(frozen=True)
class Decision:
    """One decision the backend answered. ``reason`` is kept to help a
    person read a report; it is never compared."""

    kind: str  # "authorize" or "preflight"
    verdict: Optional[str]  # "allow", "deny", "needs_approval"; None when it raised
    refusal: Optional[str]
    scope_code: Optional[str]
    raised: Optional[str] = None
    reason: str = ""


@dataclass(frozen=True)
class SpawnRecord:
    """One ``spawn_subagent`` call. A granted spawn carries its tools,
    resources and intents as sets; ``readable`` is ``False`` when the grant
    could not be read (a granted spawn the harness cannot check fails)."""

    granted: bool
    tools: FrozenSet[str] = frozenset()
    resources: FrozenSet[str] = frozenset()
    intents: FrozenSet[str] = frozenset()
    readable: bool = True
    refusal_code: Optional[str] = None
    violations: FrozenSet[str] = frozenset()
    raised: Optional[str] = None


@dataclass
class PublishRecord:
    """One ``publish_events`` call: a copy of the events, and its result.
    ``ok`` is ``True`` only when the backend returned ``True``."""

    step: Optional[int]
    events: List[Dict[str, Any]]
    result: Any = None
    raised: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.raised is None and self.result is True


@dataclass
class StepRecord:
    """Everything recorded during one step. ``index`` is ``None`` for the
    calls made outside any step (while the plugin is built)."""

    index: Optional[int]
    kind: str
    decisions: List[Decision] = field(default_factory=list)
    spawns: List[SpawnRecord] = field(default_factory=list)
    publishes: List[PublishRecord] = field(default_factory=list)
    calls: List[Tuple[str, str]] = field(default_factory=list)
    outcome: Optional[StepOutcome] = None
    tool_bodies: Dict[str, int] = field(default_factory=dict)
    model_turns: Dict[str, int] = field(default_factory=dict)


def _outside_record() -> StepRecord:
    return StepRecord(None, "outside")


@dataclass
class Recording:
    """A whole scenario run: one :class:`StepRecord` per step, the calls
    made outside any step, and every ``publish_events`` call in order."""

    steps: List[StepRecord] = field(default_factory=list)
    #: Whether the adapter declared that it calls a model; ``None`` when no
    #: adapter said (a recording built by hand).
    calls_model: Optional[bool] = None
    outside: StepRecord = field(default_factory=_outside_record)
    publishes: List[PublishRecord] = field(default_factory=list)

    def events(self) -> List[Dict[str, Any]]:
        """Every event the plugin handed to ``publish_events``, in order."""
        return [event for publish in self.publishes for event in publish.events]


def _strings(value: Any) -> Optional[FrozenSet[str]]:
    """A list of strings (or of ``{"matcher": str}`` resource matchers) as a
    set; ``None`` when it is anything else."""
    if value is None:
        return frozenset()
    if not isinstance(value, (list, tuple)):
        return None
    out = set()
    for item in value:
        if isinstance(item, Mapping):
            item = item.get("matcher")
        else:
            item = getattr(item, "matcher", item)
        if not isinstance(item, str):
            return None
        out.add(item)
    return frozenset(out)


def spawn_record_of(response: Any) -> SpawnRecord:
    """The record of a granted spawn, from the backend's response."""
    scope = response.get("granted_scope") if isinstance(response, Mapping) else None
    if not isinstance(scope, Mapping):
        return SpawnRecord(granted=True, readable=False)
    tools = _strings(scope.get("allowed_tools"))
    resources = _strings(scope.get("allowed_resources"))
    intents = _strings(scope.get("allowed_intents"))
    if tools is None or resources is None or intents is None:
        return SpawnRecord(granted=True, readable=False)
    return SpawnRecord(granted=True, tools=tools, resources=resources, intents=intents)


def refused_spawn_record_of(exc: BaseException) -> SpawnRecord:
    """The record of a refused spawn, from the exception the backend raised.
    Only typed codes are kept, never message text."""
    code = _typed_code(getattr(exc, "reason_code", None)) or _typed_code(getattr(exc, "reason", None))
    violations = set()
    for violation in getattr(exc, "violations", None) or ():
        name = _typed_code(getattr(violation, "value", violation))
        if name is not None:
            violations.add(name)
    return SpawnRecord(
        granted=False,
        refusal_code=code,
        violations=frozenset(violations),
        raised=exception_class(exc),
    )


#: How :func:`exception_class` names ``GovernanceUnavailable``.
GOVERNANCE_UNAVAILABLE = "GovernanceUnavailable"
#: The prefix :func:`exception_class` gives a transport failure.
TRANSPORT_PREFIX = "transport:"


#: The httpx exceptions that mean the service was lost: it could not be
#: reached, timed out, or dropped the connection. Errors in the request
#: itself (``UnsupportedProtocol``, ``LocalProtocolError``) are not.
HTTPX_TRANSPORT_ERRORS = (
    "ConnectError",
    "ConnectTimeout",
    "ReadError",
    "ReadTimeout",
    "WriteError",
    "WriteTimeout",
    "PoolTimeout",
    "RemoteProtocolError",
    "NetworkError",
)


def _transport_classes() -> Tuple[type, ...]:
    """The exceptions a backend raises when it lost its service: the httpx
    classes in :data:`HTTPX_TRANSPORT_ERRORS` (and their subclasses), and
    the built-in ``ConnectionError`` and ``TimeoutError``."""
    classes: Tuple[type, ...] = (ConnectionError, TimeoutError)
    try:
        import httpx
    except ImportError:  # pragma: no cover - watchlight-core requires httpx
        return classes
    return classes + tuple(getattr(httpx, name) for name in HTTPX_TRANSPORT_ERRORS)


def exception_class(exc: BaseException) -> str:
    """The class of ``exc``, matched by type, never by name:

    * ``GovernanceUnavailable`` for that error or any subclass of it;
    * ``transport:<Name>`` for a transport failure (:func:`_transport_classes`);
    * otherwise the class name. A class that only shares the name
      ``GovernanceUnavailable`` gets its module-qualified name, so it can
      never pass as that error."""
    from watchlight_core import GovernanceUnavailable

    if isinstance(exc, GovernanceUnavailable):
        return GOVERNANCE_UNAVAILABLE
    name = type(exc).__name__
    if isinstance(exc, _transport_classes()):
        return f"{TRANSPORT_PREFIX}{name}"
    if name == GOVERNANCE_UNAVAILABLE:
        return f"{type(exc).__module__}.{name}"
    return name


def result_class(result: Any) -> str:
    """How a pass-through call ended, when it did not raise: ``none`` for
    ``None``, ``false`` for ``False`` (the two answers a backend gives for
    "no" or "could not"), else ``ok``."""
    if result is None:
        return "none"
    if result is False:
        return "false"
    return "ok"


def _decision_of(kind: str, answer: Any) -> Decision:
    if not isinstance(answer, Mapping):
        # The SDK refuses an answer it cannot read; record it as such.
        return Decision(kind, "deny", None, None, reason=f"unreadable answer ({type(answer).__name__})")
    # The answer itself, not a copy: a backend marks its own Denies by
    # their type, and a copy would lose the mark.
    result = AuthorizeResult.from_apdp(cast(Dict[str, Any], answer))
    return Decision(
        kind,
        result.decision,
        result.refusal,
        # Only a decision carries a typed code; an unreachable or invalid
        # request Deny was built without one.
        scope_code_of(answer) if result.decision == "deny" and result.refusal == "policy" else None,
        reason=result.reason if isinstance(result.reason, str) else "",
    )


class Recorder:
    """Wrap ``backend`` and record what it does. Hand the recorder to the
    plugin in place of the backend. Every attribute the recorder does not
    record (``create_session``, ``cedar_entities_verbatim`` and so on) is
    the backend's own."""

    def __init__(self, backend: Any) -> None:
        if backend is None:
            raise ValueError("Recorder needs a backend")
        self._backend = backend
        self.recording = Recording()
        self._current: StepRecord = self.recording.outside

    @property
    def backend(self) -> Any:
        """The wrapped backend."""
        return self._backend

    # ── steps ──────────────────────────────────────────────────────────

    def begin_step(self, index: int, kind: str) -> StepRecord:
        record = StepRecord(index, kind)
        self.recording.steps.append(record)
        self._current = record
        return record

    def end_step(
        self,
        outcome: StepOutcome,
        tool_bodies: Mapping[str, int],
        model_turns: Optional[Mapping[str, int]] = None,
    ) -> None:
        self._current.outcome = outcome
        self._current.tool_bodies = {k: int(v) for k, v in tool_bodies.items() if v}
        self._current.model_turns = {k: int(v) for k, v in (model_turns or {}).items() if v}
        self._current = self.recording.outside

    # ── recorded calls ─────────────────────────────────────────────────

    async def authorize(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        step = self._current
        try:
            answer = await self._backend.authorize(*args, **kwargs)
        except BaseException as exc:
            step.decisions.append(Decision("authorize", None, None, None, raised=exception_class(exc)))
            raise
        step.decisions.append(_decision_of("authorize", answer))
        return answer

    async def preflight_step(self, *args: Any, **kwargs: Any) -> Optional[Dict[str, Any]]:
        step = self._current
        try:
            answer = await self._backend.preflight_step(*args, **kwargs)
        except BaseException as exc:
            step.decisions.append(Decision("preflight", None, None, None, raised=exception_class(exc)))
            raise
        if answer is None:
            # A backend answers None when it got no decision (a transport
            # failure); the SDK refuses the step as unreachable.
            step.decisions.append(Decision("preflight", "deny", "unreachable", None, reason="no answer"))
            return answer
        inner = answer.get("preflight") if isinstance(answer, Mapping) else None
        step.decisions.append(_decision_of("preflight", inner))
        return answer

    async def spawn_subagent(self, parent: Any, request: Dict[str, Any]) -> Dict[str, Any]:
        step = self._current
        try:
            response = await self._backend.spawn_subagent(parent, request)
        except BaseException as exc:
            step.spawns.append(refused_spawn_record_of(exc))
            raise
        step.spawns.append(spawn_record_of(response))
        return response

    async def publish_events(self, run: Any, events: List[Dict[str, Any]]) -> bool:
        step = self._current
        record = PublishRecord(step.index, copy.deepcopy(list(events or [])))
        step.publishes.append(record)
        self.recording.publishes.append(record)
        try:
            result = await self._backend.publish_events(run, events)
        except BaseException as exc:
            record.raised = exception_class(exc)
            raise
        record.result = result
        return result

    # ── everything else is the backend's ───────────────────────────────

    def __getattr__(self, name: str) -> Any:
        # Only called for attributes not found on the recorder itself.
        if name.startswith("__") or name in ("_backend", "_current", "recording"):
            raise AttributeError(name)
        attribute = getattr(self._backend, name)
        if name.startswith("_") or not inspect.iscoroutinefunction(attribute):
            return attribute

        async def recorded(*args: Any, **kwargs: Any) -> Any:
            step = self._current
            try:
                result = await attribute(*args, **kwargs)
            except BaseException as exc:
                step.calls.append((name, exception_class(exc)))
                raise
            step.calls.append((name, result_class(result)))
            return result

        return recorded
