"""Provider-hosted tools in a governed Pydantic AI run.

A provider runs a hosted tool (web search, code execution, a remote MCP
server, ...) on its own servers, inside the model call. Pydantic AI calls
these native tools (``pydantic_ai.native_tools``: ``WebSearchTool``,
``CodeExecutionTool``, ``MCPServerTool``, ``WebFetchTool``, ...), and a
model class turns them into fields of its own provider request.

They are decided where the request leaves the process, in the provider SDK,
on the body actually sent (:mod:`watchlight_core.provider_sdk_gate`). This
module is the Pydantic AI side of that:

* :func:`attach` marks the context of a governed ``Agent`` run for the SDK
  gate, with the run's own handle (a nested agent's with the nested
  agent's), and counts the run as live; :func:`detach` ends it. The
  instrumentation calls them around every run it opens, on every exit
  path. While a run is live, a provider request that binds a tool outside
  any run's context is refused by the SDK gate.
* Every model request of an ``Agent`` run passes through
  ``pydantic_ai._agent_graph.model_request`` (or ``model_request_stream``)
  with the model it is sent to and its final request parameters. Both are
  wrapped once (:func:`install`). In a governed context, a request that
  carries native tools is refused with :class:`NativeToolModelRefused`
  unless its model is one whose requests go through a provider SDK the gate
  wraps (:data:`SDK_GATED_MODEL_CLASSES`): a function or test model, a
  custom model, or a model on another provider SDK could send hosted tools
  the gate never sees. A request with no native tools is not affected.

A class is known only as itself: a subclass can send its requests another
way. ``WrapperModel``, ``InstrumentedModel`` and ``ConcurrencyLimitedModel``
are read through to the model they wrap, and ``FallbackModel`` is known
only when every model it can fall back to is. A known model whose client
does not send through the SDK's wrapped request method (a client subclass
that overrides it) is not known.

Governed context: the context of a governed run (open or ended), or any
context while a governed run is live in the process. Outside it nothing
changes.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import threading
from typing import Any, Dict, Mapping, Optional

from watchlight_core import GovernanceUnavailable, WatchlightError, provider_sdk_gate

logger = logging.getLogger("watchlight_pydantic_ai.hosted_tool_gate")

__all__ = [
    "NativeToolModelRefused",
    "SDK_GATED_MODEL_CLASSES",
    "attach",
    "detach",
    "install",
    "intact",
    "sdk_gated",
]

#: ``module:qualname`` of each Pydantic AI model class whose requests go
#: through a provider SDK the gate wraps, and that SDK.
SDK_GATED_MODEL_CLASSES: Dict[str, str] = {
    "pydantic_ai.models.openai:OpenAIChatModel": "openai",
    "pydantic_ai.models.openai:OpenAIResponsesModel": "openai",
    "pydantic_ai.models.anthropic:AnthropicModel": "anthropic",
    "pydantic_ai.models.google:GoogleModel": "google",
}

#: Wrappers whose requests are their wrapped model's requests.
_TRANSPARENT_WRAPPERS = frozenset(
    {
        "pydantic_ai.models.wrapper:WrapperModel",
        "pydantic_ai.models.instrumented:InstrumentedModel",
        "pydantic_ai.models.concurrency:ConcurrencyLimitedModel",
    }
)
_FALLBACK = "pydantic_ai.models.fallback:FallbackModel"
_MAX_DEPTH = 8

#: Set on each wrapper this module installs (see :func:`intact`).
_MARK = "__watchlight_hosted_tool_gate__"
_WRAPPED = ("model_request", "model_request_stream")
_install_lock = threading.Lock()
_installed = False


class NativeToolModelRefused(WatchlightError):
    """A model request in a governed run carried Pydantic AI native tools
    (provider-hosted tools) to a model whose requests do not go through a
    provider SDK the Watchlight gate wraps. The request was not sent."""

    def __init__(self, model_class: str, tools: Any) -> None:
        self.model_class = model_class
        self.native_tools = tuple(tools)
        super().__init__(
            f"Watchlight refused a model request carrying provider-hosted tools "
            f"({', '.join(sorted(self.native_tools)) or 'unreadable'}) to the model class "
            f"{model_class}: its requests do not go through a provider SDK Watchlight can "
            f"decide them in, so the request was not sent. Use OpenAIChatModel, "
            f"OpenAIResponsesModel, AnthropicModel or GoogleModel for hosted tools."
        )


# ─── Which models are gated ──────────────────────────────────────────


def _class_name(obj: Any) -> str:
    cls = type(obj)
    return f"{cls.__module__}:{cls.__qualname__}"


def _client_wrapped(model: Any, sdk: str) -> bool:
    """Does ``model``'s client send through the SDK method the gate wraps?"""
    try:
        if sdk in ("openai", "anthropic"):
            if sdk == "openai":
                from openai import _base_client as base
            else:
                from anthropic import _base_client as base
            client = model.client
            if isinstance(client, base.AsyncAPIClient):
                return type(client).request is base.AsyncAPIClient.request
            if isinstance(client, base.SyncAPIClient):
                return type(client).request is base.SyncAPIClient.request
            return False
        from google.genai import _api_client

        api = model.client._api_client
        if not isinstance(api, _api_client.BaseApiClient):
            return False
        return all(
            getattr(type(api), name) is getattr(_api_client.BaseApiClient, name)
            for name in ("request", "async_request", "request_streamed", "async_request_streamed")
        )
    except Exception:  # noqa: BLE001 - unreadable: not known
        return False


