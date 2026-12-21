"""Tests ensuring application version strings stay synchronized across backend, package metadata, and frontend."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

from backend.app.updater import parse_semver
from backend.app.version import APP_VERSION

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _read_pyproject_version() -> str:
    pyproject_path = _REPO_ROOT / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    version = data["project"]["version"]
    assert isinstance(version, str), f"Expected string project.version in {pyproject_path}"
    return version


def _read_frontend_package_version() -> str:
    package_json_path = _REPO_ROOT / "frontend" / "package.json"
    data = json.loads(package_json_path.read_text(encoding="utf-8"))
    version = data["version"]
    assert isinstance(version, str), f"Expected string version in {package_json_path}"
    return version


def test_app_version_is_valid_canonical_semver() -> None:
    parsed = parse_semver(APP_VERSION)
    assert len(parsed) == 3
    assert all(isinstance(part, int) and part >= 0 for part in parsed)
    assert ".".join(str(part) for part in parsed) == APP_VERSION


def test_versions_synchronized_across_pyproject_backend_and_frontend() -> None:
    pyproject_version = _read_pyproject_version()
    frontend_version = _read_frontend_package_version()

    assert pyproject_version == APP_VERSION, (
        f"Version mismatch: pyproject.toml={pyproject_version!r} != "
        f"backend/app/version.py={APP_VERSION!r}"
    )
    assert frontend_version == APP_VERSION, (
        f"Version mismatch: frontend/package.json={frontend_version!r} != "
        f"backend/app/version.py={APP_VERSION!r}"
    )
    assert pyproject_version == frontend_version == APP_VERSION
