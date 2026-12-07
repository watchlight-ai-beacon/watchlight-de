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

from .evidence import is_name, is_safe_path, safe_path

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

# Governance is recognised only by these symbols, imported from the Watchlight
# package that defines them. A name that merely contains "watchlight" proves
# nothing, and an unrecognised middleware or handler leaves the site unverified.
#: LangChain ``create_agent(middleware=[...])``.
KNOWN_MIDDLEWARE = {
    "WatchlightGateMiddleware": "watchlight_langchain",
    "WatchlightLifecycleMiddleware": "watchlight_langchain",
    "WatchlightChildLifecycleMiddleware": "watchlight_langchain",
}
#: LangGraph callbacks (``config={"callbacks": [...]}``).
KNOWN_HANDLERS = {
    "WatchlightCallbackHandler": "watchlight_langgraph",
    "WatchlightAsyncCallbackHandler": "watchlight_langgraph",
}
#: Plugins whose run handle hands out a handler (``handle.callback_handler()``).
KNOWN_PLUGINS = {
    "WatchlightLangGraphPlugin": "watchlight_langgraph",
    "governed_plugin": "watchlight.langgraph",
}
#: Agent factories that govern the agent they build; tools are argument 1.
GOVERNED_FACTORIES = {
    "create_governed_agent": "watchlight_langchain",
    "create_governed_subagent": "watchlight_langchain",
}
_PYTHON_COMMAND = re.compile(r"\Apython(3(\.[0-9]+)?)?(\.exe)?\Z")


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
        if is_name(self.fn):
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
    tools: List["Tool"] = field(default_factory=list)
    tools_dynamic: bool = False


@dataclass
class Finding:
    code: str                    # no_detector, parse_error, file_too_large, excluded_dir
    source: str
    subject: str
    framework: str = ""
    rule: str = ""


@dataclass
class ScanResult:
    tools: List[Tool] = field(default_factory=list)
    sites: List[Site] = field(default_factory=list)
    findings: List[Finding] = field(default_factory=list)
    files_scanned: int = 0
    skipped_large: int = 0
    #: Policy files the project's own code loads, as paths from the root.
    project_policy_files: Set[str] = field(default_factory=set)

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


#: How many directory entries the scan reads to decide whether an excluded
#: directory holds Python files. A directory still unread at the bound is
#: reported as if it did, so nothing is skipped without a trace.
_EXCLUDED_PROBE_LIMIT = 20000


def _holds_python(directory: pathlib.Path) -> bool:
    seen = 0
    for dirpath, dirnames, filenames in os.walk(directory, followlinks=False):
        seen += len(dirnames) + len(filenames)
        if any(name.endswith(".py") for name in filenames) or seen > _EXCLUDED_PROBE_LIMIT:
            return True
    return False


def _is_virtualenv(directory: pathlib.Path) -> bool:
    marker = directory / "pyvenv.cfg"
    return marker.is_file() and not marker.is_symlink()


@dataclass
class _Walk:
    py: List[pathlib.Path]
    cfg: List[pathlib.Path]
    excluded: List[Tuple[pathlib.Path, str]]   # (directory, rule) holding Python files


