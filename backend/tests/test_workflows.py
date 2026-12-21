"""Tests validating MIT LICENSE and GitHub Actions CI/release workflows."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from backend.app.version import APP_VERSION

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - optional fallback when PyYAML is absent
    yaml = None

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LICENSE_PATH = _REPO_ROOT / "LICENSE"
_CI_WORKFLOW_PATH = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
_RELEASE_WORKFLOW_PATH = _REPO_ROOT / ".github" / "workflows" / "release.yml"


def _load_workflow(path: Path) -> tuple[str, dict[str, Any] | None]:
    assert path.is_file(), f"Missing workflow file: {path}"
    text = path.read_text(encoding="utf-8")
    assert text.strip(), f"Workflow file is empty: {path}"
    assert "\t" not in text, f"Workflow file contains tab indentation: {path}"
    parsed: dict[str, Any] | None = None
    if yaml is not None:
        loaded = yaml.safe_load(text)
        assert isinstance(loaded, dict), f"Workflow did not parse to a mapping: {path}"
        parsed = loaded
    return text, parsed


def _get_triggers(doc: dict[str, Any]) -> dict[str, Any]:
    # PyYAML uses YAML 1.1 rules where unquoted `on` parses as boolean True.
    triggers = doc.get("on", doc.get(True))
    assert isinstance(triggers, dict), "Workflow `on:` triggers must be a mapping."
    return triggers


def _find_step(steps: list[dict[str, Any]], predicate) -> tuple[int, dict[str, Any]]:
    for idx, step in enumerate(steps):
        if predicate(step):
            return idx, step
    raise AssertionError("Expected workflow step not found.")


def _find_powershell_executable() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


def test_license_is_mit_attributed_to_tomasz_furtek() -> None:
    assert _LICENSE_PATH.is_file(), f"Missing LICENSE file at {_LICENSE_PATH}"
    text = _LICENSE_PATH.read_text(encoding="utf-8")
    assert "MIT License" in text
    assert "Copyright (c) 2026 Tomasz Furtek" in text
    assert "Permission is hereby granted, free of charge" in text
    assert 'THE SOFTWARE IS PROVIDED "AS IS"' in text


def test_workflows_exist_and_parse_cleanly() -> None:
    for workflow_path in (_CI_WORKFLOW_PATH, _RELEASE_WORKFLOW_PATH):
        text, doc = _load_workflow(workflow_path)
        assert re.search(r"^name:\s+\S+", text, re.MULTILINE)
        assert re.search(r"^on:\s*$", text, re.MULTILINE)
        assert re.search(r"^jobs:\s*$", text, re.MULTILINE)
        if doc is not None:
            assert isinstance(doc.get("name"), str) and doc["name"].strip()
            _get_triggers(doc)
            assert isinstance(doc.get("jobs"), dict) and doc["jobs"]


def test_ci_workflow_configuration() -> None:
    text, doc = _load_workflow(_CI_WORKFLOW_PATH)

    assert "windows-latest" in text
    assert "actions/checkout@v4" in text
    assert "actions/setup-python@v5" in text
    assert 'python-version: "3.14"' in text
    assert "actions/setup-node@v4" in text
    assert 'node-version: "24"' in text
    assert "frontend/package-lock.json" in text
    assert "python -m pip install --upgrade pip" in text
    assert 'pip install -e ".[dev]"' in text
    assert "npm --prefix frontend ci" in text
    assert "pytest -v" in text
    assert "npm --prefix frontend test" in text
    assert "npm --prefix frontend run build" in text

    if doc is not None:
        triggers = _get_triggers(doc)
        assert "push" in triggers and "pull_request" in triggers
        for event_name in ("push", "pull_request"):
            branches = triggers[event_name]["branches"]
            assert "master" in branches
            assert "main" in branches

        jobs = doc["jobs"]
        assert "test" in jobs
        test_job = jobs["test"]
        assert test_job["runs-on"] == "windows-latest"

        steps = test_job["steps"]
        assert any(s.get("uses") == "actions/checkout@v4" for s in steps)
        py_step = next(s for s in steps if s.get("uses") == "actions/setup-python@v5")
        assert str(py_step["with"]["python-version"]) == "3.14"

        node_step = next(s for s in steps if s.get("uses") == "actions/setup-node@v4")
        assert str(node_step["with"]["node-version"]) == "24"
        assert node_step["with"]["cache"] == "npm"
        assert node_step["with"]["cache-dependency-path"] == "frontend/package-lock.json"

        run_blob = "\n".join(str(s.get("run", "")) for s in steps)
        assert "pytest -v" in run_blob
        assert "npm --prefix frontend test" in run_blob
        assert "npm --prefix frontend run build" in run_blob


def test_release_workflow_triggers_permissions_and_toolchain() -> None:
    text, doc = _load_workflow(_RELEASE_WORKFLOW_PATH)

    assert "v*.*.*" in text
    assert "workflow_dispatch" in text
    assert "contents: write" in text
    assert "windows-latest" in text
    assert "actions/checkout@v4" in text
    assert "actions/setup-python@v5" in text
    assert 'python-version: "3.14"' in text
    assert "actions/setup-node@v4" in text
    assert 'node-version: "24"' in text
    assert "frontend/package-lock.json" in text
    assert "python -m pip install --upgrade pip" in text
    assert 'pip install -e ".[dev,build]"' in text
    assert "npm --prefix frontend ci" in text

    if doc is not None:
        triggers = _get_triggers(doc)
        assert "v*.*.*" in triggers["push"]["tags"]
        dispatch = triggers["workflow_dispatch"]
        assert "tag" in dispatch["inputs"]
        assert dispatch["inputs"]["tag"]["required"] is False
        assert dispatch["inputs"]["tag"]["type"] == "string"

        permissions = doc.get("permissions") or doc["jobs"]["build-and-release"].get("permissions")
        assert isinstance(permissions, dict)
        assert permissions.get("contents") == "write"

        job = doc["jobs"]["build-and-release"]
        assert job["runs-on"] == "windows-latest"


def test_release_workflow_version_gate_build_smoke_checksum_and_publish() -> None:
    text, doc = _load_workflow(_RELEASE_WORKFLOW_PATH)

    # Structural assertions independent of PyYAML
    assert "backend.app.version" in text
    assert "APP_VERSION" in text
    assert "pytest -v" in text
    assert "npm --prefix frontend test" in text
    assert "npm --prefix frontend run build" in text
    assert "pyinstaller --clean --noconfirm InstagramUnsave.spec" in text
    assert "InstagramUnsave.exe" in text
    assert "--smoke-check" in text
    assert "Start-Process" in text
    assert "SHA256SUMS.txt" in text
    assert "parse_sha256sums" in text
    assert "SystemExit" in text
    assert "softprops/action-gh-release@v2" in text
    assert "dist/InstagramUnsave.exe" in text
    assert "dist/SHA256SUMS.txt" in text

    # Ensure GUI-subsystem exe is never invoked bare without Start-Process -Wait
    assert not re.search(
        r"^\s*\.?\\?dist\\InstagramUnsave\.exe\s+--smoke-check",
        text,
        re.MULTILINE,
    ), "GUI-subsystem InstagramUnsave.exe must be run via Start-Process -Wait -PassThru."

    if doc is not None:
        steps = doc["jobs"]["build-and-release"]["steps"]

        idx_gate, gate_step = _find_step(
            steps,
            lambda s: "APP_VERSION" in str(s.get("run", ""))
            and "backend.app.version" in str(s.get("run", "")),
        )
        gate_id = gate_step.get("id")
        assert gate_id, "Version verification gate step must have an `id` for tag output."
        gate_run = str(gate_step["run"])
        assert "${{ inputs.tag }}" not in gate_run, (
            "Pass workflow_dispatch inputs via env:, never interpolate directly in run:."
        )
        assert "INPUT_TAG" in (gate_step.get("env") or {})
        assert "GITHUB_REF_NAME" in gate_run
        assert "^v\\d+\\.\\d+\\.\\d+$" in gate_run
        assert "GITHUB_OUTPUT" in gate_run

        idx_pytest, _ = _find_step(steps, lambda s: "pytest -v" in str(s.get("run", "")))
        idx_fe_test, _ = _find_step(
            steps, lambda s: "npm --prefix frontend test" in str(s.get("run", ""))
        )
        idx_fe_build, _ = _find_step(
            steps, lambda s: "npm --prefix frontend run build" in str(s.get("run", ""))
        )
        idx_pyinstaller, _ = _find_step(
            steps,
            lambda s: "pyinstaller --clean --noconfirm InstagramUnsave.spec"
            in str(s.get("run", "")),
        )
        idx_smoke, smoke_step = _find_step(
            steps, lambda s: "--smoke-check" in str(s.get("run", ""))
        )
        idx_sums, sums_step = _find_step(
            steps,
            lambda s: "SHA256SUMS.txt" in str(s.get("run", ""))
            and "parse_sha256sums" in str(s.get("run", "")),
        )
        idx_release, release_step = _find_step(
            steps, lambda s: s.get("uses") == "softprops/action-gh-release@v2"
        )

        # Strict pipeline ordering: version gate MUST precede tests, builds, and release
        assert (
            idx_gate
            < idx_pytest
            < idx_fe_test
            < idx_fe_build
            < idx_pyinstaller
            < idx_smoke
            < idx_sums
            < idx_release
        )

        # Verify GUI-subsystem smoke check uses Start-Process -Wait -PassThru + ExitCode
        smoke_run = str(smoke_step["run"])
        assert "Start-Process" in smoke_run
        assert "InstagramUnsave.exe" in smoke_run
        assert "--smoke-check" in smoke_run
        assert "-Wait" in smoke_run
        assert "-PassThru" in smoke_run
        assert "-RedirectStandardOutput" in smoke_run
        assert "-RedirectStandardError" in smoke_run
        assert "ExitCode" in smoke_run

        # Verify checksum step raises SystemExit (not assert) and uses parse_sha256sums
        sums_run = str(sums_step["run"])
        assert "Get-FileHash" in sums_run
        assert "ToLowerInvariant()" in sums_run
        assert "UTF8Encoding($false)" in sums_run
        assert "parse_sha256sums" in sums_run
        assert "raise SystemExit" in sums_run
        assert not re.search(r"\bassert\b", sums_run), (
            "Checksum validation must raise SystemExit explicitly instead of assert."
        )

        # Verify GitHub Release action publishes verified tag + both release artifacts
        release_with = release_step["with"]
        assert release_with["tag_name"] == f"${{{{ steps.{gate_id}.outputs.tag }}}}"
        assert release_with["generate_release_notes"] is True
        release_files = str(release_with["files"])
        assert "dist/InstagramUnsave.exe" in release_files
        assert "dist/SHA256SUMS.txt" in release_files


@pytest.mark.skipif(
    sys.platform != "win32" or yaml is None or _find_powershell_executable() is None,
    reason="PowerShell runtime execution test requires Windows + PyYAML + PowerShell",
)
@pytest.mark.parametrize(
    ("event_name", "ref_type", "ref_name", "input_tag", "expected_ok", "expected_tag"),
    [
        ("push", "tag", f"v{APP_VERSION}", "", True, f"v{APP_VERSION}"),
        ("push", "tag", "v99.99.99", "", False, None),
        ("push", "tag", f"v{APP_VERSION}-rc1", "", False, None),
        ("push", "tag", APP_VERSION, "", False, None),
        ("push", "tag", f"V{APP_VERSION}", "", False, None),
        ("workflow_dispatch", "branch", "master", "", True, f"v{APP_VERSION}"),
        ("workflow_dispatch", "branch", "master", f"v{APP_VERSION}", True, f"v{APP_VERSION}"),
        ("workflow_dispatch", "branch", "master", "v9.8.7", False, None),
        ("workflow_dispatch", "branch", "master", "not-a-tag", False, None),
        ("workflow_dispatch", "tag", f"v{APP_VERSION}", "", True, f"v{APP_VERSION}"),
        ("workflow_dispatch", "tag", "v9.9.9", "", False, None),
    ],
)
def test_release_version_gate_powershell_execution(
    tmp_path: Path,
    event_name: str,
    ref_type: str,
    ref_name: str,
    input_tag: str,
    expected_ok: bool,
    expected_tag: str | None,
) -> None:
    _, doc = _load_workflow(_RELEASE_WORKFLOW_PATH)
    assert doc is not None
    steps = doc["jobs"]["build-and-release"]["steps"]
    _, gate_step = _find_step(
        steps,
        lambda s: "APP_VERSION" in str(s.get("run", ""))
        and "backend.app.version" in str(s.get("run", "")),
    )

    script_file = tmp_path / "verify_version.ps1"
    script_file.write_text(str(gate_step["run"]), encoding="utf-8")
    github_output = tmp_path / "github_output.txt"
    github_output.write_text("", encoding="utf-8")

    env = os.environ.copy()
    venv_bin = str(Path(sys.executable).resolve().parent)
    env["PATH"] = f"{venv_bin}{os.pathsep}{env.get('PATH', '')}"
    env["PYTHONPATH"] = str(_REPO_ROOT)
    env["GITHUB_EVENT_NAME"] = event_name
    env["GITHUB_REF_TYPE"] = ref_type
    env["GITHUB_REF_NAME"] = ref_name
    env["GITHUB_REF"] = f"refs/{'tags' if ref_type == 'tag' else 'heads'}/{ref_name}"
    env["INPUT_TAG"] = input_tag
    env["GITHUB_OUTPUT"] = str(github_output)

    shell = _find_powershell_executable()
    assert shell is not None
    result = subprocess.run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_file)],
        cwd=str(_REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    if expected_ok:
        assert result.returncode == 0, (
            f"Expected gate to pass, got {result.returncode}.\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        output_bytes = github_output.read_bytes()
        assert not output_bytes.startswith(b"\xef\xbb\xbf"), "GITHUB_OUTPUT should not have BOM"
        assert f"tag={expected_tag}" in output_bytes.decode("utf-8").splitlines()
    else:
        assert result.returncode != 0, (
            f"Expected gate to fail for event={event_name} ref={ref_name} input={input_tag}.\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )


@pytest.mark.skipif(
    sys.platform != "win32" or yaml is None or _find_powershell_executable() is None,
    reason="PowerShell runtime execution test requires Windows + PyYAML + PowerShell",
)
def test_release_checksum_step_powershell_execution_with_pythonoptimize(tmp_path: Path) -> None:
    _, doc = _load_workflow(_RELEASE_WORKFLOW_PATH)
    assert doc is not None
    steps = doc["jobs"]["build-and-release"]["steps"]
    _, sums_step = _find_step(
        steps,
        lambda s: "SHA256SUMS.txt" in str(s.get("run", ""))
        and "parse_sha256sums" in str(s.get("run", "")),
    )

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    fake_exe = dist_dir / "InstagramUnsave.exe"
    payload = b"MZ-dummy-instagram-unsave-release-binary"
    fake_exe.write_bytes(payload)
    expected_hash = hashlib.sha256(payload).hexdigest().lower()

    script_file = tmp_path / "gen_sums.ps1"
    script_file.write_text(str(sums_step["run"]), encoding="utf-8")

    env = os.environ.copy()
    venv_bin = str(Path(sys.executable).resolve().parent)
    env["PATH"] = f"{venv_bin}{os.pathsep}{env.get('PATH', '')}"
    env["PYTHONPATH"] = str(_REPO_ROOT)
    env["PYTHONOPTIMIZE"] = "2"

    shell = _find_powershell_executable()
    assert shell is not None
    result = subprocess.run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_file)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"Checksum step failed (code {result.returncode}).\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )

    sums_bytes = (dist_dir / "SHA256SUMS.txt").read_bytes()
    assert not sums_bytes.startswith(b"\xef\xbb\xbf"), "SHA256SUMS.txt must not have UTF-8 BOM"
    assert sums_bytes.decode("utf-8") == f"{expected_hash}  InstagramUnsave.exe\n"

    # Tamper with expected hash argument in the step script to confirm SystemExit fires under PYTHONOPTIMIZE=2
    tampered_script = str(sums_step["run"]).replace("$SumsPath $Hash", "$SumsPath '0000'")
    assert tampered_script != str(sums_step["run"])
    tampered_file = tmp_path / "gen_sums_tampered.ps1"
    tampered_file.write_text(tampered_script, encoding="utf-8")
    tampered_result = subprocess.run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(tampered_file)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert tampered_result.returncode != 0, (
        "Checksum verification MUST fail on mismatch even with PYTHONOPTIMIZE=2."
    )


@pytest.mark.skipif(
    sys.platform != "win32" or yaml is None or _find_powershell_executable() is None,
    reason="PowerShell AST syntax validation requires Windows + PyYAML + PowerShell",
)
@pytest.mark.parametrize("workflow_path", [_CI_WORKFLOW_PATH, _RELEASE_WORKFLOW_PATH])
def test_all_workflow_powershell_steps_parse_without_syntax_errors(
    tmp_path: Path, workflow_path: Path
) -> None:
    _, doc = _load_workflow(workflow_path)
    assert doc is not None
    shell = _find_powershell_executable()
    assert shell is not None

    scripts: list[tuple[str, Path]] = []
    for job_name, job in doc["jobs"].items():
        for idx, step in enumerate(job.get("steps", [])):
            run_body = step.get("run")
            if not run_body:
                continue
            step_label = f"{job_name}[{idx}]:{step.get('name', 'unnamed')}"
            ps_file = tmp_path / f"step_{job_name}_{idx}.ps1"
            ps_file.write_text(str(run_body), encoding="utf-8")
            scripts.append((step_label, ps_file))

    assert scripts, f"Expected at least one PowerShell run step in {workflow_path}"

    parser_script = tmp_path / "check_ast.ps1"
    parser_script.write_text(
        "\n".join(
            [
                "param([string[]]$Files)",
                "$hadErrors = $false",
                "foreach ($file in $Files) {",
                "  $tokens = $null",
                "  $errors = $null",
                "  [void][System.Management.Automation.Language.Parser]::ParseFile($file, [ref]$tokens, [ref]$errors)",
                "  if ($errors -and $errors.Count -gt 0) {",
                "    $hadErrors = $true",
                "    foreach ($err in $errors) {",
                "      Write-Error \"$file`: $($err.Message)\"",
                "    }",
                "  }",
                "}",
                "if ($hadErrors) { exit 1 }",
            ]
        ),
        encoding="utf-8",
    )

    result = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(parser_script),
            *[str(p) for _, p in scripts],
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"PowerShell syntax errors in {workflow_path.name}:\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
