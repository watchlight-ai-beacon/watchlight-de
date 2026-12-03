"""Provider-hosted tools in a governed Pydantic AI run.

A provider runs a hosted tool (web search, code execution, a remote MCP
server, ...) on its own servers, inside the model call. Pydantic AI calls
these native tools (``pydantic_ai.native_tools``: ``WebSearchTool``,
``CodeExecutionTool``, ``MCPServerTool``, ``WebFetchTool``, ...), and a
model class turns them into fields of its own provider request. A model's
settings can carry more (``extra_body``, provider-specific request fields).

They are decided where the request leaves the process, in the provider SDK,
on the body actually sent (:mod:`watchlight_core.provider_sdk_gate`). This
module is the Pydantic AI side of that:

* :func:`attach` marks the context of a governed ``Agent`` run for the SDK
  gate, with the run's own handle (a nested agent's with the nested
  agent's), counts the run as live, and records the model classes the
  operator allowed (``allowed_model_classes=``); :func:`detach` ends it.
  The instrumentation calls them around every run it opens, on every exit
  path. While a run is live, a provider request that binds a tool outside
  any run's context is refused by the SDK gate.
* Every model request passes through the ``request`` or ``request_stream``
  method of its model's class, whoever calls it: an ``Agent`` run, the
  ``pydantic_ai.direct`` functions, MCP sampling, a fallback or wrapper
  model. :func:`install` wraps both methods on every ``Model`` class, the
  ones defined later too (``Model.__init_subclass__``), and Pydantic AI's
  innermost agent-graph helpers. Each request is checked
  (:func:`check_request`) before the model is called.

The check, in a governed run's context (open or ended):

* a model of a class in :data:`SDK_GATED_MODEL_CLASSES`, whose client is
  the SDK's own (see :func:`sdk_gated`), passes: the SDK gate decides
  what it sends;
* a transparent wrapper (``WrapperModel``, ``InstrumentedModel``,
  ``ConcurrencyLimitedModel``, ``FallbackModel``) passes: each model it
  calls is checked in turn;
* a class the operator allowed is plain chat only: a request that carries
  native tools, or any setting outside :data:`PLAIN_CHAT_SETTINGS` (such
  as ``extra_body``, ``extra_headers`` or a provider-specific field), is
  refused with :class:`NativeToolModelRefused`;
* any other class is refused with :class:`UnknownModelClassRefused`;
* a model whose ``request`` or ``request_stream`` is replaced on the
  instance is refused (seen on the agent path).

Outside any run's context while a governed run is live in the process, a
model the gate does not see is refused only when the request carries native
tools or a setting outside :data:`PLAIN_CHAT_SETTINGS`. With no governed
run live, nothing changes.

A class is known only as itself: a subclass can send its requests another
way, so it needs the operator's allow-list (and is then plain chat only).
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import logging
import re
import sys
import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Set, Tuple

from watchlight_core import GovernanceUnavailable, WatchlightError, provider_sdk_gate

logger = logging.getLogger("watchlight_pydantic_ai.hosted_tool_gate")

__all__ = [
    "NativeToolModelRefused",
    "PLAIN_CHAT_SETTINGS",
    "SDK_GATED_MODEL_CLASSES",
    "UnknownModelClassRefused",
    "attach",
    "check_request",
    "detach",
    "install",
    "intact",
    "model_class_names",
    "sdk_gated",
]

#: The public ``module:qualname`` of each Pydantic AI model class whose
#: requests go through a provider SDK the gate wraps, and that SDK. A model
#: matches by class identity with the class this public name resolves to
#: (:func:`_public_class`), never by its own ``__module__``: a Pydantic AI
#: release may define the class in a private submodule and re-export it.
#: Replacing the public export itself (``pydantic_ai.models.openai.
#: OpenAIChatModel = X``) is tampering with the framework, out of scope as
#: replacing one of Watchlight's wraps is: the plugin must be installed
#: before any code that does so runs.
SDK_GATED_MODEL_CLASSES: Dict[str, str] = {
    "pydantic_ai.models.openai:OpenAIChatModel": "openai",
    "pydantic_ai.models.openai:OpenAIResponsesModel": "openai",
    "pydantic_ai.models.anthropic:AnthropicModel": "anthropic",
    "pydantic_ai.models.google:GoogleModel": "google",
}

#: Wrappers whose requests are their wrapped models' requests, each of
#: which is checked when it is made (public names, matched by identity).
#: ``BatchedModel`` (``pydantic_ai.models._batch_model``, from Pydantic AI
#: 2.78) is not one: it encodes its requests into a provider batch job
#: instead of sending them through the wrapped model's request, so it stays
#: unknown and a request of it is refused unless it is plain chat. The
#: provider SDK gate refuses the batch APIs in a governed run as well.
_TRANSPARENT_WRAPPERS = frozenset(
    {
        "pydantic_ai.models.wrapper:WrapperModel",
        "pydantic_ai.models.instrumented:InstrumentedModel",
        "pydantic_ai.models.concurrency:ConcurrencyLimitedModel",
        "pydantic_ai.models.fallback:FallbackModel",
    }
)
_FALLBACK = "pydantic_ai.models.fallback:FallbackModel"
_MAX_DEPTH = 8

#: The model settings a plain-chat (allowed) model class may receive. Any
#: other key, including ``extra_body``, ``extra_headers``, ``tool_choice``
#: and every provider-specific field, could carry a hosted tool, so it is
#: refused.
PLAIN_CHAT_SETTINGS: FrozenSet[str] = frozenset(
    {
        "max_tokens",
        "temperature",
        "top_p",
        "top_k",
        "seed",
        "presence_penalty",
        "frequency_penalty",
        "logit_bias",
        "stop_sequences",
        "timeout",
        "request_timeout",
        "max_retries",
        "parallel_tool_calls",
        "thinking",
        "service_tier",
        "cache",
    }
)

#: The model methods every request passes through.
_MODEL_METHODS = ("request", "request_stream")
#: Pydantic AI's innermost agent-graph helpers.
_GRAPH_HELPERS = ("model_request", "model_request_stream")
#: Set on each wrapper this module installs (see :func:`intact`).
_MARK = "__watchlight_hosted_tool_gate__"
_install_lock = threading.RLock()
_installed = False
#: ``(class, name)`` of every model method this module wrapped.
_wrapped_methods: Set[Tuple[type, str]] = set()

#: The model classes allowed in the run marked in this context; ``None``
#: outside any marked run.
_ALLOWED: "ContextVar[Optional[FrozenSet[str]]]" = ContextVar(
    "watchlight_pydantic_ai_allowed_model_classes", default=None
)

#: The remote MCP server registry of the hosted-tool conformance probe, set
#: only by the plugin's conformance hook and only in its own context, so a
#: concurrent real run never sees it.
_PROBE_SERVERS: "ContextVar[Optional[Mapping[str, str]]]" = ContextVar(
    "watchlight_pydantic_ai_probe_mcp_servers", default=None
)

_CLASS_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_.]*$")


class NativeToolModelRefused(WatchlightError):
    """A model request in a governed run carried Pydantic AI native tools
    (provider-hosted tools), or a setting that could carry one, to a model
    whose requests do not go through a provider SDK the Watchlight gate
    wraps. The request was not sent."""

    def __init__(self, model_class: str, tools: Any, settings: Any = ()) -> None:
        self.model_class = model_class
        self.native_tools = tuple(tools)
        self.settings = tuple(settings)
        what = ", ".join(sorted(self.native_tools) + sorted(f"setting {s}" for s in self.settings))
        super().__init__(
            f"Watchlight refused a model request to the model class {model_class} carrying "
            f"{what or 'an unreadable request'}: its requests do not go through a provider SDK "
            f"Watchlight can decide hosted tools in, so it may only be used for plain chat. The "
            f"request was not sent. Use OpenAIChatModel, OpenAIResponsesModel, AnthropicModel or "
            f"GoogleModel for hosted tools."
        )


class UnknownModelClassRefused(WatchlightError):
    """A model request in a governed run was made to a model class that is
    neither one whose requests go through a provider SDK the Watchlight gate
    wraps nor one the operator allowed (``allowed_model_classes=``). The
    request was not sent."""

    def __init__(self, model_class: str) -> None:
        self.model_class = model_class
        super().__init__(
            f"Watchlight refused a model request to the model class {model_class} in a governed "
            f"run: its requests do not go through a provider SDK Watchlight wraps, and it is not "
            f"in the plugin's allowed_model_classes. The request was not sent."
        )


# ─── Which models are gated ──────────────────────────────────────────


def _class_name(obj: Any) -> str:
    cls = type(obj)
    return f"{cls.__module__}:{cls.__qualname__}"


def _public_class(path: str) -> Optional[type]:
    """The class a public ``module:qualname`` name resolves to, read from an
    already imported module (a model of that class has imported it), or
    ``None`` when it is not imported or does not resolve to a class."""
    module_name, _, qualname = path.partition(":")
    obj: Any = sys.modules.get(module_name)
    if obj is None:
        return None
    try:
        for part in qualname.split("."):
            obj = getattr(obj, part)
    except AttributeError:
        return None
    return obj if isinstance(obj, type) else None


def _matches(model: Any, path: str) -> bool:
    """Is ``model`` exactly of the class the public name ``path`` names? A
    subclass does not match."""
    cls = _public_class(path)
    return cls is not None and type(model) is cls


def _gated_sdk(model: Any) -> Optional[str]:
    """The SDK of ``model``'s class in :data:`SDK_GATED_MODEL_CLASSES`, or
    ``None``."""
    for path, sdk in SDK_GATED_MODEL_CLASSES.items():
        if _matches(model, path):
            return sdk
    return None


def _is_transparent_wrapper(model: Any) -> bool:
    return any(_matches(model, path) for path in _TRANSPARENT_WRAPPERS)


def model_class_names(classes: Optional[Iterable[Any]]) -> FrozenSet[str]:
    """Validate ``allowed_model_classes=``: ``module:qualname`` strings (or
    classes). Raises ``ValueError`` for anything else."""
    if classes is None:
        return frozenset()
    if isinstance(classes, (str, bytes)) or not isinstance(classes, Iterable):
        raise ValueError(
            "allowed_model_classes must be a list of 'module:qualname' names or model classes"
        )
    out: Set[str] = set()
    for entry in classes:
        if isinstance(entry, type):
            entry = f"{entry.__module__}:{entry.__qualname__}"
        if not isinstance(entry, str) or not _CLASS_NAME.match(entry) or "<" in entry:
            raise ValueError(
                f"allowed_model_classes entry {entry!r} is not a 'module:qualname' name or a class"
            )
        out.add(entry)
    return frozenset(out)


def _no_instance_overrides(obj: Any) -> bool:
    """``True`` when no method of ``obj``'s class is replaced on ``obj``."""
    try:
        own = vars(obj)
    except TypeError:
        return True  # no instance dict, nothing replaced on the instance
    cls = type(obj)
    for name in own:
        static = inspect.getattr_static(cls, name, None)
        if inspect.isfunction(static) or isinstance(static, (staticmethod, classmethod)):
            return False
    return True


