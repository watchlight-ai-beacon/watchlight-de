"""Every plugin's sub-agent shares its run tree's governance halt, and every
plugin refusal says what it is.

``watchlight-agent-sdk`` 0.12.7 halts a run tree when governance cannot be
reached: the root and every sub-agent. A plugin builds its child handle its
own way (with ``parent_handle``, or alone and then registered). The run-time
check, through each plugin's own ``spawn_subagent``, is
``test_a_plugin_child_shares_the_halt`` in ``test_plugin_decision_audit.py``.
This file reads the source of every framework plugin in the repository:

- every handle a plugin builds in a spawn names its parent
  (``parent_handle=``) or is registered (``_register_child_handle``): the
  links the halt follows;
- every ``GovernanceUnavailable`` subclass a plugin defines carries a
  ``code`` of its own, so none reads as ``governance_unavailable`` (the run
  halted) when it is a refusal of another kind.
"""

from __future__ import annotations

import ast
import pathlib
from typing import Dict, Iterator, List, Set, Tuple

PLUGINS = pathlib.Path(__file__).resolve().parents[2] / "integrations" / "plugins" / "python"

#: The SDK's classes a plugin subclasses for a run handle, and for a refusal
#: that is a GovernanceUnavailable.
SDK_HANDLES = {"BaseRunHandle"}
SDK_UNAVAILABLE = {
    "GovernanceUnavailable",
    "SidecarRunActive",
    "EgressRefused",
    "UngovernedToolCall",
    "UngovernedModelCall",
    "OtherPluginGoverns",
}


def _plugin_trees() -> Iterator[Tuple[pathlib.Path, ast.Module]]:
    for package in sorted(PLUGINS.glob("*/watchlight_*")):
        if package.parent.name == "watchlight-core" or not package.is_dir():
            continue
        for path in sorted(package.rglob("*.py")):
            yield path, ast.parse(path.read_text(encoding="utf-8"))


def _base_names(node: ast.ClassDef) -> Set[str]:
    names = set()
    for base in node.bases:
        if isinstance(base, ast.Name):
            names.add(base.id)
        elif isinstance(base, ast.Attribute):
            names.add(base.attr)
    return names


def _subclasses(trees: List[Tuple[pathlib.Path, ast.Module]], roots: Set[str]) -> Dict[str, Tuple[pathlib.Path, ast.ClassDef]]:
    """Every plugin class that derives, directly or through another plugin
    class, from one of ``roots``."""
    found: Dict[str, Tuple[pathlib.Path, ast.ClassDef]] = {}
    known = set(roots)
    changed = True
    while changed:
        changed = False
        for path, tree in trees:
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef) and node.name not in found and _base_names(node) & known:
                    found[node.name] = (path, node)
                    known.add(node.name)
                    changed = True
    return found


def test_the_scan_sees_the_plugins():
    names = {p.parent.name for p in PLUGINS.glob("*/watchlight_*")}
    assert {"watchlight-langgraph", "watchlight-pydantic-ai", "watchlight-langchain"} <= names, names


def test_every_child_handle_a_plugin_builds_in_a_spawn_is_linked_to_its_parent():
    trees = list(_plugin_trees())
    handle_classes = SDK_HANDLES | set(_subclasses(trees, SDK_HANDLES))
    checked = 0
    unlinked = []
    for path, tree in trees:
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or "spawn" not in fn.name:
                continue
            registers = any(
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr == "_register_child_handle"
                for n in ast.walk(fn)
            )
            for call in ast.walk(fn):
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)):
                    continue
                if call.func.id not in handle_classes:
                    continue
                checked += 1
                if not registers and not any(k.arg == "parent_handle" for k in call.keywords):
                    unlinked.append(f"{path.name}:{call.lineno} ({fn.name})")
    assert not unlinked, f"a child handle is built with no link to its parent: {unlinked}"
    # The scan saw the plugins that build their own child (LangGraph, Pydantic AI).
    assert checked >= 2, checked


def test_every_plugin_governance_unavailable_carries_its_own_code():
    trees = list(_plugin_trees())
    classes = _subclasses(trees, SDK_UNAVAILABLE)
    assert len(classes) >= 10, sorted(classes)
    missing = []
    for name, (path, node) in sorted(classes.items()):
        codes = [
            stmt.value.value
            for stmt in node.body
            if isinstance(stmt, (ast.Assign, ast.AnnAssign))
            and any(
                isinstance(t, ast.Name) and t.id == "code"
                for t in (stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target])
            )
            and isinstance(stmt.value, ast.Constant)
        ]
        if not codes or codes[0] == "governance_unavailable":
            missing.append(f"{path.name}:{node.lineno} {name}")
    assert not missing, f"a plugin GovernanceUnavailable subclass has no code of its own: {missing}"
