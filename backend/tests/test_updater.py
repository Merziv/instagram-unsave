"""Tests for GitHub Release update checker and SHA-256 verified downloader."""

from __future__ import annotations

import hashlib
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from backend.app.models import UpdateApplyResult, UpdateCheckResult, UpdateStatus
from backend.app.updater import (
    ALLOWED_DOWNLOAD_HOSTS,
    GitHubReleaseUpdater,
    UpdateError,
    is_newer_version,
    parse_semver,
    parse_sha256sums,
    validate_download_url,
)
from backend.app.version import CHECKSUM_ASSET_NAME, RELEASE_ASSET_NAME


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _client_factory_from_handler(handler):
    def _factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    return _factory


def _sample_release_payload(
    *,
    tag_name: str = "v0.2.0",
    draft: bool = False,
    prerelease: bool = False,
    html_url: str = "https://github.com/Merziv/instagram-unsave/releases/tag/v0.2.0",
    body: str = "Bug fixes and improvements.",
    include_exe: bool = True,
    include_checksum: bool = True,
    exe_url: str | None = None,
    checksum_url: str | None = None,
    exe_size: int = 12_345_678,
) -> dict:
    assets: list[dict] = []
    if include_exe:
        assets.append(
            {
                "name": RELEASE_ASSET_NAME,
                "size": exe_size,
                "browser_download_url": exe_url
                or f"https://github.com/Merziv/instagram-unsave/releases/download/{tag_name}/{RELEASE_ASSET_NAME}",
            }
        )
    if include_checksum:
        assets.append(
            {
                "name": CHECKSUM_ASSET_NAME,
                "size": 128,
                "browser_download_url": checksum_url
                or f"https://github.com/Merziv/instagram-unsave/releases/download/{tag_name}/{CHECKSUM_ASSET_NAME}",
            }
        )
    return {
        "tag_name": tag_name,
        "draft": draft,
        "prerelease": prerelease,
        "html_url": html_url,
        "body": body,
        "assets": assets,
    }


