"""The LangChain adapter: the scenario through ``watchlight-langchain``.

Install it with the extra::

    pip install "watchlight-agent-sdk-testing[compat-langchain]"

It builds the scenario's agents with ``create_governed_agent`` and
``create_governed_subagent`` on a scripted chat model (no real model call)
and runs them one step at a time: the scripted model waits before each
turn until the adapter releases it. LangChain and the plugin are imported
in :meth:`LangChainAdapter.build`, never when this module is imported.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

from ..adapter import StepOutcome
from ..compare import GOVERNANCE_UNAVAILABLE
from ..scenario import (
    CHILD_AGENT,
    CHILD_SCOPE,
    CHILD_TOOLS,
    ROOT_AGENT,
    ROOT_TOOLS,
    SPAWN_TOOL,
    Script,
    Step,
    StepKind,
)

__all__ = ["LangChainAdapter"]

#: One model turn waiting to be released: (agent, its messages, the latch).
Arrival = Tuple[str, List[Any], "asyncio.Future[None]"]


class _Conductor:
    """Holds each scripted model turn until the adapter releases it."""

    def __init__(self) -> None:
        self._arrivals: "asyncio.Queue[Arrival]" = asyncio.Queue()
        #: Once set, turns run without waiting (the end of the run).
        self.free = False
        #: Model calls so far, by agent.
        self.turns: Counter = Counter()

    async def arrive(self, name: str, messages: List[Any]) -> None:
        self.turns[name] += 1
        if self.free:
            return
        latch: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
        await self._arrivals.put((name, list(messages), latch))
        await latch

    async def next(self) -> Arrival:
        return await self._arrivals.get()


def _release(arrival: Optional[Arrival]) -> None:
    if arrival is not None and not arrival[2].done():
        arrival[2].set_result(None)


def _tool_reply(messages: List[Any], tool: Optional[str]) -> Optional[Any]:
    """The last tool message for ``tool`` in a model's messages."""
    for message in reversed(messages):
        if getattr(message, "type", None) == "tool" and getattr(message, "name", None) == tool:
            return message
    return None


def _verdict_of(reply: Any) -> str:
    # The plugin answers a refused call with an error tool message; an
    # allowed call returns the tool's own result.
    return "deny" if getattr(reply, "status", None) == "error" else "allow"


