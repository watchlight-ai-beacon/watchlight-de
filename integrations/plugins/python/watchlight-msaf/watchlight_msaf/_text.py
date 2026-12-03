"""The one cleaner every free-text value goes through before it is put
on an event.

An event is sent as UTF-8 JSON in a batch, and the store refuses a NUL.
A lone surrogate cannot be encoded as UTF-8, so one such character in
one field makes the whole batch fail to encode, and a NUL makes the
store refuse it. :func:`clean_text` removes both, the other C0 control
characters, DEL and the C1 control characters (U+0080 to U+009F). Text
keeps tab, newline and carriage return. A name (a tool or model name)
keeps no control character, and also loses every Unicode format
character (category Cf: bidirectional overrides and isolates,
zero-width characters, the byte order mark), so a name cannot be made
to display as another.
"""

from __future__ import annotations

import re
import unicodedata

__all__ = ["clean_text"]

#: Surrogate code points (never valid on their own in UTF-8), C0 controls
#: other than tab, newline and carriage return, DEL and C1 controls.
_UNSAFE_TEXT = re.compile(r"[\ud800-\udfff\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
#: The same, plus tab, newline and carriage return: a name is one line.
_UNSAFE_NAME = re.compile(r"[\ud800-\udfff\x00-\x1f\x7f-\x9f]")


def clean_text(value: str, *, name: bool = False) -> str:
    """``value`` without surrogates, NUL or other C0 or C1 control
    characters (tab, newline and carriage return are kept unless
    ``name``). A ``name`` also loses every format character (Cf)."""
    if not name:
        return _UNSAFE_TEXT.sub("", value)
    cleaned = _UNSAFE_NAME.sub("", value)
    return "".join(ch for ch in cleaned if unicodedata.category(ch) != "Cf")