# ---------------------------------------------------------------------------
# 1. SemVer parsing & comparison + model contracts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.1.0", (0, 1, 0)),
        ("v1.2.3", (1, 2, 3)),
        ("V2.10.0", (2, 10, 0)),
        (" 0.12.34 ", (0, 12, 34)),
    ],
)
def test_parse_semver_valid(raw: str, expected: tuple[int, int, int]) -> None:
    assert parse_semver(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "1.2",
        "1.2.3.4",
        "v1.2.3-rc1",
        "1.2.3-beta.1",
        "1.2.3+build.42",
        "vv1.2.3",
        "nightly",
        "-1.0.0",
        "1.a.0",
    ],
)
def test_parse_semver_rejects_prerelease_and_invalid(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_semver(raw)


def test_is_newer_version_comparison() -> None:
    assert is_newer_version("0.1.0", "0.2.0") is True
    assert is_newer_version("0.1.0", "v0.1.1") is True
    assert is_newer_version("0.9.0", "0.10.0") is True
    assert is_newer_version("0.9.9", "V1.0.0") is True
    assert is_newer_version("0.1.0", "0.1.0") is False
    assert is_newer_version("0.2.0", "0.1.9") is False
    assert is_newer_version("1.0.0", "v0.99.99") is False


def test_update_apply_result_model_validation() -> None:
    updating = UpdateApplyResult(
        status="updating",
        target_version="0.2.0",
        message="Trwa instalacja aktualizacji.",
    )
    assert updating.status == "updating"
    assert updating.release_url is None

    manual = UpdateApplyResult(
        status="manual_required",
        target_version="0.2.0",
        message="Pobierz aktualizację ręcznie.",
        release_url="https://github.com/Merziv/instagram-unsave/releases/tag/v0.2.0",
    )
    assert manual.status == "manual_required"

    with pytest.raises(ValidationError):
        UpdateApplyResult(
            status="invalid_status",  # type: ignore[arg-type]
            target_version="0.2.0",
            message="bad",
        )


# ---------------------------------------------------------------------------
# 2. Checksum parser & URL allowlist unit tests
# ---------------------------------------------------------------------------


def test_parse_sha256sums_formats_and_normalization() -> None:
    digest_upper = _sha256_hex(b"hello-world").upper()
    digest_lower = digest_upper.lower()
    other_digest = _sha256_hex(b"other-file")

    # Standard two-space format
    assert (
        parse_sha256sums(f"{digest_upper}  InstagramUnsave.exe\n", "InstagramUnsave.exe")
        == digest_lower
    )
    # Binary asterisk format
    assert (
        parse_sha256sums(f"{digest_lower} *InstagramUnsave.exe\r\n", "InstagramUnsave.exe")
        == digest_lower
    )
    # ./ prefix and dist/ prefix and Windows backslashes + UTF-8 BOM + comments
    text_with_prefixes = (
        f"\ufeff# Release checksums\r\n"
        f"{other_digest}  notes.txt\r\n"
        f"{digest_upper}  ./InstagramUnsave.exe\r\n"
    )
    assert parse_sha256sums(text_with_prefixes, "InstagramUnsave.exe") == digest_lower
    assert (
        parse_sha256sums(f"{digest_upper}  dist/InstagramUnsave.exe\n", "InstagramUnsave.exe")
        == digest_lower
    )
    assert (
        parse_sha256sums(f"{digest_upper} *./dist/InstagramUnsave.exe\n", "InstagramUnsave.exe")
        == digest_lower
    )
    assert (
        parse_sha256sums(f"{digest_upper}  dist\\InstagramUnsave.exe\n", "InstagramUnsave.exe")
        == digest_lower
    )
    assert (
        parse_sha256sums(f"{digest_upper}  .\\InstagramUnsave.exe\n", "InstagramUnsave.exe")
        == digest_lower
    )

    # Non-matching names, invalid digest lengths, or unrelated subdirectories return None
    assert parse_sha256sums(f"{other_digest}  OtherApp.exe\n", "InstagramUnsave.exe") is None
    assert (
        parse_sha256sums(f"{digest_lower}  other/InstagramUnsave.exe\n", "InstagramUnsave.exe")
        is None
    )
    assert (
        parse_sha256sums(f"{digest_lower}  FakeInstagramUnsave.exe\n", "InstagramUnsave.exe")
        is None
    )
    assert parse_sha256sums("deadbeef  InstagramUnsave.exe\n", "InstagramUnsave.exe") is None

    # Conflicting duplicate entries for the same asset return None
    conflicting = (
        f"{digest_lower}  InstagramUnsave.exe\n"
        f"{other_digest}  InstagramUnsave.exe\n"
    )
    assert parse_sha256sums(conflicting, "InstagramUnsave.exe") is None


def test_validate_download_url_allowlist() -> None:
    assert ALLOWED_DOWNLOAD_HOSTS == frozenset(
        {
            "github.com",
            "objects.githubusercontent.com",
            "release-assets.githubusercontent.com",
        }
    )

    valid_urls = [
        "https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/InstagramUnsave.exe",
        "https://GITHUB.COM/Merziv/instagram-unsave/releases/download/v0.2.0/SHA256SUMS.txt",
        "https://objects.githubusercontent.com/github-production-release-asset/123?sig=abc",
        "https://release-assets.githubusercontent.com/github-production-release-asset/456",
    ]
    for url in valid_urls:
        assert validate_download_url(url) == url

    invalid_urls = [
        "",
        "   ",
        "http://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/InstagramUnsave.exe",
        "http://objects.githubusercontent.com/asset",
        "https://evil.example/InstagramUnsave.exe",
        "https://github.com.evil.example/InstagramUnsave.exe",
        "https://sub.github.com/InstagramUnsave.exe",
        "https://api.github.com/repos/Merziv/instagram-unsave/releases/latest",
        "https://user:pass@github.com/Merziv/instagram-unsave/releases/download/v0.2.0/InstagramUnsave.exe",
        "https://github.com:8443/Merziv/instagram-unsave/releases/download/v0.2.0/InstagramUnsave.exe",
        "https://github.com\\@evil.example/InstagramUnsave.exe",
        "ftp://github.com/InstagramUnsave.exe",
        "file:///C:/Windows/System32/calc.exe",
    ]
    for bad_url in invalid_urls:
        with pytest.raises(UpdateError):
            validate_download_url(bad_url)


# ---------------------------------------------------------------------------
# 3. check_for_update: happy paths, draft/prerelease, errors, env overrides
# ---------------------------------------------------------------------------


async def test_check_for_update_available_and_headers(monkeypatch) -> None:
    monkeypatch.setenv("IG_UNSAVE_GITHUB_REPO", "CustomOwner/custom-repo")
    monkeypatch.setenv("IG_UNSAVE_GITHUB_TOKEN", "ghp_env_secret")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")

    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        assert str(request.url) == "https://api.github.com/repos/CustomOwner/custom-repo/releases/latest"
        return httpx.Response(
            200,
            json=_sample_release_payload(tag_name="v0.2.0", body="Nowe funkcje", exe_size=555_000),
        )

    updater = GitHubReleaseUpdater(
        current_version="0.1.0",
        http_client_factory=_client_factory_from_handler(handler),
    )
    result = await updater.check_for_update()

    assert len(seen_requests) == 1
    req = seen_requests[0]
    assert req.headers["accept"] == "application/vnd.github+json"
    assert req.headers["user-agent"] == "InstagramUnsave/0.1.0"
    assert req.headers["authorization"] == "Bearer ghp_env_secret"

    assert result.status == UpdateStatus.UPDATE_AVAILABLE
    assert result.current_version == "0.1.0"
    assert result.latest_version == "0.2.0"
    assert result.release_url == "https://github.com/Merziv/instagram-unsave/releases/tag/v0.2.0"
    assert result.release_notes == "Nowe funkcje"
    assert result.asset_name == RELEASE_ASSET_NAME
    assert result.asset_size == 555_000
    assert result.download_url == (
        "https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/InstagramUnsave.exe"
    )
    assert result.checksum_url == (
        "https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/SHA256SUMS.txt"
    )
    assert result.can_self_update is True
    assert result.error is None

    # Frozen on non-Windows must disable can_self_update by default
    monkeypatch.setattr(sys, "platform", "linux")
    linux_result = await updater.check_for_update()
    assert linux_result.status == UpdateStatus.UPDATE_AVAILABLE
    assert linux_result.can_self_update is False


async def test_check_for_update_up_to_date_and_missing_assets(monkeypatch) -> None:
    monkeypatch.delenv("IG_UNSAVE_GITHUB_REPO", raising=False)
    monkeypatch.delenv("IG_UNSAVE_GITHUB_TOKEN", raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)

    seen_auth: list[str | None] = []

    def up_to_date_handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization"))
        return httpx.Response(200, json=_sample_release_payload(tag_name="v0.1.0"))

    updater = GitHubReleaseUpdater(
        current_version="0.1.0",
        http_client_factory=_client_factory_from_handler(up_to_date_handler),
    )
    result = await updater.check_for_update()
    assert seen_auth == [None]
    assert result.status == UpdateStatus.UP_TO_DATE
    assert result.current_version == "0.1.0"
    assert result.latest_version == "0.1.0"
    assert result.can_self_update is False
    assert result.error is None

    # Newer release without SHA256SUMS.txt cannot self-update even on frozen Windows
    def missing_checksum_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_sample_release_payload(tag_name="v0.3.0", include_checksum=False),
        )

    updater_frozen = GitHubReleaseUpdater(
        current_version="0.1.0",
        can_self_update=True,
        http_client_factory=_client_factory_from_handler(missing_checksum_handler),
    )
    missing_result = await updater_frozen.check_for_update()
    assert missing_result.status == UpdateStatus.UPDATE_AVAILABLE
    assert missing_result.latest_version == "0.3.0"
    assert missing_result.download_url is not None
    assert missing_result.checksum_url is None
    assert missing_result.can_self_update is False


