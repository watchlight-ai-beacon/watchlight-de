"""Sub-agent scope attenuation for the Developer Edition.

When an agent spawns a sub-agent, the child must receive a **strict subset** of
the parent's authority — never more. That strict-subset validation is performed
by the Watchlight engine (``watchlight_engine.attenuate_scope``): a child that
asks for a tool, intent, or resource the parent does not hold is denied, and a
valid request comes back **clamped** to what the parent actually has.

Every tree is bounded by ``max_delegation_depth`` — a governance control, like a
privilege-escalation depth limit in traditional IAM. It defaults to
:data:`DEFAULT_MAX_DELEGATION_DEPTH` (8), is set on the governor, and can be
lowered per root scope. A hop past it is a deny with reason code
:data:`DELEGATION_DEPTH_EXCEEDED`, recorded like any other refused attenuation.

    root = govern.scope(tools=["read", "write", "search"], intents=["research"])
    analyst = root.attenuate(tools=["read", "search"])   # depth 1  (strict subset)
    reader  = analyst.attenuate(tools=["read"])           # depth 2
    # ... a level past max_delegation_depth raises DelegationDepthExceeded.

A child's ``time_budget_seconds`` is granted exactly or refused, never
shortened. A child that names none inherits the whole seconds its parent has
left (:meth:`Scope.remaining_seconds`); a named budget larger than that, or than
the parent's own budget, is refused with a ``TimeBudget`` violation.
"""

from __future__ import annotations

import datetime
import json
import math
import pathlib
import re
import time
import unicodedata
import uuid
import weakref
from dataclasses import dataclass, replace
from typing import Any, NoReturn, Optional, Sequence

from . import principals
from ._audit import AuditTrail
from .scope_token import MAX_CHAIN_LENGTH, ScopeTokenError, now_seconds, sign_scope_token, signing_secret

__all__ = [
    "Scope",
    "ScopePreview",
    "AttenuationDenied",
    "DelegationDepthExceeded",
    "DEFAULT_MAX_DELEGATION_DEPTH",
    "DELEGATION_DEPTH_EXCEEDED",
]

#: Default ``max_delegation_depth``: how many attenuation hops a sub-agent tree may
#: go below its root (depth 0). A governance control, not an edition limit.
DEFAULT_MAX_DELEGATION_DEPTH = 8

#: Reason code on a refused attenuation that would exceed ``max_delegation_depth``.
DELEGATION_DEPTH_EXCEEDED = "DELEGATION_DEPTH_EXCEEDED"


class AttenuationDenied(PermissionError):
    """Raised when a sub-agent requests authority its parent does not hold.

    The engine refuses to widen scope (strict-subset only). ``violations`` names
    the dimension(s) that overreached — e.g. ``AllowedTools``, ``AllowedIntents``,
    ``MaxDepth``, ``TimeBudget`` — so you can surface a precise error.
    """

    def __init__(self, violations: list[str], reason: str) -> None:
        self.violations = violations
        self.reason = reason
        dims = ", ".join(violations) or "scope"
        super().__init__(f"attenuation denied ({dims}): {reason}")


class DelegationDepthExceeded(AttenuationDenied):
    """Raised when an attenuation would take a sub-agent tree deeper than its
    ``max_delegation_depth``. A deny like any other refused attenuation — the
    child is never created — with a distinct :attr:`code` so it can be told apart
    from a scope that is not a strict subset. ``depth`` is the depth the refused
    child would have had; ``limit`` is the limit it exceeded."""

    code = DELEGATION_DEPTH_EXCEEDED

    def __init__(self, depth: int, limit: int) -> None:
        self.depth = depth
        self.limit = limit
        super().__init__(["MaxDepth"], f"delegation depth {depth} exceeds max_delegation_depth {limit}")


#: Fixed message for a spent scope (never carries scope or token details).
_EXPIRED_SCOPE = "scope has expired"

#: The largest time budget the engine accepts (an unsigned 32-bit count of seconds).
MAX_TIME_BUDGET_SECONDS = 2**32 - 1


def _budget_refusal(available: int) -> str:
    """The fixed reason for a named time budget the parent cannot give. It
    states only the whole seconds available, never the requested value."""
    if available <= 0:
        return "the parent scope has less than one second left; at most 0 seconds are available"
    return f"time_budget_seconds exceeds the parent's remaining time; at most {available} seconds are available"


#: Fixed reason for a named child budget that is not a whole number of seconds
#: in range. Never carries the value.
_INVALID_BUDGET = f"time_budget_seconds must be a whole number of seconds from 1 to {MAX_TIME_BUDGET_SECONDS}"


def _is_valid_budget(value: Any) -> bool:
    """Whether ``value`` is a whole number of seconds from 1 to
    :data:`MAX_TIME_BUDGET_SECONDS`. Only a plain ``int``: a bool is not, and
    neither is an ``int`` subclass, whose own comparisons could pass a value
    outside the range."""
    return type(value) is int and 1 <= value <= MAX_TIME_BUDGET_SECONDS


def _check_root_time_budget(time_budget_seconds: Any) -> int:
    """A root scope's time budget: a whole number of seconds from 1 to
    :data:`MAX_TIME_BUDGET_SECONDS`. Value-free ``TypeError`` or ``ValueError``
    otherwise, so a root can never start spent, negative or unbounded."""
    if type(time_budget_seconds) is not int:
        raise TypeError("time_budget_seconds must be an int")
    if not _is_valid_budget(time_budget_seconds):
        raise ValueError(f"time_budget_seconds must be from 1 to {MAX_TIME_BUDGET_SECONDS}")
    return int(time_budget_seconds)


def _norm(x: Sequence[str] | None) -> list[str]:
    return list(x) if x else []


def _matchers(resources: Sequence[str]) -> list[dict[str, str]]:
    """The engine's resource dimension is a list of ``{"matcher": ...}`` structs
    (mirrors the TS lane); a Scope keeps the plain matcher strings."""
    return [{"matcher": r} for r in resources]


def _unmatchers(resources: Sequence[Any]) -> list[str]:
    return [r["matcher"] if isinstance(r, dict) else str(r) for r in resources]


def _check_request(
    tools: Any, resources: Any, intents: Any, agent: Any, chain: Sequence[str], where: str
) -> tuple[Optional[list[str]], Optional[list[str]], Optional[list[str]], Any]:
    """The bounds on a child scope's request (see :mod:`watchlight.principals`):
    each list bounded in entries and bytes, the sub-agent's name a valid agent
    name, and the chain it extends within :data:`~watchlight.principals.MAX_ACTOR_CHAIN_BYTES`.
    Value-free ``TypeError``; nothing is decided or recorded. Returns the lists
    it checked, each read exactly once; the caller uses those, never the
    arguments again."""
    checked_tools = principals.assert_name_list(tools, "tools")
    checked_resources = principals.assert_name_list(resources, "resources")
    checked_intents = principals.assert_name_list(intents, "intents")
    # `str.__len__`: an empty name means "no new actor", and a str subclass
    # cannot claim to be empty while holding characters.
    if agent is not None and not (isinstance(agent, str) and str.__len__(agent) == 0):
        agent = principals.assert_agent_name(agent, where)
        principals.assert_actor_chain((*chain, agent), where)
    else:
        agent = None
    return checked_tools, checked_resources, checked_intents, agent


# ── per-call scope membership ───────────────────────────────────────────────
#
# A delegated governor checks every call against the scope it was delegated
# under, before the policy is consulted.

