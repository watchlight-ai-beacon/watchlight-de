"""Static governance-coverage scan for ``watchlight test --ci``.

The scan reads source with :func:`ast.parse` and nothing else. It never imports,
compiles to bytecode or executes a scanned file, so a module with side effects
at import time is safe to scan.

Detectors, each with a rule id that the evidence records:

* ``de.gov_tool``: the Developer Edition decorator ``@<gov>.tool(...)``, where
  ``<gov>`` is assigned from ``Watchlight(...)``, ``.as_(...)`` or
  ``.delegate(...)``, or is imported by name (``from watchlight import govern``,
  or a governor another scanned module defines).
* ``langchain.tool``, ``langchain.structured_tool``: LangChain ``@tool`` and
  ``StructuredTool.from_function`` / ``Tool.from_function``.
* ``langchain.create_agent``, ``langgraph.create_react_agent``,
  ``langgraph.tool_node``: agent and ``ToolNode`` construction, with or without
  the Watchlight middleware or handler.
* ``mcp.fastmcp_tool``: FastMCP ``@mcp.tool()``.
* ``mcp.pep_serve``: the Watchlight MCP PEP started with ``watchlight_mcp.serve``.
* ``mcp.config``: MCP server config files (``.mcp.json``, ``mcp.json``,
  ``claude_desktop_config.json``, ``mcp_config.json``).

A file that imports a framework Watchlight supports but this scan has no
detector for yields a finding with ``no_detector``; it never counts toward
coverage. A file the scan cannot parse yields ``parse_error``.
"""

from __future__ import annotations

import ast
import json
import os
import pathlib
import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .evidence import NAME_RE

#: Directories never scanned, wherever they appear.
DEFAULT_EXCLUDES = (
    ".git", ".hg", ".svn", ".venv", "venv", "env", "node_modules", "__pycache__",
    ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache", "build", "dist",
    "site-packages", ".watchlight", ".eggs",
)

#: The largest file the scan reads. A larger one is skipped and reported.
MAX_FILE_BYTES = 2 * 1024 * 1024

MCP_CONFIG_NAMES = frozenset(
    {".mcp.json", "mcp.json", "claude_desktop_config.json", "mcp_config.json"}
)

#: Frameworks Watchlight supports that this release has no detector for,
#: keyed by the import that identifies them.
NO_DETECTOR_FRAMEWORKS: Dict[str, str] = {
    "google.adk": "google-adk",
    "claude_agent_sdk": "claude-agent-sdk",
    "deepagents": "deepagents",
    "agent_framework": "microsoft-agent-framework",
    "pydantic_ai": "pydantic-ai",
    "strands": "strands-agents",
}

_AGENT_FACTORIES = {
    "create_agent": ("langchain.create_agent", 1),
    "create_react_agent": ("langgraph.create_react_agent", 1),
    "ToolNode": ("langgraph.tool_node", 0),
}
_INVOKE_METHODS = {
    "invoke", "ainvoke", "stream", "astream", "batch", "abatch", "with_config",
    "astream_events", "stream_events",
}
_PEP_FUNCS = {"serve", "serve_stdio", "serve_background"}
_WATCHLIGHT_WORD = re.compile(r"(?i)watchlight|governed_plugin")


@dataclass
class Tool:
    rule: str
    path: str
    line: int
    name: Optional[str]          # tool name when it is a resolvable plain name
    fn: Optional[str]            # the Python identifier that defines it
    governed: Optional[bool]     # True / False, None = cannot tell statically
    refs: Set[str] = field(default_factory=set)

    @property
    def subject(self) -> str:
        if self.name:
            return self.name
        if self.fn and NAME_RE.match(self.fn):
            return self.fn
        return "unnamed"

    @property
    def source(self) -> str:
        return f"{self.path}:{self.line}"


@dataclass
class Site:
    rule: str
    source: str
    subject: str
    governed: Optional[bool]
    kind: str                    # "agent", "pep" or "mcp_config"
    tool_refs: Set[str] = field(default_factory=set)
    tools_dynamic: bool = False


