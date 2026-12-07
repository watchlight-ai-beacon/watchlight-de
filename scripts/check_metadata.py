#!/usr/bin/env python3
"""Check the published metadata of every package in this repository.

    python scripts/check_metadata.py
    python scripts/check_metadata.py --root DIR    # another tree (the self-tests)

What PyPI and npm show is what a developer, and a coding assistant, reads
before installing. For every Python package (the root pyproject.toml and each
integrations/plugins/python/*/pyproject.toml except the unpublished plugin
template) it checks:

* ``description`` (a sentence), ``keywords``, a ``Development Status``
  classifier, at least one ``Topic`` classifier, and ``Programming Language ::
  Python :: 3.X`` classifiers for exactly the versions ``requires-python``
  admits, from 3.9 to 3.13;
* project URLs for Documentation, Source (``Source`` or ``Repository``),
  Changelog and Issues, each https://;
* version ranges: a plain X.Y.Z ``version``, ``requires-python`` with a lower
  bound, a lower bound on every dependency, and an upper bound on every
  dependency on a ``watchlight`` package;
* that the README the package publishes states its purpose first: an H1 title,
  then a sentence of prose, before any image, badge, HTML or code.

For every npm package that is not private (``ts/package.json``) it checks
description, keywords, license, homepage, repository, bugs, ``engines.node``
and the README's first lines the same way.

It also checks that each package version named in docs/agents/integrate.md
(as `` `name` X.Y.Z ``) is the version in this repository.
Python 3.11 or later; standard library only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Dict, List, Optional, Set

REPO = Path(__file__).resolve().parents[1]

PYTHON_VERSIONS = ["3.9", "3.10", "3.11", "3.12", "3.13"]
#: Package directories that are never published.
UNPUBLISHED = {"plugin-template"}
REQUIRED_URLS = {"Documentation": ("Documentation",), "Source": ("Source", "Repository"),
                 "Changelog": ("Changelog",), "Issues": ("Issues",)}
VERSION = re.compile(r"^\d+\.\d+\.\d+$")
REQ = re.compile(r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*(?P<spec>[^;]*)(?:;.*)?$")
GUIDE = Path("docs/agents/integrate.md")


def _admits(requires: str, version: str) -> Optional[bool]:
    """Whether a ``requires-python`` made of >=, >, <, <=, == and != clauses
    admits ``version``; None when a clause cannot be read."""
    v = tuple(int(x) for x in version.split("."))
    for clause in filter(None, (c.strip() for c in requires.split(","))):
        m = re.match(r"^(>=|<=|==|!=|>|<|~=)\s*(\d+(?:\.\d+)*)(\.\*)?$", clause)
        if not m:
            return None
        op, bound = m.group(1), tuple(int(x) for x in m.group(2).split("."))
        width = len(bound)
        mine = v[:width] if m.group(3) or op in ("==", "!=") else v
        ok = {
            ">=": v >= bound, ">": v > bound, "<": v < bound, "<=": v[:width] <= bound,
            "==": mine == bound, "!=": mine != bound, "~=": v >= bound and v[: width - 1] == bound[: width - 1],
        }[op]
        if not ok:
            return False
    return True


def readme_problems(readme: Path, where: str) -> List[str]:
    if not readme.is_file():
        return [f"{where}: README {readme.name} is missing"]
    lines = [line.strip() for line in readme.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines or not re.match(r"^# \S", lines[0]):
        return [f"{where}: README must start with an H1 title (`# name`), found {lines[0][:60]!r}" if lines else f"{where}: README is empty"]
    if len(lines) < 2:
        return [f"{where}: README has no purpose line after its title"]
    second = lines[1]
    if second.startswith(("<", "![", "[!", "```", "|", "#", "-", "*", ">", "[![")) or len(second) < 30:
        return [f"{where}: the line after the README title must say what the package does, found {second[:60]!r}"]
    return []


def python_problems(pyproject: Path, root: Path) -> List[str]:
    where = pyproject.relative_to(root).as_posix()
    try:
        project = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]
    except (OSError, KeyError, tomllib.TOMLDecodeError) as exc:
        return [f"{where}: cannot read [project]: {exc}"]
    problems: List[str] = []
    if len(str(project.get("description", "")).strip()) < 30:
        problems.append(f"{where}: description must be a sentence saying what the package does")
    if not project.get("keywords"):
        problems.append(f"{where}: keywords are missing")
    classifiers = project.get("classifiers", [])
    status = [c for c in classifiers if c.startswith("Development Status ::")]
    if len(status) != 1:
        problems.append(f"{where}: needs exactly one Development Status classifier, found {len(status)}")
    if not any(c.startswith("Topic ::") for c in classifiers):
        problems.append(f"{where}: needs at least one Topic classifier")
    if not VERSION.match(str(project.get("version", ""))):
        problems.append(f"{where}: version {project.get('version')!r} is not X.Y.Z")

    requires = str(project.get("requires-python", ""))
    if ">" not in requires:
        problems.append(f"{where}: requires-python needs a lower bound")
    else:
        admitted: Set[str] = set()
        for v in PYTHON_VERSIONS:
            ok = _admits(requires, v)
            if ok is None:
                problems.append(f"{where}: cannot read requires-python {requires!r}")
                break
            if ok:
                admitted.add(v)
        declared = {c.rsplit("::", 1)[1].strip() for c in classifiers
                    if re.match(r"^Programming Language :: Python :: 3\.\d+$", c)}
        if declared != admitted:
            missing, extra = sorted(admitted - declared), sorted(declared - admitted)
            problems.append(
                f"{where}: Python classifiers must match requires-python {requires!r}"
                + (f"; add {', '.join(missing)}" if missing else "")
                + (f"; remove {', '.join(extra)}" if extra else "")
            )

    urls = project.get("urls", {})
    for label, names in REQUIRED_URLS.items():
        found = [urls[n] for n in names if n in urls]
        if not found:
            problems.append(f"{where}: project URL {label} is missing")
        elif not all(str(u).startswith("https://") for u in found):
            problems.append(f"{where}: project URL {label} must be https://")

    for dep in project.get("dependencies", []):
        m = REQ.match(dep)
        if not m:
            problems.append(f"{where}: cannot read dependency {dep!r}")
            continue
        spec = m["spec"]
        if not re.search(r">=|>|==|~=", spec):
            problems.append(f"{where}: dependency {dep!r} has no lower bound")
        if m["name"].lower().startswith("watchlight") and not re.search(r"<|==|~=", spec):
            problems.append(f"{where}: dependency {dep!r} on a Watchlight package needs an upper bound")

    readme = project.get("readme")
    readme_name = readme if isinstance(readme, str) else (readme or {}).get("file")
    if readme_name:
        problems += readme_problems(pyproject.parent / readme_name, where)
    else:
        problems.append(f"{where}: readme is not set")
    return problems


def npm_problems(package_json: Path, root: Path) -> List[str]:
    where = package_json.relative_to(root).as_posix()
    data = json.loads(package_json.read_text(encoding="utf-8"))
    if data.get("private"):
        return []
    problems: List[str] = []
    if len(str(data.get("description", "")).strip()) < 30:
        problems.append(f"{where}: description must say what the package does")
    for key in ("keywords", "license", "homepage", "repository", "bugs"):
        if not data.get(key):
            problems.append(f"{where}: {key} is missing")
    if not (data.get("engines") or {}).get("node"):
        problems.append(f"{where}: engines.node is missing")
    if not str(data.get("version", "")) or not VERSION.match(str(data.get("version"))):
        problems.append(f"{where}: version is not X.Y.Z")
    problems += readme_problems(package_json.parent / "README.md", where)
    return problems


def versions(root: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for pyproject in python_projects(root):
        project = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project", {})
        out[project.get("name", "")] = str(project.get("version", ""))
    for package_json in npm_projects(root):
        data = json.loads(package_json.read_text(encoding="utf-8"))
        out[data.get("name", "")] = str(data.get("version", ""))
    return out


def guide_problems(root: Path) -> List[str]:
    guide = root / GUIDE
    if not guide.is_file():
        return []
    known = versions(root)
    problems = []
    for number, line in enumerate(guide.read_text(encoding="utf-8").splitlines(), start=1):
        for m in re.finditer(r"`(?P<name>@?[a-z0-9@/_.-]+)` (?P<version>\d+\.\d+\.\d+)", line):
            name, stated = m["name"], m["version"]
            if name in known and known[name] != stated:
                problems.append(f"{GUIDE}:{number}: says {name} {stated}; this repository has {known[name]}")
    return problems


def python_projects(root: Path) -> List[Path]:
    found = [root / "pyproject.toml"] if (root / "pyproject.toml").is_file() else []
    found += [p for p in sorted((root / "integrations/plugins/python").glob("*/pyproject.toml"))
              if p.parent.name not in UNPUBLISHED]
    return found


def npm_projects(root: Path) -> List[Path]:
    found = [root / "ts/package.json"] if (root / "ts/package.json").is_file() else []
    found += sorted((root / "integrations/plugins/ts").glob("*/package.json"))
    return found


def check(root: Path) -> List[str]:
    problems: List[str] = []
    for pyproject in python_projects(root):
        problems += python_problems(pyproject, root)
    for package_json in npm_projects(root):
        problems += npm_problems(package_json, root)
    problems += guide_problems(root)
    return problems


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=REPO)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    problems = check(root)
    for problem in problems:
        print(f"check_metadata: {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"check_metadata: {len(python_projects(root)) + len(npm_projects(root))} packages pass")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
