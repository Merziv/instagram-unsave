"""Save the photos and videos of a post to the user's Downloads folder."""

from __future__ import annotations

import re
from pathlib import Path

from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from backend.app.instagram_client import is_media_link
from backend.app.models import MediaFile, MediaKind, PostDownload, SavedItemRecord

_VIDEO_SUFFIX = ".mp4"
_IMAGE_SUFFIXES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/avif": ".avif",
}


class LinkExpiredError(Exception):
    """The scan has no working link to the file any more."""


class DownloadError(Exception):
    """The image server did not send the file."""


def _files_of(
    item: SavedItemRecord, only: int | None = None
) -> tuple[list[tuple[str, str, bool]], bool]:
    """Return (file name without suffix, link, is video) for each file, and if no file lacks its link.

    *only* is the number of a single wanted photo or video, counted from 1.
    """
    # The code comes from Instagram's answer and becomes a file name.
    if not re.fullmatch(r"[\w-]+", item.code):
        raise DownloadError("Nie udało się pobrać posta: jego kod nie nadaje się na nazwę pliku.")
    # The preview and the cover get their own names, so that a later download of the real file is not skipped.
    if not item.media and item.kind != MediaKind.REEL:
        link = item.thumbnail_url
        return ([(f"{item.code}_podglad", link, False)] if link and is_media_link(link) else []), False
    slides = item.media or [MediaFile(image=item.thumbnail_url, is_video=True)]
    files: list[tuple[str, str, bool]] = []
    complete = bool(item.media)
    for number, slide in enumerate(slides, start=1):
        if only not in (None, number):
            continue
        name = item.code if len(slides) == 1 else f"{item.code}_{number}"
        link = slide.video if slide.is_video else slide.image
        if link and is_media_link(link):
            files.append((name, link, slide.is_video))
            continue
        complete = False
        if slide.is_video and slide.image and is_media_link(slide.image):
            files.append((f"{name}_okladka", slide.image, False))
    return files, complete


def _saved_file(folder: Path, name: str, is_video: bool) -> Path | None:
    suffixes = (_VIDEO_SUFFIX,) if is_video else _IMAGE_SUFFIXES.values()
    paths = (folder / f"{name}{suffix}" for suffix in suffixes)
    return next((path for path in paths if path.exists()), None)


def find_download(item: SavedItemRecord, folder: Path, number: int) -> Path | None:
    """Return the saved file of one photo or video of the post, counted from 1."""
    files, _complete = _files_of(item, number)
    return next((_saved_file(folder, name, is_video) for name, _link, is_video in files), None)


async def _fetch(http: AsyncSession, link: str, is_video: bool, part: Path) -> str:
    """Write one file to *part* and return the suffix it should get."""
    try:
        async with http.stream("GET", link) as response:
            if response.status_code in (403, 404, 410):
                raise LinkExpiredError("Link do pliku wygasł. Odśwież go w galerii.")
            content_type = str(response.headers.get("content-type") or "").split(";")[0].strip()
            wanted = "video/" if is_video else "image/"
            if response.status_code != 200 or not content_type.startswith(wanted):
                raise DownloadError(
                    "Nie udało się pobrać pliku: serwer odpowiedział "
                    f"HTTP {response.status_code}, {content_type or 'bez typu'}."
                )
            with part.open("wb") as out:
                async for chunk in response.aiter_content():
                    out.write(chunk)
    except RequestException as exc:
        raise DownloadError(f"Nie udało się pobrać pliku: {exc}") from exc
    return _VIDEO_SUFFIX if is_video else _IMAGE_SUFFIXES.get(content_type, ".jpg")


async def download_post(
    item: SavedItemRecord, folder: Path, only: int | None = None
) -> PostDownload:
    """Save the files of the post, or the *only* one wanted, that are not in *folder* yet."""
    files, complete = _files_of(item, only)
    if not files:
        raise LinkExpiredError("Brak linków do plików tego posta. Odśwież je w galerii.")

    folder.mkdir(parents=True, exist_ok=True)
    result = PostDownload(folder=str(folder), complete=complete)
    # No cookies and no redirects: the links are signed, and only Instagram's servers are allowed.
    async with AsyncSession(allow_redirects=False, timeout=30) as http:
        for name, link, is_video in files:
            if _saved_file(folder, name, is_video):
                result.skipped += 1
                continue
            part = folder / f"{name}.part"
            try:
                suffix = await _fetch(http, link, is_video, part)
                part.replace(folder / f"{name}{suffix}")
            finally:
                part.unlink(missing_ok=True)
            result.saved += 1
    return result
