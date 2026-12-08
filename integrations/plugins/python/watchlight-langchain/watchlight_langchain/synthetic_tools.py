"""The synthetic ``watchlight.declare_intent`` tool (greenfield mode).

The model sees it as ``watchlight_declare_intent``
(``DECLARE_INTENT_PROVIDER_TOOL_NAME``): Anthropic and OpenAI accept a
tool name only when it matches ``^[a-zA-Z0-9_-]{1,64}$``, and the dotted
canonical name does not. The gate recognises the tool by its instance,
never by its name.

Bridges the framework-agnostic contract in ``watchlight_core`` into a
LangChain ``StructuredTool`` that the gate middleware contributes through
its ``tools`` attribute. Brownfield mode (the default) adds nothing.

The tool closes over a handle getter, not a handle: the run does not exist
when the agent is built. The gate middleware sets the handle only around
the call of this exact tool instance, so the tool acts for that call's run
and no other. It is never authorized itself (the declare-intent carve-out),
and it can only narrow: it sets an objective and a category on the run,
while the run's goal (``goal_id``) is set in code when the run opens and no
argument of the tool can change it. The server derives the categories the
goal allows and refuses an action whose declared intent is outside them.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from watchlight_core import (
    DECLARE_INTENT_PROVIDER_TOOL_NAME,
    DECLARE_INTENT_TOOL_DESCRIPTION,
    handle_declare_intent_call,
    should_inject_synthetic_tool,
)


def build_declare_intent_tool(
    *, mode: Optional[str], handle_getter: Callable[[], Any]
) -> List[Any]:
    """Empty in brownfield; in greenfield, the one ``declare_intent`` tool."""
    if not should_inject_synthetic_tool(mode):
        return []
    from langchain_core.tools import StructuredTool

    def declare_intent(
        objective: str, category: str, justification: Optional[str] = None
    ) -> Dict[str, Any]:
        """Declare the goal of this session (see the tool description)."""
        handle = handle_getter()
        if handle is None:
            return {"status": "rejected", "reason": "no governed run for this call"}
        return handle_declare_intent_call(
            handle,
            {"objective": objective, "category": category, "justification": justification},
        )

    async def adeclare_intent(
        objective: str, category: str, justification: Optional[str] = None
    ) -> Dict[str, Any]:
        return declare_intent(objective, category, justification)

    return [
        StructuredTool.from_function(
            func=declare_intent,
            coroutine=adeclare_intent,
            name=DECLARE_INTENT_PROVIDER_TOOL_NAME,
            description=DECLARE_INTENT_TOOL_DESCRIPTION,
            infer_schema=True,
        )
    ]


__all__ = ["build_declare_intent_tool"]
