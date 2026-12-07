#!/usr/bin/env python3
"""Generate the coding-agent documentation from one source of truth.

    python scripts/gen_llms.py           # write every generated file
    python scripts/gen_llms.py --check   # fail if any committed file differs

It writes, in this order:

1. The code between every snippet marker pair in docs/agents/, skills/ and
   AGENTS.md, from the recipe regions they name (scripts/_agentdocs.py).
2. The packaged copies of docs/agents/integrate.md: src/watchlight/_agent_guide.md
   (printed by ``watchlight agents-guide``) and ts/AGENTS-GUIDE.md (in the
   @watchlight/sdk package).
3. llms.txt, from the ordered manifest docs/llms.manifest.toml, in the
   llms.txt format: an H1, a blockquote summary, H2 sections of links with a
   one-line description each, and an ``## Optional`` section.
4. llms-full.txt: the full text of every file the manifest's [full] list names,
   in order, with repository-relative links made absolute.

``--check`` builds everything in memory and exits 1, naming each file, when a
committed file differs from a fresh generation, so CI fails on any drift
between a recipe and the text that quotes it. Python 3.11 or later.
"""

from __future__ import annotations

import argparse
import difflib
import sys
import tomllib
from pathlib import Path
from typing import Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _agentdocs import (  # noqa: E402
    BLOB_URL,
    REPO,
    REPO_URL,
    TREE_URL,
    LANG_BY_SUFFIX,
    Problem,
    absolute_links,
    rel,
    render_snippets,
    snippet_sources,
)

MANIFEST = Path("docs/llms.manifest.toml")
GUIDE = Path("docs/agents/integrate.md")
GUIDE_COPIES = (Path("src/watchlight/_agent_guide.md"), Path("ts/AGENTS-GUIDE.md"))
GENERATED_NOTE = (
    "<!-- Generated from docs/agents/integrate.md by scripts/gen_llms.py. "
    "Edit that file, not this one. -->\n\n"
)

#: llms.txt is an index, read whole into a context window: keep it small.
#: Four characters per token is the usual estimate for English Markdown.
LLMS_TXT_MAX_TOKENS = 5000


class ManifestError(ValueError):
    pass


def _check_pattern(pattern: str, where: str) -> None:
    """A manifest path or glob is relative to the repository and stays in it:
    no absolute path and no ``..`` part."""
    if not pattern or Path(pattern).is_absolute() or pattern.startswith(("/", "\\")) or ".." in Path(pattern).parts:
        raise ManifestError(f"{where}: {pattern!r} must be a path inside the repository, with no '..'")


def contained(path: Path, root: Path, where: str) -> Path:
    """``path`` if it is a regular file or directory inside ``root`` and no
    part of it below ``root`` is a symlink; ManifestError otherwise. Every
    file this script reads from the manifest or writes is checked here."""
    base = root.resolve()
    if base not in path.resolve().parents:
        raise ManifestError(f"{where}: {path} is outside the repository")
    current = path
    while current != root and current != current.parent:
        if current.is_symlink():
            raise ManifestError(f"{where}: {rel(current, root)} is a symlink")
        current = current.parent
    return path


def _url(entry: Dict[str, str], root: Path, where: str) -> str:
    if "url" in entry and "path" in entry:
        raise ManifestError(f"{where}: give either url or path, not both")
    if "url" in entry:
        url = entry["url"]
        if not url.startswith("https://"):
            raise ManifestError(f"{where}: url must be https://")
        return url
    if "path" not in entry:
        raise ManifestError(f"{where}: needs a path or a url")
    _check_pattern(entry["path"], where)
    target = root / entry["path"]
    if not target.exists():
        raise ManifestError(f"{where}: {entry['path']} does not exist")
    contained(target, root, where)
    return (TREE_URL if target.is_dir() else BLOB_URL) + entry["path"].rstrip("/")


def _one_line(text: str, where: str) -> str:
    text = " ".join(str(text).split())
    if not text:
        raise ManifestError(f"{where}: empty description")
    return text


def build_llms_txt(manifest: dict, root: Path) -> str:
    for key in ("title", "summary"):
        if not str(manifest.get(key, "")).strip():
            raise ManifestError(f"manifest: {key} is required")
    out = [f"# {manifest['title'].strip()}", "", f"> {_one_line(manifest['summary'], 'summary')}", ""]
    intro = str(manifest.get("intro", "")).strip()
    if intro:
        out += [intro, ""]
    sections = list(manifest.get("section", []))
    if not sections:
        raise ManifestError("manifest: at least one [[section]] is required")
    optional = manifest.get("optional", [])
    for index, section in enumerate(sections + ([{"title": "Optional", "link": optional}] if optional else [])):
        title = str(section.get("title", "")).strip()
        if not title:
            raise ManifestError(f"manifest: section {index + 1} has no title")
        if title == "Optional" and index < len(sections):
            raise ManifestError("manifest: use [[optional]] entries for the Optional section")
        links = section.get("link", [])
        if not links:
            raise ManifestError(f"manifest: section {title!r} has no links")
        out += [f"## {title}", ""]
        if section.get("note"):
            out += [_one_line(section["note"], f"section {title!r} note"), ""]
        for link in links:
            where = f"section {title!r} link {link.get('title', '?')!r}"
            name = str(link.get("title", "")).strip()
            if not name:
                raise ManifestError(f"{where}: no title")
            out.append(f"- [{name}]({_url(link, root, where)}): {_one_line(link.get('description', ''), where)}")
        out.append("")
    return "\n".join(out).rstrip("\n") + "\n"


