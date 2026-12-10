"""The docs show the greenfield sample policy exactly as the SDK renders it.

``watchlight_core.greenfield_require_declared_policy()`` is the one greenfield
sample. ``docs/integrations.md`` shows it as a ``cedar`` block, the API
reference shows it on one line, and every Python plugin README links to the
docs section instead of carrying a copy.
"""

from __future__ import annotations

import importlib
import pathlib
import re
import sys
import types

ROOT = pathlib.Path(__file__).resolve().parents[1]
PLUGINS = ROOT / "integrations" / "plugins" / "python"


def _source_greenfield():
    """``watchlight_core.greenfield`` loaded from this checkout's source, not
    from an installed ``watchlight_core``: the repository suite also runs
    where the SDK is not installed, or where a released one is. The module
    needs only ``watchlight_core.actions`` (standard library only)."""
    name = "_greenfield_sample_docs_src"
    if name not in sys.modules:
        package = types.ModuleType(name)
        package.__path__ = [str(PLUGINS / "watchlight-core" / "watchlight_core")]
        sys.modules[name] = package
    return importlib.import_module(f"{name}.greenfield")


_GREENFIELD = _source_greenfield()
GOVERNANCE_ACTIONS = _GREENFIELD.GOVERNANCE_ACTIONS
greenfield_require_declared_policy = _GREENFIELD.greenfield_require_declared_policy
SECTION_LINK = "docs/integrations.md#require-a-declared-intent-greenfield"
SAMPLE_ID = '@id("greenfield-require-declared-intent")'

#: The plugins whose README must link to the sample: every plugin that sends
#: decisions (``watchlight-msaf`` only translates events).
PLUGIN_READMES = sorted(
    p / "README.md"
    for p in PLUGINS.glob("watchlight-*")
    if (p / "README.md").is_file()
    and p.name not in ("watchlight-msaf", "watchlight-agent-sdk-testing", "watchlight-core")
)


def _cedar_blocks(text: str):
    return re.findall(r"^```cedar\n(.*?)^```", text, re.S | re.M)


def test_the_integrations_page_shows_the_rendered_sample() -> None:
    text = (ROOT / "docs" / "integrations.md").read_text(encoding="utf-8")
    samples = [b.strip() for b in _cedar_blocks(text) if SAMPLE_ID in b]
    assert samples == [greenfield_require_declared_policy()]


def test_the_integrations_page_lists_every_governance_action() -> None:
    text = (ROOT / "docs" / "integrations.md").read_text(encoding="utf-8")
    section = text[text.index("### Require a declared intent (greenfield)"):]
    section = section[: section.index("\n### ", 1)]
    for action in GOVERNANCE_ACTIONS:
        assert f"| `{action}` |" in section, action


def test_the_api_reference_shows_the_rendered_sample_on_one_line() -> None:
    text = (ROOT / "docs" / "agents" / "reference.md").read_text(encoding="utf-8")
    assert f"`{' '.join(greenfield_require_declared_policy().split())}`" in text


def test_every_plugin_readme_links_to_the_sample_and_carries_no_copy() -> None:
    assert len(PLUGIN_READMES) >= 8
    for readme in PLUGIN_READMES:
        text = readme.read_text(encoding="utf-8")
        assert SECTION_LINK in text, readme
        assert "greenfield_require_declared_policy()" in text, readme
        assert "intent_provenance ==" not in text, readme


def test_no_page_carries_a_different_greenfield_sample() -> None:
    pages = [*ROOT.glob("docs/**/*.md"), ROOT / "README.md", *PLUGINS.glob("*/README.md")]
    for page in pages:
        text = page.read_text(encoding="utf-8")
        for block in _cedar_blocks(text):
            if SAMPLE_ID in block:
                assert block.strip() == greenfield_require_declared_policy(), page