#: Reason codes a delegated governor records on a call its scope refuses.
SCOPE_VIOLATION = "scope_violation"
INTENT_REQUIRED = "intent_required"
TIME_BUDGET_EXCEEDED = "time_budget_exceeded"
DELEGATION_INVALIDATED = "delegation_invalidated"
SCOPE_MISSING = "scope_missing"
#: Recorded when a delegated governor is refused new authority: a root scope, a
#: scope from a token, an approval token, or a parent outside its own lineage.
AUTHORITY_REFUSED = "authority_refused"

#: The scope dimensions a refused call names, in this order.
_DIMENSIONS = ("AllowedTools", "AllowedResources", "AllowedIntents", "TimeBudget")

#: The one character a resource matcher gives a meaning to.
_WILDCARD = "*"

#: Constant reason on a refused attenuation, token or preview under an invalidated
#: scope: the reason code itself.
_INVALIDATED_REASON = DELEGATION_INVALIDATED


def _matcher_admits(matcher: Any, resource: str) -> Optional[bool]:
    """Whether one resource ``matcher`` admits ``resource``; ``None`` when the
    matcher has a form this lane cannot evaluate.

    The forms are the engine's: a matcher is an opaque string, compared exactly
    and case-sensitively (``docs/a`` does not admit ``Docs/a``). One form
    widens that: a single ``*`` as the LAST character is a prefix
    (``docs/*`` admits ``docs/a`` and ``docs/a/b``). Matchers and resources are
    never decoded or canonicalised — a tool that reads a path canonicalises it
    itself — but a prefix refuses a remainder that could name a way out of it:
    after NFKC normalisation, one holding a ``%`` or a ``\\``, or a ``/``
    segment that is ``..`` or starts ``..;`` (``docs/../x`` is not under
    ``docs/*``). Every matcher, an exact one included, also refuses a whole
    resource that climbs (see :func:`_resource_safe`). Any other
    ``*`` (``a*b``, ``docs/**``, ``*/x``), an empty matcher, a non-string or a
    matcher holding a lone surrogate cannot be evaluated."""
    if not isinstance(matcher, str) or not matcher:
        return None
    if any(0xD800 <= ord(c) <= 0xDFFF for c in matcher):
        return None
    stars = matcher.count(_WILDCARD)
    if stars == 0:
        # Exact: the same string, and one that climbs nowhere (``%`` and ``\\``
        # stay opaque characters of the name).
        return resource == matcher and _resource_safe(resource, opaque=True)
    if stars > 1 or not matcher.endswith(_WILDCARD) or len(matcher) == 1:
        return None
    prefix = matcher[:-1]
    if not resource.startswith(prefix):
        return False
    # The whole resource first, then the part past the prefix.
    if not _resource_safe(resource, opaque=False):
        return False
    return _remainder_admitted(resource[len(prefix):])


#: A control character (C0, DEL, C1 — NUL included) or a lone surrogate.
_CONTROL_OR_SURROGATE = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


def _resource_safe(resource: str, *, opaque: bool) -> bool:
    """Whether a WHOLE resource names no way out of where it points. A control
    character (C0, DEL, C1, NUL) or a lone surrogate is refused; then, after
    NFKC normalisation, a control character, or a segment that is ``..`` or
    starts ``..;`` anywhere in it. Segments are split on ``/`` and ``\\``.
    ``opaque`` (an exact matcher's resource) leaves ``%`` and ``\\`` as
    characters of the name; otherwise either one is refused too."""
    if _CONTROL_OR_SURROGATE.search(resource):
        return False
    r = unicodedata.normalize("NFKC", resource)
    if _CONTROL_OR_SURROGATE.search(r):
        return False
    if not opaque and ("%" in r or "\\" in r):
        return False
    return all(seg != ".." and not seg.startswith("..;") for seg in r.replace("\\", "/").split("/"))


def _remainder_admitted(remainder: str) -> bool:
    """Whether a prefix match's remainder names no way out of the prefix. A
    control character (C0, DEL, C1, NUL) or a lone surrogate is refused. The
    whole remainder is then NFKC-normalised (a fullwidth ``／`` or ``＼`` is a
    ``/`` or ``\\``); then any ``%`` (an encoding, at any depth), ``\\`` or
    control character is refused, and so is a ``..`` segment or one starting
    ``..;``."""
    if _CONTROL_OR_SURROGATE.search(remainder):
        return False
    r = unicodedata.normalize("NFKC", remainder)
    if "%" in r or "\\" in r or _CONTROL_OR_SURROGATE.search(r):
        return False
    return all(seg != ".." and not seg.startswith("..;") for seg in r.split("/"))


def _scope_membership(
    scope: Any, tool: Optional[str], resource: Optional[str], intent: Optional[str], now: float
) -> dict[str, Any]:
    """Whether one call is inside ``scope`` at the epoch second ``now``. Pure:
    it reads ``scope.allowed_tools``, ``allowed_resources``, ``allowed_intents``
    and ``expires_at`` and changes nothing.

    * **tool**: must be in ``allowed_tools``. An empty list holds no tools.
    * **resource**: an empty list, or one holding ``*``, is unrestricted.
      Otherwise a matcher must admit it (see :func:`_matcher_admits`). One
      matcher this lane cannot evaluate makes the scope admit NO resource, even
      when another matcher in the list would admit it.
      ``resource=None`` leaves the dimension unchecked (the caller has not
      resolved it yet).
    * **intent**: an empty list, or one holding ``*``, is unrestricted.
      Otherwise the intent must be in the list; no intent at all is
      ``intent_required``.
    * **time**: ``now >= scope.expires_at`` is spent.

    Returns ``{"allowed": True}``, or ``{"allowed": False, "reason_code",
    "violations"}``. A tool, resource or intent outside the scope is
    ``scope_violation`` (with ``TimeBudget`` too when the scope is also spent);
    a spent scope alone is ``time_budget_exceeded``; a missing intent alone is
    ``intent_required``. ``violations`` holds dimension names only."""
    failed: set[str] = set()
    tools = list(scope.allowed_tools or ())
    if not isinstance(tool, str) or tool not in tools:
        failed.add("AllowedTools")
    if resource is not None:
        matchers = list(scope.allowed_resources or ())
        if matchers and _WILDCARD not in matchers:
            verdicts = [_matcher_admits(m, resource) for m in matchers]
            if None in verdicts or True not in verdicts:
                failed.add("AllowedResources")
    intent_missing = False
    intents = list(scope.allowed_intents or ())
    if intents and _WILDCARD not in intents:
        if not isinstance(intent, str) or not intent:
            intent_missing = True
        elif intent not in intents:
            failed.add("AllowedIntents")
    expired = now >= scope.expires_at
    if failed:
        if expired:
            failed.add("TimeBudget")
        return {
            "allowed": False,
            "reason_code": SCOPE_VIOLATION,
            "violations": [d for d in _DIMENSIONS if d in failed],
        }
    if expired:
        return {"allowed": False, "reason_code": TIME_BUDGET_EXCEEDED, "violations": ["TimeBudget"]}
    if intent_missing:
        return {"allowed": False, "reason_code": INTENT_REQUIRED, "violations": ["AllowedIntents"]}
    return {"allowed": True}


# ── the minted-scope registry ───────────────────────────────────────────────
#
# What a delegated governor may do is decided only from state this module wrote:
# a record of every scope the SDK minted (a root from `Watchlight.scope`, a child
# from `attenuate`, a scope rebuilt by `scope_from_token`), captured when it was
# minted. A scope built by hand is not in the registry, and nothing a caller can
# set on a scope object changes its record.


