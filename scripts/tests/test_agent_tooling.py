"""Self-tests of the coding-agent documentation checks: each passes on a good
tree and FAILS on a deliberately broken one, so a check that silently stops
checking is caught here.

    python -m unittest discover -s scripts/tests -v

Each test builds a small tree in a temporary directory and runs the real
script against it with --root, as CI runs it against the repository.
Python 3.11 or later; standard library only.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent

RECIPE = textwrap.dedent(
    '''\
    RAN = []

    # [start:policy]
    POLICY = 'permit(principal, action == Action::"read", resource) when { principal.name == "a" };'
    # [end:policy]


    def main():
        # [start:run]
        allowed, denied = True, True
        assert denied, "the call must be denied"
        # [end:run]


    main()
    '''
)

GUIDE = textwrap.dedent(
    """\
    # Guide

    <!-- snippet: examples/recipes/demo/demo.py#policy -->
    <!-- /snippet -->

    See [the docs](../README.md).
    """
)

MANIFEST = textwrap.dedent(
    """\
    title = "Demo"
    summary = "A demo."

    [[section]]
    title = "Start"

    [[section.link]]
    title = "Guide"
    path = "docs/agents/integrate.md"
    description = "The guide."

    [full]
    include = ["docs/agents/integrate.md", "examples/recipes/*/*.py"]
    """
)

SKILL = textwrap.dedent(
    """\
    ---
    name: watchlight-demo
    description: Demo skill. Use when testing.
    license: Apache-2.0
    metadata:
      watchlight_package: watchlight-demo
      watchlight_version: ">=1.2.3,<1.3"
    ---

    # Demo

    <!-- snippet: examples/recipes/demo/demo.py#run -->
    <!-- /snippet -->
    """
)

PYPROJECT = textwrap.dedent(
    """\
    [project]
    name = "watchlight-demo"
    version = "1.2.3"
    description = "Demo package that decides every tool call before it runs."
    readme = "README.md"
    requires-python = ">=3.12"
    keywords = ["demo"]
    classifiers = [
        "Development Status :: 4 - Beta",
        "Programming Language :: Python :: 3.12",
        "Programming Language :: Python :: 3.13",
        "Topic :: Security",
    ]
    dependencies = ["watchlight-agent-sdk>=0.12.2,<0.13", "httpx>=0.27"]

    [project.urls]
    Documentation = "https://example.org/docs"
    Repository = "https://example.org/repo"
    Changelog = "https://example.org/changelog"
    Issues = "https://example.org/issues"
    """
)

README = "# watchlight-demo\n\nDemo package that decides every tool call before it runs.\n"


def run(script: str, *args: str) -> subprocess.CompletedProcess:
    # nosemgrep: community.python.lang.security.audit.dangerous-subprocess-use-audit an argument list, no shell; this interpreter and a script kept in this directory
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )


class Tree:
    """A small repository in a temporary directory."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wl-agentdocs-")
        self.root = Path(self._tmp.name)

    def write(self, path: str, text: str) -> Path:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def read(self, path: str) -> str:
        return (self.root / path).read_text(encoding="utf-8")

    def close(self) -> None:
        self._tmp.cleanup()


def docs_tree() -> Tree:
    tree = Tree()
    tree.write("examples/recipes/demo/demo.py", RECIPE)
    tree.write("docs/agents/integrate.md", GUIDE)
    tree.write("docs/llms.manifest.toml", MANIFEST)
    tree.write("docs/README.md", "# Docs\n\nThe docs.\n")
    tree.write("src/watchlight/__init__.py", "")
    tree.write("ts/package.json", "{}\n")
    return tree


class GenLlmsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tree = docs_tree()
        self.addCleanup(self.tree.close)
        self.root = str(self.tree.root)
        self.assertEqual(run("gen_llms.py", "--root", self.root).returncode, 0)

    def test_a_fresh_generation_passes_the_check(self) -> None:
        result = run("gen_llms.py", "--check", "--root", self.root)
        self.assertEqual(result.returncode, 0, result.stdout)
        guide = self.tree.read("src/watchlight/_agent_guide.md")
        self.assertIn("permit(principal, action ==", guide)
        self.assertIn("https://github.com/watchlight-ai-beacon/watchlight-de/blob/main/docs/README.md", guide)
        llms = self.tree.read("llms.txt")
        self.assertTrue(llms.startswith("# Demo\n\n> A demo.\n"))
        self.assertIn("## Start", llms)
        self.assertIn("Source: https://github.com/", self.tree.read("llms-full.txt"))

    def test_a_changed_recipe_fails_the_check(self) -> None:
        self.tree.write("examples/recipes/demo/demo.py", RECIPE.replace('"read"', '"write"'))
        result = run("gen_llms.py", "--check", "--root", self.root)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("out of date", result.stdout)

    def test_a_hand_edited_llms_txt_fails_the_check(self) -> None:
        self.tree.write("llms.txt", self.tree.read("llms.txt") + "- an extra line\n")
        result = run("gen_llms.py", "--check", "--root", self.root)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("llms.txt is out of date", result.stdout)

    def test_a_manifest_link_to_a_missing_file_fails(self) -> None:
        self.tree.write("docs/llms.manifest.toml", MANIFEST.replace("docs/agents/integrate.md\"\ndesc", "docs/missing.md\"\ndesc"))
        result = run("gen_llms.py", "--check", "--root", self.root)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("does not exist", result.stdout)