def _full_paths(manifest: dict, root: Path) -> List[Path]:
    full = manifest.get("full", {})
    patterns = full.get("include", [])
    if not patterns:
        raise ManifestError("manifest: [full] include is required")
    seen: Dict[Path, None] = {}
    for pattern in patterns:
        where = f"manifest: [full] include {pattern!r}"
        _check_pattern(str(pattern), where)
        matches = sorted(root.glob(pattern)) if any(c in pattern for c in "*?[") else [root / pattern]
        matches = [m for m in matches if not m.name.startswith("_")]
        if not matches or not all(m.is_file() for m in matches):
            raise ManifestError(f"{where} names no file")
        for match in matches:
            seen.setdefault(contained(match, root, where), None)
    return list(seen)


def build_llms_full(manifest: dict, root: Path, rendered: Dict[Path, str]) -> str:
    title = manifest["title"].strip()
    out = [
        f"# {title}: full text",
        "",
        f"> {_one_line(manifest['summary'], 'summary')}",
        "",
        "Generated by scripts/gen_llms.py from docs/llms.manifest.toml. Each part starts",
        f"with a `Source:` line naming the file in {REPO_URL}.",
    ]
    for path in _full_paths(manifest, root):
        text = rendered.get(path, path.read_text(encoding="utf-8"))
        name = rel(path, root)
        out += ["", "---", "", f"Source: {BLOB_URL}{name}", ""]
        if path.suffix == ".md":
            out.append(absolute_links(text, path, root).strip("\n"))
        else:
            lang = LANG_BY_SUFFIX.get(path.suffix, "text")
            out += [f"## {name}", "", f"```{lang}", text.rstrip("\n"), "```"]
    return "\n".join(out).rstrip("\n") + "\n"


def generate(root: Path = REPO) -> Tuple[Dict[Path, str], List[Problem]]:
    """Every generated file's path and content, and the problems found."""
    problems: List[Problem] = []
    outputs: Dict[Path, str] = {}

    for source in snippet_sources(root):
        try:
            contained(source, root, "snippet source")
        except ManifestError as exc:
            problems.append(Problem(rel(source, root), 0, str(exc)))
            continue
        text = source.read_text(encoding="utf-8")
        new, found = render_snippets(text, root=root, name=rel(source, root))
        problems += found
        outputs[source] = new

    guide_path = root / GUIDE
    if guide_path.is_file():
        guide = outputs.get(guide_path, guide_path.read_text(encoding="utf-8"))
        for copy in GUIDE_COPIES:
            if (root / copy).parent.is_dir():
                outputs[root / copy] = GENERATED_NOTE + absolute_links(guide, guide_path, root)
    else:
        problems.append(Problem(str(GUIDE), 0, "the integration guide is missing"))

    manifest_path = root / MANIFEST
    try:
        manifest = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        llms = build_llms_txt(manifest, root)
        tokens = len(llms) // 4
        if tokens > LLMS_TXT_MAX_TOKENS:
            problems.append(Problem("llms.txt", 0, f"about {tokens} tokens; keep it under {LLMS_TXT_MAX_TOKENS}"))
        outputs[root / "llms.txt"] = llms
        outputs[root / "llms-full.txt"] = build_llms_full(manifest, root, outputs)
    except (OSError, tomllib.TOMLDecodeError, ManifestError) as exc:
        problems.append(Problem(str(MANIFEST), 0, str(exc)))
    return outputs, problems


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if a committed file differs")
    parser.add_argument("--root", type=Path, default=REPO, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = args.root.resolve()

    outputs, problems = generate(root)
    for problem in problems:
        print(f"gen_llms: {problem}", file=sys.stderr)
    if problems:
        return 1

    for path in outputs:
        try:
            contained(path, root, "generated file")
        except ManifestError as exc:
            print(f"gen_llms: {exc}", file=sys.stderr)
            return 1

    stale = []
    for path, content in outputs.items():
        current = path.read_text(encoding="utf-8") if path.is_file() else None
        if current == content:
            continue
        stale.append(path)
        if args.check:
            diff = list(
                difflib.unified_diff(
                    (current or "").splitlines(), content.splitlines(),
                    f"{rel(path, root)} (committed)", f"{rel(path, root)} (generated)", lineterm="", n=1,
                )
            )
            print(f"gen_llms: {rel(path, root)} is out of date", file=sys.stderr)
            for line in diff[:30]:
                print(f"    {line}", file=sys.stderr)
            if len(diff) > 30:
                print(f"    ... {len(diff) - 30} more diff lines", file=sys.stderr)
        else:
            path.write_text(content, encoding="utf-8")
            print(f"wrote {rel(path, root)}")

    if args.check:
        if stale:
            print("gen_llms: run `python scripts/gen_llms.py` and commit the result", file=sys.stderr)
            return 1
        print(f"gen_llms: {len(outputs)} generated files are up to date")
    elif not stale:
        print("gen_llms: nothing to update")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