_MISSING = object()
_UNTAMPERED_DEPTH = 8


def _shadows(cls: type, name: str) -> Any:
    """What instance attribute ``name`` shadows on ``cls``: ``_MISSING``
    when it shadows nothing, else the class attribute."""
    return inspect.getattr_static(cls, name, _MISSING)


def _same(a: Any, b: Any, depth: int = 0, seen: Optional[Set[Tuple[int, int]]] = None) -> bool:
    """Is ``a`` (found on an SDK client) what the SDK itself would have put
    there (``b``, built fresh)? Compared by structure: types, bound
    methods' functions and receivers, functions' code and closures, and
    every instance attribute, where a cached resource is compared with one
    the SDK builds fresh and an instance attribute that shadows a callable
    or descriptor of the class is a replacement."""
    if a is b:
        return True
    if depth > _UNTAMPERED_DEPTH or type(a) is not type(b):
        return False
    seen = set() if seen is None else seen
    key = (id(a), id(b))
    if key in seen:
        return True  # already being compared further up
    seen.add(key)
    if inspect.ismethod(a):
        return a.__func__ is b.__func__ and _same(a.__self__, b.__self__, depth + 1, seen)
    if inspect.isfunction(a):
        cells_a, cells_b = a.__closure__ or (), b.__closure__ or ()
        return (
            a.__code__ is b.__code__
            and len(cells_a) == len(cells_b)
            and all(
                _same(x.cell_contents, y.cell_contents, depth + 1, seen)
                for x, y in zip(cells_a, cells_b)
            )
        )
    try:
        own_a, own_b = vars(a), vars(b)
    except TypeError:
        try:
            return bool(a == b)
        except Exception:  # noqa: BLE001 - not comparable: not the same
            return False
    cls = type(a)
    for name in set(own_a) | set(own_b):
        static = _shadows(cls, name)
        if isinstance(static, functools.cached_property):
            if name not in own_a:
                continue  # not built yet: built by the SDK when used
            fresh = own_b[name] if name in own_b else static.func(b)
            if not _same(own_a[name], fresh, depth + 1, seen):
                return False
        elif static is not _MISSING and (callable(static) or hasattr(static, "__get__")):
            return False  # a method or descriptor replaced on the instance
        elif name not in own_a or name not in own_b:
            return False
        elif not _same(own_a[name], own_b[name], depth + 1, seen):
            return False
    return True


