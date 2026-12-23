from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import threading
import time
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend.app.version import APP_VERSION


class _FakeBrowserProcess:
    def __init__(self, *, exit_immediately: bool = False, exit_code: int = 0) -> None:
        self._lock = threading.Lock()
        self._returncode: int | None = exit_code if exit_immediately else None
        self.terminated = False
        self.killed = False
        self.terminated_event = threading.Event()
        self.exited_event = threading.Event()
        if exit_immediately:
            self.exited_event.set()

    def poll(self) -> int | None:
        with self._lock:
            return self._returncode

    def close(self, code: int = 0) -> None:
        with self._lock:
            if self._returncode is None:
                self._returncode = code
        self.exited_event.set()

    def terminate(self) -> None:
        with self._lock:
            self.terminated = True
            if self._returncode is None:
                self._returncode = 0
        self.terminated_event.set()
        self.exited_event.set()

    def wait(self, timeout: float | None = None) -> int:
        if not self.exited_event.wait(timeout=timeout):
            raise TimeoutError("Fake browser process did not exit in time")
        with self._lock:
            return 0 if self._returncode is None else self._returncode

    def kill(self) -> None:
        with self._lock:
            self.killed = True
            self._returncode = -9
        self.exited_event.set()


def _extract_flag_value(cmd: list[str], prefix: str) -> str:
    for arg in cmd:
        if arg.startswith(prefix):
            return arg[len(prefix) :]
    raise AssertionError(f"Expected flag {prefix!r} in command {cmd!r}")


def _assert_server_unreachable(base_url: str) -> None:
    with httpx.Client(timeout=0.5, trust_env=False) as client:
        with pytest.raises(httpx.HTTPError):
            client.get(f"{base_url}/api/app/info")


def _make_fake_frontend_dist(tmp_path: Path) -> Path:
    dist_dir = tmp_path / "frontend_dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    (dist_dir / "index.html").write_text(
        "<!doctype html><html><body><div id='root'></div></body></html>",
        encoding="utf-8",
    )
    return dist_dir


def test_smoke_check_boots_real_app_verifies_spa_and_api_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import desktop_launcher

    # The smoke check must use its own temporary database.
    unused_db = tmp_path / "should_not_be_used.db"
    monkeypatch.setenv("IG_UNSAVE_DB_PATH", str(unused_db))
    monkeypatch.setenv("IG_UNSAVE_FRONTEND_DIST", str(_make_fake_frontend_dist(tmp_path)))

    assert desktop_launcher.run_smoke_check() == 0
    assert desktop_launcher.main(["--smoke-check"]) == 0
    assert not unused_db.exists()


def test_smoke_check_returns_one_when_frontend_spa_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import desktop_launcher
    from backend.app import main as backend_main

    missing_dist = tmp_path / "missing_dist"
    monkeypatch.setattr(backend_main, "get_frontend_dist_dir", lambda: missing_dist)

    assert desktop_launcher.run_smoke_check() == 1


