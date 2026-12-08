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
  halted) when it is a refusal of another kind;
- no plugin adds a bare ``raise GovernanceUnavailable(...)``: the ones made
  today are listed, and the list may only shrink.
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

#: Every bare ``raise GovernanceUnavailable(...)`` a plugin makes today, by
#: file and function, with how many. ``GovernanceUnavailable`` reads as "the
#: run tree halted"; a plugin's own refusal raises a subclass with a code of
#: its own, and a plugin that found governance unreachable calls
#: ``handle.halt()`` (or passes ``timeout_s``) so the tree halts. This set
#: may only shrink: a new bare raise fails the test below.
KNOWN_BARE_GOVERNANCE_UNAVAILABLE = {
    ("plugin-template/watchlight_template/plugin.py", "start_run"): 1,
    ("watchlight-adk/watchlight_adk/plugin.py", "_open_session_and_manifest"): 4,
    ("watchlight-bedrock/watchlight_bedrock/plugin.py", "_open_run_handle"): 2,
    ("watchlight-bedrock/watchlight_bedrock/plugin.py", "start_run"): 1,
    ("watchlight-claude-agent/watchlight_claude_agent/plugin.py", "start_run"): 3,
    ("watchlight-deepagents/watchlight_deepagents/middleware.py", "_child_before_agent"): 1,
    ("watchlight-deepagents/watchlight_deepagents/middleware.py", "_sync_unsupported"): 1,
    ("watchlight-deepagents/watchlight_deepagents/middleware.py", "awrap_model_call"): 1,
    ("watchlight-deepagents/watchlight_deepagents/plugin.py", "_count_live_for_hosted_gate"): 1,
    ("watchlight-deepagents/watchlight_deepagents/plugin.py", "from_env"): 1,
    ("watchlight-deepagents/watchlight_deepagents/plugin.py", "start_run"): 3,
    ("watchlight-deepagents/watchlight_deepagents/subagents.py", "inject_child_governance_middleware"): 3,
    ("watchlight-langchain/watchlight_langchain/middleware.py", "_require_invocation"): 1,
    ("watchlight-langchain/watchlight_langchain/middleware.py", "abefore_agent"): 1,
    ("watchlight-langchain/watchlight_langchain/plugin.py", "_count_live_for_hosted_gate"): 1,
    ("watchlight-langchain/watchlight_langchain/plugin.py", "_open_run"): 3,
    ("watchlight-langchain/watchlight_langchain/plugin.py", "from_env"): 1,
    ("watchlight-langchain/watchlight_langchain/plugin.py", "spawn_subagent"): 1,
    ("watchlight-langchain/watchlight_langchain/subagents.py", "prepare_tools"): 1,
    ("watchlight-langgraph/watchlight_langgraph/plugin.py", "_open_run"): 1,
    ("watchlight-langgraph/watchlight_langgraph/plugin.py", "_open_run_handle"): 2,
    ("watchlight-langgraph/watchlight_langgraph/plugin.py", "spawn_subagent"): 1,
    ("watchlight-langgraph/watchlight_langgraph/tool_gate.py", "_tool_node_class"): 1,
    ("watchlight-langgraph/watchlight_langgraph/tool_gate.py", "install"): 1,
    ("watchlight-langgraph/watchlight_langgraph/tool_gate.py", "on_run_loop"): 2,
    ("watchlight-langgraph/watchlight_langgraph/tool_gate.py", "verify"): 1,
    ("watchlight-pydantic-ai/watchlight_pydantic_ai/hosted_tool_gate.py", "attach"): 2,
    ("watchlight-pydantic-ai/watchlight_pydantic_ai/hosted_tool_gate.py", "install"): 1,
    ("watchlight-pydantic-ai/watchlight_pydantic_ai/instrumentation.py", "_attach_hosted_gate"): 1,
    ("watchlight-pydantic-ai/watchlight_pydantic_ai/instrumentation.py", "_open_handle_for_call"): 1,
    ("watchlight-pydantic-ai/watchlight_pydantic_ai/instrumentation.py", "_refuse_after_run_ended"): 1,
    ("watchlight-pydantic-ai/watchlight_pydantic_ai/instrumentation.py", "_refuse_other_owner"): 1,
    ("watchlight-pydantic-ai/watchlight_pydantic_ai/instrumentation.py", "refuse_if_terminated"): 1,
    ("watchlight-pydantic-ai/watchlight_pydantic_ai/plugin.py", "_conformance_hosted_tool_call"): 1,
    ("watchlight-pydantic-ai/watchlight_pydantic_ai/plugin.py", "_resolve_governing_handle"): 2,
    ("watchlight-pydantic-ai/watchlight_pydantic_ai/plugin.py", "spawn_subagent"): 2,
    ("watchlight-pydantic-ai/watchlight_pydantic_ai/plugin.py", "start_run"): 3,
    ("watchlight-strands/watchlight_strands/plugin.py", "_before_model_call"): 1,
    ("watchlight-strands/watchlight_strands/plugin.py", "_gate_model_call"): 2,
    ("watchlight-strands/watchlight_strands/plugin.py", "_govern_reachable_models"): 1,
    ("watchlight-strands/watchlight_strands/plugin.py", "_open_run"): 4,
    ("watchlight-strands/watchlight_strands/plugin.py", "start_run"): 3,
}


def _bare_governance_unavailable_raises(trees):
    found = {}

    def visit(path, node, function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            func = node.exc.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if name == "GovernanceUnavailable":
                key = (path.relative_to(PLUGINS).as_posix(), function)
                found[key] = found.get(key, 0) + 1
        for child in ast.iter_child_nodes(node):
            visit(path, child, function)

    for path, tree in trees:
        visit(path, tree, "<module>")
    return found


def test_no_plugin_adds_a_bare_raise_of_governance_unavailable():
    found = _bare_governance_unavailable_raises(list(_plugin_trees()))
    # Positive control: the scan sees the raises listed today.
    assert found, "the scan found no raise at all"
    new = {
        key: count
        for key, count in found.items()
        if count > KNOWN_BARE_GOVERNANCE_UNAVAILABLE.get(key, 0)
    }
    assert not new, (
        "a plugin raises GovernanceUnavailable directly; raise a subclass "
        f"with its own code, or call handle.halt(): {new}"
    )


def test_the_known_bare_raises_only_shrink():
    found = _bare_governance_unavailable_raises(list(_plugin_trees()))
    gone = {
        key: count
        for key, count in KNOWN_BARE_GOVERNANCE_UNAVAILABLE.items()
        if found.get(key, 0) < count
    }
    assert not gone, f"remove these from KNOWN_BARE_GOVERNANCE_UNAVAILABLE: {gone}"
