#!/usr/bin/env python3
"""Check that every `watchlight` extra installs the current Watchlight packages.

For each extra in pyproject.toml this resolves the extra's requirements (the
package's own dependencies plus the extra's) with
``pip install --dry-run --report``, wheels only, so nothing is built or run,
and checks every ``watchlight-*`` distribution the resolver picks:

* a package the extra (or the base dependencies) names resolves inside the
  range it is declared with;
* every ``watchlight-*`` package, named or pulled in, resolves to the newest
  published release of its major.minor line that supports the target Python;
* the newest published release of a named package is inside the declared
  range, so a new plugin minor fails here until the extra moves to it;
* the oldest published release a named package's declared range admits is in
  the same major.minor line as its newest release, so a floor that would let
  an older line in fails here even though pip resolves the newest;
* every extra resolves at least one ``watchlight-*`` package of its own.

Fail closed: an extra that does not resolve, a requirement that is not a plain
requirement (a pip option, a direct URL, the package itself), a release list
that cannot be read, or anything else unexpected exits non-zero. It needs the
network (PyPI), so it runs only in the scheduled lane that already reaches it
(.github/workflows/plugins-newest-sdks.yml), never in preflight.

    python3 scripts/check_extras.py [--pyproject PATH] [--python-version 3.12] [--extra NAME ...]

Exit codes: 0 every extra passes; 1 a check failed; 2 the check could not run.
"""

from __future__ import annotations

import argparse
import http.client
import json
import ssl
import subprocess
import sys
import tempfile
import tomllib
from urllib.parse import quote
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

ROOT = Path(__file__).resolve().parent.parent
PROJECT = "watchlight"
PREFIX = "watchlight-"
INDEX_HOST = "pypi.org"
#: The largest PyPI JSON document read. A larger one is refused, not cut.
MAX_JSON_BYTES = 32 * 1024 * 1024
PIP_TIMEOUT = 600
HTTP_TIMEOUT = 60


class CheckError(Exception):
    """The check could not run (exit 2)."""


class ResolveFailed(Exception):
    """pip could not resolve the extra (a check failure, exit 1)."""


@dataclass(frozen=True)
class Release:
    version: Version
    requires_python: Optional[str]


def is_watchlight(name: str) -> bool:
    return canonicalize_name(name).startswith(PREFIX)


def checked_requirement(text: str) -> Requirement:
    """``text`` parsed, if it is a plain requirement; else ``CheckError``."""
    stripped = text.strip()
    if not stripped or stripped.startswith("-"):
        raise CheckError(f"not a requirement: {text!r}")
    try:
        requirement = Requirement(stripped)
    except InvalidRequirement as exc:
        raise CheckError(f"does not parse: {text!r}: {exc}") from exc
    if requirement.url:
        raise CheckError(f"a direct URL is not allowed: {text!r}")
    if canonicalize_name(requirement.name) == PROJECT:
        raise CheckError(f"an extra that names {PROJECT} itself is not supported: {text!r}")
    return requirement


