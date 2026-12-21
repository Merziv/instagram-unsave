"""GitHub Releases update checker and SHA-256 verified asset downloader."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from backend.app.models import UpdateCheckResult, UpdateStatus
from backend.app.runtime_paths import get_github_repo, is_frozen
from backend.app.version import APP_NAME, APP_VERSION, CHECKSUM_ASSET_NAME, RELEASE_ASSET_NAME

ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)

_AUTH_ALLOWED_HOSTS = frozenset({"api.github.com", "github.com"})
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 5
_MAX_CHECKSUM_BYTES = 1_048_576
_DOWNLOAD_CHUNK_SIZE = 65_536

_SEMVER_RE = re.compile(r"^[vV]?([0-9]+)\.([0-9]+)\.([0-9]+)$")
_SHA256SUM_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})[ \t]+(\*?)(.+)$")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class UpdateError(Exception):
    """Raised when an update artifact cannot be safely downloaded or verified."""


def parse_semver(raw: str) -> tuple[int, int, int]:
    """Parse a strict MAJOR.MINOR.PATCH version (optional leading v/V)."""
    if not isinstance(raw, str):
        raise ValueError("Version must be a string.")
    match = _SEMVER_RE.match(raw.strip())
    if match is None:
        raise ValueError(f"Invalid semantic version: {raw!r}")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def is_newer_version(current: str, candidate: str) -> bool:
    """Return True when candidate SemVer is strictly newer than current."""
    return parse_semver(candidate) > parse_semver(current)


def validate_download_url(url: str) -> str:
    """Ensure a download or redirect URL uses HTTPS on an official GitHub host."""
    if not isinstance(url, str) or not url.strip():
        raise UpdateError("Pusty adres URL pobierania aktualizacji.")
    if "\\" in url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise UpdateError("Adres URL pobierania aktualizacji zawiera niedozwolone znaki.")

    parsed = urlsplit(url)
    try:
        httpx_url = httpx.URL(url)
    except httpx.InvalidURL as exc:
        raise UpdateError("Nieprawidłowy adres URL pobierania aktualizacji.") from exc

    if (parsed.scheme or "").lower() != "https" or httpx_url.scheme.lower() != "https":
        raise UpdateError("Pobieranie aktualizacji wymaga połączenia HTTPS.")
    if (
        parsed.username is not None
        or parsed.password is not None
        or httpx_url.userinfo != b""
    ):
        raise UpdateError("Adres URL pobierania aktualizacji nie może zawierać danych logowania.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise UpdateError("Nieprawidłowy numer portu w adresie URL pobierania.") from exc
    if port not in (None, 443) or httpx_url.port not in (None, 443):
        raise UpdateError("Niedozwolony numer portu w adresie URL pobierania aktualizacji.")

    host = (parsed.hostname or "").lower()
    httpx_host = (httpx_url.host or "").lower()
    if host != httpx_host or host not in ALLOWED_DOWNLOAD_HOSTS:
        raise UpdateError(
            f"Niedozwolony host pobierania aktualizacji: '{host or '<brak>'}'."
        )
    return url


def parse_sha256sums(text: str, asset_name: str) -> str | None:
    """Extract the lowercase 64-hex SHA-256 digest for asset_name from SHA256SUMS.txt."""
    if not isinstance(text, str) or not isinstance(asset_name, str) or not asset_name.strip():
        return None

    target = asset_name.strip()
    found_digest: str | None = None

    for line in text.lstrip("\ufeff").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _SHA256SUM_LINE_RE.match(stripped)
        if match is None:
            continue

        digest = match.group(1).lower()
        name = match.group(3).strip().replace("\\", "/")
        if name.startswith("./"):
            name = name[2:]
        if name.startswith("dist/"):
            name = name[5:]

        if name == target:
            if found_digest is not None and found_digest != digest:
                return None
            found_digest = digest

    return found_digest


class GitHubReleaseUpdater:
    """Checks GitHub Releases for newer versions and verifies downloads with SHA-256."""

    def __init__(
        self,
        *,
        current_version: str = APP_VERSION,
        github_repo: str | None = None,
        github_token: str | None = None,
        http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
        can_self_update: bool | None = None,
    ) -> None:
        self._current_version = current_version
        self._github_repo = github_repo.strip() if isinstance(github_repo, str) and github_repo.strip() else None
        self._github_token = (
            github_token.strip() if isinstance(github_token, str) and github_token.strip() else None
        )
        self._http_client_factory = http_client_factory
        self._can_self_update = can_self_update

    def _resolve_github_repo(self) -> str:
        return self._github_repo if self._github_repo is not None else get_github_repo()

    def _resolve_github_token(self) -> str | None:
        if self._github_token is not None:
            return self._github_token
        env_token = os.environ.get("IG_UNSAVE_GITHUB_TOKEN", "").strip()
        return env_token or None

    def _resolve_can_self_update(self) -> bool:
        if self._can_self_update is not None:
            return bool(self._can_self_update)
        return is_frozen() and sys.platform == "win32"

    def _create_client(self) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory()
        return httpx.AsyncClient(
            timeout=httpx.Timeout(connect=15.0, read=60.0, write=15.0, pool=15.0),
            follow_redirects=False,
        )

    def _build_headers_for_url(
        self, url: str, *, accept: str | None = None
    ) -> dict[str, str]:
        headers: dict[str, str] = {
            "User-Agent": f"{APP_NAME}/{self._current_version}",
        }
        if accept is not None:
            headers["Accept"] = accept

        token = self._resolve_github_token()
        host = (urlsplit(url).hostname or "").lower()
        if token and host in _AUTH_ALLOWED_HOSTS:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def check_for_update(self) -> UpdateCheckResult:
        """Query GitHub Releases API for the latest stable version; never raises unhandled."""
        can_self_update = self._resolve_can_self_update()
        repo = self._resolve_github_repo()
        if not _GITHUB_REPO_RE.match(repo):
            return UpdateCheckResult(
                status=UpdateStatus.ERROR,
                current_version=self._current_version,
                can_self_update=can_self_update,
                error=f"Nieprawidłowa nazwa repozytorium GitHub: '{repo}'.",
            )

        api_url = f"https://api.github.com/repos/{repo}/releases/latest"
        headers = self._build_headers_for_url(
            api_url, accept="application/vnd.github+json"
        )

        try:
            async with self._create_client() as client:
                response = await client.get(
                    api_url, headers=headers, follow_redirects=False
                )
        except httpx.TimeoutException:
            return UpdateCheckResult(
                status=UpdateStatus.ERROR,
                current_version=self._current_version,
                can_self_update=can_self_update,
                error="Przekroczono czas oczekiwania podczas sprawdzania aktualizacji na GitHubie.",
            )
        except httpx.HTTPError:
            return UpdateCheckResult(
                status=UpdateStatus.ERROR,
                current_version=self._current_version,
                can_self_update=can_self_update,
                error="Nie udało się połączyć z GitHubem, aby sprawdzić aktualizacje.",
            )

        if response.status_code == 404:
            return UpdateCheckResult(
                status=UpdateStatus.ERROR,
                current_version=self._current_version,
                can_self_update=can_self_update,
                error="Nie znaleziono opublikowanego wydania w repozytorium GitHub.",
            )
        if response.status_code == 403:
            remaining = response.headers.get("X-RateLimit-Remaining")
            if remaining == "0":
                err_msg = "Przekroczono limit zapytań GitHub API. Spróbuj ponownie później."
            else:
                err_msg = "Brak dostępu do wydań repozytorium GitHub (HTTP 403)."
            return UpdateCheckResult(
                status=UpdateStatus.ERROR,
                current_version=self._current_version,
                can_self_update=can_self_update,
                error=err_msg,
            )
        if response.status_code == 401:
            return UpdateCheckResult(
                status=UpdateStatus.ERROR,
                current_version=self._current_version,
                can_self_update=can_self_update,
                error="Nieprawidłowy token dostępu GitHub (HTTP 401).",
            )
        if response.status_code != 200:
            return UpdateCheckResult(
                status=UpdateStatus.ERROR,
                current_version=self._current_version,
                can_self_update=can_self_update,
                error=(
                    f"Serwer GitHub zwrócił błąd HTTP {response.status_code} "
                    "podczas sprawdzania aktualizacji."
                ),
            )

        try:
            payload = response.json()
        except ValueError:
            return UpdateCheckResult(
                status=UpdateStatus.ERROR,
                current_version=self._current_version,
                can_self_update=can_self_update,
                error="Otrzymano nieprawidłową odpowiedź JSON z GitHub API.",
            )

        if not isinstance(payload, dict):
            return UpdateCheckResult(
                status=UpdateStatus.ERROR,
                current_version=self._current_version,
                can_self_update=can_self_update,
                error="Otrzymano nieprawidłowy format odpowiedzi z GitHub API.",
            )

        if payload.get("draft") or payload.get("prerelease"):
            return UpdateCheckResult(
                status=UpdateStatus.UP_TO_DATE,
                current_version=self._current_version,
                can_self_update=can_self_update,
            )

        tag_name = payload.get("tag_name")
        if not isinstance(tag_name, str) or not tag_name.strip():
            return UpdateCheckResult(
                status=UpdateStatus.ERROR,
                current_version=self._current_version,
                can_self_update=can_self_update,
                error="Najnowsze wydanie GitHub nie zawiera numeru wersji.",
            )

        try:
            latest_tuple = parse_semver(tag_name)
            newer = is_newer_version(self._current_version, tag_name)
        except ValueError:
            return UpdateCheckResult(
                status=UpdateStatus.ERROR,
                current_version=self._current_version,
                can_self_update=can_self_update,
                error=f"Nieprawidłowy format wersji w wydaniu GitHub: '{tag_name}'.",
            )

        latest_version = ".".join(str(part) for part in latest_tuple)
        release_url = (
            payload.get("html_url") if isinstance(payload.get("html_url"), str) else None
        )
        release_notes = (
            payload.get("body") if isinstance(payload.get("body"), str) else None
        )

        if not newer:
            return UpdateCheckResult(
                status=UpdateStatus.UP_TO_DATE,
                current_version=self._current_version,
                latest_version=latest_version,
                release_url=release_url,
                release_notes=release_notes,
                can_self_update=can_self_update,
            )

        assets = payload.get("assets")
        exe_asset: dict | None = None
        checksum_asset: dict | None = None
        if isinstance(assets, list):
            for asset in assets:
                if not isinstance(asset, dict):
                    continue
                name = asset.get("name")
                if name == RELEASE_ASSET_NAME and exe_asset is None:
                    exe_asset = asset
                elif name == CHECKSUM_ASSET_NAME and checksum_asset is None:
                    checksum_asset = asset

        asset_name: str | None = None
        asset_size: int | None = None
        download_url: str | None = None
        if exe_asset is not None:
            asset_name = RELEASE_ASSET_NAME
            raw_size = exe_asset.get("size")
            if isinstance(raw_size, int) and not isinstance(raw_size, bool):
                asset_size = raw_size
            raw_url = exe_asset.get("browser_download_url")
            if isinstance(raw_url, str) and raw_url.strip():
                download_url = raw_url.strip()

        checksum_url: str | None = None
        if checksum_asset is not None:
            raw_checksum_url = checksum_asset.get("browser_download_url")
            if isinstance(raw_checksum_url, str) and raw_checksum_url.strip():
                checksum_url = raw_checksum_url.strip()

        return UpdateCheckResult(
            status=UpdateStatus.UPDATE_AVAILABLE,
            current_version=self._current_version,
            latest_version=latest_version,
            release_url=release_url,
            release_notes=release_notes,
            asset_name=asset_name,
            asset_size=asset_size,
            download_url=download_url,
            checksum_url=checksum_url,
            can_self_update=can_self_update and bool(download_url and checksum_url),
        )

    @asynccontextmanager
    async def _stream_verified_get(
        self,
        client: httpx.AsyncClient,
        initial_url: str,
        *,
        max_redirects: int = _MAX_REDIRECTS,
    ) -> AsyncIterator[httpx.Response]:
        current_url = validate_download_url(initial_url)

        for hop in range(max_redirects + 1):
            headers = self._build_headers_for_url(current_url)
            stream_ctx = client.stream(
                "GET", current_url, headers=headers, follow_redirects=False
            )
            try:
                response = await stream_ctx.__aenter__()
            except httpx.HTTPError as exc:
                raise UpdateError(
                    f"Błąd połączenia podczas pobierania aktualizacji: {exc}"
                ) from exc

            if response.status_code in _REDIRECT_STATUS_CODES:
                location = response.headers.get("location")
                await stream_ctx.__aexit__(None, None, None)
                if hop >= max_redirects:
                    raise UpdateError(
                        "Przekroczono maksymalną liczbę przekierowań podczas pobierania aktualizacji."
                    )
                if not location or not location.strip():
                    raise UpdateError(
                        "Serwer zwrócił przekierowanie bez docelowego adresu URL."
                    )
                next_url = urljoin(current_url, location.strip())
                current_url = validate_download_url(next_url)
                continue

            if response.status_code != 200:
                status_code = response.status_code
                await stream_ctx.__aexit__(None, None, None)
                raise UpdateError(
                    f"Pobieranie pliku aktualizacji nie powiodło się (HTTP {status_code})."
                )

            try:
                yield response
            finally:
                await stream_ctx.__aexit__(None, None, None)
            return

        raise UpdateError(
            "Przekroczono maksymalną liczbę przekierowań podczas pobierania aktualizacji."
        )

    async def _fetch_checksum_text(
        self, client: httpx.AsyncClient, checksum_url: str
    ) -> str:
        chunks: list[bytes] = []
        total_bytes = 0
        try:
            async with self._stream_verified_get(client, checksum_url) as response:
                async for chunk in response.aiter_bytes(chunk_size=16_384):
                    if not chunk:
                        continue
                    total_bytes += len(chunk)
                    if total_bytes > _MAX_CHECKSUM_BYTES:
                        raise UpdateError(
                            f"Plik sum kontrolnych {CHECKSUM_ASSET_NAME} przekracza dopuszczalny rozmiar."
                        )
                    chunks.append(chunk)
        except UpdateError:
            raise
        except httpx.HTTPError as exc:
            raise UpdateError(
                f"Nie udało się pobrać pliku sum kontrolnych {CHECKSUM_ASSET_NAME}: {exc}"
            ) from exc

        try:
            return b"".join(chunks).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise UpdateError(
                f"Plik sum kontrolnych {CHECKSUM_ASSET_NAME} ma nieprawidłowe kodowanie."
            ) from exc

    async def download_and_verify_update(
        self, check: UpdateCheckResult, dest_dir: Path
    ) -> Path:
        """Download release binary + SHA256SUMS.txt over verified GitHub HTTPS and verify SHA-256."""
        asset_name = (check.asset_name or RELEASE_ASSET_NAME).strip()
        if (
            not asset_name
            or asset_name in {".", ".."}
            or "/" in asset_name
            or "\\" in asset_name
            or Path(asset_name).name != asset_name
        ):
            raise UpdateError("Nieprawidłowa nazwa pliku aktualizacji.")

        if not check.download_url:
            raise UpdateError("Brak adresu URL pliku aktualizacji.")
        if not check.checksum_url:
            raise UpdateError(
                f"Brak adresu URL pliku sum kontrolnych {CHECKSUM_ASSET_NAME}."
            )

        download_url = validate_download_url(check.download_url)
        checksum_url = validate_download_url(check.checksum_url)

        dest_path = Path(dest_dir)
        final_path = dest_path / asset_name
        part_path = dest_path / f"{asset_name}.part"

        async with self._create_client() as client:
            checksum_text = await self._fetch_checksum_text(client, checksum_url)
            expected_sha256 = parse_sha256sums(checksum_text, asset_name)
            if expected_sha256 is None:
                raise UpdateError(
                    f"Nie znaleziono prawidłowej sumy kontrolnej SHA-256 dla pliku {asset_name}."
                )

            hasher = hashlib.sha256()
            try:
                async with self._stream_verified_get(client, download_url) as response:
                    dest_path.mkdir(parents=True, exist_ok=True)
                    with part_path.open("wb") as fh:
                        async for chunk in response.aiter_bytes(
                            chunk_size=_DOWNLOAD_CHUNK_SIZE
                        ):
                            if not chunk:
                                continue
                            hasher.update(chunk)
                            fh.write(chunk)
            except UpdateError:
                part_path.unlink(missing_ok=True)
                raise
            except httpx.HTTPError as exc:
                part_path.unlink(missing_ok=True)
                raise UpdateError(
                    f"Błąd sieci podczas pobierania pliku aktualizacji: {exc}"
                ) from exc
            except OSError as exc:
                part_path.unlink(missing_ok=True)
                raise UpdateError(
                    f"Nie udało się zapisać pliku aktualizacji na dysku: {exc}"
                ) from exc
            except BaseException:
                part_path.unlink(missing_ok=True)
                raise

        actual_sha256 = hasher.hexdigest().lower()
        if not hmac.compare_digest(actual_sha256, expected_sha256):
            part_path.unlink(missing_ok=True)
            raise UpdateError(
                f"Niezgodność sumy kontrolnej SHA-256 dla pliku {asset_name}. "
                "Pobrany plik został usunięty ze względów bezpieczeństwa."
            )

        try:
            part_path.replace(final_path)
        except OSError as exc:
            part_path.unlink(missing_ok=True)
            raise UpdateError(
                f"Nie udało się zapisać zweryfikowanego pliku aktualizacji: {exc}"
            ) from exc

        return final_path
