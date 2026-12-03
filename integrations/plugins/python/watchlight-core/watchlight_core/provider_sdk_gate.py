"""Provider-hosted tools, decided on the request each provider SDK sends.

A provider runs a hosted tool (web search, code execution, a remote MCP
server) on its own servers, inside the model call. A framework sees only
part of what its model integration sends: an integration can add fields of
its own (``ChatAnthropic(mcp_servers=...)``), and a plugin can't know every
such field for every integration. So the decision is made where the request
leaves the process: in the provider SDK, on the request body it is about to
send. This module wraps, once and at class level, the method every request
of a supported SDK passes through:

* ``anthropic`` and ``openai``: ``SyncAPIClient.request`` and
  ``AsyncAPIClient.request`` (every resource method: create, stream, parse,
  beta, batches), reading ``options.json_data`` merged with ``extra_body``
  the way the SDK merges it;
* ``google-genai``: ``BaseApiClient.request``, ``async_request``,
  ``request_streamed`` and ``async_request_streamed``, reading the REST
  body as the SDK sends it: the client's ``http_options`` patched with the
  call's, and their ``extra_body`` merged in;
* the google-genai NextGen APIs (interactions, agents, triggers,
  environments, webhooks, credentials, voices), which send through their
  own base SDK (``do_request`` / ``do_request_async``): a write (anything
  but GET or HEAD, or a request that names another method in an
  ``X-HTTP-Method-Override`` or ``X-HTTP-Method`` header) in a governed
  context is refused and recorded on the run as a value-free
  ``tool_call_observed`` with the provider, the API family and the HTTP
  method; a read passes, without the connector's run marker (an attribution
  gap only: a GET or HEAD cannot bind a tool);
* the socket APIs whose tools are set over the socket (OpenAI Realtime,
  Responses WebSocket and Live, Gemini Live), which are refused in a
  governed context before the socket opens, and recorded on the run with
  the provider and the API family. Every name a socket manager's class
  binds to its ``__enter__`` / ``__aenter__`` (``enter``) is wrapped too.
  The OpenAI socket managers are found by walking the installed
  ``openai.resources`` package when the gate is installed, so a socket API
  a newer SDK adds is refused (as an unreviewed socket API) without a code
  change; the SDK's own WebSocket helpers are wrapped as well, so a socket
  opened through them is refused even if the walk missed its manager.

:func:`install` must run before other code takes a reference to an SDK
method (``f = Class.method``): a reference taken earlier points at the
unwrapped method. Every governed run calls it when it starts.

A client subclass that changes the request after this wrap (its own
``_prepare_options`` hook, a ``default_query``) is operator code and out of
scope: the decision is made on the request as the SDK's own client builds it.
So are the NextGen base SDK's before-request hooks, which run after this wrap
and can only be registered through its private ``_hooks``.

The same wrap names the run on each request for the Watchlight connector.
While this process has a run on the connector, a request that
passes the decision below leaves with the marker of the run acting in its
context (:func:`~watchlight_core.attribution.marker_headers`), so a shared
client and its pooled connections stay attributed request by request. When
no live run can be named, the request is refused with
:class:`~watchlight_core.attribution.EgressRefused` and never sent. A process
on the relay, or with no governed egress, is unchanged.

Each request is classified by its endpoint (:data:`ENDPOINTS`):

* a model call is **decided**: every provider-hosted tool it enables needs an
  allow (:func:`~watchlight_core.hosted_tools.require_hosted_request_allowed`;
  a synchronous request waits on
  :func:`~watchlight_core.hosted_tools.require_hosted_request_allowed_blocking`).
  An Anthropic message batch is decided request by request, and refused
  whole when one is refused;
* an API whose tools live server-side or arrive outside the send (stored
  agents and assistants, Responses that continue a stored response or
  conversation, file-based batches, realtime sessions) is **refused**;
* an endpoint that sends no tools (files, embeddings, ...) **passes**;
* any other write is refused: an API this module does not know is never
  assumed to be safe.

The governed context is the **run marker**, a context variable a plugin
sets for the life of a run (:func:`attach_run`):

* marker set, run open: decide (or refuse) as above;
* marker set, run ended (a task that outlived its run): refuse every request
  that binds a tool, and every refused API;
* no marker, a governed run live anywhere in the process: the backstop
  refuses every request that binds any tool, and every refused API, with
  :class:`UnmarkedToolBindingRefused` (logged at WARNING with the reason
  ``unmarked_tool_binding``, and counted); it does not end the live run;
* no marker, no governed run live: nothing changes.

The framework layer of each plugin sets the marker and checks its own entry
points; it does not decide hosted tools itself. ``watchlight_core`` imports
none of the SDKs; :func:`install` wraps the ones that are installed.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import importlib.util
import inspect
import logging
import pathlib
import pkgutil
import re
import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from . import attribution, egress_route
from .errors import GovernanceUnavailable, WatchlightError
from .hosted_tools import (
    DEFAULT_TIMEOUT_SECONDS,
    HOSTED_TOOL_REFUSED_UNAVAILABLE,
    HostedToolRefused,
    HostedToolTurn,
    _refused,
    _run_ending_errors,
    normalize_hosted_request,
    require_hosted_request_allowed,
    require_hosted_request_allowed_blocking,
)

__all__ = [
    "ENDPOINTS",
    "UNMARKED_TOOL_BINDING",
    "NEXTGEN_METHOD_OVERRIDE_HEADERS",
    "NEXTGEN_READ_METHODS",
    "OPENAI_SOCKET_MODULES",
    "PROVIDER_API_REFUSED_METADATA",
    "ProviderApiRefused",
    "RunAttachment",
    "UnmarkedToolBindingRefused",
    "attach_run",
    "binds_tools",
    "classify",
    "current_run",
    "detach_run",
    "install",
    "intact",
    "live",
    "provider_api_refusal_observation",
    "unmarked_refusals",
]

logger = logging.getLogger(__name__)

#: The reason logged for a refused request that
#: binds tools outside any run's context while a governed run is live.
UNMARKED_TOOL_BINDING = "unmarked_tool_binding"

#: Set on every wrapper this module installs (see :func:`intact`).
_MARK = "__watchlight_provider_sdk_gate__"

#: How long a request waits for each hosted tool's decision before it is
#: refused. Read at every request.
DECISION_TIMEOUT_SECONDS: float = DEFAULT_TIMEOUT_SECONDS

_lock = threading.Lock()
_live = 0
_refusals = 0
_installed: Dict[str, bool] = {}

#: Request keys that bind tools when present and not empty.
_TOOL_KEYS = (
    "tools",
    "functions",
    "function_call",
    "tool_choice",
    "tool_config",
    "toolConfig",
    "tool_resources",
)


# ─── Errors ─────────────────────────────────────────────────────────


class ProviderApiRefused(WatchlightError):
    """A provider API whose tools live server-side or arrive outside the
    request (or an API this gate does not know) was called in a governed
    context. The request was not sent."""

    def __init__(self, api: str) -> None:
        self.api = api
        super().__init__(
            f"Watchlight refused the provider API '{api}' in a governed run; the request was not sent"
        )


class UnmarkedToolBindingRefused(WatchlightError):
    """A provider request that binds tools, made outside any governed run's
    context while a governed run is live in the process (or from a task that
    outlived its run), was refused before it was sent."""

    def __init__(self) -> None:
        super().__init__(
            "Watchlight refused a model request that binds tools outside the governed "
            "run's context; the request was not sent"
        )


# ─── The run marker ─────────────────────────────────────────────────


@dataclass
class _RunMarker:
    handle: Any
    run_loop: Optional[asyncio.AbstractEventLoop]
    registered_mcp_servers: Optional[Mapping[str, str]]
    closed: bool = False


@dataclass
class RunAttachment:
    """What :func:`attach_run` returns; pass it to :func:`detach_run`."""

    marker: _RunMarker
    token: Any = field(repr=False)
    live: bool = True


_RUN: "ContextVar[Optional[_RunMarker]]" = ContextVar(
    "watchlight_provider_sdk_run", default=None
)


def live() -> bool:
    """Is a governed run live anywhere in this process?"""
    with _lock:
        return _live > 0


def unmarked_refusals() -> int:
    """How many requests the backstop refused in this process."""
    with _lock:
        return _refusals


def current_run() -> Optional[Any]:
    """The run handle of the open run marked in this context, if any."""
    marker = _RUN.get()
    return marker.handle if marker is not None and not marker.closed else None


def attach_run(
    handle: Any,
    *,
    run_loop: Optional[asyncio.AbstractEventLoop] = None,
    registered_mcp_servers: Optional[Mapping[str, str]] = None,
) -> RunAttachment:
    """Mark the current context as running ``handle`` and count the run as
    live. Installs the wraps first, and raises
    :class:`~watchlight_core.errors.GovernanceUnavailable` when one of them
    was replaced. ``run_loop`` is the loop the run was opened on (a
    synchronous request is decided there); ``registered_mcp_servers`` maps a
    remote MCP server URL to the name policy sees."""
    global _live
    install()
    if not intact():
        raise GovernanceUnavailable(
            "a Watchlight provider SDK wrap was replaced; refusing the run"
        )
    if run_loop is None:
        try:
            run_loop = asyncio.get_running_loop()
        except RuntimeError:
            run_loop = None
    marker = _RunMarker(handle, run_loop, registered_mcp_servers)
    with _lock:
        _live += 1
    return RunAttachment(marker, _RUN.set(marker))


def detach_run(attachment: RunAttachment) -> None:
    """End the run marked by :func:`attach_run`. Idempotent. A task that
    still carries the marker is refused any request that binds a tool."""
    global _live
    attachment.marker.closed = True
    if attachment.live:
        attachment.live = False
        with _lock:
            _live = max(0, _live - 1)
    try:
        _RUN.reset(attachment.token)
    except (ValueError, RuntimeError):  # reset from another context: clear this one
        if _RUN.get() is attachment.marker:
            _RUN.set(None)


# ─── Reading a request ──────────────────────────────────────────────


def binds_tools(request: Any, provider: Optional[str] = None) -> bool:
    """Does this request body offer the model any tool, or enable a hosted
    tool at request level? A body that cannot be read counts as binding
    tools."""
    try:
        if not isinstance(request, Mapping):
            return True
        if any(request.get(key) for key in _TOOL_KEYS):
            return True
        return bool(normalize_hosted_request(request, provider))
    except Exception:  # noqa: BLE001 - unreadable: fail closed
        return True


_UNREADABLE = object()

#: The installed SDKs' own "not given" sentinel classes (filled by
#: :func:). A body can hold them until the SDK serializes it, which
#: leaves them out. Matched by class identity, never by name.
_SENTINELS: Tuple[type, ...] = ()


def _is_sentinel(value: Any) -> bool:
    return isinstance(value, _SENTINELS)


def _without_sentinels(value: Any) -> Any:
    """value as the SDK serializes it: sentinel entries left out."""
    if isinstance(value, Mapping):
        return {
            k: _without_sentinels(v) for k, v in value.items() if not _is_sentinel(v)
        }
    if isinstance(value, (list, tuple)):
        return [_without_sentinels(v) for v in value if not _is_sentinel(v)]
    return value


def _stainless_body(options: Any) -> Any:
    """The JSON body a Stainless SDK (anthropic, openai) sends for
    ``options``: ``json_data`` merged with ``extra_json`` (``extra_body``),
    the extra side winning, as the SDK's ``_build_request`` merges them."""
    body = getattr(options, "json_data", None)
    extra = getattr(options, "extra_json", None)
    if body is None and extra is None:
        return {} if getattr(options, "content", None) is None else _UNREADABLE
    if body is None:
        body = {}
    if not isinstance(body, Mapping) or (
        extra is not None and not isinstance(extra, Mapping)
    ):
        return _UNREADABLE
    merged = dict(body)
    for key, value in (extra or {}).items():
        if _is_sentinel(value):
            merged.pop(key, None)
        else:
            merged[key] = value
    return _without_sentinels(merged)