@pytest.mark.parametrize(
    ("payload_kwargs"),
    [
        {"tag_name": "v0.9.0", "draft": True},
        {"tag_name": "v0.9.0-rc1", "prerelease": True},
        {"tag_name": "v0.9.0", "prerelease": True},
    ],
)
async def test_check_for_update_ignores_draft_and_prerelease(payload_kwargs: dict) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_sample_release_payload(**payload_kwargs))

    updater = GitHubReleaseUpdater(
        current_version="0.1.0",
        http_client_factory=_client_factory_from_handler(handler),
    )
    result = await updater.check_for_update()

    assert result.status == UpdateStatus.UP_TO_DATE
    assert result.current_version == "0.1.0"
    assert result.error is None


@pytest.mark.parametrize(
    ("status_code", "headers"),
    [
        (404, {}),
        (403, {"X-RateLimit-Remaining": "0"}),
        (403, {}),
        (500, {}),
        (503, {}),
    ],
)
async def test_check_for_update_http_errors_return_error_result(
    status_code: int, headers: dict[str, str]
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, headers=headers, json={"message": "error"})

    updater = GitHubReleaseUpdater(
        current_version="0.1.0",
        http_client_factory=_client_factory_from_handler(handler),
    )
    result = await updater.check_for_update()

    assert result.status == UpdateStatus.ERROR
    assert result.current_version == "0.1.0"
    assert result.error is not None and len(result.error.strip()) > 0