def test_app_mode_browser_close_shuts_down_server_and_cleans_temp_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import desktop_launcher

    monkeypatch.setenv("IG_UNSAVE_DB_PATH", str(tmp_path / "runs.db"))
    fake_browser = tmp_path / "msedge.exe"
    fake_browser.write_bytes(b"")

    spawned_cmds: list[list[str]] = []
    fallback_calls: list[str] = []
    fake_proc = _FakeBrowserProcess(exit_immediately=False)
    worker_errors: list[BaseException] = []
    profile_holder: list[Path] = []
    url_holder: list[str] = []

    def _spawner(cmd: list[str]) -> _FakeBrowserProcess:
        spawned_cmds.append(list(cmd))
        url = _extract_flag_value(cmd, "--app=")
        profile_dir = Path(_extract_flag_value(cmd, "--user-data-dir="))
        url_holder.append(url)
        profile_holder.append(profile_dir)
        spawned_at = time.monotonic()

        def _simulate_user_session() -> None:
            try:
                assert profile_dir.is_dir()
                with httpx.Client(timeout=2.0, trust_env=False) as client:
                    resp = client.get(f"{url}/api/app/info")
                    assert resp.status_code == 200
                    assert resp.json()["version"] == APP_VERSION
                # Stay open past early_exit_threshold_s so closing is treated as normal exit.
                remaining = 0.25 - (time.monotonic() - spawned_at)
                if remaining > 0:
                    time.sleep(remaining)
                fake_proc.close(0)
            except BaseException as exc:  # pragma: no cover - surfaced below
                worker_errors.append(exc)
                fake_proc.close(1)

        threading.Thread(target=_simulate_user_session, daemon=True).start()
        return fake_proc

    exit_code = desktop_launcher.launch_desktop_app(
        browser_finder=lambda: fake_browser,
        process_spawner=_spawner,
        fallback_opener=lambda url: fallback_calls.append(url),
        work_area_provider=lambda: (0, 0, 1920, 1040),
        early_exit_threshold_s=0.15,
        initial_heartbeat_timeout_s=5.0,
        heartbeat_stale_s=5.0,
        poll_interval_s=0.02,
    )

    assert worker_errors == []
    assert exit_code == 0
    assert fallback_calls == []
    assert len(spawned_cmds) == 1

    url = url_holder[0]
    profile_dir = profile_holder[0]
    assert spawned_cmds[0] == [
        str(fake_browser),
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-features=msEdgeSidebarV2",
        "--window-size=1400,920",
        "--window-position=260,60",
    ]
    assert not profile_dir.exists()
    _assert_server_unreachable(url)


def test_compute_centered_window_position_handles_offsets_small_screens_and_none() -> None:
    import desktop_launcher

    # Standard 1080p work area (excluding bottom taskbar)
    assert desktop_launcher.compute_centered_window_position(980, 680, (0, 0, 1920, 1040)) == (
        470,
        180,
    )
    # Taskbar on left/top shifts work-area origin
    assert desktop_launcher.compute_centered_window_position(980, 680, (60, 40, 1860, 1000)) == (
        500,
        200,
    )
    # On a screen smaller than the window it starts in the corner
    assert desktop_launcher.compute_centered_window_position(980, 680, (10, 20, 800, 600)) == (
        10,
        20,
    )
    assert desktop_launcher.compute_centered_window_position(980, 680, None) is None
    assert desktop_launcher.compute_centered_window_position(980, 680, (0, 0, 0, 1000)) is None


@pytest.mark.parametrize(
    ("work_area", "expected"),
    [
        (None, ["--window-size=1400,920"]),
        ((0, 0, 1600, 728), ["--window-size=1400,728", "--window-position=100,0"]),
        ((60, 0, 1100, 1000), ["--window-size=1100,920", "--window-position=60,40"]),
    ],
)
def test_window_fits_small_screens_and_an_unknown_screen(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    work_area: tuple[int, int, int, int] | None,
    expected: list[str],
) -> None:
    import desktop_launcher

    monkeypatch.setenv("IG_UNSAVE_DB_PATH", str(tmp_path / "runs.db"))
    fake_browser = tmp_path / "msedge.exe"
    fake_browser.write_bytes(b"")

    spawned_cmds: list[list[str]] = []
    fake_proc = _FakeBrowserProcess(exit_immediately=False)

    def _spawner(cmd: list[str]) -> _FakeBrowserProcess:
        spawned_cmds.append(list(cmd))

        def _close() -> None:
            time.sleep(0.2)
            fake_proc.close(0)

        threading.Thread(target=_close, daemon=True).start()
        return fake_proc

    exit_code = desktop_launcher.launch_desktop_app(
        browser_finder=lambda: fake_browser,
        process_spawner=_spawner,
        work_area_provider=lambda: work_area,
        early_exit_threshold_s=0.1,
        poll_interval_s=0.02,
    )

    assert exit_code == 0
    assert len(spawned_cmds) == 1
    assert [arg for arg in spawned_cmds[0] if arg.startswith("--window-")] == expected