_PLAIN_CONFIG = (str, bytes, int, float, bool, type(None))


def _declared_type(cls: type, name: str) -> Optional[type]:
    """The class ``cls`` (or a base) declares for instance attribute
    ``name`` in its annotations, when it is a plain class name."""
    import sys

    for klass in cls.__mro__:
        annotation = vars(klass).get("__annotations__", {}).get(name)
        if annotation is None:
            continue
        if isinstance(annotation, type):
            return annotation
        if isinstance(annotation, str):
            found = vars(sys.modules.get(klass.__module__, object())).get(annotation.strip())
            return found if isinstance(found, type) else None
        return None
    return None


def _stainless_untampered(
    client: Any, resource_bases: Tuple[type, ...], package: str
) -> bool:
    """No method or descriptor of the client's class is replaced on the
    client, and every resource it has cached is the one the SDK builds.

    A cached value that is an SDK resource (an instance of the SDK's own
    ``SyncAPIResource``/``AsyncAPIResource``, or of another class defined in
    the SDK package, such as the client's ``with_raw_response`` view) is
    compared with one the SDK builds fresh. Any other cached value must be plain configuration (a
    string, number, boolean or ``None``, such as a Vertex client's
    ``region``); its getter is never re-run, because a configuration getter
    may raise or read the environment."""
    cls = type(client)
    for name, value in vars(client).items():
        static = _shadows(cls, name)
        if static is _MISSING:
            # Set in the constructor. A resource the class declares (as the
            # Vertex and Bedrock clients do with ``messages``) must be the
            # declared class, built on this client; anything else is client
            # configuration (key, base URL, HTTP client, ...).
            declared = _declared_type(cls, name)
            if declared is not None and issubclass(declared, resource_bases):
                if type(value) is not declared:
                    return False
                try:
                    fresh = declared(client)
                except Exception:  # noqa: BLE001 - cannot rebuild: not known
                    return False
                if not _same(value, fresh):
                    return False
            elif isinstance(value, resource_bases):
                return False  # a resource where the class declares none
            continue
        if isinstance(static, functools.cached_property):
            if isinstance(value, resource_bases) or str(
                getattr(type(value), "__module__", "")
            ).startswith(package + "."):
                try:
                    fresh = static.func(client)
                except Exception:  # noqa: BLE001 - cannot rebuild: not known
                    return False
                if not _same(value, fresh):
                    return False
            elif type(value) not in _PLAIN_CONFIG:  # exact types: a subclass can carry methods
                return False
        elif callable(static) or hasattr(static, "__get__"):
            return False
    return True


