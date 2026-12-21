"""Tests for version metadata, frozen runtime paths, and app lifecycle endpoints."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import runtime_paths, version
from backend.app.instagram_client import FeedPage, ProfileInfo
from backend.app.main import create_app
from backend.app.models import FirefoxProfileInfo, SafetyPresetName, SessionCookies
from backend.app.rate_limiter import RateGovernor, SafetyConfig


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
            media_count=0,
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
        cookies={"sessionid": "TEST_SESSION", "ds_user_id": "99", "csrftoken": "TEST_CSRF"},
        profile_name=profile or "default-release",
        container=container,
    )


def test_frozen_paths_resolve_meipass_and_localappdata(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("IG_UNSAVE_DB_PATH", raising=False)
    monkeypatch.delenv("IG_UNSAVE_GITHUB_REPO", raising=False)

    # Dev mode defaults
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    assert version.APP_NAME == "InstagramUnsave"
    assert version.APP_VERSION == "0.1.0"
    assert version.DEFAULT_GITHUB_REPO == "Merziv/instagram-unsave"
    assert version.RELEASE_ASSET_NAME == "InstagramUnsave.exe"
    assert version.CHECKSUM_ASSET_NAME == "SHA256SUMS.txt"

    repo_root = Path(__file__).resolve().parents[2]
    assert runtime_paths.is_frozen() is False
    assert runtime_paths.get_bundle_dir() == repo_root
    assert runtime_paths.get_frontend_dist_dir() == repo_root / "frontend" / "dist"
    assert runtime_paths.get_app_data_dir() == repo_root / "data"
    assert runtime_paths.get_default_db_path() == repo_root / "data" / "runs.db"
    assert runtime_paths.get_updates_dir() == repo_root / "data" / "updates"
    assert runtime_paths.get_current_executable_path() is None

    # Frozen Windows mode
    meipass_dir = tmp_path / "meipass"
    local_app_data = tmp_path / "LocalAppData"
    fake_exe = tmp_path / "bin" / "InstagramUnsave.exe"
    fake_exe.parent.mkdir(parents=True, exist_ok=True)
    fake_exe.write_bytes(b"MZ")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass_dir), raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))

    assert runtime_paths.is_frozen() is True
    assert runtime_paths.get_bundle_dir() == meipass_dir
    assert runtime_paths.get_frontend_dist_dir() == meipass_dir / "frontend" / "dist"
    assert runtime_paths.get_app_data_dir() == local_app_data / "InstagramUnsave"
    assert runtime_paths.get_default_db_path() == local_app_data / "InstagramUnsave" / "runs.db"
    assert runtime_paths.get_updates_dir() == local_app_data / "InstagramUnsave" / "updates"
    assert runtime_paths.get_current_executable_path() == fake_exe.resolve()

    # Frozen non-Windows mode
    fake_home = tmp_path / "home"
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    assert runtime_paths.get_app_data_dir() == fake_home / ".local" / "share" / "instagram-unsave"
    assert (
        runtime_paths.get_default_db_path()
        == fake_home / ".local" / "share" / "instagram-unsave" / "runs.db"
    )
    assert (
        runtime_paths.get_updates_dir()
        == fake_home / ".local" / "share" / "instagram-unsave" / "updates"
    )


def test_env_overrides_db_path_and_github_repo(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("IG_UNSAVE_DB_PATH", raising=False)
    monkeypatch.delenv("IG_UNSAVE_GITHUB_REPO", raising=False)

    assert runtime_paths.get_github_repo() == "Merziv/instagram-unsave"

    custom_db = tmp_path / "custom" / "history.db"
    monkeypatch.setenv("IG_UNSAVE_DB_PATH", str(custom_db))
    monkeypatch.setenv("IG_UNSAVE_GITHUB_REPO", "ExampleOrg/custom-repo")

    assert runtime_paths.get_default_db_path() == custom_db
    assert runtime_paths.get_github_repo() == "ExampleOrg/custom-repo"

    # Override still applies when frozen
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "bundle"), raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    assert runtime_paths.get_default_db_path() == custom_db

    # Whitespace-only repo override falls back to default
    monkeypatch.setenv("IG_UNSAVE_GITHUB_REPO", "   ")
    assert runtime_paths.get_github_repo() == "Merziv/instagram-unsave"


def test_app_info_heartbeat_and_shutdown_endpoints(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("IG_UNSAVE_GITHUB_REPO", raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    # Also verify create_app picks up runtime_paths defaults for db_path and frontend_dist_dir
    bundle_dir = tmp_path / "bundle"
    dist_dir = bundle_dir / "frontend" / "dist"
    dist_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text("<!doctype html><html><body>Frozen UI</body></html>", encoding="utf-8")
    env_db_path = tmp_path / "env_data" / "runs.db"
    monkeypatch.setenv("IG_UNSAVE_DB_PATH", str(env_db_path))

    heartbeats: list[bool] = []
    shutdowns: list[bool] = []
    fake_updater = object()

    app = create_app(
        profile_lister=lambda: [],
        cookie_extractor=_fake_session,
        client_factory=lambda _s: _BlockingClient(threading.Event()),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=dist_dir,
        shutdown_callback=lambda: shutdowns.append(True),
        on_heartbeat=lambda: heartbeats.append(True),
        updater_service=fake_updater,
    )

    assert app.state.store.db_path == env_db_path
    assert app.state.updater_service is fake_updater

    with TestClient(app) as client:
        info_resp = client.get("/api/app/info")
        assert info_resp.status_code == 200
        info = info_resp.json()
        assert set(info.keys()) == {"version", "github_repo", "is_frozen", "can_self_update"}
        assert info == {
            "version": version.APP_VERSION,
            "github_repo": version.DEFAULT_GITHUB_REPO,
            "is_frozen": False,
            "can_self_update": False,
        }

        # Frozen on Windows enables self-update and reflects env repo override
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(bundle_dir), raising=False)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("IG_UNSAVE_GITHUB_REPO", "OtherOwner/ig-unsave")

        frozen_win = client.get("/api/app/info")
        assert frozen_win.status_code == 200
        assert frozen_win.json() == {
            "version": version.APP_VERSION,
            "github_repo": "OtherOwner/ig-unsave",
            "is_frozen": True,
            "can_self_update": True,
        }

        # Frozen on non-Windows disables self-update
        monkeypatch.setattr(sys, "platform", "linux")
        frozen_linux = client.get("/api/app/info")
        assert frozen_linux.status_code == 200
        assert frozen_linux.json()["is_frozen"] is True
        assert frozen_linux.json()["can_self_update"] is False

        # Heartbeat invokes callback
        hb_resp = client.post("/api/app/heartbeat")
        assert hb_resp.status_code == 200
        assert hb_resp.json() == {"ok": True}
        assert len(heartbeats) == 1

        # Shutdown invokes callback when no scan is active
        sd_resp = client.post("/api/app/shutdown", json={"force": False})
        assert sd_resp.status_code == 200
        assert sd_resp.json() == {"shutting_down": True}
        assert len(shutdowns) == 1

    # Verify create_app resolves frozen frontend/dist from sys._MEIPASS when frontend_dist_dir is omitted
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    monkeypatch.delenv("IG_UNSAVE_DB_PATH", raising=False)
    frozen_app = create_app(
        profile_lister=lambda: [],
        cookie_extractor=_fake_session,
        client_factory=lambda _s: _BlockingClient(threading.Event()),
        governor_factory=_zero_delay_governor,
    )
    assert frozen_app.state.store.db_path == tmp_path / "LocalAppData" / "InstagramUnsave" / "runs.db"
    with TestClient(frozen_app) as frozen_client:
        idx = frozen_client.get("/")
        assert idx.status_code == 200
        assert "Frozen UI" in idx.text


def test_shutdown_returns_409_while_scan_is_active_unless_forced(tmp_path: Path) -> None:
    gate = threading.Event()
    shutdowns: list[bool] = []

    app = create_app(
        db_path=tmp_path / "runs.db",
        profile_lister=lambda: [
            FirefoxProfileInfo(name="default-release", path="/p", is_default=True, containers=[])
        ],
        cookie_extractor=_fake_session,
        client_factory=lambda _session: _BlockingClient(gate),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
        shutdown_callback=lambda: shutdowns.append(True),
    )

    with TestClient(app) as client:
        assert app.state.service.request_stop_active() is False

        created = client.post("/api/runs", json={"target_username": "creator"})
        assert created.status_code == 201
        run_id = created.json()["run_id"]

        # Default (force=False) is rejected with 409 while scan is active
        blocked_default = client.post("/api/app/shutdown")
        assert blocked_default.status_code == 409
        assert shutdowns == []
        assert app.state.service.has_active_run() is True

        # Explicit force=False is rejected with 409 while scan is active
        blocked_explicit = client.post("/api/app/shutdown", json={"force": False})
        assert blocked_explicit.status_code == 409
        assert shutdowns == []
        assert app.state.service.has_active_run() is True

        # force=True succeeds with 200, stops the active scan, and invokes shutdown callback
        forced = client.post("/api/app/shutdown", json={"force": True})
        assert forced.status_code == 200
        assert forced.json() == {"shutting_down": True}
        assert len(shutdowns) == 1

        # Without opening gate, active run must terminate cleanly with USER_CANCELLED
        deadline = time.monotonic() + 2.0
        final_report = None
        while time.monotonic() < deadline:
            report_resp = client.get(f"/api/runs/{run_id}")
            assert report_resp.status_code == 200
            report = report_resp.json()
            if report["status"] != "running":
                final_report = report
                break
            time.sleep(0.01)

        assert final_report is not None, "Active run did not cancel after forced shutdown"
        assert final_report["phase"] == "aborted"
        assert final_report["abort_code"] == "USER_CANCELLED"
        assert final_report["resumable"] is True
        assert app.state.service.has_active_run() is False

    # Dev mode (shutdown_callback=None) returns shutting_down=False and does not stop active scans
    dev_gate = threading.Event()
    dev_app = create_app(
        db_path=tmp_path / "dev_runs.db",
        profile_lister=lambda: [],
        cookie_extractor=_fake_session,
        client_factory=lambda _session: _BlockingClient(dev_gate),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
        shutdown_callback=None,
    )

    with TestClient(dev_app) as dev_client:
        idle_sd = dev_client.post("/api/app/shutdown")
        assert idle_sd.status_code == 200
        assert idle_sd.json() == {"shutting_down": False}

        dev_created = dev_client.post("/api/runs", json={"target_username": "creator"})
        assert dev_created.status_code == 201
        dev_run_id = dev_created.json()["run_id"]

        assert dev_client.post("/api/app/shutdown", json={"force": False}).status_code == 409

        dev_forced = dev_client.post("/api/app/shutdown", json={"force": True})
        assert dev_forced.status_code == 200
        assert dev_forced.json() == {"shutting_down": False}
        assert dev_app.state.service.has_active_run() is True
        assert dev_client.get(f"/api/runs/{dev_run_id}").json()["status"] == "running"

        # Cleanly cancel via request_stop_active() (also verifies lifespan/service direct stop)
        assert dev_app.state.service.request_stop_active() is True
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and dev_app.state.service.has_active_run():
            time.sleep(0.01)
        assert dev_app.state.service.has_active_run() is False
        assert dev_client.get(f"/api/runs/{dev_run_id}").json()["abort_code"] == "USER_CANCELLED"