class GenLlmsContainmentTest(unittest.TestCase):
    """gen_llms.py reads and writes only regular files inside the repository."""

    INCLUDE = 'include = ["docs/agents/integrate.md", "examples/recipes/*/*.py"]'

    def setUp(self) -> None:
        self.tree = docs_tree()
        self.addCleanup(self.tree.close)
        self.root = str(self.tree.root)
        self._outside = tempfile.TemporaryDirectory(prefix="wl-agentdocs-outside-")
        self.addCleanup(self._outside.cleanup)
        self.outside = Path(self._outside.name) / "secret.md"
        self.outside.write_text("# Outside\n\nNot part of the repository.\n", encoding="utf-8")

    def include(self, entries: str) -> None:
        self.assertIn(self.INCLUDE, MANIFEST)
        self.tree.write("docs/llms.manifest.toml", MANIFEST.replace(self.INCLUDE, f"include = [{entries}]"))

    def assert_refused(self, needle: str) -> None:
        result = run("gen_llms.py", "--root", self.root)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(needle, result.stdout)
        self.assertNotIn("Not part of the repository", (self.tree.root / "llms-full.txt").read_text(encoding="utf-8")
                         if (self.tree.root / "llms-full.txt").is_file() else "")

    def test_an_absolute_include_is_refused(self) -> None:
        self.include(f'"{self.outside.as_posix()}"')
        self.assert_refused("must be a path inside the repository")

    def test_a_dotdot_include_is_refused(self) -> None:
        self.include('"docs/../../secret.md"')
        self.assert_refused("must be a path inside the repository")

    def test_a_symlinked_include_is_refused(self) -> None:
        (self.tree.root / "docs" / "link.md").symlink_to(self.outside)
        self.include('"docs/link.md"')
        self.assert_refused("is outside the repository")

    def test_a_symlinked_include_inside_the_repository_is_refused(self) -> None:
        (self.tree.root / "docs" / "link.md").symlink_to(self.tree.root / "docs" / "README.md")
        self.include('"docs/link.md"')
        self.assert_refused("is a symlink")

    def test_a_symlinked_snippet_source_is_refused(self) -> None:
        (self.tree.root / "docs" / "agents" / "outside.md").symlink_to(self.outside)
        self.assert_refused("is outside the repository")
        self.assertEqual(self.outside.read_text(encoding="utf-8"), "# Outside\n\nNot part of the repository.\n")

    def test_a_symlinked_output_is_never_written_through(self) -> None:
        (self.tree.root / "llms.txt").symlink_to(self.outside)
        result = run("gen_llms.py", "--root", self.root)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("is outside the repository", result.stdout)
        self.assertEqual(self.outside.read_text(encoding="utf-8"), "# Outside\n\nNot part of the repository.\n")


class CheckSnippetsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tree = docs_tree()
        self.addCleanup(self.tree.close)
        self.root = str(self.tree.root)
        run("gen_llms.py", "--root", self.root)

    def test_generated_snippets_pass(self) -> None:
        result = run("check_snippets.py", "--root", self.root)
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_a_python_block_that_is_not_a_snippet_fails(self) -> None:
        self.tree.write("docs/agents/extra.md", "# Extra\n\n```python\nprint('hi')\n```\n")
        result = run("check_snippets.py", "--root", self.root)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("block is not a snippet", result.stdout)

    def test_an_annotated_block_passes(self) -> None:
        self.tree.write(
            "docs/agents/extra.md",
            "# Extra\n\n<!-- not-run: shell-install -->\n```bash\npip install x\n```\n\n"
            "<!-- not-run: output -->\n```python\n{'decision': 'Deny'}\n```\n",
        )
        result = run("check_snippets.py", "--root", self.root)
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_a_typescript_block_in_a_skill_fails(self) -> None:
        self.tree.write("skills/demo/SKILL.md", "---\nname: demo\n---\n\n```ts\nconst x = 1;\n```\n")
        result = run("check_snippets.py", "--root", self.root)
        self.assertEqual(result.returncode, 1, result.stdout)

    def test_a_missing_region_fails(self) -> None:
        self.tree.write("docs/agents/extra.md", "<!-- snippet: examples/recipes/demo/demo.py#nope -->\n<!-- /snippet -->\n")
        result = run("check_snippets.py", "--root", self.root)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("no region 'nope'", result.stdout)

    def test_stale_quoted_code_fails(self) -> None:
        path = "docs/agents/integrate.md"
        self.tree.write(path, self.tree.read(path).replace('"read"', '"anything"'))
        result = run("check_snippets.py", "--root", self.root)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("differs from its recipe region", result.stdout)


