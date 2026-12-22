"""gallery-dl style Firefox profile, container, and lock-safe SQLite+WAL cookie extractor."""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from backend.app.models import FirefoxProfileInfo, SessionCookies

INSTAGRAM_HOSTS = (
    ".instagram.com",
    "instagram.com",
    "www.instagram.com",
    "i.instagram.com",
)
REQUIRED_COOKIES = ("sessionid", "ds_user_id", "csrftoken")

_BUILTIN_CONTAINER_L10N = {
    "userContextPersonal.label": "Personal",
    "userContextWork.label": "Work",
    "userContextBanking.label": "Banking",
    "userContextShopping.label": "Shopping",
}


class CookieExtractionError(Exception):
    """Raised when Firefox profiles, containers, or Instagram cookies cannot be extracted."""


def _default_firefox_root() -> Path:
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "Mozilla" / "Firefox"
        return Path.home() / "AppData" / "Roaming" / "Mozilla" / "Firefox"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Firefox"

    candidates = [
        Path.home() / ".mozilla" / "firefox",
        Path.home() / "snap" / "firefox" / "common" / ".mozilla" / "firefox",
        Path.home() / ".var" / "app" / "org.mozilla.firefox" / ".mozilla" / "firefox",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0]


def _normalize_ini_relpath(raw: str) -> str:
    return raw.strip().replace("\\", "/").rstrip("/")


def _read_ini_file(path: Path) -> configparser.RawConfigParser:
    parser = configparser.RawConfigParser()
    if path.is_file():
        parser.read(path, encoding="utf-8")
    return parser


def _load_install_defaults(root: Path, profiles_ini: configparser.RawConfigParser) -> set[str]:
    defaults: set[str] = set()
    installs_ini = _read_ini_file(root / "installs.ini")
    for section in installs_ini.sections():
        default_val = installs_ini.get(section, "Default", fallback="").strip()
        if default_val:
            defaults.add(_normalize_ini_relpath(default_val))

    for section in profiles_ini.sections():
        if section.startswith("Install"):
            default_val = profiles_ini.get(section, "Default", fallback="").strip()
            if default_val:
                defaults.add(_normalize_ini_relpath(default_val))
    return defaults


def _load_containers(profile_dir: Path) -> dict[str, int]:
    containers_file = profile_dir / "containers.json"
    if not containers_file.is_file():
        return {}
    try:
        payload = json.loads(containers_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}

    identities = payload.get("identities", [])
    if not isinstance(identities, list):
        return {}

    result: dict[str, int] = {}
    for identity in identities:
        if not isinstance(identity, dict) or identity.get("public") is not True:
            continue
        ctx_id = identity.get("userContextId")
        if not isinstance(ctx_id, int) or isinstance(ctx_id, bool):
            continue
        name = identity.get("name")
        if not isinstance(name, str) or not name.strip():
            l10n = identity.get("l10nId") or identity.get("l10nID")
            if isinstance(l10n, str):
                name = _BUILTIN_CONTAINER_L10N.get(l10n)
        if isinstance(name, str) and name.strip():
            result[name.strip()] = ctx_id
    return result


def list_firefox_profiles(firefox_root: Path | None = None) -> list[FirefoxProfileInfo]:
    """Discover Firefox profiles and their public Multi-Account Containers."""
    root = Path(firefox_root) if firefox_root is not None else _default_firefox_root()
    profiles_ini_path = root / "profiles.ini"
    if not profiles_ini_path.is_file():
        return []

    parser = _read_ini_file(profiles_ini_path)
    install_defaults = _load_install_defaults(root, parser)

    raw_entries: list[tuple[str, Path, str, bool, bool]] = []
    for section in parser.sections():
        if not section.startswith("Profile"):
            continue
        raw_path = parser.get(section, "Path", fallback="").strip()
        if not raw_path:
            continue
        is_relative = parser.get(section, "IsRelative", fallback="1").strip() == "1"
        profile_path = (root / raw_path) if is_relative else Path(raw_path)
        name = parser.get(section, "Name", fallback="").strip() or profile_path.name
        norm_rel = _normalize_ini_relpath(raw_path)
        matches_install = norm_rel in install_defaults or _normalize_ini_relpath(str(profile_path)) in install_defaults
        legacy_default = parser.get(section, "Default", fallback="0").strip() == "1"
        raw_entries.append((name, profile_path, norm_rel, matches_install, legacy_default))

    any_install_match = any(entry[3] for entry in raw_entries)

    profiles: list[FirefoxProfileInfo] = []
    for name, profile_path, _norm_rel, matches_install, legacy_default in raw_entries:
        is_default = matches_install if any_install_match else legacy_default
        containers = list(_load_containers(profile_path).keys())
        profiles.append(
            FirefoxProfileInfo(
                name=name,
                path=str(profile_path),
                is_default=is_default,
                containers=containers,
            )
        )
    return profiles