class _IdentityMap:
    """A map keyed on an object's IDENTITY, held weakly. Never ``==`` or
    ``hash``: an object that claims to equal a registered one is not it."""

    __slots__ = ("_entries",)

    def __init__(self) -> None:
        self._entries: dict[int, tuple[Any, Any]] = {}

    def get(self, obj: Any) -> Any:
        entry = self._entries.get(id(obj))
        if entry is None or entry[0]() is not obj:
            return None
        return entry[1]

    def set(self, obj: Any, value: Any) -> None:
        key = id(obj)
        entries = self._entries

        def gone(ref: Any, key: int = key, entries: dict = entries) -> None:
            entry = entries.get(key)
            if entry is not None and entry[0] is ref:
                del entries[key]

        entries[key] = (weakref.ref(obj, gone), value)


@dataclass(frozen=True, eq=False)
class _ScopeRecord:
    """A minted scope's limits, captured when it was minted. The SDK reads a
    minted scope's limits only from here — never from the scope object."""

    agent: str
    allowed_tools: tuple
    allowed_resources: tuple
    allowed_intents: tuple
    expires_at: int
    depth: int
    max_depth: int
    time_budget_seconds: int
    actor_chain: tuple
    max_delegation_depth: int
    parent: Optional["_ScopeRecord"]


#: Scope → its _ScopeRecord, for every scope the SDK minted.
_MINTED = _IdentityMap()
#: _ScopeRecord → True, for every record invalidated by a call outside it.
_INVALIDATED = _IdentityMap()


def _restricted(values: Sequence[str]) -> bool:
    return bool(values) and _WILDCARD not in values


def _valid_prefix(matcher: Any) -> bool:
    """Whether ``matcher`` is a prefix matcher: one ``*``, as its last character."""
    return (
        isinstance(matcher, str) and len(matcher) > 1 and matcher.endswith(_WILDCARD)
        and matcher.count(_WILDCARD) == 1
    )


def _matcher_within(parent: Any, child: Any) -> bool:
    """Whether the parent matcher ``parent`` admits everything the child
    matcher ``child`` admits: the two are equal, or ``child`` is an exact
    resource ``parent`` admits, or a prefix at or under ``parent``'s prefix."""
    if not isinstance(child, str) or not child:
        return False
    if parent == child:
        return True
    if not _valid_prefix(parent):
        return False
    if _valid_prefix(child):
        pre, inner = parent[:-1], child[:-1]
        if not inner.startswith(pre) or not _resource_safe(inner, opaque=False):
            return False
        # What the child adds to the parent's prefix must be a remainder the
        # parent admits, and must not end in a run of dots that a resource
        # could complete into ``..`` or ``..;`` (``docs/.*`` is not within
        # ``docs/*``: ``docs/../x`` is under it).
        ext = inner[len(pre):]
        if not _remainder_admitted(ext):
            return False
        tail = unicodedata.normalize("NFKC", ext).split("/")[-1]
        return not (tail and set(tail) == {"."})
    if _WILDCARD in child:
        return False
    return _matcher_admits(parent, child) is True


def _resources_within(parent: Sequence[str], child: Sequence[str]) -> tuple[tuple, list[str]]:
    """A child's resource matchers held against its parent's: ``(granted,
    refused)``. An unrestricted parent (no matchers, or ``*``) grants the
    child's list as asked. An unrestricted child under a restricted parent
    inherits the parent's list. Otherwise each child matcher must be within
    some parent matcher (see :func:`_matcher_within`); every one that is not is
    in ``refused`` — never dropped."""
    parent, child = tuple(parent), tuple(child)
    if not _restricted(parent):
        return child, []
    if not _restricted(child):
        return parent, []
    refused = [m for m in child if not any(_matcher_within(p, m) for p in parent)]
    return child, refused


def _covering(parent: Sequence[str], granted: Sequence[str]) -> list[str]:
    """The parent matchers the engine is asked for, for a child granted
    ``granted`` (already within ``parent``): the child's own list under an
    unrestricted parent, else, for each child matcher, the first parent
    matcher it is within, once each."""
    if not _restricted(tuple(parent)):
        return list(granted)
    out: list[str] = []
    for m in granted:
        p = next(p for p in parent if _matcher_within(p, m))
        if p not in out:
            out.append(p)
    return out


def _mint(scope: "Scope", parent: Optional["Scope"], limits: Optional[dict[str, Any]] = None) -> bool:
    """Record ``scope`` as minted by the SDK, under ``parent`` (``None`` for a
    root). Returns whether it was minted.

    A root's limits come only from ``limits`` — what the governor checked
    before it built the scope. A child's come only from ``limits`` — what the engine granted, computed from the parent's
    record — and are clamped to the parent's record: tools and intents are
    intersected with the parent's, resources must be within the parent's,
    the expiry and budgets are capped, the depth is the parent's plus one
    within the maximum, and the chain extends the parent's by at most one
    name. A child of a scope that is not minted, or one whose limits do not
    fit its parent's record, is not minted."""
    if parent is None:
        if limits is None:
            return False
        _MINTED.set(scope, _ScopeRecord(
            agent=str(limits["agent"]),
            allowed_tools=tuple(_norm(limits["allowed_tools"])),
            allowed_resources=tuple(_norm(limits["allowed_resources"])),
            allowed_intents=tuple(_norm(limits["allowed_intents"])),
            expires_at=int(limits["expires_at"]),
            depth=0,
            max_depth=int(limits["max_depth"]),
            time_budget_seconds=int(limits["time_budget_seconds"]),
            actor_chain=tuple(limits["actor_chain"]),
            max_delegation_depth=int(limits["max_delegation_depth"]),
            parent=None,
        ))
        return True
    parent_rec = _MINTED.get(parent)
    if parent_rec is None or limits is None:
        return False
    held = set(parent_rec.allowed_tools)
    tools = tuple(t for t in _norm(limits["allowed_tools"]) if t in held)
    intents = tuple(_norm(limits["allowed_intents"]))
    if _restricted(parent_rec.allowed_intents):
        if _restricted(intents):
            allowed = set(parent_rec.allowed_intents)
            intents = tuple(i for i in intents if i in allowed)
            if not intents:  # nothing in common: never "unrestricted"
                return False
        else:
            intents = parent_rec.allowed_intents
    resources, refused = _resources_within(parent_rec.allowed_resources, _norm(limits["allowed_resources"]))
    if refused:
        return False
    depth = parent_rec.depth + 1
    if int(limits["depth"]) != depth or depth > parent_rec.max_delegation_depth:
        return False
    chain = tuple(limits["actor_chain"])
    if chain != parent_rec.actor_chain and chain[:-1] != parent_rec.actor_chain:
        return False
    _MINTED.set(scope, _ScopeRecord(
        agent=parent_rec.agent,
        allowed_tools=tools,
        allowed_resources=resources,
        allowed_intents=intents,
        expires_at=min(int(limits["expires_at"]), parent_rec.expires_at),
        depth=depth,
        max_depth=min(int(limits["max_depth"]), max(0, parent_rec.max_depth - 1)),
        time_budget_seconds=min(int(limits["time_budget_seconds"]), parent_rec.time_budget_seconds),
        actor_chain=chain,
        max_delegation_depth=parent_rec.max_delegation_depth,
        parent=parent_rec,
    ))
    return True


class _RecordLimits:
    """A minted scope's limits, read from its record, in the shape the
    attenuation check reads a parent: what :meth:`Scope._attenuate` and the
    previews hand it instead of the scope object."""

    __slots__ = (
        "_engine", "agent", "allowed_tools", "allowed_resources", "allowed_intents", "expires_at",
        "depth", "max_depth", "time_budget_seconds", "actor_chain", "max_delegation_depth",
    )

    def __init__(self, engine: Any, rec: _ScopeRecord) -> None:
        self._engine = engine
        self.agent = rec.agent
        self.allowed_tools = list(rec.allowed_tools)
        self.allowed_resources = list(rec.allowed_resources)
        self.allowed_intents = list(rec.allowed_intents)
        self.expires_at = rec.expires_at
        self.depth = rec.depth
        self.max_depth = rec.max_depth
        self.time_budget_seconds = rec.time_budget_seconds
        self.actor_chain = rec.actor_chain
        self.max_delegation_depth = rec.max_delegation_depth

    def _available_at(self, now: float) -> int:
        left = math.floor(self.expires_at - now)
        return max(0, min(self.time_budget_seconds, left))

    def _as_dict(self) -> dict[str, Any]:
        return {
            "allowed_tools": self.allowed_tools,
            "allowed_resources": _matchers(self.allowed_resources),
            "allowed_intents": self.allowed_intents,
            "max_depth": self.max_depth,
            "time_budget_seconds": self.time_budget_seconds,
            "depth": self.depth,
        }


