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

from typing import Any, Optional  # noqa: F401  (kept: names this module has always exposed)

from .inprocess import Policies, _select_backend_kwargs  # noqa: F401  (kept, as above)

# The implementation lives in ``watchlight.integrations.langgraph``, on the
# framework-integration contract; this module is its stable public name.
from .integrations.langgraph import governed_plugin
