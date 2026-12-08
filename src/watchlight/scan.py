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
  ``langgraph.tool_node``, ``watchlight_langchain.create_governed_agent``:
  agent and ``ToolNode`` construction, and where each one is invoked.
* ``mcp.fastmcp_tool``: FastMCP ``@mcp.tool()``.
* ``mcp.pep_serve``: the Watchlight MCP PEP started with ``watchlight_mcp.serve``.
* ``mcp.config``: MCP server config files (``.mcp.json``, ``mcp.json``,
  ``claude_desktop_config.json``, ``mcp_config.json``).

A file that imports an agent framework this scan has no detector for yields a
finding with ``no_detector``; it never counts toward coverage. A file the scan
cannot parse yields ``parse_error``.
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

#: Directories skipped directly under the project root or a scan path. One that
#: holds Python files is reported as ``unverified`` and counts against
#: ``min_coverage``, like a file too large to scan.
DEFAULT_EXCLUDES = (
    ".git", ".hg", ".svn", ".venv", "venv", "env", "__pycache__",
    ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache", "build", "dist",
    ".watchlight", ".eggs",
)

#: Third-party code, skipped at any depth and reported as ``configured``: any
#: directory with one of these names, and any confirmed virtual environment
#: (``pyvenv.cfg`` plus ``lib/python*/site-packages`` or ``Lib/site-packages``).
THIRD_PARTY_NAMES = ("site-packages", "node_modules")

#: The largest file the scan reads. A larger one is skipped and reported.
MAX_FILE_BYTES = 2 * 1024 * 1024

MCP_CONFIG_NAMES = frozenset(
    {".mcp.json", "mcp.json", "claude_desktop_config.json", "mcp_config.json"}
)

#: Agent frameworks this release has no detector for, keyed by the module a
#: project imports them as. ``agents`` is the import name of the
#: ``openai-agents`` package; a project module of the same name is never
#: taken for it.
NO_DETECTOR_FRAMEWORKS: Dict[str, str] = {
    "agent_framework": "microsoft-agent-framework",
    "agents": "openai-agents",
    "autogen": "autogen",
    "autogen_agentchat": "autogen-agentchat",
    "claude_agent_sdk": "claude-agent-sdk",
    "crewai": "crewai",
    "deepagents": "deepagents",
    "google.adk": "google-adk",
    "llama_index": "llama-index",
    "pydantic_ai": "pydantic-ai",
    "semantic_kernel": "semantic-kernel",
    "strands": "strands-agents",
}

_AGENT_FACTORIES = {
    "create_agent": ("langchain.create_agent", 1),
    "create_react_agent": ("langgraph.create_react_agent", 1),
    "ToolNode": ("langgraph.tool_node", 0),
}
#: Calls that run an agent or ``ToolNode``.
_INVOKE_METHODS = {
    "invoke", "ainvoke", "stream", "astream", "batch", "abatch",
    "astream_events", "stream_events", "astream_log",
}
#: Plugin methods that open a governed run, as ``with``/``async with`` items.
_RUN_OPENERS = {"start_run", "adopt_run"}
_PEP_FUNCS = {"serve", "serve_stdio", "serve_background"}