def _record_of(scope: Any) -> Optional[_ScopeRecord]:
    """The record of a scope the SDK minted; ``None`` for any other object."""
    return _MINTED.get(scope)


def _invalidate(scope: "Scope") -> None:
    rec = _MINTED.get(scope)
    if rec is not None:
        _INVALIDATED.set(rec, True)


def _lineage_invalidated(scope: "Scope") -> bool:
    """Whether ``scope``'s record, or any record above it, is invalidated. A
    scope that is not minted has no record and nothing recorded against it. The
    walk is bounded by the record's ``max_delegation_depth``; a lineage longer
    than that is treated as invalidated (fail closed)."""
    rec = _MINTED.get(scope)
    if rec is None:
        return False
    r: Optional[_ScopeRecord] = rec
    for _ in range(rec.max_delegation_depth + 1):
        if r is None:
            return False
        if _INVALIDATED.get(r):
            return True
        r = r.parent
    return r is not None


def _in_lineage(scope: Any, ancestor: Any) -> bool:
    """Whether ``scope`` is ``ancestor`` or was minted under it — walking the
    registry's own parent links only. A scope that is not minted is in no
    lineage. The walk is bounded (fail closed: foreign)."""
    rec, anc = _MINTED.get(scope), _MINTED.get(ancestor)
    if rec is None or anc is None:
        return False
    r: Optional[_ScopeRecord] = rec
    for _ in range(rec.max_delegation_depth + 1):
        if r is None:
            return False
        if r is anc:
            return True
        r = r.parent
    return False


def _scope_label(depth: int, agent: str | None) -> str:
    """An attenuation record's ``resource``: the sub-agent the scope is for, when
    one is named, else the depth."""
    return f"scope for {agent}" if agent else f"sub-agent depth {depth}"


#: Constant reason for an engine grant that does not fit the parent's record.
_GRANT_NOT_WITHIN = "the granted scope is not within the parent scope's record"
#: Constant reason for a child resource matcher outside every parent matcher.
_RESOURCES_NOT_WITHIN = "a requested resource is not within the parent scope's resources"


def _step_claim_of(rec: _ScopeRecord) -> dict[str, Any]:
    """A minted level's granted dimensions, as a token claim."""
    return {
        "tools": list(rec.allowed_tools),
        "resources": list(rec.allowed_resources),
        "intents": list(rec.allowed_intents),
        "time_budget_seconds": rec.time_budget_seconds,
    }


def _limits_of(scope: "Scope") -> Any:
    """What the attenuation check reads as ``scope``'s limits: its record when
    the SDK minted it (never the object's fields, properties or class), else
    the object itself — an unminted scope mints nothing either way."""
    rec = _MINTED.get(scope)
    if rec is None:
        return scope
    return _RecordLimits(scope._engine, rec)


def _attenuation_outcome(
    parent: Any,
    *,
    tools: Sequence[str] | None,
    resources: Sequence[str] | None,
    intents: Sequence[str] | None,
    time_budget_seconds: int | None,
    available: int,
) -> dict[str, Any]:
    """Run the engine's strict-subset check for a child of ``parent`` (a
    :class:`Scope` or a :class:`ScopePreview`). Creates and records nothing: the
    one decision both :meth:`Scope.attenuate` and the previews act on, so the two
    cannot disagree.

    ``available`` is the whole seconds the parent can still give (see
    :meth:`Scope.remaining_seconds`). A budget the child NAMES is granted
    exactly or refused, never shortened: one above ``available`` is refused
    with a ``TimeBudget`` violation. A budget the child omits inherits
    ``available``. A parent with no whole second left grants nothing.

    Returns ``{"kind": "depth" | "deny" | "allow", ...}``."""
    child_depth = parent.depth + 1
    requested_tools = _norm(tools) if tools is not None else parent.allowed_tools

    # max_delegation_depth — a governance control, checked before the engine.
    if child_depth > parent.max_delegation_depth:
        return {"kind": "depth", "requested_tools": requested_tools, "child_depth": child_depth}

    # A named budget must be a whole number of seconds in range. Anything else
    # (0, a negative, a bool, a float, a string, a value past the engine's
    # range) is refused here with a fixed reason — never handed to the engine,
    # and recorded like any other refused attenuation.
    if time_budget_seconds is not None and not _is_valid_budget(time_budget_seconds):
        return {
            "kind": "deny",
            "requested_tools": requested_tools,
            "child_depth": child_depth,
            "violations": ["TimeBudget"],
            "reason": _INVALID_BUDGET,
        }

    # A parent with no whole second left can give no time, named or inherited.
    if available <= 0:
        return {
            "kind": "deny",
            "requested_tools": requested_tools,
            "child_depth": child_depth,
            "violations": ["TimeBudget"],
            "reason": _budget_refusal(0),
        }

    # A named budget larger than the parent can give — more than it has left,
    # or more than its own budget — is refused before the engine, with a reason
    # that states the seconds available.
    if time_budget_seconds is not None and time_budget_seconds > available:
        return {
            "kind": "deny",
            "requested_tools": requested_tools,
            "child_depth": child_depth,
            "violations": ["TimeBudget"],
            "reason": _budget_refusal(available),
        }

    # Resources are held against the parent's matchers here: each one the child
    # names must be within one of them (a narrower prefix is), or it is
    # refused — never dropped. The engine is asked for the parent matchers
    # that cover the child's, and the child is granted its own.
    wanted = _norm(resources) if resources is not None else list(parent.allowed_resources)
    resources_granted, refused = _resources_within(parent.allowed_resources, wanted)
    if refused:
        return {
            "kind": "deny",
            "requested_tools": requested_tools,
            "child_depth": child_depth,
            "violations": ["AllowedResources"],
            "reason": _RESOURCES_NOT_WITHIN,
        }
    request = {
        "allowed_tools": requested_tools,
        "allowed_resources": _matchers(_covering(parent.allowed_resources, resources_granted)),
        "allowed_intents": _norm(intents) if intents is not None else parent.allowed_intents,
        "max_depth": max(0, parent.max_depth - 1),
        # An absent budget inherits what the parent has left; a named one is
        # passed as given (already checked), and the engine checks it again.
        "time_budget_seconds": time_budget_seconds if time_budget_seconds is not None else available,
    }
    resp = json.loads(parent._engine.attenuate_scope(json.dumps(parent._as_dict()), json.dumps(request)))
    if resp.get("decision") != "Allow":
        violations = resp.get("violations") or []
        if "MaxDepth" in violations and parent.max_depth <= 0:
            # The engine's own depth budget is spent — the same deny.
            return {"kind": "depth", "requested_tools": requested_tools, "child_depth": child_depth}
        return {
            "kind": "deny",
            "requested_tools": requested_tools,
            "child_depth": child_depth,
            "violations": violations,
            "reason": resp.get("reason") or "requested scope is not a strict subset of the parent",
        }

    # The engine returns the CLAMPED grant — never the child's raw request.
    granted = resp.get("granted_scope") or {}
    granted_budget = granted.get("time_budget_seconds", request["time_budget_seconds"])
    # The engine compares a budget with the parent's GRANTED budget only. A
    # named budget must also fit in the time the parent has left: it is
    # refused, never shortened, so a child never starts work sized for time
    # it does not have. A named budget's grant must be exactly what was named,
    # and no grant may exceed what the parent has left.
    named_changed = time_budget_seconds is not None and granted_budget != time_budget_seconds
    if named_changed or granted_budget > available:
        return {
            "kind": "deny",
            "requested_tools": requested_tools,
            "child_depth": child_depth,
            "violations": ["TimeBudget"],
            "reason": _budget_refusal(available),
        }
    # The engine checked the covering matchers; the child is granted the ones
    # it named, each within them.
    return {
        "kind": "allow",
        "child_depth": child_depth,
        "grant": {
            "allowed_tools": granted.get("allowed_tools", request["allowed_tools"]),
            "allowed_resources": list(resources_granted),
            "allowed_intents": granted.get("allowed_intents", request["allowed_intents"]),
            "max_depth": granted.get("max_depth", request["max_depth"]),
            "time_budget_seconds": granted_budget,
            "depth": granted.get("depth", child_depth),
        },
    }