# ─── Endpoints ──────────────────────────────────────────────────────

#: How each write to a provider endpoint is treated in a governed context:
#: ``decide`` (every hosted tool needs an allow), ``decide_each`` (each
#: request of a batch), ``refuse`` (tools server-side or outside the send),
#: ``pass`` (sends no tools). A write that matches nothing is refused.
#: Reads (GET, HEAD) and deletes always pass. Paths are matched without the
#: version prefix and query.
ENDPOINTS: Dict[str, Tuple[Tuple[str, str, str], ...]] = {
    "anthropic": (
        (r"messages", "decide", "Messages"),
        (r"messages/count_tokens", "decide", "Messages count tokens"),
        (r"messages/batches", "decide_each", "Message Batches"),
        (r"messages/batches/[^/]+/cancel", "pass", "cancel a message batch"),
        (r"files", "pass", "Files"),
        (r"skills(/.*)?", "pass", "Skills API (a skill a model call loads is decided per skill)"),
    ),
    "openai": (
        (r"chat/completions", "decide", "Chat Completions"),
        (r"chat/completions/[^/]+", "pass", "update a stored chat completion"),
        (r"responses", "decide", "Responses"),
        (r"responses/input_tokens", "decide", "Responses input tokens"),
        (r"responses/[^/]+/cancel", "pass", "cancel a response"),
        (r"completions", "decide", "Completions (legacy)"),
        (r"embeddings", "pass", "Embeddings"),
        (r"moderations", "pass", "Moderations"),
        (r"audio/(speech|transcriptions|translations)", "pass", "Audio"),
        (r"images/(generations|edits|variations)", "pass", "Images"),
        (r"files(/.*)?", "pass", "Files"),
        (r"uploads(/.*)?", "pass", "Uploads"),
        (r"vector_stores(/.*)?", "pass", "Vector stores"),
        (r"containers(/.*)?", "pass", "Containers"),
        (r"conversations(/.*)?", "pass", "Conversations (items are stored, not run)"),
        (r"batches", "refuse", "Batches (file-based: requests not readable at send)"),
        (r"assistants(/.*)?", "refuse", "Assistants (tools stored server-side)"),
        (
            r"threads(/.*)?",
            "refuse",
            "Assistants threads and runs (tools stored server-side)",
        ),
        (r"realtime(/.*)?", "refuse", "Realtime sessions (tools set over the socket)"),
    ),
    "google": (
        (
            r".*:(generateContent|streamGenerateContent)",
            "decide",
            "Gemini generateContent",
        ),
        (r".*:countTokens", "decide", "Gemini countTokens"),
        (r".*:(embedContent|batchEmbedContents)", "pass", "Gemini embeddings"),
        (
            r"cachedContents(/.*)?",
            "decide",
            "Gemini cached contents (tools stored for later calls)",
        ),
        (
            r".*:batchGenerateContent|batches(/.*)?|batchPredictionJobs(/.*)?",
            "refuse",
            "Gemini batches",
        ),
    ),
}

