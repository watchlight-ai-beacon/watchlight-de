"""The msaf package translates events and enforces nothing.

Its README and package metadata must say so, and must not claim
authorization or fail-closed enforcement the package does not perform.
Samples keep credentials out of source code.
"""

from __future__ import annotations

import re
from pathlib import Path

import watchlight_msaf

_ROOT = Path(__file__).resolve().parent.parent


def test_readme_states_no_enforcement():
    text = (_ROOT / "README.md").read_text()
    assert "authorize every agent action" not in text
    assert "puts a Watchlight authorization decision in front of" not in text
    assert "It does not enforce anything" in text


def test_pyproject_description_does_not_claim_enforcement():
    text = (_ROOT / "pyproject.toml").read_text()
    desc = re.search(r'^description = "(.*)"', text, re.MULTILINE).group(1)
    assert "fail-closed" not in desc
    assert "authorize" not in desc


def test_package_docstring_states_no_enforcement():
    assert "does not" in watchlight_msaf.__doc__
    assert "never blocks or denies" in watchlight_msaf.__doc__


def test_readme_has_no_inline_api_key():
    text = (_ROOT / "README.md").read_text()
    assert not re.search(r"api_key\s*=\s*[\"']", text)


def test_no_doc_claims_a_parent_run_id_the_translator_never_reads():
    from watchlight_msaf import traces

    for text in ((_ROOT / "README.md").read_text(), traces.__doc__, traces._on_run_start.__doc__):
        assert "parent_run_id" not in text
    readme = (_ROOT / "README.md").read_text()
    assert "that step's own `execution_id`" in readme
    assert "`parent_execution_id`" in readme


def test_readme_says_the_objective_leaves_the_process():
    readme = (_ROOT / "README.md").read_text()
    assert "cut to 256 bytes" in readme
    # Everything that leaves is listed, not only the objective.
    for item in ("tool argument key names", "tool and model names", "exception class names",
                 "outcome, intent category, decision and action verb"):
        assert item in readme
    assert "the one free text" not in readme


def test_docs_say_values_are_normalized_not_that_none_is_replaced():
    from watchlight_msaf import traces

    readme = (_ROOT / "README.md").read_text()
    for text in (readme, traces.__doc__):
        assert "never replaced with a value the translator did not see" not in text
        assert "one free text" not in text
    assert "recorded as `unknown`" in readme
    assert "never dropped over a counter" in readme


def test_readme_says_a_model_call_is_recorded_once():
    readme = (_ROOT / "README.md").read_text()
    assert "| `chat_completion_request` | nothing" in readme



def test_readme_says_a_cleaned_name_is_flagged_and_its_plan_withheld():
    readme = (_ROOT / "README.md").read_text()
    assert '"tool_name_cleaned": true' in readme
    assert '"model_name_cleaned": true' in readme
    assert "gets no `plan_observed`, so downstream reports a plan/act mismatch" in readme