def _resolve_profile(
    profile: str | None, firefox_root: Path | None
) -> tuple[str, Path]:
    root = Path(firefox_root) if firefox_root is not None else _default_firefox_root()

    if profile is not None and profile.strip():
        candidate_str = profile.strip()
        direct_path = Path(candidate_str)
        if direct_path.is_dir():
            return direct_path.name, direct_path

        profiles = list_firefox_profiles(firefox_root=root)
        for info in profiles:
            info_path = Path(info.path)
            if info.name == candidate_str or info_path.name == candidate_str or info.path == candidate_str:
                return info.name, info_path

        raise CookieExtractionError(
            f"Firefox profile '{candidate_str}' was not found in '{root}'."
        )

    profiles = list_firefox_profiles(firefox_root=root)
    if not profiles:
        raise CookieExtractionError(
            f"No Firefox profiles found in '{root}'. Ensure Firefox is installed and profiles.ini exists."
        )

    for info in profiles:
        if info.is_default:
            return info.name, Path(info.path)
    return profiles[0].name, Path(profiles[0].path)


def _matches_user_context(origin_attrs: str | None, user_context_id: int | None) -> bool:
    attrs = origin_attrs or ""
    if user_context_id is None:
        return attrs == ""
    pattern = rf"(?:^|[\^&])userContextId={user_context_id}(?:&|$)"
    return re.search(pattern, attrs) is not None


def _read_cookies_from_snapshot(
    profile_dir: Path, profile_name: str, user_context_id: int | None
) -> dict[str, str]:
    cookies_db = profile_dir / "cookies.sqlite"
    if not cookies_db.is_file():
        raise CookieExtractionError(
            f"cookies.sqlite not found in Firefox profile '{profile_name}' ({profile_dir})."
        )

    with tempfile.TemporaryDirectory(prefix="ig_firefox_cookies_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        tmp_db = tmp_dir / "cookies.sqlite"
        try:
            shutil.copy2(cookies_db, tmp_db)
            wal_src = profile_dir / "cookies.sqlite-wal"
            if wal_src.is_file():
                shutil.copy2(wal_src, tmp_dir / "cookies.sqlite-wal")
            shm_src = profile_dir / "cookies.sqlite-shm"
            if shm_src.is_file():
                try:
                    shutil.copy2(shm_src, tmp_dir / "cookies.sqlite-shm")
                except OSError:
                    # SQLite reconstructs the volatile -shm WAL index from -wal automatically.
                    pass
        except OSError as exc:
            raise CookieExtractionError(
                f"Failed to snapshot Firefox cookies from profile '{profile_name}': {exc}"
            ) from exc

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(tmp_db))
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(moz_cookies)").fetchall()
            }
            has_origin_attrs = "originAttributes" in columns
            now = int(time.time())
            placeholders = ", ".join("?" for _ in INSTAGRAM_HOSTS)

            if has_origin_attrs:
                query = (
                    f"SELECT name, value, host, originAttributes FROM moz_cookies "
                    f"WHERE host IN ({placeholders}) AND (expiry = 0 OR expiry > ?)"
                )
                params: list[object] = [*INSTAGRAM_HOSTS, now]
                if user_context_id is None:
                    query += " AND (originAttributes = '' OR originAttributes IS NULL)"
                else:
                    query += " AND originAttributes LIKE ?"
                    params.append(f"%userContextId={user_context_id}%")
                rows = conn.execute(query, params).fetchall()
            else:
                if user_context_id is not None:
                    return {}
                query = (
                    f"SELECT name, value, host, '' FROM moz_cookies "
                    f"WHERE host IN ({placeholders}) AND (expiry = 0 OR expiry > ?)"
                )
                rows = conn.execute(query, [*INSTAGRAM_HOSTS, now]).fetchall()
        except sqlite3.Error as exc:
            raise CookieExtractionError(
                f"Failed to read moz_cookies in Firefox profile '{profile_name}': {exc}"
            ) from exc
        finally:
            if conn is not None:
                conn.close()

    # Prefer root '.instagram.com' / 'instagram.com' cookies over subdomain duplicates.
    host_priority = {
        "i.instagram.com": 0,
        "www.instagram.com": 1,
        "instagram.com": 2,
        ".instagram.com": 3,
    }
    filtered = [
        (name, value, host)
        for name, value, host, origin_attrs in rows
        if _matches_user_context(origin_attrs, user_context_id)
    ]
    filtered.sort(key=lambda item: host_priority.get(item[2], -1))

    extracted: dict[str, str] = {}
    for name, value, _host in filtered:
        if isinstance(name, str) and isinstance(value, str):
            extracted[name] = value
    return extracted


