#!/usr/bin/env python3
"""Validate the coding-agent skills under skills/.

    python scripts/check_skills.py
    python scripts/check_skills.py --root DIR    # another tree (the self-tests)

Each skill is ``skills/<name>/SKILL.md`` in the Agent Skills format: YAML
frontmatter between ``---`` lines, then Markdown. This checks:

* the frontmatter holds only the known keys, ``name`` equals the directory
  name and is lowercase letters, digits and single hyphens (at most 64
  characters), and ``description`` is 1 to 1024 characters and says when to
  use the skill ("Use when ...");
* ``metadata.watchlight_package`` names a package built from this repository,
  and ``metadata.watchlight_version`` is a ``>=X.Y.Z,<X.Y`` range that holds
  that package's current version;
* the body quotes code through at least one snippet marker, and an optional
  ``references/`` directory holds only Markdown;
* every skill the repository promises exists.

Python 3.11 or later; standard library only.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[1]

#: The skills this repository ships. Each plugin with a release has one.
REQUIRED = (
    "watchlight-add-governance",
    "watchlight-langgraph",
    "watchlight-langchain",
    "watchlight-deepagents",
    "watchlight-pydantic-ai",
    "watchlight-claude-agent",
    "watchlight-adk",
    "watchlight-strands",
    "watchlight-bedrock",
    "watchlight-msaf",
)

ALLOWED_KEYS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
RANGE = re.compile(r"^>=(?P<low>\d+\.\d+\.\d+),<(?P<high>\d+\.\d+(?:\.\d+)?)$")
SNIPPET = re.compile(r"^<!-- snippet: [^#\s]+#[A-Za-z0-9_.-]+ -->$", re.MULTILINE)


def _scalar(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    return raw


def parse_frontmatter(text: str) -> Tuple[Dict[str, object], str]:
    """The frontmatter (top-level scalars and one level of mapping) and the body.

    Raises ValueError on anything outside that subset of YAML."""
    if not text.startswith("---\n"):
        raise ValueError("does not start with a --- frontmatter line")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise ValueError("frontmatter is never closed with ---")
    data: Dict[str, object] = {}
    current: Optional[Dict[str, str]] = None
    for number, line in enumerate(text[4:end].split("\n"), start=2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        nested = line.startswith("  ")
        key, sep, value = line.strip().partition(":")
        if not sep or not key:
            raise ValueError(f"line {number}: not a `key: value` line")
        if nested:
            if current is None:
                raise ValueError(f"line {number}: indented line outside a mapping")
            current[key] = _scalar(value)
            continue
        if key in data:
            raise ValueError(f"line {number}: {key!r} is given twice")
        if value.strip():
            data[key] = _scalar(value)
            current = None
        else:
            current = {}
            data[key] = current
    return data, text[end + 5 :]


def _version(text: str) -> Tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def package_versions(root: Path) -> Dict[str, str]:
    versions: Dict[str, str] = {}
    for pyproject in [root / "pyproject.toml", *sorted((root / "integrations/plugins/python").glob("*/pyproject.toml"))]:
        if pyproject.is_file():
            project = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project", {})
            if project.get("name") and project.get("version"):
                versions[project["name"]] = project["version"]
    return versions


def check_skill(skill: Path, versions: Dict[str, str]) -> List[str]:
    where = skill.relative_to(skill.parents[1]).as_posix()
    problems: List[str] = []
    try:
        data, body = parse_frontmatter((skill / "SKILL.md").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{where}/SKILL.md: {exc}"]

    unknown = set(data) - ALLOWED_KEYS
    if unknown:
        problems.append(f"{where}: unknown frontmatter keys {sorted(unknown)}")
    name = data.get("name")
    if not isinstance(name, str) or not NAME.match(name) or len(name) > 64:
        problems.append(f"{where}: name must be lowercase letters, digits and single hyphens, at most 64 characters")
    elif name != skill.name:
        problems.append(f"{where}: name {name!r} does not match the directory {skill.name!r}")
    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        problems.append(f"{where}: description is required")
    else:
        if len(description) > 1024:
            problems.append(f"{where}: description is {len(description)} characters; at most 1024")
        if "use when" not in description.lower():
            problems.append(f"{where}: description must say when to use the skill (\"Use when ...\")")

    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        problems.append(f"{where}: metadata with watchlight_package and watchlight_version is required")
    else:
        package = metadata.get("watchlight_package", "")
        spec = metadata.get("watchlight_version", "")
        if package not in versions:
            problems.append(f"{where}: metadata.watchlight_package {package!r} is not a package of this repository")
        match = RANGE.match(spec)
        if not match:
            problems.append(f"{where}: metadata.watchlight_version {spec!r} must look like \">=0.5.6,<0.6\"")
        elif package in versions:
            current = _version(versions[package])
            low, high = _version(match["low"]), _version(match["high"])
            if not (low <= current < high):
                problems.append(
                    f"{where}: metadata.watchlight_version {spec!r} does not hold {package} {versions[package]}"
                )
            if high[:2] != (low[0], low[1] + 1) or len(high) != 2:
                problems.append(f"{where}: metadata.watchlight_version must end below the next minor release")

    if not SNIPPET.search(body):
        problems.append(f"{where}: the body quotes no code through a snippet marker")
    references = skill / "references"
    if references.exists():
        extra = [p.name for p in references.iterdir() if p.suffix != ".md"]
        if extra:
            problems.append(f"{where}/references: only Markdown files, found {extra}")
    return problems


def check(root: Path) -> List[str]:
    skills_dir = root / "skills"
    skills = sorted(p for p in skills_dir.iterdir() if p.is_dir()) if skills_dir.is_dir() else []
    problems: List[str] = []
    for missing in sorted(set(REQUIRED) - {p.name for p in skills}):
        problems.append(f"skills/{missing}: missing")
    versions = package_versions(root)
    for skill in skills:
        if not (skill / "SKILL.md").is_file():
            problems.append(f"skills/{skill.name}: no SKILL.md")
            continue
        problems += check_skill(skill, versions)
    return problems


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=REPO)
    args = parser.parse_args(argv)
    problems = check(args.root.resolve())
    for problem in problems:
        print(f"check_skills: {problem}", file=sys.stderr)
    if problems:
        return 1
    print("check_skills: every skill is valid")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