async def test_check_for_update_offline_and_timeout_never_raise() -> None:
    def connect_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("No internet", request=request)

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Timed out", request=request)

    offline_updater = GitHubReleaseUpdater(
        current_version="0.1.0",
        http_client_factory=_client_factory_from_handler(connect_error_handler),
    )
    offline_result = await offline_updater.check_for_update()
    assert offline_result.status == UpdateStatus.ERROR
    assert offline_result.current_version == "0.1.0"
    assert offline_result.error

    timeout_updater = GitHubReleaseUpdater(
        current_version="0.1.0",
        http_client_factory=_client_factory_from_handler(timeout_handler),
    )
    timeout_result = await timeout_updater.check_for_update()
    assert timeout_result.status == UpdateStatus.ERROR
    assert timeout_result.error


# ---------------------------------------------------------------------------
# 4. Valid SHA-256 download + verified redirects + auth token scoping
# ---------------------------------------------------------------------------


async def test_download_and_verify_update_follows_github_redirect_and_strips_token(
    tmp_path: Path,
) -> None:
    exe_bytes = b"MZ" + b"verified-installer-payload" * 2048
    exe_sha = _sha256_hex(exe_bytes)
    checksums_text = f"{exe_sha.upper()}  dist/{RELEASE_ASSET_NAME}\n"

    exe_initial_url = (
        f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{RELEASE_ASSET_NAME}"
    )
    exe_cdn_url = (
        "https://objects.githubusercontent.com/github-production-release-asset-1/exe?sig=ok"
    )
    checksum_initial_url = (
        f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{CHECKSUM_ASSET_NAME}"
    )
    checksum_cdn_url = (
        "https://release-assets.githubusercontent.com/github-production-release-asset-1/sums"
    )

    recorded: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        recorded.append((url, request.headers.get("authorization")))
        if url == checksum_initial_url:
            return httpx.Response(302, headers={"Location": checksum_cdn_url})
        if url == checksum_cdn_url:
            return httpx.Response(200, text=checksums_text)
        if url == exe_initial_url:
            return httpx.Response(302, headers={"Location": exe_cdn_url})
        if url == exe_cdn_url:
            return httpx.Response(200, content=exe_bytes)
        raise AssertionError(f"Unexpected URL requested: {url}")

    check = UpdateCheckResult(
        status=UpdateStatus.UPDATE_AVAILABLE,
        current_version="0.1.0",
        latest_version="0.2.0",
        asset_name=RELEASE_ASSET_NAME,
        asset_size=len(exe_bytes),
        download_url=exe_initial_url,
        checksum_url=checksum_initial_url,
        can_self_update=True,
    )

    updater = GitHubReleaseUpdater(
        current_version="0.1.0",
        github_token="ghp_private_repo_token",
        http_client_factory=_client_factory_from_handler(handler),
    )

    dest_dir = tmp_path / "updates"
    verified_path = await updater.download_and_verify_update(check, dest_dir)

    assert verified_path == dest_dir / RELEASE_ASSET_NAME
    assert verified_path.read_bytes() == exe_bytes
    # No .part leftover
    assert list(dest_dir.iterdir()) == [verified_path]

    # Authorization header must ONLY be sent to github.com, NEVER forwarded to CDN hosts
    auth_by_url = dict(recorded)
    assert auth_by_url[checksum_initial_url] == "Bearer ghp_private_repo_token"
    assert auth_by_url[checksum_cdn_url] is None
    assert auth_by_url[exe_initial_url] == "Bearer ghp_private_repo_token"
    assert auth_by_url[exe_cdn_url] is None


# ---------------------------------------------------------------------------
# 5. Review Focus #1: Tampered, truncated, or missing-checksum asset cleanup
# ---------------------------------------------------------------------------