class Scope:
    """A capability scope that can spawn strictly-narrower child scopes.

    Create the root with :meth:`watchlight.Watchlight.scope`; call
    :meth:`attenuate` to derive a sub-agent scope. Every ``attenuate`` runs the
    real engine strict-subset validation and is written to the audit trail, so it
    streams into ``watchlight dev``. The tree is bounded by
    :attr:`max_delegation_depth`.
    """

    # No instance ``__dict__``: nothing can be written onto a scope to shadow a
    # method the SDK calls, and every field is one of these.
    __slots__ = (
        "_engine", "_audit_path", "_audit", "agent", "_allowed_tools", "_allowed_resources",
        "_allowed_intents", "max_depth", "time_budget_seconds", "depth", "max_delegation_depth",
        "node_id", "parent_id", "actor_chain", "_parent", "_signing_secrets", "issued_at",
        "_expires_at", "_sealed", "__weakref__",
    )

    def __init__(
        self,
        *,
        engine: Any,
        audit_path: str | pathlib.Path | None,
        agent: str,
        allowed_tools: Sequence[str] | None,
        allowed_resources: Sequence[str] | None,
        allowed_intents: Sequence[str] | None,
        max_depth: int,
        time_budget_seconds: int,
        depth: int,
        parent_id: str | None = None,
        audit: Optional[AuditTrail] = None,
        parent: Optional["Scope"] = None,
        signing_secrets: Optional[list[bytes]] = None,
        issued_at: Optional[int] = None,
        actor_chain: Sequence[str] | None = None,
        max_delegation_depth: int | None = None,
    ) -> None:
        """``parent`` is the scope this one was attenuated from (``None`` for a
        root) — it lets :meth:`to_token` serialise the full chain for engine
        replay. ``signing_secrets`` are the keys for :meth:`to_token` (newest
        first: the first signs, every one verifies), inherited
        by children; unset ⇒ minting fails closed. Never logged or written.
        ``issued_at`` is the epoch second this scope came into force (now)."""
        self._engine = engine
        # ``None`` when the governor writes no local file (``audit_file=False``).
        self._audit_path = pathlib.Path(audit_path) if audit_path is not None else None
        # The governor's audit trail (file + optional ``audit_sink``) — shared by
        # every scope in the tree, so attenuations report through the same sink.
        self._audit = audit if audit is not None else AuditTrail(self._audit_path)
        self.agent = agent
        self._allowed_tools = tuple(_norm(allowed_tools))
        self._allowed_resources = tuple(_norm(allowed_resources))
        self._allowed_intents = tuple(_norm(allowed_intents))
        self.max_depth = int(max_depth)
        self.time_budget_seconds = int(time_budget_seconds)
        self.depth = int(depth)
        #: The deepest any scope in this tree may be (the root is depth 0). Set
        #: on the root from the governor's ``max_delegation_depth`` and inherited
        #: by every child.
        # Never past the structural bound, however the scope was constructed.
        self.max_delegation_depth = min(
            int(max_delegation_depth) if max_delegation_depth is not None else self.depth + self.max_depth,
            MAX_CHAIN_LENGTH,
        )
        #: A short id for this scope and its parent's — so `watchlight dev` can
        #: reconstruct the exact attenuation tree (siblings at the same depth stay
        #: distinct). ``parent_id`` is None for a root scope.
        self.node_id = uuid.uuid4().hex[:8]
        self.parent_id = parent_id
        #: The ordered delegation chain a call made through this scope acts
        #: under, root first — ``["flight-booker", "seat-picker"]`` for a
        #: seat-picker spawned by a flight-booker. The last entry is the acting
        #: (leaf) agent. A root scope's chain is just the governor's agent; each
        #: :meth:`attenuate` that names an ``agent`` appends one entry, so the
        #: chain is at most ``max_delegation_depth + 1`` long.
        self.actor_chain: tuple[str, ...] = tuple(actor_chain if actor_chain is not None else [agent])
        self._parent = parent
        self._signing_secrets = signing_secrets
        #: Epoch seconds this scope came into force.
        self.issued_at = int(issued_at) if issued_at is not None else now_seconds()
        self._expires_at = self.issued_at + self.time_budget_seconds
        # An invariant, not a clamp: :meth:`attenuate` grants a child no more
        # than the whole seconds its parent has left, so a child's expiry is
        # never past its parent's. Kept so a scope can never outlive its parent
        # however it was constructed.
        if parent is not None:
            self._expires_at = min(self._expires_at, parent.expires_at)
        # Sealed from here on: a scope is authority, and any attribute set or
        # deleted after construction — its class included — is refused and
        # recorded (see __setattr__).
        object.__setattr__(self, "_sealed", True)

    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(self, "_sealed", False):
            self._refuse_change()
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        if getattr(self, "_sealed", False):
            self._refuse_change()
        object.__delattr__(self, name)

    @property
    def _invalidated(self) -> bool:
        """Whether a call through a delegated governor acting under this scope
        fell outside it. Every later call under this scope, or under any scope
        attenuated from it, is refused, and it attenuates nothing further.
        Process-local: a scope rebuilt with
        :meth:`watchlight.Watchlight.scope_from_token` does not carry it. Read
        only: the state lives in the registry."""
        rec = _MINTED.get(self)
        return bool(rec is not None and _INVALIDATED.get(rec))

    def _refuse_change(self, message: str = "a scope cannot be changed; attenuate() it to narrow it") -> NoReturn:
        """A scope never changes once made: record a value-free ``Deny``
        (reason ``authority_refused``), then raise ``TypeError``."""
        self._record(
            node_id=uuid.uuid4().hex[:8],
            parent_id=self.node_id,
            tools=self.allowed_tools,
            resource=_scope_label(self.depth, None),
            decision="Deny",
            depth=self.depth,
            reason=AUTHORITY_REFUSED,
            actor_chain=self.actor_chain if len(self.actor_chain) > 1 else None,
        )
        raise TypeError(message)

    @property
    def allowed_tools(self) -> list[str]:
        """The tools this scope holds (a copy: changing it changes nothing)."""
        return list(self._allowed_tools)

    @property
    def allowed_resources(self) -> list[str]:
        """The resource matchers this scope holds (a copy)."""
        return list(self._allowed_resources)

    @property
    def allowed_intents(self) -> list[str]:
        """The intents this scope holds (a copy)."""
        return list(self._allowed_intents)

    @property
    def expires_at(self) -> int:
        """Epoch seconds after which this scope is spent: ``issued_at +
        time_budget_seconds``, never past the parent's expiry (and, for a scope
        rebuilt from a token, never past the token's ``exp``)."""
        return self._expires_at

    def remaining_seconds(self) -> int:
        """The whole seconds this scope can still give a child: the time left
        before :attr:`expires_at` on the wall clock, rounded down, and never
        more than :attr:`time_budget_seconds`. ``0`` once less than one second
        is left. With 2.9 seconds left, 2 are available.

        This is what a child that names no ``time_budget_seconds`` inherits,
        and the most a child may name: a larger named budget is refused, never
        shortened."""
        return self._available_at(time.time())

    def _available_at(self, now: float) -> int:
        left = math.floor(self._expires_at - now)
        return max(0, min(self.time_budget_seconds, left))

    def _bind_expiry(self, exp: int) -> None:
        """Lower this scope's expiry (never raise it). Used when a scope is
        rebuilt from a token so it cannot outlive the token."""
        object.__setattr__(self, "_expires_at", min(self._expires_at, int(exp)))
        rec = _MINTED.get(self)
        if rec is not None and self._expires_at < rec.expires_at:
            _MINTED.set(self, replace(rec, expires_at=self._expires_at))

    @property
    def expired(self) -> bool:
        """True once this scope is past :attr:`expires_at`."""
        return now_seconds() >= self._expires_at

    def assert_active(self) -> None:
        """Fail closed on a spent scope: raises :class:`ScopeTokenError`
        (``expired``) once the scope is past :attr:`expires_at`. Called by
        :meth:`attenuate` and :meth:`to_token`; call it yourself before acting
        under a scope you hold across time (e.g. a scope rebuilt from a token in
        a long-running worker)."""
        if self.expired:
            raise ScopeTokenError("expired", _EXPIRED_SCOPE)

    def to_token(self, *, ttl_seconds: Optional[int] = None) -> str:
        """Serialise this scope for another process: an HMAC-signed token carrying
        the root grant and the engine-granted scope at every level down to this
        one. The receiving :meth:`watchlight.Watchlight.scope_from_token` verifies
        the signature and time window, then re-runs the engine's strict-subset
        attenuation level by level — the token is integrity across processes
        sharing the secret, never authority. ``ttl_seconds`` defaults to — and
        is always capped at — the scope's remaining lifetime
        (:attr:`expires_at`). Fails closed with :class:`ScopeTokenError` when no
        ``signing_secret`` was configured or the scope has no remaining lifetime.
        The token never carries argument values, audit paths, or the secret.

        A scope that was invalidated by a call outside it, or one attenuated
        from such a scope, mints no token: it raises :class:`AttenuationDenied`
        (``delegation_invalidated``) and records the refusal, exactly as
        :meth:`attenuate` does. Invalidation is local to the process; keep
        ``ttl_seconds`` short for scopes handed to other processes."""
        # The FIRST configured secret signs; the rest exist so a token signed
        # under a previous one still verifies while it is listed.
        secret = signing_secret(self._signing_secrets)
        self.assert_active()
        rec = _MINTED.get(self)
        if rec is None:
            # A scope the SDK did not mint is not authority: it mints no token.
            self._refuse_change("to_token: a scope the SDK did not mint mints no token")
        if _lineage_invalidated(self):
            self._deny_invalidated(list(rec.allowed_tools), None)
        now = now_seconds()
        if now >= rec.expires_at:
            raise ScopeTokenError("expired", _EXPIRED_SCOPE)
        remaining = rec.expires_at - now
        ttl = remaining if ttl_seconds is None else ttl_seconds
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl <= 0:
            raise ScopeTokenError("lifetime", "ttl_seconds must be a positive integer")
        exp = min(now + ttl, rec.expires_at)

        # Walk the minted records to the root, collecting each level's GRANTED
        # dimensions — never the scope objects' fields.
        levels: list[_ScopeRecord] = []
        r: Optional[_ScopeRecord] = rec
        while r is not None:
            levels.insert(0, r)
            r = r.parent
        root = _step_claim_of(levels[0])
        root["max_depth"] = levels[0].max_depth
        chain = [_step_claim_of(lvl) for lvl in levels[1:]]
        if len(chain) != rec.depth:
            raise ScopeTokenError("mismatch", "scope lineage does not match its depth")
        claims = {"agent": rec.agent, "root": root, "chain": chain, "depth": rec.depth, "iat": now, "exp": exp}
        return sign_scope_token(claims, secret)

    # ── the primitive ───────────────────────────────────────────────

    def attenuate(
        self,
        *,
        tools: Sequence[str] | None = None,
        resources: Sequence[str] | None = None,
        intents: Sequence[str] | None = None,
        time_budget_seconds: int | None = None,
        agent: str | None = None,
    ) -> "Scope":
        """Derive a sub-agent scope — a **strict subset** of this one.

        Any dimension you omit inherits the parent's (and the engine clamps it
        regardless). Raises :class:`AttenuationDenied` if the request exceeds the
        parent — or :class:`DelegationDepthExceeded`, a subclass, when the child
        would be deeper than :attr:`max_delegation_depth`. A scope that was
        invalidated by a call outside it (see
        :meth:`watchlight.Watchlight.delegate`), or one attenuated from such a
        scope, raises :class:`AttenuationDenied` too.

        ``time_budget_seconds`` is granted exactly or refused, never shortened.
        Omit it to inherit this scope's :meth:`remaining_seconds`. A named
        budget larger than :meth:`remaining_seconds` (or than this scope's own
        budget) raises :class:`AttenuationDenied` with a ``TimeBudget``
        violation whose reason states the seconds available. A spent scope
        raises :class:`~watchlight.scope_token.ScopeTokenError` (``expired``),
        and one with less than a second left grants nothing either.

        ``agent`` names the sub-agent this scope is spawned FOR, appending it to
        the child's :attr:`actor_chain` — what a delegated governor
        (:meth:`watchlight.Watchlight.delegate`) records and what a policy reads
        as ``context.actor_chain``. Omit it to narrow authority without naming a
        new actor: the child then inherits the parent's chain unchanged.
        """
        return self._attenuate(
            tools=tools, resources=resources, intents=intents,
            time_budget_seconds=time_budget_seconds, agent=agent, now=None,
        )

    def _attenuate(
        self,
        *,
        tools: Sequence[str] | None,
        resources: Sequence[str] | None,
        intents: Sequence[str] | None,
        time_budget_seconds: int | None,
        agent: str | None,
        now: float | None,
    ) -> "Scope":
        """:meth:`attenuate`, at the wall-clock instant ``now`` (``None``: the
        current time). Only a token replay pins it, so every level of the chain
        is checked at the one instant the replayed root was issued."""
        self.assert_active()  # a spent scope grants nothing further (fail-closed)
        at = time.time() if now is None else now
        # The parent's limits: its minted record, never the object's fields.
        lim = _limits_of(self)
        minted = lim is not self
        if minted and math.floor(at) >= lim.expires_at:
            raise ScopeTokenError("expired", _EXPIRED_SCOPE)
        # Bounded before the engine and before any record: the requested tools,
        # the sub-agent's name and the chain it extends are all written down.
        tools, resources, intents, agent = _check_request(
            tools, resources, intents, agent, lim.actor_chain, "attenuate()"
        )
        # A named sub-agent's records carry the chain it would act under.
        named = (*lim.actor_chain, agent) if agent else None
        # A scope invalidated by a call outside it, or one under an invalidated
        # ancestor, grants nothing further.
        if _lineage_invalidated(self):
            self._deny_invalidated(_norm(tools) if tools is not None else lim.allowed_tools, agent)
        out = _attenuation_outcome(
            lim, tools=tools, resources=resources, intents=intents,
            time_budget_seconds=time_budget_seconds, available=lim._available_at(at),
        )
        if out["kind"] == "depth":
            # A hop past max_delegation_depth is a deny: the child is never created.
            self._deny_depth(out["requested_tools"], out["child_depth"], agent)
        if out["kind"] == "deny":
            self._record(
                node_id=uuid.uuid4().hex[:8],
                parent_id=self.node_id,
                tools=out["requested_tools"],
                resource=_scope_label(out["child_depth"], agent),
                decision="Deny",
                depth=out["child_depth"],
                reason=out["reason"],
                actor_chain=named,
            )
            raise AttenuationDenied(out["violations"], out["reason"])

        grant = out["grant"]
        chain = named if named else tuple(lim.actor_chain)
        child = Scope(
            engine=lim._engine,
            audit_path=self._audit_path,
            agent=lim.agent,
            allowed_tools=grant["allowed_tools"],
            allowed_resources=grant["allowed_resources"],
            allowed_intents=grant["allowed_intents"],
            max_depth=grant["max_depth"],
            time_budget_seconds=grant["time_budget_seconds"],
            depth=grant["depth"],
            max_delegation_depth=lim.max_delegation_depth,
            parent_id=self.node_id,
            audit=self._audit,
            parent=self,
            signing_secrets=self._signing_secrets,
            # Issued at the instant its budget was checked against the parent.
            issued_at=math.floor(at),
            # Naming the sub-agent this scope is spawned for extends the
            # delegation chain; narrowing without a name leaves the acting
            # identity unchanged.
            actor_chain=chain,
        )
        if minted and not _mint(child, self, {
            **grant,
            "expires_at": min(math.floor(at) + int(grant["time_budget_seconds"]), lim.expires_at),
            "actor_chain": chain,
        }):
            # The engine's grant does not fit the parent's record: refused and
            # recorded, never minted.
            self._record(
                node_id=uuid.uuid4().hex[:8],
                parent_id=self.node_id,
                tools=out["grant"]["allowed_tools"],
                resource=_scope_label(out["child_depth"], agent),
                decision="Deny",
                depth=out["child_depth"],
                reason=_GRANT_NOT_WITHIN,
                actor_chain=named,
            )
            raise AttenuationDenied([], _GRANT_NOT_WITHIN)
        self._record(
            node_id=child.node_id,
            parent_id=self.node_id,
            tools=child.allowed_tools,
            resource=_scope_label(child.depth, agent),
            decision="Allow",
            depth=child.depth,
            actor_chain=named,
        )
        return child

    def preview_attenuate(
        self,
        *,
        tools: Sequence[str] | None = None,
        resources: Sequence[str] | None = None,
        intents: Sequence[str] | None = None,
        time_budget_seconds: int | None = None,
        agent: str | None = None,
    ) -> "ScopePreview":
        """What :meth:`attenuate` would grant, without granting it or recording
        anything — for showing a sub-agent's effective authority. Runs the same
        engine check and returns a :class:`ScopePreview`: the engine's grant, or
        the violations and reason it would be refused with. A preview is data,
        never a scope: it cannot authorize, delegate, or mint a token. Under an
        invalidated lineage it reports the refusal :meth:`attenuate` would raise
        (``reason_code`` ``delegation_invalidated``), still recording nothing."""
        self.assert_active()
        lim = _limits_of(self)
        tools, resources, intents, agent = _check_request(
            tools, resources, intents, agent, lim.actor_chain, "preview_attenuate()"
        )
        if _lineage_invalidated(self):
            return ScopePreview(
                engine=self._engine,
                allowed=False,
                tools=_norm(tools) if tools is not None else self.allowed_tools,
                resources=(),
                intents=(),
                max_depth=0,
                time_budget_seconds=0,
                depth=self.depth + 1,
                max_delegation_depth=self.max_delegation_depth,
                actor_chain=(*self.actor_chain, agent) if agent else self.actor_chain,
                violations=[],
                reason=_INVALIDATED_REASON,
                reason_code=DELEGATION_INVALIDATED,
            )
        return _preview_child(
            lim, tools=tools, resources=resources, intents=intents,
            time_budget_seconds=time_budget_seconds, agent=agent,
            available=lim._available_at(time.time()),
        )

    def _deny_invalidated(self, requested_tools: Sequence[str], agent: str | None) -> NoReturn:
        """Refuse an attenuation or a token under an invalidated lineage: record
        the deny, then raise :class:`AttenuationDenied` with no violations and
        the reason ``delegation_invalidated``."""
        self._record(
            node_id=uuid.uuid4().hex[:8],
            parent_id=self.node_id,
            tools=requested_tools,
            resource=_scope_label(self.depth + 1, agent),
            decision="Deny",
            depth=self.depth + 1,
            reason=_INVALIDATED_REASON,
            actor_chain=(*self.actor_chain, agent) if agent else None,
        )
        raise AttenuationDenied([], _INVALIDATED_REASON)

    def _deny_depth(self, requested_tools: Sequence[str], child_depth: int, agent: str | None = None) -> NoReturn:
        """Refuse a hop past :attr:`max_delegation_depth`: record the deny — the
        observed depth and the limit — then raise. The child is never created."""
        err = DelegationDepthExceeded(child_depth, self.max_delegation_depth)
        self._record(
            node_id=uuid.uuid4().hex[:8],
            parent_id=self.node_id,
            tools=requested_tools,
            resource=_scope_label(child_depth, agent),
            decision="Deny",
            depth=child_depth,
            reason=err.reason,
            reason_code=DELEGATION_DEPTH_EXCEEDED,
            max_delegation_depth=self.max_delegation_depth,
            actor_chain=(*self.actor_chain, agent) if agent else None,
        )
        raise err

    # ── internals ───────────────────────────────────────────────────

    def _as_dict(self) -> dict[str, Any]:
        return {
            "allowed_tools": self.allowed_tools,
            "allowed_resources": _matchers(self.allowed_resources),
            "allowed_intents": self.allowed_intents,
            "max_depth": self.max_depth,
            "time_budget_seconds": self.time_budget_seconds,
            "depth": self.depth,
        }

    def _emit_root(self) -> None:
        """Record this scope as the root of an attenuation tree (parent-less), so
        the console shows the authority the tree starts from."""
        self._record(
            node_id=self.node_id,
            parent_id=None,
            tools=self.allowed_tools,
            resource="root scope",
            decision="Allow",
            depth=self.depth,
        )

    def _record(
        self,
        *,
        node_id: str,
        parent_id: str | None,
        tools: Sequence[str],
        resource: str,
        decision: str,
        depth: int,
        reason: str = "",
        reason_code: str = "",
        max_delegation_depth: int | None = None,
        actor_chain: Sequence[str] | None = None,
    ) -> None:
        # Value-free by construction — a scope's dimensions are capability NAMES,
        # never argument values. Shape stays compatible with `watchlight dev`'s
        # decision table (ts/agent/intent/resource/decision) and adds
        # node_id/parent_id/tools/depth so it can also draw the attenuation TREE.
        record: dict[str, Any] = {
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "agent": self.agent,
            "intent": "attenuate",
            "event": "attenuation",
            "node_id": node_id,
            "resource": resource,
            "decision": decision,
            "depth": depth,
            "tools": list(tools),
        }
        if parent_id:
            record["parent_id"] = parent_id
        if reason:
            record["reason"] = reason
        if reason_code:
            record["reason_code"] = reason_code
        if max_delegation_depth is not None:
            record["max_delegation_depth"] = max_delegation_depth
        # The named sub-agent the scope is for, and the chain it acts under.
        if actor_chain:
            record["actor_chain"] = list(actor_chain)
        # One funnel: the governor's file + optional sink (see watchlight._audit).
        self._audit.write(record)

    def __repr__(self) -> str:
        return (
            f"Scope(depth={self.depth}, tools={self.allowed_tools}, "
            f"intents={self.allowed_intents}, max_depth={self.max_depth})"
        )


