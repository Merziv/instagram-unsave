from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app.firefox_cookies import CookieExtractionError
from backend.app.instagram_client import FeedPage, ProfileInfo
from backend.app.main import create_app
from backend.app.models import (
    AbortCode,
    FirefoxProfileInfo,
    MediaItem,
    MediaKind,
    SafetyPresetName,
    SavedIndexPage,
    SessionCookies,
)
from backend.app.rate_limiter import InstagramSafetyAbort, RateGovernor, SafetyConfig
from backend.app.routes import normalize_instagram_username
from backend.app.run_store import RunStore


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


class FakeBlockingClient:
    def __init__(self, gate: threading.Event) -> None:
        self._gate = gate
        self.closed = False

    async def verify_session(self) -> tuple[str, str]:
        return ("99", "logged_user")

    async def get_profile(self, username: str) -> ProfileInfo:
        while not self._gate.is_set():
            await asyncio.sleep(0.01)
        return ProfileInfo(
            user_id="555",
            username=username,
            is_private=False,
            followed_by_viewer=True,
        )

    async def fetch_posts_page(self, user_id: str, max_id: str | None = None, count: int = 33) -> FeedPage:
        return FeedPage(items=[], next_max_id=None, more_available=False)

    async def fetch_reels_page(self, user_id: str, max_id: str | None = None, page_size: int = 12) -> FeedPage:
        return FeedPage(items=[], next_max_id=None, more_available=False)

    async def unsave_media(self, media_pk: str) -> None:
        return None

    async def aclose(self) -> None:
        self.closed = True


class FakeStatefulClient:
    def __init__(
        self,
        saved_state: dict[str, bool],
        *,
        fail_unsave_once_pk: str | None = None,
        verify_error: InstagramSafetyAbort | None = None,
    ) -> None:
        self.saved_state = saved_state
        self.fail_unsave_once_pk = fail_unsave_once_pk
        self.verify_error = verify_error
        self.unsaved_calls: list[str] = []
        self.closed = False

    async def verify_session(self) -> tuple[str, str]:
        if self.verify_error is not None:
            raise self.verify_error
        return ("99", "logged_user")

    async def get_profile(self, username: str) -> ProfileInfo:
        return ProfileInfo(
            user_id="555",
            username=username,
            is_private=False,
            followed_by_viewer=True,
        )

    async def fetch_posts_page(self, user_id: str, max_id: str | None = None, count: int = 33) -> FeedPage:
        return FeedPage(
            items=[
                MediaItem(
                    media_pk="pk_post_1",
                    code="POST1",
                    kind=MediaKind.POST,
                    url="https://www.instagram.com/p/POST1/",
                    has_viewer_saved=self.saved_state["pk_post_1"],
                )
            ],
            next_max_id=None,
            more_available=False,
        )

    async def fetch_reels_page(self, user_id: str, max_id: str | None = None, page_size: int = 12) -> FeedPage:
        return FeedPage(
            items=[
                MediaItem(
                    media_pk="pk_reel_1",
                    code="REEL1",
                    kind=MediaKind.REEL,
                    url="https://www.instagram.com/reel/REEL1/",
                    has_viewer_saved=self.saved_state["pk_reel_1"],
                )
            ],
            next_max_id=None,
            more_available=False,
        )

    async def unsave_media(self, media_pk: str) -> None:
        if self.fail_unsave_once_pk == media_pk:
            self.fail_unsave_once_pk = None
            raise InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR,
                "HTTP 500 test",
                retryable_read=True,
            )
        self.unsaved_calls.append(media_pk)
        self.saved_state[media_pk] = False

    async def aclose(self) -> None:
        self.closed = True


def _secret_session(profile: str | None, container: str | None) -> SessionCookies:
    return SessionCookies(
        cookies={
            "sessionid": "SECRET_SESSION_VALUE",
            "ds_user_id": "99",
            "csrftoken": "SECRET_CSRF",
        },
        profile_name=profile or "default-release",
        container=container,
    )


def _parse_sse_events(raw_body: str) -> list[dict]:
    events: list[dict] = []
    for line in raw_body.splitlines():
        if line.startswith("data:"):
            payload = line[len("data:") :].strip()
            if payload:
                events.append(json.loads(payload))
    return events