def iter_files(
    root: pathlib.Path, paths: Sequence[str], excludes: Iterable[str]
) -> _Walk:
    """Python files and MCP config files under ``paths`` (relative to ``root``),
    sorted, without following symlinks.

    The default excludes (:data:`DEFAULT_EXCLUDES`) apply to directories directly
    under the project root or directly under a scan path, not deeper. A
    virtual environment (a directory holding ``pyvenv.cfg``) and any directory
    named ``site-packages`` are skipped at any depth. A
    configured exclude is a directory name (skipped at any depth) or a path
    relative to ``root``. Every skipped directory that holds Python files is
    returned, so the run can report it."""
    names: Set[str] = set()
    rel_excludes: Set[str] = set()
    for ex in excludes:
        ex = ex.strip().strip("/")
        if not ex:
            continue
        (rel_excludes if "/" in ex else names).add(ex)
    py: Set[pathlib.Path] = set()
    cfg: Set[pathlib.Path] = set()
    excluded: Dict[pathlib.Path, str] = {}
    tops = {root}

    def skip_rule(d: pathlib.Path, name: str) -> Optional[str]:
        child = d / name
        rel = _rel(child, root)
        if any(rel == ex or rel.startswith(ex + "/") for ex in rel_excludes) or name in names:
            return "scan.config_exclude"
        if name in DEFAULT_EXCLUDES and d in tops:
            return "scan.default_exclude"
        if name == "site-packages" or _is_virtualenv(child):
            return "scan.virtualenv"
        return None

    for start in paths:
        base = root / start
        if base.is_symlink() or not base.exists():
            continue
        if base.is_file():
            if base.suffix == ".py":
                py.add(base)
            elif base.name in MCP_CONFIG_NAMES:
                cfg.add(base)
            continue
        tops.add(base)
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            d = pathlib.Path(dirpath)
            keep = []
            for n in sorted(dirnames):
                if (d / n).is_symlink():
                    continue
                rule = skip_rule(d, n)
                if rule is None:
                    keep.append(n)
                elif d / n not in excluded and _holds_python(d / n):
                    excluded[d / n] = rule
            dirnames[:] = keep
            for fname in filenames:
                f = d / fname
                if f.is_symlink():
                    continue
                rel = _rel(f, root)
                if any(rel == ex or rel.startswith(ex + "/") for ex in rel_excludes):
                    continue
                if fname.endswith(".py"):
                    py.add(f)
                elif fname in MCP_CONFIG_NAMES:
                    cfg.add(f)
    return _Walk(sorted(py), sorted(cfg), sorted(excluded.items()))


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
    #: name -> "middleware", "handler" or "plugin", for Watchlight values only
    kinds: Dict[str, str] = field(default_factory=dict)
    tools: List[Tool] = field(default_factory=list)


def _resolve_from(rel: str, level: int, module: Optional[str]) -> str:
    if level == 0:
        return module or ""
    pkg = rel[:-3].split("/")[:-1]
    if level > 1:
        pkg = pkg[: len(pkg) - (level - 1)] if level - 1 <= len(pkg) else []
    parts = pkg + ([module] if module else [])
    return ".".join(p for p in parts if p)


def _load(path: pathlib.Path, rel: str) -> _File:
    source = path.read_bytes()
    tree = ast.parse(source, filename="<scanned>")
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


def _symbol(f: _File, node: ast.AST, table: Dict[str, str]) -> Optional[str]:
    """The name in ``table`` that ``node`` refers to, when it is imported from
    the module ``table`` names for it (``from mod import Name`` or
    ``mod.Name``)."""
    if isinstance(node, ast.Name) and node.id in f.from_imports:
        mod, name = f.from_imports[node.id]
        if name in table and _module_is(mod, table[name]):
            return name
    if isinstance(node, ast.Attribute) and node.attr in table:
        base = _dotted(node.value)
        if base is not None and _module_is(f.module_alias.get(base, base), table[node.attr]):
            return node.attr
    return None


def _unwrap(node: ast.AST) -> ast.AST:
    while isinstance(node, ast.Await):
        node = node.value
    return node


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
            return src is not None and _module_is(src[0], "watchlight") and src[1] == "Watchlight"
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

    # -- Watchlight middleware, handlers and plugins ------------------------ #

    def kind_of(self, f: _File, node: ast.AST) -> Optional[str]:
        """``"middleware"``, ``"handler"`` or ``"plugin"`` when ``node`` is a
        known Watchlight value, else None."""
        node = _unwrap(node)
        if isinstance(node, ast.Name):
            return f.kinds.get(node.id)
        if isinstance(node, ast.Call):
            if _symbol(f, node.func, KNOWN_MIDDLEWARE):
                return "middleware"
            if _symbol(f, node.func, KNOWN_HANDLERS):
                return "handler"
            if _symbol(f, node.func, KNOWN_PLUGINS):
                return "plugin"
            func = node.func
            if isinstance(func, ast.Attribute) and self.kind_of(f, func.value) == "plugin":
                if func.attr == "callback_handler":
                    return "handler"
                if func.attr == "start_run":
                    return "plugin"   # the run handle hands out handlers too
        return None

    def resolve_kinds(self) -> None:
        for f in self.files:
            changed = True
            while changed:
                changed = False
                for name, value in f.assigns:
                    kind = self.kind_of(f, value)
                    if kind and f.kinds.get(name) != kind:
                        f.kinds[name] = kind
                        changed = True

    def resolve_tool_ref(self, f: _File, name: str) -> List[Tool]:
        """Tools ``name`` refers to in ``f``: one defined in the same module, or
        one imported by name from a scanned module."""
        local = [t for t in f.tools if name in t.refs]
        if local:
            return local
        if name in f.from_imports:
            mod, orig = f.from_imports[name]
            return [t for other in self.by_module.get(mod, []) for t in other.tools if orig in t.refs]
        return []


