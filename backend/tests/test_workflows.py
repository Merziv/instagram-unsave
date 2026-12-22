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
    assert "actions/checkout@v7" in text
    assert "actions/setup-python@v7" in text
    assert 'python-version: "3.14"' in text
    assert "actions/setup-node@v7" in text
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
        assert any(s.get("uses") == "actions/checkout@v7" for s in steps)
        py_step = next(s for s in steps if s.get("uses") == "actions/setup-python@v7")
        assert str(py_step["with"]["python-version"]) == "3.14"

        node_step = next(s for s in steps if s.get("uses") == "actions/setup-node@v7")
        assert str(node_step["with"]["node-version"]) == "24"
        assert node_step["with"]["cache"] == "npm"
        assert node_step["with"]["cache-dependency-path"] == "frontend/package-lock.json"

        run_blob = "\n".join(str(s.get("run", "")) for s in steps)
        assert "pytest -v" in run_blob
        assert "npm --prefix frontend test" in run_blob
        assert "npm --prefix frontend run build" in run_blob


def test_release_workflow_runs_for_master_only_and_one_at_a_time() -> None:
    text, doc = _load_workflow(_RELEASE_WORKFLOW_PATH)

    assert "windows-latest" in text
    assert "actions/checkout@v7" in text
    assert "actions/setup-python@v7" in text
    assert 'python-version: "3.14"' in text
    assert "actions/setup-node@v7" in text
    assert 'node-version: "24"' in text
    assert "frontend/package-lock.json" in text
    assert "python -m pip install --upgrade pip" in text
    assert 'pip install -e ".[dev,build]"' in text
    assert "npm --prefix frontend ci" in text

    if doc is not None:
        triggers = _get_triggers(doc)
        assert set(triggers) == {"push", "workflow_dispatch"}
        assert triggers["push"] == {"branches": ["master"]}

        assert doc["permissions"] == {"contents": "write"}
        # A run stopped between two uploads would leave a release without its files.
        assert doc["concurrency"]["cancel-in-progress"] is False

        assert doc["jobs"]["build-and-release"]["runs-on"] == "windows-latest"


def test_release_workflow_builds_before_it_publishes() -> None:
    _, doc = _load_workflow(_RELEASE_WORKFLOW_PATH)
    if doc is None:
        pytest.skip("PyYAML is required to inspect workflow steps.")
    steps = doc["jobs"]["build-and-release"]["steps"]

    idx_install, install_step = _find_step(
        steps, lambda s: 'pip install -e ".[dev,build]"' in str(s.get("run", ""))
    )
    # build_release.ps1 takes its tools from .venv
    assert "python -m venv .venv" in install_step["run"]

    idx_build, _ = _find_step(
        steps, lambda s: str(s.get("run", "")).startswith(".\\scripts\\build_release.ps1")
    )
    idx_release, release_step = _find_step(
        steps, lambda s: "gh release create" in str(s.get("run", ""))
    )
    assert idx_install < idx_build < idx_release

    # The job holds a token that can write to the repository: only GitHub's own actions may run.
    for step in steps:
        assert str(step.get("uses", "actions/")).startswith("actions/"), step["uses"]

    assert release_step["env"]["GH_TOKEN"] == "${{ github.token }}"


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


_FAKE_GH = """
import os, sys
args = " ".join(sys.argv[1:])
with open(os.environ["FAKE_GH_LOG"], "a", encoding="utf-8") as log:
    log.write(args + "\\n")
if args.startswith(os.environ["FAKE_GH_FAILS"]):
    sys.exit(1)
if "/commits/master" in args:
    print(os.environ["FAKE_GH_TIP"])
if args.startswith("release list"):
    print(os.environ["FAKE_GH_RELEASES"])
"""
_SHA = "a" * 40
_TAG = f"v{APP_VERSION}"
_FILES = "dist/InstagramUnsave.exe dist/SHA256SUMS.txt"
_CREATE = f"release create {_TAG} {_FILES} --title {_TAG} --target {_SHA} --generate-notes"
_UPLOAD = f"release upload {_TAG} {_FILES} --clobber"
_MOVE_TAG = f"api -X PATCH repos/o/r/git/refs/tags/{_TAG} -f sha={_SHA} -F force=true --silent"


@pytest.mark.skipif(
    sys.platform != "win32" or yaml is None or _find_powershell_executable() is None,
    reason="PowerShell runtime execution test requires Windows + PyYAML + PowerShell",
)
@pytest.mark.parametrize(
    ("releases", "tip", "fails", "expected_ok", "expected_writes"),
    [
        pytest.param("", _SHA, "nothing", True, [_CREATE], id="first-release"),
        pytest.param("v0.0.1", _SHA, "nothing", True, [_CREATE], id="new-version"),
        pytest.param(f"v9.9.9\n{_TAG}", _SHA, "nothing", True, [_UPLOAD, _MOVE_TAG], id="same-version"),
        pytest.param(_TAG, "b" * 40, "nothing", True, [], id="old-run-started-again"),
        pytest.param(_TAG, _SHA, "api repos", False, [], id="tip-unknown"),
        pytest.param(_TAG, _SHA, "release list", False, [], id="releases-unknown"),
        pytest.param(_TAG, _SHA, "release upload", False, [_UPLOAD], id="upload-fails"),
        pytest.param(_TAG, _SHA, "api -X", False, [_UPLOAD, _MOVE_TAG], id="tag-move-fails"),
        pytest.param("", _SHA, "release create", False, [_CREATE], id="create-fails"),
    ],
)
def test_publish_step_creates_or_replaces_the_release_of_this_version(
    tmp_path: Path,
    releases: str,
    tip: str,
    fails: str,
    expected_ok: bool,
    expected_writes: list[str],
) -> None:
    _, doc = _load_workflow(_RELEASE_WORKFLOW_PATH)
    assert doc is not None
    _, step = _find_step(
        doc["jobs"]["build-and-release"]["steps"],
        lambda s: "gh release create" in str(s.get("run", "")),
    )
    script_file = tmp_path / "publish.ps1"
    script_file.write_text(str(step["run"]), encoding="utf-8")
    (tmp_path / "gh.py").write_text(_FAKE_GH, encoding="utf-8")
    (tmp_path / "gh.cmd").write_text(f'@"{sys.executable}" "%~dp0gh.py" %*\n', encoding="utf-8")
    log = tmp_path / "gh.log"

    path = os.pathsep.join([str(tmp_path), str(Path(sys.executable).parent), os.environ["PATH"]])
    env = {
        **os.environ,
        "PATH": path,
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_SHA": _SHA,
        "FAKE_GH_LOG": str(log),
        "FAKE_GH_TIP": tip,
        "FAKE_GH_RELEASES": releases,
        "FAKE_GH_FAILS": fails,
    }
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

    output = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert (result.returncode == 0) is expected_ok, output
    calls = log.read_text(encoding="utf-8").splitlines()
    reads = ("api repos/o/r/commits/master", "release list")
    assert [call for call in calls if not call.startswith(reads)] == expected_writes, output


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