def _genai_untampered(obj: Any, api: Any, depth: int = 0) -> bool:
    """A ``google-genai`` client object: nothing of its class replaced on
    it, and every object it holds is ``google-genai``'s own, bound to
    ``api``."""
    if depth > _UNTAMPERED_DEPTH:
        return False
    cls = type(obj)
    for name, value in vars(obj).items():
        static = _shadows(cls, name)
        if static is not _MISSING and (callable(static) or hasattr(static, "__get__")):
            return False
        if value is api or value is None or isinstance(value, (str, bytes, int, float, bool)):
            continue
        if not type(value).__module__.startswith("google.genai."):
            return False
        if getattr(value, "_api_client", api) is not api:
            return False
        if not _genai_untampered(value, api, depth + 1):
            return False
    return True


def _sdk_client_classes(module: Any, base: Any) -> FrozenSet[type]:
    """The client classes an SDK exports at its top level."""
    out = set()
    for name in dir(module):
        if name.startswith("_"):
            continue
        value = getattr(module, name, None)
        if isinstance(value, type) and issubclass(value, base.BaseClient):
            out.add(value)
    return frozenset(out)


def _client_wrapped(model: Any, sdk: str) -> bool:
    """Does ``model``'s client send through the SDK method the gate wraps?
    The client must be of a class the SDK itself exports, with no method or
    descriptor of its class replaced on the instance, and every resource it
    has cached must be the SDK's own (for ``google-genai``: every object the
    client holds is ``google-genai``'s, bound to its API client)."""
    try:
        if sdk in ("openai", "anthropic"):
            if sdk == "openai":
                import openai as module
                from openai import _base_client as base
                from openai import _resource as resource
            else:
                import anthropic as module
                from anthropic import _base_client as base
                from anthropic import _resource as resource
            client = model.client
            if type(client) not in _sdk_client_classes(module, base):
                return False
            if not _stainless_untampered(
                client, (resource.SyncAPIResource, resource.AsyncAPIResource), sdk
            ):
                return False
            if isinstance(client, base.AsyncAPIClient):
                return type(client).request is base.AsyncAPIClient.request
            if isinstance(client, base.SyncAPIClient):
                return type(client).request is base.SyncAPIClient.request
            return False
        from google.genai import _api_client
        from google.genai import client as genai_client

        client = model.client
        if type(client) is not genai_client.Client:
            return False
        api = client._api_client
        if type(api) is not _api_client.BaseApiClient:
            return False
        return _no_instance_overrides(api) and _genai_untampered(client, api)
    except Exception:  # noqa: BLE001 - unreadable: not known
        return False


