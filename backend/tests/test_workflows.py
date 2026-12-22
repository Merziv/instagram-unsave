"""Tests validating MIT LICENSE and GitHub Actions CI/release workflows."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tomllib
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
_BUILD_SCRIPT_PATH = _REPO_ROOT / "scripts" / "build_release.ps1"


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


def test_release_workflow_gates_builds_and_publishes_in_order() -> None:
    _, doc = _load_workflow(_RELEASE_WORKFLOW_PATH)
    if doc is None:
        pytest.skip("PyYAML is required to inspect workflow steps.")
    steps = doc["jobs"]["build-and-release"]["steps"]

    idx_install, install_step = _find_step(
        steps, lambda s: 'pip install -e ".[dev,build]"' in str(s.get("run", ""))
    )
    # build_release.ps1 takes its tools from .venv
    assert "python -m venv .venv" in install_step["run"]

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

    idx_build, _ = _find_step(
        steps, lambda s: str(s.get("run", "")).startswith(".\\scripts\\build_release.ps1")
    )
    idx_release, release_step = _find_step(
        steps, lambda s: "gh release create" in str(s.get("run", ""))
    )
    assert idx_install < idx_gate < idx_build < idx_release

    # The job holds a token that can write to the repository: only GitHub's own actions may run.
    for step in steps:
        assert str(step.get("uses", "actions/")).startswith("actions/"), step["uses"]

    assert release_step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert release_step["env"]["RELEASE_TAG"] == f"${{{{ steps.{gate_id}.outputs.tag }}}}"
    release_run = str(release_step["run"])
    assert "gh release create $env:RELEASE_TAG" in release_run
    assert "dist/InstagramUnsave.exe" in release_run
    assert "dist/SHA256SUMS.txt" in release_run
    assert "--target $env:GITHUB_SHA" in release_run
    assert "--generate-notes" in release_run


def test_build_script_tests_before_it_builds_and_checks_the_result() -> None:
    script = _BUILD_SCRIPT_PATH.read_text(encoding="utf-8")
    stages = [
        "& $PytestExe -v",
        "& npm --prefix frontend test",
        "& npm --prefix frontend run build",
        "& $PyInstallerExe --clean --noconfirm $SpecPath",
        "Start-Process -FilePath $ExePath",
        "Get-FileHash -LiteralPath $ExePath",
        "parse_sha256sums(text, 'InstagramUnsave.exe')",
    ]
    positions = [script.index(stage) for stage in stages]
    assert positions == sorted(positions)

    # The exe has no console: only Start-Process -Wait -PassThru gives its exit code.
    smoke = script[script.index("[5/6]") : script.index("[6/6]")]
    for part in ("--smoke-check", "-Wait", "-PassThru", "ExitCode"):
        assert part in smoke


def test_workflows_install_pinned_versions_of_every_dependency() -> None:
    for workflow_path in (_CI_WORKFLOW_PATH, _RELEASE_WORKFLOW_PATH):
        text, _ = _load_workflow(workflow_path)
        installs = [line for line in text.splitlines() if "pip install -e" in line]
        assert installs and all("-c constraints.txt" in line for line in installs)

    def normalized(name: str) -> str:
        return re.sub(r"[-_.]+", "-", name).lower()

    pins = [
        line
        for line in (_REPO_ROOT / "constraints.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert all(re.fullmatch(r"[A-Za-z0-9_.-]+==\S+", pin) for pin in pins), pins
    pinned = {normalized(pin.split("==")[0]) for pin in pins}

    project = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    wanted = [*project["dependencies"]]
    for extra in project["optional-dependencies"].values():
        wanted.extend(extra)
    names = {normalized(re.match(r"[A-Za-z0-9_.-]+", item).group()) for item in wanted}
    assert names <= pinned, f"Not pinned: {sorted(names - pinned)}"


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
    build_script = _BUILD_SCRIPT_PATH.read_text(encoding="utf-8")
    checksum_stage = build_script[
        build_script.index('Write-Host "[6/6]') : build_script.index("$FileInfo = ")
    ]
    sums_script = "\n".join(
        [
            'Set-StrictMode -Version Latest',
            '$ErrorActionPreference = "Stop"',
            f"$PythonExe = '{sys.executable}'",
            f"$ExePath = '{tmp_path / 'dist' / 'InstagramUnsave.exe'}'",
            f"$SumsPath = '{tmp_path / 'dist' / 'SHA256SUMS.txt'}'",
            checksum_stage,
        ]
    )

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    fake_exe = dist_dir / "InstagramUnsave.exe"
    payload = b"MZ-dummy-instagram-unsave-release-binary"
    fake_exe.write_bytes(payload)
    expected_hash = hashlib.sha256(payload).hexdigest().lower()

    script_file = tmp_path / "gen_sums.ps1"
    script_file.write_text(sums_script, encoding="utf-8")

    env = os.environ.copy()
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

    # Tamper with the expected hash argument: the check must fail under PYTHONOPTIMIZE=2 too
    tampered_script = sums_script.replace("$SumsPath $Hash", "$SumsPath '0000'")
    assert tampered_script != sums_script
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
    scripts.append(("build_release.ps1", _BUILD_SCRIPT_PATH))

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
