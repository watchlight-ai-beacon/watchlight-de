#!/usr/bin/env python3
"""Check that the code in the coding-agent documentation comes from recipes CI runs.

    python scripts/check_snippets.py
    python scripts/check_snippets.py --root DIR     # another tree (the self-tests)

In docs/agents/, skills/ and AGENTS.md, and in the text of
docs/llms.manifest.toml, it fails on:

* a fenced Python, TypeScript or JavaScript block that is not between a
  ``<!-- snippet: path#id -->`` marker and ``<!-- /snippet -->``, unless the
  line before it is ``<!-- not-run: output -->`` or
  ``<!-- not-run: shell-install -->``;
* a fenced block with no language;
* a snippet marker whose file or region does not exist, or whose quoted code
  differs from the region it names (run scripts/gen_llms.py to refresh it).

Every recipe the snippets quote is run by examples/recipes/run.py.
Python 3.11 or later; standard library only.
"""

from __future__ import annotations

import argparse
import sys
import tomllib
from pathlib import Path
from typing import List

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _agentdocs import REPO, Problem, rel, render_snippets, snippet_sources, unsnippeted_code  # noqa: E402

MANIFEST = Path("docs/llms.manifest.toml")


def _manifest_texts(manifest: dict) -> List[str]:
    texts = [str(manifest.get(k, "")) for k in ("title", "summary", "intro")]
    for section in list(manifest.get("section", [])) + [{"link": manifest.get("optional", [])}]:
        texts.append(str(section.get("note", "")))
        texts += [str(link.get("description", "")) for link in section.get("link", [])]
    return texts


def check(root: Path) -> List[Problem]:
    problems: List[Problem] = []
    for source in snippet_sources(root):
        name = rel(source, root)
        text = source.read_text(encoding="utf-8")
        problems += unsnippeted_code(text, name=name)
        rendered, found = render_snippets(text, root=root, name=name)
        problems += found
        if not found and rendered != text:
            problems.append(Problem(name, 0, "quoted code differs from its recipe region; run scripts/gen_llms.py"))
    manifest = root / MANIFEST
    if manifest.is_file():
        try:
            data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            problems.append(Problem(str(MANIFEST), 0, f"not valid TOML: {exc}"))
        else:
            for text in _manifest_texts(data):
                problems += unsnippeted_code(text, name=str(MANIFEST))
    return problems


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=REPO)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    problems = check(root)
    for problem in problems:
        print(f"check_snippets: {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"check_snippets: {len(snippet_sources(root))} files, every code block comes from a recipe")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