def read_extras(pyproject: Path) -> tuple[List[str], Dict[str, List[str]]]:
    try:
        project = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]
    except (OSError, KeyError, tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise CheckError(f"cannot read {pyproject}: {exc}") from exc
    if project.get("name") != PROJECT:
        raise CheckError(f"{pyproject}: project is {project.get('name')!r}, expected {PROJECT!r}")
    base = list(project.get("dependencies", []))
    extras = dict(project.get("optional-dependencies", {}))
    if not extras:
        raise CheckError(f"{pyproject}: no optional-dependencies")
    for name, requirements in [("dependencies", base), *extras.items()]:
        if not isinstance(requirements, list) or not all(isinstance(r, str) for r in requirements):
            raise CheckError(f"{pyproject}: {name} is not a list of strings")
        for text in requirements:
            checked_requirement(text)
    return base, extras


def declared_ranges(requirements: Iterable[str]) -> Dict[str, SpecifierSet]:
    """Each watchlight-* package named, with the intersection of its ranges."""
    ranges: Dict[str, SpecifierSet] = {}
    for text in requirements:
        requirement = checked_requirement(text)
        if is_watchlight(requirement.name):
            name = canonicalize_name(requirement.name)
            ranges[name] = ranges.get(name, SpecifierSet()) & requirement.specifier
    return ranges


def resolved_from_report(report: Mapping) -> Dict[str, Version]:
    """The watchlight-* distributions a pip install report would install."""
    try:
        entries = report["install"]
        resolved: Dict[str, Version] = {}
        for entry in entries:
            metadata = entry["metadata"]
            name = canonicalize_name(metadata["name"])
            if is_watchlight(name):
                resolved[name] = Version(metadata["version"])
    except (KeyError, TypeError, InvalidVersion) as exc:
        raise CheckError(f"cannot read the pip report: {exc!r}") from exc
    return resolved


def releases_from_pypi_json(document: Mapping) -> List[Release]:
    """The final, not-yanked releases with at least one wheel."""
    try:
        raw = document["releases"]
        out: List[Release] = []
        for text, files in raw.items():
            try:
                version = Version(text)
            except InvalidVersion:
                continue
            if version.pre is not None or version.dev is not None:
                continue
            wheels = [f for f in files if f.get("packagetype") == "bdist_wheel" and not f.get("yanked")]
            if not wheels:
                continue
            # Every wheel of a release states the same Requires-Python.
            out.append(Release(version, wheels[0].get("requires_python") or None))
    except (KeyError, TypeError, AttributeError) as exc:
        raise CheckError(f"cannot read the release list: {exc!r}") from exc
    return out


def supports(release: Release, python_version: str) -> bool:
    if not release.requires_python:
        return True
    try:
        return SpecifierSet(release.requires_python).contains(python_version, prereleases=True)
    except Exception:  # an unreadable Requires-Python is not counted as support
        return False


def newest(releases: Sequence[Release], python_version: str, line: Optional[tuple] = None) -> Optional[Version]:
    candidates = [
        r.version
        for r in releases
        if supports(r, python_version) and (line is None or r.version.release[:2] == line)
    ]
    return max(candidates, default=None)


def _floor_problems(extra: str, name: str, spec: SpecifierSet, published: Optional[Sequence[Release]]) -> List[str]:
    """A floor that admits a release outside the newest major.minor line.

    pip with ``--ignore-installed`` always resolves the newest release, so the
    resolution alone never shows a floor that is too low. This reads the floor
    from the release list instead, for every Python: the oldest published
    release the declared range admits must be in the newest release's line.
    """
    if not published:
        return []  # reported elsewhere: not resolved, or no release list
    newest_all = max(r.version for r in published)
    admitted = [r.version for r in published if spec.contains(r.version, prereleases=True)]
    if not admitted:
        return [f"[{extra}] {name}: the declared {spec} admits no published release"]
    oldest = min(admitted)
    if oldest.release[:2] != newest_all.release[:2]:
        line = f"{newest_all.major}.{newest_all.minor}"
        problem = (
            f"[{extra}] {name}: the declared {spec} admits {oldest}, older than the "
            f"{line} line of the newest release {newest_all}"
        )
        return [problem]
    return []


def evaluate(
    extra: str,
    base: Sequence[str],
    requirements: Sequence[str],
    resolved: Mapping[str, Version],
    releases: Mapping[str, Sequence[Release]],
    python_version: str,
) -> List[str]:
    """Every problem with one extra's resolution; empty when it passes."""
    problems: List[str] = []
    own = declared_ranges(requirements)
    declared = declared_ranges([*base, *requirements])

    if not set(own) & set(resolved):
        problems.append(f"[{extra}] resolves no watchlight-* package of its own")

    for name, spec in sorted(declared.items()):
        if name not in resolved:
            problems.append(f"[{extra}] {name} is declared ({spec}) but was not resolved")
        elif not spec.contains(resolved[name], prereleases=True):
            problems.append(f"[{extra}] {name} resolved {resolved[name]}, outside the declared {spec}")
        problems += _floor_problems(extra, name, spec, releases.get(name))

    for name, version in sorted(resolved.items()):
        if name not in releases:
            problems.append(f"[{extra}] {name}: no published release list was read")
            continue
        line_newest = newest(releases[name], python_version, version.release[:2])
        if line_newest is None:
            problems.append(f"[{extra}] {name} resolved {version}, which PyPI does not list for Python {python_version}")
        elif version < line_newest:
            problems.append(
                f"[{extra}] {name} resolved {version}, but {line_newest} is the newest "
                f"{version.major}.{version.minor} release for Python {python_version}"
            )
        overall = newest(releases[name], python_version)
        spec = declared.get(name)
        if overall is not None and spec is not None and not spec.contains(overall, prereleases=True):
            problems.append(
                f"[{extra}] {name} {overall} is published for Python {python_version}, "
                f"but the extra declares {spec}"
            )
    return problems


def resolve(requirements: Sequence[str], python_version: Optional[str]) -> Dict[str, Version]:
    with tempfile.TemporaryDirectory(prefix="wl-extras-") as tmp:
        report = Path(tmp) / "report.json"
        command = [
            sys.executable, "-m", "pip", "install",
            "--isolated", "--index-url", "https://pypi.org/simple",
            "--dry-run", "--ignore-installed", "--only-binary", ":all:",
            "--disable-pip-version-check", "--quiet", "--report", str(report),
        ]
        if python_version:
            command += ["--python-version", python_version]
        command += ["--", *requirements]
        try:
            # nosemgrep: community.python.lang.security.audit.dangerous-subprocess-use-audit an argument list, no shell; this interpreter's pip with fixed options, and requirements read from pyproject.toml and checked by checked_requirement (no option, no URL)
            done = subprocess.run(command, capture_output=True, text=True, timeout=PIP_TIMEOUT, check=False)
        except subprocess.TimeoutExpired as exc:
            raise CheckError(f"pip timed out after {PIP_TIMEOUT}s") from exc
        if done.returncode != 0:
            # Every echoed line is prefixed, so none can start a workflow
            # command (a line beginning "::") in the CI log.
            tail = "\n".join("| " + line for line in (done.stderr or done.stdout).strip().splitlines()[-15:])
            raise ResolveFailed(tail)
        try:
            return resolved_from_report(json.loads(report.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError) as exc:
            raise CheckError(f"cannot read the pip report: {exc}") from exc


def fetch_releases(name: str) -> List[Release]:
    path = f"/pypi/{quote(canonicalize_name(name), safe='')}/json"
    url = f"https://{INDEX_HOST}{path}"
    # nosemgrep: community.python.lang.security.audit.httpsconnection-detected the context verifies the certificate and the host name (a fixed host)
    conn = http.client.HTTPSConnection(INDEX_HOST, timeout=HTTP_TIMEOUT, context=ssl.create_default_context())
    try:
        conn.request("GET", path, headers={"Accept": "application/json", "User-Agent": "watchlight-extras-check"})
        response = conn.getresponse()
        status, body = response.status, response.read(MAX_JSON_BYTES + 1)
    except (OSError, http.client.HTTPException) as exc:
        raise CheckError(f"{url}: {exc}") from exc
    finally:
        conn.close()
    if status != 200:
        raise CheckError(f"{url}: HTTP {status}")
    if len(body) > MAX_JSON_BYTES:
        raise CheckError(f"{url}: the response is larger than {MAX_JSON_BYTES} bytes")
    try:
        return releases_from_pypi_json(json.loads(body))
    except json.JSONDecodeError as exc:
        raise CheckError(f"{url}: not JSON: {exc}") from exc


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pyproject", type=Path, default=ROOT / "pyproject.toml")
    parser.add_argument("--python-version", help="resolve for this Python (X.Y) instead of the running one")
    parser.add_argument("--extra", action="append", help="check only this extra (repeatable)")
    args = parser.parse_args(argv)
    python_version = args.python_version or f"{sys.version_info.major}.{sys.version_info.minor}"

    try:
        base, extras = read_extras(args.pyproject)
        names = args.extra or sorted(extras)
        unknown = [n for n in names if n not in extras]
        if unknown:
            raise CheckError(f"no such extra: {', '.join(unknown)}")
        cache: Dict[str, List[Release]] = {}
        problems: List[str] = []
        for extra in names:
            try:
                resolved = resolve([*base, *extras[extra]], args.python_version)
            except ResolveFailed as exc:
                print(f"[{extra}] Python {python_version}: does not resolve")
                problems.append(f"[{extra}] does not resolve for Python {python_version}:\n{exc}")
                continue
            # The declared packages too, so each floor is read from its own
            # release list even when the resolution left the package out.
            for name in sorted(set(resolved) | set(declared_ranges([*base, *extras[extra]]))):
                if name not in cache:
                    cache[name] = fetch_releases(name)
            pins = ", ".join(f"{n} {v}" for n, v in sorted(resolved.items()))
            print(f"[{extra}] Python {python_version}: {pins}")
            problems += evaluate(extra, base, extras[extra], resolved, cache, python_version)
    except CheckError as exc:
        print(f"check_extras: cannot run: {exc}", file=sys.stderr)
        return 2

    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    if problems:
        print(f"check_extras: {len(problems)} problem(s)", file=sys.stderr)
        return 1
    print(f"check_extras: {len(names)} extra(s) install the current Watchlight packages")
    return 0


if __name__ == "__main__":
    sys.exit(main())
