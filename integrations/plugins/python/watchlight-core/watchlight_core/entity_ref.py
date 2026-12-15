"""The policy service's entity-reference rule, applied in process.

A principal, action or resource is either typed or bare:

- **Typed** (it contains ``::``): a Cedar entity UID in its normal form,
  ``Type::"id"``. The type is one or more identifiers joined by ``::``
  (``[_a-zA-Z][_a-zA-Z0-9]*``, none of them a reserved word), with no
  whitespace. The id is quoted once, is not empty, and is written exactly as
  Cedar writes it back: ``\\n``, ``\\r``, ``\\t``, ``\\0``, ``\\\\``,
  ``\\"`` and ``\\'`` for those characters, ``\\u{…}`` (lowercase hex) for a
  character that is not printable, and every other character as itself.
- **Bare** (no ``::``): not empty, with no ``"`` and no control character.

The policy service refuses any other reference with
``malformed_entity_reference`` before anything reads it, and answers ``400``.
:class:`~watchlight_core.InProcessClient` applies the same rule before the
engine, so such a reference is an ``invalid_request`` Deny on both backends,
never a failure of the engine.

**Unicode versions.** Whether a character is printable comes from the
Unicode tables of the Python running this module (``str.isprintable`` and
:mod:`unicodedata`: Unicode 15.0 on Python 3.12, 15.1 on 3.13, 16.0 on
3.14). The engine uses the Unicode tables of the Rust toolchain it was
built with, so its version follows that toolchain, not Python. For a
character assigned in one version and not in the other,
the two can disagree, in either direction:

- A character the engine's tables know and Python's do not (``U+1CC3C`` on
  Python 3.12, for one) must be escaped here (``Resource::"\\u{1cc3c}"``),
  while the engine writes it as itself and so refuses the escaped form. The
  engine then refuses the reference with its typed ``EngineRequestError``,
  which :class:`~watchlight_core.InProcessClient` reads as the same
  ``invalid_request`` Deny, so the call is refused and the run does not
  halt.
- The same character written as itself is refused here and accepted by the
  engine and the policy service. That refuses a reference the server would
  read: it fails closed.

A code point no version assigns is not printable in either, so both escape
it. The differential test in ``tests/test_entity_ref.py`` runs newer and
unassigned code points against the engine and allows a disagreement only
for them."""

from __future__ import annotations

import re
import unicodedata

#: The reason of the ``invalid_request`` Deny for a reference this rule
#: refuses. It names the rule, never the reference.
MALFORMED_ENTITY_REFERENCE = "malformed_entity_reference"

_IDENT = re.compile(r"[_a-zA-Z][_a-zA-Z0-9]*\Z")
#: Cedar's reserved identifiers: never a type name.
_RESERVED = frozenset(
    {"true", "false", "if", "then", "else", "in", "is", "like", "has", "__cedar"}
)
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "0": "\0", "\\": "\\", '"': '"', "'": "'"}
_ESCAPED_AS = {"\0": "\\0", "\t": "\\t", "\r": "\\r", "\n": "\\n", "\\": "\\\\", '"': '\\"', "'": "\\'"}
#: Code points with the Unicode ``Other_Grapheme_Extend`` property (with
#: categories ``Mn`` and ``Me``, ``Grapheme_Extend``): escaped when first.
_OTHER_GRAPHEME_EXTEND = frozenset(
    [0x09BE, 0x09D7, 0x0B3E, 0x0B57, 0x0BBE, 0x0BD7, 0x0CC2, 0x0CD5, 0x0CD6,
     0x0D3E, 0x0D57, 0x0DCF, 0x0DDF, 0x1B35, 0x200C, 0x302E, 0x302F, 0xFF9E,
     0xFF9F, 0x1133E, 0x11357, 0x114B0, 0x114BD, 0x115AF, 0x11930, 0x1D165,
     *range(0x1D16E, 0x1D173), *range(0xE0020, 0xE0080)]
)


def _unescape(body: str) -> "str | None":
    """The id a quoted body names, or ``None`` when an escape is invalid."""
    out = []
    i = 0
    while i < len(body):
        c = body[i]
        if c == '"':
            return None
        if c != "\\":
            out.append(c)
            i += 1
            continue
        if i + 1 >= len(body):
            return None
        e = body[i + 1]
        if e in _ESCAPES:
            out.append(_ESCAPES[e])
            i += 2
            continue
        m = re.match(r"u\{([0-9a-fA-F]{1,6})\}", body[i + 1:])
        if m is None:
            return None
        value = int(m.group(1), 16)
        if value > 0x10FFFF or 0xD800 <= value <= 0xDFFF:
            return None
        out.append(chr(value))
        i += 1 + m.end()
    return "".join(out)


def _escape(text: str) -> str:
    """``text`` as Cedar writes an id back (Rust's ``str::escape_debug``)."""
    out = []
    for i, c in enumerate(text):
        if c in _ESCAPED_AS:
            out.append(_ESCAPED_AS[c])
        elif (i == 0 and (unicodedata.category(c) in ("Mn", "Me") or ord(c) in _OTHER_GRAPHEME_EXTEND)) or not (
            c == " " or c.isprintable()
        ):
            out.append("\\u{%x}" % ord(c))
        else:
            out.append(c)
    return "".join(out)


def is_well_formed(raw: object) -> bool:
    """Whether ``raw`` is a reference the policy service accepts (see the
    module documentation)."""
    if not isinstance(raw, str) or not raw:
        return False
    if "::" not in raw:
        return not any(c == '"' or unicodedata.category(c) == "Cc" for c in raw)
    head, sep, rest = raw.partition('::"')
    if not sep or not rest.endswith('"'):
        return False
    if not all(_IDENT.match(part) and part not in _RESERVED for part in head.split("::")):
        return False
    body = rest[:-1]
    name = _unescape(body)
    return bool(name) and _escape(name) == body