@dataclass
class Finding:
    code: str                    # "no_detector" or "parse_error"
    source: str
    subject: str
    framework: str = ""


@dataclass
class ScanResult:
    tools: List[Tool] = field(default_factory=list)
    sites: List[Site] = field(default_factory=list)
    findings: List[Finding] = field(default_factory=list)
    files_scanned: int = 0
    skipped_large: int = 0

    @property
    def detector_ran(self) -> bool:
        """True when some detector found a tool to measure coverage over."""
        return bool(self.tools)

    @property
    def governed_tools(self) -> int:
        return sum(1 for t in self.tools if t.governed is True)


# --------------------------------------------------------------------------- #
# Walking the tree
# --------------------------------------------------------------------------- #

def _rel(path: pathlib.Path, root: pathlib.Path) -> str:
    return path.relative_to(root).as_posix()


def iter_files(
    root: pathlib.Path, paths: Sequence[str], excludes: Iterable[str]
) -> Tuple[List[pathlib.Path], List[pathlib.Path]]:
    """Python files and MCP config files under ``paths`` (relative to ``root``),
    sorted, without following symlinks and skipping excluded directories.
    An exclude is a directory name, or a path relative to ``root``."""
    names = set(DEFAULT_EXCLUDES)
    rel_excludes: Set[str] = set()
    for ex in excludes:
        ex = ex.strip().strip("/")
        if not ex:
            continue
        (rel_excludes if "/" in ex else names).add(ex)
    py: Set[pathlib.Path] = set()
    cfg: Set[pathlib.Path] = set()

    def excluded_rel(p: pathlib.Path) -> bool:
        rel = _rel(p, root)
        return any(rel == ex or rel.startswith(ex + "/") for ex in rel_excludes)

    for start in paths:
        base = (root / start)
        if base.is_symlink() or not base.exists():
            continue
        if base.is_file():
            if base.suffix == ".py":
                py.add(base)
            elif base.name in MCP_CONFIG_NAMES:
                cfg.add(base)
            continue
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            d = pathlib.Path(dirpath)
            dirnames[:] = sorted(
                n for n in dirnames
                if n not in names and not (d / n).is_symlink() and not excluded_rel(d / n)
            )
            for fname in filenames:
                f = d / fname
                if f.is_symlink() or excluded_rel(f):
                    continue
                if fname.endswith(".py"):
                    py.add(f)
                elif fname in MCP_CONFIG_NAMES:
                    cfg.add(f)
    return sorted(py), sorted(cfg)


def _module_names(rel: str) -> List[str]:
    """Every dotted name a module at ``rel`` could be imported as."""
    parts = rel[:-3].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return [".".join(parts[i:]) for i in range(len(parts)) if parts[i:]]


# --------------------------------------------------------------------------- #
# Per-file analysis
# --------------------------------------------------------------------------- #