# --------------------------------------------------------------------------- #
# Detectors
# --------------------------------------------------------------------------- #

def _safe(value: Optional[str]) -> Optional[str]:
    return value if is_name(value) else None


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


def _policy_refs(project: _Project, f: _File, root: pathlib.Path, out: ScanResult) -> None:
    """Policy files the project's code loads: ``<gov>.load("...")``, the PEP's
    ``policy_files=[...]`` and ``governed_plugin(policies="...")``, as literals."""
    literals: List[str] = []
    for node in ast.walk(f.tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in ("load", "reload") and project.is_gov(f, func.value):
            lit = _str_const(_arg(node, 0, "path"))
            if lit:
                literals.append(lit)
        if _symbol(f, func, KNOWN_PLUGINS) == "governed_plugin":
            lit = _str_const(_arg(node, 0, "policies"))
            if lit:
                literals.append(lit)
        if _pep_call(f, node):
            files = _arg(node, -1, "policy_files")
            if isinstance(files, (ast.List, ast.Tuple)):
                literals.extend(v for v in (_str_const(e) for e in files.elts) if v)
    here = (root / f.rel).parent
    for lit in literals:
        for base in (root, here):
            try:
                candidate = (base / lit).resolve()
                rel = candidate.relative_to(root).as_posix()
            except (ValueError, OSError, RuntimeError):
                continue
            if candidate.is_file():
                out.project_policy_files.add(rel)
                break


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
    f.tools.extend(found)
    out.tools.extend(found)
    return found


def _list_verdict(project: _Project, f: _File, node: Optional[ast.AST], kind: str) -> Optional[bool]:
    """For a ``middleware=`` or ``callbacks`` value: True when it holds a known
    Watchlight value of ``kind``, None when it holds something the scan cannot
    resolve, False when it is absent or empty."""
    if node is None:
        return False
    node = _unwrap(node)
    if isinstance(node, (ast.List, ast.Tuple)):
        if any(project.kind_of(f, e) == kind for e in node.elts):
            return True
        return None if node.elts else False
    if project.kind_of(f, node) == kind:
        return True
    return None


def _callbacks_in(project: _Project, f: _File, call: ast.Call, config_index: int) -> Optional[bool]:
    """The callbacks a call passes, through ``callbacks=`` or a ``config``
    mapping: True, None (unresolvable) or False (none)."""
    verdicts: List[Optional[bool]] = []
    cb = _arg(call, -1, "callbacks")
    if cb is not None:
        verdicts.append(_list_verdict(project, f, cb, "handler"))
    config = _arg(call, config_index, "config")
    if config is not None:
        config = _unwrap(config)
        if isinstance(config, ast.Dict):
            for k, v in zip(config.keys, config.values):
                if k is None:
                    verdicts.append(None)          # **spread: unresolvable
                elif _str_const(k) == "callbacks":
                    verdicts.append(_list_verdict(project, f, v, "handler"))
        else:
            verdicts.append(None)
    return _combine_any(verdicts)


def _combine_any(verdicts: Iterable[Optional[bool]]) -> Optional[bool]:
    vs = list(verdicts)
    if any(v is True for v in vs):
        return True
    if any(v is None for v in vs):
        return None
    return False


def _agent_sites(project: _Project, f: _File, out: ScanResult) -> None:
    if not any(m.startswith(("langchain", "langgraph", "watchlight_langchain")) for m in f.modules):
        return
    assigned: Dict[int, str] = {}
    for name, value in f.assigns:
        assigned[id(_unwrap(value))] = name
    for node in ast.walk(f.tree):
        if not isinstance(node, ast.Call):
            continue
        term = _terminal(node.func)
        factory = _symbol(f, node.func, GOVERNED_FACTORIES)
        if factory:
            rule, tools_index = "watchlight_langchain.create_governed_agent", 1
        elif term in _AGENT_FACTORIES:
            rule, tools_index = _AGENT_FACTORIES[term]
        else:
            continue
        tools_node = _arg(node, tools_index, "tools")
        var = assigned.get(id(node))
        if factory:
            governed: Optional[bool] = True
        else:
            verdicts = [_list_verdict(project, f, _arg(node, -1, "middleware"), "middleware")]
            verdicts.append(_callbacks_in(project, f, node, -1))
            if var:
                for other in ast.walk(f.tree):
                    if (
                        isinstance(other, ast.Call)
                        and isinstance(other.func, ast.Attribute)
                        and other.func.attr in _INVOKE_METHODS
                        and isinstance(other.func.value, ast.Name)
                        and other.func.value.id == var
                    ):
                        index = 0 if other.func.attr == "with_config" else 1
                        verdicts.append(_callbacks_in(project, f, other, index))
            governed = _combine_any(verdicts)
        site = Site(rule=rule, source=f"{f.rel}:{node.lineno}",
                    subject=_safe(var) or term or "agent", governed=governed, kind="agent")
        if isinstance(tools_node, (ast.List, ast.Tuple)):
            for elt in tools_node.elts:
                if isinstance(elt, ast.Name):
                    site.tools.extend(project.resolve_tool_ref(f, elt.id))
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


def _pep_call(f: _File, node: ast.Call) -> Optional[str]:
    """The PEP entry point ``node`` calls (``serve``, ``serve_stdio`` or
    ``serve_background`` from ``watchlight_mcp``), else None."""
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in _PEP_FUNCS:
        base = _dotted(func.value)
        if base is not None and _module_is(f.module_alias.get(base, base), "watchlight_mcp"):
            return func.attr
    elif isinstance(func, ast.Name) and func.id in f.from_imports:
        mod, name = f.from_imports[func.id]
        if _module_is(mod, "watchlight_mcp") and name in _PEP_FUNCS:
            return name
    return None


@dataclass
class _Pep:
    rel: str
    func: str
    listen_addr: Optional[str]


def _pep(f: _File, out: ScanResult, peps: List[_Pep]) -> None:
    if not _imports_any(f, "watchlight_mcp"):
        return
    for node in ast.walk(f.tree):
        if not isinstance(node, ast.Call):
            continue
        func = _pep_call(f, node)
        if func:
            server = _safe(_str_const(_arg(node, -1, "upstream_server")))
            peps.append(_Pep(f.rel, func, _str_const(_arg(node, -1, "listen_addr"))))
            out.sites.append(Site(rule="mcp.pep_serve", source=f"{f.rel}:{node.lineno}",
                                  subject=server or "watchlight_mcp", governed=True, kind="pep"))


def _no_detector(f: _File, out: ScanResult) -> None:
    seen: Set[str] = set()
    for prefix, label in sorted(NO_DETECTOR_FRAMEWORKS.items()):
        lines = [ln for mod, ln in f.first_import.items() if _module_is(mod, prefix)]
        if lines and label not in seen:
            seen.add(label)
            out.findings.append(Finding(code="no_detector", source=f"{f.rel}:{min(lines)}",
                                        subject=label, framework=label, rule="scan.no_detector"))


def _pep_launch(spec: dict, cfg_dir: pathlib.Path, root: pathlib.Path, peps: List[_Pep]) -> bool:
    """True when an MCP config entry starts the Watchlight PEP in one of the two
    forms the scan recognises:

    * stdio: ``"command"`` is a Python interpreter (``python``, ``python3`` or
      ``python3.N``) and the first argument is a scanned ``.py`` file that calls
      ``watchlight_mcp.serve_stdio(...)``;
    * HTTP: ``"url"`` is ``http(s)://<host>:<port>/mcp`` and a scanned file
      calls ``watchlight_mcp.serve(...)`` or ``serve_background(...)`` with
      ``listen_addr="<host>:<port>"``.
    """
    command, args, url = spec.get("command"), spec.get("args"), spec.get("url")
    if isinstance(command, str) and isinstance(args, list) and args and isinstance(args[0], str):
        if _PYTHON_COMMAND.match(pathlib.PurePath(command).name) and args[0].endswith(".py"):
            for base in (cfg_dir, root):
                try:
                    rel = (base / args[0]).resolve().relative_to(root).as_posix()
                except (ValueError, OSError, RuntimeError):
                    continue
                if any(p.rel == rel and p.func == "serve_stdio" for p in peps):
                    return True
    if isinstance(url, str):
        m = re.match(r"\Ahttps?://([^/@?#\s]+)/mcp/?\Z", url)
        if m and any(p.func != "serve_stdio" and p.listen_addr == m.group(1) for p in peps):
            return True
    return False


def _mcp_config(path: pathlib.Path, rel: str, root: pathlib.Path, out: ScanResult, peps: List[_Pep]) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError, OSError):
        out.findings.append(Finding(code="parse_error", source=rel, subject=path.name,
                                    rule="scan.parse_error"))
        return
    if not isinstance(data, dict):
        return
    servers = data.get("mcpServers", data.get("servers"))
    if not isinstance(servers, dict):
        return
    for index, (name, spec) in enumerate(servers.items()):
        governed = isinstance(spec, dict) and _pep_launch(spec, path.parent, root, peps)
        # Anything but a recognised PEP launch is left unverified, never governed.
        out.sites.append(Site(rule="mcp.config", source=f"{rel}#{index}",
                              subject=_safe(name) or f"server-{index}",
                              governed=True if governed else None, kind="mcp_config"))


