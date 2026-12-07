"""``watchlight.toml``: the configuration ``watchlight test --ci`` reads.

The file is TOML, read by a small parser for the subset this file needs:
``[table]`` headers, ``key = value`` pairs, and values that are strings, integers,
floats, booleans or arrays of those. The core package supports Python 3.9, which
has no TOML reader in the standard library, and the TypeScript lane reads the
same subset the same way. Anything outside the subset is refused, as is any key
this release does not know: a misspelt key must not pass as a default.

    [test]
    suites = ["policies/suite.json"]   # policy suites (the `policy test` format)
    scan = ["src"]                      # what the static scan reads (default ".")
    exclude = ["src/generated"]         # directory names or paths to skip
    out = ".watchlight/ci"              # where the reports go
    min_coverage = 80                   # percent of found tools that are governed
    strict = false                      # also fail on unverified items
"""

from __future__ import annotations

import os
import pathlib
import re
import stat
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


class ConfigError(ValueError):
    """The configuration cannot be used as written (exit 2)."""


_BARE_KEY = re.compile(r"^[A-Za-z0-9_\-]+\Z")
_TABLE = re.compile(r"^\[\s*([A-Za-z0-9_\-]+(?:\s*\.\s*[A-Za-z0-9_\-]+)*)\s*\]$")
_INT = re.compile(r"^[+-]?(0|[1-9](_?[0-9])*)\Z")
_FLOAT = re.compile(r"^[+-]?(0|[1-9](_?[0-9])*)(\.[0-9](_?[0-9])*)?([eE][+-]?[0-9](_?[0-9])*)?\Z")
_ESCAPES = {'"': '"', "\\": "\\", "n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}


class _Reader:
    def __init__(self, text: str, where: str) -> None:
        self.s = text
        self.i = 0
        self.line = 1
        self.where = where

    def fail(self, msg: str) -> ConfigError:
        return ConfigError(f"{self.where}:{self.line}: {msg}")

    def peek(self) -> str:
        return self.s[self.i] if self.i < len(self.s) else ""

    def skip_space(self, newlines: bool = False) -> None:
        while self.i < len(self.s):
            c = self.s[self.i]
            if c in " \t":
                self.i += 1
            elif c == "#":
                while self.i < len(self.s) and self.s[self.i] != "\n":
                    self.i += 1
            elif newlines and c in "\r\n":
                if c == "\n":
                    self.line += 1
                self.i += 1
            else:
                break

    def string(self) -> str:
        quote = self.s[self.i]
        self.i += 1
        out = []
        while True:
            if self.i >= len(self.s) or self.s[self.i] == "\n":
                raise self.fail("unterminated string")
            c = self.s[self.i]
            if c == quote:
                self.i += 1
                return "".join(out)
            if quote == '"' and c == "\\":
                nxt = self.s[self.i + 1: self.i + 2]
                if nxt in _ESCAPES:
                    out.append(_ESCAPES[nxt])
                    self.i += 2
                    continue
                if nxt == "u" and re.match(r"^[0-9A-Fa-f]{4}$", self.s[self.i + 2: self.i + 6]):
                    out.append(chr(int(self.s[self.i + 2: self.i + 6], 16)))
                    self.i += 6
                    continue
                raise self.fail("unsupported escape in a string")
            out.append(c)
            self.i += 1

    def value(self) -> Any:
        c = self.peek()
        if c in ('"', "'"):
            if self.s[self.i: self.i + 3] in ('"""', "'''"):
                raise self.fail("multi-line strings are not supported in watchlight.toml")
            return self.string()
        if c == "[":
            self.i += 1
            items: List[Any] = []
            while True:
                self.skip_space(newlines=True)
                if self.peek() == "]":
                    self.i += 1
                    return items
                items.append(self.value())
                self.skip_space(newlines=True)
                if self.peek() == ",":
                    self.i += 1
                elif self.peek() != "]":
                    raise self.fail("expected ',' or ']' in an array")
        m = re.match(r"[^\s,\]#]+", self.s[self.i:])
        if not m:
            raise self.fail("expected a value")
        token = m.group(0)
        self.i += len(token)
        if token == "true":
            return True
        if token == "false":
            return False
        if _INT.match(token):
            return int(token.replace("_", ""))
        if _FLOAT.match(token):
            return float(token.replace("_", ""))
        raise self.fail("unsupported value (strings, numbers, booleans and arrays only)")


def parse_toml_subset(text: str, where: str = "watchlight.toml") -> Dict[str, Dict[str, Any]]:
    """Parse the subset described in the module docstring into
    ``{table: {key: value}}``; top-level keys go under ``""``."""
    r = _Reader(text, where)
    tables: Dict[str, Dict[str, Any]] = {"": {}}
    current = ""
    while True:
        r.skip_space(newlines=True)
        if r.i >= len(r.s):
            return tables
        end = r.s.find("\n", r.i)
        end = len(r.s) if end < 0 else end
        if r.peek() == "[":
            raw = r.s[r.i:end].split("#", 1)[0].strip()
            m = _TABLE.match(raw)
            if not m:
                raise r.fail("unsupported table header")
            current = re.sub(r"\s+", "", m.group(1))
            if current in tables and current != "":
                raise r.fail(f"table [{current}] is defined twice")
            tables[current] = {}
            r.i = end
            continue
        m = re.match(r"([A-Za-z0-9_\-]+)\s*=\s*", r.s[r.i:end])
        if not m:
            raise r.fail("expected 'key = value'")
        key = m.group(1)
        r.i += m.end()
        if key in tables[current]:
            raise r.fail(f"key '{key}' is set twice")
        tables[current][key] = r.value()
        r.skip_space()
        if r.peek() not in ("", "\n", "\r"):
            raise r.fail("unexpected text after a value")


_KEY_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}


