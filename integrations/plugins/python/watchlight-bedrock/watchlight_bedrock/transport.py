"""The decided request is the request that is sent.

A wrapper decides on the parameters of a call, then hands them to boto3.
Between that call and the HTTP send, botocore runs the client's event
handlers (``provide-client-params``, ``before-parameter-build``,
``before-endpoint-resolution``, ``before-call``, ``request-created``,
``before-send``), and any of them can change the request: add a tool,
change the agent alias, point the client at another host. The order of
those handlers cannot be guaranteed, so no handler of ours can be relied on
to run last.

So the check is made at the transport. Wrapping a client replaces that
client's own ``client._endpoint._send`` (an instance attribute: nothing is
patched globally) with :meth:`TransportCheck._send`. When a wrapper decides
a call, it computes the request botocore would build from the decided
parameters (a deep copy, serialized with the client's own serializer at the
client's configured endpoint) and makes the call with that expectation in a
context variable, so it belongs to that call alone, on its own thread. Every
HTTP attempt of the call, retries included, must then match it:

* the HTTP method;
* the scheme, host and path, and the query parameters;
* the headers the operation's model binds to request members;
* the body: deep equality, types included, for a JSON body, and byte
  equality for a blob payload (``InvokeModel``'s ``body``).

Any difference raises :class:`RequestChangedAfterDecision` before a byte is
sent. A send with no expectation of this client (a direct call on the
wrapped client) goes through only when its method and path are those of an
operation the wrapper lets callers make directly; anything else is refused
the same way. A ``before-call`` or ``before-send`` handler that answers the
call itself (botocore's ``Stubber``, for one) sends nothing, so there is
nothing to check.

A client whose botocore internals are not the ones this check reads (no
``_endpoint`` with ``_send`` and ``http_session``, an asynchronous
endpoint such as aiobotocore's, no ``_serializer``) is refused when it is
wrapped (:class:`SdkInternalsUnsupported`).

This catches a library or framework handler that changes a decided
request. Code in the process that deliberately replaces the transport again
is out of scope in-process; an egress proxy is the control for that.
"""

from __future__ import annotations

import contextvars
import copy
import inspect
import re
import threading
from typing import Any, Dict, FrozenSet, List, NoReturn, Optional, Tuple
from urllib.parse import parse_qsl, unquote, urlsplit

from .runtime import BedrockRequestRefused, strict_json

__all__ = [
    "RequestChangedAfterDecision",
    "SdkInternalsUnsupported",
    "TransportCheck",
    "TransportCheckMissing",
    "bind_transport",
]

_CHANGED = "request_changed_after_decision"
_INTERNALS = "sdk_internals_unsupported"
_MISSING = "transport_check_missing"
#: Protocols whose requests this check can compare (every wrapped
#: Bedrock service is rest-json).
_PROTOCOLS = frozenset({"rest-json"})
#: Headers that are compared exactly, whether or not a member binds them.
_EXACT_HEADERS = ("content-type", "content-encoding", "x-amz-target")
#: Every header with this prefix is compared: the set sent must equal the
#: set decided, with the same values.
_BEDROCK_PREFIX = "x-amzn-bedrock-"
#: The id botocore gives one call; every attempt of that call shares it.
_INVOCATION_ID = "amz-sdk-invocation-id"
#: A percent-encoded byte. Left in a path after it is decoded once, it
#: means the path was encoded twice.
_PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")
#: A NUL or other control character.
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _path_is_plain(path: str) -> bool:
    """Whether a path a send nobody decided may carry. It is decoded once;
    then it must hold no further escape (double encoding), no ``.`` or
    ``..`` segment, no backslash (raw or decoded) and no control
    character. An encoded ``/`` inside a label (an ARN) is allowed: the
    route is matched on the path as sent, where it stays one segment."""
    if "\\" in path:
        return False
    try:
        decoded = unquote(path, errors="strict")
    except UnicodeDecodeError:
        return False
    if _PERCENT_ESCAPE.search(decoded) or "\\" in decoded or _CONTROL.search(decoded):
        return False
    segments = decoded.split("/")
    return "." not in segments and ".." not in segments