def sdk_gated(model: Any, _depth: int = 0) -> bool:
    """Do all of ``model``'s requests go through a provider SDK the gate
    wraps? Anything that cannot be read is ``False``."""
    if _depth > _MAX_DEPTH or model is None:
        return False
    name = _class_name(model)
    sdk = SDK_GATED_MODEL_CLASSES.get(name)
    if sdk is not None:
        return _client_wrapped(model, sdk)
    if name in _TRANSPARENT_WRAPPERS:
        return sdk_gated(getattr(model, "wrapped", None), _depth + 1)
    if name == _FALLBACK:
        models = list(getattr(model, "models", None) or ())
        return bool(models) and all(sdk_gated(m, _depth + 1) for m in models)
    return False


# ─── The request check ───────────────────────────────────────────────


def _governed() -> bool:
    from .instrumentation import _current_handle

    return (
        _current_handle.get() is not None
        or provider_sdk_gate.current_run() is not None
        or provider_sdk_gate.live()
    )


def _native_tools(request_context: Any) -> Optional[list]:
    """The native tools of a request, or ``None`` when unreadable."""
    try:
        params = request_context.model_request_parameters
        return list(params.native_tools or ())
    except Exception:  # noqa: BLE001 - unreadable: fail closed
        return None


def _tool_label(tool: Any) -> str:
    return str(getattr(tool, "kind", None) or type(tool).__name__)


def _count_denied() -> None:
    from .instrumentation import _current_handle

    handle = _current_handle.get() or provider_sdk_gate.current_run()
    plugin = getattr(handle, "_plugin", None)
    if plugin is not None and isinstance(getattr(plugin, "last_actions_denied", None), int):
        plugin.last_actions_denied += 1


def check_request(model: Any, request_context: Any) -> None:
    """Refuse a governed request that carries native tools to a model the
    SDK gate does not see. Called before the request is made."""
    tools = _native_tools(request_context)
    if tools is not None and not tools:
        return
    if not _governed():
        return
    if tools is not None and sdk_gated(model):
        return
    model_class = _class_name(model)
    labels = [_tool_label(t) for t in tools or ()]
    logger.warning(
        "[REFUSE-HOSTED-TOOL] a model request carrying provider-hosted tools (%s) to %s was "
        "refused: its requests do not go through a provider SDK the gate wraps; the request "
        "was not sent",
        ", ".join(sorted(labels)) or "unreadable",
        model_class,
    )
    _count_denied()
    raise NativeToolModelRefused(model_class, labels)


def _wrap_model_request(original: Any) -> Any:
    @functools.wraps(original)
    async def model_request(model: Any, *args: Any, **kwargs: Any) -> Any:
        check_request(model, kwargs.get("request_context"))
        return await original(model, *args, **kwargs)

    setattr(model_request, _MARK, True)
    return model_request


def _wrap_model_request_stream(original: Any) -> Any:
    @functools.wraps(original)
    def model_request_stream(model: Any, *args: Any, **kwargs: Any) -> Any:
        check_request(model, kwargs.get("request_context"))
        return original(model, *args, **kwargs)

    setattr(model_request_stream, _MARK, True)
    return model_request_stream


def install() -> None:
    """Wrap Pydantic AI's innermost model-request helpers, once per
    process: installing again does nothing, so a wrap replaced afterwards
    stays replaced and :func:`intact` reports it. Never uninstalled:
    outside a governed context the wrap changes nothing. Installs the
    provider SDK gate's wraps too."""
    global _installed
    provider_sdk_gate.install()
    with _install_lock:
        if _installed:
            return
        from pydantic_ai import _agent_graph

        for name, make in (
            ("model_request", _wrap_model_request),
            ("model_request_stream", _wrap_model_request_stream),
        ):
            current = getattr(_agent_graph, name, None)
            if current is None or getattr(current, _MARK, False):
                continue
            setattr(_agent_graph, name, make(current))
        _installed = True


def intact() -> bool:
    """Is every wrap of this module in place?"""
    try:
        from pydantic_ai import _agent_graph
    except Exception:  # noqa: BLE001 - not importable: not intact
        return False
    return all(getattr(getattr(_agent_graph, n, None), _MARK, False) is True for n in _WRAPPED)


# ─── Marking a run ───────────────────────────────────────────────────


def attach(
    plugin: Any,
    handle: Any,
    *,
    run_loop: Optional[asyncio.AbstractEventLoop] = None,
    registered_mcp_servers: Any = None,
) -> provider_sdk_gate.RunAttachment:
    """Mark the current context as the governed run ``handle`` for the
    provider SDK gate and count it as live. Raises
    :class:`~watchlight_core.GovernanceUnavailable` when a wrap (this
    module's or the SDK gate's) is not in place: the run is refused."""
    try:
        install()
    except Exception as exc:  # noqa: BLE001 - not installable: refuse the run
        raise GovernanceUnavailable(
            "the Watchlight Pydantic AI model-request wrap could not be installed; "
            "refusing the run"
        ) from exc
    if not intact():
        raise GovernanceUnavailable(
            "the Watchlight Pydantic AI model-request wrap was replaced; refusing the run"
        )
    servers: Optional[Mapping[str, str]] = (
        registered_mcp_servers
        if registered_mcp_servers is not None
        else getattr(plugin, "registered_mcp_servers", None)
    )
    return provider_sdk_gate.attach_run(
        handle, run_loop=run_loop, registered_mcp_servers=servers
    )


def detach(attachment: Optional[provider_sdk_gate.RunAttachment]) -> None:
    """End a run marked by :func:`attach`. Idempotent; ``None`` is a no-op."""
    if attachment is not None:
        provider_sdk_gate.detach_run(attachment)