def sdk_gated(model: Any, _depth: int = 0) -> bool:
    """Do all of ``model``'s requests go through a provider SDK the gate
    wraps? Anything that cannot be read is ``False``."""
    if _depth > _MAX_DEPTH or model is None:
        return False
    if not _no_instance_overrides(model):
        return False
    sdk = _gated_sdk(model)
    if sdk is not None:
        return _client_wrapped(model, sdk)
    if _matches(model, _FALLBACK):
        models = list(getattr(model, "models", None) or ())
        return bool(models) and all(sdk_gated(m, _depth + 1) for m in models)
    if _is_transparent_wrapper(model):
        return sdk_gated(getattr(model, "wrapped", None), _depth + 1)
    return False


# ─── The request check ───────────────────────────────────────────────


def _context() -> Tuple[bool, Optional[FrozenSet[str]]]:
    """``(governed, allowed)``: ``allowed`` is the allow-list of the run
    marked in this context, or ``None`` outside any marked run."""
    from .instrumentation import _current_handle

    allowed = _ALLOWED.get()
    if allowed is not None:
        return True, allowed
    if _current_handle.get() is not None or provider_sdk_gate.current_run() is not None:
        return True, frozenset()
    return provider_sdk_gate.live(), None


def _native_tools(params: Any) -> Optional[List[Any]]:
    """The native tools of a request, or ``None`` when unreadable."""
    try:
        return list(params.native_tools or ())
    except Exception:  # noqa: BLE001 - unreadable: fail closed
        return None