class RequestChangedAfterDecision(BedrockRequestRefused):
    """The request about to be sent is not the request Watchlight decided
    on (a client event handler changed it after the decision), or it is a
    request nobody decided. Nothing was sent. ``part`` names what differed:
    ``method``, ``url``, ``header``, ``body``, ``operation`` (a request no
    decision covers) or ``replay`` (a second call under one decision)."""

    def __init__(self, part: str, message: str) -> None:
        self.part = part
        super().__init__(_CHANGED, message)


class SdkInternalsUnsupported(BedrockRequestRefused, TypeError):
    """The client's botocore internals are not the ones the request check
    reads, so the client was not wrapped. It is also a ``TypeError``: the
    client is not one the wrapper supports."""

    def __init__(self, missing: str) -> None:
        self.missing = missing
        super().__init__(
            _INTERNALS,
            f"the client lacks {missing}, so the request sent could not be checked against "
            "the request decided; use a botocore (boto3) client",
        )


class TransportCheckMissing(BedrockRequestRefused):
    """The request check installed when the client was wrapped is no longer
    the one the client would send through (its ``_endpoint``,
    ``_endpoint._send`` or ``_endpoint.http_session`` was replaced or
    removed), so the call was refused before it was made. Wrap a fresh
    client instead; the check is never installed again silently."""

    def __init__(self, what: str) -> None:
        self.what = what
        super().__init__(
            _MISSING,
            f"the client's {what} changed after it was wrapped, so the request sent could not be checked",
        )


class _Expected:
    """The request botocore would build from a decided snapshot."""

    __slots__ = (
        "client",
        "operation",
        "method",
        "url",
        "query",
        "headers",
        "prefixes",
        "exact",
        "bedrock",
        "body",
        "blob",
        "sends",
        "invocation",
    )

    def __init__(self, client: Any, operation: str) -> None:
        self.client = client
        self.operation = operation
        self.method = ""
        self.url: Tuple[str, str, str] = ("", "", "")
        self.query: List[Tuple[str, str]] = []
        self.headers: Dict[str, Optional[bytes]] = {}
        self.prefixes: Dict[str, Dict[str, bytes]] = {}
        self.exact: Dict[str, Optional[bytes]] = {}
        self.bedrock: Dict[str, bytes] = {}
        self.body = b""
        self.blob = False
        #: Sends that matched so far, and the invocation id of the first.
        self.sends = 0
        self.invocation: Optional[bytes] = None


#: The expectation of the call being made on this thread or task, set by
#: :meth:`TransportCheck.calling` for the duration of one boto3 call.
_EXPECTED: contextvars.ContextVar[Optional[_Expected]] = contextvars.ContextVar(
    "watchlight_bedrock_expected_request", default=None
)

_install_lock = threading.Lock()
_ATTR = "_watchlight_transport_check"


def _as_bytes(value: Any) -> Optional[bytes]:
    """A header value or body as bytes, or ``None`` when it is something
    that cannot be compared without consuming it (a file, a generator)."""
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    return None