_COMPILED = {
    sdk: tuple((re.compile(pattern), kind, api) for pattern, kind, api in rows)
    for sdk, rows in ENDPOINTS.items()
}

_PROVIDER = {"anthropic": "anthropic", "openai": "openai", "google": "gemini"}

#: A request path the HTTP client may rewrite before sending: a ``.`` or
#: ``..`` segment, an empty segment, a percent-encoded dot, slash or
#: backslash (either case), or a backslash. The path sent would not be the
#: path classified (``files/../responses`` is sent to ``responses``), so such
#: a path is refused, never normalised.
_UNSAFE_PATH = re.compile(r"(?:^|/)\.{1,2}(?:/|$)|//|./$|%2e|%2f|%5c|\\", re.IGNORECASE)
_UNSAFE_PATH_API = "a request path with dot or empty segments, or encoded separators"


def _path_part(path: str) -> str:
    """The path of a request URL, absolute or relative, without the query or
    fragment."""
    text = str(path)
    if "://" in text:
        text = urlsplit(text).path
    else:
        text = re.split(r"[?#]", text, maxsplit=1)[0]
    return text


def _endpoint_path(sdk: str, path: str) -> str:
    path = str(path).split("?", 1)[0].strip("/")
    if sdk == "anthropic" and path.startswith("v1/"):
        path = path[3:]
    if sdk == "openai" and path.startswith("v1/"):
        path = path[3:]
    if sdk == "google":
        path = re.sub(r"^v\d+[a-z0-9]*/", "", path)
        path = re.sub(r"^projects/[^/]+/locations/[^/]+/", "", path)
    return path


def classify(sdk: str, method: str, path: str, body: Any) -> Tuple[str, str, List[Any]]:
    """``(kind, api, requests)`` for one SDK request: ``kind`` is ``pass``,
    ``decide`` or ``refuse``; ``requests`` are the request bodies to decide
    (one, or one per batch entry). A path the HTTP client may rewrite is
    refused before anything else."""
    if _UNSAFE_PATH.search(_path_part(path)):
        return "refuse", _UNSAFE_PATH_API, []
    if str(method).upper() in ("GET", "HEAD", "DELETE", "OPTIONS"):
        return "pass", "read", []
    endpoint = _endpoint_path(sdk, path)
    for pattern, kind, api in _COMPILED[sdk]:
        if not pattern.fullmatch(endpoint):
            continue
        if kind == "pass":
            return "pass", api, []
        if kind == "refuse":
            return "refuse", api, []
        if body is _UNREADABLE or not isinstance(body, Mapping):
            return "decide", api, [_UNREADABLE]
        if kind == "decide_each":
            entries = body.get("requests")
            if not isinstance(entries, list) or not entries:
                return "decide", api, [_UNREADABLE]
            params = [
                e.get("params") if isinstance(e, Mapping) else _UNREADABLE
                for e in entries
            ]
            return (
                "decide",
                api,
                [p if isinstance(p, Mapping) else _UNREADABLE for p in params],
            )
        if (
            sdk == "openai"
            and endpoint == "responses"
            and (body.get("previous_response_id") or body.get("conversation"))
        ):
            return (
                "refuse",
                "Responses continuing a stored response or conversation",
                [],
            )
        return "decide", api, [body]
    return "refuse", f"{sdk} {endpoint or '/'} (not a known endpoint)", []


def _provider(sdk: str, client: Any) -> Optional[str]:
    if sdk == "openai":
        base = str(getattr(client, "base_url", "") or "")
        if "x.ai" in base:
            return "xai"
    return _PROVIDER[sdk]


# ─── The decision ───────────────────────────────────────────────────


def _report_unmarked_binding() -> None:
    """The refusal of an unmarked tool binding is logged and counted."""
    return None


def _refuse_unmarked() -> None:
    global _refusals
    with _lock:
        _refusals += 1
    logger.warning(
        "[REFUSE-UNGOVERNED] reason=%s: a model request binds tools outside the governed run's "
        "context while a governed run is live; the request was not sent",
        UNMARKED_TOOL_BINDING,
    )
    _report_unmarked_binding()
    raise UnmarkedToolBindingRefused()


def _refuse_api(api: str) -> None:
    logger.warning(
        "[REFUSE-PROVIDER-API] %s is refused in a governed run; the request was not sent",
        api,
    )
    raise ProviderApiRefused(api)


def _count_denied(marker: _RunMarker) -> None:
    plugin = getattr(marker.handle, "_plugin", None)
    if plugin is not None and isinstance(
        getattr(plugin, "last_actions_denied", None), int
    ):
        plugin.last_actions_denied += 1


def _run_ending_only() -> Tuple[type, ...]:
    from .errors import WatchlightContractError

    return tuple(e for e in _run_ending_errors() if e is not WatchlightContractError)


def _precheck(
    sdk: str, method: str, path: str, body: Any, provider: Optional[str]
) -> Optional[Tuple[_RunMarker, List[Any]]]:
    """Refuse what is refused, and return ``(marker, requests)`` when the
    request must be decided; ``None`` lets it through."""
    kind, api, requests = classify(sdk, method, path, body)
    marker = _RUN.get()
    governed = marker is not None or live()
    if kind == "pass" or not governed:
        return None
    if kind == "refuse":
        if marker is not None and not marker.closed:
            _count_denied(marker)
        _refuse_api(api)
    if marker is None or marker.closed:
        if any(r is _UNREADABLE or binds_tools(r, provider) for r in requests):
            _refuse_unmarked()
        return None
    return marker, requests


def _unreadable_refusal(marker: _RunMarker) -> HostedToolRefused:
    _count_denied(marker)
    return _refused(
        (), HOSTED_TOOL_REFUSED_UNAVAILABLE, "the provider request could not be read"
    )