def _attenuate_scope(scope: Scope, **kw: Any) -> Scope:
    """Attenuate ``scope`` through :class:`Scope`'s own method, never through
    the object: what the SDK calls on a scope it was handed."""
    return Scope._attenuate(scope, now=None, **kw)


def _deny_invalidated_scope(scope: Scope, tools: Sequence[str], agent: Optional[str]) -> NoReturn:
    """Refuse a grant from an invalidated lineage (recorded, raises)."""
    Scope._deny_invalidated(scope, tools, agent)


def _minted_child_of(child: Any, parent: Scope, agent: str) -> bool:
    """``True`` when ``child`` was minted directly under ``parent`` for the
    sub-agent ``agent``: its record's parent is ``parent``'s record, and the
    last name in its recorded chain is ``agent``."""
    c = _MINTED.get(child)
    p = _MINTED.get(parent)
    if c is None or p is None or c.parent is not p:
        return False
    return bool(c.actor_chain) and c.actor_chain[-1] == agent


class ScopePreview:
    """What a scope would be granted — the engine's answer, as data, with nothing
    recorded.

    Returned by :meth:`watchlight.Watchlight.preview_scope` and
    :meth:`Scope.preview_attenuate`, for showing an agent's effective authority
    without writing to the audit trail. It runs the same engine strict-subset
    check as :meth:`Scope.attenuate`, but it is not a grant: it has no
    ``attenuate``, cannot authorize, delegate or mint a token, and nothing is
    recorded. :meth:`preview_attenuate` previews the next level down.

    ``allowed`` says whether the scope would be granted. When it would not,
    ``violations`` and ``reason`` say why (``reason_code`` is
    ``DELEGATION_DEPTH_EXCEEDED`` for a hop past the depth limit, and
    ``delegation_invalidated`` under an invalidated lineage) and ``tools``
    is the requested set.
    """

    def __init__(
        self,
        *,
        engine: Any,
        allowed: bool,
        tools: Sequence[str] | None,
        resources: Sequence[str] | None,
        intents: Sequence[str] | None,
        max_depth: int,
        time_budget_seconds: int,
        depth: int,
        max_delegation_depth: int,
        actor_chain: Sequence[str],
        violations: Sequence[str] = (),
        reason: str = "",
        reason_code: str | None = None,
    ) -> None:
        self._engine = engine
        self.allowed = bool(allowed)
        self.allowed_tools = _norm(tools)
        self.allowed_resources = _norm(resources)
        self.allowed_intents = _norm(intents)
        self.max_depth = int(max_depth)
        self.time_budget_seconds = int(time_budget_seconds)
        self.depth = int(depth)
        self.max_delegation_depth = min(int(max_delegation_depth), MAX_CHAIN_LENGTH)
        self.actor_chain: tuple[str, ...] = tuple(actor_chain)
        self.violations = list(violations)
        self.reason = reason
        self.reason_code = reason_code

    def _as_dict(self) -> dict[str, Any]:
        return {
            "allowed_tools": self.allowed_tools,
            "allowed_resources": _matchers(self.allowed_resources),
            "allowed_intents": self.allowed_intents,
            "max_depth": self.max_depth,
            "time_budget_seconds": self.time_budget_seconds,
            "depth": self.depth,
        }

    def preview_attenuate(
        self,
        *,
        tools: Sequence[str] | None = None,
        resources: Sequence[str] | None = None,
        intents: Sequence[str] | None = None,
        time_budget_seconds: int | None = None,
        agent: str | None = None,
    ) -> "ScopePreview":
        """Preview the next level down, exactly as :meth:`Scope.attenuate`
        would decide it. Below a preview that would be refused, nothing would be
        granted either."""
        tools, resources, intents, agent = _check_request(
            tools, resources, intents, agent, self.actor_chain, "preview_attenuate()"
        )
        if not self.allowed:
            return ScopePreview(
                engine=self._engine,
                allowed=False,
                tools=_norm(tools) if tools is not None else self.allowed_tools,
                resources=(),
                intents=(),
                max_depth=0,
                time_budget_seconds=0,
                depth=self.depth + 1,
                max_delegation_depth=self.max_delegation_depth,
                actor_chain=(*self.actor_chain, agent) if agent else self.actor_chain,
                violations=self.violations,
                reason="its parent scope would not be granted",
                reason_code=self.reason_code,
            )
        # A preview stands for a scope created now, at the same instant as its
        # parent. A real scope's issue time is rounded down to the second, so
        # the time it has left right after creation is its budget less a
        # fraction of a second: rounded down, one second less. The preview
        # applies the same loss, so it never grants what attenuate() would
        # refuse.
        return _preview_child(
            self, tools=tools, resources=resources, intents=intents,
            time_budget_seconds=time_budget_seconds, agent=agent,
            available=max(0, self.time_budget_seconds - 1),
        )

    def to_dict(self) -> dict[str, Any]:
        """The preview as plain data — for a template or a JSON response."""
        out: dict[str, Any] = {
            "allowed": self.allowed,
            "tools": list(self.allowed_tools),
            "resources": list(self.allowed_resources),
            "intents": list(self.allowed_intents),
            "depth": self.depth,
            "max_depth": self.max_depth,
            "time_budget_seconds": self.time_budget_seconds,
            "actor_chain": list(self.actor_chain),
        }
        if not self.allowed:
            out["violations"] = list(self.violations)
            out["reason"] = self.reason
            if self.reason_code:
                out["reason_code"] = self.reason_code
        return out

    def __repr__(self) -> str:
        if not self.allowed:
            return f"ScopePreview(allowed=False, depth={self.depth}, violations={self.violations})"
        return f"ScopePreview(depth={self.depth}, tools={self.allowed_tools}, intents={self.allowed_intents})"


