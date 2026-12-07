"""Shared helpers for the coding-agent documentation tooling.

Used by scripts/gen_llms.py, scripts/check_snippets.py and their self-tests.
Standard library only (Python 3.11 or later, for tomllib).

Snippets
--------
A code sample lives in a runnable file (``examples/recipes/<framework>/<name>.py``)
between two marker lines::

    # [start:policy]
    ...
    # [end:policy]

(``//`` instead of ``#`` in TypeScript and JavaScript.) A Markdown source quotes
it with a marker pair; the generator writes the code between them::

    <!-- snippet: examples/recipes/langgraph/authz_delegation_audit.py#policy -->
    ```python
    ...
    ```
    <!-- /snippet -->

Any other fenced Python, TypeScript or JavaScript block in a checked source
fails the snippet check, unless the line before it is
``<!-- not-run: output -->`` or ``<!-- not-run: shell-install -->``.
"""

from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[1]

#: The public home of the repository, for links that must work outside it
#: (the packaged guide, llms.txt, llms-full.txt).
REPO_URL = "https://github.com/watchlight-ai-beacon/watchlight-de"
BLOB_URL = REPO_URL + "/blob/main/"
TREE_URL = REPO_URL + "/tree/main/"

SNIPPET_START = re.compile(r"^<!-- snippet: (?P<path>[^#\s]+)#(?P<id>[A-Za-z0-9_.-]+) -->$")
SNIPPET_END = "<!-- /snippet -->"
NOT_RUN = re.compile(r"^<!-- not-run: (?P<kind>output|shell-install) -->$")
REGION_START = re.compile(r"^\s*(?:#|//)\s*\[start:(?P<id>[A-Za-z0-9_.-]+)\]\s*$")
REGION_END = re.compile(r"^\s*(?:#|//)\s*\[end:(?P<id>[A-Za-z0-9_.-]+)\]\s*$")
FENCE = re.compile(r"^(?P<indent>\s*)(?P<fence>```+|~~~+)(?P<info>.*)$")

#: Fence languages that hold code a reader runs; these must come from a snippet.
RUNNABLE_LANGS = {
    "python", "py", "python3", "pycon",
    "ts", "typescript", "tsx", "js", "javascript", "jsx", "mjs", "cjs", "node",
}

#: The fence language for a snippet source file, by extension.
LANG_BY_SUFFIX = {
    ".py": "python",
    ".ts": "ts",
    ".mts": "ts",
    ".js": "js",
    ".mjs": "js",
    ".json": "json",
    ".cedar": "cedar",
    ".sh": "bash",
    ".toml": "toml",
}


class SnippetError(ValueError):
    """A snippet marker or a region that cannot be resolved."""


@dataclass(frozen=True)
class Problem:
    path: str
    line: int
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.message}"


def rel(path: Path, root: Path = REPO) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def regions(path: Path) -> Dict[str, str]:
    """Every ``[start:id]`` .. ``[end:id]`` region of a source file, dedented.

    Raises :class:`SnippetError` on a duplicate, nested, unterminated or
    unmatched marker, and on an empty region."""
    lines = path.read_text(encoding="utf-8").splitlines()
    found: Dict[str, str] = {}
    open_id: Optional[str] = None
    open_line = 0
    body: List[str] = []
    for number, line in enumerate(lines, start=1):
        start, end = REGION_START.match(line), REGION_END.match(line)
        if start:
            if open_id is not None:
                raise SnippetError(f"{rel(path)}:{number}: region {start['id']!r} starts inside region {open_id!r}")
            if start["id"] in found:
                raise SnippetError(f"{rel(path)}:{number}: region {start['id']!r} is defined twice")
            open_id, open_line, body = start["id"], number, []
        elif end:
            if open_id != end["id"]:
                raise SnippetError(f"{rel(path)}:{number}: [end:{end['id']}] does not close an open region")
            code = textwrap.dedent("\n".join(body)).strip("\n")
            if not code.strip():
                raise SnippetError(f"{rel(path)}:{open_line}: region {open_id!r} is empty")
            found[open_id] = code
            open_id = None
        elif open_id is not None:
            body.append(line)
    if open_id is not None:
        raise SnippetError(f"{rel(path)}:{open_line}: region {open_id!r} is never closed")
    return found