def test_early_browser_exit_falls_back_to_heartbeat_watchdog_instead_of_killing_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import desktop_launcher

    monkeypatch.setenv("IG_UNSAVE_DB_PATH", str(tmp_path / "runs.db"))
    fake_browser = tmp_path / "msedge.exe"
    fake_browser.write_bytes(b"")

    fallback_calls: list[str] = []
    worker_errors: list[BaseException] = []
    heartbeats_sent: list[float] = []
    profile_holder: list[Path] = []
    url_holder: list[str] = []

    def _spawner(cmd: list[str]) -> _FakeBrowserProcess:
        url = _extract_flag_value(cmd, "--app=")
        profile_dir = Path(_extract_flag_value(cmd, "--user-data-dir="))
        url_holder.append(url)
        profile_holder.append(profile_dir)
        # Simulate Chromium delegating to an existing browser process and exiting immediately.
        proc = _FakeBrowserProcess(exit_immediately=True, exit_code=0)

        def _simulate_delegated_tab_heartbeats() -> None:
            try:
                # Wait briefly so launcher detects sub-threshold exit and enters watchdog mode.
                time.sleep(0.12)
                with httpx.Client(timeout=2.0, trust_env=False) as client:
                    info_resp = client.get(f"{url}/api/app/info")
                    assert info_resp.status_code == 200
                    assert info_resp.json()["version"] == APP_VERSION

                    # Keep server alive across multiple intervals exceeding heartbeat_stale_s.
                    for _ in range(4):
                        hb_resp = client.post(f"{url}/api/app/heartbeat")
                        assert hb_resp.status_code == 200
                        assert hb_resp.json() == {"ok": True}
                        heartbeats_sent.append(time.monotonic())
                        time.sleep(0.15)
                # Stop sending heartbeats -> watchdog must shut down server after heartbeat_stale_s.
            except BaseException as exc:  # pragma: no cover - surfaced below
                worker_errors.append(exc)

        threading.Thread(target=_simulate_delegated_tab_heartbeats, daemon=True).start()
        return proc

    started = time.monotonic()
    exit_code = desktop_launcher.launch_desktop_app(
        browser_finder=lambda: fake_browser,
        process_spawner=_spawner,
        fallback_opener=lambda url: fallback_calls.append(url),
        early_exit_threshold_s=1.5,
        initial_heartbeat_timeout_s=5.0,
        heartbeat_stale_s=0.4,
        poll_interval_s=0.02,
    )
    total_elapsed = time.monotonic() - started

    assert worker_errors == []
    assert exit_code == 0
    assert fallback_calls == []
    assert len(heartbeats_sent) == 4
    # 4 heartbeats and the stale timeout.
    assert total_elapsed >= 0.85
    assert "no signal from the window" in (tmp_path / "launcher.log").read_text(encoding="utf-8")
    assert not profile_holder[0].exists()
    _assert_server_unreachable(url_holder[0])