async def test_download_rejects_tampered_and_truncated_assets_and_deletes_file(
    tmp_path: Path,
) -> None:
    expected_bytes = b"MZ" + b"authentic-binary-content" * 512
    expected_sha = _sha256_hex(expected_bytes)
    checksums_text = f"{expected_sha}  {RELEASE_ASSET_NAME}\n"

    exe_url = (
        f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{RELEASE_ASSET_NAME}"
    )
    sums_url = (
        f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{CHECKSUM_ASSET_NAME}"
    )

    check = UpdateCheckResult(
        status=UpdateStatus.UPDATE_AVAILABLE,
        current_version="0.1.0",
        latest_version="0.2.0",
        asset_name=RELEASE_ASSET_NAME,
        download_url=exe_url,
        checksum_url=sums_url,
        can_self_update=True,
    )

    # Case A: Tampered payload
    tampered_dir = tmp_path / "tampered"

    def tampered_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == sums_url:
            return httpx.Response(200, text=checksums_text)
        return httpx.Response(200, content=expected_bytes[:-1] + b"\x00")

    updater_tampered = GitHubReleaseUpdater(
        http_client_factory=_client_factory_from_handler(tampered_handler)
    )
    with pytest.raises(UpdateError):
        await updater_tampered.download_and_verify_update(check, tampered_dir)

    assert not (tampered_dir / RELEASE_ASSET_NAME).exists()
    assert not (tampered_dir / f"{RELEASE_ASSET_NAME}.part").exists()
    assert list(tampered_dir.iterdir()) == []

    # Case B: Truncated payload
    truncated_dir = tmp_path / "truncated"

    def truncated_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == sums_url:
            return httpx.Response(200, text=checksums_text)
        return httpx.Response(200, content=expected_bytes[:64])

    updater_truncated = GitHubReleaseUpdater(
        http_client_factory=_client_factory_from_handler(truncated_handler)
    )
    with pytest.raises(UpdateError):
        await updater_truncated.download_and_verify_update(check, truncated_dir)

    assert not (truncated_dir / RELEASE_ASSET_NAME).exists()
    assert not (truncated_dir / f"{RELEASE_ASSET_NAME}.part").exists()
    assert list(truncated_dir.iterdir()) == []

    # Case C: Missing entry in SHA256SUMS.txt
    missing_entry_dir = tmp_path / "missing_entry"
    exe_requested = False

    def missing_entry_handler(request: httpx.Request) -> httpx.Response:
        nonlocal exe_requested
        if str(request.url) == sums_url:
            return httpx.Response(200, text=f"{expected_sha}  SomeOtherFile.zip\n")
        exe_requested = True
        return httpx.Response(200, content=expected_bytes)

    updater_missing = GitHubReleaseUpdater(
        http_client_factory=_client_factory_from_handler(missing_entry_handler)
    )
    with pytest.raises(UpdateError):
        await updater_missing.download_and_verify_update(check, missing_entry_dir)

    assert exe_requested is False
    assert not (missing_entry_dir / RELEASE_ASSET_NAME).exists()
    assert not (missing_entry_dir / f"{RELEASE_ASSET_NAME}.part").exists()

    # Case D: Existing staged file must remain untouched if a new download fails checksum
    existing_dir = tmp_path / "preserve_existing"
    existing_dir.mkdir()
    existing_file = existing_dir / RELEASE_ASSET_NAME
    existing_file.write_bytes(b"previous-good-exe")

    with pytest.raises(UpdateError):
        await updater_tampered.download_and_verify_update(check, existing_dir)

    assert existing_file.read_bytes() == b"previous-good-exe"
    assert not (existing_dir / f"{RELEASE_ASSET_NAME}.part").exists()