def test_normalizes_profile_url_rejects_post_url_and_blocks_concurrent_runs(tmp_path: Path) -> None:
    assert normalize_instagram_username("@Some.User ") == "some.user"
    assert normalize_instagram_username("Some_User.123") == "some_user.123"
    assert normalize_instagram_username("https://www.instagram.com/Some.User/?hl=pl") == "some.user"
    assert normalize_instagram_username("http://instagram.com/Some.User/reels/") == "some.user"

    for invalid in (
        "",
        "   ",
        "@@double",
        "bad user",
        "https://www.instagram.com/p/ABC123/",
        "https://www.instagram.com/reel/XYZ/",
        "https://www.instagram.com/stories/some.user/12345/",
        "https://www.instagram.com/explore/",
        "https://www.instagram.com/accounts/login/",
        "https://www.instagram.com/some.user/p/ABC123/",
        "https://example.com/some.user/",
    ):
        with pytest.raises(ValueError):
            normalize_instagram_username(invalid)

    gate = threading.Event()
    app = create_app(
        db_path=tmp_path / "runs.db",
        profile_lister=lambda: [
            FirefoxProfileInfo(name="default-release", path="/p", is_default=True, containers=[])
        ],
        cookie_extractor=_secret_session,
        client_factory=lambda _session: FakeBlockingClient(gate),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )

    with TestClient(app) as client:
        for bad_target in (
            "https://www.instagram.com/p/ABC123/",
            "https://www.instagram.com/reel/XYZ/",
            "https://www.instagram.com/stories/some.user/123/",
        ):
            bad = client.post("/api/runs", json={"target_username": bad_target})
            assert bad.status_code == 422

        first = client.post(
            "/api/runs",
            json={"target_username": "https://www.instagram.com/Some.User/?hl=pl"},
        )
        assert first.status_code == 201
        first_data = first.json()
        assert first_data["target_username"] == "some.user"

        second = client.post("/api/runs", json={"target_username": "other_user"})
        assert second.status_code == 409

        stop_resp = client.post(f"/api/runs/{first_data['run_id']}/stop")
        assert stop_resp.status_code == 200
        assert stop_resp.json() == {"stopped": True}

        gate.set()


def test_session_endpoints_never_leak_raw_cookies(tmp_path: Path) -> None:
    created_clients: list[FakeStatefulClient] = []

    def _client_factory(_session: SessionCookies) -> FakeStatefulClient:
        c = FakeStatefulClient({"pk_post_1": False, "pk_reel_1": False})
        created_clients.append(c)
        return c

    app = create_app(
        db_path=tmp_path / "runs.db",
        profile_lister=lambda: [
            FirefoxProfileInfo(
                name="default-release",
                path="/profiles/default",
                is_default=True,
                containers=["Work"],
            )
        ],
        cookie_extractor=_secret_session,
        client_factory=_client_factory,
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )

    with TestClient(app) as client:
        prof_resp = client.get("/api/session/profiles")
        assert prof_resp.status_code == 200
        assert prof_resp.json()[0]["name"] == "default-release"
        assert prof_resp.json()[0]["containers"] == ["Work"]

        ver_resp = client.post(
            "/api/session/verify",
            json={"profile": "default-release", "container": "Work"},
        )
        assert ver_resp.status_code == 200
        payload = ver_resp.json()
        assert payload["valid"] is True
        assert payload["user_id"] == "99"
        assert payload["username"] == "logged_user"
        assert payload["profile_name"] == "default-release"
        assert payload["container"] == "Work"
        assert created_clients[-1].closed is True

        for resp in (prof_resp, ver_resp):
            raw_headers = json.dumps(dict(resp.headers))
            assert "SECRET_SESSION_VALUE" not in resp.text
            assert "SECRET_CSRF" not in resp.text
            assert "SECRET_SESSION_VALUE" not in raw_headers
            assert "SECRET_CSRF" not in raw_headers


