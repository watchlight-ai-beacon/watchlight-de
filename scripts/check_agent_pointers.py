#!/usr/bin/env python3
"""Check that every coding-assistant instruction file only points at AGENTS.md.

    python scripts/check_agent_pointers.py
    python scripts/check_agent_pointers.py --root DIR    # another tree (the self-tests)

AGENTS.md is the one source of guidance for coding agents in this repository.
Tools that read a file of their own get a pointer to it, and nothing else, so
guidance can never diverge between tools. Each pointer must equal its template
below byte for byte, and AGENTS.md must exist and link the integration guide.
Python 3.9 or later; standard library only.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Dict, List

REPO = Path(__file__).resolve().parents[1]

#: Each pointer file and its exact content.
TEMPLATES: Dict[str, str] = {
    # Claude Code reads CLAUDE.md and imports the file an @-line names.
    "CLAUDE.md": "@AGENTS.md\n",
    # Gemini CLI reads GEMINI.md and imports the file an @-line names.
    "GEMINI.md": "@AGENTS.md\n",
    # GitHub Copilot reads .github/copilot-instructions.md.
    ".github/copilot-instructions.md": "Follow AGENTS.md.\n",
    # Cursor reads project rules from .cursor/rules/*.mdc.
    ".cursor/rules/watchlight.mdc": (
        "---\n"
        "description: Follow AGENTS.md at the repository root\n"
        "alwaysApply: true\n"
        "---\n"
        "Follow AGENTS.md at the repository root.\n"
    ),
}

AGENTS = "AGENTS.md"
GUIDE_LINK = "docs/agents/integrate.md"


def check(root: Path) -> List[str]:
    problems: List[str] = []
    for name, expected in TEMPLATES.items():
        path = root / name
        if not path.is_file():
            problems.append(f"{name}: missing; it must contain exactly {expected!r}")
            continue
        actual = path.read_bytes().decode("utf-8", "replace")
        if actual != expected:
            problems.append(
                f"{name}: must contain exactly {expected!r}, found {actual[:120]!r}. "
                "Put guidance in AGENTS.md, not in a pointer"
            )
    agents = root / AGENTS
    if not agents.is_file():
        problems.append(f"{AGENTS}: missing")
    elif GUIDE_LINK not in agents.read_text(encoding="utf-8"):
        problems.append(f"{AGENTS}: does not link the integration guide ({GUIDE_LINK})")
    return problems


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=REPO)
    args = parser.parse_args(argv)
    problems = check(args.root.resolve())
    for problem in problems:
        print(f"check_agent_pointers: {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"check_agent_pointers: {len(TEMPLATES)} pointers match their templates")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