async def _decide(
    marker: _RunMarker, requests: List[Any], provider: Optional[str]
) -> None:
    if _off_run_loop(marker):
        # The run's backend client belongs to the run's loop, and this
        # request runs on another one (a framework that drives its own loop
        # on a worker thread): decide there, with the blocking gate, from a
        # worker thread so neither loop waits on itself.
        await asyncio.to_thread(_decide_blocking, marker, requests, provider)
        return
    for request in requests:
        if request is _UNREADABLE:
            raise _unreadable_refusal(marker)
        turn = HostedToolTurn()
        try:
            await require_hosted_request_allowed(
                marker.handle,
                request,
                turn,
                provider=provider,
                registered_mcp_servers=marker.registered_mcp_servers,
                timeout_seconds=DECISION_TIMEOUT_SECONDS,
            )
        except (HostedToolRefused, *_run_ending_only()):
            _count_denied(marker)
            raise
        except Exception:  # noqa: BLE001 - fail closed: any error refuses the request
            _count_denied(marker)
            raise _refused(
                (),
                HOSTED_TOOL_REFUSED_UNAVAILABLE,
                "the provider request could not be decided",
            ) from None
        finally:
            turn.seal()


def _off_run_loop(marker: _RunMarker) -> bool:
    """Is this async request running on a loop other than its run's?"""
    if marker.run_loop is None:
        return False
    try:
        return asyncio.get_running_loop() is not marker.run_loop
    except RuntimeError:
        return True


def _decide_blocking(
    marker: _RunMarker, requests: List[Any], provider: Optional[str]
) -> None:
    for request in requests:
        if request is _UNREADABLE:
            raise _unreadable_refusal(marker)
        turn = HostedToolTurn()
        try:
            require_hosted_request_allowed_blocking(
                marker.handle,
                request,
                turn,
                run_loop=marker.run_loop,
                provider=provider,
                registered_mcp_servers=marker.registered_mcp_servers,
                timeout_seconds=DECISION_TIMEOUT_SECONDS,
            )
        except BaseException:
            _count_denied(marker)
            raise
        finally:
            turn.seal()


# ─── The run marker ─────────────────────────────────────────────────


def _egress_marker() -> Dict[str, str]:
    """The header naming the run acting here, read after the decision and
    just before the send. Empty when this process has no run on the
    connector. Raises :class:`~watchlight_core.attribution.EgressRefused`
    when no live run can be named: the request is never sent."""
    if not _on_connector():
        return {}
    try:
        return attribution.marker_headers()
    except attribution.EgressRefused as exc:
        logger.warning("provider SDK request refused: egress_marker_%s", exc.reason)
        marker = _RUN.get()
        if marker is not None:
            _count_denied(marker)
        raise


def _on_connector() -> bool:
    # ``admit`` routes the process before any run is bound.
    return egress_route.current() is not None or attribution.connector_in_use()


def _route_checked(check: Callable[[], Any]) -> Any:
    """Run a client route check. Whatever can't be read refuses, and so a
    direct request never carries a marker."""
    try:
        return check()
    except attribution.EgressRefused as exc:
        reason = exc.reason
    except Exception:  # noqa: BLE001 - an unreadable route refuses
        reason = "client_route_unreadable"
    _refuse_route(reason)


def _refuse_route(reason: str) -> None:
    logger.warning("provider SDK request refused: %s", reason)
    marker = _RUN.get()
    if marker is not None:
        _count_denied(marker)
    raise attribution.EgressRefused(reason)


def _require_stainless_route(args: tuple, kwargs: dict) -> None:
    if not _on_connector():
        return

    def check() -> None:
        client = args[0]
        options = args[2] if len(args) > 2 else kwargs["options"]
        egress_route.require_httpx_route(client._client, client._prepare_url(options.url))

    _route_checked(check)


def _google_url(args: tuple, kwargs: dict) -> str:
    options = args[4] if len(args) > 4 else kwargs.get("http_options")
    if isinstance(options, Mapping):
        base = options.get("base_url")
    else:
        base = getattr(options, "base_url", None)
    base = base or args[0]._http_options.base_url
    if not isinstance(base, str) or not base:
        raise ValueError("no base URL")
    return base


def _google_auth_path(client: Any, name: str) -> bool:
    # google-auth's own transport isn't proven to take the route. A version
    # without this method has no such path.
    uses = getattr(client, name, None)
    return uses is not None and uses() is not False


def _require_google_route(args: tuple, kwargs: dict) -> None:
    if not _on_connector():
        return

    def check() -> None:
        client = args[0]
        if _google_auth_path(client, "_use_google_auth_sync"):
            raise attribution.EgressRefused("client_route_not_connector")
        egress_route.require_httpx_route(client._httpx_client, _google_url(args, kwargs))

    _route_checked(check)


async def _require_google_route_async(args: tuple, kwargs: dict) -> None:
    if not _on_connector():
        return
    reason = None
    try:
        client = args[0]
        url = _google_url(args, kwargs)
        if _google_auth_path(client, "_use_google_auth_async"):
            raise attribution.EgressRefused("client_route_not_connector")
        if client._use_aiohttp():
            # Lazy: on the first request of a loop this builds the session.
            session = await client._get_aiohttp_session()
            request_args = client._async_client_session_request_args
            egress_route.require_aiohttp_route(session, url, request_args)
        else:
            egress_route.require_httpx_route(client._async_httpx_client, url)
    except attribution.EgressRefused as exc:
        reason = exc.reason
    except Exception:  # noqa: BLE001 - an unreadable route refuses
        reason = "client_route_unreadable"
    if reason is not None:
        _refuse_route(reason)


def _replacing_marker(current: Any, headers: Dict[str, str]) -> Dict[str, Any]:
    """``current`` with the marker on it. HTTP header names ignore case, so
    a caller's own spelling of the marker header never travels beside it."""
    names = {name.lower() for name in headers}
    kept = current if isinstance(current, Mapping) else {}
    return {
        **{k: v for k, v in kept.items() if not (isinstance(k, str) and k.lower() in names)},
        **headers,
    }


def _with_stainless_marker(args: tuple, kwargs: dict) -> Tuple[tuple, dict]:
    # request(self, cast_to, options, ...). The caller's options are left
    # alone: the SDK keeps them for its retries, and a caller may reuse them.
    headers = _egress_marker()
    if not headers:
        return args, kwargs
    options = args[2] if len(args) > 2 else kwargs["options"]
    marked = options.model_copy(update={"headers": _replacing_marker(options.headers, headers)})
    if len(args) > 2:
        return (*args[:2], marked, *args[3:]), kwargs
    return args, {**kwargs, "options": marked}