def test_session_verify_handles_cookie_and_auth_errors_cleanly(tmp_path: Path) -> None:
    def _broken_cookies(_profile: str | None, _container: str | None) -> SessionCookies:
        raise CookieExtractionError("Missing sessionid in Firefox profile.")

    app_cookie_err = create_app(
        db_path=tmp_path / "runs1.db",
        profile_lister=lambda: [],
        cookie_extractor=_broken_cookies,
        client_factory=lambda _s: FakeStatefulClient({"pk_post_1": False, "pk_reel_1": False}),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    with TestClient(app_cookie_err) as client:
        resp = client.post("/api/session/verify", json={"profile": "default-release"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["valid"] is False
        assert "sessionid" in (body["error"] or "")

        run_resp = client.post("/api/runs", json={"target_username": "creator"})
        assert run_resp.status_code == 400
        assert "sessionid" in run_resp.json()["detail"]

    created_clients: list[FakeStatefulClient] = []

    def _expired_client(_session: SessionCookies) -> FakeStatefulClient:
        c = FakeStatefulClient(
            {"pk_post_1": False, "pk_reel_1": False},
            verify_error=InstagramSafetyAbort(AbortCode.SESSION_EXPIRED, "Sesja wygasła."),
        )
        created_clients.append(c)
        return c

    app_auth_err = create_app(
        db_path=tmp_path / "runs2.db",
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=_expired_client,
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    with TestClient(app_auth_err) as client:
        resp = client.post("/api/session/verify", json={})
        assert resp.status_code == 200
        body = resp.json()
        assert body["valid"] is False
        assert "wygasła" in (body["error"] or "")
        assert created_clients[-1].closed is True
        assert "SECRET_SESSION_VALUE" not in resp.text


def test_run_lifecycle_and_sse_stream_end_to_end(tmp_path: Path) -> None:
    saved_state = {"pk_post_1": True, "pk_reel_1": True}
    app = create_app(
        db_path=tmp_path / "runs.db",
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=lambda _session: FakeStatefulClient(saved_state),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )

    with TestClient(app) as client:
        created = client.post(
            "/api/runs",
            json={
                "target_username": "@Creator",
                "safety_preset": "conservative",
                "verify_after": True,
            },
        )
        assert created.status_code == 201
        run_id = created.json()["run_id"]

        with client.stream("GET", f"/api/runs/{run_id}/events") as stream_resp:
            assert stream_resp.status_code == 200
            assert stream_resp.headers["content-type"].startswith("text/event-stream")
            raw_stream = "".join(stream_resp.iter_text())

        events = _parse_sse_events(raw_stream)
        assert len(events) >= 1
        assert events[-1]["event_type"] == "done"
        assert events[-1]["report"] is not None
        assert events[-1]["report"]["status"] == "success"

        final_resp = client.get(f"/api/runs/{run_id}")
        assert final_resp.status_code == 200
        report = final_resp.json()
        assert report["status"] == "success"
        assert report["initial_saved"] == {"total": 2, "posts": 1, "reels": 1}
        assert report["current_saved"] == {"total": 0, "posts": 0, "reels": 0}
        assert len(report["unsaved_items"]) == 2
        assert report["remaining_items"] == []
        assert report["verification"]["status"] == "completed"

        list_resp = client.get("/api/runs")
        assert list_resp.status_code == 200
        assert [r["run_id"] for r in list_resp.json()] == [run_id]

        assert client.get("/api/runs/does-not-exist").status_code == 404
        assert client.get("/api/runs/does-not-exist/events").status_code == 404


def test_resume_verify_only_and_cors_restrictions(tmp_path: Path) -> None:
    saved_state = {"pk_post_1": True, "pk_reel_1": True}
    fail_flag = {"pk": "pk_reel_1"}

    def _client_factory(_session: SessionCookies) -> FakeStatefulClient:
        pk = fail_flag["pk"]
        fail_flag["pk"] = None
        return FakeStatefulClient(saved_state, fail_unsave_once_pk=pk)

    app = create_app(
        db_path=tmp_path / "runs.db",
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=_client_factory,
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )

    with TestClient(app) as client:
        ok_cors = client.get(
            "/api/session/profiles",
            headers={"Origin": "http://localhost:5173"},
        )
        assert ok_cors.headers.get("access-control-allow-origin") == "http://localhost:5173"

        ok_cors_ip = client.get(
            "/api/session/profiles",
            headers={"Origin": "http://127.0.0.1:5173"},
        )
        assert ok_cors_ip.headers.get("access-control-allow-origin") == "http://127.0.0.1:5173"

        bad_cors = client.get(
            "/api/session/profiles",
            headers={"Origin": "https://evil.example"},
        )
        assert "access-control-allow-origin" not in bad_cors.headers

        # Run 1 fails mid-way on pk_reel_1 -> partial_success -> resume -> success
        created = client.post(
            "/api/runs",
            json={"target_username": "creator", "verify_after": False},
        )
        assert created.status_code == 201
        run_id = created.json()["run_id"]

        with client.stream("GET", f"/api/runs/{run_id}/events") as s1:
            events1 = _parse_sse_events("".join(s1.iter_text()))
        assert events1[-1]["report"]["status"] == "partial_success"
        assert events1[-1]["report"]["resumable"] is True

        resumed = client.post(f"/api/runs/{run_id}/resume", json={})
        assert resumed.status_code == 200
        with client.stream("GET", f"/api/runs/{run_id}/events") as s2:
            events2 = _parse_sse_events("".join(s2.iter_text()))
        assert events2[-1]["report"]["status"] == "success"
        assert events2[-1]["report"]["verification"]["status"] == "skipped_disabled"

        verified = client.post(f"/api/runs/{run_id}/verify", json={})
        assert verified.status_code == 200
        with client.stream("GET", f"/api/runs/{run_id}/events") as s3:
            events3 = _parse_sse_events("".join(s3.iter_text()))
        assert events3[-1]["report"]["status"] == "success"
        assert events3[-1]["report"]["verification"]["status"] == "completed"
        assert events3[-1]["report"]["current_saved"] == {"total": 0, "posts": 0, "reels": 0}


def test_mounts_frontend_dist_without_shadowing_api_routes(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text("<!doctype html><html><body>IG UI</body></html>", encoding="utf-8")

    app = create_app(
        db_path=tmp_path / "runs.db",
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=lambda _s: FakeStatefulClient({"pk_post_1": False, "pk_reel_1": False}),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=dist_dir,
    )

    with TestClient(app) as client:
        index_resp = client.get("/")
        assert index_resp.status_code == 200
        assert "IG UI" in index_resp.text

        api_resp = client.get("/api/session/profiles")
        assert api_resp.status_code == 200
        assert api_resp.json() == []

        missing_resp = client.get("/api/runs/missing-id")
        assert missing_resp.status_code == 404
        assert "detail" in missing_resp.json()


def test_blocks_cross_origin_and_non_local_host_api_requests(tmp_path: Path) -> None:
    shutdowns: list[bool] = []
    app = create_app(
        db_path=tmp_path / "runs.db",
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=lambda _s: FakeStatefulClient({"pk_post_1": False, "pk_reel_1": False}),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
        shutdown_callback=lambda: shutdowns.append(True),
    )

    with TestClient(app) as client:
        r_evil_origin = client.post(
            "/api/app/shutdown",
            headers={"Origin": "https://evil.example"},
        )
        assert r_evil_origin.status_code == 403
        assert shutdowns == []

        r_null_origin = client.post(
            "/api/app/shutdown",
            headers={"Origin": "null"},
        )
        assert r_null_origin.status_code == 403
        assert shutdowns == []

        r_cross_site = client.post(
            "/api/app/shutdown",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert r_cross_site.status_code == 403
        assert shutdowns == []

        r_bad_host = client.get(
            "/api/runs",
            headers={"Host": "evil.example:8000"},
        )
        assert r_bad_host.status_code == 403

        r_same_origin = client.post(
            "/api/app/heartbeat",
            headers={"Host": "127.0.0.1:8000", "Origin": "http://127.0.0.1:8000"},
        )
        assert r_same_origin.status_code == 200
        assert r_same_origin.json() == {"ok": True}

        r_dev_origin = client.post(
            "/api/app/shutdown",
            headers={"Origin": "http://localhost:5173"},
        )
        assert r_dev_origin.status_code == 200
        assert shutdowns == [True]


def test_startup_recovers_stale_running_run_and_blocks_resuming_non_resumable_run(
    tmp_path: Path,
) -> None:
    from backend.app.run_store import RunStore

    db_path = tmp_path / "runs.db"
    seed_store = RunStore(db_path)
    stale_id = seed_store.create_run("interrupted_user", SafetyPresetName.CONSERVATIVE, verify_after=True)
    completed_id = seed_store.create_run("done_user", SafetyPresetName.CONSERVATIVE, verify_after=False)
    seed_store.finalize_run(
        completed_id,
        status=seed_store.get_report(completed_id).status.__class__("success"),
        phase=seed_store.get_report(completed_id).phase.__class__("completed"),
        resumable=False,
    )

    app = create_app(
        db_path=db_path,
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=lambda _s: FakeStatefulClient({"pk_post_1": False, "pk_reel_1": False}),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )

    with TestClient(app) as client:
        recovered = client.get(f"/api/runs/{stale_id}")
        assert recovered.status_code == 200
        body = recovered.json()
        assert body["status"] == "failed"
        assert body["phase"] == "aborted"
        assert body["resumable"] is True

        blocked = client.post(f"/api/runs/{completed_id}/resume", json={})
        assert blocked.status_code == 409


def test_session_verify_populates_saved_total_count_and_survives_count_failure(
    tmp_path: Path,
) -> None:
    class CountOkClient(FakeStatefulClient):
        async def fetch_saved_total_count(self) -> int | None:
            return 26946

    class CountErrClient(FakeStatefulClient):
        async def fetch_saved_total_count(self) -> int | None:
            raise RuntimeError("transient GraphQL drift")

    app_ok = create_app(
        db_path=tmp_path / "runs_ok.db",
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=lambda _s: CountOkClient({"pk_post_1": False, "pk_reel_1": False}),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    with TestClient(app_ok) as client:
        resp = client.post("/api/session/verify", json={})
        assert resp.status_code == 200
        body = resp.json()
        assert body["valid"] is True
        assert body["saved_total_count"] == 26946

        idx_resp = client.get("/api/saved-index", params={"viewer_user_id": "99"})
        assert idx_resp.status_code == 200
        assert idx_resp.json()["total_saved_count"] == 26946

    app_err = create_app(
        db_path=tmp_path / "runs_err.db",
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=lambda _s: CountErrClient({"pk_post_1": False, "pk_reel_1": False}),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    with TestClient(app_err) as client:
        resp = client.post("/api/session/verify", json={})
        assert resp.status_code == 200
        body = resp.json()
        assert body["valid"] is True
        assert body["saved_total_count"] is None


def test_saved_index_endpoints_settings_tick_and_csrf_protection(tmp_path: Path) -> None:
    from backend.app.models import SavedIndexItem, SavedIndexPage
    from backend.app.saved_index_service import SavedIndexService

    class SavedFeedClient(FakeStatefulClient):
        async def fetch_saved_total_count(self) -> int | None:
            return 100

        async def fetch_saved_posts_page(
            self, max_id: str | None = None, *, count: int = 50
        ) -> SavedIndexPage:
            return SavedIndexPage(
                items=[
                    SavedIndexItem(
                        media_pk="s1",
                        code="S1",
                        kind=MediaKind.POST,
                        author_username="top_creator",
                    ),
                    SavedIndexItem(
                        media_pk="s2",
                        code="S2",
                        kind=MediaKind.REEL,
                        author_username="top_creator",
                    ),
                ],
                next_max_id=None,
                more_available=False,
            )

    from backend.app.run_store import RunStore

    db_path = tmp_path / "runs.db"
    store = RunStore(db_path)

    saved_svc = SavedIndexService(
        store=store,
        client_factory=lambda _s: SavedFeedClient({"pk_post_1": False, "pk_reel_1": False}),
        has_active_scan=lambda: False,
    )

    app = create_app(
        db_path=db_path,
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=lambda _s: SavedFeedClient({"pk_post_1": False, "pk_reel_1": False}),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
        saved_index_service=saved_svc,
    )

    with TestClient(app) as client:
        assert (
            client.post(
                "/api/saved-index/tick",
                json={},
                headers={"Origin": "https://evil.example"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/saved-index/settings",
                json={"auto_enabled": False},
                headers={"Sec-Fetch-Site": "cross-site"},
            ).status_code
            == 403
        )

        # Verify session seeds total_saved_count=100, then a tick reads a page in the background.
        assert client.post("/api/session/verify", json={}).status_code == 200
        tick_resp = client.post("/api/saved-index/tick", json={})
        assert tick_resp.status_code == 200
        assert tick_resp.json()["started"] is True

        summary = None
        for _ in range(30):
            r = client.get("/api/saved-index", params={"viewer_user_id": "99"})
            assert r.status_code == 200
            summary = r.json()
            if not summary["running"] and summary["indexed_count"] == 2:
                break
        assert summary is not None
        assert summary["indexed_count"] == 2
        assert summary["top_authors"] == [
            {"username": "top_creator", "total": 2, "posts": 1, "reels": 1}
        ]

        settings_resp = client.post(
            "/api/saved-index/settings",
            json={"viewer_user_id": "99", "auto_enabled": False},
        )
        assert settings_resp.status_code == 200
        assert settings_resp.json()["auto_enabled"] is False

        tick2 = client.post("/api/saved-index/tick", json={})
        assert tick2.status_code == 200
        assert tick2.json()["started"] is False
        assert tick2.json()["reason"] == "auto_disabled"


def test_starting_scan_pauses_running_saved_index_batch(tmp_path: Path) -> None:
    paused_calls: list[str] = []

    class SpySavedIndexService:
        async def pause_and_wait(self, timeout: float = 2.0) -> None:
            del timeout
            paused_calls.append("await")

        def record_item_unsaved(self, _viewer_id: str, _media_pk: str) -> None:
            return None

        async def shutdown(self) -> None:
            return None

    app = create_app(
        db_path=tmp_path / "runs.db",
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=lambda _s: FakeStatefulClient({"pk_post_1": False, "pk_reel_1": False}),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
        saved_index_service=SpySavedIndexService(),  # type: ignore[arg-type]
    )

    with TestClient(app) as client:
        assert client.post("/api/session/verify", json={}).status_code == 200
        created = client.post(
            "/api/runs",
            json={"target_username": "creator", "verify_after": False},
        )
        assert created.status_code == 201
        assert paused_calls == ["await", "await"]


def test_saved_index_cookie_error_does_not_leak_previous_account_summary_and_cancel_endpoint_works(
    tmp_path: Path,
) -> None:
    from backend.app.models import SavedIndexItem
    from backend.app.run_store import RunStore

    db_path = tmp_path / "runs.db"
    seed = RunStore(db_path)
    seed.get_or_create_saved_index_state("acc_a", "alice")
    seed.upsert_saved_index_items(
        "acc_a",
        [SavedIndexItem(media_pk="a1", code="A1", kind=MediaKind.POST, author_username="secret_author")],
    )

    def _broken_cookies(_p: str | None, _c: str | None) -> SessionCookies:
        raise CookieExtractionError("Brak ciasteczka sessionid.")

    app = create_app(
        db_path=db_path,
        profile_lister=lambda: [],
        cookie_extractor=_broken_cookies,
        client_factory=lambda _s: FakeStatefulClient({"pk_post_1": False, "pk_reel_1": False}),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )

    with TestClient(app) as client:
        tick_resp = client.post("/api/saved-index/tick", json={})
        assert tick_resp.status_code == 200
        body = tick_resp.json()
        assert body["started"] is False
        assert body["reason"] == "cookie_error"
        assert body["summary"] is None

        cancel_resp = client.post("/api/saved-index/cancel")
        assert cancel_resp.status_code == 200
        assert cancel_resp.json() == {"cancelled": True}
        assert seed.get_or_create_saved_index_state("acc_a").auto_enabled is True


def test_session_verify_handles_security_abort_from_saved_count_with_cooldown(
    tmp_path: Path,
) -> None:
    class RateLimitedCountClient(FakeStatefulClient):
        async def fetch_saved_total_count(self) -> int | None:
            raise InstagramSafetyAbort(AbortCode.RATE_LIMITED, "HTTP 429 on count")

    class CheckpointCountClient(FakeStatefulClient):
        async def fetch_saved_total_count(self) -> int | None:
            raise InstagramSafetyAbort(AbortCode.CHECKPOINT_REQUIRED, "checkpoint_required")

    app_rl = create_app(
        db_path=tmp_path / "runs_rl.db",
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=lambda _s: RateLimitedCountClient({"pk_post_1": False, "pk_reel_1": False}),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    with TestClient(app_rl) as client:
        v = client.post("/api/session/verify", json={})
        assert v.status_code == 200
        assert v.json()["valid"] is True
        assert v.json()["saved_total_count"] is None

        tick = client.post("/api/saved-index/tick", json={})
        assert tick.status_code == 200
        assert tick.json()["started"] is False
        assert tick.json()["reason"] == "cooldown_active"
        assert tick.json()["summary"]["scan_paused_until"] is not None

    app_cp = create_app(
        db_path=tmp_path / "runs_cp.db",
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=lambda _s: CheckpointCountClient({"pk_post_1": False, "pk_reel_1": False}),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    with TestClient(app_cp) as client:
        v2 = client.post("/api/session/verify", json={})
        assert v2.status_code == 200
        assert v2.json()["valid"] is False
        assert "checkpoint_required" in (v2.json()["error"] or "")


def test_create_run_returns_409_while_update_is_staged(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "runs.db",
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=lambda _s: FakeStatefulClient({"pk_post_1": False, "pk_reel_1": False}),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    app.state.update_staged = True

    with TestClient(app) as client:
        resp = client.post(
            "/api/runs",
            json={"target_username": "creator", "verify_after": False},
        )
        assert resp.status_code == 409
        assert "aktualizacji" in resp.json()["detail"].lower()


def test_scan_skips_the_question_about_a_reel_missing_from_a_complete_index(tmp_path: Path) -> None:
    class ReelsClient(FakeStatefulClient):
        async def fetch_saved_posts_page(
            self, max_id: str | None = None, *, count: int = 50
        ) -> SavedIndexPage:
            return SavedIndexPage(items=[], next_max_id=None, more_available=False)

        async def fetch_media_details(self, code: str) -> None:
            raise AssertionError(code)

    db = tmp_path / "runs.db"
    RunStore(db).update_saved_index_state("99", tail_complete=True, total_saved_count=0)
    app = create_app(
        db_path=db,
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=lambda _s: ReelsClient({"pk_post_1": False, "pk_reel_1": None}),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    with TestClient(app) as client:
        run = client.post("/api/runs", json={"target_username": "creator", "verify_after": False})
        done = _parse_sse_events(client.get(f"/api/runs/{run.json()['run_id']}/events").text)[-1]
    report = done["report"]
    assert (report["status"], report["scanned_reels"]) == ("success", 1)


@pytest.mark.parametrize("failing_call", [1, 2], ids=["during_scan", "during_verification"])
def test_account_alarm_in_run_pauses_background_index(tmp_path: Path, failing_call: int) -> None:
    class AlarmClient(FakeStatefulClient):
        calls = 0

        async def fetch_posts_page(
            self, user_id: str, max_id: str | None = None, count: int = 33
        ) -> FeedPage:
            self.calls += 1
            if self.calls == failing_call:
                raise InstagramSafetyAbort(AbortCode.CHECKPOINT_REQUIRED, "checkpoint_required")
            return await super().fetch_posts_page(user_id, max_id, count)

    app = create_app(
        db_path=tmp_path / "runs.db",
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=lambda _s: AlarmClient({"pk_post_1": False, "pk_reel_1": False}),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    with TestClient(app) as client:
        run_id = client.post("/api/runs", json={"target_username": "creator"}).json()["run_id"]
        done = _parse_sse_events(client.get(f"/api/runs/{run_id}/events").text)[-1]
        assert done["report"]["abort_code"] == "CHECKPOINT_REQUIRED"

        tick = client.post("/api/saved-index/tick", json={}).json()
        assert tick["started"] is False
        assert tick["reason"] == "cooldown_active"

        refused = client.post("/api/runs", json={"target_username": "creator"})
        assert (refused.status_code, "zablokował" in refused.json()["detail"]) == (429, True)


@pytest.mark.parametrize("action", ["resume", "verify"])
def test_resume_and_verify_reject_a_different_instagram_account(
    tmp_path: Path, action: str
) -> None:
    def _session_per_container(profile: str | None, container: str | None) -> SessionCookies:
        session = _secret_session(profile, container)
        if container == "Other":
            session.cookies["ds_user_id"] = "77"
        return session

    saved_state = {"pk_post_1": True, "pk_reel_1": False}
    fake = FakeStatefulClient(saved_state, fail_unsave_once_pk="pk_post_1")
    app = create_app(
        db_path=tmp_path / "runs.db",
        profile_lister=lambda: [],
        cookie_extractor=_session_per_container,
        client_factory=lambda _s: fake,
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    with TestClient(app) as client:
        run_id = client.post("/api/runs", json={"target_username": "creator"}).json()["run_id"]
        client.get(f"/api/runs/{run_id}/events")
        before = client.get(f"/api/runs/{run_id}").json()
        assert before["resumable"] is True

        rejected = client.post(f"/api/runs/{run_id}/{action}", json={"container": "Other"})
        assert rejected.status_code == 409
        assert "konta" in rejected.json()["detail"]
        assert client.get(f"/api/runs/{run_id}").json() == before

        accepted = client.post(f"/api/runs/{run_id}/{action}", json={})
        assert accepted.status_code == 200
        client.get(f"/api/runs/{run_id}/events")


@pytest.mark.parametrize(
    ("code", "index_paused"),
    [
        (AbortCode.CHECKPOINT_REQUIRED, True),
        (AbortCode.RATE_LIMITED, True),
        (AbortCode.SESSION_EXPIRED, False),  # signing in again fixes it, so no 24 h pause
        (AbortCode.NETWORK_ERROR, False),
    ],
)
def test_account_alarm_in_session_check_pauses_background_index(
    tmp_path: Path, code: AbortCode, index_paused: bool
) -> None:
    app = create_app(
        db_path=tmp_path / "runs.db",
        profile_lister=lambda: [],
        cookie_extractor=_secret_session,
        client_factory=lambda _s: FakeStatefulClient(
            {}, verify_error=InstagramSafetyAbort(code, "alarm")
        ),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    is_limit = code == AbortCode.RATE_LIMITED
    with TestClient(app) as client:
        session = client.post("/api/session/verify", json={}).json()
        assert (session["valid"], session["error"]) == ((True, None) if is_limit else (False, "alarm"))

        tick = client.post("/api/saved-index/tick", json={}).json()
        assert tick["reason"] == ("cooldown_active" if index_paused else None)
        assert (tick["summary"]["scan_paused_until"] is not None) == index_paused
        assert tick["summary"]["scan_blocked"] == (index_paused and not is_limit)


def test_pause_of_a_limited_account_survives_a_restart_and_a_session_switch(tmp_path: Path) -> None:
    users: list[str] = []

    class LimitedClient(FakeStatefulClient):
        async def fetch_posts_page(
            self, user_id: str, max_id: str | None = None, count: int = 33
        ) -> FeedPage:
            raise InstagramSafetyAbort(AbortCode.RATE_LIMITED, "HTTP 429", retryable_read=True)

    def _session_per_container(profile: str | None, container: str | None) -> SessionCookies:
        session = _secret_session(profile, container)
        if container == "Other":
            session.cookies["ds_user_id"] = "77"
        return session

    def _client_factory(session: SessionCookies) -> LimitedClient:
        users.append(session.cookies["ds_user_id"])
        return LimitedClient({})

    def start_app() -> TestClient:
        return TestClient(
            create_app(
                db_path=tmp_path / "runs.db",
                profile_lister=lambda: [],
                cookie_extractor=_session_per_container,
                client_factory=_client_factory,
                governor_factory=_zero_delay_governor,
                frontend_dist_dir=tmp_path / "no_dist",
            )
        )

    with start_app() as client:
        run_id = client.post("/api/runs", json={"target_username": "creator"}).json()["run_id"]
        client.get(f"/api/runs/{run_id}/events")
        tick = client.post("/api/saved-index/tick", json={}).json()
        assert tick["reason"] == "cooldown_active"

    users.clear()
    with start_app() as client:
        for container in (None, "Same account"):
            refused = client.post(
                "/api/runs", json={"target_username": "creator", "container": container}
            )
            assert (refused.status_code, "ograniczył" in refused.json()["detail"]) == (429, True)
            session = client.post("/api/session/verify", json={"container": container}).json()
            assert (session["valid"], session["user_id"]) == (True, "99")
        assert client.post(f"/api/runs/{run_id}/resume", json={}).status_code == 429
        assert client.get("/api/saved-index?viewer_user_id=99").json()["scan_paused_until"]
        assert users == []

        other = client.post("/api/runs", json={"target_username": "creator", "container": "Other"})
        assert other.status_code == 201
        client.get(f"/api/runs/{other.json()['run_id']}/events")
    assert users == ["77"]


@pytest.mark.parametrize("owner_known", [True, False])
def test_session_check_during_a_scan_sends_nothing_to_instagram(
    tmp_path: Path, owner_known: bool
) -> None:
    gate = threading.Event()
    checks: list[str] = []

    class CountingClient(FakeBlockingClient):
        async def verify_session(self) -> tuple[str, str]:
            checks.append("sent")
            return await super().verify_session()

        async def fetch_saved_total_count(self) -> int | None:
            return 123

    def _session_per_container(profile: str | None, container: str | None) -> SessionCookies:
        session = _secret_session(profile, container)
        if container == "Other":
            session.cookies["ds_user_id"] = "77"
        return session

    app = create_app(
        db_path=tmp_path / "runs.db",
        profile_lister=lambda: [],
        cookie_extractor=_session_per_container,
        client_factory=lambda _session: CountingClient(gate),
        governor_factory=_zero_delay_governor,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    with TestClient(app) as client:
        before = client.post("/api/session/verify", json={}).json()
        assert before["saved_total_count"] == 123
        assert client.post("/api/runs", json={"target_username": "creator"}).status_code == 201

        if not owner_known:  # a resumed run of a version that did not store it
            with sqlite3.connect(tmp_path / "runs.db") as conn:
                conn.execute("UPDATE runs SET viewer_user_id = NULL")
        same_account = client.post("/api/session/verify", json={}).json()
        other_account = client.post("/api/session/verify", json={"container": "Other"}).json()
        gate.set()

    assert checks == ["sent"]
    assert same_account == before
    if owner_known:
        assert other_account["valid"] is False
        assert "skanowanie" in other_account["error"].lower()


def _open_post_client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(db_path=tmp_path / "runs.db", frontend_dist_dir=tmp_path / "no-dist"))


def test_post_opens_in_the_firefox_profile_of_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[list[str]] = []
    monkeypatch.setattr("backend.app.firefox_cookies._find_firefox", lambda: "firefox.exe")
    monkeypatch.setattr(
        "backend.app.firefox_cookies.subprocess.Popen", lambda cmd, **_kwargs: started.append(cmd)
    )
    profile = tmp_path / "abc.default-release"
    profile.mkdir()
    post = "https://www.instagram.com/p/Ab_c-1/"

    with _open_post_client(tmp_path) as http:
        assert http.post("/api/open-post", json={"url": post, "profile": str(profile)}).status_code == 200
        assert started == [["firefox.exe", "-profile", str(profile), "-new-tab", post]]

        for bad in (
            "https://evil.example/p/A/",
            "https://www.instagram.com/accounts/logout/",
            "https://www.instagram.com/p/A/?next=x",
            "https://www.instagram.com/p/A/\n",
            "file:///C:/Windows/",
            "-new-window",
        ):
            assert http.post("/api/open-post", json={"url": bad}).status_code == 422
    assert len(started) == 1


def test_open_post_tells_when_firefox_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("backend.app.firefox_cookies._find_firefox", lambda: None)
    with _open_post_client(tmp_path) as http:
        response = http.post(
            "/api/open-post",
            json={"url": "https://www.instagram.com/reel/A/", "profile": str(tmp_path)},
        )
    assert response.status_code == 503
    assert "Firefoks" in response.json()["detail"]