def _unsafe_settings(*sources: Any) -> Optional[List[str]]:
    """The setting keys outside :data:`PLAIN_CHAT_SETTINGS`, or ``None``
    when a source cannot be read."""
    out: List[str] = []
    for settings in sources:
        if settings is None:
            continue
        if not isinstance(settings, Mapping):
            return None
        out.extend(
            str(k)
            for k, v in settings.items()
            if k not in PLAIN_CHAT_SETTINGS or not _plain_value(k, v)
        )
    return sorted(set(out))


def _literal_values(alias_name: str, fallback: Tuple[str, ...]) -> FrozenSet[Any]:
    try:
        from typing import get_args

        from pydantic_ai import settings as pydantic_settings

        values = frozenset(get_args(getattr(pydantic_settings, alias_name)))
        return values or frozenset(fallback)
    except Exception:  # noqa: BLE001 - the documented values
        return frozenset(fallback)


def _plain_value(key: str, value: Any) -> bool:
    """Is ``value`` a plain-chat value for setting ``key``? ``thinking``,
    ``cache`` and ``service_tier`` take only their documented scalar values
    (a ``cache`` configuration object is refused)."""
    if key == "thinking":
        return isinstance(value, bool) or (
            isinstance(value, str)
            and value
            in _literal_values("ThinkingEffort", ("minimal", "low", "medium", "high", "xhigh", "max"))
        )
    if key == "cache":
        return isinstance(value, bool) or (
            isinstance(value, str) and value in _literal_values("CacheRetention", ("5m", "30m", "1h"))
        )
    if key == "service_tier":
        return isinstance(value, str) and value in _literal_values(
            "ServiceTier", ("auto", "default", "flex", "priority")
        )
    return True


def _tool_label(tool: Any) -> str:
    return str(getattr(tool, "kind", None) or type(tool).__name__)


def _count_denied() -> None:
    from .instrumentation import _current_handle

    handle = _current_handle.get() or provider_sdk_gate.current_run()
    plugin = getattr(handle, "_plugin", None)
    if plugin is not None and isinstance(getattr(plugin, "last_actions_denied", None), int):
        plugin.last_actions_denied += 1


def _refuse(error: WatchlightError, model_class: str, why: str) -> None:
    logger.warning(
        "[REFUSE-MODEL-REQUEST] a model request to %s was refused (%s); the request was not sent",
        model_class,
        why,
    )
    _count_denied()
    raise error


def check_request(model: Any, model_settings: Any, params: Any) -> None:
    """Refuse a governed model request the SDK gate would not see, before
    the model is called. See the module docstring for the rules."""
    governed, allowed = _context()
    if not governed:
        return
    name = _class_name(model)
    if _is_transparent_wrapper(model) and _no_instance_overrides(model):
        return  # each model it calls is checked when called
    if _gated_sdk(model) is not None and sdk_gated(model):
        return  # the SDK gate decides the body it sends
    if allowed is not None and name not in allowed:
        _refuse(UnknownModelClassRefused(name), name, "unknown_model_class")
    tools = _native_tools(params)
    unsafe = _unsafe_settings(model_settings, getattr(model, "settings", None))
    if tools == [] and unsafe == [] and _no_instance_overrides(model):
        return  # plain chat
    labels = [_tool_label(t) for t in tools or ()]
    _refuse(
        NativeToolModelRefused(name, labels, unsafe or ()),
        name,
        "hosted_tool_capable_request_to_ungated_model",
    )


