"""Release hygiene: the package version must match the project metadata."""

import tomllib
from pathlib import Path

import cobro_inmediato

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def test_package_version_matches_pyproject() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]

    assert cobro_inmediato.__version__ == project["version"]
