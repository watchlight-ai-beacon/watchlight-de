"""The package declares no optional extras and ships its type marker.

It is a pure translator: it depends on no agent framework or model
provider SDK.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent


def test_package_has_no_optional_extras_but_dev():
    tomllib = pytest.importorskip("tomllib")

    project = tomllib.loads((_ROOT / "pyproject.toml").read_text())["project"]
    assert set(project.get("optional-dependencies", {})) == {"dev"}
    # The one requirement is the SDK: no framework or provider SDK.
    assert [d.split(">")[0].split("<")[0].strip() for d in project["dependencies"]] == [
        "watchlight-agent-sdk"
    ]


def test_package_ships_py_typed():
    tomllib = pytest.importorskip("tomllib")

    pyproject = tomllib.loads((_ROOT / "pyproject.toml").read_text())
    assert (_ROOT / "watchlight_msaf" / "py.typed").is_file()
    assert pyproject["tool"]["setuptools"]["package-data"]["watchlight_msaf"] == ["py.typed"]