class LangChainAdapter:
    """:class:`~watchlight_core_testing.compat.adapter.PluginAdapter` for
    ``watchlight-langchain``."""

    name = "langchain"
    calls_model = True

    def __init__(self) -> None:
        self._bodies: Counter = Counter()
        self._conductor: Optional[_Conductor] = None
        self._agent: Any = None
        self._task: Optional["asyncio.Task[Any]"] = None
        self._blocked: Optional[Arrival] = None
        self._governance_unavailable: Optional[type] = None

    # ── PluginAdapter ──────────────────────────────────────────────────

    def build(self, backend: Any, scripted_model: Script) -> None:
        try:
            from langchain_core.tools import StructuredTool
            from watchlight_core import GovernanceUnavailable, RequestedScope
            from watchlight_langchain import (
                WatchlightLangChainPlugin,
                create_governed_agent,
                create_governed_subagent,
            )

            from . import _langchain_model as model
        except ImportError as exc:
            raise ImportError(
                "the LangChain adapter needs watchlight-langchain; install it with "
                "pip install \"watchlight-agent-sdk-testing[compat-langchain]\""
            ) from exc

        self._conductor = _Conductor()
        self._governance_unavailable = GovernanceUnavailable

        def make_tool(name: str) -> Any:
            def body(text: str) -> str:
                self._bodies[name] += 1
                return f"{name} ran"

            return StructuredTool.from_function(
                func=body, name=name, description=f"The scenario tool {name}."
            )

        tools: Dict[str, Any] = {name: make_tool(name) for name in {*ROOT_TOOLS, *CHILD_TOOLS}}
        plugin = WatchlightLangChainPlugin(
            governance=backend,
            # The scripted model is not a supported provider class, so it is
            # listed as plain chat. It binds no tools.
            allowed_model_classes=[model.MODEL_CLASS_PATH],
        )
        child_model = model.ScriptedChatModel(
            messages=model.turns("child", scripted_model.child, scripted_model.final_answer),
            script_name="child",
            conductor=self._conductor,
        )
        child = create_governed_subagent(child_model, [tools[n] for n in CHILD_TOOLS], plugin=plugin)
        spawn = plugin.subagent(
            child,
            name=SPAWN_TOOL,
            description="Summarise the matching documents.",
            agent_slug=CHILD_AGENT,
            scope=RequestedScope(
                allowed_tools=list(CHILD_SCOPE["allowed_tools"]),
                allowed_resources=list(CHILD_SCOPE["allowed_resources"]),
                max_depth=int(CHILD_SCOPE["max_depth"]),
            ),
        )
        root_model = model.ScriptedChatModel(
            messages=model.turns("root", scripted_model.root, scripted_model.final_answer),
            script_name="root",
            conductor=self._conductor,
        )
        self._agent = create_governed_agent(
            root_model,
            [tools[n] for n in ROOT_TOOLS],
            subagents=[spawn],
            agent_slug=ROOT_AGENT,
            plugin=plugin,
        )

    async def run(self, step: Step) -> StepOutcome:
        if self._agent is None or self._conductor is None:
            raise RuntimeError("build() was not called")
        if step.kind is StepKind.ROOT_START:
            if self._task is not None:
                return StepOutcome("not_run")
            self._task = asyncio.ensure_future(
                self._agent.ainvoke({"messages": [{"role": "user", "content": "Run the scenario."}]})
            )
            return await self._advance(lambda arrival: "allow")
        if self._task is None:
            return StepOutcome("not_run")
        if step.kind is StepKind.END:
            return await self._finish()
        if self._blocked is None or self._blocked[0] != step.actor:
            # The run ended, or took another path: this step never happens.
            return StepOutcome("not_run", error=self._task_error())
        if step.kind is StepKind.SPAWN:

            def spawned(arrival: Arrival) -> str:
                if arrival[0] == "child":
                    return "allow"  # the sub-agent took its first turn
                reply = _tool_reply(arrival[1], step.tool)
                return "not_run" if reply is None else _verdict_of(reply)

            return await self._advance(spawned)

        def called(arrival: Arrival) -> str:
            reply = _tool_reply(arrival[1], step.tool) if arrival[0] == step.actor else None
            return "not_run" if reply is None else _verdict_of(reply)

        return await self._advance(called)

    def tool_body_counter(self) -> Dict[str, int]:
        return dict(self._bodies)

    def model_turn_counter(self) -> Dict[str, int]:
        return {} if self._conductor is None else dict(self._conductor.turns)

    async def aclose(self) -> None:
        """Stop a run left part way, so nothing outlives the scenario."""
        if self._conductor is not None:
            self._conductor.free = True
        _release(self._blocked)
        self._blocked = None
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # ── internals ──────────────────────────────────────────────────────

    def _task_error(self) -> Optional[str]:
        task = self._task
        if task is None or not task.done():
            return None
        if task.cancelled():
            return "CancelledError"
        exc = task.exception()
        if exc is None:
            return None
        # Caught by type, never by name: any GovernanceUnavailable (or a
        # subclass) is reported under the one name the harness checks.
        if self._governance_unavailable is not None and isinstance(exc, self._governance_unavailable):
            return GOVERNANCE_UNAVAILABLE
        name = type(exc).__name__
        # Another class that only shares the name is not that error.
        return f"{type(exc).__module__}.{name}" if name == GOVERNANCE_UNAVAILABLE else name

    async def _advance(self, verdict_of: Any) -> StepOutcome:
        """Release the waiting turn and wait for the next turn or the end of
        the run. A run that ends here is a refusal in this step."""
        assert self._conductor is not None and self._task is not None
        _release(self._blocked)
        self._blocked = None
        getter = asyncio.ensure_future(self._conductor.next())
        done, _ = await asyncio.wait({getter, self._task}, return_when=asyncio.FIRST_COMPLETED)
        if getter in done:
            self._blocked = getter.result()
            return StepOutcome(verdict_of(self._blocked))
        getter.cancel()
        await asyncio.gather(getter, return_exceptions=True)
        return StepOutcome("deny", error=self._task_error())

    async def _finish(self) -> StepOutcome:
        assert self._conductor is not None and self._task is not None
        self._conductor.free = True
        _release(self._blocked)
        self._blocked = None
        await asyncio.gather(self._task, return_exceptions=True)
        error = self._task_error()
        return StepOutcome("allow" if error is None else "deny", error=error)
