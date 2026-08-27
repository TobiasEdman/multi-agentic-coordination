from __future__ import annotations

import tomllib
from pathlib import Path

import agentic_task


def test_package_version_matches_project_metadata() -> None:
    pyproject = Path(__file__).parents[1] / "pyproject.toml"
    project_version = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"][
        "version"
    ]

    assert agentic_task.__version__ == project_version
