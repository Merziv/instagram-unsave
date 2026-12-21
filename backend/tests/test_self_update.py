"""Tests for rollback-safe Windows atomic self-updater and /api/update/* endpoints."""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app.instagram_client import FeedPage, ProfileInfo
from backend.app.main import create_app
from backend.app.models import (
    FirefoxProfileInfo,
    SafetyPresetName,
    SessionCookies,
    UpdateCheckResult,
    UpdateStatus,
)
from backend.app.rate_limiter import RateGovernor, SafetyConfig
from backend.app.runtime_paths import get_current_executable_path
from backend.app.self_update import (
    build_windows_swap_script,
    stage_windows_self_update,
)
from backend.app.updater import GitHubReleaseUpdater, UpdateError
from backend.app.version import CHECKSUM_ASSET_NAME, RELEASE_ASSET_NAME


def _zero_delay_governor(_preset: SafetyPresetName) -> RateGovernor:
    async def _noop_sleep(_seconds: float) -> None:
        return None

    cfg = SafetyConfig(
        read_delay_range=(0.0, 0.0),
        write_delay_range=(0.0, 0.0),
        pages_per_cooldown=10_000,
        page_cooldown_range=(0.0, 0.0),
        writes_per_cooldown=10_000,
        write_cooldown_range=(0.0, 0.0),
        max_requests_per_hour=100_000,
        max_writes_per_hour=100_000,
        max_429_read_retries=0,
        backoff_base_seconds=0.0,
    )
    return RateGovernor(cfg, sleep_fn=_noop_sleep)


class _BlockingClient:
    def __init__(self, gate: threading.Event) -> None:
        self._gate = gate

    async def verify_session(self) -> tuple[str, str]:
        return ("99", "logged_user")

    async def get_profile(self, username: str) -> ProfileInfo:
        while not self._gate.is_set():
            await asyncio.sleep(0.01)
        return ProfileInfo(
            user_id="555",
            username=username,
            is_private=False,
            followed_by_viewer=True,
        )

    async def fetch_posts_page(
        self, user_id: str, max_id: str | None = None, count: int = 33
    ) -> FeedPage:
        return FeedPage(items=[], next_max_id=None, more_available=False)

    async def fetch_reels_page(
        self, user_id: str, max_id: str | None = None, page_size: int = 12
    ) -> FeedPage:
        return FeedPage(items=[], next_max_id=None, more_available=False)

    async def unsave_media(self, media_pk: str) -> None:
        return None

    async def aclose(self) -> None:
        return None


def _fake_session(profile: str | None, container: str | None) -> SessionCookies:
    return SessionCookies(
        cookies={"sessionid": "SECRET_SESSION", "ds_user_id": "99", "csrftoken": "SECRET_CSRF"},
        profile_name=profile or "default-release",
        container=container,
    )


class _StubUpdater:
    def __init__(
        self,
        check_result: UpdateCheckResult,
        *,
        download_payload: bytes = b"MZ-v2-verified",
        download_error: Exception | None = None,
    ) -> None:
        self.check_result = check_result
        self.download_payload = download_payload
        self.download_error = download_error
        self.check_calls = 0
        self.download_calls: list[tuple[UpdateCheckResult, Path]] = []

    async def check_for_update(self) -> UpdateCheckResult:
        self.check_calls += 1
        return self.check_result

    async def download_and_verify_update(
        self, check: UpdateCheckResult, dest_dir: Path
    ) -> Path:
        self.download_calls.append((check, dest_dir))
        if self.download_error is not None:
            raise self.download_error
        dest_dir.mkdir(parents=True, exist_ok=True)
        target = dest_dir / (check.asset_name or RELEASE_ASSET_NAME)
        target.write_bytes(self.download_payload)
        return target