def _with_google_marker(args: tuple, kwargs: dict) -> Tuple[tuple, dict]:
    # request(self, http_method, path, request_dict, http_options=None)
    headers = _egress_marker()
    if not headers:
        return args, kwargs
    options = args[4] if len(args) > 4 else kwargs.get("http_options")
    if options is None or isinstance(options, Mapping):
        options = dict(options or {})
        options["headers"] = _replacing_marker(options.get("headers"), headers)
    else:
        options = options.model_copy(update={"headers": _replacing_marker(options.headers, headers)})
    if len(args) > 4:
        return (*args[:4], options, *args[5:]), kwargs
    return args, {**kwargs, "http_options": options}


# ─── The wraps ──────────────────────────────────────────────────────


def _stainless_wrap(
    sdk: str, original: Callable[..., Any], is_async: bool
) -> Callable[..., Any]:
    def _read(
        client: Any, args: tuple, kwargs: dict
    ) -> Tuple[str, str, Any, Optional[str]]:
        # request(self, cast_to, options, ...)
        options = args[2] if len(args) > 2 else kwargs.get("options")
        return (
            str(getattr(options, "method", "post")),
            str(getattr(options, "url", "")),
            _stainless_body(options),
            _provider(sdk, client),
        )

    if is_async:

        @functools.wraps(original)
        async def request(*args: Any, **kwargs: Any) -> Any:
            method, path, body, provider = _read(args[0], args, kwargs)
            pending = _precheck(sdk, method, path, body, provider)
            if pending is not None:
                await _decide(pending[0], pending[1], provider)
            _require_stainless_route(args, kwargs)
            args, kwargs = _with_stainless_marker(args, kwargs)
            return await original(*args, **kwargs)

    else:

        @functools.wraps(original)
        def request(*args: Any, **kwargs: Any) -> Any:
            method, path, body, provider = _read(args[0], args, kwargs)
            pending = _precheck(sdk, method, path, body, provider)
            if pending is not None:
                _decide_blocking(pending[0], pending[1], provider)
            _require_stainless_route(args, kwargs)
            args, kwargs = _with_stainless_marker(args, kwargs)
            return original(*args, **kwargs)

    setattr(request, _MARK, True)
    return request


def _google_body(client: Any, body: Any, options: Any) -> Any:
    """The JSON body google-genai sends for ``request_dict`` = ``body``.

    ``BaseApiClient._build_request`` drops the keys that start with ``_``,
    patches the client's ``_http_options`` with the per-call
    ``http_options`` (``patch_http_options``) and merges the patched
    ``extra_body`` into the body (``_common.recursive_dict_update``). This
    does the same, with the SDK's own functions, on a copy (the caller's
    dict is left alone). Anything that cannot be read is unreadable, and an
    unreadable body is refused in a governed context."""
    if not isinstance(body, Mapping):
        return _UNREADABLE
    try:
        from google.genai import _api_client as api_client
        from google.genai import _common, types

        base = client._http_options
        if not isinstance(base, types.HttpOptions):
            return _UNREADABLE
        if options:
            if not isinstance(options, types.HttpOptions):
                if not isinstance(options, Mapping):
                    return _UNREADABLE
                options = types.HttpOptions.model_validate(options)
            effective = api_client.patch_http_options(base, options)
        else:
            effective = base
        extra = getattr(effective, "extra_body", None)
        if extra is not None and not isinstance(extra, Mapping):
            return _UNREADABLE
        merged = copy.deepcopy(dict(body))
        for key in [k for k in merged if isinstance(k, str) and k.startswith("_")]:
            del merged[key]
        if extra:
            _common.recursive_dict_update(merged, copy.deepcopy(dict(extra)))
    except Exception:  # noqa: BLE001 - unreadable: fail closed
        return _UNREADABLE
    return _without_sentinels(merged)


def _google_wrap(original: Callable[..., Any]) -> Callable[..., Any]:
    def _read(args: tuple, kwargs: dict) -> Tuple[str, str, Any]:
        # request(self, http_method, path, request_dict, http_options=None)
        names = ("http_method", "path", "request_dict", "http_options")
        values = list(args[1:5]) + [None] * (4 - len(args[1:5]))
        method, path, body, options = (kwargs.get(n, v) for n, v in zip(names, values))
        if _RUN.get() is None and not live():
            # Not governed: nothing is decided, so the body is not built.
            return str(method), str(path), body
        return str(method), str(path), _google_body(args[0], body, options)

    if inspect.isasyncgenfunction(original):

        @functools.wraps(original)
        async def wrapped_agen(*args: Any, **kwargs: Any) -> Any:
            method, path, body = _read(args, kwargs)
            pending = _precheck("google", method, path, body, "gemini")
            if pending is not None:
                await _decide(pending[0], pending[1], "gemini")
            await _require_google_route_async(args, kwargs)
            args, kwargs = _with_google_marker(args, kwargs)
            async for item in original(*args, **kwargs):
                yield item

        wrapped: Callable[..., Any] = wrapped_agen
    elif inspect.iscoroutinefunction(original):

        @functools.wraps(original)
        async def wrapped_async(*args: Any, **kwargs: Any) -> Any:
            method, path, body = _read(args, kwargs)
            pending = _precheck("google", method, path, body, "gemini")
            if pending is not None:
                await _decide(pending[0], pending[1], "gemini")
            await _require_google_route_async(args, kwargs)
            args, kwargs = _with_google_marker(args, kwargs)
            return await original(*args, **kwargs)

        wrapped = wrapped_async
    else:

        @functools.wraps(original)
        def wrapped_sync(*args: Any, **kwargs: Any) -> Any:
            method, path, body = _read(args, kwargs)
            pending = _precheck("google", method, path, body, "gemini")
            if pending is not None:
                _decide_blocking(pending[0], pending[1], "gemini")
            _require_google_route(args, kwargs)
            args, kwargs = _with_google_marker(args, kwargs)
            return original(*args, **kwargs)

        wrapped = wrapped_sync
    setattr(wrapped, _MARK, True)
    return wrapped


#: Set on a wrapper whose ``__wrapped__`` is removed: the ``id`` of the
#: function it wraps, so an alias of that function is still recognised.
_BASE_ID = "__watchlight_base_id__"


