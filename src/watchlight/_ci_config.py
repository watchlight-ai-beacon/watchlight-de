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
    strict = false                      # not-run items fail the run
"""

from __future__ import annotations

import pathlib
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


class ConfigError(ValueError):
    """The configuration cannot be used as written (exit 2)."""


_BARE_KEY = re.compile(r"^[A-Za-z0-9_\-]+$")
_TABLE = re.compile(r"^\[\s*([A-Za-z0-9_\-]+(?:\s*\.\s*[A-Za-z0-9_\-]+)*)\s*\]$")
_INT = re.compile(r"^[+-]?(0|[1-9][0-9_]*)$")
_FLOAT = re.compile(r"^[+-]?(0|[1-9][0-9_]*)(\.[0-9_]+)?([eE][+-]?[0-9_]+)?$")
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


_PYPROJECT_TABLE = re.compile(r"^\s*\[\[?\s*tool\s*\.\s*watchlight\s*(\.|\])", re.M)
_PYPROJECT_INLINE = re.compile(r"^\s*\[\s*tool\s*\]", re.M)
_PYPROJECT_WL_KEY = re.compile(r"^\s*watchlight\s*[.=]", re.M)


def pyproject_has_watchlight_table(text: str) -> bool:
    """True when ``pyproject.toml`` configures ``[tool.watchlight]``."""
    if _PYPROJECT_TABLE.search(text):
        return True
    # `[tool]` followed by `watchlight = {...}` or `watchlight.x = ...`.
    m = _PYPROJECT_INLINE.search(text)
    if m:
        rest = text[m.end():]
        nxt = re.search(r"^\s*\[", rest, re.M)
        body = rest[: nxt.start()] if nxt else rest
        return bool(_PYPROJECT_WL_KEY.search(body))
    return False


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
    paths and paths that leave the root."""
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
            text = pyproject.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            text = ""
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
        cfg.out = section["out"]
    if "min_coverage" in section:
        cfg.min_coverage = check_min_coverage(section["min_coverage"], where)
    if "strict" in section:
        if not isinstance(section["strict"], bool):
            raise ConfigError(f"{where}: 'strict' must be true or false")
        cfg.strict = section["strict"]
    return cfg
