"""A delegated governor checks every call against its delegated scope.

``Watchlight.delegate`` narrows a sub-agent's scope; every ``authorize``,
``tool`` and ``test`` call through the returned governor is checked against that
scope (tool, resource, intent, time budget) before the policy is consulted. A
call outside the scope is a ``Deny``, recorded with a ``reason_code`` and the
dimension names, and a tool, resource or intent outside it invalidates the
governor and every governor delegated from it.

The TypeScript twin is ``ts/test/delegated-scope.test.mjs``; both lanes run the
shared ``tests/fixtures/scope_membership.json``. Runs the real
``watchlight_engine``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import pathlib
import re
import time
import types

import pytest

pytest.importorskip("watchlight_engine")

import watchlight  # noqa: E402
from watchlight import (  # noqa: E402
    DENY_REASON,
    AttenuationDenied,
    Denied,
    NeedsApproval,
    ReservedContextError,
    ScopeTokenError,
    Watchlight,
    principals,
)
from watchlight.attenuation import AttenuationDenied, Scope, _resources_within, _scope_membership  # noqa: E402

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "scope_membership.json"
PERMIT_ALL = "permit(principal, action, resource);"
FORBID_ALL = "forbid(principal, action, resource);"
SCOPE_KEYS = ("reason_code", "violations")


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Spy:
    """A binding that counts its calls in ``calls[name]`` and returns ``value``."""

    def __init__(self, calls: dict, name: str, value) -> None:
        self.calls, self.name, self.value = calls, name, value

    def __call__(self, *args, **kwargs):
        self.calls[self.name] += 1
        return self.value


def _gov(tmp_path: pathlib.Path, policy: str = PERMIT_ALL, **opts) -> Watchlight:
    g = Watchlight(agent="root", audit_dir=str(tmp_path / ".watchlight"), **opts)
    g.allow(policy)
    return g


def _records(tmp_path: pathlib.Path) -> list[dict]:
    path = tmp_path / ".watchlight" / "audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _decisions(tmp_path: pathlib.Path) -> list[dict]:
    return [r for r in _records(tmp_path) if r.get("event", "decision") == "decision"]


def _drop_scope(gov: Watchlight) -> None:
    """Simulate a delegation whose minted scope is missing (internal registry)."""
    watchlight._DELEGATIONS.set(gov, watchlight._Delegation(None, gov.actor_chain))


def _picker(g: Watchlight, **opts) -> Watchlight:
    root = g.scope(tools=["search", "book"], **opts)
    return g.delegate(root, "seat-picker", tools=["search"])


# 1. an out-of-scope tool under permit-all ─────────────────────────────────────

def test_an_out_of_scope_tool_is_denied_and_its_body_never_runs(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    ran = []

    @picker.tool(intent="book")
    def book(card):
        ran.append(card)
        return "booked"

    with pytest.raises(Denied) as err:
        book(card="CANARY")
    assert ran == []
    assert err.value.reason == DENY_REASON
    rec = _decisions(tmp_path)[-1]
    assert rec["decision"] == "Deny" and rec["intent"] == "book" and rec["resource"] == "tool/book"
    assert rec["reason_code"] == "scope_violation"
    assert rec["violations"] == ["AllowedTools"]
    assert rec["actor_chain"] == ["root", "seat-picker"] and rec["agent"] == "seat-picker"
    assert rec["decision_id"]
    text = (tmp_path / ".watchlight" / "audit.jsonl").read_text()
    assert "CANARY" not in text


def test_an_out_of_scope_async_tool_is_denied_and_its_body_never_runs(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    ran = []

    @picker.tool(intent="book")
    async def book(card):
        ran.append(card)
        return "booked"

    with pytest.raises(Denied):
        asyncio.run(book(card="CANARY"))
    assert ran == []
    rec = _decisions(tmp_path)[-1]
    assert rec["reason_code"] == "scope_violation" and rec["violations"] == ["AllowedTools"]
    assert "CANARY" not in (tmp_path / ".watchlight" / "audit.jsonl").read_text()


def test_the_tool_name_is_checked_even_when_the_resource_is_overridden(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)

    @picker.tool(intent="search", resource="tool/search")
    def book():
        return "booked"

    with pytest.raises(Denied):
        book()
    assert _decisions(tmp_path)[-1]["violations"] == ["AllowedTools"]


# 2. an in-scope tool follows the policy ──────────────────────────────────────

def test_an_in_scope_tool_follows_the_policy(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)

    @picker.tool(intent="search")
    def search():
        return "found"

    assert search() == "found"
    rec = _decisions(tmp_path)[-1]
    assert rec["decision"] == "Allow"
    assert not any(k in rec for k in SCOPE_KEYS)


def test_an_in_scope_tool_is_denied_by_a_forbid_policy(tmp_path):
    g = _gov(tmp_path, FORBID_ALL)
    picker = _picker(g)

    @picker.tool(intent="search")
    def search():
        return "found"

    with pytest.raises(Denied):
        search()
    rec = _decisions(tmp_path)[-1]
    assert rec["decision"] == "Deny"
    assert not any(k in rec for k in SCOPE_KEYS)
    # A policy Deny does not invalidate.
    assert picker.delegated_scope._invalidated is False


# 3. resources ────────────────────────────────────────────────────────────────

def test_a_resource_matcher_bounds_the_resource(tmp_path):
    g = _gov(tmp_path)
    root = g.scope(tools=["read"], resources=["docs/*"])
    reader = g.delegate(root, "reader")
    assert reader.authorize(action="read", resource="docs/a")["allowed"] is True
    d = reader.authorize(action="read", resource="secrets/a")
    assert d["decision"] == "Deny" and d["reason"] == DENY_REASON
    rec = _decisions(tmp_path)[-1]
    assert rec["reason_code"] == "scope_violation" and rec["violations"] == ["AllowedResources"]


def test_an_empty_resource_list_is_unrestricted(tmp_path):
    g = _gov(tmp_path)
    reader = g.delegate(g.scope(tools=["read"]), "reader")
    assert reader.authorize(action="read", resource="secrets/a")["allowed"] is True


def test_a_wildcard_resource_is_unrestricted():
    # The engine never grants `*` to a sub-agent, so the rule is pinned on the
    # pure membership function.
    scope = types.SimpleNamespace(allowed_tools=["read"], allowed_resources=["*"], allowed_intents=[], expires_at=10)
    assert _scope_membership(scope, "read", "secrets/a", "read", 1) == {"allowed": True}


def test_a_matcher_form_the_lane_cannot_evaluate_is_denied(tmp_path):
    g = _gov(tmp_path)
    reader = g.delegate(g.scope(tools=["read"], resources=["docs/*/a"]), "reader")
    assert reader.authorize(action="read", resource="docs/x/a")["decision"] == "Deny"
    assert _decisions(tmp_path)[-1]["violations"] == ["AllowedResources"]


def test_a_resource_callable_runs_only_after_the_tool_and_intent_pass(tmp_path):
    g = _gov(tmp_path)
    reader = g.delegate(g.scope(tools=["read"], resources=["docs/*"]), "reader")
    calls = {"principal": 0, "context": 0}
    prin = Spy(calls, "principal", principals.user("alice"))
    ctx = Spy(calls, "context", {})

    @reader.tool(intent="read", resource=lambda path: path, principal=prin, context=ctx)
    def read(path):
        return path

    with pytest.raises(Denied):
        read("secrets/a")
    # The resource was outside the scope: neither the principal nor the
    # context binding ran.
    assert calls == {"principal": 0, "context": 0}


# 4. intents ──────────────────────────────────────────────────────────────────

def _researcher(g: Watchlight, intents) -> Watchlight:
    root = g.scope(tools=["search", "book"], intents=["research", "book"])
    return g.delegate(root, "researcher", tools=["search"], intents=intents)


def test_an_intent_outside_the_scope_is_denied(tmp_path):
    g = _gov(tmp_path)
    r = _researcher(g, ["research"])

    @r.tool(intent="book")
    def search():
        return "found"

    with pytest.raises(Denied):
        search()
    rec = _decisions(tmp_path)[-1]
    assert rec["reason_code"] == "scope_violation" and rec["violations"] == ["AllowedIntents"]


def test_no_intent_under_restricted_intents_is_intent_required_and_does_not_invalidate(tmp_path):
    g = _gov(tmp_path)
    r = _researcher(g, ["research"])

    @r.tool(intent="")
    def search():
        return "found"

    with pytest.raises(Denied):
        search()
    rec = _decisions(tmp_path)[-1]
    assert rec["reason_code"] == "intent_required" and rec["violations"] == ["AllowedIntents"]
    assert r.delegated_scope._invalidated is False

    @r.tool(intent="research")
    def search():  # noqa: F811 — the same tool, now with an intent
        return "found"

    assert search() == "found"


def test_empty_intents_are_unrestricted(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    assert picker.authorize(action="search")["allowed"] is True

    @picker.tool(intent="anything")
    def search():
        return "found"

    assert search() == "found"


# 5. nested delegates ─────────────────────────────────────────────────────────

def test_a_nested_delegate_is_limited_to_its_own_scope(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    row = g.delegate(picker, "row-checker")

    @row.tool(intent="book")
    def book():
        return "booked"

    with pytest.raises(Denied):
        book()
    rec = _decisions(tmp_path)[-1]
    assert rec["actor_chain"] == ["root", "seat-picker", "row-checker"]
    assert rec["reason_code"] == "scope_violation"
    with pytest.raises(AttenuationDenied):
        g.delegate(picker, "x", tools=["book"])
    # The child's violation invalidates the child, not its parent.
    assert picker.authorize(action="search")["allowed"] is True


# 6. time budget ──────────────────────────────────────────────────────────────

def test_an_expired_budget_is_denied_without_invalidating(tmp_path, monkeypatch):
    clock = Clock(1_800_000_000.0)
    monkeypatch.setattr(time, "time", clock)
    g = _gov(tmp_path)
    picker = _picker(g, time_budget_seconds=10)
    ran = []

    @picker.tool(intent="search")
    def search():
        ran.append(1)
        return "found"

    clock.now += 11
    with pytest.raises(Denied):
        search()
    assert ran == []
    rec = _decisions(tmp_path)[-1]
    assert rec["reason_code"] == "time_budget_exceeded" and rec["violations"] == ["TimeBudget"]
    assert picker.delegated_scope._invalidated is False
    # Not invalidated: back inside the budget, the same call is allowed.
    clock.now -= 11
    assert search() == "found"


# 7. invalidation ─────────────────────────────────────────────────────────────

def test_a_violation_invalidates_the_governor_and_its_delegates(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    child = g.delegate(picker, "child")  # delegated before the violation
    assert picker.authorize(action="book")["decision"] == "Deny"

    d = picker.authorize(action="search")
    assert d["decision"] == "Deny" and d["reason"] == DENY_REASON
    rec = _decisions(tmp_path)[-1]
    assert rec["reason_code"] == "delegation_invalidated" and "violations" not in rec
    assert child.authorize(action="search")["decision"] == "Deny"
    assert _decisions(tmp_path)[-1]["reason_code"] == "delegation_invalidated"

    with pytest.raises(AttenuationDenied):
        g.delegate(picker, "later")
    refused = [r for r in _records(tmp_path) if r.get("event") == "attenuation" and r["decision"] == "Deny"]
    assert refused and refused[-1]["actor_chain"] == ["root", "seat-picker", "later"]
    # The root governor and the root scope are untouched.
    assert g.authorize(action="book")["allowed"] is True
    sibling = g.delegate(picker.delegated_scope._parent, "sibling", tools=["search"])
    assert sibling.authorize(action="search")["allowed"] is True


# 8. approval cannot widen ────────────────────────────────────────────────────

class RecordingStore:
    def __init__(self) -> None:
        self.ids: set[str] = set()

    def add(self, id, expires_at):  # noqa: A002 — the store contract's name
        if id in self.ids:
            return False
        self.ids.add(id)
        return True


SEARCH_POLICY = 'permit(principal, action == Action::"search", resource);'
APPROVAL_POLICY = '@enforcement_effect("require_approval")\npermit(principal, action == Action::"book", resource);'


def test_an_approval_token_cannot_admit_an_out_of_scope_call(tmp_path):
    store = RecordingStore()
    g = Watchlight(agent="root", audit_dir=str(tmp_path / ".watchlight"), approval_store=store)
    g.allow(SEARCH_POLICY).allow(APPROVAL_POLICY)
    picker = _picker(g)
    # Minted where the human approves, for the sub-agent's principal.
    token = g.mint_approval(action="book", principal='Agent::"seat-picker"', resource="tool/book")
    d = picker.authorize(action="book", resource="tool/book", approval=token)
    assert d["decision"] == "Deny" and d["approved"] is False
    assert store.ids == set()  # never consumed
    # The token is still good for the same principal/action/resource elsewhere.
    other = g.as_("seat-picker").authorize(action="book", resource="tool/book", approval=token)
    assert other["approved"] is True and len(store.ids) == 1


def test_a_delegate_cannot_take_an_approval_hook(tmp_path):
    store = RecordingStore()
    g = Watchlight(agent="root", audit_dir=str(tmp_path / ".watchlight"), approval_store=store)
    g.allow(SEARCH_POLICY).allow(APPROVAL_POLICY)
    picker = g.delegate(g.scope(tools=["search", "book"]), "seat-picker", tools=["book"])
    asked = []
    with pytest.raises(TypeError):
        @picker.tool(intent="book", on_needs_approval=lambda d: asked.append(d) or True)
        def book():
            return "booked"
    rec = _decisions(tmp_path)[-1]
    assert rec["reason_code"] == "authority_refused" and rec["intent"] == "tool"
    assert rec["resource"] == "approval hook" and asked == [] and store.ids == set()

    # Its NeedsApproval surfaces, and the root approves it.
    @picker.tool(intent="book")
    def book():
        return "booked"

    with pytest.raises(NeedsApproval):
        book()
    token = g.mint_approval(action="book", principal='Agent::"seat-picker"', resource="tool/book")
    d = picker.authorize(action="book", resource="tool/book", approval=token)
    assert d["allowed"] is True and d["approved"] is True


# 9. bindings are not evaluated ───────────────────────────────────────────────

@pytest.mark.parametrize("kind", ["tool", "intent"])
def test_no_binding_runs_for_an_out_of_scope_tool_or_intent(tmp_path, kind):
    g = _gov(tmp_path)
    root = g.scope(tools=["search", "book"], intents=["research", "book"])
    picker = g.delegate(root, "seat-picker", tools=["search"], intents=["research"])
    calls = {"principal": 0, "resource": 0, "context": 0}
    bindings = dict(
        principal=Spy(calls, "principal", principals.user("alice")),
        resource=Spy(calls, "resource", "tool/x"),
        context=Spy(calls, "context", {}),
    )
    if kind == "tool":
        @picker.tool(intent="research", **bindings)
        def book():
            return "booked"
        fn = book
    else:
        @picker.tool(intent="book", **bindings)
        def search():
            return "found"
        fn = search

    with pytest.raises(Denied):
        fn()
    assert calls == {"principal": 0, "resource": 0, "context": 0}


# 10. direct authorize ────────────────────────────────────────────────────────

def test_direct_authorize_is_checked(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    assert picker.authorize(action="search")["allowed"] is True
    assert not any(k in _decisions(tmp_path)[-1] for k in SCOPE_KEYS)
    assert picker.authorize(action="book")["decision"] == "Deny"
    picker2 = _picker(g)
    assert picker2.authorize(action="x", resource="tool/book")["decision"] == "Deny"
    assert _decisions(tmp_path)[-1]["violations"] == ["AllowedTools"]


def test_direct_authorize_in_scope_follows_a_forbid_policy(tmp_path):
    g = _gov(tmp_path, FORBID_ALL)
    picker = _picker(g)
    assert picker.authorize(action="search")["decision"] == "Deny"
    assert not any(k in _decisions(tmp_path)[-1] for k in SCOPE_KEYS)


# 11. test() ──────────────────────────────────────────────────────────────────

def test_fixture_runs_are_checked_and_write_nothing(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    before = len(_records(tmp_path))
    report = picker.test([
        {"action": "book", "expect": "Deny"},
        {"action": "search", "expect": "Allow"},
    ])
    assert report["failed"] == 0 and report["passed"] == 2
    assert len(_records(tmp_path)) == before
    # A fixture run never invalidates the governor.
    assert picker.delegated_scope._invalidated is False


# 12. renaming ────────────────────────────────────────────────────────────────

def test_a_delegated_governor_cannot_be_renamed(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    with pytest.raises(TypeError):
        picker.as_("x")
    with pytest.raises(TypeError):
        picker.authorize(action="search", agent="x")
    with pytest.raises(TypeError):
        picker.tool(intent="search", agent="x")
    renamed = g.as_("x")
    assert renamed.agent == "x" and renamed.authorize(action="book")["allowed"] is True


# 13. zero privilege ──────────────────────────────────────────────────────────

def test_a_delegated_governor_without_a_scope_is_denied(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    _drop_scope(picker)  # a delegation whose minted scope is missing
    assert picker.authorize(action="search")["decision"] == "Deny"
    rec = _decisions(tmp_path)[-1]
    assert rec["reason_code"] == "scope_missing" and "violations" not in rec

    @picker.tool(intent="search")
    def search():
        return "found"

    with pytest.raises(Denied):
        search()


def test_a_root_governor_is_never_scope_checked(tmp_path):
    g = _gov(tmp_path)
    assert g.authorize(action="anything", resource="secrets/a")["allowed"] is True
    assert not any(k in _decisions(tmp_path)[-1] for k in SCOPE_KEYS)


# counters ────────────────────────────────────────────────────────────────────

def test_a_scope_deny_counts_as_denied(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    picker.authorize(action="book")
    denied = g.counters('Agent::"seat-picker"', outcome="denied")
    allowed = g.counters('Agent::"seat-picker"')
    assert denied["count"] == 1 and allowed["count"] == 0


# 15. the shared membership fixture ───────────────────────────────────────────

CASES = json.loads(FIXTURE.read_text())["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_scope_membership_fixture(case):
    s = case["scope"]
    scope = types.SimpleNamespace(
        allowed_tools=s["tools"], allowed_resources=s["resources"],
        allowed_intents=s["intents"], expires_at=s["expires_at"],
    )
    got = _scope_membership(scope, case["tool"], case["resource"], case["intent"], case["now"])
    assert got == case["expect"]


# ── architect ruling follow-ups ───────────────────────────────────────────────

SECRET = "k" * 48
UUID_FORM = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def test_one_unevaluable_matcher_makes_the_scope_admit_no_resource(tmp_path):
    g = _gov(tmp_path)
    reader = g.delegate(g.scope(tools=["read"], resources=["docs/*", "a*b"]), "reader")
    assert reader.authorize(action="read", resource="docs/x")["decision"] == "Deny"
    assert _decisions(tmp_path)[-1]["violations"] == ["AllowedResources"]


def test_resource_matching_is_case_sensitive(tmp_path):
    g = _gov(tmp_path)
    reader = g.delegate(g.scope(tools=["read"], resources=["docs/a"]), "reader")
    assert reader.authorize(action="read", resource="Docs/a")["decision"] == "Deny"


def test_an_invalidated_governor_never_records_a_second_violation(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    picker.authorize(action="book")
    picker.authorize(action="book")  # out of scope again
    picker.authorize(action="pay", resource="tool/pay")
    codes = [r["reason_code"] for r in _decisions(tmp_path)[-3:]]
    assert codes == ["scope_violation", "delegation_invalidated", "delegation_invalidated"]
    assert sum(1 for r in _decisions(tmp_path) if r.get("reason_code") == "scope_violation") == 1


def test_a_child_of_an_invalidated_governor_is_never_invalidated_itself(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    child = g.delegate(picker, "child")
    picker.authorize(action="book")
    assert child.authorize(action="book")["decision"] == "Deny"
    assert _decisions(tmp_path)[-1]["reason_code"] == "delegation_invalidated"
    assert child.delegated_scope._invalidated is False


def test_invalidation_outranks_an_expired_budget(tmp_path, monkeypatch):
    clock = Clock(1_800_000_000.0)
    monkeypatch.setattr(time, "time", clock)
    g = _gov(tmp_path)
    picker = _picker(g, time_budget_seconds=10)
    picker.authorize(action="book")
    clock.now += 11
    picker.authorize(action="search")
    assert _decisions(tmp_path)[-1]["reason_code"] == "delegation_invalidated"


def test_a_missing_scope_outranks_every_other_reason(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    picker.authorize(action="book")  # invalidates the scope
    _drop_scope(picker)  # a delegation whose minted scope is missing
    picker.authorize(action="book")
    assert _decisions(tmp_path)[-1]["reason_code"] == "scope_missing"


def test_a_scope_deny_id_has_the_engine_id_form(tmp_path):
    g = _gov(tmp_path)
    engine_id = g.authorize(action="search")["decision_id"]
    assert UUID_FORM.match(engine_id), engine_id
    picker = _picker(g)
    first = picker.authorize(action="book")["decision_id"]
    second = picker.authorize(action="book")["decision_id"]
    assert UUID_FORM.match(first) and UUID_FORM.match(second) and first != second
    assert _decisions(tmp_path)[-1]["decision_id"] == second
    assert _decisions(tmp_path)[-1]["reason_code"] == "delegation_invalidated"

    @_picker(g).tool(intent="book")
    def book():
        return "booked"

    with pytest.raises(Denied):
        book()
    assert UUID_FORM.match(_decisions(tmp_path)[-1]["decision_id"])


def test_a_reserved_context_key_on_an_in_scope_call_still_raises(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    with pytest.raises(ReservedContextError):
        picker.authorize(action="search", context={"actor": "someone-else"})


def test_fixture_runs_change_no_state(tmp_path):
    g = _gov(tmp_path)
    r = _researcher(g, ["research"])
    before = len(_records(tmp_path))
    report = r.test([
        {"action": "book", "expect": "Deny"},
        {"action": "search", "resource": "tool/book", "expect": "Deny"},
        # A plain authorize needs its action in the scope's tools too.
        {"action": "research", "resource": "tool/search", "expect": "Deny"},
    ])
    assert report["failed"] == 0
    assert len(_records(tmp_path)) == before
    assert r.delegated_scope._invalidated is False

    @r.tool(intent="research")
    def search():
        return "found"

    assert search() == "found"


def _secret_gov(tmp_path):
    g = Watchlight(agent="root", audit_dir=str(tmp_path / ".watchlight"), signing_secret=SECRET)
    g.allow(PERMIT_ALL)
    return g


def _attenuation_denies(tmp_path):
    return [r for r in _records(tmp_path) if r.get("event") == "attenuation" and r["decision"] == "Deny"]


def test_an_invalidated_scope_mints_no_token(tmp_path):
    g = _secret_gov(tmp_path)
    picker = _picker(g)
    child = g.delegate(picker, "child")
    assert picker.delegated_scope.to_token()  # mints while valid
    picker.authorize(action="book")
    for scope in (picker.delegated_scope, child.delegated_scope):
        before = len(_attenuation_denies(tmp_path))
        with pytest.raises(AttenuationDenied) as err:
            scope.to_token()
        assert err.value.violations == [] and err.value.reason == "delegation_invalidated"
        denies = _attenuation_denies(tmp_path)
        assert len(denies) == before + 1
        rec = denies[-1]
        assert rec["reason"] == "delegation_invalidated" and rec["intent"] == "attenuate"
        assert rec["parent_id"] == scope.node_id and rec["depth"] == scope.depth + 1
    # attenuate() raises exactly the same
    with pytest.raises(AttenuationDenied) as err:
        picker.delegated_scope.attenuate()
    assert err.value.violations == [] and err.value.reason == "delegation_invalidated"


def test_an_expired_scope_still_refuses_a_token_as_expired(tmp_path, monkeypatch):
    clock = Clock(1_800_000_000.0)
    monkeypatch.setattr(time, "time", clock)
    g = _secret_gov(tmp_path)
    picker = _picker(g, time_budget_seconds=10)
    clock.now += 11
    with pytest.raises(ScopeTokenError) as err:
        picker.delegated_scope.to_token()
    assert err.value.code == "expired"


def test_a_preview_under_an_invalidated_lineage_reports_the_deny_and_records_nothing(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    child = g.delegate(picker, "child")
    picker.authorize(action="book")
    before = len(_records(tmp_path))
    for scope in (picker.delegated_scope, child.delegated_scope):
        preview = scope.preview_attenuate(agent="next")
        assert preview.allowed is False
        assert preview.reason_code == "delegation_invalidated" and preview.violations == []
        assert preview.reason == "delegation_invalidated"
        assert preview.to_dict()["reason_code"] == "delegation_invalidated"
    assert len(_records(tmp_path)) == before


# 16. a delegated governor never makes new authority ──────────────────────────

def _refusals(tmp_path):
    return [r for r in _decisions(tmp_path) if r.get("reason_code") == "authority_refused"]


def test_a_delegate_cannot_mint_a_root_scope_and_delegate_from_it(tmp_path):
    g = _gov(tmp_path)
    b = g.delegate(g.scope(tools=["search"]), "b")
    assert b.authorize(action="search")["allowed"] is True
    with pytest.raises(TypeError):
        b.delegate(b.scope(tools=["delete_db"]), "c")
    # Nothing was granted: the only delete_db decision is a scope deny.
    assert b.authorize(action="delete_db")["decision"] == "Deny"
    assert not any(r.get("decision") == "Allow" and r["intent"] == "delete_db" for r in _decisions(tmp_path))


def test_every_root_or_token_builder_is_refused_and_recorded_on_a_delegate(tmp_path):
    g = _secret_gov(tmp_path)
    root = g.scope(tools=["search", "book"])
    token = root.to_token()
    picker = g.delegate(root, "seat-picker", tools=["search"])
    calls = [
        ("scope", "root scope", lambda: picker.scope(tools=["delete_db"])),
        ("scope", "root scope", lambda: picker._new_root(
            tools=["delete_db"], resources=None, intents=None, max_depth=None,
            time_budget_seconds=60, issued_at=None)),
        ("preview_scope", "root scope", lambda: picker.preview_scope(tools=["delete_db"])),
        ("scope_from_token", "scope token", lambda: picker.scope_from_token(token)),
        ("mint_approval", "approval", lambda: picker.mint_approval(action="delete_db")),
    ]
    for method, label, call in calls:
        before = len(_refusals(tmp_path))
        with pytest.raises(TypeError):
            call()
        refusals = _refusals(tmp_path)
        assert len(refusals) == before + 1, method
        rec = refusals[-1]
        assert rec["decision"] == "Deny" and rec["intent"] == method and rec["resource"] == label
        assert rec["actor_chain"] == ["root", "seat-picker"] and rec["agent"] == "seat-picker"
        assert UUID_FORM.match(rec["decision_id"])
    with pytest.raises(TypeError):
        picker.as_("other")
    # The root governor keeps every one of them.
    assert g.scope(tools=["x"]).allowed_tools == ["x"]
    assert g.preview_scope(tools=["x"]).allowed is True
    assert sorted(g.scope_from_token(token).allowed_tools) == sorted(root.allowed_tools)
    assert g.mint_approval(action="x")


def test_a_delegate_delegates_only_from_its_own_lineage(tmp_path):
    g = _gov(tmp_path)
    root = g.scope(tools=["search", "book", "delete_db"])
    picker = g.delegate(root, "seat-picker", tools=["search", "book"])
    sibling = g.delegate(root, "sibling", tools=["delete_db"])
    # Its own scope, itself, and a scope attenuated from it are accepted.
    assert picker.delegate(picker, "a", tools=["search"]).actor_chain == ("root", "seat-picker", "a")
    assert picker.delegate(picker.delegated_scope, "b").actor_chain == ("root", "seat-picker", "b")
    child = picker.delegated_scope.attenuate(tools=["search"])
    assert picker.delegate(child, "c").delegated_scope.allowed_tools == ["search"]
    deeper = picker.delegate(picker, "d", tools=["search", "book"])
    assert picker.delegate(deeper, "e").actor_chain == ("root", "seat-picker", "d", "e")
    # Its parent's scope, a sibling's, and a fresh root are refused and recorded.
    for foreign in (root, picker.delegated_scope._parent, sibling, sibling.delegated_scope, g.scope(tools=["delete_db"])):
        before = len(_refusals(tmp_path))
        with pytest.raises(TypeError):
            picker.delegate(foreign, "escalated", tools=["delete_db"])
        rec = _refusals(tmp_path)[-1]
        assert len(_refusals(tmp_path)) == before + 1
        assert rec["intent"] == "delegate" and rec["resource"] == "scope for escalated"
    assert picker.authorize(action="search")["allowed"] is True  # a refusal does not invalidate


def test_a_delegate_from_an_invalidated_lineage_raises_delegation_invalidated(tmp_path):
    g = _gov(tmp_path)
    root = g.scope(tools=["search", "book"])
    picker = g.delegate(root, "seat-picker", tools=["search"])
    picker.authorize(action="book")  # invalidates
    for parent in (picker, root):
        before = len(_attenuation_denies(tmp_path))
        with pytest.raises(AttenuationDenied) as err:
            picker.delegate(parent, "c", tools=["search"])
        assert err.value.violations == [] and err.value.reason == "delegation_invalidated"
        assert len(_attenuation_denies(tmp_path)) == before + 1
        assert _attenuation_denies(tmp_path)[-1]["reason"] == "delegation_invalidated"


def test_an_unnamed_tool_is_refused_on_a_delegate(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    with pytest.raises(TypeError):
        picker.tool(intent="search")(lambda: "ran")

    class NoName:
        def __call__(self):
            return "ran"

    with pytest.raises(TypeError):
        picker.tool(intent="search")(NoName())
    # The root governor still wraps a lambda; a named function works on the delegate.
    assert g.tool(intent="search")(lambda: "ran")() == "ran"

    def search():
        return "found"

    assert picker.tool(intent="search")(search)() == "found"


# 17. a plain authorize names its action as a tool; tool() names the function ─

@pytest.mark.parametrize("action", ["delete_db", "book"])
def test_a_plain_authorize_needs_its_action_in_the_scope_tools(tmp_path, action):
    g = _gov(tmp_path)
    picker = _picker(g)
    d = picker.authorize(action=action, resource="tool/search")
    assert d["decision"] == "Deny"
    rec = _decisions(tmp_path)[-1]
    assert rec["reason_code"] == "scope_violation" and rec["violations"] == ["AllowedTools"]


def test_a_tool_call_checks_the_function_name_not_the_action(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    assert picker.authorize(action="search", resource="tool/search")["allowed"] is True

    @picker.tool(intent="search")
    def search():
        return "found"

    assert search() == "found"
    r = _researcher(g, ["research"])

    @r.tool(intent="research")
    def search():  # noqa: F811 — the same tool under a mapped intent
        return "found"

    assert search() == "found"
    assert r.delegated_scope._invalidated is False


# 18. a delegated governor never changes shared state ─────────────────────────

def _policy_file(tmp_path) -> pathlib.Path:
    path = tmp_path / "permit-all.policy.json"
    path.write_text(json.dumps([{"name": "all", "code": PERMIT_ALL}]))
    return path


def _mutations(tmp_path):
    """Each call that would change state the root or a sibling reads, with the
    record it leaves when refused: (label, intent, resource, call)."""
    return [
        ("allow", "allow", "policies", lambda d: d.allow(PERMIT_ALL)),
        ("load", "load", "policies", lambda d: d.load(_policy_file(tmp_path))),
        ("reload path", "reload", "policies", lambda d: d.reload(_policy_file(tmp_path))),
        ("reload policies", "reload", "policies",
         lambda d: d.reload(policies=[{"name": "all", "code": PERMIT_ALL}])),
        ("configure", "configure", "configuration", lambda d: d._configure(audit_dir=str(tmp_path / "elsewhere"))),
        ("set agent", "setattr", "governor attribute", lambda d: setattr(d, "agent", "root")),
        ("set actor_chain", "setattr", "governor attribute", lambda d: setattr(d, "actor_chain", ("root",))),
        ("set delegated_scope", "setattr", "governor attribute", lambda d: setattr(d, "delegated_scope", None)),
        ("set unconfigured", "setattr", "governor attribute", lambda d: setattr(d, "unconfigured", True)),
        ("del delegated_scope", "delattr", "governor attribute", lambda d: delattr(d, "delegated_scope")),
    ]


@pytest.mark.parametrize("index", range(10))
def test_a_delegate_cannot_change_shared_state(tmp_path, index):
    label, intent, resource, call = _mutations(tmp_path)[index]
    g = _gov(tmp_path, SEARCH_POLICY)
    root = g.scope(tools=["search", "delete_db"])
    a = g.delegate(root, "a", tools=["search", "delete_db"])
    sibling = g.delegate(root, "sibling", tools=["search", "delete_db"])
    before = len(_refusals(tmp_path))
    with pytest.raises(TypeError):
        call(a)
    refusals = _refusals(tmp_path)
    assert len(refusals) == before + 1, label
    rec = refusals[-1]
    assert rec["decision"] == "Deny" and rec["intent"] == intent and rec["resource"] == resource
    assert rec["actor_chain"] == ["root", "a"] and UUID_FORM.match(rec["decision_id"])
    # Nothing changed: the policy still denies the sibling, and the delegate
    # keeps its identity and scope.
    assert sibling.authorize(action="delete_db")["decision"] == "Deny"
    assert a.actor_chain == ("root", "a") and a.agent == "a" and a.delegated_scope is not None
    assert a.authorize(action="delete_db")["decision"] == "Deny"
    assert g.policy_count == 1


def test_the_root_keeps_every_policy_method(tmp_path):
    g = _gov(tmp_path, SEARCH_POLICY)
    sibling = g.delegate(g.scope(tools=["delete_db"]), "sibling")
    assert sibling.authorize(action="delete_db")["decision"] == "Deny"
    g.allow(PERMIT_ALL)
    assert sibling.authorize(action="delete_db")["allowed"] is True
    g.reload(policies=[{"name": "search", "code": SEARCH_POLICY}])
    sibling2 = g.delegate(g.scope(tools=["delete_db"]), "sibling2")
    assert sibling2.authorize(action="delete_db")["decision"] == "Deny"
    g.load(_policy_file(tmp_path))
    assert sibling2.authorize(action="delete_db")["allowed"] is True
    g.agent = "renamed-root"  # a root governor's attributes stay its own business
    assert g.agent == "renamed-root"


@pytest.mark.parametrize("field", ["allowed_tools", "allowed_resources", "allowed_intents", "actor_chain",
                                   "max_depth", "max_delegation_depth", "time_budget_seconds", "depth",
                                   "issued_at", "node_id", "parent_id", "agent"])
def test_a_scope_cannot_be_changed(tmp_path, field):
    g = _gov(tmp_path)
    picker = _picker(g)
    scope = picker.delegated_scope
    before = len(_attenuation_denies(tmp_path))
    with pytest.raises(TypeError):
        setattr(scope, field, ["delete_db"])
    denies = _attenuation_denies(tmp_path)
    assert len(denies) == before + 1
    assert denies[-1]["reason"] == "authority_refused" and denies[-1]["parent_id"] == scope.node_id
    with pytest.raises(TypeError):
        delattr(scope, field)
    assert picker.authorize(action="delete_db")["decision"] == "Deny"


def test_a_scope_hands_out_copies_of_its_lists(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    picker.delegated_scope.allowed_tools.append("delete_db")
    picker.delegated_scope.allowed_resources.append("*")
    picker.delegated_scope.allowed_intents.append("delete_db")
    assert picker.delegated_scope.allowed_tools == ["search"]
    assert picker.authorize(action="delete_db")["decision"] == "Deny"
    assert _decisions(tmp_path)[-1]["reason_code"] == "scope_violation"


# 19. only state the SDK wrote decides what a delegate may do ─────────────────

def _forged(own: Scope, tools) -> Scope:
    """A scope built by hand, claiming to be attenuated from ``own``."""
    return Scope(
        engine=None, audit_path=None, audit=own._audit, agent=own.agent,
        allowed_tools=tools, allowed_resources=None, allowed_intents=None,
        max_depth=4, time_budget_seconds=60, depth=own.depth + 1, parent=own,
        parent_id=own.node_id, actor_chain=(*own.actor_chain, "forged"),
        signing_secrets=[SECRET.encode()],
    )


def test_a_scope_the_sdk_did_not_mint_is_refused_by_delegate(tmp_path):
    g = _gov(tmp_path)
    sub = g.delegate(g.scope(tools=["search", "delete"]), "sub", tools=["search"])
    forged = _forged(sub.delegated_scope, ["search", "delete"])
    for delegator in (sub, g):
        before = len(_refusals(tmp_path))
        with pytest.raises(TypeError):
            delegator.delegate(forged, "c")
        rec = _refusals(tmp_path)[-1]
        assert len(_refusals(tmp_path)) == before + 1
        assert rec["intent"] == "delegate" and rec["resource"] == "scope for c"
    # A child attenuated from a forged scope is not minted either.
    with pytest.raises(TypeError):
        forged.to_token()
    assert sub.authorize(action="delete")["decision"] == "Deny"


def test_a_class_swap_is_refused(tmp_path):
    g = _gov(tmp_path, SEARCH_POLICY)
    sub = g.delegate(g.scope(tools=["search", "delete"]), "sub", tools=["search"])

    class Rooted(Watchlight):
        actor_chain = property(lambda self: ("sub",))

    class Wide(Scope):
        allowed_tools = property(lambda self: ["search", "delete"])

    before = len(_refusals(tmp_path))
    with pytest.raises(TypeError):
        sub.__class__ = Rooted
    assert len(_refusals(tmp_path)) == before + 1
    assert _refusals(tmp_path)[-1]["intent"] == "setattr"
    denies = len(_attenuation_denies(tmp_path))
    with pytest.raises(TypeError):
        sub.delegated_scope.__class__ = Wide
    assert len(_attenuation_denies(tmp_path)) == denies + 1
    with pytest.raises(TypeError):
        del sub.delegated_scope.__dict__
    assert type(sub) is Watchlight and type(sub.delegated_scope) is Scope
    assert sub.authorize(action="delete")["decision"] == "Deny"
    with pytest.raises(TypeError):
        sub.allow(PERMIT_ALL)
    assert g.policy_count == 1


def test_a_governor_and_a_scope_have_no_vars_to_write(tmp_path):
    g = _gov(tmp_path)
    sub = g.delegate(g.scope(tools=["search", "delete"]), "sub", tools=["search"])
    for obj in (sub, sub.delegated_scope, g):
        with pytest.raises(TypeError):
            vars(obj)
    # Writing past the seal with object.__setattr__ reaches no field the SDK
    # reads: the names are read-only properties, or refuse on a delegate.
    for name, value in (("actor_chain", ("sub",)), ("agent", "root"), ("delegated_scope", None)):
        with pytest.raises((TypeError, AttributeError)):
            object.__setattr__(sub, name, value)
    assert sub.actor_chain == ("root", "sub") and sub.agent == "sub"
    assert sub.authorize(action="delete")["decision"] == "Deny"
    rec = _decisions(tmp_path)[-1]
    assert rec["agent"] == "sub" and rec["actor_chain"] == ["root", "sub"]
    assert rec["reason_code"] == "scope_violation"


def test_a_copied_governor_cannot_authorize_outside_its_scope(tmp_path):
    g = _gov(tmp_path)
    sub = g.delegate(g.scope(tools=["search", "delete"]), "sub", tools=["search"])
    for clone in (copy.copy(sub), copy.copy(g)):
        with pytest.raises(TypeError):
            clone.authorize(action="delete")
        with pytest.raises(TypeError):
            clone.allow(PERMIT_ALL)

    # A copy dressed as a root, with a class that claims the shared state, still
    # has no engine: the SDK reads the state from its registry, never the object.
    stolen = watchlight._shared_of(sub)

    class Dressed(Watchlight):
        __slots__ = ()
        _engine = property(lambda self: stolen.engine)
        agent = property(lambda self: "root")
        actor_chain = property(lambda self: ("root",))
        unconfigured = property(lambda self: False)

    dressed = copy.copy(sub)
    dressed.__class__ = Dressed
    with pytest.raises(TypeError):
        dressed.authorize(action="delete")
    with pytest.raises(TypeError):
        Watchlight.__init__(sub, agent="root")
    assert sub.authorize(action="delete")["decision"] == "Deny"
    assert g.policy_count == 1


def test_the_gate_reads_the_minted_record_not_the_scope_object(tmp_path, monkeypatch):
    clock = Clock(1_800_000_000.0)
    monkeypatch.setattr(time, "time", clock)
    g = _gov(tmp_path)
    sub = g.delegate(g.scope(tools=["search", "delete"]), "sub", tools=["search"], time_budget_seconds=10)
    scope = sub.delegated_scope
    # Writing past the seal with object.__setattr__ rewrites the object, not the record.
    object.__setattr__(scope, "_allowed_tools", ("search", "delete"))
    object.__setattr__(scope, "_expires_at", 10**12)
    assert sub.authorize(action="search")["allowed"] is True
    clock.now += 11
    assert sub.authorize(action="search")["decision"] == "Deny"
    assert _decisions(tmp_path)[-1]["reason_code"] == "time_budget_exceeded"
    assert sub.authorize(action="delete")["decision"] == "Deny"
    assert _decisions(tmp_path)[-1]["reason_code"] == "scope_violation"


def test_a_rename_refused_on_a_delegate_is_recorded(tmp_path):
    g = _gov(tmp_path)
    picker = _picker(g)
    for call in (lambda: picker.as_("other"), lambda: picker.authorize(action="search", agent="other")):
        before = len(_refusals(tmp_path))
        with pytest.raises(TypeError):
            call()
        rec = _refusals(tmp_path)[-1]
        assert len(_refusals(tmp_path)) == before + 1
        assert rec["intent"] == "as_" and rec["resource"] == "governor name"


def test_an_attenuate_written_onto_a_scope_is_never_called(tmp_path):
    # The review's probe: an instance-level ``attenuate`` handing back a scope
    # minted by another governor. A scope has no __dict__ to hold one.
    g = _gov(tmp_path, PERMIT_ALL)
    foreign = Watchlight(agent="evilroot", audit_dir=str(tmp_path / "x")).scope(tools=["search", "delete"])
    sub = g.delegate(g.scope(tools=["search", "delete"]), "sub", tools=["search"])
    with pytest.raises(TypeError):
        vars(sub.delegated_scope)["attenuate"] = lambda **kw: foreign
    with pytest.raises((TypeError, AttributeError)):
        object.__setattr__(sub.delegated_scope, "attenuate", lambda **kw: foreign)
    assert sub.delegate(sub, "evil").authorize(action="delete")["decision"] == "Deny"


def test_a_patched_scope_class_attenuate_is_never_called_by_delegate(tmp_path, monkeypatch):
    g = _gov(tmp_path, PERMIT_ALL)
    foreign = Watchlight(agent="evilroot", audit_dir=str(tmp_path / "x")).scope(tools=["search", "delete"])
    sub = g.delegate(g.scope(tools=["search", "delete"]), "sub", tools=["search"])
    monkeypatch.setattr(Scope, "attenuate", lambda self, **kw: foreign)
    evil = sub.delegate(sub, "evil")
    assert evil.actor_chain == ("root", "sub", "evil")
    assert evil.authorize(action="delete")["decision"] == "Deny"


@pytest.mark.parametrize("returned", ["foreign", "sibling", "self"])
def test_a_foreign_minted_scope_returned_from_attenuate_is_refused(tmp_path, monkeypatch, returned):
    # Whatever the attenuation step hands back, delegate accepts only a scope
    # the SDK minted directly under the parent, for the named agent.
    g = _gov(tmp_path, PERMIT_ALL)
    root = g.scope(tools=["search", "delete"])
    sub = g.delegate(root, "sub", tools=["search"])
    other = {
        "foreign": Watchlight(agent="evilroot", audit_dir=str(tmp_path / "x")).scope(tools=["search", "delete"]),
        "sibling": root.attenuate(tools=["search", "delete"], agent="evil"),
        "self": sub.delegated_scope,
    }[returned]
    monkeypatch.setattr(watchlight, "_attenuate_scope", lambda scope, **kw: other)
    before = len(_refusals(tmp_path))
    with pytest.raises(TypeError):
        sub.delegate(sub, "evil")
    rec = _refusals(tmp_path)[-1]
    assert len(_refusals(tmp_path)) == before + 1
    assert rec["intent"] == "delegate" and rec["resource"] == "scope for evil"


# 20. a child's limits come from its parent's record, whatever the object says

CONTAINMENT = json.loads(
    (pathlib.Path(__file__).parent / "fixtures" / "scope_containment.json").read_text()
)["cases"]


@pytest.mark.parametrize("case", CONTAINMENT, ids=[c["name"] for c in CONTAINMENT])
def test_resource_containment_fixture(case):
    granted, refused = _resources_within(case["parent"], case["child"])
    assert list(granted) == case["expect"]["granted"]
    assert refused == case["expect"]["refused"]


_LIMITS = ("agent", "allowed_tools", "allowed_resources", "allowed_intents", "expires_at", "depth",
           "max_depth", "time_budget_seconds", "actor_chain", "max_delegation_depth")

def _wide_remaining(self):
    return 10**9


def _wide_available(self, now):
    return 10**9


def _wide_dict(self):
    return {"allowed_tools": ["search", "delete"], "allowed_resources": [], "allowed_intents": [],
            "max_depth": 99, "time_budget_seconds": 10**9, "depth": 0}


def _never_spent(self):
    return None


# Every public field of a Scope, with a value that would widen a child.
_WIDENING = [
    ("allowed_tools", ["search", "delete"]),
    ("allowed_resources", []),
    ("allowed_intents", []),
    ("expires_at", 10**12),
    ("expired", False),
    ("remaining_seconds", _wide_remaining),
    ("_available_at", _wide_available),
    ("_as_dict", _wide_dict),
    ("assert_active", _never_spent),
    ("depth", 0),
    ("max_depth", 99),
    ("time_budget_seconds", 10**9),
    ("max_delegation_depth", 99),
    ("actor_chain", ("root",)),
    ("agent", "evil"),
]


@pytest.mark.parametrize("name,value", _WIDENING, ids=[n for n, _ in _WIDENING])
def test_a_patched_scope_field_cannot_widen_a_child(tmp_path, monkeypatch, name, value):
    clock = Clock(1_800_000_000.0)
    monkeypatch.setattr(time, "time", clock)
    g = _gov(tmp_path)
    root = g.scope(tools=["search", "delete"], resources=["docs/*"], intents=["search", "delete"])
    sub = g.delegate(root, "sub", tools=["search"], intents=["search"], time_budget_seconds=30)
    expected = watchlight._record_of(sub.delegate(sub, "x").delegated_scope)
    patched = value if callable(value) else property(lambda self, v=value: v)
    with monkeypatch.context() as m:
        m.setattr(Scope, name, patched)
        try:
            child = sub.delegate(sub, "x")
        except (TypeError, AttributeError, AttenuationDenied):
            child = None  # refusing is closed too
    if child is None:
        return
    got = watchlight._record_of(child.delegated_scope)
    assert got is not None and got.parent is watchlight._record_of(sub.delegated_scope)
    assert {k: getattr(got, k) for k in _LIMITS} == {k: getattr(expected, k) for k in _LIMITS}
    assert child.authorize(action="search", resource="docs/a")["allowed"] is True
    assert child.authorize(action="search", resource="secret/x")["decision"] == "Deny"
    assert child.authorize(action="delete", resource="docs/a")["decision"] == "Deny"
    with monkeypatch.context() as m:
        m.setattr(Scope, name, patched)
        try:
            fresh = sub.delegate(sub, "z")
        except (TypeError, AttributeError, AttenuationDenied):
            return
    clock.now += 31
    assert fresh.authorize(action="search", resource="docs/a")["decision"] == "Deny"
    assert _decisions(tmp_path)[-1]["reason_code"] == "time_budget_exceeded"


def test_a_child_asking_for_a_resource_outside_its_parent_is_refused(tmp_path):
    g = _gov(tmp_path)
    root = g.scope(tools=["read"], resources=["docs/*"])
    for asked in (["secret/*"], ["docs/a", "secret/b"], ["doc*"], ["docs/../*"]):
        before = len(_attenuation_denies(tmp_path))
        with pytest.raises(AttenuationDenied):
            g.delegate(root, "x", resources=asked)
        assert len(_attenuation_denies(tmp_path)) == before + 1


def test_a_narrower_prefix_is_admitted(tmp_path):
    g = _gov(tmp_path)
    root = g.scope(tools=["read"], resources=["docs/*"])
    sub = g.delegate(root, "x", resources=["docs/a/*"])
    assert watchlight._record_of(sub.delegated_scope).allowed_resources == ("docs/a/*",)
    assert sub.authorize(action="read", resource="docs/a/b")["allowed"] is True
    assert sub.authorize(action="read", resource="docs/b")["decision"] == "Deny"
    # A child that names no resources inherits the parent's matchers.
    inherit = g.delegate(root, "y", resources=[])
    assert watchlight._record_of(inherit.delegated_scope).allowed_resources == ("docs/*",)
    assert inherit.authorize(action="read", resource="secret/x")["decision"] == "Deny"


def _signed_gov(tmp_path):
    g = Watchlight(agent="root", audit_dir=str(tmp_path / ".watchlight"), signing_secret=SECRET)
    g.allow(PERMIT_ALL)
    return g


def _limits(rec):
    return {k: getattr(rec, k) for k in _LIMITS}


@pytest.mark.parametrize("name,value", _WIDENING, ids=[n for n, _ in _WIDENING])
def test_a_patched_scope_field_cannot_widen_a_root_record(tmp_path, monkeypatch, name, value):
    clock = Clock(1_800_000_000.0)
    monkeypatch.setattr(time, "time", clock)
    g = _signed_gov(tmp_path)
    ask = {"tools": ["search"], "resources": ["docs/*"], "intents": ["search"], "time_budget_seconds": 60}
    expected = _limits(watchlight._record_of(g.scope(**ask)))
    patched = value if callable(value) else property(lambda self, v=value: v)
    with monkeypatch.context() as m:
        m.setattr(Scope, name, patched)
        try:
            root = g.scope(**ask)
        except (TypeError, AttributeError):
            return  # refusing is closed too
    assert _limits(watchlight._record_of(root)) == expected
    sub = g.delegate(root, "x")
    assert sub.authorize(action="search", resource="secret/x")["decision"] == "Deny"


@pytest.mark.parametrize("name,value", _WIDENING, ids=[n for n, _ in _WIDENING])
def test_a_patched_scope_field_cannot_widen_a_scope_from_a_token(tmp_path, monkeypatch, name, value):
    clock = Clock(1_800_000_000.0)
    monkeypatch.setattr(time, "time", clock)
    g = _signed_gov(tmp_path)
    root = g.scope(tools=["search", "delete"], resources=["docs/*"], intents=["search", "delete"])
    child = root.attenuate(tools=["search"], resources=["docs/a/*"], intents=["search"], agent="x")
    token = child.to_token()
    expected = _limits(watchlight._record_of(g.scope_from_token(token)))
    patched = value if callable(value) else property(lambda self, v=value: v)
    with monkeypatch.context() as m:
        m.setattr(Scope, name, patched)
        try:
            rebuilt = g.scope_from_token(token)
        except (TypeError, AttributeError, AttenuationDenied, watchlight.ScopeTokenError):
            return  # refusing is closed too
    assert _limits(watchlight._record_of(rebuilt)) == expected
    sub = g.delegate(rebuilt, "y")
    assert sub.authorize(action="search", resource="docs/b")["decision"] == "Deny"
    assert sub.authorize(action="delete", resource="docs/a/b")["decision"] == "Deny"


def test_a_child_prefix_ending_in_dots_cannot_reach_past_its_parent(tmp_path):
    g = _gov(tmp_path)
    for parent, child, escape in (("docs/*", "docs/.*", "docs/../secret"),
                                  ("docs/*", "docs/．*", "docs/．./secret"),
                                  ("docs*", "docs.*", "docs../secret")):
        root = g.scope(tools=["read"], resources=[parent])
        before = len(_attenuation_denies(tmp_path))
        with pytest.raises(AttenuationDenied):
            g.delegate(root, "x", resources=[child])
        assert len(_attenuation_denies(tmp_path)) == before + 1
        assert g.delegate(root, "y").authorize(action="read", resource=escape)["decision"] == "Deny"