# Governance is recognised only by symbols that gate tool calls, imported from
# the Watchlight package that defines them. A name that merely contains
# "watchlight" proves nothing. Sources are in integrations/plugins/python/.
#
#: ``create_agent(middleware=[...])``: the middleware that decides each tool
#: call before it runs (watchlight-langchain/watchlight_langchain/
#: middleware.py:441, ``awrap_tool_call`` at :526, ``wrap_tool_call`` at :760).
KNOWN_MIDDLEWARE: Dict[str, Tuple[str, ...]] = {
    "WatchlightGateMiddleware": ("watchlight_langchain",),
}
#: Watchlight middleware that opens, records and closes a run and does not
#: decide tool calls (middleware.py:302 and :401). Recognised, never governing.
RECORDING_MIDDLEWARE: Dict[str, Tuple[str, ...]] = {
    "WatchlightLifecycleMiddleware": ("watchlight_langchain",),
    "WatchlightChildLifecycleMiddleware": ("watchlight_langchain",),
}
#: LangGraph plugins whose ``start_run``/``adopt_run`` install the ``ToolNode``
#: gate for the run (watchlight-langgraph/watchlight_langgraph/plugin.py:1341;
#: ``start_run`` at :1508 calls ``tool_gate.install()`` at :1544, ``adopt_run``
#: at :1638 calls it at :1685; the gate is tool_gate.py:195).
#: ``governed_plugin`` returns that plugin (src/watchlight/integrations/
#: langgraph.py:35, re-exported by src/watchlight/langgraph.py:27). The
#: LangGraph callback handlers only record (callbacks.py:1065 and :1248,
#: ``raise_error = False`` at :972 and :1183), so a handler never governs.
KNOWN_PLUGINS: Dict[str, Tuple[str, ...]] = {
    "WatchlightLangGraphPlugin": ("watchlight_langgraph",),
    "governed_plugin": ("watchlight.langgraph", "watchlight.integrations.langgraph"),
}
#: Agent factories that add the gate middleware themselves; tools are argument 1
#: (watchlight-langchain/watchlight_langchain/factory.py:20, gate at :59;
#: subagents.py:584, gate at :623 and :626).
GOVERNED_FACTORIES: Dict[str, Tuple[str, ...]] = {
    "create_governed_agent": ("watchlight_langchain",),
    "create_governed_subagent": ("watchlight_langchain",),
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
    basis: str = "unverified"    # excluded_dir: "configured" for third-party and config excludes


@dataclass
class ScanResult:
    tools: List[Tool] = field(default_factory=list)
    sites: List[Site] = field(default_factory=list)
    findings: List[Finding] = field(default_factory=list)
    files_scanned: int = 0
    skipped_large: int = 0
    #: Default-excluded directories that hold Python files (unverified).
    excluded_unverified: int = 0
    #: ``exclude`` entries that match nothing in this checkout (configured).
    excludes_unmatched: List[str] = field(default_factory=list)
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


def is_virtualenv(directory: pathlib.Path) -> bool:
    """A confirmed virtual environment: ``pyvenv.cfg`` (a regular file) and a
    ``lib/python*/site-packages`` or ``Lib/site-packages`` directory. A bare
    ``pyvenv.cfg`` proves nothing."""
    marker = directory / "pyvenv.cfg"
    if not marker.is_file() or marker.is_symlink():
        return False
    win = directory / "Lib" / "site-packages"
    if win.is_dir() and not win.is_symlink():
        return True
    lib = directory / "lib"
    if not lib.is_dir() or lib.is_symlink():
        return False
    try:
        entries = sorted(lib.iterdir())
    except OSError:
        return False
    return any(
        e.name.startswith("python") and not e.is_symlink()
        and (e / "site-packages").is_dir() and not (e / "site-packages").is_symlink()
        for e in entries
    )


def _is_third_party(directory: pathlib.Path) -> bool:
    return directory.name in THIRD_PARTY_NAMES or is_virtualenv(directory)


def _holds_python(directory: pathlib.Path, skip_third_party: bool) -> bool:
    """True when ``directory`` holds a ``.py`` file, outside third-party
    directories when ``skip_third_party``."""
    seen = 0
    for dirpath, dirnames, filenames in os.walk(directory, followlinks=False):
        if skip_third_party:
            dirnames[:] = [n for n in dirnames if not _is_third_party(pathlib.Path(dirpath) / n)]
        seen += len(dirnames) + len(filenames)
        if any(name.endswith(".py") for name in filenames) or seen > _EXCLUDED_PROBE_LIMIT:
            return True
    return False


#: Parts of a virtual environment that hold its own installation.
_VENV_INSTALL_DIRS = {"bin", "Scripts", "include", "Include"}


def virtualenv_extras(venv: pathlib.Path) -> List[pathlib.Path]:
    """Python files in a confirmed virtual environment outside what an
    installation puts there: ``lib*/python*/site-packages``,
    ``Lib/site-packages``, ``bin``, ``Scripts`` and ``include``. Code placed
    there is the project's, so each file is reported, not taken as
    third-party."""
    extras: List[pathlib.Path] = []
    for dirpath, dirnames, filenames in os.walk(venv, followlinks=False):
        d = pathlib.Path(dirpath)
        rel = d.relative_to(venv).parts
        keep = []
        for n in sorted(dirnames):
            child_rel = rel + (n,)
            if (d / n).is_symlink():
                continue
            if len(child_rel) == 1 and n in _VENV_INSTALL_DIRS:
                continue
            if (
                len(child_rel) == 3 and child_rel[0].lower().startswith("lib")
                and child_rel[1].startswith("python") and n == "site-packages"
            ) or (len(child_rel) == 2 and child_rel[0] == "Lib" and n == "site-packages"):
                continue
            keep.append(n)
        dirnames[:] = keep
        extras.extend(d / n for n in sorted(filenames) if n.endswith(".py") and not (d / n).is_symlink())
    return extras


def _holds_python_besides(directory: pathlib.Path, skip: Set[pathlib.Path]) -> bool:
    seen = 0
    for dirpath, dirnames, filenames in os.walk(directory, followlinks=False):
        seen += len(dirnames) + len(filenames)
        d = pathlib.Path(dirpath)
        if any(n.endswith(".py") and d / n not in skip for n in filenames) or seen > _EXCLUDED_PROBE_LIMIT:
            return True
    return False


@dataclass
class _Walk:
    py: List[pathlib.Path]
    cfg: List[pathlib.Path]
    #: (directory, rule, basis) for each skipped directory that holds Python files
    excluded: List[Tuple[pathlib.Path, str, str]]
    #: Python files inside confirmed virtual environments, outside the installation
    venv_extras: List[pathlib.Path] = field(default_factory=list)


def iter_files(
    root: pathlib.Path,
    paths: Sequence[str],
    excludes: Iterable[str],
    anchored: Iterable[str] = (),
) -> _Walk:
    """Python files and MCP config files under ``paths`` (relative to ``root``),
    sorted, without following symlinks.

    * Third-party code is skipped at any depth: a directory named
      ``site-packages`` or ``node_modules``, and a confirmed virtual
      environment (:func:`is_virtualenv`). Rule ``scan.third_party``, basis
      ``configured``.
    * A configured exclude is a directory name, skipped directly under the
      project root or directly under a scan path (as the default excludes
      are), or a path relative to ``root``, skipped only there. Rule
      ``scan.config_exclude``, basis ``configured``.
    * Python files inside a confirmed virtual environment but outside its
      installation (:func:`virtualenv_extras`) are returned in
      ``venv_extras``; the run reports each as unverified.
    * ``anchored`` paths (the report directory) are relative to ``root`` and
      skipped only there. Rule ``scan.out_dir``, basis ``configured``.
    * The default excludes (:data:`DEFAULT_EXCLUDES`) apply to directories
      directly under the project root or directly under a scan path, not
      deeper. Rule ``scan.default_exclude``, basis ``unverified``.

    Every skipped directory that holds Python files is returned, so the run can
    report it."""
    names: Set[str] = set()
    rel_excludes: Set[str] = set()
    for ex in excludes:
        ex = ex.strip().strip("/")
        if not ex:
            continue
        (rel_excludes if "/" in ex else names).add(ex)
    pinned = {a.strip().strip("/") for a in anchored if a.strip().strip("/") not in ("", ".")}
    py: Set[pathlib.Path] = set()
    cfg: Set[pathlib.Path] = set()
    excluded: Dict[pathlib.Path, Tuple[str, str]] = {}
    extras: Set[pathlib.Path] = set()
    tops = {root}

    def under(rel: str, prefixes: Set[str]) -> bool:
        return any(rel == ex or rel.startswith(ex + "/") for ex in prefixes)

    def skip_rule(d: pathlib.Path, name: str) -> Optional[Tuple[str, str]]:
        child = d / name
        rel = _rel(child, root)
        if under(rel, pinned):
            return ("scan.out_dir", "configured")
        if under(rel, rel_excludes) or (name in names and d in tops):
            return ("scan.config_exclude", "configured")
        if _is_third_party(child):
            return ("scan.third_party", "configured")
        if name in DEFAULT_EXCLUDES and d in tops:
            return ("scan.default_exclude", "unverified")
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
                if rule is not None and rule[0] == "scan.third_party" and is_virtualenv(d / n):
                    found = virtualenv_extras(d / n)
                    extras.update(found)
                    if _holds_python_besides(d / n, set(found)):
                        excluded[d / n] = rule
                    continue
                if rule is None:
                    keep.append(n)
                elif d / n not in excluded and _holds_python(
                    d / n, skip_third_party=rule[1] == "unverified"
                ):
                    excluded[d / n] = rule
            dirnames[:] = keep
            for fname in filenames:
                f = d / fname
                if f.is_symlink():
                    continue
                rel = _rel(f, root)
                if under(rel, rel_excludes) or under(rel, pinned):
                    continue
                if fname.endswith(".py"):
                    py.add(f)
                elif fname in MCP_CONFIG_NAMES:
                    cfg.add(f)
    return _Walk(
        sorted(py), sorted(cfg),
        [(p, rule, basis) for p, (rule, basis) in sorted(excluded.items())],
        sorted(extras),
    )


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
    #: name -> "gate", "recording" or "plugin", for Watchlight values only
    kinds: Dict[str, str] = field(default_factory=dict)
    tools: List[Tool] = field(default_factory=list)
    #: child node id -> parent node
    parents: Dict[int, ast.AST] = field(default_factory=dict)
    #: imported names the module binds again (class, def, assignment, import)
    shadowed: Set[str] = field(default_factory=set)
    #: how many times each name is bound anywhere in the module
    bind_count: Dict[str, int] = field(default_factory=dict)
    #: id(function or lambda) -> the names local to it (bound there, not
    #: declared global or nonlocal)
    local_binds: Dict[int, Set[str]] = field(default_factory=dict)
    #: Finished use verdicts, keyed on (name, id(scope)).
    use_memo: Dict[Tuple[str, int], object] = field(default_factory=dict)


def _resolve_from(rel: str, level: int, module: Optional[str]) -> str:
    if level == 0:
        return module or ""
    pkg = rel[:-3].split("/")[:-1]
    if level > 1:
        pkg = pkg[: len(pkg) - (level - 1)] if level - 1 <= len(pkg) else []
    parts = pkg + ([module] if module else [])
    return ".".join(p for p in parts if p)


#: Binding scopes: a function, a lambda or a class body.
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
#: Calls on the run's own ``as`` name that end the run before its ``with``
#: block ends (``RunHandle.complete`` and ``terminate`` unregister the run:
#: watchlight_langgraph/plugin.py:678 and :733).
_RUN_CLOSERS = {"__aexit__", "__exit__", "complete", "terminate"}
#: With no ``as`` name, these calls on any object may close the run.
_ANY_CLOSERS = {"__aexit__", "__exit__"}
#: Wrappers an awaited ``ainvoke``/``abatch`` still runs in place inside.
_AWAIT_WRAPPERS: Dict[str, Tuple[str, ...]] = {
    "wait_for": ("asyncio",),
}
#: Context managers that hold a stream for the length of their block.
_STREAM_HOLDERS: Dict[str, Tuple[str, ...]] = {
    "aclosing": ("contextlib",),
    "closing": ("contextlib",),
}


def _bound_names(node: ast.AST) -> List[str]:
    """Names ``node`` binds other than by import: definitions, parameters
    (positional-only, regular, keyword-only, ``*args``, ``**kwargs``), and
    every name target (assignment, ``for``, ``with ... as``, comprehension,
    walrus, ``del``), plus ``except ... as`` names."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.arg):
        return [node.arg]
    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return [node.id]
    if isinstance(node, ast.ExceptHandler) and node.name:
        return [node.name]
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return list(node.names)
    return []


def _collect_locals(f: _File) -> None:
    """Fill ``f.local_binds``: for each function, lambda or class body, the
    names it binds itself (parameters, targets, nested definitions, imports)."""
    scopes = _SCOPES
    declared: Dict[int, Set[str]] = {}
    for node in ast.walk(f.tree):
        if isinstance(node, ast.arg):
            # A parameter belongs to the function whose arguments hold it.
            owner = f.parents.get(id(f.parents.get(id(node))))
            if isinstance(owner, scopes):
                f.local_binds.setdefault(id(owner), set()).add(node.arg)
            continue
        names = _bound_names(node)
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.asname or a.name.split(".")[0] for a in node.names if a.name != "*"]
        if not names:
            continue
        scope = f.parents.get(id(node))
        while scope is not None and not isinstance(scope, scopes):
            scope = f.parents.get(id(scope))
        if scope is None:
            continue
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            declared.setdefault(id(scope), set()).update(node.names)
        else:
            f.local_binds.setdefault(id(scope), set()).update(names)
    for key, names in declared.items():
        f.local_binds[key] = f.local_binds.get(key, set()) - names


def _load(path: pathlib.Path, rel: str) -> _File:
    source = path.read_bytes()
    tree = ast.parse(source, filename="<scanned>")
    f = _File(rel=rel, tree=tree)
    import_binds: Dict[str, int] = {}
    other_binds: Set[str] = set()
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            f.parents[id(child)] = node
        for name in _bound_names(node):
            other_binds.add(name)
            f.bind_count[name] = f.bind_count.get(name, 0) + 1
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                if alias.name != "*":
                    import_binds[local] = import_binds.get(local, 0) + 1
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
    # A name the module imports and binds again resolves to nothing: the scan
    # cannot tell which binding a use sees.
    _collect_locals(f)
    f.shadowed = {n for n, c in import_binds.items() if c > 1 or n in other_binds}
    for n, c in import_binds.items():
        f.bind_count[n] = f.bind_count.get(n, 0) + c
    for name in f.shadowed:
        f.from_imports.pop(name, None)
        f.module_alias.pop(name, None)
    return f


def _module_is(mod: str, *prefixes: str) -> bool:
    return any(mod == p or mod.startswith(p + ".") for p in prefixes)


def _imports_any(f: _File, *prefixes: str) -> bool:
    return any(_module_is(m, *prefixes) for m in f.modules)


def _base_module(f: _File, node: ast.AST) -> Optional[str]:
    """The module a dotted expression names, only through a real import of its
    first part (``import a.b`` or ``import a.b as x``): never the bare name."""
    base = _dotted(node)
    if base is None:
        return None
    head, _, rest = base.partition(".")
    if head not in f.module_alias:
        return None
    mod = f.module_alias[head]
    return f"{mod}.{rest}" if rest else mod


def _symbol(f: _File, node: ast.AST, table: Dict[str, Tuple[str, ...]]) -> Optional[str]:
    """The name in ``table`` that ``node`` refers to, when it is imported from
    a module ``table`` names for it (``from mod import Name`` or
    ``mod.Name`` after ``import mod``)."""
    if isinstance(node, ast.Name) and node.id in f.from_imports:
        mod, name = f.from_imports[node.id]
        if name in table and _module_is(mod, *table[name]):
            return name
    if isinstance(node, ast.Attribute) and node.attr in table:
        mod = _base_module(f, node.value)
        if mod is not None and _module_is(mod, *table[node.attr]):
            return node.attr
    return None


def _is_watchlight_symbol(f: _File, node: ast.AST) -> bool:
    """True when ``node`` names anything imported from a Watchlight package."""
    if isinstance(node, ast.Name) and node.id in f.from_imports:
        return f.from_imports[node.id][0].split(".")[0].startswith("watchlight")
    if isinstance(node, ast.Attribute):
        mod = _base_module(f, node.value)
        return mod is not None and mod.split(".")[0].startswith("watchlight")
    return False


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
            mod = _base_module(f, func.value)
            return mod is not None and _module_is(mod, "watchlight")
        return False

    def is_gov(self, f: _File, node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in f.govs
        if isinstance(node, ast.Attribute) and node.attr == "govern":
            mod = _base_module(f, node.value)
            return mod is not None and _module_is(mod, "watchlight")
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

    # -- Watchlight middleware and plugins ---------------------------------- #

    def kind_of(self, f: _File, node: ast.AST) -> Optional[str]:
        """``"gate"`` (middleware that decides tool calls), ``"recording"``
        (Watchlight middleware that does not) or ``"plugin"`` (a LangGraph
        plugin whose runs gate ``ToolNode``) when ``node`` is a known
        Watchlight value, else None."""
        node = _unwrap(node)
        if isinstance(node, ast.Name):
            return None if node.id in f.shadowed else f.kinds.get(node.id)
        if isinstance(node, ast.Call):
            if _symbol(f, node.func, KNOWN_MIDDLEWARE):
                return "gate"
            if _symbol(f, node.func, RECORDING_MIDDLEWARE):
                return "recording"
            if _symbol(f, node.func, KNOWN_PLUGINS):
                return "plugin"
        return None

    def resolve_kinds(self) -> None:
        """A name has a kind only when every binding of it in the module is an
        assignment of a value of that one kind. A name bound twice to
        different kinds, or once to anything unresolved (or by a parameter,
        loop or other target), has none."""
        for f in self.files:
            values: Dict[str, List[ast.AST]] = {}
            for name, value in f.assigns:
                values.setdefault(name, []).append(value)
            changed = True
            while changed:
                changed = False
                for name, vals in values.items():
                    if len(vals) != f.bind_count.get(name, 0):
                        continue
                    kinds = {self.kind_of(f, v) for v in vals}
                    kind = kinds.pop() if len(kinds) == 1 else None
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
        mod = _base_module(f, func.value)
        if mod and mod.startswith("langchain"):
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


def _middleware_verdict(project: _Project, f: _File, node: Optional[ast.AST]) -> Optional[bool]:
    """For a ``middleware=`` value: True when it holds the gate middleware,
    None when it holds something the scan cannot resolve to a known Watchlight
    middleware, False when it is absent, empty or only recording middleware."""
    if node is None:
        return False
    node = _unwrap(node)
    elts = list(node.elts) if isinstance(node, (ast.List, ast.Tuple)) else [node]
    kinds = [project.kind_of(f, e) for e in elts]
    if "gate" in kinds:
        return True
    if any(k is None for k in kinds):
        return None
    return False


_STREAM_METHODS = {"stream", "astream", "astream_events", "stream_events", "astream_log"}
_ASYNC_INVOKES = {"ainvoke", "abatch"}
#: StateGraph builder methods that neither run the graph nor hand it on.
_BUILDER_METHODS = {
    "add_node", "add_edge", "add_conditional_edges", "add_sequence", "set_entry_point",
    "set_finish_point", "set_conditional_entry_point", "compile",
}


def _pos(node: ast.AST) -> Tuple[int, int]:
    return (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))


def _closes_run_before(
    f: _File, body: Sequence[ast.stmt], stmt: ast.AST, start: ast.AST, run_name: Optional[str]
) -> bool:
    """True when a statement of ``body`` before ``start`` may end the run.

    With an ``as`` name ``run_name``: any use of that name other than a call
    of one of its methods outside ``__aexit__``, ``__exit__``, ``complete``
    and ``terminate``. A closer call ends the run; any other use (assigned,
    passed as an argument, put in a container, read with ``getattr``,
    unpacked, bound again) hands the handle to code the scan does not
    follow. With no ``as`` name: ``__aexit__`` or ``__exit__`` called on any
    object. A later call in the block is then not known to run inside the
    run."""
    for b in body:
        for n in ast.walk(b):
            if b is stmt and not _pos(n) < _pos(start):
                continue
            if run_name is None:
                if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                        and n.func.attr in _ANY_CLOSERS):
                    return True
                continue
            if not (isinstance(n, ast.Name) and n.id == run_name):
                continue
            attr = f.parents.get(id(n))
            call = f.parents.get(id(attr)) if attr is not None else None
            if (
                isinstance(n.ctx, ast.Load) and isinstance(attr, ast.Attribute) and attr.value is n
                and isinstance(call, ast.Call) and call.func is attr and attr.attr not in _RUN_CLOSERS
            ):
                continue
            return True
        if b is stmt:
            return False
    return False


def _inside_governed_run(project: _Project, f: _File, start: ast.AST) -> Optional[bool]:
    """True when ``start`` runs inside the body of ``with`` or ``async with
    <plugin>.start_run(...)`` (or ``adopt_run``) of a known LangGraph plugin,
    which gates every ``ToolNode`` tool call while the run is open. Only the
    body counts, never the ``with`` items, and the walk stops at a function,
    lambda, class or generator expression: code there runs later. None when
    the body may end the run before ``start`` (see :func:`_closes_run_before`)."""
    prev: ast.AST = start
    node: ast.AST = start
    while id(node) in f.parents:
        prev, node = node, f.parents[id(node)]
        if isinstance(node, _SCOPES + (ast.GeneratorExp,)):
            return False
        if isinstance(node, (ast.With, ast.AsyncWith)) and any(prev is b for b in node.body):
            for item in node.items:
                expr = _unwrap(item.context_expr)
                if (
                    isinstance(expr, ast.Call)
                    and isinstance(expr.func, ast.Attribute)
                    and expr.func.attr in _RUN_OPENERS
                    and project.kind_of(f, expr.func.value) == "plugin"
                ):
                    run_name = item.optional_vars.id if isinstance(item.optional_vars, ast.Name) else None
                    return None if _closes_run_before(f, node.body, prev, start, run_name) else True
    return False


def _held_stream(f: _File, call: ast.Call) -> Optional[ast.AST]:
    """For ``async with contextlib.aclosing(<stream>) as s`` (or ``with
    contextlib.closing(...) as s``): the ``with`` statement, when every read
    of ``s`` in its block is the iterator of a ``for``/``async for`` loop in
    the same scope, and there is at least one."""
    holder = f.parents.get(id(call))
    if not (isinstance(holder, ast.Call) and holder.args[:1] == [call] and len(holder.args) == 1
            and not holder.keywords):
        return None
    name = _symbol(f, holder.func, _STREAM_HOLDERS)
    item = f.parents.get(id(holder))
    stmt = f.parents.get(id(item)) if item is not None else None
    want = ast.AsyncWith if name == "aclosing" else ast.With
    if not (name and isinstance(item, ast.withitem) and item.context_expr is holder
            and isinstance(item.optional_vars, ast.Name) and isinstance(stmt, want)):
        return None
    var = item.optional_vars.id
    loops = 0
    for b in stmt.body:
        for n in ast.walk(b):
            if not (isinstance(n, ast.Name) and n.id == var):
                continue
            loop = f.parents.get(id(n))
            if not (
                isinstance(n.ctx, ast.Load) and isinstance(loop, (ast.For, ast.AsyncFor))
                and loop.iter is n and _scope(f, loop) is _scope(f, stmt)
            ):
                return None
            loops += 1
    return stmt if loops else None


def _consumed(f: _File, call: ast.Call, method: str) -> Optional[ast.AST]:
    """The node from which the call's run is placed, when the call runs where
    it stands; None when its result is handed on to run later.

    * stream methods: the iterator of a ``for``/``async for`` loop, or of a
      list, set or dict comprehension (never a generator expression), or held
      by ``contextlib.aclosing``/``closing`` and iterated in that block;
    * ``ainvoke``/``abatch``: awaited directly, or inside an awaited
      ``asyncio.wait_for`` (not shielded, and not wrapped in a task, a
      ``gather`` or an executor);
    * ``invoke``/``batch``: they run where they are called."""
    parent = f.parents.get(id(call))
    if method in _STREAM_METHODS:
        if isinstance(parent, (ast.For, ast.AsyncFor)) and parent.iter is call:
            return call
        if isinstance(parent, ast.comprehension) and parent.iter is call:
            comp = f.parents.get(id(parent))
            if isinstance(comp, (ast.ListComp, ast.SetComp, ast.DictComp)):
                return call
            return None
        return _held_stream(f, call)
    if method in _ASYNC_INVOKES:
        if (
            isinstance(parent, ast.Call) and parent.args[:1] == [call]
            and _symbol(f, parent.func, _AWAIT_WRAPPERS)
        ):
            parent = f.parents.get(id(parent))
        return parent if isinstance(parent, ast.Await) else None
    return call


def _scope(f: _File, node: ast.AST) -> Optional[ast.AST]:
    """The function, lambda or class body ``node`` is in, or None for module
    level."""
    while id(node) in f.parents:
        node = f.parents[id(node)]
        if isinstance(node, _SCOPES):
            return node
    return None


def _resolves_to(f: _File, use: ast.AST, name: str, target: Optional[ast.AST]) -> bool:
    """True when the name ``name`` read at ``use`` refers to the binding in
    scope ``target`` (None = module level). A class body's names are seen only
    from that body itself, never from functions nested in it."""
    scope = _scope(f, use)
    first = True
    while scope is not None:
        if (first or not isinstance(scope, ast.ClassDef)) and name in f.local_binds.get(id(scope), ()):
            return scope is target
        first = False
        scope = _scope(f, scope)
    return target is None


_Seen = Set[Tuple[str, int]]


def _use_verdict(
    project: _Project, f: _File, var: str, scope: Optional[ast.AST], seen: Optional[_Seen] = None
) -> Optional[object]:
    """How the module uses the agent bound to ``var`` in ``scope``. Every call
    that runs it must run inside a governed run: a call that runs outside one
    makes it False. A call whose result is handed on (a stream not consumed in
    place, an ``ainvoke`` not awaited in place), or a use the scan cannot
    follow (the value is returned, passed on, stored elsewhere, or a method
    other than a run is called) makes it None. A compiled ``StateGraph`` the
    agent is added to as a node is followed the same way; a graph reached
    again through itself on the current path makes it None. With no use at
    all, the result is ``"unused"``."""
    key = (var, id(scope))
    if key in f.use_memo:
        return f.use_memo[key]
    seen = set() if seen is None else seen
    if key in seen:
        return None          # a cycle on the current path: not cached
    seen.add(key)
    try:
        verdict = _use_verdict_of(project, f, var, scope, seen)
    finally:
        seen.discard(key)
    f.use_memo[key] = verdict
    return verdict


def _use_verdict_of(
    project: _Project, f: _File, var: str, scope: Optional[ast.AST], seen: _Seen
) -> Optional[object]:
    verdicts: List[Optional[bool]] = []
    for node in ast.walk(f.tree):
        if not (isinstance(node, ast.Name) and node.id == var and isinstance(node.ctx, ast.Load)):
            continue
        if not _resolves_to(f, node, var, scope):
            continue
        parent = f.parents.get(id(node))
        grand = f.parents.get(id(parent)) if parent is not None else None
        if (
            isinstance(parent, ast.Attribute) and parent.value is node
            and isinstance(grand, ast.Call) and grand.func is parent
            and parent.attr in _INVOKE_METHODS
        ):
            placed = _consumed(f, grand, parent.attr)
            verdicts.append(None if placed is None else _inside_governed_run(project, f, placed))
            continue
        graph = _graph_node_use(project, f, node, parent, grand, seen)
        if graph is not None:
            verdicts.append(graph)
            continue
        verdicts.append(None)
    if any(v is False for v in verdicts):
        return False
    if any(v is None for v in verdicts):
        return None
    return True if verdicts else "unused"


def _graph_node_use(
    project: _Project, f: _File, node: ast.AST, parent: Optional[ast.AST], grand: Optional[ast.AST],
    seen: _Seen,
) -> Optional[bool]:
    """For ``builder.add_node(name, var)`` on a ``StateGraph`` builder: the
    verdict of every graph compiled from that builder (a ``ToolNode`` inside a
    compiled graph runs when the graph runs). None when the builder or graph
    cannot be followed (one bound in a class body included); also None when
    ``node`` is not such a use."""
    if not (
        isinstance(parent, ast.Call) and isinstance(parent.func, ast.Attribute)
        and parent.func.attr == "add_node" and isinstance(parent.func.value, ast.Name)
        and node in parent.args[1:2]
    ):
        return None
    builder = parent.func.value.id
    bscope = _scope(f, parent)
    built = [
        v for n, v in f.assigns
        if n == builder and isinstance(v, ast.Call) and _terminal(v.func) == "StateGraph"
        and any(_module_is(m, "langgraph") for m in f.modules)
    ]
    if len(built) != 1 or f.bind_count.get(builder) != 1 or isinstance(bscope, ast.ClassDef):
        return None
    if isinstance(_scope(f, built[0]), ast.ClassDef):
        return None
    graphs: List[Tuple[str, Optional[ast.AST]]] = []
    for use in ast.walk(f.tree):
        if not (isinstance(use, ast.Name) and use.id == builder and isinstance(use.ctx, ast.Load)):
            continue
        if not _resolves_to(f, use, builder, bscope):
            continue
        attr = f.parents.get(id(use))
        call = f.parents.get(id(attr)) if attr is not None else None
        if not (isinstance(attr, ast.Attribute) and isinstance(call, ast.Call) and call.func is attr
                and attr.attr in _BUILDER_METHODS):
            return None
        if attr.attr == "compile":
            target = f.parents.get(id(call))
            if not (isinstance(target, ast.Assign) and len(target.targets) == 1
                    and isinstance(target.targets[0], ast.Name)):
                return None
            gscope = _scope(f, target)
            if isinstance(gscope, ast.ClassDef):
                return None
            graphs.append((target.targets[0].id, gscope))
    if not graphs:
        return None
    results = [_use_verdict(project, f, name, scope, seen) for name, scope in graphs]
    if any(r is False for r in results):
        return False
    if all(r is True for r in results):
        return True
    return None


def _agent_sites(project: _Project, f: _File, out: ScanResult) -> None:
    if not any(m.startswith(("langchain", "langgraph", "watchlight_langchain")) for m in f.modules):
        return
    for node in ast.walk(f.tree):
        if not isinstance(node, ast.Call):
            continue
        term = _terminal(node.func)
        factory = _symbol(f, node.func, GOVERNED_FACTORIES)
        if factory:
            rule, tools_index = "watchlight_langchain.create_governed_agent", 1
        elif term in _AGENT_FACTORIES and not (
            isinstance(node.func, ast.Name) and node.func.id in f.shadowed
        ):
            rule, tools_index = _AGENT_FACTORIES[term]
        else:
            continue
        tools_node = _arg(node, tools_index, "tools")
        # The name the agent is bound to, by a plain module- or function-level
        # assignment; anything else (a class body, an attribute target such
        # as ``self.x``) is a value the scan cannot follow.
        parent = f.parents.get(id(node))
        while isinstance(parent, ast.Await):
            parent = f.parents.get(id(parent))
        var: Optional[str] = None
        if isinstance(parent, (ast.Assign, ast.AnnAssign)):
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            if (len(targets) == 1 and isinstance(targets[0], ast.Name)
                    and not isinstance(_scope(f, parent), ast.ClassDef)):
                var = targets[0].id
        if factory:
            governed: Optional[bool] = True
        else:
            governed = _middleware_verdict(project, f, _arg(node, -1, "middleware"))
            if governed is not True:
                use = None if var is None else _use_verdict(project, f, var, _scope(f, node))
                # An invoke outside a governed run makes the site ungoverned;
                # every invoke inside one makes it governed (the run gates
                # each ToolNode tool call). A use the scan cannot follow
                # leaves it unverified. Unused, the middleware decides:
                # absent or recording only is ungoverned, unresolvable is
                # unverified.
                if use is False or use is True:
                    governed = use
                elif use is None:
                    governed = None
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
        mod = _base_module(f, func.value)
        if mod is not None and _module_is(mod, "watchlight_mcp"):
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


def _no_detector(f: _File, out: ScanResult, top_level: Set[str]) -> None:
    """One ``no_detector`` item per framework a file imports. When the project
    has a top-level module of the same name (``top_level``), the import may be
    the project's own: the item is ``no_detector_ambiguous`` instead, still
    unverified."""
    seen: Set[str] = set()
    for prefix, label in sorted(NO_DETECTOR_FRAMEWORKS.items()):
        lines = [ln for mod, ln in f.first_import.items() if _module_is(mod, prefix)]
        if lines and label not in seen:
            seen.add(label)
            code = "no_detector_ambiguous" if prefix.split(".")[0] in top_level else "no_detector"
            out.findings.append(Finding(code=code, source=f"{f.rel}:{min(lines)}",
                                        subject=label, framework=label, rule="scan.no_detector"))


def _top_level_modules(root: pathlib.Path, paths: Sequence[str]) -> Set[str]:
    """Names importable as a top-level project module: ``<name>.py`` or
    ``<name>/__init__.py`` directly under the root, ``src/`` or a scan path."""
    names: Set[str] = set()
    bases = {root, root / "src"} | {root / p for p in paths}
    for base in bases:
        if base.is_symlink() or not base.is_dir():
            continue
        for prefix in NO_DETECTOR_FRAMEWORKS:
            top = prefix.split(".")[0]
            for cand in (base / f"{top}.py", base / top / "__init__.py"):
                if cand.is_file() and not cand.is_symlink():
                    names.add(top)
    return names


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
    anchored: Iterable[str] = (),
) -> ScanResult:
    """Scan ``paths`` under ``root``. Reads files; never imports or runs them.
    ``anchored`` paths (the report directory) are skipped only where they are,
    relative to ``root``."""
    root = root.resolve()
    out = ScanResult()
    walk = iter_files(root, paths, excludes, anchored)
    for directory, rule, basis in walk.excluded:
        rel = _rel(directory, root)
        out.findings.append(Finding(code="excluded_dir", source=safe_path(rel),
                                    subject=directory.name, rule=rule, basis=basis))
        if basis == "unverified":
            out.excluded_unverified += 1
    for path in walk.venv_extras:
        rel = _rel(path, root)
        out.findings.append(Finding(code="excluded_dir", source=safe_path(rel),
                                    subject=path.name, rule="scan.virtualenv_extra",
                                    basis="unverified"))
        out.excluded_unverified += 1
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

    top_level = _top_level_modules(root, paths)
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
        _no_detector(f, out, top_level)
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