def _request_args(args: tuple, kwargs: dict) -> Tuple[Any, Any]:
    # request(self, messages, model_settings, model_request_parameters)
    settings = kwargs.get("model_settings", args[1] if len(args) > 1 else None)
    params = kwargs.get("model_request_parameters", args[2] if len(args) > 2 else None)
    return settings, params


def _wrap_method(original: Any) -> Any:
    if inspect.iscoroutinefunction(original):

        @functools.wraps(original)
        async def request(self: Any, *args: Any, **kwargs: Any) -> Any:
            check_request(self, *_request_args(args, kwargs))
            return await original(self, *args, **kwargs)

        wrapped: Any = request
    else:
        # An async context manager (``request_stream``) or anything else:
        # checked when called, before it is entered.
        @functools.wraps(original)
        def request_stream(self: Any, *args: Any, **kwargs: Any) -> Any:
            check_request(self, *_request_args(args, kwargs))
            return original(self, *args, **kwargs)

        wrapped = request_stream
    setattr(wrapped, _MARK, True)
    return wrapped


def _graph_check(model: Any, kwargs: dict) -> None:
    ctx = kwargs.get("request_context")
    check_request(
        model,
        getattr(ctx, "model_settings", None),
        getattr(ctx, "model_request_parameters", None),
    )


def _wrap_model_request(original: Any) -> Any:
    @functools.wraps(original)
    async def model_request(model: Any, *args: Any, **kwargs: Any) -> Any:
        _graph_check(model, kwargs)
        return await original(model, *args, **kwargs)

    setattr(model_request, _MARK, True)
    return model_request


def _wrap_model_request_stream(original: Any) -> Any:
    @functools.wraps(original)
    def model_request_stream(model: Any, *args: Any, **kwargs: Any) -> Any:
        _graph_check(model, kwargs)
        return original(model, *args, **kwargs)

    setattr(model_request_stream, _MARK, True)
    return model_request_stream


def _all_model_classes(base: type) -> List[type]:
    out: List[type] = [base]
    seen = {base}
    stack = list(type.__subclasses__(base))
    while stack:
        cls = stack.pop()
        if cls in seen:
            continue
        seen.add(cls)
        out.append(cls)
        stack.extend(type.__subclasses__(cls))
    return out


def _wrap_class(cls: type) -> None:
    """Wrap the request methods ``cls`` defines itself. A method this module
    wrapped before and finds replaced is left as it is: :func:`intact`
    reports it."""
    for name in _MODEL_METHODS:
        current = cls.__dict__.get(name)
        if current is None or getattr(current, _MARK, False):
            continue
        if (cls, name) in _wrapped_methods:
            continue  # replaced after it was wrapped: not intact
        if isinstance(current, (staticmethod, classmethod)) or not callable(current):
            continue  # not an instance method: checked by intact()
        setattr(cls, name, _wrap_method(current))
        _wrapped_methods.add((cls, name))


def _install_subclass_hook(model_base: type) -> None:
    previous = model_base.__dict__.get("__init_subclass__")
    if getattr(previous, _MARK, False) or getattr(
        getattr(previous, "__func__", None), _MARK, False
    ):
        return

    def __init_subclass__(cls: type, **kwargs: Any) -> None:
        if isinstance(previous, classmethod):
            previous.__func__(cls, **kwargs)
        else:
            super(model_base, cls).__init_subclass__(**kwargs)
        with _install_lock:
            _wrap_class(cls)

    setattr(__init_subclass__, _MARK, True)
    model_base.__init_subclass__ = classmethod(__init_subclass__)  # type: ignore[assignment]


