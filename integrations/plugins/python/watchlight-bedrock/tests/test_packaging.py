"""The package depends on no provider SDK and offers no extra that installs one.

boto3 and botocore are the user's to install: the plugin checks the models
of the clients it wraps instead (see ``watchlight_bedrock.sdk_model``).
"""

from __future__ import annotations

import subprocess
import sys
from email.parser import Parser
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent


def _project() -> dict:
    tomllib = pytest.importorskip("tomllib")
    return tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def _name(requirement: str) -> str:
    for stop in "<>=!~;[ ":
        requirement = requirement.split(stop)[0]
    return requirement.strip().lower()


def test_package_has_no_optional_extras_but_dev() -> None:
    extras = _project().get("optional-dependencies", {})
    assert set(extras) == {"dev"}
    for requirements in extras.values():
        assert not {_name(r) for r in requirements} & {"boto3", "botocore", "aiobotocore"}


def test_package_requires_only_the_sdk_and_httpx() -> None:
    assert sorted(_name(d) for d in _project()["dependencies"]) == ["httpx", "watchlight-agent-sdk"]


def test_built_metadata_offers_no_aws_extra(tmp_path: Path) -> None:
    """The metadata a wheel is built with names no ``aws`` extra and no
    boto3 requirement."""
    pytest.importorskip("setuptools")
    script = (
        "import sys, setuptools.build_meta as b; "
        "print(b.prepare_metadata_for_build_wheel(sys.argv[1]))"
    )
    # nosemgrep: community.python.lang.security.audit.dangerous-subprocess-use-audit runs this interpreter on a constant script with a pytest tmp_path, no outside input
    out = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    dist_info = out.stdout.strip().splitlines()[-1]
    metadata = Parser().parsestr((tmp_path / dist_info / "METADATA").read_text(encoding="utf-8"))
    assert metadata.get_all("Provides-Extra") == ["dev"]
    requires = metadata.get_all("Requires-Dist") or []
    assert not [r for r in requires if _name(r) in {"boto3", "botocore", "aiobotocore"}]