def _key_escape(line: str, j: int) -> Tuple[Optional[str], int]:
    """The character a TOML basic-string escape at ``line[j]`` stands for, and
    its width; ``(None, 0)`` when it is not a valid escape."""
    c = line[j + 1]
    if c in _KEY_ESCAPES:
        return _KEY_ESCAPES[c], 2
    width = {"u": 4, "U": 8}.get(c)
    if width:
        digits = line[j + 2:j + 2 + width]
        if len(digits) == width and all(d in "0123456789abcdefABCDEF" for d in digits):
            cp = int(digits, 16)
            if cp <= 0x10FFFF and not 0xD800 <= cp <= 0xDFFF:
                return chr(cp), 2 + width
    return None, 0


def _inline_has_watchlight(value: str) -> bool:
    """True when an inline table value holds a ``watchlight`` key, in any
    quoting, after ``{`` or ``,``."""
    for i, ch in enumerate(value):
        if ch in "{,":
            keys, end = _read_keys(value, i + 1)
            if end >= 0 and keys and keys[0] == "watchlight" and value[end:end + 1] in (".", "="):
                return True
    return False


def _read_keys(line: str, i: int) -> Tuple[List[str], int]:
    """A dotted TOML key starting at ``line[i]`` (bare, ``"quoted"`` or
    ``'literal'`` parts), as its parts and the index after it. A linear scan:
    no backtracking regex."""
    parts: List[str] = []
    n = len(line)
    while True:
        while i < n and line[i] in " \t":
            i += 1
        if i < n and line[i] in "\"'":
            quote, j, buf = line[i], i + 1, []
            while j < n and line[j] != quote:
                if quote == '"' and line[j] == "\\" and j + 1 < n:
                    ch, width = _key_escape(line, j)
                    if ch is None:
                        return parts, -1
                    buf.append(ch)
                    j += width
                    continue
                buf.append(line[j])
                j += 1
            if j >= n:
                return parts, -1
            parts.append("".join(buf))
            i = j + 1
        else:
            j = i
            while j < n and (line[j].isalnum() or line[j] in "_-"):
                j += 1
            if j == i:
                return parts, -1
            parts.append(line[i:j])
            i = j
        while i < n and line[i] in " \t":
            i += 1
        if i < n and line[i] == ".":
            i += 1
            continue
        return parts, i


