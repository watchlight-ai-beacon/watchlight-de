"""Govern a LangGraph agent in-process, with zero infrastructure.

    from watchlight.langgraph import governed_plugin

    plugin = governed_plugin("watchlight.policy.json")
    async with await plugin.start_run("research-agent") as handle:
        # Declare the run's objective before the run's first call.
        handle.callback_handler(declared_intent_objective="Collect the Q3 filings")
        if not await handle.authorize_action("read", "tool/web_search"):
            raise PermissionError("denied before it executed")
        ...  # run the tool

The returned object is a standard ``WatchlightLangGraphPlugin`` wired to the
in-process engine (local Cedar policies, local value-free audit). Set
``WATCHLIGHT_APDP_URL`` to a networked policy service and the same code runs
against a remote APDP.

Declare the run's objective (one sentence that says what the run is for)
before the run's first call, as above. Declared later, ``callback_handler``
raises ``watchlight_core.WatchlightContractError``. Requires
``watchlight-langgraph`` 0.7.0 or later.

Requires the LangGraph extra: ``pip install 'watchlight[langgraph]>=0.15.1'``.
"""

from __future__ import annotations

from typing import Any, Optional

from ..inprocess import Policies
from ._contract import FrameworkIntegration, build_governed_plugin

INTEGRATION = FrameworkIntegration(
    name="langgraph",
    extra="langgraph",
    display_name="LangGraph",
    plugin_module="watchlight_langgraph",
    plugin_class="WatchlightLangGraphPlugin",
)


def governed_plugin(
    policies: Policies = None,
    *,
    audit_path: Optional[str] = ".watchlight/audit.jsonl",
    **plugin_kwargs: Any,
) -> Any:
    """Return a governed ``WatchlightLangGraphPlugin``.

    **What this path can express.** The intent (the ``action``), the resource
    and Cedar ``context`` — each a per-call term, supplied on the run handle::

        async with await plugin.start_run("research-agent") as handle:
            ok = await handle.authorize_action(
                "read", "tool/web_search",
                context={"caller": user_id, "owner": record_owner},
            )

    A policy whose verdict depends on ``context.*`` is therefore satisfiable
    through this plugin. (``tenant_id`` is the plugin's own and always wins over
    a value passed here.)

    **The acting subject: also per call, on the handle.** Pass ``principal`` to
    name the person or tenant a call is made FOR::

        await handle.authorize_action(
            "read", "tool/read_ticket", principal=principals.user(user_id),
        )

    Omitted, the subject defaults to the agent that runs — ``Agent::"<agent
    uuid>"`` — so an existing call is unchanged. Requires
    ``watchlight-agent-sdk`` 0.7.0 or later.

    **Name the entity type.** ``principal``, ``resource`` and the action reach
    the engine exactly as given, and the engine parses each one strictly. A
    typed reference such as ``User::"u-1"`` discriminates: a policy naming a
    different type with the same id does not match it. Build it with
    :mod:`watchlight.principals`, which escapes a quote, an apostrophe or a
    backslash in the id and refuses an id with a character the engine cannot
    read; an unescaped quote makes the request invalid. A BARE principal is read as
    a ``User`` and never matches a policy of another type, so write the type to
    name an agent, a group or a role.

    ``watchlight_langgraph.governance.governed_tool_call(handle, tool_name,
    intent=..., context=...)`` carries the same per-call ``context`` into a tool node, and
    the same limit applies to it.

    **Declare the run's objective before the run's first call.** The
    objective is one sentence that says what the run is for. Build the
    callback handler with it on the first line of the ``async with`` block::

        async with await plugin.start_run("research-agent") as handle:
            handle.callback_handler(declared_intent_objective="Collect the Q3 filings")
            ok = await handle.authorize_action("read", "tool/web_search")

    The run's first call writes its one start record, ``execution_started``,
    and that record carries the objective. Declared after the first call, the
    handler raises, and nothing is recorded::

        watchlight_core.errors.WatchlightContractError: the run's
        execution_started was already written; declare the run's objective
        before the run's first call

    A second, different objective raises ``WatchlightContractError`` too, and
    so does an objective that is not a non-empty string (``""``, whitespace
    only, a dict, a number; from ``watchlight-langgraph`` 0.7.1). With no
    objective declared (``None``), the run has none: none is guessed from the
    graph's input. Requires ``watchlight-langgraph`` 0.7.0 or later.

    :param policies: local Cedar policies — a path to a JSON policy file or an
        in-memory list of ``{"name", "code"}`` objects. ``None`` → fail-closed.
    :param audit_path: the local audit file (value-free). ``None`` disables it.
        Every ``handle.authorize_action`` writes one decision record to it — the
        record ``Watchlight.authorize`` writes, plus the run's ``execution_id``
        — next to the run's lifecycle lines.
    :param plugin_kwargs: forwarded to ``WatchlightLangGraphPlugin`` (e.g.
        ``tenant_id``, ``log_decisions``) — except ``audit_sink``,
        ``audit_sink_batch`` and ``audit_sink_interval``, which configure the
        audit trail exactly as they do on ``Watchlight`` and are never
        forwarded.
    """
    return build_governed_plugin(
        INTEGRATION, policies, audit_path=audit_path, plugin_kwargs=plugin_kwargs
    )


# The public home of this factory is ``watchlight.langgraph``, where it has
# always lived: its repr, pickle and ``inspect.getmodule`` name it there.
# (A traceback shows the file the code is in, this one.)
governed_plugin.__module__ = "watchlight.langgraph"