def _socket_refusal(
    api: str, provider: str, family: str, original: Callable[..., Any]
) -> Callable[..., Any]:
    """A socket API whose tools are set over the socket: refused in a
    governed context before the socket opens, and recorded on the run;
    unchanged otherwise."""

    def refused() -> Optional[_RunMarker]:
        marker = _RUN.get()
        if marker is None and not live():
            return None
        return marker if marker is not None and not marker.closed else _NO_RUN

    if inspect.isclass(original):
        # A connect class (the OpenAI SDK's WebSocket helper): a subclass
        # that refuses when it is built, before it can connect. A class
        # that subclasses the helper later inherits the check.
        def __init__(self: Any, *args: Any, **kwargs: Any) -> None:
            marker = refused()
            if marker is not None:
                if marker is not _NO_RUN:
                    _count_denied(marker)
                    _record_refusal_blocking(marker, provider, family, None)
                _refuse_api(api)
            original.__init__(self, *args, **kwargs)

        gated = type(
            original.__name__,
            (original,),
            {"__init__": __init__, "__module__": original.__module__,
             "__qualname__": original.__qualname__, "__doc__": original.__doc__},
        )
        setattr(gated, _MARK, True)
        setattr(gated, _BASE_ID, id(original))
        return gated

    if inspect.iscoroutinefunction(original):

        @functools.wraps(original)
        async def wrapped_async(*args: Any, **kwargs: Any) -> Any:
            marker = refused()
            if marker is not None:
                if marker is not _NO_RUN:
                    _count_denied(marker)
                    await _record_refusal(marker, provider, family, None)
                _refuse_api(api)
            return await original(*args, **kwargs)

        wrapped: Callable[..., Any] = wrapped_async
    else:

        @functools.wraps(original)
        def wrapped_sync(*args: Any, **kwargs: Any) -> Any:
            marker = refused()
            if marker is not None:
                if marker is not _NO_RUN:
                    _count_denied(marker)
                    _record_refusal_blocking(marker, provider, family, None)
                _refuse_api(api)
            return original(*args, **kwargs)

        wrapped = wrapped_sync
    setattr(wrapped, _MARK, True)
    # The original stays reachable only through this wrapper.
    setattr(wrapped, _BASE_ID, id(original))
    try:
        del wrapped.__wrapped__
    except AttributeError:
        pass
    return wrapped


# ─── google-genai NextGen APIs ──────────────────────────────────────

#: HTTP methods the google-genai NextGen request path may send in a governed
#: context. Every other method is a write.
NEXTGEN_READ_METHODS: Tuple[str, ...] = ("GET", "HEAD")

#: The API family a refused NextGen request is reported under when its path
#: cannot be read.
_NEXTGEN_UNKNOWN = "unknown"
_NEXTGEN_FAMILY = re.compile(r"^/?(?:v\d+[a-z0-9]*/)?([A-Za-z][A-Za-z0-9_-]{0,63})(?:[/:?]|$)")


def _nextgen_family(request: Any) -> str:
    """The first path segment after the API version (``interactions``,
    ``agents``, ...), or ``unknown``. A name only: never an id or a query."""
    try:
        path = str(request.url.path)
    except Exception:  # noqa: BLE001 - unreadable: reported as unknown
        return _NEXTGEN_UNKNOWN
    match = _NEXTGEN_FAMILY.match(path)
    return match.group(1) if match else _NEXTGEN_UNKNOWN


#: Headers by which a server may take a request's method from the request
#: (compared without case). A request that carries one is a write.
NEXTGEN_METHOD_OVERRIDE_HEADERS: Tuple[str, ...] = ("x-http-method-override", "x-http-method")


def _nextgen_method(request: Any) -> str:
    try:
        method = str(request.method).upper()
        names = {str(k).lower() for k in request.headers.keys()}
    except Exception:  # noqa: BLE001 - unreadable: treated as a write
        return "UNKNOWN"
    if not re.fullmatch(r"[A-Z]{1,16}", method):
        return "UNKNOWN"
    if method in NEXTGEN_READ_METHODS and names & set(NEXTGEN_METHOD_OVERRIDE_HEADERS):
        return f"{method}+OVERRIDE"
    return method


def provider_api_refusal_observation(
    provider: str, family: str, method: Optional[str] = None
) -> Dict[str, Any]:
    """The value-free ``tool_call_observed`` payload that records a refused
    provider API: the provider, the API family and, for an HTTP request,
    its method (a socket is recorded as ``connect``). Nothing of the
    request body, path ids or query is read into it."""
    action: Dict[str, Any] = {"action": "request" if method else "connect"}
    if method:
        action["http_method"] = method
    return {
        "tool": {"resource_type": "provider_api", "identifier": f"{provider}/{family}"},
        "action": action,
        "decision": "Deny",
    }


#: Stands for "refuse, with no open run to record on".
_NO_RUN: Any = object()


#: ``extra_metadata`` of a refused provider API's record.
PROVIDER_API_REFUSED_METADATA: Dict[str, Any] = {"provider_api_refused": True}

_record_tasks: "set[asyncio.Future[Any]]" = set()


def _record_failed(exc: BaseException) -> None:
    logger.warning(
        "[PROVIDER-API-REFUSAL-UNRECORDED] a refused provider request could not be recorded "
        "in the run's lineage: %s",
        type(exc).__name__,
    )


def _publish_refusal(
    marker: _RunMarker, provider: str, family: str, method: Optional[str]
) -> Optional[Any]:
    """The coroutine that records the refusal on the run's handle, or
    ``None`` when the handle cannot publish."""
    publish = getattr(marker.handle, "publish_observation", None)
    if not callable(publish):
        return None
    return publish(
        "tool_call_observed",
        provider_api_refusal_observation(provider, family, method),
        extra_metadata=dict(PROVIDER_API_REFUSED_METADATA),
    )


async def _record_refusal(
    marker: _RunMarker, provider: str, family: str, method: Optional[str]
) -> None:
    """Record the refusal before it is raised, on the run's own loop."""
    try:
        coro = _publish_refusal(marker, provider, family, method)
        if coro is None:
            return
        loop = marker.run_loop
        if loop is None or loop is asyncio.get_running_loop():
            await asyncio.wait_for(coro, DECISION_TIMEOUT_SECONDS)
        elif loop.is_running():
            future = asyncio.run_coroutine_threadsafe(coro, loop)
            await asyncio.wait_for(asyncio.wrap_future(future), DECISION_TIMEOUT_SECONDS)
        else:
            coro.close()
            raise RuntimeError("the run's loop is not running")
    except Exception as exc:  # noqa: BLE001 - the refusal stands; the gap is logged
        _record_failed(exc)


def _record_refusal_blocking(
    marker: _RunMarker, provider: str, family: str, method: Optional[str]
) -> None:
    """Record the refusal from a synchronous request: wait for it on the
    run's loop when that loop runs on another thread; when this thread is
    running a loop (it cannot wait), schedule it there."""
    try:
        coro = _publish_refusal(marker, provider, family, method)
        if coro is None:
            return
        try:
            running: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        loop = marker.run_loop
        if loop is not None and loop.is_running() and loop is not running:
            asyncio.run_coroutine_threadsafe(coro, loop).result(DECISION_TIMEOUT_SECONDS)
        elif running is not None:
            task = running.create_task(coro)
            _record_tasks.add(task)

            def _done(t: "asyncio.Future[Any]") -> None:
                _record_tasks.discard(t)
                if not t.cancelled() and t.exception() is not None:
                    _record_failed(t.exception())  # type: ignore[arg-type]

            task.add_done_callback(_done)
        else:
            coro.close()
            raise RuntimeError("no running loop to record on")
    except Exception as exc:  # noqa: BLE001 - the refusal stands; the gap is logged
        _record_failed(exc)


