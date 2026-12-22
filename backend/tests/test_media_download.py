"""Saving the photos and videos of picked posts, against a real local HTTP server."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app.instagram_client import is_media_link
from backend.app.main import create_app
from backend.app.models import (
    ItemStatus,
    MediaFile,
    MediaKind,
    SafetyPresetName,
    SavedItemRecord,
)

FILES = {
    "/a.jpg": ("image/jpeg", b"photo-a"),
    "/b.webp": ("image/webp", b"photo-b"),
    "/c.mp4": ("video/mp4", b"video-c" * 50_000),
    "/page.jpg": ("text/html", b"<html>sign in</html>"),
}


class _Server(ThreadingHTTPServer):
    seen: list[tuple[str, str | None]]


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def do_GET(self) -> None:
        self.server.seen.append((self.path, self.headers.get("Cookie")))
        if self.path == "/moved.jpg":
            self.send_response(302)
            self.send_header("Location", "/a.jpg")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/cut.mp4":
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"only the start")
            self.close_connection = True
            return
        if self.path not in FILES:
            self.send_error(403)
            return
        kind, body = FILES[self.path]
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        pass


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Server]:
    httpd = _Server(("127.0.0.1", 0), _Handler)
    httpd.seen = []
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}/"
    monkeypatch.setattr("backend.app.media_download.is_media_link", lambda url: url.startswith(base))
    yield httpd
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("IG_UNSAVE_DOWNLOADS_DIR", str(tmp_path / "saved"))
    app = create_app(
        db_path=tmp_path / "runs.db",
        frontend_dist_dir=tmp_path / "no-dist",
        path_opener=lambda path: pytest.fail(f"opened {path}"),
    )
    with TestClient(app) as client:
        yield client


def _run_with(http: TestClient, item: SavedItemRecord) -> str:
    store = http.app.state.store  # type: ignore[attr-defined]
    run_id = store.create_run("creator", SafetyPresetName.CONSERVATIVE, True, "42", review=True)
    store.upsert_saved_item(run_id, item)
    return f"/api/runs/{run_id}/download/{item.media_pk}"


def _item(
    server: _Server, *slides: tuple[str | None, str | None], kind: MediaKind = MediaKind.POST, old: str | None = None
) -> SavedItemRecord:
    def link(name: str | None) -> str | None:
        return f"http://127.0.0.1:{server.server_port}/{name}" if name else None

    return SavedItemRecord(
        media_pk="7",
        code="Ab_c-1",
        kind=kind,
        url="https://www.instagram.com/p/Ab_c-1/",
        status=ItemStatus.DETECTED_NOT_ATTEMPTED,
        thumbnail_url=link(old),
        media=[MediaFile(image=link(i), video=link(v), is_video=kind == MediaKind.REEL or v is not None) for i, v in slides],
    )


def _names(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "saved").rglob("*") if p.is_file())


def test_whole_post_is_saved_once_without_cookies(
    tmp_path: Path, server: _Server, http: TestClient
) -> None:
    url = _run_with(http, _item(server, ("a.jpg", None), ("b.webp", None), ("a.jpg", "c.mp4")))
    folder = tmp_path / "saved" / "@creator"

    first = http.post(url)
    assert first.json() == {"folder": str(folder), "saved": 3, "skipped": 0, "complete": True}
    assert _names(tmp_path) == ["Ab_c-1_1.jpg", "Ab_c-1_2.webp", "Ab_c-1_3.mp4"]
    assert (folder / "Ab_c-1_3.mp4").read_bytes() == FILES["/c.mp4"][1]
    assert server.seen == [("/a.jpg", None), ("/b.webp", None), ("/c.mp4", None)]

    again = http.post(url)
    assert again.json()["skipped"] == 3
    assert len(server.seen) == 3


def test_cover_of_a_reel_without_a_video_link_does_not_pass_for_the_video(
    tmp_path: Path, server: _Server, http: TestClient
) -> None:
    old_scan = http.post(_run_with(http, _item(server, kind=MediaKind.REEL, old="a.jpg")))
    assert old_scan.json()["complete"] is False
    no_video = http.post(_run_with(http, _item(server, ("a.jpg", None), kind=MediaKind.REEL)))
    assert (no_video.json()["complete"], no_video.json()["skipped"]) == (False, 1)
    assert _names(tmp_path) == ["Ab_c-1_okladka.jpg"]

    new_scan = http.post(_run_with(http, _item(server, ("a.jpg", "c.mp4"), kind=MediaKind.REEL)))
    assert (new_scan.json()["complete"], new_scan.json()["saved"]) == (True, 1)
    assert _names(tmp_path) == ["Ab_c-1.mp4", "Ab_c-1_okladka.jpg"]


def test_small_photo_from_an_old_scan_does_not_pass_for_the_full_one(
    tmp_path: Path, server: _Server, http: TestClient
) -> None:
    old_scan = http.post(_run_with(http, _item(server, old="a.jpg")))
    assert (old_scan.json()["complete"], old_scan.json()["saved"]) == (False, 1)

    new_scan = http.post(_run_with(http, _item(server, ("b.webp", None), old="a.jpg")))
    assert (new_scan.json()["complete"], new_scan.json()["saved"]) == (True, 1)
    assert _names(tmp_path) == ["Ab_c-1.webp", "Ab_c-1_podglad.jpg"]


@pytest.mark.parametrize(
    ("name", "status", "text"),
    [
        ("expired.jpg", 410, "wygasł"),
        ("moved.jpg", 502, "302"),
        ("page.jpg", 502, "text/html"),
        ("cut.mp4", 502, "curl: (18)"),
    ],
)
def test_failed_download_leaves_no_file(
    tmp_path: Path, server: _Server, http: TestClient, name: str, status: int, text: str
) -> None:
    slide = (None, name) if name.endswith(".mp4") else (name, None)
    response = http.post(_run_with(http, _item(server, slide)))
    assert response.status_code == status
    assert text in response.json()["detail"]
    assert _names(tmp_path) == []


def test_only_links_to_instagram_servers_are_fetched(
    tmp_path: Path, server: _Server, http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("backend.app.media_download.is_media_link", is_media_link)
    assert http.post(_run_with(http, _item(server, ("a.jpg", None)))).status_code == 410
    assert server.seen == []


def test_post_without_links_or_outside_the_run_is_refused(server: _Server, http: TestClient) -> None:
    url = _run_with(http, _item(server))
    assert http.post(url).status_code == 410
    assert http.post(url + "8").status_code == 404
    assert http.post("/api/runs/missing/download/7").status_code == 404


@pytest.mark.parametrize("single_first", [True, False])
def test_one_file_and_the_whole_post_share_their_file_names(
    tmp_path: Path, server: _Server, http: TestClient, single_first: bool
) -> None:
    # The first photo has no link, so the position of a file is not its position among the links.
    url = _run_with(http, _item(server, (None, None), ("a.jpg", None), ("a.jpg", "c.mp4")))
    urls = [f"{url}?file=3", url] if single_first else [url, f"{url}?file=3"]
    first, second = (http.post(u).json() for u in urls)

    assert (first["saved"], first["complete"]) == ((1, True) if single_first else (2, False))
    assert (second["saved"], second["skipped"]) == ((1, 1) if single_first else (0, 1))
    assert _names(tmp_path) == ["Ab_c-1_2.jpg", "Ab_c-1_3.mp4"]
    assert http.post(f"{url}?file=1").status_code == 410
    assert http.post(f"{url}?file=4").status_code == 410


async def test_two_downloads_of_one_post_do_not_write_the_same_file_at_once(
    tmp_path: Path, server: _Server, http: TestClient
) -> None:
    url = _run_with(http, _item(server, ("a.jpg", "c.mp4")))
    transport = httpx.ASGITransport(app=http.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        both = await asyncio.gather(client.post(url), client.post(f"{url}?file=1"))
    assert [r.status_code for r in both] == [200, 200]
    assert sorted(r.json()["saved"] for r in both) == [0, 1]
    assert _names(tmp_path) == ["Ab_c-1.mp4"]


def test_chosen_folder_is_used_and_remembered(tmp_path: Path, server: _Server) -> None:
    answers: list[Path | None | OSError] = [None, tmp_path / "mine", OSError("no desktop")]
    asked: list[Path] = []

    def choose(start: Path) -> Path | None:
        asked.append(start)
        answer = answers.pop(0)
        if isinstance(answer, OSError):
            raise answer
        return answer

    def app() -> TestClient:
        return TestClient(
            create_app(
                db_path=tmp_path / "runs.db",
                frontend_dist_dir=tmp_path / "no-dist",
                folder_chooser=choose,
            )
        )

    with app() as http:
        default = http.get("/api/download-folder").json()["folder"]
        # Closing the window without a choice changes nothing.
        assert http.post("/api/download-folder/choose").json() == {"folder": default}
        assert http.post("/api/download-folder/choose").json() == {"folder": str(tmp_path / "mine")}
        assert asked == [Path(default), Path(default)]
    with app() as http:
        failed = http.post("/api/download-folder/choose")
        assert (failed.status_code, "no desktop" in failed.json()["detail"]) == (503, True)
        assert http.get("/api/download-folder").json() == {"folder": str(tmp_path / "mine")}
        saved = http.post(_run_with(http, _item(server, ("a.jpg", None))))
        assert saved.json()["folder"] == str(tmp_path / "mine" / "@creator")
        assert (tmp_path / "mine" / "@creator" / "Ab_c-1.jpg").read_bytes() == b"photo-a"


def test_downloaded_file_and_its_folder_open_in_windows(
    tmp_path: Path, server: _Server, http: TestClient
) -> None:
    opened: list[Path] = []

    def open_path(path: Path) -> None:
        if path.suffix == ".webp":
            raise OSError("no program")
        opened.append(path)

    http.app.state.path_opener = open_path  # type: ignore[attr-defined]
    url = _run_with(http, _item(server, ("a.jpg", None), ("a.jpg", "c.mp4"), ("b.webp", None)))
    folder_url = url.replace("/download/7", "/open-download")
    file_url = f"{folder_url}?media_pk=7&file="
    assert [http.post(u).status_code for u in (folder_url, file_url + "2")] == [404, 404]

    http.post(url)
    assert [http.post(u).status_code for u in (folder_url, file_url + "2")] == [200, 200]
    folder = tmp_path / "saved" / "@creator"
    assert opened == [folder, folder / "Ab_c-1_2.mp4"]

    no_program = http.post(file_url + "3")
    assert (no_program.status_code, "no program" in no_program.json()["detail"]) == (503, True)
    (folder / "Ab_c-1_2.mp4").unlink()
    gone = http.post(file_url + "2")
    assert (gone.status_code, "Pobierz jeszcze raz" in gone.json()["detail"]) == (404, True)
    assert http.post(f"{folder_url}?media_pk=8").status_code == 404
    assert http.post("/api/runs/missing/open-download").status_code == 404
    assert len(opened) == 2


def test_post_code_cannot_lead_out_of_the_folder(
    tmp_path: Path, server: _Server, http: TestClient
) -> None:
    item = _item(server, ("a.jpg", None)).model_copy(update={"code": "../../outside"})
    url = _run_with(http, item)
    assert http.post(url).status_code == 502
    assert server.seen == []
    assert not list(tmp_path.rglob("outside*"))

    (tmp_path / "saved" / "@creator").mkdir(parents=True)
    (tmp_path / "outside.jpg").touch()
    assert http.post(url.replace("/download/", "/open-download?media_pk=")).status_code == 502


def test_full_disk_is_reported(
    tmp_path: Path, server: _Server, http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "saved").write_text("a file stands where the folder should be")
    response = http.post(_run_with(http, _item(server, ("a.jpg", None))))
    assert response.status_code == 507
    assert "zapisać" in response.json()["detail"]