@pytest.mark.parametrize("handover_after_s", [0.0, 0.5])
def test_window_passed_to_another_browser_process_keeps_the_app_until_it_closes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, handover_after_s: float
) -> None:
    import desktop_launcher

    monkeypatch.setenv("IG_UNSAVE_DB_PATH", str(tmp_path / "runs.db"))
    fake_browser = tmp_path / "msedge.exe"
    fake_browser.write_bytes(b"")
    fake_proc = _FakeBrowserProcess()
    alive_without_heartbeats: list[int] = []
    window_closed_at: list[float] = []
    worker_errors: list[BaseException] = []

    def _spawner(cmd: list[str]) -> _FakeBrowserProcess:
        url = _extract_flag_value(cmd, "--app=")
        lockfile = Path(_extract_flag_value(cmd, "--user-data-dir=")) / "lockfile"

        def _window() -> None:
            try:
                httpx.post(f"{url}/api/app/heartbeat", trust_env=False)
                time.sleep(handover_after_s)
                if handover_after_s:
                    lockfile.touch()
                fake_proc.close()
                time.sleep(0.2)  # the new process creates its lock file a moment later
                lockfile.touch()
                time.sleep(1.2)  # no heartbeat for much longer than heartbeat_stale_s
                info = httpx.get(f"{url}/api/app/info", trust_env=False)
                alive_without_heartbeats.append(info.status_code)
            except BaseException as exc:  # surfaced below
                worker_errors.append(exc)
            finally:
                lockfile.unlink(missing_ok=True)
                window_closed_at.append(time.monotonic())

        threading.Thread(target=_window, daemon=True).start()
        return fake_proc

    exit_code = desktop_launcher.launch_desktop_app(
        browser_finder=lambda: fake_browser,
        process_spawner=_spawner,
        early_exit_threshold_s=0.4,
        heartbeat_stale_s=0.6,
        window_gone_s=0.3,
        poll_interval_s=0.02,
    )

    assert worker_errors == []
    assert alive_without_heartbeats == [200]
    assert exit_code == 0
    assert time.monotonic() - window_closed_at[0] < 5.0
    log = (tmp_path / "launcher.log").read_text(encoding="utf-8")
    assert "window passed to another browser process" in log
    assert "window closed" in log


def test_no_chromium_browser_uses_default_browser_and_shutdown_callback_stops_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import desktop_launcher

    monkeypatch.setenv("IG_UNSAVE_DB_PATH", str(tmp_path / "runs.db"))

    spawn_calls: list[list[str]] = []
    opened_urls: list[str] = []
    worker_errors: list[BaseException] = []

    def _fallback_opener(url: str) -> bool:
        opened_urls.append(url)

        def _trigger_shutdown() -> None:
            try:
                with httpx.Client(timeout=2.0, trust_env=False) as client:
                    info = client.get(f"{url}/api/app/info")
                    assert info.status_code == 200
                    assert info.json()["version"] == APP_VERSION

                    sd = client.post(f"{url}/api/app/shutdown", json={"force": False})
                    assert sd.status_code == 200
                    assert sd.json() == {"shutting_down": True}
            except BaseException as exc:  # pragma: no cover - surfaced below
                worker_errors.append(exc)

        threading.Thread(target=_trigger_shutdown, daemon=True).start()
        return True

    started = time.monotonic()
    exit_code = desktop_launcher.launch_desktop_app(
        browser_finder=lambda: None,
        process_spawner=lambda cmd: spawn_calls.append(cmd),
        fallback_opener=_fallback_opener,
        initial_heartbeat_timeout_s=15.0,
        heartbeat_stale_s=15.0,
        poll_interval_s=0.02,
    )
    elapsed = time.monotonic() - started

    assert worker_errors == []
    assert exit_code == 0
    assert spawn_calls == []
    assert len(opened_urls) == 1
    assert opened_urls[0].startswith("http://127.0.0.1:")
    # Exited via shutdown callback, not via the 15s initial heartbeat timeout.
    assert elapsed < 5.0
    _assert_server_unreachable(opened_urls[0])


def test_noconsole_none_stdout_stderr_does_not_crash_uvicorn_logging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import desktop_launcher

    monkeypatch.setenv("IG_UNSAVE_DB_PATH", str(tmp_path / "runs.db"))
    monkeypatch.setenv("IG_UNSAVE_FRONTEND_DIST", str(_make_fake_frontend_dist(tmp_path)))

    observed_log_configs: list[Any] = []
    worker_errors: list[BaseException] = []
    orig_stdout = sys.stdout
    orig_stderr = sys.stderr

    def _capturing_runner(server: Any) -> None:
        observed_log_configs.append(server.config.log_config)
        server.run()

    def _fallback_opener(url: str) -> bool:
        def _stop() -> None:
            try:
                with httpx.Client(timeout=2.0, trust_env=False) as client:
                    resp = client.post(f"{url}/api/app/shutdown", json={"force": False})
                    assert resp.status_code == 200
            except BaseException as exc:  # pragma: no cover - surfaced below
                worker_errors.append(exc)

        threading.Thread(target=_stop, daemon=True).start()
        return True

    sys.stdout = None
    sys.stderr = None
    try:
        smoke_rc = desktop_launcher.run_smoke_check()
        launch_rc = desktop_launcher.launch_desktop_app(
            browser_finder=lambda: None,
            fallback_opener=_fallback_opener,
            server_runner=_capturing_runner,
            initial_heartbeat_timeout_s=5.0,
            heartbeat_stale_s=5.0,
            poll_interval_s=0.02,
        )
    finally:
        sys.stdout = orig_stdout
        sys.stderr = orig_stderr

    assert worker_errors == []
    assert smoke_rc == 0
    assert launch_rc == 0
    assert observed_log_configs == [None]