def extract_instagram_cookies(
    profile: str | None = None,
    container: str | None = None,
    firefox_root: Path | None = None,
) -> SessionCookies:
    """Extract active Instagram session cookies from a Firefox profile/container."""
    profile_name, profile_dir = _resolve_profile(profile, firefox_root)

    normalized_container: str | None = None
    user_context_id: int | None = None
    if container is not None and container.strip() and container.strip().lower() != "none":
        requested = container.strip()
        containers = _load_containers(profile_dir)
        if requested in containers:
            normalized_container = requested
            user_context_id = containers[requested]
        else:
            lower_map = {k.lower(): (k, v) for k, v in containers.items()}
            matched = lower_map.get(requested.lower())
            if matched is None:
                available = ", ".join(sorted(containers.keys())) or "none"
                raise CookieExtractionError(
                    f"Firefox container '{requested}' not found in profile '{profile_name}'. "
                    f"Available containers: {available}."
                )
            normalized_container, user_context_id = matched

    cookies = _read_cookies_from_snapshot(profile_dir, profile_name, user_context_id)

    missing = [name for name in REQUIRED_COOKIES if not cookies.get(name, "").strip()]
    if missing:
        missing_str = ", ".join(missing)
        ctx_desc = (
            f"profile '{profile_name}' (container '{normalized_container}')"
            if normalized_container
            else f"profile '{profile_name}'"
        )
        raise CookieExtractionError(
            f"Missing required Instagram session cookie(s) ({missing_str}) in {ctx_desc}. "
            "Log into Instagram in Firefox and try again."
        )

    return SessionCookies(
        cookies=cookies,
        profile_name=profile_name,
        container=normalized_container,
        profile_path=str(profile_dir),
    )


def _find_firefox() -> str | None:
    if sys.platform == "win32":
        import winreg

        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                path = winreg.QueryValue(
                    hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\firefox.exe"
                )
            except OSError:
                continue
            if Path(path).is_file():
                return path
    mac_path = "/Applications/Firefox.app/Contents/MacOS/firefox"
    return shutil.which("firefox") or shutil.which(mac_path)


def open_in_firefox(url: str, profile: str | None = None) -> None:
    """Open a page as a new tab of the Firefox profile that holds the Instagram session."""
    firefox = _find_firefox()
    if firefox is None:
        raise FileNotFoundError("nie znaleziono programu Firefox")
    _name, profile_dir = _resolve_profile(profile, None)
    # A Firefox that already runs with this profile takes over the tab.
    subprocess.Popen(
        [firefox, "-profile", str(profile_dir), "-new-tab", url],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
