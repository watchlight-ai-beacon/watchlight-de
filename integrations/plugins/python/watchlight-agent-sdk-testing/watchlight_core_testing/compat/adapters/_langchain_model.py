"""The scripted LangChain chat model the LangChain adapter uses.

This module imports LangChain when it is imported; the adapter imports it
only in ``build``. The class must live at module level, because the
plugin allows a model class by its ``module:ClassName`` path.
"""

from __future__ import annotations

from typing import Any, List, Optional

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatResult

#: The path the plugin's ``allowed_model_classes`` names.
MODEL_CLASS_PATH = f"{__name__}:ScriptedChatModel"


class ScriptedChatModel(GenericFakeChatModel):
    """Replays scripted turns, one per call, and binds no tools.

    Before each turn it waits for the adapter's conductor to release it,
    so the adapter runs the agent one step at a time. It never calls a
    real model."""

    #: Which agent's script this model plays (``"root"`` or ``"child"``).
    script_name: str = "root"
    #: The adapter's conductor; set by the adapter.
    conductor: Any = None
    #: Always answer in one piece, so every turn goes through ``_agenerate``.
    disable_streaming: bool = True

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ScriptedChatModel":
        return self

    async def _agenerate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self.conductor is None:
            raise RuntimeError("ScriptedChatModel has no conductor; the adapter sets one")
        await self.conductor.arrive(self.script_name, messages)
        return self._generate(messages, stop=stop, **kwargs)


def turns(name: str, calls: Any, final_answer: str) -> Any:
    """An iterator of AI messages: one tool call per scripted call, then
    the final answer. Call ids carry ``name``, so the two agents' ids never
    collide."""
    out = [
        AIMessage(content="", tool_calls=[{"name": call.tool, "args": dict(call.args), "id": f"{name}-call-{i}"}])
        for i, call in enumerate(calls)
    ]
    out.append(AIMessage(content=final_answer))
    return iter(out)
