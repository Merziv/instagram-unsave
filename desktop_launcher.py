from __future__ import annotations

import argparse
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from collections.abc import Callable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, BinaryIO

import httpx
import uvicorn

from backend.app.main import create_app
from backend.app.runtime_paths import get_default_db_path
from backend.app.version import APP_VERSION

_log = logging.getLogger("InstagramUnsave")

_BROWSER_SPECS: tuple[tuple[tuple[tuple[str, str], ...], tuple[str, ...]], ...] = (
    (
        (
            ("PROGRAMFILES(X86)", r"Microsoft\Edge\Application\msedge.exe"),
            ("PROGRAMFILES", r"Microsoft\Edge\Application\msedge.exe"),
            ("LOCALAPPDATA", r"Microsoft\Edge\Application\msedge.exe"),
        ),
        ("msedge", "msedge.exe"),
    ),
    (
        (
            ("PROGRAMFILES", r"Google\Chrome\Application\chrome.exe"),
            ("PROGRAMFILES(X86)", r"Google\Chrome\Application\chrome.exe"),
            ("LOCALAPPDATA", r"Google\Chrome\Application\chrome.exe"),
        ),
        ("chrome", "chrome.exe", "google-chrome"),
    ),
    (
        (
            ("PROGRAMFILES", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
            ("PROGRAMFILES(X86)", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
            ("LOCALAPPDATA", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
        ),
        ("brave", "brave.exe", "brave-browser"),
    ),
)

_WINDOWS_ENV_DEFAULTS: dict[str, str] = {
    "PROGRAMFILES": r"C:\Program Files",
    "PROGRAMFILES(X86)": r"C:\Program Files (x86)",
}

DEFAULT_WINDOW_WIDTH = 1400
DEFAULT_WINDOW_HEIGHT = 920


def get_primary_work_area() -> tuple[int, int, int, int] | None:
    """Return the primary monitor work area (left, top, width, height) in logical DIPs."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        import ctypes.wintypes as wintypes

        user32 = ctypes.windll.user32
        rect = wintypes.RECT()
        spi_getworkarea = 0x0030
        if not user32.SystemParametersInfoW(spi_getworkarea, 0, ctypes.byref(rect), 0):
            return None

        scale = 1.0
        get_dpi_for_system = getattr(user32, "GetDpiForSystem", None)
        if get_dpi_for_system is not None:
            try:
                dpi = int(get_dpi_for_system())
                if dpi > 0:
                    scale = dpi / 96.0
            except Exception:
                scale = 1.0

        left = round(rect.left / scale)
        top = round(rect.top / scale)
        width = round((rect.right - rect.left) / scale)
        height = round((rect.bottom - rect.top) / scale)
        if width <= 0 or height <= 0:
            return None
        return (left, top, width, height)
    except Exception:
        return None


def compute_centered_window_position(
    window_width: int,
    window_height: int,
    work_area: tuple[int, int, int, int] | None,
) -> tuple[int, int] | None:
    if work_area is None:
        return None
    left, top, area_width, area_height = work_area
    if area_width <= 0 or area_height <= 0:
        return None
    x = left + max(0, (area_width - window_width) // 2)
    y = top + max(0, (area_height - window_height) // 2)
    return (x, y)


def _safe_write(stream: Any, message: str) -> None:
    """Write to a stdio stream without crashing under PyInstaller --noconsole."""
    if stream is None:
        return
    try:
        stream.write(message)
        stream.flush()
    except OSError:
        pass


def _acquire_instance_lock(db_path: Path) -> BinaryIO | None:
    """Lock a file next to the DB; None if another copy holds it. The OS frees it after a crash."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    handle = db_path.with_name(f"{db_path.name}.lock").open("ab")
    try:
        if sys.platform == "win32":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _open_log(db_path: Path) -> logging.Handler:
    handler = RotatingFileHandler(
        db_path.with_name("launcher.log"),
        maxBytes=100_000,
        backupCount=1,
        encoding="utf-8",
        delay=True,
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    _log.setLevel(logging.INFO)
    _log.addHandler(handler)
    return handler


def _notify_already_running() -> None:
    """Tell the user why this copy exits: a --noconsole app has no other way to say it."""
    message = (
        "Aplikacja jest już uruchomiona. Użyj otwartego okna. "
        "Jeśli właśnie ją zamknięto, spróbuj ponownie za chwilę."
    )
    if sys.platform == "win32":
        import ctypes

        mb_iconinformation_setforeground = 0x40 | 0x10000
        ctypes.windll.user32.MessageBoxW(
            None, message, "InstagramUnsave", mb_iconinformation_setforeground
        )
    else:
        _safe_write(sys.stderr, f"{message}\n")


def _build_uvicorn_config(app: Any, *, host: str, port: int) -> uvicorn.Config:
    """Create a Uvicorn config safe when sys.stdout/sys.stderr are None (--noconsole)."""
    return uvicorn.Config(
        app,
        host=host,
        port=port,
        http="h11",
        ws="none",
        log_level="warning",
        access_log=False,
        log_config=None,
    )


def find_free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def find_app_mode_browser() -> Path | None:
    for env_candidates, which_names in _BROWSER_SPECS:
        seen: set[Path] = set()
        for env_var, rel_path in env_candidates:
            base = os.environ.get(env_var)
            if base is None and sys.platform == "win32":
                base = _WINDOWS_ENV_DEFAULTS.get(env_var)
            if not base or not base.strip():
                continue
            candidate = Path(base.strip()) / rel_path
            if candidate in seen:
                continue
            seen.add(candidate)
            if candidate.is_file():
                return candidate

        for name in which_names:
            found = shutil.which(name)
            if found:
                candidate = Path(found)
                if candidate.is_file():
                    return candidate

    return None


def _default_process_spawner(cmd: list[str]) -> subprocess.Popen[bytes]:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.Popen(cmd, **kwargs)


def _wait_for_server_ready(
    base_url: str,
    *,
    timeout_s: float = 15.0,
    shutdown_event: threading.Event | None = None,
    server_thread: threading.Thread | None = None,
    require_thread_alive: bool = True,
) -> bool:
    deadline = time.monotonic() + timeout_s
    info_url = f"{base_url}/api/app/info"
    with httpx.Client(timeout=1.0, trust_env=False) as client:
        while time.monotonic() < deadline:
            if shutdown_event is not None and shutdown_event.is_set():
                return False
            if require_thread_alive and server_thread is not None and not server_thread.is_alive():
                return False
            try:
                resp = client.get(info_url)
                if resp.status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            if shutdown_event is not None:
                if shutdown_event.wait(timeout=0.05):
                    return False
            else:
                time.sleep(0.05)
    return False


def _terminate_process_nonblocking(proc: Any) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
    except OSError:
        pass


def _terminate_process(proc: Any, *, wait_timeout_s: float = 3.0) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            wait_fn = getattr(proc, "wait", None)
            if callable(wait_fn):
                try:
                    wait_fn(timeout=wait_timeout_s)
                except Exception:
                    kill_fn = getattr(proc, "kill", None)
                    if callable(kill_fn) and proc.poll() is None:
                        kill_fn()
                        try:
                            wait_fn(timeout=1.0)
                        except Exception:
                            pass
    except OSError:
        pass


def _cleanup_temp_dir(tmp_dir: Path | None) -> None:
    """Remove a directory. Windows can hold its files for a moment, so it is tried 5 times."""
    if tmp_dir is None or not tmp_dir.exists():
        return
    for attempt in range(5):
        shutil.rmtree(tmp_dir, ignore_errors=True)
        if not tmp_dir.exists():
            return
        if attempt < 4:
            time.sleep(0.1)


def run_smoke_check() -> int:
    """Start the app on a temporary database and port, and check its page and API."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="ig_unsave_smoke_"))
    server: uvicorn.Server | None = None
    server_thread: threading.Thread | None = None

    try:
        db_path = tmp_dir / "smoke_runs.db"
        host = "127.0.0.1"
        port = find_free_port(host)
        base_url = f"http://{host}:{port}"

        app = create_app(db_path=db_path)
        config = _build_uvicorn_config(app, host=host, port=port)
        server = uvicorn.Server(config)
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

        server_thread = threading.Thread(
            target=server.run,
            name="uvicorn-smoke-check",
            daemon=True,
        )
        server_thread.start()

        if not _wait_for_server_ready(base_url, timeout_s=15.0, server_thread=server_thread):
            raise RuntimeError(f"Embedded server did not become ready at {base_url}")

        with httpx.Client(base_url=base_url, timeout=5.0, trust_env=False) as client:
            root_resp = client.get("/")
            if root_resp.status_code != 200:
                raise RuntimeError(f"GET / returned HTTP {root_resp.status_code}")
            content_type = root_resp.headers.get("content-type", "").lower()
            body_lower = root_resp.text.lower()
            if "text/html" not in content_type or (
                "<html" not in body_lower and "<!doctype html" not in body_lower
            ):
                raise RuntimeError("GET / did not return HTML content")

            info_resp = client.get("/api/app/info")
            if info_resp.status_code != 200:
                raise RuntimeError(f"GET /api/app/info returned HTTP {info_resp.status_code}")
            info_data = info_resp.json()
            if not isinstance(info_data, dict) or info_data.get("version") != APP_VERSION:
                raise RuntimeError(
                    f"GET /api/app/info version mismatch: expected {APP_VERSION!r}, got {info_data!r}"
                )

            runs_resp = client.get("/api/runs")
            if runs_resp.status_code != 200:
                raise RuntimeError(f"GET /api/runs returned HTTP {runs_resp.status_code}")
            runs_data = runs_resp.json()
            if not isinstance(runs_data, list):
                raise RuntimeError(f"GET /api/runs did not return a JSON list: {runs_data!r}")

        _safe_write(
            sys.stdout,
            f"SMOKE CHECK OK: version={APP_VERSION}, runs={len(runs_data)}, url={base_url}\n",
        )
        return 0
    except Exception as exc:
        _safe_write(sys.stderr, f"SMOKE CHECK FAILED: {exc}\n")
        return 1
    finally:
        if server is not None:
            server.should_exit = True
        if server_thread is not None:
            server_thread.join(timeout=5.0)
        _cleanup_temp_dir(tmp_dir)


def launch_desktop_app(
    *,
    host: str = "127.0.0.1",
    browser_finder: Callable[[], Path | None] | None = None,
    process_spawner: Callable[[list[str]], Any] | None = None,
    fallback_opener: Callable[[str], Any] | None = None,
    server_runner: Callable[[uvicorn.Server], None] | None = None,
    work_area_provider: Callable[[], tuple[int, int, int, int] | None] | None = None,
    early_exit_threshold_s: float = 2.0,
    initial_heartbeat_timeout_s: float = 30.0,
    heartbeat_stale_s: float = 300.0,  # browsers may run a hidden tab's timers once a minute
    window_gone_s: float = 5.0,
    poll_interval_s: float = 0.25,
) -> int:
    # Before create_app: it marks every 'running' scan in the DB as interrupted.
    instance_lock = _acquire_instance_lock(get_default_db_path())
    if instance_lock is None:
        _notify_already_running()
        return 0

    log_handler = _open_log(get_default_db_path())
    port = find_free_port(host)
    url = f"http://{host}:{port}"

    shutdown_event = threading.Event()
    last_heartbeat: list[float | None] = [None]
    server_ref: list[uvicorn.Server | None] = [None]
    browser_proc_ref: list[Any] = [None]
    tmp_profile: Path | None = None
    browser_lock: Path | None = None

    def _on_heartbeat() -> None:
        last_heartbeat[0] = time.monotonic()

    def _on_shutdown() -> None:
        shutdown_event.set()
        srv = server_ref[0]
        if srv is not None:
            srv.should_exit = True
        _terminate_process_nonblocking(browser_proc_ref[0])

    app = create_app(
        shutdown_callback=_on_shutdown,
        on_heartbeat=_on_heartbeat,
    )
    config = _build_uvicorn_config(app, host=host, port=port)
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    server_ref[0] = server

    def _run_server() -> None:
        try:
            if server_runner is not None:
                server_runner(server)
            else:
                server.run()
        except Exception:
            _log.exception("server failed")

    server_thread = threading.Thread(
        target=_run_server,
        name="uvicorn-server",
        daemon=True,
    )
    server_thread.start()

    try:
        ready = _wait_for_server_ready(
            url,
            timeout_s=15.0,
            shutdown_event=shutdown_event,
            server_thread=server_thread,
            require_thread_alive=server_runner is None,
        )
        if not ready:
            _log.info("server did not start")
            return 0 if shutdown_event.is_set() else 1

        resolved_finder = browser_finder if browser_finder is not None else find_app_mode_browser
        resolved_spawner = (
            process_spawner if process_spawner is not None else _default_process_spawner
        )
        resolved_fallback = fallback_opener if fallback_opener is not None else webbrowser.open
        resolved_work_area_provider = (
            work_area_provider if work_area_provider is not None else get_primary_work_area
        )

        browser_path = resolved_finder()
        use_watchdog = False
        server_crashed = False

        if browser_path is not None:
            tmp_profile = Path(tempfile.mkdtemp(prefix="ig_unsave_browser_"))
            # Chromium deletes this file when the last process that uses the profile ends.
            browser_lock = tmp_profile / "lockfile"
            work_area = resolved_work_area_provider()
            window_width, window_height = DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT
            if work_area is not None:
                window_width = min(window_width, work_area[2])
                window_height = min(window_height, work_area[3])
            cmd = [
                str(browser_path),
                f"--app={url}",
                f"--user-data-dir={tmp_profile}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-features=msEdgeSidebarV2",
                f"--window-size={window_width},{window_height}",
            ]
            window_pos = compute_centered_window_position(window_width, window_height, work_area)
            if window_pos is not None:
                cmd.append(f"--window-position={window_pos[0]},{window_pos[1]}")
            try:
                launch_started = time.monotonic()
                browser_proc = resolved_spawner(cmd)
                browser_proc_ref[0] = browser_proc
            except OSError:
                browser_proc = None
                resolved_fallback(url)
                use_watchdog = True

            if browser_proc is not None:
                if shutdown_event.is_set():
                    _terminate_process_nonblocking(browser_proc)
                else:
                    while not shutdown_event.is_set():
                        if server_runner is None and not server_thread.is_alive():
                            if not shutdown_event.is_set():
                                server_crashed = True
                            break
                        if browser_proc.poll() is not None:
                            elapsed = time.monotonic() - launch_started
                            # Edge sometimes passes the window to a new process and exits.
                            use_watchdog = elapsed < early_exit_threshold_s or browser_lock.exists()
                            _log.info(
                                "window passed to another browser process"
                                if use_watchdog
                                else "window closed"
                            )
                            break
                        shutdown_event.wait(timeout=poll_interval_s)
        else:
            resolved_fallback(url)
            use_watchdog = True

        if use_watchdog and not server_crashed and not shutdown_event.is_set():
            watchdog_started = time.monotonic()
            window_seen_at: float | None = None
            while not shutdown_event.is_set():
                if server_runner is None and not server_thread.is_alive():
                    if not shutdown_event.is_set():
                        server_crashed = True
                    break
                now = time.monotonic()
                hb = last_heartbeat[0]
                if browser_lock is not None and browser_lock.exists():
                    window_seen_at = now
                elif window_seen_at is not None:
                    if now - window_seen_at > window_gone_s:
                        _log.info("window closed")
                        break
                elif hb is None:
                    if now - watchdog_started >= initial_heartbeat_timeout_s:
                        _log.info("no signal from the window since the start")
                        break
                elif now - hb > heartbeat_stale_s and not app.state.service.has_open_stream():
                    _log.info("no signal from the window for %.0f s", now - hb)
                    break
                shutdown_event.wait(timeout=poll_interval_s)

        if server_crashed:
            _log.info("server stopped")
        elif shutdown_event.is_set():
            _log.info("shutdown requested")
        return 1 if server_crashed else 0
    except KeyboardInterrupt:
        return 0
    finally:
        shutdown_event.set()
        server.should_exit = True
        server_thread.join(timeout=5.0)
        instance_lock.close()
        _terminate_process(browser_proc_ref[0])
        _cleanup_temp_dir(tmp_profile)
        _log.removeHandler(log_handler)
        log_handler.close()


class _NoConsoleSafeArgumentParser(argparse.ArgumentParser):
    def _print_message(self, message: str, file: Any = None) -> None:
        if message:
            target = file if file is not None else sys.stderr
            _safe_write(target, message)


def main(argv: list[str] | None = None) -> int:
    parser = _NoConsoleSafeArgumentParser(
        prog="InstagramUnsave",
    )
    parser.add_argument(
        "--smoke-check",
        action="store_true",
        help="Start embedded server on an ephemeral port, verify SPA + API, and exit.",
    )
    args = parser.parse_args(argv)
    if args.smoke_check:
        return run_smoke_check()
    return launch_desktop_app()


if __name__ == "__main__":
    raise SystemExit(main())