def test_shutdown_callback_terminates_live_browser_and_cleans_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import desktop_launcher

    monkeypatch.setenv("IG_UNSAVE_DB_PATH", str(tmp_path / "runs.db"))
    fake_browser = tmp_path / "chrome.exe"
    fake_browser.write_bytes(b"")

    fake_proc = _FakeBrowserProcess(exit_immediately=False)
    profile_holder: list[Path] = []
    url_holder: list[str] = []
    worker_errors: list[BaseException] = []

    def _spawner(cmd: list[str]) -> _FakeBrowserProcess:
        url = _extract_flag_value(cmd, "--app=")
        profile_dir = Path(_extract_flag_value(cmd, "--user-data-dir="))
        url_holder.append(url)
        profile_holder.append(profile_dir)

        def _request_shutdown() -> None:
            try:
                with httpx.Client(timeout=2.0, trust_env=False) as client:
                    resp = client.post(f"{url}/api/app/shutdown", json={"force": False})
                    assert resp.status_code == 200
                    assert resp.json() == {"shutting_down": True}
            except BaseException as exc:  # pragma: no cover - surfaced below
                worker_errors.append(exc)

        threading.Thread(target=_request_shutdown, daemon=True).start()
        return fake_proc

    exit_code = desktop_launcher.launch_desktop_app(
        browser_finder=lambda: fake_browser,
        process_spawner=_spawner,
        early_exit_threshold_s=2.0,
        poll_interval_s=0.02,
    )

    assert worker_errors == []
    assert exit_code == 0
    assert fake_proc.terminated is True
    assert not profile_holder[0].exists()
    _assert_server_unreachable(url_holder[0])