async def test_download_cleans_part_file_on_midstream_network_error(tmp_path: Path) -> None:
    expected_sha = _sha256_hex(b"full-binary-that-never-finishes")
    sums_text = f"{expected_sha}  {RELEASE_ASSET_NAME}\n"
    exe_url = (
        f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{RELEASE_ASSET_NAME}"
    )
    sums_url = (
        f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{CHECKSUM_ASSET_NAME}"
    )

    class _FailingStream(httpx.AsyncByteStream):
        def __init__(self, request: httpx.Request) -> None:
            self._request = request

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"MZ-partial-bytes-written-to-disk"
            raise httpx.ReadError("Connection reset mid-download", request=self._request)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == sums_url:
            return httpx.Response(200, text=sums_text)
        return httpx.Response(200, stream=_FailingStream(request))

    check = UpdateCheckResult(
        status=UpdateStatus.UPDATE_AVAILABLE,
        current_version="0.1.0",
        latest_version="0.2.0",
        asset_name=RELEASE_ASSET_NAME,
        download_url=exe_url,
        checksum_url=sums_url,
    )
    updater = GitHubReleaseUpdater(http_client_factory=_client_factory_from_handler(handler))
    dest_dir = tmp_path / "midstream"

    with pytest.raises(UpdateError):
        await updater.download_and_verify_update(check, dest_dir)

    assert not (dest_dir / RELEASE_ASSET_NAME).exists()
    assert not (dest_dir / f"{RELEASE_ASSET_NAME}.part").exists()
    assert list(dest_dir.iterdir()) == []


async def test_download_rejects_missing_urls_and_path_traversal_asset_name(
    tmp_path: Path,
) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(200, content=b"nope")

    updater = GitHubReleaseUpdater(http_client_factory=_client_factory_from_handler(handler))
    valid_exe = f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{RELEASE_ASSET_NAME}"
    valid_sums = f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{CHECKSUM_ASSET_NAME}"

    bad_checks = [
        UpdateCheckResult(
            status=UpdateStatus.UPDATE_AVAILABLE,
            current_version="0.1.0",
            latest_version="0.2.0",
            asset_name=RELEASE_ASSET_NAME,
            download_url=valid_exe,
            checksum_url=None,
        ),
        UpdateCheckResult(
            status=UpdateStatus.UPDATE_AVAILABLE,
            current_version="0.1.0",
            latest_version="0.2.0",
            asset_name=RELEASE_ASSET_NAME,
            download_url=None,
            checksum_url=valid_sums,
        ),
        UpdateCheckResult(
            status=UpdateStatus.UPDATE_AVAILABLE,
            current_version="0.1.0",
            latest_version="0.2.0",
            asset_name="../escape.exe",
            download_url=valid_exe,
            checksum_url=valid_sums,
        ),
        UpdateCheckResult(
            status=UpdateStatus.UPDATE_AVAILABLE,
            current_version="0.1.0",
            latest_version="0.2.0",
            asset_name="nested\\escape.exe",
            download_url=valid_exe,
            checksum_url=valid_sums,
        ),
    ]

    for bad_check in bad_checks:
        with pytest.raises(UpdateError):
            await updater.download_and_verify_update(bad_check, tmp_path / "bad_meta")

    assert requested == []


# ---------------------------------------------------------------------------
# 6. Review Focus #2: Untrusted URLs, HTTP downgrades, and bad redirects
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("download_url", "checksum_url"),
    [
        (
            "http://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/InstagramUnsave.exe",
            "https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/SHA256SUMS.txt",
        ),
        (
            "https://evil.example/InstagramUnsave.exe",
            "https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/SHA256SUMS.txt",
        ),
        (
            "https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/InstagramUnsave.exe",
            "http://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/SHA256SUMS.txt",
        ),
        (
            "https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/InstagramUnsave.exe",
            "https://evil.example/SHA256SUMS.txt",
        ),
    ],
)
async def test_download_rejects_untrusted_initial_urls_before_any_request(
    tmp_path: Path, download_url: str, checksum_url: str
) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200, content=b"should-never-run")

    check = UpdateCheckResult(
        status=UpdateStatus.UPDATE_AVAILABLE,
        current_version="0.1.0",
        latest_version="0.2.0",
        asset_name=RELEASE_ASSET_NAME,
        download_url=download_url,
        checksum_url=checksum_url,
    )
    updater = GitHubReleaseUpdater(http_client_factory=_client_factory_from_handler(handler))

    with pytest.raises(UpdateError):
        await updater.download_and_verify_update(check, tmp_path / "out")

    assert requested_urls == []