# ---------------------------------------------------------------------------
# 1. PowerShell atomic swap & rollback integration tests (real PowerShell)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell self-updater test")
def test_swap_script_atomically_replaces_exe_after_pid_exits(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    staging_dir = tmp_path / "updates" / "0.2.0"
    updates_dir = tmp_path / "updates"
    app_dir.mkdir(parents=True)
    staging_dir.mkdir(parents=True)

    current_exe = app_dir / "old.exe"
    staged_exe = staging_dir / "new.exe"
    current_exe.write_bytes(b"v1")
    staged_exe.write_bytes(b"v2")

    # Spawn a short-lived Python child holding a read handle on current_exe until it exits,
    # verifying both PID waiting and atomic swap once the process terminates.
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time; f = open(sys.argv[1], 'rb'); time.sleep(0.8); f.close()",
            str(current_exe),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    captured_cmds: list[list[str]] = []
    script_path = stage_windows_self_update(
        current_exe=current_exe,
        staged_exe=staged_exe,
        updates_dir=updates_dir,
        current_pid=child.pid,
        relaunch=False,
        spawn_fn=captured_cmds.append,
    )

    assert script_path == updates_dir / "apply_update.ps1"
    assert script_path.exists()
    assert script_path.read_bytes().startswith(codecs.BOM_UTF8)
    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    assert cmd[:6] == [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
    ]
    assert cmd[6:] == ["-File", str(script_path)]

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    finally:
        child.wait(timeout=10)

    assert proc.returncode == 0, f"Swap script failed: stdout={proc.stdout!r}, stderr={proc.stderr!r}"
    assert child.poll() == 0
    assert current_exe.exists()
    assert current_exe.read_bytes() == b"v2"
    assert not Path(f"{current_exe}.bak").exists()
    assert not staged_exe.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell self-updater test")
def test_swap_script_rolls_back_bak_if_staged_file_missing(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    updates_dir = tmp_path / "updates"
    app_dir.mkdir(parents=True)

    current_exe = app_dir / "old.exe"
    missing_staged_exe = updates_dir / "0.2.0" / "missing_new.exe"
    current_exe.write_bytes(b"v1")

    # Spawn and wait for a tiny process so we have a guaranteed non-running PID.
    dead_child = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    dead_child.wait(timeout=10)

    captured_cmds: list[list[str]] = []
    stage_windows_self_update(
        current_exe=current_exe,
        staged_exe=missing_staged_exe,
        updates_dir=updates_dir,
        current_pid=dead_child.pid,
        relaunch=False,
        spawn_fn=captured_cmds.append,
    )

    proc = subprocess.run(captured_cmds[0], capture_output=True, text=True, timeout=30)

    assert proc.returncode != 0
    assert current_exe.exists(), "Original executable was lost instead of rolled back from .bak!"
    assert current_exe.read_bytes() == b"v1"
    assert not Path(f"{current_exe}.bak").exists()
    log_file = updates_dir / "apply_update.log"
    assert log_file.is_file()
    log_text = log_file.read_text(encoding="utf-8")
    assert "Failed to install staged executable" in log_text
    assert "Rolled back previous executable from backup." in log_text


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell self-updater test")
def test_swap_script_handles_quotes_brackets_spaces_and_polish_unicode_paths(
    tmp_path: Path,
) -> None:
    # Includes ASCII apostrophe ('), Unicode right single quotation mark (\u2019),
    # brackets, spaces, and Polish diacritics — all single-quote delimiters in PowerShell 5.1.
    tricky_dir = tmp_path / "O'Brien\u2019s [v1] Łódź"
    staged_dir = tmp_path / "użytkownik\u2019s [update]"
    updates_dir = tmp_path / "skrypt's\u2019 [dir]"
    tricky_dir.mkdir(parents=True)
    staged_dir.mkdir(parents=True)

    current_exe = tricky_dir / "InstagramUnsave.exe"
    staged_exe = staged_dir / "InstagramUnsave.exe"
    current_exe.write_bytes(b"v1-old")
    staged_exe.write_bytes(b"v2-unicode-ok")

    dead_child = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    dead_child.wait(timeout=10)

    captured_cmds: list[list[str]] = []
    stage_windows_self_update(
        current_exe=current_exe,
        staged_exe=staged_exe,
        updates_dir=updates_dir,
        current_pid=dead_child.pid,
        relaunch=False,
        spawn_fn=captured_cmds.append,
    )

    proc = subprocess.run(captured_cmds[0], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"Unicode/special path swap failed: {proc.stderr!r}"
    assert current_exe.read_bytes() == b"v2-unicode-ok"
    assert not Path(f"{current_exe}.bak").exists()


def test_build_windows_swap_script_quoting_relaunch_and_validation(tmp_path: Path) -> None:
    # Verify all 5 PowerShell 5.1 single-quote characters are doubled.
    current = tmp_path / "a'b\u2018c\u2019d\u201ae\u201bf" / "InstagramUnsave.exe"
    staged = tmp_path / "updates" / "InstagramUnsave.exe"

    with_relaunch = build_windows_swap_script(current, staged, current_pid=1234, relaunch=True)
    assert "a''b\u2018\u2018c\u2019\u2019d\u201a\u201ae\u201b\u201bf" in with_relaunch
    assert "Start-Process -FilePath $CurrentExe" in with_relaunch
    assert "$TargetPids = @(1234)" in with_relaunch
    assert "Get-Process -Id $_ -ErrorAction SilentlyContinue" in with_relaunch
    assert "-LiteralPath" in with_relaunch

    # Verify PyInstaller --onefile environment reset appears right before relaunch
    relaunch_idx = with_relaunch.index("Start-Process -FilePath $CurrentExe")
    for var_name in (
        "_PYI_APPLICATION_HOME_DIR",
        "_PYI_ARCHIVE_FILE",
        "_PYI_PARENT_PROCESS_LEVEL",
        "_PYI_SPLASH_IPC",
        "_MEIPASS2",
    ):
        clear_stmt = f"Remove-Item Env:{var_name} -ErrorAction SilentlyContinue"
        assert clear_stmt in with_relaunch
        assert with_relaunch.index(clear_stmt) < relaunch_idx
    reset_stmt = "$env:PYINSTALLER_RESET_ENVIRONMENT = '1'"
    assert reset_stmt in with_relaunch
    assert with_relaunch.index(reset_stmt) < relaunch_idx

    # Verify retry loops exist for staged exe move (5x) and backup removal (10x)
    assert "for ($Attempt = 1; $Attempt -le 5; $Attempt++)" in with_relaunch
    assert "for ($CleanupAttempt = 1; $CleanupAttempt -le 10; $CleanupAttempt++)" in with_relaunch

    with_extra_pids = build_windows_swap_script(
        current, staged, current_pid=1234, extra_wait_pids=[5678, 1234], relaunch=False
    )
    assert "$TargetPids = @(1234, 5678)" in with_extra_pids

    with pytest.raises(ValueError):
        build_windows_swap_script(current, staged, current_pid=1234, extra_wait_pids=[0])

    without_relaunch = build_windows_swap_script(current, staged, current_pid=1234, relaunch=False)
    assert "Start-Process" not in without_relaunch

    with pytest.raises(ValueError):
        build_windows_swap_script(current, staged, current_pid=0)
    with pytest.raises(ValueError):
        build_windows_swap_script(current, staged, current_pid=-5)
    with pytest.raises(ValueError):
        build_windows_swap_script(current, staged, current_pid=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        build_windows_swap_script(Path("C:/bad\npath/app.exe"), staged, current_pid=1234)


def test_stage_windows_self_update_default_popen_detached_flags_and_sanitized_env(
    monkeypatch, tmp_path: Path
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_popen(cmd: list[str], **kwargs: Any) -> object:
        calls.append((cmd, kwargs))
        return object()

    pyi_vars = {
        "_PYI_APPLICATION_HOME_DIR": "C:\\Temp\\_MEI12345",
        "_PYI_ARCHIVE_FILE": "C:\\Apps\\InstagramUnsave.exe",
        "_PYI_PARENT_PROCESS_LEVEL": "1",
        "_PYI_SPLASH_IPC": "9999",
        "_MEIPASS2": "C:\\Temp\\_MEI12345",
    }
    for key, val in pyi_vars.items():
        monkeypatch.setenv(key, val)
    monkeypatch.setenv("IG_UNSAVE_KEEP_ME", "preserved")
    monkeypatch.delenv("PYINSTALLER_RESET_ENVIRONMENT", raising=False)
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)

    updates_dir = tmp_path / "updates"
    script_path = stage_windows_self_update(
        current_exe=tmp_path / "InstagramUnsave.exe",
        staged_exe=updates_dir / "0.2.0" / "InstagramUnsave.exe",
        updates_dir=updates_dir,
        current_pid=4321,
        relaunch=True,
    )

    assert script_path == updates_dir / "apply_update.ps1"
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd == [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
        "-File",
        str(script_path),
    ]
    assert kwargs["close_fds"] is True
    assert "env" in kwargs and isinstance(kwargs["env"], dict)
    passed_env_upper = {k.upper(): v for k, v in kwargs["env"].items()}
    for key in pyi_vars:
        assert key.upper() not in passed_env_upper
    assert passed_env_upper["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert passed_env_upper["IG_UNSAVE_KEEP_ME"] == "preserved"
    if sys.platform == "win32":
        expected_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        assert kwargs["creationflags"] == expected_flags
    else:
        assert kwargs["start_new_session"] is True


# ---------------------------------------------------------------------------
# 2. REST API endpoint tests: GET /api/update/check & POST /api/update/apply
# ---------------------------------------------------------------------------


def test_apply_update_endpoint_refuses_in_dev_mode_and_blocks_during_active_scan(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    release_url = "https://github.com/Merziv/instagram-unsave/releases/tag/v0.2.0"
    exe_url = (
        f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{RELEASE_ASSET_NAME}"
    )
    sums_url = (
        f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{CHECKSUM_ASSET_NAME}"
    )

    # --- Case 1: Non-frozen dev mode -> manual_required, NEVER touches python.exe or stager ---
    dev_check = UpdateCheckResult(
        status=UpdateStatus.UPDATE_AVAILABLE,
        current_version="0.1.0",
        latest_version="0.2.0",
        release_url=release_url,
        release_notes="New release",
        asset_name=RELEASE_ASSET_NAME,
        asset_size=1234,
        download_url=exe_url,
        checksum_url=sums_url,
        # Even if an updater claimed can_self_update=True, dev mode current_exe is None!
        can_self_update=True,
    )
    dev_updater = _StubUpdater(dev_check)
    dev_stager_calls: list[tuple[Path, Path, Path]] = []
    dev_shutdowns: list[bool] = []

    dev_app = create_app(
        db_path=tmp_path / "dev.db",
        profile_lister=lambda: [],
        cookie_extractor=_fake_session,
        client_factory=lambda _s: _BlockingClient(threading.Event()),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
        shutdown_callback=lambda: dev_shutdowns.append(True),
        updater_service=dev_updater,
        update_stager=lambda cur, stg, udir: dev_stager_calls.append((cur, stg, udir)) or udir / "apply_update.ps1",
        updates_dir=tmp_path / "dev_updates",
    )

    with TestClient(dev_app) as client:
        # GET /api/update/check is read-only and returns UpdateCheckResult payload
        check_resp = client.get("/api/update/check")
        assert check_resp.status_code == 200
        assert check_resp.json()["status"] == "update_available"
        assert check_resp.json()["latest_version"] == "0.2.0"
        assert dev_updater.download_calls == []
        assert dev_stager_calls == []

        # POST /api/update/apply in dev mode returns manual_required
        apply_resp = client.post("/api/update/apply")
        assert apply_resp.status_code == 200
        body = apply_resp.json()
        assert body["status"] == "manual_required"
        assert body["target_version"] == "0.2.0"
        assert body["release_url"] == release_url
        assert "przenośnej" in body["message"]
        assert dev_updater.download_calls == []
        assert dev_stager_calls == []
        assert dev_shutdowns == []
        assert "SECRET_SESSION" not in apply_resp.text

    # --- Case 2: Frozen + active scan -> 409; Frozen + idle -> download + stage + shutdown ---
    gate = threading.Event()
    fake_exe = tmp_path / "portable" / RELEASE_ASSET_NAME
    fake_exe.parent.mkdir(parents=True)
    fake_exe.write_bytes(b"MZ-v1-old")
    updates_dir = tmp_path / "frozen_updates"

    v2_bytes = b"MZ-v2-verified-binary"
    v2_sha = hashlib.sha256(v2_bytes).hexdigest()
    sums_text = f"{v2_sha}  {RELEASE_ASSET_NAME}\n"

    def _github_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/releases/latest"):
            return httpx.Response(
                200,
                json={
                    "tag_name": "v0.2.0",
                    "draft": False,
                    "prerelease": False,
                    "html_url": release_url,
                    "body": "Fixes",
                    "assets": [
                        {
                            "name": RELEASE_ASSET_NAME,
                            "size": len(v2_bytes),
                            "browser_download_url": exe_url,
                        },
                        {
                            "name": CHECKSUM_ASSET_NAME,
                            "size": len(sums_text),
                            "browser_download_url": sums_url,
                        },
                    ],
                },
            )
        if url == sums_url:
            return httpx.Response(200, text=sums_text)
        if url == exe_url:
            return httpx.Response(200, content=v2_bytes)
        raise AssertionError(f"Unexpected HTTP call: {url}")

    real_updater = GitHubReleaseUpdater(
        current_version="0.1.0",
        can_self_update=True,
        http_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(_github_handler)
        ),
    )
    stager_calls: list[tuple[Path, Path, Path]] = []
    shutdowns: list[bool] = []

    def _record_stager(cur: Path, stg: Path, udir: Path) -> Path:
        stager_calls.append((cur, stg, udir))
        return udir / "apply_update.ps1"

    frozen_app = create_app(
        db_path=tmp_path / "frozen.db",
        profile_lister=lambda: [
            FirefoxProfileInfo(name="default-release", path="/p", is_default=True, containers=[])
        ],
        cookie_extractor=_fake_session,
        client_factory=lambda _s: _BlockingClient(gate),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
        shutdown_callback=lambda: shutdowns.append(True),
        updater_service=real_updater,
        update_stager=_record_stager,
        current_exe_provider=lambda: fake_exe,
        updates_dir=updates_dir,
    )

    with TestClient(frozen_app) as client:
        # Start an active scan
        run_resp = client.post("/api/runs", json={"target_username": "creator"})
        assert run_resp.status_code == 201
        run_id = run_resp.json()["run_id"]

        # Apply must fail with 409 Conflict while scan is active
        conflict_resp = client.post("/api/update/apply")
        assert conflict_resp.status_code == 409
        assert conflict_resp.json()["detail"] == (
            "Zatrzymaj aktywne skanowanie przed instalacją aktualizacji."
        )
        assert stager_calls == []
        assert shutdowns == []

        # Stop active scan cleanly
        assert client.post(f"/api/runs/{run_id}/stop").status_code == 200
        gate.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and frozen_app.state.service.has_active_run():
            time.sleep(0.01)
        assert frozen_app.state.service.has_active_run() is False

        # Now apply succeeds: downloads verified exe, stages update, triggers shutdown
        ok_resp = client.post("/api/update/apply")
        assert ok_resp.status_code == 200
        ok_body = ok_resp.json()
        assert ok_body == {
            "status": "updating",
            "target_version": "0.2.0",
            "message": "Pobrano i zweryfikowano wersję v0.2.0. Aplikacja uruchomi się ponownie...",
            "release_url": release_url,
        }
        assert len(stager_calls) == 1
        called_cur, called_staged, called_udir = stager_calls[0]
        assert called_cur == fake_exe
        assert called_staged == updates_dir / "0.2.0" / RELEASE_ASSET_NAME
        assert called_staged.read_bytes() == v2_bytes
        assert called_udir == updates_dir
        assert shutdowns == [True]
        assert frozen_app.state.update_staged is True

        # Subsequent /api/update/apply calls must return 409 once update is staged
        second_resp = client.post("/api/update/apply")
        assert second_resp.status_code == 409
        assert len(stager_calls) == 1
        assert len(shutdowns) == 1


def test_apply_update_endpoint_handles_errors_up_to_date_and_python_exe_guard(
    monkeypatch, tmp_path: Path
) -> None:
    fake_exe = tmp_path / RELEASE_ASSET_NAME
    fake_exe.write_bytes(b"MZ")

    # 1. Default wiring on create_app
    default_app = create_app(
        db_path=tmp_path / "default.db",
        frontend_dist_dir=tmp_path / "no_dist",
    )
    assert isinstance(default_app.state.updater_service, GitHubReleaseUpdater)
    assert default_app.state.update_stager is stage_windows_self_update
    assert default_app.state.current_exe_provider is get_current_executable_path

    # 2. Check ERROR -> 502
    err_updater = _StubUpdater(
        UpdateCheckResult(
            status=UpdateStatus.ERROR,
            current_version="0.1.0",
            error="GitHub offline",
        )
    )
    err_app = create_app(
        db_path=tmp_path / "err.db",
        frontend_dist_dir=tmp_path / "no_dist",
        updater_service=err_updater,
        current_exe_provider=lambda: fake_exe,
        updates_dir=tmp_path / "u1",
    )
    with TestClient(err_app) as client:
        resp = client.post("/api/update/apply")
        assert resp.status_code == 502
        assert resp.json()["detail"] == "GitHub offline"

    # 3. UP_TO_DATE -> 400
    uptodate_updater = _StubUpdater(
        UpdateCheckResult(
            status=UpdateStatus.UP_TO_DATE,
            current_version="0.1.0",
            latest_version="0.1.0",
        )
    )
    uptodate_app = create_app(
        db_path=tmp_path / "uptodate.db",
        frontend_dist_dir=tmp_path / "no_dist",
        updater_service=uptodate_updater,
        current_exe_provider=lambda: fake_exe,
        updates_dir=tmp_path / "u2",
    )
    with TestClient(uptodate_app) as client:
        resp = client.post("/api/update/apply")
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Aplikacja jest już aktualna."

    # 4. UpdateError during download/verification -> 502, stager & shutdown NOT called
    bad_dl_stager: list[Any] = []
    bad_dl_shutdown: list[bool] = []
    bad_dl_updater = _StubUpdater(
        UpdateCheckResult(
            status=UpdateStatus.UPDATE_AVAILABLE,
            current_version="0.1.0",
            latest_version="0.2.0",
            release_url="https://github.com/Merziv/instagram-unsave/releases/tag/v0.2.0",
            can_self_update=True,
        ),
        download_error=UpdateError("Niezgodność sumy kontrolnej SHA-256"),
    )
    bad_dl_app = create_app(
        db_path=tmp_path / "baddl.db",
        frontend_dist_dir=tmp_path / "no_dist",
        shutdown_callback=lambda: bad_dl_shutdown.append(True),
        updater_service=bad_dl_updater,
        update_stager=lambda *args: bad_dl_stager.append(args) or tmp_path / "x.ps1",
        current_exe_provider=lambda: fake_exe,
        updates_dir=tmp_path / "u3",
    )
    with TestClient(bad_dl_app) as client:
        resp = client.post("/api/update/apply")
        assert resp.status_code == 502
        assert "SHA-256" in resp.json()["detail"]
        assert bad_dl_stager == []
        assert bad_dl_shutdown == []

    # 5. Defense-in-depth: even if current_exe_provider somehow points to python.exe, refuse!
    py_stager: list[Any] = []
    py_shutdown: list[bool] = []
    py_updater = _StubUpdater(
        UpdateCheckResult(
            status=UpdateStatus.UPDATE_AVAILABLE,
            current_version="0.1.0",
            latest_version="0.2.0",
            release_url="https://github.com/Merziv/instagram-unsave/releases/tag/v0.2.0",
            can_self_update=True,
        )
    )
    py_app = create_app(
        db_path=tmp_path / "pyguard.db",
        frontend_dist_dir=tmp_path / "no_dist",
        shutdown_callback=lambda: py_shutdown.append(True),
        updater_service=py_updater,
        update_stager=lambda *args: py_stager.append(args) or tmp_path / "x.ps1",
        current_exe_provider=lambda: Path(sys.executable),
        updates_dir=tmp_path / "u4",
    )
    with TestClient(py_app) as client:
        resp = client.post("/api/update/apply")
        assert resp.status_code == 200
        assert resp.json()["status"] == "manual_required"
        assert py_updater.download_calls == []
        assert py_stager == []
        assert py_shutdown == []

    # 6. can_self_update=False (e.g. missing SHA256SUMS.txt) even when frozen -> manual_required
    no_checksum_stager: list[Any] = []
    no_checksum_shutdown: list[bool] = []
    no_checksum_updater = _StubUpdater(
        UpdateCheckResult(
            status=UpdateStatus.UPDATE_AVAILABLE,
            current_version="0.1.0",
            latest_version="0.2.0",
            release_url="https://github.com/Merziv/instagram-unsave/releases/tag/v0.2.0",
            can_self_update=False,
        )
    )
    no_checksum_app = create_app(
        db_path=tmp_path / "nochecksum.db",
        frontend_dist_dir=tmp_path / "no_dist",
        shutdown_callback=lambda: no_checksum_shutdown.append(True),
        updater_service=no_checksum_updater,
        update_stager=lambda *args: no_checksum_stager.append(args) or tmp_path / "x.ps1",
        current_exe_provider=lambda: fake_exe,
        updates_dir=tmp_path / "u5",
    )
    with TestClient(no_checksum_app) as client:
        resp = client.post("/api/update/apply")
        assert resp.status_code == 200
        assert resp.json()["status"] == "manual_required"
        assert no_checksum_updater.download_calls == []
        assert no_checksum_stager == []
        assert no_checksum_shutdown == []

    # 7. Stager OSError -> 500 and shutdown_callback is NOT invoked
    fail_stage_shutdown: list[bool] = []
    fail_stage_updater = _StubUpdater(
        UpdateCheckResult(
            status=UpdateStatus.UPDATE_AVAILABLE,
            current_version="0.1.0",
            latest_version="0.2.0",
            release_url="https://github.com/Merziv/instagram-unsave/releases/tag/v0.2.0",
            can_self_update=True,
        )
    )

    def _boom_stager(_cur: Path, _stg: Path, _udir: Path) -> Path:
        raise OSError("powershell unavailable")

    fail_stage_app = create_app(
        db_path=tmp_path / "failstage.db",
        frontend_dist_dir=tmp_path / "no_dist",
        shutdown_callback=lambda: fail_stage_shutdown.append(True),
        updater_service=fail_stage_updater,
        update_stager=_boom_stager,
        current_exe_provider=lambda: fake_exe,
        updates_dir=tmp_path / "u6",
    )
    with TestClient(fail_stage_app) as client:
        resp = client.post("/api/update/apply")
        assert resp.status_code == 500
        assert "powershell unavailable" in resp.json()["detail"]
        assert fail_stage_shutdown == []
        assert fail_stage_app.state.update_staged is False

    # 8. Omitting updates_dir falls back to runtime_paths.get_updates_dir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    fallback_stager_calls: list[tuple[Path, Path, Path]] = []
    fallback_updater = _StubUpdater(
        UpdateCheckResult(
            status=UpdateStatus.UPDATE_AVAILABLE,
            current_version="0.1.0",
            latest_version="0.2.0",
            release_url="https://github.com/Merziv/instagram-unsave/releases/tag/v0.2.0",
            can_self_update=True,
        )
    )
    fallback_app = create_app(
        db_path=tmp_path / "fallback.db",
        frontend_dist_dir=tmp_path / "no_dist",
        updater_service=fallback_updater,
        update_stager=lambda cur, stg, udir: fallback_stager_calls.append((cur, stg, udir))
        or udir / "apply_update.ps1",
        current_exe_provider=lambda: fake_exe,
    )
    with TestClient(fallback_app) as client:
        resp = client.post("/api/update/apply")
        assert resp.status_code == 200
        assert resp.json()["status"] == "updating"
        expected_updates_dir = tmp_path / "LocalAppData" / "InstagramUnsave" / "updates"
        assert fallback_stager_calls == [
            (fake_exe, expected_updates_dir / "0.2.0" / RELEASE_ASSET_NAME, expected_updates_dir)
        ]