def _tool_verdict(t: Tool, sites: List[Site], dynamic_open: bool) -> Optional[bool]:
    """A LangChain tool is governed only when every site that uses it is
    governed. Any ungoverned site makes it ungoverned; otherwise any site the
    scan cannot resolve makes it unverified."""
    refs = [s for s in sites if any(x is t for x in s.tools)]
    if not refs:
        return None if dynamic_open else False
    if any(s.governed is False for s in refs):
        return False
    if any(s.governed is None for s in refs):
        return None
    return True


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
    walk = iter_files(root, paths, excludes)
    for directory, rule in walk.excluded:
        rel = _rel(directory, root)
        out.findings.append(Finding(code="excluded_dir", source=safe_path(rel),
                                    subject=directory.name, rule=rule))
    project = _Project()

    def readable(path: pathlib.Path, rel: str) -> bool:
        if not is_safe_path(rel):
            out.findings.append(Finding(code="parse_error", source=safe_path(rel), subject="file",
                                        rule="scan.parse_error"))
            return False
        try:
            size = path.stat().st_size
        except OSError:
            out.findings.append(Finding(code="parse_error", source=rel, subject=path.name,
                                        rule="scan.parse_error"))
            return False
        if size > MAX_FILE_BYTES:
            out.skipped_large += 1
            out.findings.append(Finding(code="file_too_large", source=rel, subject=path.name,
                                        rule="scan.file_too_large"))
            return False
        return True

    for path in walk.py:
        rel = _rel(path, root)
        if not readable(path, rel):
            continue
        try:
            f = _load(path, rel)
        except (SyntaxError, ValueError, RecursionError, MemoryError, OSError, UnicodeError):
            out.findings.append(Finding(code="parse_error", source=rel, subject=path.name,
                                        rule="scan.parse_error"))
            continue
        out.files_scanned += 1
        project.add(f)
    project.resolve_govs()
    project.resolve_kinds()

    lc_tools: List[Tool] = []
    mcp_tools: List[Tool] = []
    peps: List[_Pep] = []
    claims: Dict[int, Set[int]] = {}
    for f in project.files:
        claims[id(f)] = _de_core(project, f, out)
        lc_tools += _langchain_tools(f, out, claims[id(f)])
        _policy_refs(project, f, root, out)
    for f in project.files:
        _agent_sites(project, f, out)
        mcp_tools += _fastmcp(project, f, out, claims[id(f)])
        _pep(f, out, peps)
        _no_detector(f, out)
    for path in walk.cfg:
        rel = _rel(path, root)
        if not readable(path, rel):
            continue
        out.files_scanned += 1
        _mcp_config(path, rel, root, out, peps)

    agents = [s for s in out.sites if s.kind == "agent"]
    dynamic_open = any(s.tools_dynamic and s.governed is not False for s in agents)
    for t in lc_tools:
        if t.governed is not None:
            t.governed = _tool_verdict(t, agents, dynamic_open)
    # A FastMCP tool is governed in code only through @<gov>.tool (claimed above).
    # When the project also starts the Watchlight MCP PEP, the scan cannot link
    # the server to it, so the tool is left undecided rather than ungoverned.
    if any(s.kind == "pep" for s in out.sites):
        for t in mcp_tools:
            if t.governed is False:
                t.governed = None
    return out
