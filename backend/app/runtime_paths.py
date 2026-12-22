"""Runtime path resolution for development and PyInstaller-frozen builds."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from backend.app.version import APP_NAME, DEFAULT_GITHUB_REPO

_REPO_ROOT = Path(__file__).resolve().parents[2]


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller-frozen executable."""
    return bool(getattr(sys, "frozen", False))


def get_github_repo() -> str:
    """Return the GitHub owner/repo slug, honoring IG_UNSAVE_GITHUB_REPO."""
    override = os.environ.get("IG_UNSAVE_GITHUB_REPO", "").strip()
    return override or DEFAULT_GITHUB_REPO


def get_bundle_dir() -> Path:
    """Return the unpacked bundle directory (sys._MEIPASS) when frozen, else the repo root."""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
        return Path(sys.executable).resolve().parent
    return _REPO_ROOT


def get_frontend_dist_dir() -> Path:
    """Return the directory containing built frontend static assets, honoring IG_UNSAVE_FRONTEND_DIST."""
    override = os.environ.get("IG_UNSAVE_FRONTEND_DIST", "").strip()
    if override:
        return Path(override)
    return get_bundle_dir() / "frontend" / "dist"


def get_app_data_dir() -> Path:
    """Return the persistent user data directory outside the executable directory."""
    if not is_frozen():
        return _REPO_ROOT / "data"
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
        return base / APP_NAME
    return Path.home() / ".local" / "share" / "instagram-unsave"


def get_default_db_path() -> Path:
    """Return the SQLite run history database path, honoring IG_UNSAVE_DB_PATH."""
    override = os.environ.get("IG_UNSAVE_DB_PATH", "").strip()
    if override:
        return Path(override)
    return get_app_data_dir() / "runs.db"


def get_updates_dir() -> Path:
    """Return the staging directory for downloaded update artifacts."""
    return get_app_data_dir() / "updates"


def get_downloads_dir() -> Path:
    """Return the app's folder in the user's Downloads, honoring IG_UNSAVE_DOWNLOADS_DIR."""
    override = os.environ.get("IG_UNSAVE_DOWNLOADS_DIR", "").strip()
    if override:
        return Path(override)
    downloads = Path.home() / "Downloads"
    if sys.platform == "win32":
        import winreg

        try:
            # Windows lets the user move Downloads to another drive.
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                value = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")[0]
            downloads = Path(os.path.expandvars(value))
        except OSError:
            pass
    return downloads / "Instagram Unsave"


def get_current_executable_path() -> Path | None:
    """Return the resolved path to the running frozen executable, or None in dev mode."""
    if not is_frozen():
        return None
    return Path(sys.executable).resolve()