def install() -> None:
    """Install the checks, once per process: wrap ``request`` and
    ``request_stream`` on every ``Model`` class (and on each class defined
    later), and Pydantic AI's innermost agent-graph helpers. A wrap replaced
    afterwards stays replaced and :func:`intact` reports it. Also installs
    the provider SDK gate's wraps. Never uninstalled: outside a governed
    context the checks change nothing.

    Raises :class:`~watchlight_core.GovernanceUnavailable` when a method or
    helper to wrap does not exist in the installed Pydantic AI."""
    global _installed
    provider_sdk_gate.install()
    with _install_lock:
        if _installed:
            return
        from pydantic_ai import _agent_graph
        from pydantic_ai.models import Model

        missing = [n for n in _GRAPH_HELPERS if not callable(getattr(_agent_graph, n, None))]
        missing += [f"Model.{n}" for n in _MODEL_METHODS if not callable(Model.__dict__.get(n))]
        if missing:
            raise GovernanceUnavailable(
                "Watchlight cannot check the model requests of this Pydantic AI version: "
                f"{', '.join(missing)} not found. Install a Pydantic AI version this plugin "
                "supports; until then no governed run starts."
            )
        _install_subclass_hook(Model)
        for cls in _all_model_classes(Model):
            _wrap_class(cls)
        for name, make in (
            ("model_request", _wrap_model_request),
            ("model_request_stream", _wrap_model_request_stream),
        ):
            current = getattr(_agent_graph, name)
            if not getattr(current, _MARK, False):
                setattr(_agent_graph, name, make(current))
        _installed = True


def intact() -> bool:
    """Is every check in place? Wraps any request method defined since the
    last look; a method that was wrapped and has been replaced, or a request
    method that cannot be wrapped, is not intact."""
    try:
        from pydantic_ai import _agent_graph
        from pydantic_ai.models import Model
    except Exception:  # noqa: BLE001 - not importable: not intact
        return False
    if not all(getattr(getattr(_agent_graph, n, None), _MARK, False) is True for n in _GRAPH_HELPERS):
        return False
    with _install_lock:
        hook = Model.__dict__.get("__init_subclass__")
        if not getattr(getattr(hook, "__func__", None), _MARK, False):
            return False
        for cls in _all_model_classes(Model):
            _wrap_class(cls)
            for name in _MODEL_METHODS:
                current = cls.__dict__.get(name)
                if current is not None and not getattr(current, _MARK, False):
                    return False
    return True


# ─── Marking a run ───────────────────────────────────────────────────


@dataclass
class GateRun:
    """What :func:`attach` returns; pass it to :func:`detach`."""

    sdk: provider_sdk_gate.RunAttachment
    token: Any = field(repr=False)
    open: bool = True


def attach(
    plugin: Any,
    handle: Any,
    *,
    run_loop: Optional[asyncio.AbstractEventLoop] = None,
    registered_mcp_servers: Any = None,
) -> GateRun:
    """Mark the current context as the governed run ``handle`` for the
    provider SDK gate and the model-request check, and count it as live.
    Raises :class:`~watchlight_core.GovernanceUnavailable` when a check
    (this module's or the SDK gate's) is not in place: the run is refused."""
    try:
        install()
    except GovernanceUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - not installable: refuse the run
        raise GovernanceUnavailable(
            "the Watchlight Pydantic AI model-request check could not be installed; "
            "refusing the run"
        ) from exc
    if not intact():
        raise GovernanceUnavailable(
            "a Watchlight Pydantic AI model-request check was replaced; refusing the run"
        )
    allowed = frozenset(getattr(plugin, "allowed_model_classes", None) or ())
    probe_servers = _PROBE_SERVERS.get()
    servers: Optional[Mapping[str, str]] = (
        registered_mcp_servers
        if registered_mcp_servers is not None
        else probe_servers
        if probe_servers is not None
        else getattr(plugin, "registered_mcp_servers", None)
    )
    sdk = provider_sdk_gate.attach_run(handle, run_loop=run_loop, registered_mcp_servers=servers)
    return GateRun(sdk, _ALLOWED.set(allowed))


def detach(run: Optional[GateRun]) -> None:
    """End a run marked by :func:`attach`. Idempotent; ``None`` is a no-op.
    A task that still carries the mark keeps the run's model-class rules."""
    if run is None or not run.open:
        return
    run.open = False
    provider_sdk_gate.detach_run(run.sdk)
    try:
        _ALLOWED.reset(run.token)
    except (ValueError, RuntimeError):  # reset from another context
        pass