def snippet_code(ref_path: str, region: str, root: Path = REPO) -> Tuple[str, str]:
    """The fence language and the code of ``ref_path#region``."""
    source = (root / ref_path).resolve()
    if root.resolve() not in source.parents:
        raise SnippetError(f"{ref_path}: a snippet must name a file inside the repository")
    if not source.is_file():
        raise SnippetError(f"{ref_path}: no such file")
    found = regions(source)
    if region not in found:
        raise SnippetError(f"{ref_path}: no region {region!r} (it has: {', '.join(sorted(found)) or 'none'})")
    return LANG_BY_SUFFIX.get(source.suffix, ""), found[region]


def render_snippets(text: str, *, root: Path = REPO, name: str = "<text>") -> Tuple[str, List[Problem]]:
    """``text`` with every snippet marker pair filled from its region."""
    lines = text.split("\n")
    out: List[str] = []
    problems: List[Problem] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        match = SNIPPET_START.match(line.strip())
        if not match:
            out.append(line)
            i += 1
            continue
        end = next((j for j in range(i + 1, len(lines)) if lines[j].strip() == SNIPPET_END), None)
        nxt = next((j for j in range(i + 1, len(lines)) if SNIPPET_START.match(lines[j].strip())), None)
        if end is None or (nxt is not None and nxt < end):
            problems.append(Problem(name, i + 1, f"snippet marker without a following {SNIPPET_END}"))
            out.append(line)
            i += 1
            continue
        try:
            lang, code = snippet_code(match["path"], match["id"], root)
        except SnippetError as exc:
            problems.append(Problem(name, i + 1, str(exc)))
            out.extend(lines[i : end + 1])
            i = end + 1
            continue
        fence = "````" if "```" in code else "```"
        out.extend([line, f"{fence}{lang}", *code.split("\n"), fence, lines[end]])
        i = end + 1
    return "\n".join(out), problems


def unsnippeted_code(text: str, *, name: str = "<text>") -> List[Problem]:
    """Fenced runnable code that does not come from a snippet and is not
    annotated ``not-run``, and fences with no language."""
    problems: List[Problem] = []
    lines = text.split("\n")
    in_snippet = False
    open_fence: Optional[str] = None
    previous = ""
    for number, line in enumerate(lines, start=1):
        stripped = line.strip()
        if open_fence is not None:
            if stripped.startswith(open_fence) and stripped.strip("`~") == "":
                open_fence = None
            continue
        if SNIPPET_START.match(stripped):
            in_snippet = True
        elif stripped == SNIPPET_END:
            in_snippet = False
        fence = FENCE.match(line)
        if fence:
            open_fence = fence["fence"]
            lang = fence["info"].strip().split(" ")[0].lower() if fence["info"].strip() else ""
            if not in_snippet:
                if not lang:
                    problems.append(Problem(name, number, "a fenced block needs a language (```text for output)"))
                elif lang in RUNNABLE_LANGS and not NOT_RUN.match(previous):
                    problems.append(
                        Problem(
                            name,
                            number,
                            f"```{lang} block is not a snippet: move the code into a recipe and quote it with "
                            "<!-- snippet: path#id -->, or annotate it <!-- not-run: output|shell-install -->",
                        )
                    )
        if stripped:
            previous = stripped
    if open_fence is not None:
        problems.append(Problem(name, len(lines), "a fenced block is never closed"))
    return problems


def snippet_sources(root: Path = REPO) -> List[Path]:
    """The Markdown files whose snippets are generated and checked."""
    paths: List[Path] = []
    paths += sorted((root / "docs" / "agents").glob("**/*.md"))
    paths += sorted((root / "skills").glob("*/SKILL.md"))
    paths += sorted((root / "skills").glob("*/references/*.md"))
    if (root / "AGENTS.md").is_file():
        paths.append(root / "AGENTS.md")
    return paths


_LINK = re.compile(r"(?P<pre>\]\()(?P<target>[^)\s]+)(?P<post>\))")


def absolute_links(text: str, source: Path, root: Path = REPO) -> str:
    """Rewrite the repository-relative Markdown links of ``source`` to their
    public GitHub URLs, so the text reads correctly outside the repository."""

    def fix(match: "re.Match[str]") -> str:
        target = match["target"]
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.IGNORECASE) or target.startswith("#"):
            return match.group(0)
        path, _, anchor = target.partition("#")
        resolved = (source.parent / path).resolve()
        try:
            relative = resolved.relative_to(root.resolve()).as_posix()
        except ValueError:
            return match.group(0)
        base = TREE_URL if resolved.is_dir() else BLOB_URL
        url = base + relative + (f"#{anchor}" if anchor else "")
        return f"{match['pre']}{url}{match['post']}"

    return _LINK.sub(fix, text)


def iter_problems(groups: Iterable[List[Problem]]) -> List[Problem]:
    return [p for group in groups for p in group]
