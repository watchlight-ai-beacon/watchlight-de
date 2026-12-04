"""The decision a governed tool call ran under, handed from the place that
granted the call to the callback handler that records it.

A tool call the plugin let run has two lineage records: a ``started``
record when the tool starts and a ``completed`` record when it returns or
raises. Both carry the decision the call ran under, and only a call with
both records carries ``metadata.phase`` (a call recorded once is
unphased). The grant sites (the ``ToolNode`` gate, ``governed_tool_call``
and Watchlight's own ``declare_intent`` tool) set a :class:`ToolCallMark`
around the call; the callback handler claims it at ``on_tool_start``.

The mark is claimed once, by the start whose tool name and call id match
it, so a nested tool start inside the body never takes the outer call's
decision. The ``completed`` record says how the call ended in
``metadata.completion``: ``returned`` or ``raised`` (never the exception's
text). A cancelled call has no ``completed`` record: when the grant site's
call ends and the handler recorded a start but no end,
:meth:`ToolCallMark.close` discards the open call without recording
anything. The mark is reset on every path, so it never reaches the next
call.
"""

from __future__ import annotations

import contextlib
import contextvars
import threading
from typing import Callable, Iterator, Optional

#: The only decisions a tool record carries.
ALLOW = "Allow"
DENY = "Deny"


class ToolCallMark:
    """One granted tool call: its name, its call id and the decision it
    runs under (``"Allow"``, or ``None`` when the plugin's own carve-out
    runs it without a decision)."""

    __slots__ = ("name", "call_id", "decision", "_lock", "_claimed", "_finish")

    def __init__(self, name: str, call_id: Optional[str], decision: Optional[str]) -> None:
        self.name = name
        self.call_id = call_id
        self.decision = decision if decision in (ALLOW, DENY) else None
        self._lock = threading.Lock()
        self._claimed = False
        self._finish: Optional[Callable[[], None]] = None

    def claim(self, name: Optional[str], call_id: Optional[str]) -> bool:
        """``True`` once, for the tool start of this call: the same tool
        name and the same call id (or no id on both)."""
        with self._lock:
            if self._claimed or name != self.name or call_id != self.call_id:
                return False
            self._claimed = True
            return True

    def on_close(self, finish: Callable[[], None]) -> None:
        """Run ``finish`` when the call ends. The handler passes one that
        discards the call if it is still open (a cancel) and records
        nothing."""
        with self._lock:
            self._finish = finish

    def close(self) -> None:
        with self._lock:
            finish, self._finish = self._finish, None
        if finish is not None:
            try:
                finish()
            except Exception:  # noqa: BLE001 - lineage never changes the call
                pass


_current: contextvars.ContextVar[Optional[ToolCallMark]] = contextvars.ContextVar(
    "watchlight_langgraph_tool_call_mark", default=None
)


def current() -> Optional[ToolCallMark]:
    """The mark of the granted tool call running in this context, if any."""
    return _current.get()


@contextlib.contextmanager
def marked_tool_call(
    name: str, call_id: Optional[str], decision: Optional[str]
) -> Iterator[ToolCallMark]:
    """Mark the granted call ``name`` / ``call_id`` for the duration of the
    block, and close the mark when the block ends."""
    mark = ToolCallMark(name, call_id, decision)
    token = _current.set(mark)
    try:
        yield mark
    finally:
        try:
            _current.reset(token)
        except ValueError:
            pass  # reset in another context; the mark is closed anyway
        mark.close()