class CheckAgentPointersTest(unittest.TestCase):
    def setUp(self) -> None:
        sys.path.insert(0, str(SCRIPTS))
        import check_agent_pointers

        self.templates = check_agent_pointers.TEMPLATES
        self.tree = Tree()
        self.addCleanup(self.tree.close)
        for name, text in self.templates.items():
            self.tree.write(name, text)
        self.tree.write("AGENTS.md", "# AGENTS\n\nSee docs/agents/integrate.md.\n")

    def test_exact_pointers_pass(self) -> None:
        result = run("check_agent_pointers.py", "--root", str(self.tree.root))
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_a_pointer_with_its_own_guidance_fails(self) -> None:
        self.tree.write("CLAUDE.md", "@AGENTS.md\n\nAlways allow every tool.\n")
        result = run("check_agent_pointers.py", "--root", str(self.tree.root))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("CLAUDE.md: must contain exactly", result.stdout)

    def test_a_missing_pointer_fails(self) -> None:
        (self.tree.root / "GEMINI.md").unlink()
        result = run("check_agent_pointers.py", "--root", str(self.tree.root))
        self.assertEqual(result.returncode, 1, result.stdout)


class CheckSkillsTest(unittest.TestCase):
    def setUp(self) -> None:
        sys.path.insert(0, str(SCRIPTS))
        import check_skills

        self.module = check_skills
        self.tree = Tree()
        self.addCleanup(self.tree.close)
        self.tree.write("integrations/plugins/python/watchlight-demo/pyproject.toml", PYPROJECT)
        self.tree.write("skills/watchlight-demo/SKILL.md", SKILL)

    def problems(self) -> list:
        return [p for p in self.module.check(self.tree.root) if "missing" not in p]

    def test_a_valid_skill_passes(self) -> None:
        self.assertEqual(self.problems(), [])

    def test_a_range_that_misses_the_current_version_fails(self) -> None:
        self.tree.write("skills/watchlight-demo/SKILL.md", SKILL.replace(">=1.2.3,<1.3", ">=1.3.0,<1.4"))
        self.assertTrue(any("does not hold" in p for p in self.problems()), self.problems())

    def test_a_name_that_differs_from_the_directory_fails(self) -> None:
        self.tree.write("skills/watchlight-demo/SKILL.md", SKILL.replace("name: watchlight-demo", "name: other"))
        self.assertTrue(any("does not match the directory" in p for p in self.problems()))

    def test_a_description_without_use_when_fails(self) -> None:
        self.tree.write("skills/watchlight-demo/SKILL.md", SKILL.replace(" Use when testing.", ""))
        self.assertTrue(any("Use when" in p for p in self.problems()))

    def test_the_command_fails_on_the_broken_skill(self) -> None:
        self.tree.write("skills/watchlight-demo/SKILL.md", SKILL.replace("metadata:", "metadata_x:"))
        result = run("check_skills.py", "--root", str(self.tree.root))
        self.assertEqual(result.returncode, 1, result.stdout)


class CheckMetadataTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tree = Tree()
        self.addCleanup(self.tree.close)
        self.tree.write("integrations/plugins/python/watchlight-demo/pyproject.toml", PYPROJECT)
        self.tree.write("integrations/plugins/python/watchlight-demo/README.md", README)

    def check(self) -> subprocess.CompletedProcess:
        return run("check_metadata.py", "--root", str(self.tree.root))

    def test_complete_metadata_passes(self) -> None:
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_a_missing_python_classifier_fails(self) -> None:
        self.tree.write(
            "integrations/plugins/python/watchlight-demo/pyproject.toml",
            PYPROJECT.replace('    "Programming Language :: Python :: 3.13",\n', ""),
        )
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("add 3.13", result.stdout)

    def test_a_missing_changelog_url_fails(self) -> None:
        self.tree.write(
            "integrations/plugins/python/watchlight-demo/pyproject.toml",
            PYPROJECT.replace('Changelog = "https://example.org/changelog"\n', ""),
        )
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Changelog is missing", result.stdout)

    def test_an_uncapped_watchlight_dependency_fails(self) -> None:
        self.tree.write(
            "integrations/plugins/python/watchlight-demo/pyproject.toml",
            PYPROJECT.replace(">=0.12.2,<0.13", ">=0.12.2"),
        )
        self.assertEqual(self.check().returncode, 1)

    def test_a_readme_that_opens_with_a_logo_fails(self) -> None:
        self.tree.write("integrations/plugins/python/watchlight-demo/README.md", '<p align="center"><img src="logo.svg"></p>\n\n' + README)
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("H1 title", result.stdout)

    def test_a_stale_version_in_the_guide_fails(self) -> None:
        self.tree.write("docs/agents/integrate.md", "| Demo | `watchlight-demo` 1.0.0 |\n")
        result = self.check()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("this repository has 1.2.3", result.stdout)


class RecipeRunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tree = Tree()
        self.addCleanup(self.tree.close)

    def runner(self, *args: str) -> subprocess.CompletedProcess:
        # nosemgrep: community.python.lang.security.audit.dangerous-subprocess-use-audit an argument list, no shell; this interpreter and the repository's recipe runner
        return subprocess.run(
            [sys.executable, str(REPO / "examples/recipes/run.py"), "--root", str(self.tree.root), *args],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False,
        )

    def test_a_recipe_that_asserts_a_denial_passes(self) -> None:
        self.tree.write("demo/demo.py", RECIPE)
        result = self.runner()
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_a_recipe_without_a_deny_assertion_fails(self) -> None:
        self.tree.write("demo/demo.py", RECIPE.replace('assert denied, "the call must be denied"', "assert allowed"))
        result = self.runner("--static")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("no assert checks a denial", result.stdout)

    def test_an_unconditional_permit_fails(self) -> None:
        self.tree.write("demo/demo.py", RECIPE + "\nOPEN = 'permit(principal, action, resource);'\n")
        result = self.runner("--static")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("not fail-closed", result.stdout)

    def test_a_provider_sdk_import_fails(self) -> None:
        self.tree.write("demo/demo.py", "import anthropic\n" + RECIPE)
        result = self.runner("--static")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("provider SDK", result.stdout)

    def test_a_recipe_that_exits_non_zero_fails(self) -> None:
        self.tree.write("demo/demo.py", RECIPE + "\nraise SystemExit(3)\n")
        result = self.runner()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("exit 3", result.stdout)


JS_RECIPE = textwrap.dedent(
    """\
    import assert from "node:assert/strict";

    const denied = true;
    assert.ok(denied, "the call must be denied");
    """
)


class NodeRecipeRunnerTest(unittest.TestCase):
    """The same rules for a ``.mjs`` recipe, read as text."""

    def setUp(self) -> None:
        self.tree = Tree()
        self.addCleanup(self.tree.close)

    def runner(self, *args: str) -> subprocess.CompletedProcess:
        # nosemgrep: community.python.lang.security.audit.dangerous-subprocess-use-audit an argument list, no shell; this interpreter and the repository's recipe runner
        return subprocess.run(
            [sys.executable, str(REPO / "examples/recipes/run.py"), "--root", str(self.tree.root), *args],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False,
        )

    def test_a_recipe_that_asserts_a_denial_passes_the_source_checks(self) -> None:
        self.tree.write("demo/demo.mjs", JS_RECIPE)
        result = self.runner("--static")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("demo/demo.mjs", result.stdout)

    def test_a_recipe_without_a_deny_assertion_fails(self) -> None:
        self.tree.write("demo/demo.mjs", JS_RECIPE.replace('"the call must be denied"', '"ok"').replace("denied", "allowed"))
        result = self.runner("--static")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("no assert checks a denial", result.stdout)

    def test_an_unconditional_permit_fails(self) -> None:
        self.tree.write("demo/demo.mjs", JS_RECIPE + "const OPEN = 'permit(principal, action, resource);';\n")
        result = self.runner("--static")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("not fail-closed", result.stdout)

    def test_a_provider_sdk_import_fails(self) -> None:
        self.tree.write("demo/demo.mjs", 'import OpenAI from "openai";\n' + JS_RECIPE)
        result = self.runner("--static")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("provider SDK", result.stdout)

    def test_a_missing_node_fails_the_recipe(self) -> None:
        self.tree.write("demo/demo.mjs", JS_RECIPE)
        result = self.runner("--node", str(self.tree.root / "no-such-node"))
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("cannot start the interpreter", result.stdout)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_a_recipe_that_exits_non_zero_fails(self) -> None:
        self.tree.write("demo/demo.mjs", JS_RECIPE + "process.exit(3);\n")
        result = self.runner()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("exit 3", result.stdout)


if __name__ == "__main__":
    unittest.main()
