"""``scripts/check_docs_gfm.py`` — the docs are plain GitHub Markdown.

Each rule has one deliberately bad page in ``tests/fixtures/docs_gfm/`` and must
fail on it, with that rule's name. A page that uses every allowed shape (an
alert, inline code, a fence holding Docusaurus syntax, anchors GitHub makes)
must pass, so the rules cannot be satisfied by flagging everything.
"""
from __future__ import annotations

import importlib.util
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_docs_gfm.py"
FIXTURES = ROOT / "tests" / "fixtures" / "docs_gfm"

_spec = importlib.util.spec_from_file_location("check_docs_gfm", SCRIPT)
check_docs_gfm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_docs_gfm)


def _rules(name: str):
    problems = check_docs_gfm.check_file(FIXTURES / name)
    return sorted({rule for _, _, rule, _ in problems})


def test_a_page_in_plain_github_markdown_passes():
    assert check_docs_gfm.check_file(FIXTURES / "good.md") == []


@pytest.mark.parametrize(
    "fixture, rule",
    [
        ("bad-admonition.md", "admonition"),
        ("bad-frontmatter.md", "frontmatter"),
        ("bad-mdx-import.md", "mdx"),
        ("bad-mdx-component.md", "mdx"),
        ("bad-mdx-heading-id.md", "mdx"),
        ("bad-absolute-link.md", "absolute-link"),
        ("bad-site-link.md", "site-link"),
        ("bad-broken-file.md", "broken-link"),
        ("bad-broken-anchor.md", "broken-link"),
        ("bad-escape-link.md", "broken-link"),
    ],
)
def test_each_rule_fails_its_bad_page(fixture, rule):
    assert _rules(fixture) == [rule]


def test_the_command_exits_non_zero_and_names_the_rule(capsys):
    assert check_docs_gfm.main([str(FIXTURES / "bad-admonition.md")]) == 1
    assert "[admonition]" in capsys.readouterr().out

    good = [str(FIXTURES / "good.md"), str(FIXTURES / "other.md")]
    assert check_docs_gfm.main(good) == 0, capsys.readouterr().out


def test_a_link_that_leaves_the_repository_is_refused_without_reading_it(monkeypatch):
    read = []
    real = check_docs_gfm.anchors
    monkeypatch.setattr(check_docs_gfm, "anchors", lambda text: read.append(text) or real(text))
    problems = check_docs_gfm.check_file(FIXTURES / "bad-escape-link.md")
    assert [m for _, _, _, m in problems] and all("leaves the repository" in m for _, _, _, m in problems)
    assert read == []


def test_a_missing_file_is_a_usage_error():
    assert check_docs_gfm.main([str(FIXTURES / "no-such-file.md")]) == 2


@pytest.mark.parametrize(
    "heading, anchor",
    [
        ("Install `watchlight` — the package", "install-watchlight--the-package"),
        ("What the engine resolves", "what-the-engine-resolves"),
        ("Obligations (`obligations`) on an allow", "obligations-obligations-on-an-allow"),
        ("Framework adapters — what each one can express", "framework-adapters--what-each-one-can-express"),
        ("0.13.0", "0130"),
        ("[A link](other.md) and **bold**", "a-link-and-bold"),
        ("snake_case_name", "snake_case_name"),
    ],
)
def test_anchors_follow_github_slugs(heading, anchor):
    assert check_docs_gfm.slug(heading) == anchor