def test_heartbeat_watchdog_exits_when_initial_heartbeat_never_arrives(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import desktop_launcher

    monkeypatch.setenv("IG_UNSAVE_DB_PATH", str(tmp_path / "runs.db"))
    opened_urls: list[str] = []

    started = time.monotonic()
    exit_code = desktop_launcher.launch_desktop_app(
        browser_finder=lambda: None,
        fallback_opener=lambda url: opened_urls.append(url),
        initial_heartbeat_timeout_s=0.25,
        heartbeat_stale_s=1.0,
        poll_interval_s=0.02,
    )
    elapsed = time.monotonic() - started

    assert exit_code == 0
    assert len(opened_urls) == 1
    assert elapsed >= 0.2
    assert elapsed < 3.0
    _assert_server_unreachable(opened_urls[0])


def test_find_app_mode_browser_prefers_edge_then_chrome_then_brave(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import desktop_launcher

    pf = tmp_path / "Program Files"
    pf86 = tmp_path / "Program Files (x86)"
    local_app_data = tmp_path / "LocalAppData"
    monkeypatch.setenv("PROGRAMFILES", str(pf))
    monkeypatch.setenv("PROGRAMFILES(X86)", str(pf86))
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    assert desktop_launcher.find_app_mode_browser() is None

    brave_exe = pf / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe"
    brave_exe.parent.mkdir(parents=True)
    brave_exe.write_bytes(b"")
    assert desktop_launcher.find_app_mode_browser() == brave_exe

    chrome_exe = pf / "Google" / "Chrome" / "Application" / "chrome.exe"
    chrome_exe.parent.mkdir(parents=True)
    chrome_exe.write_bytes(b"")
    assert desktop_launcher.find_app_mode_browser() == chrome_exe

    edge_exe = pf86 / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    edge_exe.parent.mkdir(parents=True)
    edge_exe.write_bytes(b"")
    assert desktop_launcher.find_app_mode_browser() == edge_exe

    # Without the standard paths the browser is found on PATH.
    edge_exe.unlink()
    chrome_exe.unlink()
    brave_exe.unlink()
    which_chrome = tmp_path / "portable" / "chrome.exe"
    which_chrome.parent.mkdir(parents=True)
    which_chrome.write_bytes(b"")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: str(which_chrome) if name == "chrome" else None,
    )
    assert desktop_launcher.find_app_mode_browser() == which_chrome


def test_smoke_check_subprocess_never_touches_default_db_path(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    unused_db = tmp_path / "untouched_dir" / "runs.db"
    env = os.environ.copy()
    env["IG_UNSAVE_DB_PATH"] = str(unused_db)
    env["IG_UNSAVE_FRONTEND_DIST"] = str(_make_fake_frontend_dist(tmp_path))

    proc = subprocess.run(
        [sys.executable, str(repo_root / "desktop_launcher.py"), "--smoke-check"],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert proc.returncode == 0, f"stderr={proc.stderr!r}, stdout={proc.stdout!r}"
    assert "SMOKE CHECK OK" in proc.stdout
    assert not unused_db.exists()
    assert not unused_db.parent.exists()


def test_unexpected_server_thread_exit_returns_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import uvicorn

    import desktop_launcher

    monkeypatch.setenv("IG_UNSAVE_DB_PATH", str(tmp_path / "runs.db"))
    fake_browser = tmp_path / "msedge.exe"
    fake_browser.write_bytes(b"")

    fake_proc = _FakeBrowserProcess(exit_immediately=False)
    profile_holder: list[Path] = []
    real_server_cls = uvicorn.Server
    server_holder: list[uvicorn.Server] = []

    class _CrashingServer(real_server_cls):
        def __init__(self, config: uvicorn.Config) -> None:
            super().__init__(config)
            server_holder.append(self)

        def run(self, *args: Any, **kwargs: Any) -> None:
            super().run(*args, **kwargs)
            raise RuntimeError("socket lost")

    monkeypatch.setattr(desktop_launcher.uvicorn, "Server", _CrashingServer)

    def _spawner(cmd: list[str]) -> _FakeBrowserProcess:
        profile_holder.append(Path(_extract_flag_value(cmd, "--user-data-dir=")))

        def _kill_server_unexpectedly() -> None:
            time.sleep(0.05)
            # Force Uvicorn server thread to exit without invoking shutdown_callback.
            server_holder[0].should_exit = True

        threading.Thread(target=_kill_server_unexpectedly, daemon=True).start()
        return fake_proc

    exit_code = desktop_launcher.launch_desktop_app(
        browser_finder=lambda: fake_browser,
        process_spawner=_spawner,
        early_exit_threshold_s=2.0,
        poll_interval_s=0.02,
    )

    assert exit_code == 1
    assert fake_proc.terminated is True
    assert not profile_holder[0].exists()
    log = (tmp_path / "launcher.log").read_text(encoding="utf-8")
    assert "RuntimeError: socket lost" in log
    assert "server stopped" in log


def test_terminate_process_reaps_after_kill_fallback() -> None:
    import desktop_launcher

    wait_calls: list[float | None] = []

    class _StubbornProcess:
        def __init__(self) -> None:
            self.alive = True
            self.terminated = False
            self.killed = False

        def poll(self) -> int | None:
            return None if self.alive else -9

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout: float | None = None) -> int:
            wait_calls.append(timeout)
            if len(wait_calls) == 1:
                raise subprocess.TimeoutExpired(cmd=["stub"], timeout=timeout or 0)
            self.alive = False
            return -9

        def kill(self) -> None:
            self.killed = True

    proc = _StubbornProcess()
    desktop_launcher._terminate_process(proc, wait_timeout_s=0.2)

    assert proc.terminated is True
    assert proc.killed is True
    assert wait_calls == [0.2, 1.0]


def test_second_copy_exits_without_touching_the_running_scan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import desktop_launcher
    from backend.app.models import RunStatus, SafetyPresetName
    from backend.app.run_store import RunStore

    db_path = tmp_path / "not_created_yet" / "runs.db"
    monkeypatch.setenv("IG_UNSAVE_DB_PATH", str(db_path))
    notices: list[str] = []
    monkeypatch.setattr(
        desktop_launcher, "_notify_already_running", lambda: notices.append("shown"), raising=False
    )
    later_windows: list[str] = []
    second_copy: list[tuple[int, RunStatus]] = []

    def _launch(opener: Any) -> int:
        return desktop_launcher.launch_desktop_app(
            browser_finder=lambda: None,
            fallback_opener=opener,
            initial_heartbeat_timeout_s=0.1,
            poll_interval_s=0.02,
        )

    def _start_second_copy_during_scan(_url: str) -> None:
        store = RunStore(db_path)
        run_id = store.create_run("creator", SafetyPresetName.CONSERVATIVE, verify_after=True)
        exit_code = _launch(later_windows.append)
        report = store.get_report(run_id)
        assert report is not None
        second_copy.append((exit_code, report.status))

    assert _launch(_start_second_copy_during_scan) == 0
    assert second_copy == [(0, RunStatus.RUNNING)]
    assert notices == ["shown"]
    assert later_windows == []

    # The first copy is closed now, so the app starts normally again.
    assert _launch(later_windows.append) == 0
    assert len(later_windows) == 1


def test_throttled_background_tab_does_not_stop_a_running_scan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import desktop_launcher
    from backend.app.main import create_app
    from backend.app.models import SessionCookies

    class _StuckClient:
        async def get_profile(self, _username: str) -> None:
            await asyncio.sleep(60)

        async def aclose(self) -> None:
            return None

    monkeypatch.setenv("IG_UNSAVE_DB_PATH", str(tmp_path / "runs.db"))
    monkeypatch.setattr(
        desktop_launcher,
        "create_app",
        partial(
            create_app,
            cookie_extractor=lambda profile, container: SessionCookies(
                cookies={"sessionid": "s", "ds_user_id": "1"},
                profile_name="p",
                container=None,
            ),
            client_factory=lambda _session: _StuckClient(),
        ),
    )
    alive_without_heartbeats: list[int] = []
    tab_closed_at: list[float] = []
    worker_errors: list[BaseException] = []

    def _tab(url: str) -> None:
        try:
            with httpx.Client(base_url=url, timeout=5.0, trust_env=False) as client:
                client.post("/api/app/heartbeat")
                run = client.post("/api/runs", json={"target_username": "creator"}).json()
                with client.stream("GET", f"/api/runs/{run['run_id']}/events"):
                    time.sleep(1.2)  # no heartbeat for much longer than heartbeat_stale_s
                    info = httpx.get(f"{url}/api/app/info", trust_env=False)
                    alive_without_heartbeats.append(info.status_code)
            tab_closed_at.append(time.monotonic())
        except BaseException as exc:  # surfaced below
            worker_errors.append(exc)

    exit_code = desktop_launcher.launch_desktop_app(
        browser_finder=lambda: None,
        fallback_opener=lambda url: threading.Thread(target=_tab, args=(url,), daemon=True).start(),
        heartbeat_stale_s=0.3,
        poll_interval_s=0.02,
    )

    assert worker_errors == []
    assert alive_without_heartbeats == [200]
    assert exit_code == 0
    assert time.monotonic() - tab_closed_at[0] < 5.0  # a closed tab still ends the app