def _nextgen_refusal(request: Any) -> Optional[Tuple[Optional[_RunMarker], str, str]]:
    """``(marker, family, method)`` when this NextGen request is refused:
    a write (anything but GET or HEAD) in a governed context, or while a
    governed run is live in the process. ``None`` lets it through."""
    method = _nextgen_method(request)
    if method in NEXTGEN_READ_METHODS:
        return None
    marker = _RUN.get()
    if marker is None and not live():
        return None
    return marker, _nextgen_family(request), method


def _nextgen_api(family: str) -> str:
    return f"Gemini {family} (NextGen API: tools and agents run server-side)"


def _nextgen_wrap(original: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap the google-genai NextGen request method (``do_request`` /
    ``do_request_async`` of its generated base SDK): every NextGen resource
    sends through it. A write in a governed context is refused before it is
    sent, and recorded on the run; a read passes."""

    def _request_of(args: tuple, kwargs: dict) -> Any:
        # do_request(self, hook_ctx, request, is_error_status_code, ...)
        return args[2] if len(args) > 2 else kwargs.get("request")

    if inspect.iscoroutinefunction(original):

        @functools.wraps(original)
        async def wrapped_async(*args: Any, **kwargs: Any) -> Any:
            refused = _nextgen_refusal(_request_of(args, kwargs))
            if refused is not None:
                marker, family, method = refused
                if marker is not None and not marker.closed:
                    _count_denied(marker)
                    await _record_refusal(marker, "gemini", family, method)
                _refuse_api(_nextgen_api(family))
            return await original(*args, **kwargs)

        wrapped: Callable[..., Any] = wrapped_async
    else:

        @functools.wraps(original)
        def wrapped_sync(*args: Any, **kwargs: Any) -> Any:
            refused = _nextgen_refusal(_request_of(args, kwargs))
            if refused is not None:
                marker, family, method = refused
                if marker is not None and not marker.closed:
                    _count_denied(marker)
                    _record_refusal_blocking(marker, "gemini", family, method)
                _refuse_api(_nextgen_api(family))
            return original(*args, **kwargs)

        wrapped = wrapped_sync
    setattr(wrapped, _MARK, True)
    return wrapped


def _nextgen_targets() -> List[Tuple[Any, str, Callable[[Callable[..., Any]], Callable[..., Any]]]]:
    """The NextGen request methods of this google-genai release (none
    before the NextGen APIs shipped)."""
    if not _sdk_installed("google.genai._gaos"):
        return []
    import google.genai._gaos.basesdk as basesdk

    return [
        (basesdk.BaseSDK, "do_request", _nextgen_wrap),
        (basesdk.AsyncBaseSDK, "do_request_async", _nextgen_wrap),
    ]


def _sdk_modules(sdk: str) -> Tuple[Any, Any]:
    """``(base client module, types module)`` of a Stainless SDK."""
    if sdk == "anthropic":
        import anthropic._base_client as base
        import anthropic._types as types_module
    else:
        import openai._base_client as base  # type: ignore[no-redef]
        import openai._types as types_module  # type: ignore[no-redef]
    return base, types_module


#: The reviewed OpenAI socket APIs, whose tools are set over the socket: the
#: module of each, the name it is refused under and the API family it is
#: recorded under. This table only names them: every socket connection
#: manager the installed SDK has is found when the gate is installed
#: (:func:`_openai_socket_targets`), and one in a module not listed here is
#: refused as :data:`OPENAI_UNREVIEWED_SOCKET_API`.
OPENAI_SOCKET_MODULES: Tuple[Tuple[str, str, str], ...] = (
    ("openai.resources.realtime.realtime", "OpenAI Realtime", "realtime"),
    ("openai.resources.beta.realtime.realtime", "OpenAI Realtime", "realtime"),
    ("openai.resources.realtime.translations.translations", "OpenAI Realtime translations", "realtime_translations"),
    ("openai.resources.responses.responses", "OpenAI Responses WebSocket", "responses_websocket"),
    ("openai.resources.beta.responses.responses", "OpenAI Responses WebSocket", "responses_websocket"),
    ("openai.resources.live.live", "OpenAI Live", "live"),
    ("openai.resources.live.sideband", "OpenAI Live sideband", "live_sideband"),
    ("openai.resources.live.forks", "OpenAI Live forks", "live_forks"),
)

#: The name and the lineage family of an OpenAI socket API that is not in
#: :data:`OPENAI_SOCKET_MODULES`: refused all the same.
OPENAI_UNREVIEWED_SOCKET_API = "OpenAI socket API (unreviewed)"
OPENAI_UNREVIEWED_SOCKET_FAMILY = "socket_unreviewed"

#: The OpenAI SDK's own WebSocket helpers, which its socket APIs open their
#: sockets through (looked up when they connect). Wrapped as well, so a
#: socket API the discovery did not find is refused when it connects.
OPENAI_SOCKET_HELPERS: Tuple[Tuple[str, str], ...] = (
    ("openai.lib._websocket", "_WebSocketConnect"),
    ("openai.lib._websocket", "_connect_sync"),
)

#: The OpenAI socket targets found by a discovery that completed; ``None``
#: until one has. A discovery that could not import every module runs again
#: at the next :func:`install`, which every run calls.
_openai_socket_cache: Optional[
    List[Tuple[Any, str, Callable[[Callable[..., Any]], Callable[..., Any]]]]
] = None


def _opens_sockets(module: Any) -> bool:
    """Does this module's source use a WebSocket client? Unreadable: yes."""
    try:
        text = pathlib.Path(module.__file__).read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001 - unreadable: treated as a socket module
        return True
    return "websocket" in text.lower()


def _discovery_failed(name: str) -> None:
    logger.error("[PROVIDER-SDK-GATE] could not read %s for its socket APIs", name)


def _openai_resource_modules() -> Tuple[List[Any], bool]:
    """Every module of the installed ``openai.resources`` package and of
    :data:`OPENAI_SOCKET_MODULES`, imported; and whether every one could be
    walked and imported."""
    failures: List[str] = []
    names: List[str] = []
    try:
        resources = importlib.import_module("openai.resources")
        for info in pkgutil.walk_packages(
            resources.__path__, resources.__name__ + ".", onerror=failures.append
        ):
            names.append(info.name)
    except Exception:  # noqa: BLE001 - the walk is incomplete: recorded below
        failures.append("openai.resources")
    reviewed = [name for name, _api, _family in OPENAI_SOCKET_MODULES]
    names.extend(n for n in reviewed if n not in names and _sdk_installed(n))
    modules = []
    for name in names:
        try:
            # nosemgrep: community.python.lang.security.audit.non-literal-import the names come only from the installed openai.resources package and the fixed OPENAI_SOCKET_MODULES table, never from input
            modules.append(importlib.import_module(name))
        except Exception:  # noqa: BLE001 - recorded: the discovery is incomplete
            failures.append(name)
    for name in failures:
        _discovery_failed(name)
    return modules, not failures


def _openai_socket_targets() -> List[
    Tuple[Any, str, Callable[[Callable[..., Any]], Callable[..., Any]]]
]:
    """Every socket connection manager of the installed OpenAI SDK, found by
    walking ``openai.resources``: each class with its own ``__enter__`` /
    ``__aenter__`` that is named ``*ConnectionManager`` or is defined in a
    module that uses a WebSocket client; and the SDK's own WebSocket
    helpers (:data:`OPENAI_SOCKET_HELPERS`). A discovery that cannot import
    a module is logged and runs again at the next :func:`install`; the
    helpers refuse every socket the SDK opens through them meanwhile."""
    global _openai_socket_cache
    if _openai_socket_cache is not None:
        return list(_openai_socket_cache)
    reviewed = {name: (api, family) for name, api, family in OPENAI_SOCKET_MODULES}
    modules, complete = _openai_resource_modules()
    out: List[Tuple[Any, str, Callable[[Callable[..., Any]], Callable[..., Any]]]] = []
    for module in modules:
        name = module.__name__
        api, family = reviewed.get(
            name, (OPENAI_UNREVIEWED_SOCKET_API, OPENAI_UNREVIEWED_SOCKET_FAMILY)
        )
        sockets: Optional[bool] = None
        for attr, cls in sorted(vars(module).items()):
            if not (inspect.isclass(cls) and cls.__module__ == name):
                continue
            methods = [m for m in ("__enter__", "__aenter__") if m in vars(cls)]
            if not methods:
                continue
            if not attr.endswith("ConnectionManager"):
                if sockets is None:
                    sockets = _opens_sockets(module)
                if not sockets:
                    continue
            for method in methods:
                out.append(
                    (cls, method, functools.partial(_socket_refusal, api, "openai", family))
                )
    for name, attr in OPENAI_SOCKET_HELPERS:
        if not _sdk_installed(name):
            continue
        try:
            # nosemgrep: community.python.lang.security.audit.non-literal-import the name comes only from the fixed OPENAI_SOCKET_HELPERS table, never from input
            helper = importlib.import_module(name)
        except Exception:  # noqa: BLE001 - recorded: the discovery is incomplete
            complete = False
            _discovery_failed(name)
            continue
        if attr in vars(helper):
            out.append(
                (
                    helper,
                    attr,
                    functools.partial(
                        _socket_refusal,
                        OPENAI_UNREVIEWED_SOCKET_API,
                        "openai",
                        OPENAI_UNREVIEWED_SOCKET_FAMILY,
                    ),
                )
            )
    if complete:
        _openai_socket_cache = list(out)
    else:
        logger.error(
            "[PROVIDER-SDK-GATE] the OpenAI socket APIs could not all be read; every socket the "
            "SDK opens through its WebSocket helpers is refused in a governed context, and the "
            "discovery runs again when the next run starts"
        )
    return out


def _unwrapped(value: Any) -> Any:
    try:
        return inspect.unwrap(value)
    except ValueError:  # a __wrapped__ cycle: compare the value itself
        return value


def _base_id(value: Any) -> int:
    """The ``id`` of the function ``value`` wraps (itself when it wraps
    none)."""
    base = getattr(value, _BASE_ID, None)
    return base if isinstance(base, int) else id(_unwrapped(value))


def _targets(
    sdk: str,
) -> List[Tuple[Any, str, Callable[[Callable[..., Any]], Callable[..., Any]]]]:
    """``(class, attribute, make_wrapper)`` for every method wrapped in an
    installed SDK: each method of :func:`_primary_targets`, and every other
    name its class binds to the same function (``enter = __aenter__`` in
    the OpenAI socket managers), so no alias reaches the original."""
    out = []
    for cls, name, make in _primary_targets(sdk):
        out.append((cls, name, make))
        current = vars(cls).get(name)
        if current is None:
            continue
        base = _base_id(current)
        for alias, value in list(vars(cls).items()):
            if alias != name and callable(value) and _base_id(value) == base:
                out.append((cls, alias, make))
    return out


def _primary_targets(
    sdk: str,
) -> List[Tuple[Any, str, Callable[[Callable[..., Any]], Callable[..., Any]]]]:
    """``(class, attribute, make_wrapper)`` for every method wrapped in an
    installed SDK, by its own name."""
    if sdk in ("anthropic", "openai"):
        base = _sdk_modules(sdk)[0]
        out: List[
            Tuple[Any, str, Callable[[Callable[..., Any]], Callable[..., Any]]]
        ] = [
            (base.SyncAPIClient, "request", lambda f: _stainless_wrap(sdk, f, False)),
            (base.AsyncAPIClient, "request", lambda f: _stainless_wrap(sdk, f, True)),
        ]
        if sdk == "openai":
            out.extend(_openai_socket_targets())
        return out
    import google.genai._api_client as api_client
    import google.genai.live as live_module

    names = ("request", "async_request", "request_streamed", "async_request_streamed")
    out = [(api_client.BaseApiClient, name, _google_wrap) for name in names]
    out.extend(_nextgen_targets())
    out.append(
        (
            live_module.AsyncLive,
            "connect",
            functools.partial(_socket_refusal, "Gemini Live", "gemini", "live"),
        )
    )
    return out


_SDKS = {"anthropic": "anthropic", "openai": "openai", "google": "google.genai"}


def _sdk_installed(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def install() -> None:
    """Wrap every installed supported SDK once; installing again does
    nothing (but run again an OpenAI socket discovery that could not
    complete). An SDK that is not installed is skipped.

    It must run before other code captures an SDK method (``f =
    Class.method``, or a subclass that copies one): a reference taken
    earlier points at the unwrapped method. Every governed run calls it
    when it starts."""
    global _SENTINELS
    with _lock:
        for sdk, module in _SDKS.items():
            if not _sdk_installed(module):
                continue
            if _installed.get(sdk) and not (sdk == "openai" and _openai_socket_cache is None):
                continue
            if sdk in ("anthropic", "openai") and not _installed.get(sdk):
                types_module = _sdk_modules(sdk)[1]
                _SENTINELS = _SENTINELS + tuple(
                    getattr(types_module, n)
                    for n in ("Omit", "NotGiven")
                    if hasattr(types_module, n)
                )
            for cls, name, make in _targets(sdk):
                current = cls.__dict__.get(name)
                if current is None or getattr(current, _MARK, False):
                    continue
                setattr(cls, name, make(current))
            _installed[sdk] = True


def intact() -> bool:
    """Is every wrap of every installed supported SDK still in place?"""
    for sdk, module in _SDKS.items():
        if not _sdk_installed(module):
            continue
        try:
            targets = _targets(sdk)
        except ImportError:
            return False
        for cls, name, _make in targets:
            if getattr(cls.__dict__.get(name), _MARK, False) is not True:
                return False
    return True