def _same(a: Any, b: Any) -> bool:
    """Deep equality that also compares types (``1``, ``1.0`` and ``true``
    are different requests)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    return bool(a == b)


def _url_parts(url: str) -> Tuple[Tuple[str, str, str], List[Tuple[str, str]]]:
    p = urlsplit(url)
    return (p.scheme.lower(), p.netloc.lower(), p.path), sorted(parse_qsl(p.query, keep_blank_values=True))


def _refuse(part: str, operation: str, what: str) -> NoReturn:
    raise RequestChangedAfterDecision(part, f"the {operation} request's {what} changed after the decision")


def _uri_regex(request_uri: str) -> "re.Pattern[str]":
    """A regex for the paths an operation's ``requestUri`` template
    produces. A label is one percent-encoded segment; a greedy label
    (``{Key+}``) is one or more characters."""
    path = request_uri.split("?", 1)[0]
    out = []
    for piece in re.split(r"(\{[^}]+\})", path):
        if piece.startswith("{") and piece.endswith("}"):
            out.append(".+" if piece.endswith("+}") else "[^/]+")
        else:
            out.append(re.escape(piece))
    return re.compile("^" + "".join(out) + "$")


class TransportCheck:
    """The request check installed on one client's endpoint. See the
    module docstring. Built with :func:`bind_transport`."""

    def __init__(self, client: Any, direct_operations: FrozenSet[str]) -> None:
        try:
            from botocore.awsrequest import create_request_object, prepare_request_dict
            from botocore.endpoint import Endpoint
        except ImportError:  # pragma: no cover - the wrappers need botocore
            raise SdkInternalsUnsupported("botocore") from None
        endpoint = getattr(client, "_endpoint", None)
        if not isinstance(endpoint, Endpoint):
            raise SdkInternalsUnsupported("a botocore '_endpoint'")
        send = getattr(endpoint, "_send", None)
        if not callable(send) or getattr(endpoint, "http_session", None) is None:
            raise SdkInternalsUnsupported("'_endpoint._send' and '_endpoint.http_session'")
        if inspect.iscoroutinefunction(send) or inspect.iscoroutinefunction(type(endpoint)._send):
            raise SdkInternalsUnsupported("a synchronous '_endpoint._send' (an asynchronous client is not supported)")
        serializer = getattr(client, "_serializer", None)
        if not callable(getattr(serializer, "serialize_to_request", None)):
            raise SdkInternalsUnsupported("'_serializer.serialize_to_request'")
        model = getattr(client, "_service_model", None)
        if model is None or getattr(model, "protocol", None) not in _PROTOCOLS:
            raise SdkInternalsUnsupported("a JSON-protocol '_service_model'")
        meta = getattr(client, "meta", None)
        endpoint_url = getattr(meta, "endpoint_url", None)
        base = urlsplit(endpoint_url) if isinstance(endpoint_url, str) else None
        if base is None or not base.scheme or not base.netloc:
            raise SdkInternalsUnsupported("a 'meta.endpoint_url'")
        config = getattr(client, "_client_config", None)
        self._client = client
        self._endpoint = endpoint
        self._serializer = serializer
        self._model = model
        self._endpoint_url = endpoint_url
        self._inject_host_prefix = bool(getattr(config, "inject_host_prefix", True))
        self._origin = (base.scheme.lower(), base.netloc.lower())
        self._base_path = base.path.rstrip("/")
        self._prepare_request_dict = prepare_request_dict
        self._create_request_object = create_request_object
        self._original = send
        self._http_session = endpoint.http_session
        # (method, path regex, is direct) for every operation of the model.
        self._routes = []
        for name in model.operation_names:
            http = model.operation_model(name).http
            self._routes.append(
                (
                    str(http.get("method", "")).upper(),
                    _uri_regex(http.get("requestUri", "/")),
                    name in direct_operations,
                )
            )

    # ── the expectation ─────────────────────────────────────────────

    def operation_name(self, method: str) -> str:
        mapping = getattr(getattr(self._client, "meta", None), "method_to_api_mapping", None) or {}
        name = mapping.get(method)
        if not isinstance(name, str):
            raise SdkInternalsUnsupported(f"an operation for '{method}'")
        return name

    def expect(self, method: str, kwargs: Dict[str, Any]) -> Tuple[_Expected, Dict[str, Any]]:
        """The expected request for the decided ``kwargs`` of ``method``
        (``"converse"``), and the parameters to make the call with: a deep
        copy of ``kwargs``, with any idempotency token botocore's builtin
        handler would add already filled in, so the call and the
        expectation carry the same one."""
        self.verify()
        operation = self.operation_name(method)
        operation_model = self._model.operation_model(operation)
        try:
            snapshot = copy.deepcopy(dict(kwargs))
        except Exception:  # noqa: BLE001 - a request that cannot be copied cannot be bound
            raise RequestChangedAfterDecision("body", "the decided request could not be copied") from None
        if getattr(operation_model, "idempotent_members", None):
            from botocore.handlers import generate_idempotent_uuid

            generate_idempotent_uuid(params=snapshot, model=operation_model)
        request_dict = self._serializer.serialize_to_request(copy.deepcopy(snapshot), operation_model)
        if not self._inject_host_prefix:
            request_dict.pop("host_prefix", None)
        self._prepare_request_dict(request_dict, endpoint_url=self._endpoint_url)
        prepared = self._create_request_object(request_dict).prepare()

        exp = _Expected(self._client, operation)
        exp.method = str(prepared.method).upper()
        exp.url, exp.query = _url_parts(prepared.url)
        body = _as_bytes(prepared.body)
        if body is None:
            raise RequestChangedAfterDecision("body", "the decided request body is not bytes")
        exp.body = body
        shape = operation_model.input_shape
        payload = shape.serialization.get("payload") if shape is not None else None
        exp.blob = bool(payload) and shape.members[payload].type_name in ("blob", "string")
        # Each header bound to a request member: its value, or ``None``
        # when the decided request does not send it (it must stay absent).
        for member in shape.members.values() if shape is not None else ():
            where = member.serialization.get("location")
            name = member.serialization.get("name")
            if not isinstance(name, str):
                continue
            if where == "header":
                value = prepared.headers.get(name)
                exp.headers[name.lower()] = None if value is None else _as_bytes(value)
            elif where == "headers":
                exp.prefixes[name.lower()] = self._prefixed(prepared.headers, name.lower())
        for name in _EXACT_HEADERS:
            value = prepared.headers.get(name)
            exp.exact[name] = None if value is None else _as_bytes(value)
        exp.bedrock = self._prefixed(prepared.headers, _BEDROCK_PREFIX)
        return exp, snapshot

    def verify(self) -> None:
        """Raise :class:`TransportCheckMissing` unless the client still
        sends through this check: the same ``_endpoint``, with this check
        as its own ``_send`` and the ``http_session`` seen when it was
        installed."""
        endpoint = getattr(self._client, "_endpoint", None)
        if endpoint is not self._endpoint:
            raise TransportCheckMissing("'_endpoint'")
        if vars(endpoint).get("_send") != self._send:
            raise TransportCheckMissing("'_endpoint._send'")
        if getattr(endpoint, "http_session", None) is not self._http_session:
            raise TransportCheckMissing("'_endpoint.http_session'")

    @staticmethod
    def _prefixed(headers: Any, prefix: str) -> Dict[str, bytes]:
        return {
            str(k).lower(): _as_bytes(v) or b""
            for k, v in headers.items()
            if str(k).lower().startswith(prefix)
        }

    def calling(self, expected: _Expected) -> contextvars.Token:
        """Make ``expected`` the expectation of the call about to be made
        on this thread. Reset it with :func:`done` when the call returns.
        The check is verified again first."""
        self.verify()
        return _EXPECTED.set(expected)

    @staticmethod
    def done(token: contextvars.Token) -> None:
        _EXPECTED.reset(token)

    # ── the transport ───────────────────────────────────────────────

    def _send(self, request: Any) -> Any:
        expected = _EXPECTED.get()
        if expected is not None and expected.client is self._client:
            self._compare(expected, request)
        else:
            self._require_direct(request)
        return self._original(request)

    def _compare(self, exp: _Expected, request: Any) -> None:
        op = exp.operation
        if str(getattr(request, "method", "")).upper() != exp.method:
            _refuse("method", op, "method")
        url, query = _url_parts(str(getattr(request, "url", "")))
        if url != exp.url or query != exp.query:
            _refuse("url", op, "host, path or query")
        headers = getattr(request, "headers", None) or {}
        for name, want in exp.headers.items():
            got = headers.get(name)
            if (None if got is None else _as_bytes(got)) != want:
                _refuse("header", op, f"'{name}' header")
        for prefix, want_map in exp.prefixes.items():
            if self._prefixed(headers, prefix) != want_map:
                _refuse("header", op, f"'{prefix}*' headers")
        for name, want in exp.exact.items():
            got = headers.get(name)
            if (None if got is None else _as_bytes(got)) != want:
                _refuse("header", op, f"'{name}' header")
        if self._prefixed(headers, _BEDROCK_PREFIX) != exp.bedrock:
            _refuse("header", op, f"'{_BEDROCK_PREFIX}*' headers")
        for key, value in headers.items():
            if str(key).lower() != "host":
                continue
            host = (_as_bytes(value) or b"").decode("utf-8", "replace").lower()
            if host != exp.url[1]:
                _refuse("header", op, "'Host' header")
        body = _as_bytes(getattr(request, "body", None))
        if body is None:
            _refuse("body", op, "body (replaced by a stream)")
        if body != exp.body:
            if exp.blob or not body or not exp.body:
                _refuse("body", op, "body")
            try:
                same = _same(strict_json(body), strict_json(exp.body))
            except ValueError:  # not one JSON document: a duplicate key, trailing data, a BOM
                same = False
            if not same:
                _refuse("body", op, "body")
        self._count_send(exp, headers)

    @staticmethod
    def _count_send(exp: _Expected, headers: Any) -> None:
        """One decision covers one boto3 call: its first attempt and the
        retries of that call, which share botocore's invocation id. A send
        under the same decision with another id (a second, nested call that
        replays the decided request) is refused. Without an id, only one
        send is allowed (no retry)."""
        got = headers.get(_INVOCATION_ID)
        invocation = None if got is None else _as_bytes(got)
        if exp.sends == 0:
            exp.invocation = invocation
        elif invocation is None or exp.invocation is None or invocation != exp.invocation:
            raise RequestChangedAfterDecision(
                "replay", f"a second {exp.operation} call was made under one decision; it was refused"
            )
        exp.sends += 1

    def _require_direct(self, request: Any) -> None:
        """A send nobody decided: only an operation callers may make
        directly, on this client's own endpoint."""
        (scheme, netloc, path), _ = _url_parts(str(getattr(request, "url", "")))
        method = str(getattr(request, "method", "")).upper()
        on_origin = (scheme, netloc) == self._origin
        if on_origin and _path_is_plain(path) and (not self._base_path or path.startswith(self._base_path + "/")):
            relative = path[len(self._base_path):] if self._base_path else path
            # Matched on the path as sent: exactly one operation, and a
            # direct one.
            matches = [direct for m, regex, direct in self._routes if m == method and regex.match(relative)]
            if matches == [True]:
                return
        raise RequestChangedAfterDecision(
            "operation", "a request no Watchlight decision covers was refused before it was sent"
        )


def bind_transport(client: Any, direct_operations: FrozenSet[str]) -> TransportCheck:
    """Install the request check on ``client`` (once per client) and return
    it. Raises :class:`SdkInternalsUnsupported` when the client's internals
    are not the ones the check reads; the client is then left as it was."""
    endpoint = getattr(client, "_endpoint", None)
    with _install_lock:
        installed = getattr(endpoint, _ATTR, None) if endpoint is not None else None
        if (
            isinstance(installed, TransportCheck)
            and installed._client is client
            and vars(endpoint).get("_send") == installed._send
        ):
            return installed
        check = TransportCheck(client, direct_operations)
        endpoint._send = check._send
        setattr(endpoint, _ATTR, check)
        return check
