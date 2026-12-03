#!/usr/bin/env python3
"""Print the framework requirements the newest-frameworks lane upgrades.

Reads the non-Watchlight dependencies of each framework plugin from its
pyproject.toml, so the lane upgrades each framework to the newest release
the plugin itself allows and the ranges cannot drift from the workflow.

Fail-closed: every line printed is handed to `pip install -r`, so a
requirement that is not a plain `name[extras] <specifier> ; marker` (a
pip option starting with `-`, a direct URL `name @ ...`, or a line that
does not parse) stops the lane with exit code 2 instead of being skipped.

    python3 newest_frameworks.py <integrations/plugins/python>
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path
from typing import Iterable, List

from packaging.requirements import InvalidRequirement, Requirement

#: The plugins whose framework the lane upgrades. watchlight-msaf declares
#: no framework range to upgrade, and watchlight-bedrock no provider SDK (its
#: newest boto3 has its own job); watchlight-claude-agent refuses a CLI that
#: has not been reviewed.
PLUGINS = ("pydantic-ai", "langchain", "langgraph", "deepagents", "strands", "adk")


class BadRequirement(ValueError):
    pass


def checked(requirement: str) -> str:
    """``requirement`` if it is a plain requirement, else raise."""
    text = requirement.strip()
    if not text or text.startswith("-"):
        raise BadRequirement(f"not a requirement: {requirement!r}")
    try:
        parsed = Requirement(text)
    except InvalidRequirement as exc:
        raise BadRequirement(f"does not parse: {requirement!r}: {exc}") from exc
    if parsed.url:
        raise BadRequirement(f"a direct URL is not allowed: {requirement!r}")
    return text


def framework_requirements(dependencies: Iterable[str]) -> List[str]:
    out: List[str] = []
    for requirement in dependencies:
        text = checked(requirement)
        if Requirement(text).name.lower().startswith("watchlight-"):
            continue
        if text not in out:
            out.append(text)
    return out


def main(argv: List[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    base = Path(argv[1])
    seen: List[str] = []
    try:
        for name in PLUGINS:
            project = tomllib.loads((base / f"watchlight-{name}" / "pyproject.toml").read_text())["project"]
            for requirement in framework_requirements(project["dependencies"]):
                if requirement not in seen:
                    seen.append(requirement)
    except (OSError, KeyError, tomllib.TOMLDecodeError, BadRequirement) as exc:
        print(f"::error::newest_frameworks: {exc}", file=sys.stderr)
        return 2
    print("\n".join(seen))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
