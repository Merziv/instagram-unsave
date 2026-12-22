from __future__ import annotations

import os
import sys
from pathlib import Path

from backend.app.version import APP_NAME, DEFAULT_GITHUB_REPO

_REPO_ROOT = Path(__file__).resolve().parents[2]


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def get_github_repo() -> str:
    override = os.environ.get("IG_UNSAVE_GITHUB_REPO", "").strip()
    return override or DEFAULT_GITHUB_REPO


def get_bundle_dir() -> Path:
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass)
        return Path(sys.executable).resolve().parent
    return _REPO_ROOT


def get_frontend_dist_dir() -> Path:
    override = os.environ.get("IG_UNSAVE_FRONTEND_DIST", "").strip()
    if override:
        return Path(override)
    return get_bundle_dir() / "frontend" / "dist"


def get_app_data_dir() -> Path:
    if not is_frozen():
        return _REPO_ROOT / "data"
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
        return base / APP_NAME
    return Path.home() / ".local" / "share" / "instagram-unsave"


def get_default_db_path() -> Path:
    override = os.environ.get("IG_UNSAVE_DB_PATH", "").strip()
    if override:
        return Path(override)
    return get_app_data_dir() / "runs.db"


def get_updates_dir() -> Path:
    return get_app_data_dir() / "updates"


def get_downloads_dir() -> Path:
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
    if not is_frozen():
        return None
    return Path(sys.executable).resolve()