def _terminal(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _dotted(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _str_const(node: Optional[ast.AST]) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _arg(call: ast.Call, index: int, keyword: str) -> Optional[ast.AST]:
    for kw in call.keywords:
        if kw.arg == keyword:
            return kw.value
    if 0 <= index < len(call.args) and not any(
        isinstance(a, ast.Starred) for a in call.args[: index + 1]
    ):
        return call.args[index]
    return None


def _assign_targets(node: ast.AST) -> List[Tuple[str, ast.AST]]:
    """``(name, value)`` for simple-name assignments, and ``with ... as name``."""
    out: List[Tuple[str, ast.AST]] = []
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name):
                out.append((t.id, node.value))
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and node.value is not None:
        if isinstance(node.target, ast.Name):
            out.append((node.target.id, node.value))
    elif isinstance(node, (ast.With, ast.AsyncWith)):
        for item in node.items:
            if isinstance(item.optional_vars, ast.Name):
                out.append((item.optional_vars.id, item.context_expr))
    elif isinstance(node, ast.NamedExpr):
        if isinstance(node.target, ast.Name):
            out.append((node.target.id, node.value))
    return out



@dataclass
class _File:
    rel: str
    tree: ast.Module
    modules: Set[str] = field(default_factory=set)            # every imported module
    first_import: Dict[str, int] = field(default_factory=dict)
    from_imports: Dict[str, Tuple[str, str]] = field(default_factory=dict)  # local -> (module, name)
    module_alias: Dict[str, str] = field(default_factory=dict)  # local -> module
    assigns: List[Tuple[str, ast.AST]] = field(default_factory=list)
    module_level: Set[str] = field(default_factory=set)
    govs: Set[str] = field(default_factory=set)
    tainted: Set[str] = field(default_factory=set)


def _resolve_from(rel: str, level: int, module: Optional[str]) -> str:
    if level == 0:
        return module or ""
    pkg = rel[:-3].split("/")[:-1]
    if level > 1:
        pkg = pkg[: len(pkg) - (level - 1)] if level - 1 <= len(pkg) else []
    parts = pkg + ([module] if module else [])
    return ".".join(p for p in parts if p)


def _load(path: pathlib.Path, rel: str) -> Optional[_File]:
    source = path.read_bytes()
    tree = ast.parse(source, filename=rel)
    f = _File(rel=rel, tree=tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                f.modules.add(alias.name)
                f.first_import.setdefault(alias.name, node.lineno)
                if alias.asname:
                    f.module_alias[alias.asname] = alias.name
                else:
                    top = alias.name.split(".")[0]
                    f.module_alias.setdefault(top, top)
        elif isinstance(node, ast.ImportFrom):
            mod = _resolve_from(rel, node.level, node.module)
            f.modules.add(mod)
            f.first_import.setdefault(mod, node.lineno)
            for alias in node.names:
                if alias.name == "*":
                    continue
                f.from_imports[alias.asname or alias.name] = (mod, alias.name)
                f.modules.add(f"{mod}.{alias.name}" if mod else alias.name)
        f.assigns.extend(_assign_targets(node))
    for node in tree.body:
        for name, _ in _assign_targets(node):
            f.module_level.add(name)
    return f


def _module_is(mod: str, *prefixes: str) -> bool:
    return any(mod == p or mod.startswith(p + ".") for p in prefixes)


def _imports_any(f: _File, *prefixes: str) -> bool:
    return any(_module_is(m, *prefixes) for m in f.modules)


class _Project:
    def __init__(self) -> None:
        self.files: List[_File] = []
        self.by_module: Dict[str, List[_File]] = {}

    def add(self, f: _File) -> None:
        self.files.append(f)
        for name in _module_names(f.rel):
            self.by_module.setdefault(name, []).append(f)

    # -- governors ---------------------------------------------------------- #

    def _is_watchlight_class(self, f: _File, func: ast.AST) -> bool:
        if isinstance(func, ast.Name):
            src = f.from_imports.get(func.id)
            return func.id == "Watchlight" if src is None else (
                _module_is(src[0], "watchlight") and src[1] == "Watchlight"
            )
        if isinstance(func, ast.Attribute) and func.attr == "Watchlight":
            base = _dotted(func.value)
            return base is not None and _module_is(f.module_alias.get(base, base), "watchlight")
        return False

    def is_gov(self, f: _File, node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in f.govs
        if isinstance(node, ast.Attribute) and node.attr == "govern":
            base = _dotted(node.value)
            return base is not None and _module_is(f.module_alias.get(base, base), "watchlight")
        if isinstance(node, ast.Call):
            if self._is_watchlight_class(f, node.func):
                return True
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("as_", "delegate"):
                return self.is_gov(f, node.func.value)
        return False

    def resolve_govs(self) -> None:
        changed = True
        while changed:
            changed = False
            for f in self.files:
                for local, (mod, name) in f.from_imports.items():
                    if local in f.govs:
                        continue
                    if (_module_is(mod, "watchlight") and name == "govern") or any(
                        name in other.govs and name in other.module_level
                        for other in self.by_module.get(mod, [])
                    ):
                        f.govs.add(local)
                        changed = True
                for name, value in f.assigns:
                    if name not in f.govs and self.is_gov(f, value):
                        f.govs.add(name)
                        changed = True

    # -- Watchlight references (middleware, handlers, plugins) -------------- #

    def mentions_watchlight(self, f: _File, node: ast.AST) -> bool:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name):
                if sub.id in f.tainted or sub.id in f.govs or _WATCHLIGHT_WORD.search(sub.id):
                    return True
            elif isinstance(sub, ast.Attribute) and _WATCHLIGHT_WORD.search(sub.attr):
                return True
        return False

    def resolve_taint(self) -> None:
        for f in self.files:
            for local, (mod, _name) in f.from_imports.items():
                if _module_is(mod, "watchlight") or mod.startswith("watchlight_"):
                    f.tainted.add(local)
            for local, mod in f.module_alias.items():
                if _module_is(mod, "watchlight") or mod.startswith("watchlight_"):
                    f.tainted.add(local)
            changed = True
            while changed:
                changed = False
                for name, value in f.assigns:
                    if name not in f.tainted and self.mentions_watchlight(f, value):
                        f.tainted.add(name)
                        changed = True


# --------------------------------------------------------------------------- #
# Detectors
# --------------------------------------------------------------------------- #

def _safe(value: Optional[str]) -> Optional[str]:
    return value if value is not None and NAME_RE.match(value) else None


def _gov_tool_call(project: _Project, f: _File, node: ast.AST) -> Optional[ast.Call]:
    """The ``<gov>.tool(...)`` call when ``node`` is one."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "tool"
        and project.is_gov(f, node.func.value)
    ):
        return node
    return None


def _de_core(project: _Project, f: _File, out: ScanResult) -> Set[int]:
    """``@<gov>.tool("intent")`` and ``<gov>.tool("intent")(fn)``. Returns the
    ids of the function nodes it claimed, so other detectors skip them."""
    claimed: Set[int] = set()

    def add(call: ast.Call, fn: Optional[str], line: int) -> None:
        intent = _str_const(_arg(call, 0, "intent"))
        name = _safe(intent)
        out.tools.append(Tool(
            rule="de.gov_tool", path=f.rel, line=line, name=name, fn=fn,
            governed=True if name else None,
        ))

    for node in ast.walk(f.tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                call = _gov_tool_call(project, f, dec)
                if call is not None:
                    add(call, node.name, node.lineno)
                    claimed.add(id(node))
                    break
        elif isinstance(node, ast.Call):
            inner = _gov_tool_call(project, f, node.func)
            if inner is not None:
                target = node.args[0] if node.args else None
                add(inner, target.id if isinstance(target, ast.Name) else None, node.lineno)
    return claimed


def _is_langchain_tool_decorator(f: _File, dec: ast.AST) -> Optional[ast.AST]:
    func = dec.func if isinstance(dec, ast.Call) else dec
    if isinstance(func, ast.Name) and func.id in f.from_imports:
        mod, name = f.from_imports[func.id]
        if name == "tool" and mod.startswith(("langchain", "langgraph")):
            return dec
    if isinstance(func, ast.Attribute) and func.attr == "tool":
        base = _dotted(func.value)
        if base and f.module_alias.get(base, base).startswith("langchain"):
            return dec
    return None


def _langchain_tools(f: _File, out: ScanResult, claimed: Set[int]) -> List[Tool]:
    found: List[Tool] = []
    if not any(m.startswith(("langchain", "langgraph")) for m in f.modules):
        return found
    for node in ast.walk(f.tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and id(node) not in claimed:
            for dec in node.decorator_list:
                if _is_langchain_tool_decorator(f, dec) is None:
                    continue
                name: Optional[str] = node.name
                if isinstance(dec, ast.Call):
                    lit = _arg(dec, 0, "name_or_callable")
                    if lit is not None:
                        name = _str_const(lit)
                t = Tool(rule="langchain.tool", path=f.rel, line=node.lineno,
                         name=_safe(name), fn=node.name, governed=False, refs={node.name})
                if t.name is None:
                    t.governed = None
                found.append(t)
                break
    # StructuredTool.from_function(...) / Tool.from_function(...) / Tool(...)
    for target, value in f.assigns:
        if not isinstance(value, ast.Call):
            continue
        func = value.func
        is_factory = (
            isinstance(func, ast.Attribute) and func.attr == "from_function"
            and _terminal(func.value) in ("StructuredTool", "Tool")
        ) or (_terminal(func) in ("StructuredTool", "Tool") and not isinstance(func, ast.Attribute))
        if not is_factory:
            continue
        name_node = _arg(value, -1, "name")
        fn_node = _arg(value, -1, "func")
        name = _str_const(name_node) if name_node is not None else (
            fn_node.id if isinstance(fn_node, ast.Name) else None
        )
        t = Tool(rule="langchain.structured_tool", path=f.rel, line=value.lineno,
                 name=_safe(name), fn=target, governed=False, refs={target})
        if t.name is None:
            t.governed = None
        found.append(t)
    out.tools.extend(found)
    return found


def _agent_sites(project: _Project, f: _File, out: ScanResult) -> None:
    if not any(m.startswith(("langchain", "langgraph")) for m in f.modules):
        return
    assigned: Dict[int, str] = {}
    for name, value in f.assigns:
        assigned[id(value)] = name
    for node in ast.walk(f.tree):
        if not isinstance(node, ast.Call):
            continue
        term = _terminal(node.func)
        if term not in _AGENT_FACTORIES:
            continue
        rule, tools_index = _AGENT_FACTORIES[term]
        tools_node = _arg(node, tools_index, "tools")
        # The tools list is not where governance is wired: a tool whose name
        # happens to contain "watchlight" must not mark the agent governed.
        governed = any(
            project.mentions_watchlight(f, part)
            for part in [*node.args, *(kw.value for kw in node.keywords)]
            if part is not tools_node
        )
        var = assigned.get(id(node))
        if not governed and var:
            for other in ast.walk(f.tree):
                if (
                    isinstance(other, ast.Call)
                    and isinstance(other.func, ast.Attribute)
                    and other.func.attr in _INVOKE_METHODS
                    and isinstance(other.func.value, ast.Name)
                    and other.func.value.id == var
                    and project.mentions_watchlight(f, other)
                ):
                    governed = True
                    break
        site = Site(rule=rule, source=f"{f.rel}:{node.lineno}",
                    subject=_safe(var) or term, governed=governed, kind="agent")
        if isinstance(tools_node, (ast.List, ast.Tuple)):
            for elt in tools_node.elts:
                if isinstance(elt, ast.Name):
                    site.tool_refs.add(elt.id)
                else:
                    site.tools_dynamic = True
        elif tools_node is not None:
            site.tools_dynamic = True
        out.sites.append(site)


def _fastmcp(project: _Project, f: _File, out: ScanResult, claimed: Set[int]) -> List[Tool]:
    found: List[Tool] = []
    if not _imports_any(f, "mcp", "fastmcp"):
        return found
    servers = {
        name for name, value in f.assigns
        if isinstance(value, ast.Call) and _terminal(value.func) == "FastMCP"
    }
    for node in ast.walk(f.tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or id(node) in claimed:
            continue
        for dec in node.decorator_list:
            func = dec.func if isinstance(dec, ast.Call) else dec
            if not (
                isinstance(func, ast.Attribute) and func.attr == "tool"
                and isinstance(func.value, ast.Name) and func.value.id in servers
            ):
                continue
            name: Optional[str] = node.name
            if isinstance(dec, ast.Call):
                lit = _arg(dec, 0, "name")
                if lit is not None:
                    name = _str_const(lit)
            t = Tool(rule="mcp.fastmcp_tool", path=f.rel, line=node.lineno,
                     name=_safe(name), fn=node.name, governed=False)
            if t.name is None:
                t.governed = None
            found.append(t)
            break
    out.tools.extend(found)
    return found


def _pep(f: _File, out: ScanResult) -> None:
    if not _imports_any(f, "watchlight_mcp"):
        return
    for node in ast.walk(f.tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        hit = False
        if isinstance(func, ast.Attribute) and func.attr in _PEP_FUNCS:
            base = _dotted(func.value)
            hit = base is not None and _module_is(f.module_alias.get(base, base), "watchlight_mcp")
        elif isinstance(func, ast.Name) and func.id in f.from_imports:
            mod, name = f.from_imports[func.id]
            hit = _module_is(mod, "watchlight_mcp") and name in _PEP_FUNCS
        if hit:
            server = _safe(_str_const(_arg(node, -1, "upstream_server")))
            out.sites.append(Site(rule="mcp.pep_serve", source=f"{f.rel}:{node.lineno}",
                                  subject=server or "watchlight_mcp", governed=True, kind="pep"))


def _no_detector(f: _File, out: ScanResult) -> None:
    seen: Set[str] = set()
    for prefix, label in sorted(NO_DETECTOR_FRAMEWORKS.items()):
        lines = [ln for mod, ln in f.first_import.items() if _module_is(mod, prefix)]
        if lines and label not in seen:
            seen.add(label)
            out.findings.append(Finding(code="no_detector", source=f"{f.rel}:{min(lines)}",
                                        subject=label, framework=label))


def _mcp_config(path: pathlib.Path, rel: str, out: ScanResult) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError):
        out.findings.append(Finding(code="parse_error", source=rel, subject=path.name))
        return
    if not isinstance(data, dict):
        return
    servers = data.get("mcpServers", data.get("servers"))
    if not isinstance(servers, dict):
        return
    for index, (name, spec) in enumerate(servers.items()):
        governed = False
        if isinstance(spec, dict):
            fields: List[str] = []
            for key in ("command", "url"):
                if isinstance(spec.get(key), str):
                    fields.append(spec[key])
            if isinstance(spec.get("args"), list):
                fields.extend(a for a in spec["args"] if isinstance(a, str))
            governed = any(_WATCHLIGHT_WORD.search(v) for v in fields)
        out.sites.append(Site(rule="mcp.config", source=f"{rel}#{index}",
                              subject=_safe(name) or f"server-{index}",
                              governed=True if governed else None, kind="mcp_config"))


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def scan(
    root: pathlib.Path,
    paths: Sequence[str] = (".",),
    excludes: Iterable[str] = (),
) -> ScanResult:
    """Scan ``paths`` under ``root``. Reads files; never imports or runs them."""
    root = root.resolve()
    out = ScanResult()
    py_files, cfg_files = iter_files(root, paths, excludes)
    project = _Project()
    for path in py_files:
        rel = _rel(path, root)
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                out.skipped_large += 1
                continue
            f = _load(path, rel)
        except (SyntaxError, ValueError, RecursionError, MemoryError, OSError):
            out.findings.append(Finding(code="parse_error", source=rel, subject=path.name))
            continue
        out.files_scanned += 1
        if f is not None:
            project.add(f)
    project.resolve_govs()
    project.resolve_taint()

    lc_tools: List[Tool] = []
    mcp_tools: List[Tool] = []
    for f in project.files:
        claimed = _de_core(project, f, out)
        lc_tools += _langchain_tools(f, out, claimed)
        _agent_sites(project, f, out)
        mcp_tools += _fastmcp(project, f, out, claimed)
        _pep(f, out)
        _no_detector(f, out)
    for path in cfg_files:
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                out.skipped_large += 1
                continue
        except OSError:
            continue
        out.files_scanned += 1
        _mcp_config(path, _rel(path, root), out)

    # LangChain tools are governed through the agent or ToolNode they are given to.
    agents = [s for s in out.sites if s.kind == "agent"]
    governed_dynamic = any(s.governed and s.tools_dynamic for s in agents)
    for t in lc_tools:
        if t.governed is None:
            continue
        refs = [s for s in agents if t.refs & s.tool_refs]
        if any(s.governed for s in refs):
            t.governed = True
        elif not refs and governed_dynamic:
            t.governed = None
        else:
            t.governed = False
    # A FastMCP tool is governed in code only through @<gov>.tool (claimed above).
    # When the project also starts the Watchlight MCP PEP, the scan cannot link
    # the server to it, so the tool is left undecided rather than ungoverned.
    pep_present = any(s.kind in ("pep", "mcp_config") and s.governed for s in out.sites)
    if pep_present:
        for t in mcp_tools:
            if t.governed is False:
                t.governed = None
    return out
