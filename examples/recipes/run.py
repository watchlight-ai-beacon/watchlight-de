#!/usr/bin/env python3
"""Run every recipe under examples/recipes/, and check each one is a safe sample.

    python examples/recipes/run.py              # check and run every recipe
    python examples/recipes/run.py --only langgraph
    python examples/recipes/run.py --static     # the source checks only
    python examples/recipes/run.py --root DIR   # recipes under DIR (the self-tests)

A recipe is ``<framework>/<name>.py``, or ``<framework>/<name>.mjs`` for the
TypeScript / Node lane (files starting with ``_`` are helpers). Python recipes
run with ``--python``; ``.mjs`` recipes run with ``--node`` and load
``@watchlight/sdk`` from an installed package or from this repository's build
(``cd ts && npm ci && npm run build``).
The docs, the skills and llms-full.txt quote recipes through snippet markers,
so a recipe that stops working fails here before a reader copies it.

Each recipe must, in its source:

* assert at least one denial: an ``assert`` statement whose text names a
  denial (``deny``, ``denied``, ``refused``, ``ToolDenied``, ``Denied``...).
  A recipe that only shows the allow path teaches half the contract;
* fail closed: no unconditional ``permit(principal, action, resource);``;
* stay model-independent: no import of a model provider SDK. Recipes use the
  frameworks' deterministic test or fake models.

A ``.mjs`` recipe is read as text, by the same rules: an ``assert`` call whose
text names a denial, no unconditional permit, no provider package import.

Then each recipe runs in a fresh temporary working directory with network
egress pointed at a closed local port and with no ``*_API_KEY`` variable, and
must exit 0 within the timeout. For ``.mjs`` recipes the proxy applies through
``NODE_USE_ENV_PROXY=1``, which Node honours from 22.21 and 24.5; on an older
Node a ``.mjs`` recipe's own network calls are not redirected.

Exit 0 when every recipe passes, 1 when any fails, 2 on a usage error.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import List

HERE = Path(__file__).resolve().parent

#: Text in an ``assert`` statement that marks it as checking a denial.
DENY_WORDS = re.compile(r"deni|deny|refus|ToolDenied|Denied|not allowed|blocked", re.IGNORECASE)

#: A permit with no constraint on principal, action and resource.
OPEN_PERMIT = re.compile(r"permit\s*\(\s*principal\s*,\s*action\s*,\s*resource\s*\)", re.IGNORECASE)

#: Model provider SDKs a recipe must not import (frameworks only; fake models).
PROVIDER_MODULES = (
    "anthropic",
    "openai",
    "google.genai",
    "google.generativeai",
    "langchain_anthropic",
    "langchain_openai",
    "langchain_google_genai",
    "mistralai",
    "cohere",
)

#: The same, as npm package names, for ``.mjs`` recipes.
PROVIDER_PACKAGES = (
    "@anthropic-ai/sdk",
    "openai",
    "@google/genai",
    "@google/generative-ai",
    "@langchain/anthropic",
    "@langchain/openai",
    "@langchain/google-genai",
    "@mistralai/mistralai",
    "cohere-ai",
)

#: An ``assert(...)``, ``assert.ok(...)`` or ``assert.equal(...)`` call in a
#: ``.mjs`` recipe, up to the end of its statement.
JS_ASSERT = re.compile(r"\bassert(?:\.\w+)?\s*\((?:[^;]|;(?!\s*$))*?\)\s*;", re.S | re.M)
JS_IMPORT = re.compile(r"""(?:\bfrom\s*|\bimport\s*\(\s*|\brequire\s*\(\s*|^\s*import\s+)["']([^"']+)["']""", re.M)

TIMEOUT_SECONDS = 180


def recipes(root: Path, only: str = "") -> List[Path]:
    found = sorted(
        p
        for p in [*root.glob("*/*.py"), *root.glob("*/*.mjs")]
        if not p.name.startswith("_") and (not only or p.parent.name == only)
    )
    return found


def static_problems_js(path: Path) -> List[str]:
    """What is wrong with a ``.mjs`` recipe's source, empty when nothing is."""
    problems: List[str] = []
    text = path.read_text(encoding="utf-8")
    if not any(DENY_WORDS.search(m.group(0)) for m in JS_ASSERT.finditer(text)):
        problems.append(
            "no assert checks a denial: add one, e.g. `assert.ok(denied, \"the call must be denied\");`"
        )
    for match in OPEN_PERMIT.finditer(text):
        line = text.count("\n", 0, match.start()) + 1
        problems.append(f"line {line}: an unconditional permit(principal, action, resource) is not fail-closed")
    for match in JS_IMPORT.finditer(text):
        name = match.group(1)
        for banned in PROVIDER_PACKAGES:
            if name == banned or name.startswith(banned + "/"):
                line = text.count("\n", 0, match.start()) + 1
                problems.append(f"line {line}: imports the provider SDK {name!r}; use the framework's test model")
    return problems


def static_problems(path: Path) -> List[str]:
    """What is wrong with a recipe's source, empty when nothing is."""
    if path.suffix == ".mjs":
        return static_problems_js(path)
    problems: List[str] = []
    text = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError as exc:
        return [f"does not parse: {exc}"]

    deny_asserts = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Assert)
        and DENY_WORDS.search(ast.get_source_segment(text, node) or "")
    ]
    if not deny_asserts:
        problems.append(
            "no assert checks a denial: add one, e.g. `assert ..., \"the call must be denied\"`"
        )

    for match in OPEN_PERMIT.finditer(text):
        line = text.count("\n", 0, match.start()) + 1
        problems.append(f"line {line}: an unconditional permit(principal, action, resource) is not fail-closed")

    for node in ast.walk(tree):
        names: List[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names = [node.module]
        for name in names:
            for banned in PROVIDER_MODULES:
                if name == banned or name.startswith(banned + "."):
                    problems.append(
                        f"line {node.lineno}: imports the provider SDK {name!r}; use the framework's test model"
                    )
    return problems


def offline_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.upper().endswith("_API_KEY")}
    closed = "http://127.0.0.1:9"
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env[key] = closed
    env["NO_PROXY"] = env["no_proxy"] = ""
    # Node's fetch and http honour the proxy variables only with this set
    # (Node 22.21 / 24.5 and later); an older Node ignores it.
    env["NODE_USE_ENV_PROXY"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # Nothing exported by the developer's shell changes what a recipe decides.
    for key in list(env):
        if key.startswith(("WATCHLIGHT_", "WL_OTLP_")):
            del env[key]
    return env


def run_one(path: Path, python: str, node: str = "node") -> tuple:
    with tempfile.TemporaryDirectory(prefix="wl-recipe-") as cwd:
        started = time.monotonic()
        try:
            # nosemgrep: community.python.lang.security.audit.dangerous-subprocess-use-audit an argument list, no shell; the interpreter the operator names and a recipe file found under the recipes directory
            proc = subprocess.run(
                [node if path.suffix == ".mjs" else python, str(path)],
                cwd=cwd,
                env=offline_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=TIMEOUT_SECONDS,
                check=False,
            )
            code, output = proc.returncode, proc.stdout.decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            code, output = -1, f"timed out after {TIMEOUT_SECONDS}s"
        except FileNotFoundError as exc:
            code, output = 127, f"cannot start the interpreter: {exc.filename}"
        return code, output, time.monotonic() - started


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", default="", help="run one framework directory")
    parser.add_argument("--static", action="store_true", help="source checks only, run nothing")
    parser.add_argument("--root", type=Path, default=HERE, help="the recipes directory")
    parser.add_argument("--python", default=sys.executable, help="the interpreter that runs each Python recipe")
    parser.add_argument("--node", default="node", help="the Node.js that runs each .mjs recipe (22 or later)")
    args = parser.parse_args(argv)

    found = recipes(args.root, args.only)
    if not found:
        print(f"run.py: no recipes under {args.root}" + (f" for {args.only!r}" if args.only else ""), file=sys.stderr)
        return 2

    failed = 0
    for path in found:
        name = path.relative_to(args.root).as_posix()
        problems = static_problems(path)
        if problems:
            failed += 1
            print(f"FAIL {name}")
            for problem in problems:
                print(f"     {problem}")
            continue
        if args.static:
            print(f"ok   {name} (source)")
            continue
        code, output, seconds = run_one(path, args.python, args.node)
        if code == 0:
            print(f"ok   {name} ({seconds:.1f}s)")
        else:
            failed += 1
            print(f"FAIL {name} (exit {code}, {seconds:.1f}s)")
            for line in output.splitlines()[-40:]:
                print(f"     {line}")

    print(f"\n{len(found) - failed} of {len(found)} recipes passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
