"""``AuthorizeResult.refusal`` says why a Deny happened, from a closed set:
``policy``, ``unreachable`` or ``invalid_request``; None on Allow, on
needs_approval and when core cannot state the cause. It comes from the code
path or a typed code, never from reason text or a field a body carries.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, List
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

from watchlight_core import BaseRunHandle
from watchlight_core import results as results_mod
from watchlight_core import sidecar_backend as sb
from watchlight_core.apdp_client import ApdpClient
from watchlight_core.results import AuthorizeResult
from watchlight_core.telemetry import GovernanceTelemetry
from watchlight_core_testing import MockApdpClient

from .test_sidecar_backend import base, stack  # noqa: F401 — fixtures

_CANARY = "wl-canary-refusal unreachable policy invalid_request"
_KINDS = {"policy", "unreachable", "invalid_request", "approval_unavailable", None}
ALLOW_ALL = [{"name": "allow-all", "code": "permit(principal, action, resource);"}]


@pytest.fixture
def plugin() -> Any:
    class Plugin(GovernanceTelemetry):
        def __init__(self) -> None:
            super().__init__()
            self.apdp = MockApdpClient()
            self.apdp.known_agents["agent-x"] = "uuid-x"
            self.tenant_id = "tenant-acme"
            self.log_decisions = False

    return Plugin()


@pytest_asyncio.fixture
async def handle(plugin: Any) -> BaseRunHandle:
    h = BaseRunHandle(plugin=plugin, agent_uuid="uuid-x", session_id="ses_x")
    h._aentered = True
    return h


def _apdp_client(handler: Any, sent: List[Any]) -> ApdpClient:
    def counting(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return handler(request)

    apdp = ApdpClient("http://localhost")
    apdp._probed = True
    apdp._client = httpx.AsyncClient(
        base_url="http://localhost", transport=httpx.MockTransport(counting)
    )
    return apdp


async def _client_authorize(apdp: ApdpClient, run: Any = None) -> Any:
    return await apdp.authorize(
        principal='Agent::"a"',
        action='Action::"read"',
        resource='Resource::"r"',
        context={},
        execution_id="exec_x",
        session_id="ses_x",
        run=run,
    )


def _raise(exc: Exception) -> Any:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


async def _refusal_through_client(handler: Any) -> Any:
    raw = await _client_authorize(_apdp_client(handler, []))
    return AuthorizeResult.from_apdp(raw)


@pytest.mark.asyncio
async def test_authorize_result_refusal_kinds(plugin: Any, handle: BaseRunHandle, base: Any) -> None:  # noqa: F811
    seen: List[Any] = []

    def check(result: AuthorizeResult, expected: Any) -> None:
        assert result.refusal == expected, (result.decision, result.reason)
        seen.append(result.refusal)

    # ── invalid_request: refused before any evaluation ──
    sent: List[Any] = []
    apdp = _apdp_client(lambda r: httpx.Response(200, json={"decision": "Allow"}), sent)
    raw = await _client_authorize(apdp, run="exec_ended_or_unknown")
    check(AuthorizeResult.from_apdp(raw), "invalid_request")
    assert sent == []  # nothing was sent

    pytest.importorskip("watchlight_engine")
    from watchlight_core.in_process_client import InProcessClient
    from watchlight_core.scope import (
        ChildIntent,
        RequestedScope,
        SpawnSubagentRequest,
        spawn_subagent_request_to_dict,
    )

    client = InProcessClient(ALLOW_ALL)

    async def decide(run: Any, resource: str = "web", context: Any = None) -> AuthorizeResult:
        raw = await client.authorize(
            principal='Agent::"a"', action="execute", resource=resource,
            context=context or {}, run=run,
        )
        return AuthorizeResult.from_apdp(raw)

    check(await decide("exec_never_opened"), "invalid_request")
    preflight = await client.preflight_step("exec_never_opened", "execute", "web")
    assert results_mod.refusal_of(preflight["preflight"]) == "invalid_request"

    # Every Deny a backend builds itself, before any request, by site:
    # (name, raw answer, expected refusal). None may be a plain dict.
    backend_refusals: List[Any] = [
        ("apdp_unknown_run", raw, "invalid_request"),
        ("apdp_transport", await _client_authorize(
            _apdp_client(_raise(httpx.ConnectError("down")), [])), "unreachable"),
        ("in_process_unknown_run", await client.authorize(
            principal='Agent::"a"', action="execute", resource="web", context={},
            run="exec_never_opened"), "invalid_request"),
        ("in_process_preflight_unknown_run", preflight["preflight"], "invalid_request"),
    ]

    def authorize_frames(connector: Any) -> int:
        return sum(1 for f in connector.received if f.get("method") == "authorize")

    async with stack(base) as (connector, backend):
        info = await backend.create_session("agent-1")
        # sidecar_invalid_execution_id: refused before any request.
        raw = await backend.authorize(
            "p", "read", "doc", execution_id="not-an-exec-id", run=info.run
        )
        check(AuthorizeResult.from_apdp(raw), "invalid_request")
        assert authorize_frames(connector) == 0
        backend_refusals.append(("sidecar_invalid_execution_id", raw, "invalid_request"))
        # sidecar_invalid_authorization_request: the wire layer refuses it.
        real_call = backend._call

        async def refusing_call(method: str, params: Any, timeout: Any = None) -> Any:
            if method == "authorize":
                raise sb.wire.InvalidRequest("a parameter the protocol rejects")
            return await real_call(method, params, timeout)

        backend._call = refusing_call
        try:
            raw = await backend.authorize("p", "read", "doc", run=info.run)
        finally:
            del backend._call
        check(AuthorizeResult.from_apdp(raw), "invalid_request")
        assert authorize_frames(connector) == 0
        backend_refusals.append(("sidecar_invalid_authorization_request", raw, "invalid_request"))
        # sidecar_valid_id_reaches_connector (positive control): a connector Deny.
        raw = await backend.authorize(
            "deny", "read", "doc",
            execution_id="exec_0f0e0d0c-0b0a-4908-8706-050403020100", run=info.run,
        )
        check(AuthorizeResult.from_apdp(raw), "policy")
        assert authorize_frames(connector) == 1
        # An unavailable connector: no usable answer.
        raw = await backend.authorize("busy", "read", "doc", run=info.run)
        backend_refusals.append(("sidecar_unavailable", raw, "unreachable"))
        # An ended run.
        await backend.complete_session(info.run)
        raw = await backend.authorize("p", "read", "doc", run=info.run)
        check(AuthorizeResult.from_apdp(raw), "invalid_request")
        backend_refusals.append(("sidecar_ended_run", raw, "invalid_request"))

    async def bad_intent(**_kw: Any) -> Any:
        raise AssertionError("a malformed intent never reaches the backend")

    plugin.apdp.authorize = bad_intent
    result = await handle.authorize_action_detailed("execute", "Tool::x", intent=_CANARY)
    assert result.is_deny()
    check(result, "invalid_request")

    # ── policy: in-process governance checks ──
    root = await client.create_session(str(uuid4()))

    def request(time_budget: int = 600) -> Any:
        return spawn_subagent_request_to_dict(
            SpawnSubagentRequest(
                child_intent=ChildIntent(category="research", objective="Delegated sub-task"),
                parent_agent_id=uuid4(),
                child_agent_id=uuid4(),
                parent_run_handle_id=root.root_run_handle_id or uuid4(),
                requested_scope=RequestedScope(
                    allowed_tools=["web"], allowed_resources=[], allowed_intents=[],
                    max_depth=1, time_budget_seconds=time_budget,
                ),
            )
        )

    spawned = await client.spawn_subagent(root.run, request())
    child, child_handle = spawned["child_run"], str(spawned["child_run_handle_id"])
    # Another run's handle named in the context.
    check(await decide(root.run, "send_email", {"run_handle_id": child_handle}), "policy")
    # A scope violation.
    check(await decide(child, "send_email"), "policy")
    # An expired budget.
    import watchlight_core.in_process_client as ipc

    later_spawn = await client.spawn_subagent(root.run, request(time_budget=1))
    later = datetime.now(timezone.utc) + timedelta(seconds=5)

    class _Later(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return later if tz is not None else later.replace(tzinfo=None)

    real = ipc.datetime
    ipc.datetime = _Later
    try:
        expired = await decide(later_spawn["child_run"])
    finally:
        ipc.datetime = real
    assert expired.reason == "time_budget_exceeded"
    check(expired, "policy")

    # no_plain_dict_backend_refusal: every backend-built refusal is marked by
    # its type, and its refusal matches the table.
    for name, raw_answer, expected in backend_refusals:
        assert type(raw_answer) in (
            results_mod._InvalidRequestDeny, results_mod._UnreachableDeny
        ), name
        assert results_mod.refusal_of(raw_answer) == expected, name
        if "preflight" not in name:
            check(AuthorizeResult.from_apdp(raw_answer), expected)
    # InProcessClient's named governance refusals are the only plain-dict
    # Denies a backend builds itself, and they are policy.
    for name, raw_answer in (
        ("another_run_handle", await client.authorize(
            principal='Agent::"a"', action="execute", resource="send_email",
            context={"run_handle_id": child_handle}, run=root.run)),
        ("scope_violation", await client.authorize(
            principal='Agent::"a"', action="execute", resource="send_email",
            context={}, run=child)),
    ):
        assert raw_answer["decision"] == "Deny", name
        assert type(raw_answer) is dict and results_mod.refusal_of(raw_answer) == "policy", name

    # ── policy: a server answer that parses as a decision ──
    for body in (
        {"decision": "Deny", "reason": "unknown or ended run"},
        {"decision": "Deny", "reason": _CANARY, "refusal": "unreachable",
         "details": {"refusal": "invalid_request"}},
        # approval_unavailable comes only from InProcessClient's typed
        # fields: a server body that names it, or carries the engine's
        # validation fields, is a policy Deny.
        {"decision": "Deny", "reason": _CANARY, "refusal": "approval_unavailable",
         "details": {"refusal": "approval_unavailable"},
         "intent_validation": {"requires_approval": True, "valid": False,
                               "expired": False, "errors": ["x"]}},
    ):
        check(await _refusal_through_client(lambda r, b=body: httpx.Response(200, json=b)), "policy")
        check(AuthorizeResult.from_apdp(json.loads(json.dumps(body))), "policy")

    # ── unreachable: transport, timeout, malformed, an error with no code ──
    for handler in (
        _raise(httpx.ConnectError("down")),
        _raise(httpx.ReadTimeout("slow")),
        lambda r: httpx.Response(200, content=b"{not json " + _CANARY.encode()),
        lambda r: httpx.Response(403),
        lambda r: httpx.Response(403, json={"error": {"message": _CANARY, "status": 403}}),
    ):
        check(await _refusal_through_client(handler), "unreachable")
    check(AuthorizeResult.deny_transport_failure(), "unreachable")

    # ── invalid_request: only the server's reason_code says the request
    # was malformed ──
    for handler in (
        lambda r: httpx.Response(
            400,
            json={"error": {"type": "Cedar entity creation error: " + _CANARY,
                            "message": _CANARY, "status": 400},
                  "reason_code": "invalid_request"},
        ),
        lambda r: httpx.Response(400, json={"reason_code": "invalid_request"}),
    ):
        check(await _refusal_through_client(handler), "invalid_request")
    # A status alone never means a malformed request: a bare 400 or 422, an
    # HTML 400 page, an empty 400, a 400 with another reason_code, and every
    # other status with no code are unreachable, and the run halts.
    for handler in (
        lambda r: httpx.Response(400),
        lambda r: httpx.Response(400, content=b""),
        lambda r: httpx.Response(422),
        lambda r: httpx.Response(
            400, json={"error": {"message": _CANARY, "status": 400}}
        ),
        lambda r: httpx.Response(422, json={"error": {"message": _CANARY, "status": 422}}),
        lambda r: httpx.Response(
            400,
            content=b"<html><body><h1>400 Bad Request</h1></body></html>",
            headers={"content-type": "text/html"},
        ),
        lambda r: httpx.Response(400, json={"reason_code": "Invalid_Request"}),
        lambda r: httpx.Response(400, json={"error": {"reason_code": "invalid_request"}}),
        # The server's SerializationError: a 500 with no code. No answer.
        lambda r: httpx.Response(
            500,
            json={"error": {"type": "internal_error", "message": "Internal server error",
                            "status": 500, "request_id": "r"}},
        ),
    ):
        check(await _refusal_through_client(handler), "unreachable")
    # The code is read only on a 400: on any other status it is no answer.
    for status in (401, 403, 404, 409, 413, 415, 422, 429, 500, 502, 503):
        check(
            await _refusal_through_client(
                lambda r, s=status: httpx.Response(s, json={"reason_code": "invalid_request"})
            ),
            "unreachable",
        )
    for status in (401, 403, 404, 409, 429, 500, 502, 503):
        check(
            await _refusal_through_client(lambda r, s=status: httpx.Response(s)),
            "unreachable",
        )

    # ── a typed HTTP error code ──
    check(
        await _refusal_through_client(
            lambda r: httpx.Response(403, json={"error": {"code": "agent_unverified", "status": 403}})
        ),
        "policy",
    )
    check(
        await _refusal_through_client(
            lambda r: httpx.Response(403, json={"error": {"code": "made_up", "status": 403}})
        ),
        None,
    )

    # ── connector codes: a closed table ──
    assert results_mod.refusal_of(sb._connector_refusal_deny("run_ended", "run_ended")) == "invalid_request"
    assert results_mod.refusal_of(sb._connector_refusal_deny("unknown_run", "unknown_run")) == "invalid_request"
    assert results_mod.refusal_of(sb._connector_refusal_deny("denied", "agent_trust_revoked")) == "policy"
    for code in ("internal", "invalid", "unauthenticated", "unsupported_version", _CANARY):
        check(AuthorizeResult.from_apdp(sb._connector_refusal_deny(code, code)), None)

    # ── Allow and needs_approval carry none ──
    check(AuthorizeResult.from_apdp({"decision": "Allow", "reason": _CANARY}), None)
    approval = AuthorizeResult.from_apdp(
        {"decision": "Deny", "reason": _CANARY,
         "details": {"escalation_required": True, "approval_request_id": "apr_1"}}
    )
    assert approval.needs_approval()
    check(approval, None)
    assert AuthorizeResult("deny", refusal=_CANARY).refusal is None
    assert AuthorizeResult("allow", refusal="policy").refusal is None

    # json.loads never builds a marker.
    for text in ('{"decision": "Deny"}', '{"decision": "Deny", "refusal": "unreachable"}'):
        assert type(json.loads(text)) is dict
        assert not isinstance(json.loads(text), results_mod._MarkedDeny)

    assert seen and set(seen) <= _KINDS
    for value in seen:
        assert _CANARY not in str(value)


@pytest.mark.asyncio
async def test_failing_answers_through_the_handle_are_unreachable(plugin: Any) -> None:
    async def malformed(**_kw: Any) -> Any:
        return {"decision": "Allow", "error": _CANARY}

    async def raising(**_kw: Any) -> Any:
        raise RuntimeError(_CANARY)

    async def not_an_object(**_kw: Any) -> Any:
        return [_CANARY]

    for authorize in (malformed, raising, not_an_object):
        plugin.apdp.authorize = authorize
        # A fresh run each time: the first unreachable answer halts a run.
        run = BaseRunHandle(plugin=plugin, agent_uuid="uuid-x", session_id="ses_x")
        run._aentered = True
        result = await run.authorize_action_detailed("execute", "Tool::scanner")
        assert result.is_deny() and result.refusal == "unreachable"
        assert run.is_halted()
