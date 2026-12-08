"""The protocol an adapter for one plugin implements.

An adapter drives one plugin through the scenario in
:mod:`watchlight_core_testing.compat.scenario`. The harness calls:

1. ``build(backend, scripted_model)`` once, with the backend the plugin
   must use (a :class:`~watchlight_core_testing.compat.recorder.Recorder`
   around ``InProcessClient`` or ``ApdpClient``) and the model script.
2. ``run(step)`` once per step, in order. It does exactly that step and
   returns a :class:`StepOutcome`.
3. ``tool_body_counter()`` and ``model_turn_counter()`` before and after
   each step, to see which tool bodies ran and how many model turns each
   agent took.
4. ``aclose()``, when the adapter has it, after the last step or a failure.

The model must be scripted: an adapter makes no real model calls.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Mapping, Optional, Protocol, runtime_checkable

if TYPE_CHECKING:  # pragma: no cover
    from .scenario import Script, Step

#: The verdicts a step can have. ``not_run`` means the step never happened,
#: for example because the run had already ended.
VERDICTS = frozenset({"allow", "deny", "not_run"})


@dataclass(frozen=True)
class StepOutcome:
    """What the plugin did in one step, as the adapter saw it.

    ``verdict`` is ``allow`` when the step's action went ahead, ``deny``
    when the plugin refused it, and ``not_run`` when the step never
    happened. ``error`` names the exception type that ended the run in
    this step, or ``None``. Any other verdict is refused at construction.
    """

    verdict: str
    error: Optional[str] = None

    def __post_init__(self) -> None:
        if self.verdict not in VERDICTS:
            raise ValueError(f"verdict must be one of {sorted(VERDICTS)}, not {self.verdict!r}")
        if self.error is not None and not isinstance(self.error, str):
            raise ValueError("error must be an exception type name or None")


@runtime_checkable
class PluginAdapter(Protocol):
    """One plugin, driven through the scenario one step at a time."""

    #: A short name for reports, for example ``"langchain"``.
    name: str

    #: Whether the plugin calls a model. When ``True``, the model turns the
    #: adapter reports are checked against the scenario's, so an adapter
    #: cannot hide them by reporting none.
    calls_model: bool

    def build(self, backend: Any, scripted_model: "Script") -> None:
        """Build the plugin and its agent on ``backend``, with a scripted
        model that plays ``scripted_model``. Nothing runs yet."""
        ...

    async def run(self, step: "Step") -> StepOutcome:
        """Do one step and return what the plugin did. The harness may stop
        the policy service between two calls, so a step must not assume
        the backend still answers."""
        ...

    def tool_body_counter(self) -> Mapping[str, int]:
        """How many times each tool body has run so far, by tool name."""
        ...

    def model_turn_counter(self) -> Mapping[str, int]:
        """How many model turns each agent has taken so far, by agent
        (``"root"`` or ``"child"``). A turn counts when the model is called,
        whether or not it answers. An adapter whose plugin calls no model
        returns ``{}``."""
        ...
