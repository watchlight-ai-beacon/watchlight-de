"""The one cleaner every free-text value goes through before it is put
on an event.

An event is sent as UTF-8 JSON in a batch, and the store refuses a NUL.
A lone surrogate cannot be encoded as UTF-8, so one such character in
one field makes the whole batch fail to encode, and a NUL makes the
store refuse it. :func:`clean_text` removes both, and the other C0
control characters and DEL. Text keeps tab, newline and carriage
return; a name keeps no control character at all.
"""

from __future__ import annotations

import re

__all__ = ["clean_text"]

#: Surrogate code points (never valid on their own in UTF-8), C0 controls
#: other than tab, newline and carriage return, and DEL.
_UNSAFE_TEXT = re.compile(r"[\ud800-\udfff\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
#: The same, plus tab, newline and carriage return: a name is one line.
_UNSAFE_NAME = re.compile(r"[\ud800-\udfff\x00-\x1f\x7f]")


def clean_text(value: str, *, name: bool = False) -> str:
    """``value`` without surrogates, NUL or other control characters
    (tab, newline and carriage return are kept unless ``name``)."""
    return (_UNSAFE_NAME if name else _UNSAFE_TEXT).sub("", value)
