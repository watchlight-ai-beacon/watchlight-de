"""The graph-state schema that carries the Watchlight run token.

Written without ``from __future__ import annotations``: LangGraph resolves a
TypedDict's annotations with ``get_type_hints``, which needs the real
``Annotated`` / ``NotRequired`` objects in this module's globals.
"""

from typing import Annotated

from langchain.agents.middleware.types import AgentState, PrivateStateAttr
from typing_extensions import NotRequired


class WatchlightRunState(AgentState):  # type: ignore[misc]
    """``AgentState`` plus the private ``wl_run_token`` key.

    ``PrivateStateAttr`` omits the key from the graph's input and output
    schema: a caller cannot name a run through ``ainvoke`` input, and a
    run's token never leaves in its result.
    """

    wl_run_token: NotRequired[Annotated[str, PrivateStateAttr]]
