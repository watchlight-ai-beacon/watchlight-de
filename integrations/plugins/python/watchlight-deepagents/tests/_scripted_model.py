"""A scripted chat model for tests that build a real deep agent graph.

Imported only by tests that have already checked ``deepagents`` (and so
``langchain_core``) is installed. A class defined inside a test function
cannot be named in ``allowed_model_classes`` (``module:ClassName``), so the
shared one lives here at module level.
"""

from __future__ import annotations

from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

#: What a test module sets as ``SCRIPTED_MODEL_CLASSES`` for the
#: ``plugin`` fixture to allow :class:`ScriptedChatModel`.
SCRIPTED_CHAT_MODEL = f"{__name__}:ScriptedChatModel"


class ScriptedChatModel(GenericFakeChatModel):
    """In-process stand-in for a chat model (tests only): replays scripted
    turns, binds no tools and makes no request."""

    model_name: str = "scripted-local-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self