def _pyproject_lines_have_watchlight(text: str) -> bool:
    table: List[str] = []
    for line in text.splitlines():
        stripped = line.lstrip(" \t")
        start = len(line) - len(stripped)
        if stripped.startswith("["):
            i = start + (2 if stripped.startswith("[[") else 1)
            keys, end = _read_keys(line, i)
            if end >= 0 and line[end:end + 1] == "]":
                table = keys
                if table[:2] == ["tool", "watchlight"]:
                    return True
            continue
        keys, end = _read_keys(line, start)
        if end < 0 or line[end:end + 1] != "=" or not keys:
            continue
        path = table + keys
        if path[:2] == ["tool", "watchlight"]:
            return True
        if path == ["tool"] and _inline_has_watchlight(line[end + 1:]):
            return True
    return False




def pyproject_has_watchlight_table(text: str) -> bool:
    """True when ``pyproject.toml`` configures ``tool.watchlight`` in any form:
    a ``[tool.watchlight]`` table (bare or quoted keys), a dotted key such as
    ``tool.watchlight.x = 1``, or an inline table ``tool = {watchlight = ...}``.
    Where the interpreter has ``tomllib`` the file is parsed in full; a file it
    cannot parse raises :class:`ConfigError`, never reads as clean."""
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        tomllib = None
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            raise ConfigError("pyproject.toml is not valid TOML, so it cannot be checked for [tool.watchlight]") from None
        tool = data.get("tool")
        if isinstance(tool, dict) and "watchlight" in tool:
            return True
    return _pyproject_lines_have_watchlight(text)


def _default_scan() -> List[str]:
    return ["."]


@dataclass
class CiConfig:
    root: pathlib.Path
    config_path: Optional[pathlib.Path]
    suites: List[str] = field(default_factory=list)
    scan: List[str] = field(default_factory=_default_scan)
    exclude: List[str] = field(default_factory=list)
    out: str = ".watchlight/ci"
    min_coverage: Optional[float] = None
    strict: bool = False


_KNOWN = {"suites", "scan", "exclude", "out", "min_coverage", "strict"}


def _str_list(value: Any, key: str, where: str) -> List[str]:
    if not isinstance(value, list) or any(not isinstance(v, str) or not v.strip() for v in value):
        raise ConfigError(f"{where}: '{key}' must be an array of non-empty strings")
    return list(value)


