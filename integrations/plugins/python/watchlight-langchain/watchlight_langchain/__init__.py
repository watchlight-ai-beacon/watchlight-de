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
from .middleware import APPROVAL_MESSAGE, REFUSED_MESSAGE, root_run
from .plugin import RunHandle, WatchlightLangChainPlugin
from .state_adapter import state_from_langchain_plugin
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
    "root_run",
    "direct_model_use",
    "AgentNotRegistered",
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
    "STATE_TOKEN_KEY",
    "SOURCE_TAG",
    "URI_SCHEME",
    "dropped_event_counts",
    "state_from_langchain_plugin",
    "translate_langchain_event",
    "translate_langchain_events",
]

__version__ = "0.1.0"
