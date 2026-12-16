"""Watchlight governance for LangChain v1 ``create_agent`` agents.

::

    from watchlight_core import InProcessClient
    from watchlight_langchain import WatchlightLangChainPlugin, create_governed_agent

    plugin = WatchlightLangChainPlugin(governance=InProcessClient(POLICIES))
    agent = create_governed_agent(model, tools, agent_slug="research-agent", plugin=plugin)
    result = await agent.ainvoke({"messages": [...]})

Every invocation opens one governed run before the model loop starts and
closes it on every exit. Every tool call is decided before it runs, every
model call is checked before its provider request is sent, and tool starts
or tool-binding model calls no governed agent authorized are refused while a
run is live. Async only.
"""

from watchlight_core import (
    AgentNotRegistered,
    GovernanceUnavailable,
    NestedRunEscapedError,
    SidecarRunActive,
)
from watchlight_core.langchain_tool_backstop import (
    OtherPluginGoverns,
    UngovernedModelCall,
    UngovernedToolCall,
    direct_model_use,
)

from ._lifecycle import STATE_TOKEN_KEY, PausedRunExpired, RunNotOpen
from .factory import create_governed_agent
from .middleware import (
    APPROVAL_MESSAGE,
    REFUSED_MESSAGE,
    SUBAGENT_APPROVAL,
    SUBAGENT_DID_NOT_COMPLETE,
    SUBAGENT_INTERRUPTED,
    SUBAGENT_NOT_STARTED,
    root_run,
)
from .plugin import BackendNotConfigured, RunHandle, WatchlightLangChainPlugin
from .state_adapter import state_from_langchain_plugin
from .subagents import SUBAGENT_NO_TEXT, SUBAGENT_REQUEST_MAX_BYTES, create_governed_subagent
from .traces import (
    SOURCE_TAG,
    URI_SCHEME,
    dropped_event_counts,
    translate_langchain_event,
    translate_langchain_events,
)

__all__ = [
    "WatchlightLangChainPlugin",
    "RunHandle",
    "create_governed_agent",
    "create_governed_subagent",
    "root_run",
    "direct_model_use",
    "AgentNotRegistered",
    "BackendNotConfigured",
    "GovernanceUnavailable",
    "NestedRunEscapedError",
    "OtherPluginGoverns",
    "PausedRunExpired",
    "RunNotOpen",
    "SidecarRunActive",
    "UngovernedModelCall",
    "UngovernedToolCall",
    "APPROVAL_MESSAGE",
    "REFUSED_MESSAGE",
    "SUBAGENT_APPROVAL",
    "SUBAGENT_DID_NOT_COMPLETE",
    "SUBAGENT_INTERRUPTED",
    "SUBAGENT_NOT_STARTED",
    "SUBAGENT_NO_TEXT",
    "SUBAGENT_REQUEST_MAX_BYTES",
    "STATE_TOKEN_KEY",
    "SOURCE_TAG",
    "URI_SCHEME",
    "dropped_event_counts",
    "state_from_langchain_plugin",
    "translate_langchain_event",
    "translate_langchain_events",
]

__version__ = "0.2.2"
