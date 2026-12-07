#!/usr/bin/env python3
"""Check that the documentation is plain GitHub Markdown.

    python3 scripts/check_docs_gfm.py            # every page under docs/
    python3 scripts/check_docs_gfm.py FILE ...   # just these pages

The pages in ``docs/`` are read on GitHub, by people and by coding agents, so
they must render there exactly as written. This check fails on anything that
only a documentation-site build would understand, and on any link that leads
nowhere:

- ``admonition``     a ``:::`` line (``:::note`` and the like). Write a GitHub
                     alert instead: ``> [!NOTE]``, ``> [!TIP]``,
                     ``> [!IMPORTANT]``, ``> [!WARNING]`` or ``> [!CAUTION]``.
- ``frontmatter``    a ``---`` block at the top of the page. The title is the
                     first ``#`` heading.
- ``mdx``            JSX or MDX outside a code fence: an ``import``/``export``
                     statement, a component tag such as ``<Tabs>``, an MDX
                     comment ``{/* */}`` or a heading id ``{#id}``.
- ``absolute-link``  a site-absolute link such as ``](/de/quickstart)``. Link
                     to the page's file with a relative path.
- ``site-link``      a link to a page on the documentation site that this
                     repository has a copy of. Link to the copy.
- ``broken-link``    a relative link whose file does not exist, that leaves
                     the repository, or whose ``#anchor`` is not a heading (or
                     an ``id``/``name`` anchor) of the target page.

Code fences and inline code are skipped: a sample may contain anything.
Exit status: 0 when every page passes, 1 when any rule fails, 2 on bad usage.
The check uses the standard library only.
"""

from __future__ import annotations

import pathlib
import re
import sys
import unicodedata
from typing import Dict, Iterable, List, Optional, Set, Tuple

ROOT = pathlib.Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"

#: The documentation site's Developer Edition pages. A link to one of these
#: whose copy exists in ``docs/`` must use the copy.
SITE_PAGE = re.compile(r"https?://docs\.watchlight\.ai/de/([A-Za-z0-9_-]+)/?(#[^)\s]*)?")

FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})")
INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+?\1")
INLINE_LINK = re.compile(r"!?\[(?:[^\[\]]|\[[^\[\]]*\])*\]\(\s*<?([^)\s>]*)>?(?:\s+\"[^\"]*\")?\s*\)")
REF_DEF = re.compile(r"^ {0,3}\[[^\]]+\]:\s*<?(\S+?)>?(?:\s+.*)?$")
HTML_TARGET = re.compile(r"""\b(?:href|src)\s*=\s*["']([^"']*)["']""")
HTML_ANCHOR = re.compile(r"""<a\s[^>]*\b(?:id|name)\s*=\s*["']([^"']+)["']""", re.I)
HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
SETEXT = re.compile(r"^ {0,3}(=+|-+)\s*$")

MDX_RULES: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"""^\s*import\s+(?:[\w*{}\s,]+\s+from\s+)?['"]"""), "an MDX import statement"),
    (re.compile(r"^\s*export\s+(?:default\b|const\b|let\b|var\b|function\b|class\b|\{)"), "an MDX export statement"),
    (re.compile(r"(?<![\w`])</?[A-Z][A-Za-z0-9]*(?:\.[A-Za-z0-9]+)*(?=[\s/>])"), "a JSX component tag"),
    (re.compile(r"\{/\*"), "an MDX comment"),
    (re.compile(r"\{#[A-Za-z0-9_-]+\}\s*$"), "an MDX heading id"),
    (re.compile(r"\b(?:className|style)=\{"), "a JSX attribute"),
)

Problem = Tuple[pathlib.Path, int, str, str]


def _prose_lines(text: str) -> List[Tuple[int, str]]:
    """``(line number, line)`` for every line outside a code fence."""
    out: List[Tuple[int, str]] = []
    fence: Optional[str] = None
    for number, line in enumerate(text.split("\n"), start=1):
        opened = FENCE_OPEN.match(line)
        if fence is None:
            if opened:
                fence = opened.group(1)
                continue
            out.append((number, line))
        elif opened and opened.group(1)[0] == fence[0] and len(opened.group(1)) >= len(fence) \
                and not line.strip()[len(opened.group(1)):].strip():
            fence = None
    return out


def _strip_inline_code(line: str) -> str:
    return INLINE_CODE.sub(lambda m: " " * len(m.group(0)), line)