def _preview_child(
    parent: Any,
    *,
    tools: Sequence[str] | None,
    resources: Sequence[str] | None,
    intents: Sequence[str] | None,
    time_budget_seconds: int | None,
    agent: str | None,
    available: int,
) -> ScopePreview:
    """The :class:`ScopePreview` of a child of ``parent`` — nothing recorded."""
    out = _attenuation_outcome(
        parent, tools=tools, resources=resources, intents=intents,
        time_budget_seconds=time_budget_seconds, available=available,
    )
    chain = (*parent.actor_chain, agent) if agent else tuple(parent.actor_chain)
    if out["kind"] == "allow":
        g = out["grant"]
        return ScopePreview(
            engine=parent._engine,
            allowed=True,
            tools=g["allowed_tools"],
            resources=g["allowed_resources"],
            intents=g["allowed_intents"],
            max_depth=g["max_depth"],
            time_budget_seconds=g["time_budget_seconds"],
            depth=g["depth"],
            max_delegation_depth=parent.max_delegation_depth,
            actor_chain=chain,
        )
    if out["kind"] == "depth":
        err = DelegationDepthExceeded(out["child_depth"], parent.max_delegation_depth)
        violations, reason, code = list(err.violations), err.reason, DELEGATION_DEPTH_EXCEEDED
    else:
        violations, reason, code = out["violations"], out["reason"], None
    return ScopePreview(
        engine=parent._engine,
        allowed=False,
        tools=out["requested_tools"],
        resources=(),
        intents=(),
        max_depth=0,
        time_budget_seconds=0,
        depth=out["child_depth"],
        max_delegation_depth=parent.max_delegation_depth,
        actor_chain=chain,
        violations=violations,
        reason=reason,
        reason_code=code,
    )