def inside_root(root: pathlib.Path, rel: str, key: str, where: str) -> str:
    """``rel`` as a normalised path relative to ``root``; refuses absolute
    paths, paths that leave the root, and characters a path in the evidence
    cannot hold."""
    from .evidence import is_safe_path

    if not is_safe_path(rel):
        raise ConfigError(f"{where}: '{key}' entries must not hold control or non-character code points")
    p = pathlib.PurePosixPath(rel.replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts:
        raise ConfigError(f"{where}: '{key}' entries must be paths inside the project root")
    return p.as_posix()


def check_min_coverage(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        raise ConfigError(f"{where}: min_coverage must be a number from 0 to 100")
    return float(value)


def load_config(config_path: Optional[pathlib.Path], cwd: pathlib.Path) -> CiConfig:
    """Read ``watchlight.toml``. With no ``--config``, ``./watchlight.toml`` is
    used when present; without one the run uses the defaults. A
    ``[tool.watchlight]`` table in ``pyproject.toml`` is refused."""
    explicit = config_path is not None
    path = config_path if explicit else cwd / "watchlight.toml"
    root = (path.parent if path is not None else cwd).resolve()
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = pyproject.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(
                f"pyproject.toml cannot be read ({type(exc).__name__}), so it cannot be "
                "checked for [tool.watchlight]"
            ) from None
        if pyproject_has_watchlight_table(text):
            raise ConfigError(
                "pyproject.toml has a [tool.watchlight] table, which this command does "
                "not read; move the settings to watchlight.toml"
            )
    if not path.exists():
        if explicit:
            raise ConfigError(f"config '{path}' does not exist")
        return CiConfig(root=root, config_path=None)
    where = path.name
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"config '{path}' cannot be read: {type(exc).__name__}") from None
    tables = parse_toml_subset(text, where)
    extra_tables = sorted(t for t in tables if t not in ("", "test"))
    if extra_tables or tables[""]:
        bad = extra_tables[0] if extra_tables else sorted(tables[""])[0]
        raise ConfigError(f"{where}: unknown table or key '{bad}' (settings go under [test])")
    section = tables.get("test", {})
    unknown = sorted(set(section) - _KNOWN)
    if unknown:
        raise ConfigError(f"{where}: unknown key '{unknown[0]}' in [test]")
    cfg = CiConfig(root=root, config_path=path.resolve())
    if "suites" in section:
        cfg.suites = [inside_root(root, s, "suites", where) for s in _str_list(section["suites"], "suites", where)]
    if "scan" in section:
        cfg.scan = [inside_root(root, s, "scan", where) for s in _str_list(section["scan"], "scan", where)]
    if "exclude" in section:
        cfg.exclude = [inside_root(root, s, "exclude", where) for s in _str_list(section["exclude"], "exclude", where)]
    if "out" in section:
        if not isinstance(section["out"], str) or not section["out"].strip():
            raise ConfigError(f"{where}: 'out' must be a non-empty string")
        cfg.out = inside_root(root, section["out"], "out", where)
    if "min_coverage" in section:
        cfg.min_coverage = check_min_coverage(section["min_coverage"], where)
    if "strict" in section:
        if not isinstance(section["strict"], bool):
            raise ConfigError(f"{where}: 'strict' must be true or false")
        cfg.strict = section["strict"]
    return cfg


def check_scan_paths(cfg: CiConfig) -> List[str]:
    """Every scan path must exist under the root, and neither it nor any
    directory on the way to it may be a symlink: a mistyped path would
    otherwise scan nothing and read as a project with no tools. Returns the
    ``exclude`` entries that match nothing (see :func:`check_excludes`)."""
    for entry in cfg.scan:
        current = cfg.root
        parts = [p for p in pathlib.PurePosixPath(entry).parts if p not in (".", "")]
        for part in parts:
            current = current / part
            try:
                mode = os.lstat(current).st_mode
            except FileNotFoundError:
                raise ConfigError(f"scan path '{entry}' does not exist") from None
            except OSError as exc:
                raise ConfigError(f"scan path '{entry}' cannot be read ({type(exc).__name__})") from None
            if stat.S_ISLNK(mode):
                raise ConfigError(f"scan path '{entry}' goes through a symlink, which the scan never follows")
        if not parts and not cfg.root.is_dir():
            raise ConfigError(f"scan path '{entry}' does not exist")
    return check_excludes(cfg)


def _norm(entry: str) -> str:
    return "/".join(p for p in pathlib.PurePosixPath(entry.strip().strip("/")).parts if p != ".")


def check_excludes(cfg: CiConfig) -> List[str]:
    """No ``exclude`` entry may remove a scan path. A bare name matches a
    directory of that name directly under the project root or directly under
    a scan path; a path matches only that path from the root. Returns the
    entries (normalised) that match nothing in this checkout, in config
    order; the run reports each one and carries on."""
    scans = [_norm(s) for s in cfg.scan]
    unmatched: List[str] = []
    for entry in cfg.exclude:
        ex = _norm(entry)
        if "/" in ex:
            candidates = [ex]
        else:
            candidates = [ex] + [f"{s}/{ex}" if s else ex for s in scans]
        matched = []
        for rel in dict.fromkeys(candidates):
            target = cfg.root / rel
            if (target.is_dir() or target.is_file()) and not target.is_symlink():
                matched.append(rel)
        if not matched and (ex or ".") not in unmatched:
            unmatched.append(ex or ".")
        for rel in matched:
            for scan_rel in scans:
                if scan_rel and (scan_rel == rel or scan_rel.startswith(rel + "/")):
                    raise ConfigError(f"exclude '{entry}' removes the scan path '{scan_rel}'")
    return unmatched