def slug(heading: str) -> str:
    """The anchor GitHub gives a heading (the ``github-slugger`` rules).

    The heading is first reduced to the text GitHub renders: inline code keeps
    its content, a link keeps its text, an image and an HTML tag disappear, and
    emphasis markers go. Then: lower case, every character that is not a
    letter, a digit, a space, ``-`` or ``_`` is removed, and each space becomes
    ``-``.
    """
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", heading)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("`", "").replace("*", "")
    text = re.sub(r"(?<![\w])_+|_+(?![\w])", "", text)
    text = text.strip().lower()
    kept = []
    for ch in text:
        cat = unicodedata.category(ch)
        if ch in " -_" or cat[0] in ("L", "N") or cat == "Mn":
            kept.append(ch)
    return "".join(kept).replace(" ", "-")


def anchors(text: str) -> Set[str]:
    """Every ``#anchor`` a link into this page may name."""
    found: Set[str] = set()
    seen: Dict[str, int] = {}
    lines = _prose_lines(text)
    previous: Optional[Tuple[int, str]] = None
    for number, line in lines:
        title = None
        match = HEADING.match(line)
        if match:
            title = match.group(2)
        elif previous is not None and SETEXT.match(line) and previous[0] == number - 1 \
                and previous[1].strip() and not HEADING.match(previous[1]):
            title = previous[1].strip()
        if title is not None:
            base = slug(title)
            count = seen.get(base, 0)
            seen[base] = count + 1
            found.add(base if count == 0 else f"{base}-{count}")
        for anchor in HTML_ANCHOR.findall(line):
            found.add(anchor)
        previous = (number, line)
    return found


def _targets(line: str) -> Iterable[str]:
    for match in INLINE_LINK.finditer(line):
        yield match.group(1)
    match = REF_DEF.match(line)
    if match:
        yield match.group(1)
    for target in HTML_TARGET.findall(line):
        yield target


def check_file(path: pathlib.Path, anchor_cache: Optional[Dict[pathlib.Path, Set[str]]] = None) -> List[Problem]:
    cache = anchor_cache if anchor_cache is not None else {}
    text = path.read_text(encoding="utf-8")
    problems: List[Problem] = []

    def report(number: int, rule: str, message: str) -> None:
        problems.append((path, number, rule, message))

    if text.startswith("---\n") or text.startswith("---\r\n"):
        report(1, "frontmatter", "the page starts with a frontmatter block; make the first line the `# Title`")

    for number, raw in _prose_lines(text):
        if re.match(r"^\s*(?:>\s*)*:::", raw):
            report(number, "admonition", "a `:::` admonition; use a GitHub alert such as `> [!NOTE]`")
        line = _strip_inline_code(raw)
        for pattern, what in MDX_RULES:
            if pattern.search(line):
                report(number, "mdx", f"{what} outside a code fence")
        for target in _targets(line):
            problems.extend(_check_target(path, number, target, cache))
    return problems


def _check_target(path: pathlib.Path, number: int, target: str,
                  cache: Dict[pathlib.Path, Set[str]]) -> List[Problem]:
    site = SITE_PAGE.match(target)
    if site:
        copy = DOCS / f"{site.group(1)}.md"
        if copy.is_file():
            return [(path, number, "site-link",
                     f"{target} has a copy in this repository; link to docs/{copy.name}")]
        return []
    if target.startswith("//") or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", target):
        return []  # another site, mailto: and the like
    if target.startswith("/"):
        return [(path, number, "absolute-link",
                 f"site-absolute link {target}; use a relative path to the file")]
    file_part, _, anchor = target.partition("#")
    if file_part:
        resolved = (path.parent / file_part).resolve()
        # Resolve against the repository: a link that leaves it cannot work on
        # GitHub, and nothing outside the repository is ever read.
        if resolved != ROOT and ROOT not in resolved.parents:
            return [(path, number, "broken-link", f"{target}: leaves the repository")]
        if not resolved.exists():
            return [(path, number, "broken-link", f"{target}: {file_part} does not exist")]
    else:
        resolved = path.resolve()
    if anchor and resolved.is_file() and resolved.suffix.lower() == ".md":
        if resolved not in cache:
            cache[resolved] = anchors(resolved.read_text(encoding="utf-8"))
        if anchor not in cache[resolved]:
            return [(path, number, "broken-link",
                     f"{target}: no heading or anchor #{anchor} in {resolved.name}")]
    return []


def pages(args: List[str]) -> List[pathlib.Path]:
    if not args:
        return sorted(DOCS.rglob("*.md"))
    found: List[pathlib.Path] = []
    for arg in args:
        p = pathlib.Path(arg)
        found.extend(sorted(p.rglob("*.md")) if p.is_dir() else [p])
    return found


def main(argv: List[str]) -> int:
    if any(a in ("-h", "--help") for a in argv):
        print(__doc__)
        return 0
    files = pages(argv)
    missing = [f for f in files if not f.is_file()]
    if missing:
        for f in missing:
            print(f"check_docs_gfm: no such file: {f}", file=sys.stderr)
        return 2
    cache: Dict[pathlib.Path, Set[str]] = {}
    problems: List[Problem] = []
    for f in files:
        problems.extend(check_file(f, cache))
    for path, number, rule, message in problems:
        try:
            shown = path.resolve().relative_to(ROOT)
        except ValueError:
            shown = path
        print(f"{shown}:{number}: [{rule}] {message}")
    if problems:
        print(f"check_docs_gfm: {len(problems)} problem(s) in {len(files)} page(s)", file=sys.stderr)
        return 1
    print(f"check_docs_gfm: {len(files)} page(s) OK")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