@pytest.mark.parametrize(
    "bad_redirect_target",
    [
        "https://evil.example/InstagramUnsave.exe",
        "http://objects.githubusercontent.com/downgraded-asset",
        "https://objects.githubusercontent.com.evil.example/asset",
        "//evil.example/protocol-relative.exe",
    ],
)
async def test_download_rejects_untrusted_or_downgraded_redirect_before_following(
    tmp_path: Path, bad_redirect_target: str
) -> None:
    payload = b"MZ-test"
    sums_text = f"{_sha256_hex(payload)}  {RELEASE_ASSET_NAME}\n"
    exe_url = (
        f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{RELEASE_ASSET_NAME}"
    )
    sums_url = (
        f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{CHECKSUM_ASSET_NAME}"
    )
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url == sums_url:
            return httpx.Response(200, text=sums_text)
        if url == exe_url:
            return httpx.Response(302, headers={"Location": bad_redirect_target})
        raise AssertionError(f"Should NEVER have followed untrusted redirect to {url}")

    check = UpdateCheckResult(
        status=UpdateStatus.UPDATE_AVAILABLE,
        current_version="0.1.0",
        latest_version="0.2.0",
        asset_name=RELEASE_ASSET_NAME,
        download_url=exe_url,
        checksum_url=sums_url,
    )
    # Also verify client-level follow_redirects=True cannot bypass manual validation!
    updater = GitHubReleaseUpdater(
        http_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=True,
        )
    )

    dest = tmp_path / "bad_redirect"
    with pytest.raises(UpdateError):
        await updater.download_and_verify_update(check, dest)

    assert requested_urls == [sums_url, exe_url]
    assert not (dest / RELEASE_ASSET_NAME).exists()
    assert not (dest / f"{RELEASE_ASSET_NAME}.part").exists()


async def test_download_rejects_untrusted_redirect_on_checksum_url(tmp_path: Path) -> None:
    exe_url = (
        f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{RELEASE_ASSET_NAME}"
    )
    sums_url = (
        f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{CHECKSUM_ASSET_NAME}"
    )
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url == sums_url:
            return httpx.Response(302, headers={"Location": "https://evil.example/SHA256SUMS.txt"})
        raise AssertionError(f"Unexpected request to {url}")

    check = UpdateCheckResult(
        status=UpdateStatus.UPDATE_AVAILABLE,
        current_version="0.1.0",
        latest_version="0.2.0",
        asset_name=RELEASE_ASSET_NAME,
        download_url=exe_url,
        checksum_url=sums_url,
    )
    updater = GitHubReleaseUpdater(http_client_factory=_client_factory_from_handler(handler))

    with pytest.raises(UpdateError):
        await updater.download_and_verify_update(check, tmp_path / "bad_sums_redirect")

    assert requested_urls == [sums_url]


async def test_download_enforces_max_5_redirects(tmp_path: Path) -> None:
    payload = b"MZ-redirect-limit"
    sums_text = f"{_sha256_hex(payload)}  {RELEASE_ASSET_NAME}\n"
    sums_url = (
        f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/{CHECKSUM_ASSET_NAME}"
    )
    hop_urls = [
        f"https://github.com/Merziv/instagram-unsave/releases/download/v0.2.0/hop-{i}"
        for i in range(7)
    ]

    # 5 redirects (hop-0 -> hop-1 -> hop-2 -> hop-3 -> hop-4 -> hop-5=200) succeeds
    def five_hop_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == sums_url:
            return httpx.Response(200, text=sums_text)
        idx = hop_urls.index(url)
        if idx < 5:
            return httpx.Response(302, headers={"Location": hop_urls[idx + 1]})
        return httpx.Response(200, content=payload)

    check = UpdateCheckResult(
        status=UpdateStatus.UPDATE_AVAILABLE,
        current_version="0.1.0",
        latest_version="0.2.0",
        asset_name=RELEASE_ASSET_NAME,
        download_url=hop_urls[0],
        checksum_url=sums_url,
    )
    updater_ok = GitHubReleaseUpdater(
        http_client_factory=_client_factory_from_handler(five_hop_handler)
    )
    result_path = await updater_ok.download_and_verify_update(check, tmp_path / "five_hops")
    assert result_path.read_bytes() == payload

    # 6 redirects fails with UpdateError
    def six_hop_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == sums_url:
            return httpx.Response(200, text=sums_text)
        idx = hop_urls.index(url)
        if idx < 6:
            return httpx.Response(302, headers={"Location": hop_urls[idx + 1]})
        return httpx.Response(200, content=payload)

    updater_too_many = GitHubReleaseUpdater(
        http_client_factory=_client_factory_from_handler(six_hop_handler)
    )
    with pytest.raises(UpdateError):
        await updater_too_many.download_and_verify_update(check, tmp_path / "six_hops")
