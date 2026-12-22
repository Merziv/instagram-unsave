from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app.instagram_client import FeedPage, InstagramClient, ProfileInfo
from backend.app.main import create_app
from backend.app.models import (
    AbortCode,
    CountBreakdown,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaKind,
    RunPhase,
    RunReport,
    RunStatus,
    SafetyPresetName,
    SavedIndexItem,
    SavedItemRecord,
    SessionCookies,
    VerificationStatus,
)
from backend.app.rate_limiter import SAFETY_PRESETS, InstagramSafetyAbort, RateGovernor
from backend.app.run_store import RunStore
from backend.app.unsave_service import (
    HourlyLimitError,
    RunAccountMismatchError,
    RunNotResumableError,
    ScanPausedError,
    UnsaveService,
)
from backend.tests.test_instagram_client import MockTransport, _gql_resp, _html_bootstrap
from backend.tests.test_unsave_service import (
    FakeInstagramClient,
    _post,
    _reel,
    _session,
    _zero_governor,
)


class ReviewClient(FakeInstagramClient):
    def __post_init__(self) -> None:
        super().__post_init__()
        self.status_calls: list[str] = []

    async def fetch_media_saved_status(self, code: str) -> bool:
        self.status_calls.append(code)
        return self.saved_state[code[1:]]


def _image(item: MediaItem) -> MediaItem:
    return item.model_copy(update={"thumbnail_url": f"https://x.fbcdn.net/{item.media_pk}.jpg"})


def _client(**kwargs: object) -> ReviewClient:
    return ReviewClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_image(_post("1", True)), _image(_post("2", True)), _post("3", False)]},
        reel_pages={None: [_image(_reel("4", True))]},
        **kwargs,  # type: ignore[arg-type]
    )


def _service(store: RunStore, client: ReviewClient) -> UnsaveService:
    return UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )


async def _scanned(service: UnsaveService, *, verify_after: bool = True) -> RunReport:
    run_id = service.start_run(
        "creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=verify_after, review=True
    )
    return await service.wait_for_run(run_id)


def _pks(items: list[SavedItemRecord]) -> list[str]:
    return [item.media_pk for item in items]


async def test_review_scan_unsaves_nothing_and_waits_for_the_choice(tmp_path: Path) -> None:
    client = _client()
    report = await _scanned(_service(RunStore(tmp_path / "runs.db"), client))

    assert client.unsave_calls == []
    assert report.phase == RunPhase.REVIEW
    assert report.review is True
    assert report.can_select is True
    assert _pks(report.kept_items) == ["1", "2", "4"]
    assert report.kept_items[0].thumbnail_url == "https://x.fbcdn.net/1.jpg"
    assert report.remaining_items == []
    assert report.initial_saved == CountBreakdown(total=3, posts=2, reels=1)
    assert report.current_saved == CountBreakdown(total=3, posts=2, reels=1)
    assert client.posts_fetch_calls == [None]


async def test_report_lists_found_posts_before_the_scan_ends(tmp_path: Path) -> None:
    client = _client()
    store = RunStore(tmp_path / "runs.db")
    midway: list[RunReport] = []
    read_reels = client.fetch_reels_page

    async def report_then_read(*args: object, **kwargs: object) -> FeedPage:
        midway.extend(store.list_reports())
        return await read_reels(*args, **kwargs)  # type: ignore[arg-type]

    client.fetch_reels_page = report_then_read  # type: ignore[method-assign]
    await _scanned(_service(store, client))

    [report] = midway
    assert report.status == RunStatus.RUNNING
    assert _pks(report.kept_items) == ["1", "2"]
    assert report.can_select is False


async def test_only_selected_items_are_unsaved_and_checked_without_reading_the_profile(
    tmp_path: Path,
) -> None:
    client = _client()
    service = _service(RunStore(tmp_path / "runs.db"), client)
    scanned = await _scanned(service)

    service.start_unsave_selected(scanned.run_id, ["1", "4"], _session())
    report = await service.wait_for_run(scanned.run_id)

    assert client.unsave_calls == ["1", "4"]
    assert client.status_calls == ["P1", "R4"]
    assert client.posts_fetch_calls == [None]
    assert client.reels_fetch_calls == [None]
    assert report.status == RunStatus.SUCCESS
    assert report.phase == RunPhase.COMPLETED
    assert [i.status for i in report.unsaved_items] == [ItemStatus.UNSAVED_VERIFIED] * 2
    assert report.unsaved_items[0].thumbnail_url == "https://x.fbcdn.net/1.jpg"
    assert _pks(report.kept_items) == ["2"]
    assert report.remaining_items == []
    assert report.verification.status == VerificationStatus.COMPLETED
    assert report.current_saved.total == 1

    service.start_unsave_selected(scanned.run_id, ["2"], _session())
    again = await service.wait_for_run(scanned.run_id)
    assert client.unsave_calls == ["1", "4", "2"]
    # The estimate counts one check per picked item, so confirmed items are not read again.
    assert client.status_calls == ["P1", "R4", "P2"]
    assert again.kept_items == []
    assert again.can_select is False


async def test_check_of_selected_items_reports_the_one_that_stayed_saved(tmp_path: Path) -> None:
    client = _client(silent_unsave_pks={"2"})
    service = _service(RunStore(tmp_path / "runs.db"), client)
    scanned = await _scanned(service)

    service.start_unsave_selected(scanned.run_id, ["1", "2"], _session())
    report = await service.wait_for_run(scanned.run_id)

    assert report.status == RunStatus.PARTIAL_SUCCESS
    assert _pks(report.unsaved_items) == ["1"]
    assert [(i.media_pk, i.status) for i in report.remaining_items] == [
        ("2", ItemStatus.STILL_SAVED)
    ]
    assert report.verification.discrepancy_urls == ["https://www.instagram.com/p/P2/"]
    assert _pks(report.kept_items) == ["4"]


async def test_without_verification_no_item_is_read_again(tmp_path: Path) -> None:
    client = _client()
    service = _service(RunStore(tmp_path / "runs.db"), client)
    scanned = await _scanned(service, verify_after=False)

    service.start_unsave_selected(scanned.run_id, ["1"], _session())
    report = await service.wait_for_run(scanned.run_id)
    assert client.status_calls == []
    assert report.status == RunStatus.SUCCESS
    assert report.unsaved_items[0].status == ItemStatus.UNSAVED_UNVERIFIED

    # The later check looks only at what was unsaved and leaves the kept items alone.
    service.start_verify_only(scanned.run_id, _session())
    checked = await service.wait_for_run(scanned.run_id)
    assert client.status_calls == ["P1"]
    assert client.posts_fetch_calls == [None]
    assert checked.unsaved_items[0].status == ItemStatus.UNSAVED_VERIFIED
    assert _pks(checked.kept_items) == ["2", "4"]


async def test_resumed_review_scan_does_not_unsave_what_it_found(tmp_path: Path) -> None:
    client = _client()
    service = _service(RunStore(tmp_path / "runs.db"), client)
    real_reels = client.fetch_reels_page
    failures = [InstagramSafetyAbort(AbortCode.NETWORK_ERROR, "zerwane", retryable_read=False)]

    async def flaky_reels(user_id: str, max_id: str | None = None, page_size: int = 12):
        if failures:
            raise failures.pop()
        return await real_reels(user_id, max_id=max_id, page_size=page_size)

    client.fetch_reels_page = flaky_reels  # type: ignore[method-assign]
    stopped = await _scanned(service)
    assert stopped.phase == RunPhase.ABORTED
    assert stopped.resumable is True
    assert stopped.can_select is False
    with pytest.raises(RunNotResumableError):
        service.start_unsave_selected(stopped.run_id, ["1"], _session())

    service.resume_run(stopped.run_id, _session())
    report = await service.wait_for_run(stopped.run_id)

    assert client.unsave_calls == []
    assert report.phase == RunPhase.REVIEW
    assert _pks(report.kept_items) == ["1", "2", "4"]
    assert report.can_select is True
    assert (report.resumable, report.abort_code, report.abort_reason) == (False, None, None)


async def test_stopped_second_round_does_not_show_the_first_check(tmp_path: Path) -> None:
    client = _client(
        unsave_errors={"4": [InstagramSafetyAbort(AbortCode.NETWORK_ERROR, "HTTP 500", retryable_read=False)]}
    )
    service = _service(RunStore(tmp_path / "runs.db"), client)
    scanned = await _scanned(service)
    service.start_unsave_selected(scanned.run_id, ["1"], _session())
    first = await service.wait_for_run(scanned.run_id)
    assert first.verification.status == VerificationStatus.COMPLETED

    service.start_unsave_selected(scanned.run_id, ["2", "4"], _session())
    stopped = await service.wait_for_run(scanned.run_id)

    assert [(i.media_pk, i.status) for i in stopped.unsaved_items] == [
        ("1", ItemStatus.UNSAVED_VERIFIED),
        ("2", ItemStatus.UNSAVED_UNVERIFIED),
    ]
    assert stopped.verification.status != VerificationStatus.COMPLETED


async def test_stopped_unsaving_resumes_only_the_selected_rest(tmp_path: Path) -> None:
    client = _client(
        unsave_errors={"2": [InstagramSafetyAbort(AbortCode.NETWORK_ERROR, "HTTP 500", retryable_read=False)]}
    )
    service = _service(RunStore(tmp_path / "runs.db"), client)
    scanned = await _scanned(service)

    service.start_unsave_selected(scanned.run_id, ["1", "2"], _session())
    stopped = await service.wait_for_run(scanned.run_id)
    assert stopped.status == RunStatus.PARTIAL_SUCCESS
    assert stopped.resumable is True
    assert _pks(stopped.remaining_items) == ["2"]
    assert _pks(stopped.kept_items) == ["4"]

    service.resume_run(scanned.run_id, _session())
    report = await service.wait_for_run(scanned.run_id)
    assert client.unsave_calls == ["1", "2", "2"]
    assert report.status == RunStatus.SUCCESS
    assert _pks(report.kept_items) == ["4"]


async def test_limited_account_sends_nothing_until_its_pause_ends(tmp_path: Path) -> None:
    client = _client(
        unsave_errors={"2": [InstagramSafetyAbort(AbortCode.RATE_LIMITED, "429", retryable_read=False)]}
    )
    store = RunStore(tmp_path / "runs.db")
    now = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
    users: list[str] = []

    def client_for(session: SessionCookies) -> ReviewClient:
        users.append(session.cookies["ds_user_id"])
        return client

    service = UnsaveService(store, client_for, _zero_governor, now_fn=lambda: now)  # type: ignore[arg-type]
    run_id = (await _scanned(service)).run_id
    service.start_unsave_selected(run_id, ["1", "2"], _session())
    await service.wait_for_run(run_id)

    now += timedelta(minutes=59)
    users.clear()
    before = store.list_reports()
    preset = SafetyPresetName.CONSERVATIVE
    for start in (
        lambda: service.start_run("creator", _session(), preset),
        lambda: service.resume_run(run_id, _session()),
        lambda: service.start_unsave_selected(run_id, ["4"], _session()),
        lambda: service.start_verify_only(run_id, _session()),
    ):
        with pytest.raises(ScanPausedError):
            start()
    with pytest.raises(ScanPausedError):
        await service.refresh_links(run_id, "4", _session())
    assert (users, store.list_reports()) == ([], before)

    other_account = _session().model_copy(update={"cookies": {"sessionid": "x", "ds_user_id": "43"}})
    await service.wait_for_run(service.start_run("creator", other_account, preset, review=True))
    assert users == ["43"]

    now += timedelta(minutes=1)
    service.resume_run(run_id, _session())
    assert (await service.wait_for_run(run_id)).status == RunStatus.SUCCESS


async def test_new_selection_replaces_the_unfinished_one(tmp_path: Path) -> None:
    client = _client(
        unsave_errors={"1": [InstagramSafetyAbort(AbortCode.NETWORK_ERROR, "HTTP 500", retryable_read=False)]}
    )
    service = _service(RunStore(tmp_path / "runs.db"), client)
    scanned = await _scanned(service)
    service.start_unsave_selected(scanned.run_id, ["1", "2"], _session())
    await service.wait_for_run(scanned.run_id)

    service.start_unsave_selected(scanned.run_id, ["4"], _session())
    report = await service.wait_for_run(scanned.run_id)
    assert client.unsave_calls == ["1", "4"]
    assert _pks(report.kept_items) == ["1", "2"]


async def test_selection_is_refused_after_a_safety_stop_or_for_another_account(
    tmp_path: Path,
) -> None:
    client = _client(
        unsave_errors={
            "1": [InstagramSafetyAbort(AbortCode.CHECKPOINT_REQUIRED, "checkpoint", retryable_read=False)]
        }
    )
    service = _service(RunStore(tmp_path / "runs.db"), client)
    scanned = await _scanned(service)

    other = SessionCookies(
        cookies={"sessionid": "x", "ds_user_id": "43", "csrftoken": "y"},
        profile_name="default-release",
        container=None,
    )
    with pytest.raises(RunAccountMismatchError):
        service.start_unsave_selected(scanned.run_id, ["1"], other)
    with pytest.raises(RunNotResumableError):
        service.start_unsave_selected(scanned.run_id, ["not-in-this-run"], _session())

    service.start_unsave_selected(scanned.run_id, ["1"], _session())
    blocked = await service.wait_for_run(scanned.run_id)
    assert blocked.can_select is False
    service._now_fn = lambda: datetime.now(timezone.utc) + timedelta(days=1)
    with pytest.raises(RunNotResumableError):
        service.start_unsave_selected(scanned.run_id, ["2"], _session())
    assert client.unsave_calls == ["1"]


async def test_ordinary_run_offers_no_selection(tmp_path: Path) -> None:
    client = _client(silent_unsave_pks={"1"})
    service = _service(RunStore(tmp_path / "runs.db"), client)
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE)
    report = await service.wait_for_run(run_id)
    assert client.unsave_calls == ["1", "2", "4"]
    assert report.review is False
    assert report.can_select is False
    assert report.kept_items == []
    with pytest.raises(RunNotResumableError):
        service.start_unsave_selected(run_id, ["1"], _session())


async def test_review_scan_with_nothing_saved_just_finishes(tmp_path: Path) -> None:
    client = ReviewClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("1", False)]},
        reel_pages={None: []},
    )
    report = await _scanned(_service(RunStore(tmp_path / "runs.db"), client))
    assert report.status == RunStatus.SUCCESS
    assert report.phase == RunPhase.COMPLETED
    assert report.can_select is False


def test_app_closed_while_unsaving_the_selection_leaves_the_run_resumable(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    run_id = store.create_run("creator", SafetyPresetName.CONSERVATIVE, True, "42", review=True)
    store.update_progress(run_id, phase=RunPhase.UNSAVING, posts_done=True, reels_done=True)

    assert store.recover_interrupted_runs() == 1
    report = store.get_report(run_id)
    assert report is not None
    assert report.resumable is True


async def test_run_closed_between_unsaving_and_checking_is_checked_after_resume(
    tmp_path: Path,
) -> None:
    client = _client()
    store = RunStore(tmp_path / "runs.db")
    service = _service(store, client)
    scanned = await _scanned(service)
    store.select_items(scanned.run_id, ["1"])
    client.saved_state["1"] = False
    store.upsert_saved_item(
        scanned.run_id,
        scanned.kept_items[0].model_copy(
            update={"current_saved": False, "status": ItemStatus.UNSAVED_UNVERIFIED}
        ),
    )
    store.update_progress(scanned.run_id, status=RunStatus.RUNNING, phase=RunPhase.UNSAVING)
    store.recover_interrupted_runs()

    service.resume_run(scanned.run_id, _session())
    report = await service.wait_for_run(scanned.run_id)

    assert client.unsave_calls == []
    assert client.status_calls == ["P1"]
    assert report.phase == RunPhase.COMPLETED
    assert _pks(report.unsaved_items) == ["1"]
    assert _pks(report.kept_items) == ["2", "4"]


def test_database_of_an_older_version_gains_the_review_columns(tmp_path: Path) -> None:
    db = tmp_path / "runs.db"
    store = RunStore(db)
    run_id = store.create_run("creator", SafetyPresetName.CONSERVATIVE, True, "42")
    store.upsert_saved_item(
        run_id,
        SavedItemRecord(
            media_pk="1",
            code="P1",
            kind=MediaKind.POST,
            url="https://www.instagram.com/p/P1/",
            current_saved=True,
            status=ItemStatus.DETECTED_NOT_ATTEMPTED,
        ),
    )
    conn = sqlite3.connect(db)
    conn.execute("ALTER TABLE runs DROP COLUMN review")
    conn.execute("ALTER TABLE saved_items DROP COLUMN selected")
    conn.execute("ALTER TABLE saved_items DROP COLUMN thumbnail_url")
    conn.execute("ALTER TABLE saved_items DROP COLUMN media_json")
    conn.execute("ALTER TABLE saved_index_items DROP COLUMN from_scan")
    conn.commit()
    conn.close()

    report = RunStore(db).get_report(run_id)
    assert report is not None
    assert report.review is False
    assert _pks(report.remaining_items) == ["1"]
    assert report.remaining_items[0].thumbnail_url is None
    assert report.remaining_items[0].media == []


def test_review_run_over_http(tmp_path: Path) -> None:
    client = _client()
    app = create_app(
        db_path=tmp_path / "runs.db",
        cookie_extractor=lambda _p, _c: _session(),
        profile_lister=list,
        client_factory=lambda _s: client,
        governor_factory=_zero_governor,
        frontend_dist_dir=tmp_path / "no-dist",
    )

    def finished(http: TestClient, run_id: str) -> dict:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            body = http.get(f"/api/runs/{run_id}").json()
            if body["status"] != "running" and not app.state.service.has_active_run():
                return body
            time.sleep(0.01)
        raise AssertionError("run did not finish")

    with TestClient(app) as http:
        created = http.post("/api/runs", json={"target_username": "creator", "review": True})
        assert created.status_code == 201
        run_id = created.json()["run_id"]
        scanned = finished(http, run_id)
        assert scanned["phase"] == "review"
        assert client.unsave_calls == []

        assert http.get(f"/api/runs/{run_id}/estimate", params={"count": 2}).json() == {"seconds": 0}
        assert http.get(f"/api/runs/{run_id}/estimate", params={"count": 0}).status_code == 422
        assert http.get("/api/runs/missing/estimate", params={"count": 1}).status_code == 404

        assert http.post(f"/api/runs/{run_id}/unsave", json={"media_pks": []}).status_code == 422
        assert http.post("/api/runs/missing/unsave", json={"media_pks": ["1"]}).status_code == 404
        assert http.post(f"/api/runs/{run_id}/unsave", json={"media_pks": ["9"]}).status_code == 409

        started = http.post(f"/api/runs/{run_id}/unsave", json={"media_pks": ["2"]})
        assert started.status_code == 200
        done = finished(http, run_id)
        assert client.unsave_calls == ["2"]
        assert [i["media_pk"] for i in done["unsaved_items"]] == ["2"]


def test_index_lists_every_author_for_the_name_hints(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "runs.db",
        cookie_extractor=lambda _p, _c: _session(),
        profile_lister=list,
        governor_factory=_zero_governor,
        frontend_dist_dir=tmp_path / "no-dist",
    )
    store: RunStore = app.state.store
    store.get_or_create_saved_index_state("42", "me")
    store.upsert_saved_index_items(
        "42",
        [
            SavedIndexItem(media_pk=str(n), code=f"C{n}", kind=MediaKind.POST, author_username=f"author{n}")
            for n in range(60)
        ],
    )
    with TestClient(app) as http:
        body = http.get("/api/saved-index", params={"viewer_user_id": "42", "limit": 10_000}).json()
    assert len(body["top_authors"]) == 60


async def test_scan_adds_found_posts_to_the_author_index_and_keeps_the_links_of_the_post(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    slides = [MediaFile(image="https://x.fbcdn.net/a.jpg"), MediaFile(video="https://x.fbcdn.net/b.mp4", is_video=True)]
    client = ReviewClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={
            None: [
                _post("1", True).model_copy(update={"media": slides}),
                _post("2", True).model_copy(update={"author_username": "co_author"}),
                _post("3", False),
            ]
        },
        reel_pages={None: [_reel("4", True).model_copy(update={"has_viewer_saved": None})]},
        saved_state={"1": True, "2": True, "3": False},
        detail_media=slides[1:],
    )

    async def saved(_code: str) -> bool:
        return True

    client.fetch_media_saved_status = saved  # type: ignore[method-assign]
    report = await _scanned(_service(store, client))

    assert [i.media for i in report.kept_items] == [slides, [], slides[1:]]
    authors = store.get_saved_index_summary("42").top_authors
    assert [(a.username, a.posts, a.reels) for a in authors] == [("creator", 1, 1), ("co_author", 1, 0)]


async def test_ordinary_scan_leaves_only_posts_that_stayed_saved_in_the_index(tmp_path: Path) -> None:
    client = _client(
        unsave_errors={"2": [InstagramSafetyAbort(AbortCode.NETWORK_ERROR, "x", retryable_read=False)]}
    )
    app = create_app(
        db_path=tmp_path / "runs.db",
        client_factory=lambda _s: client,
        governor_factory=_zero_governor,
        frontend_dist_dir=tmp_path / "no-dist",
    )
    service: UnsaveService = app.state.service
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=False)
    await service.wait_for_run(run_id)

    assert client.unsave_calls[0] == "1"
    assert app.state.store.get_saved_index_summary("42").indexed_count == 1


async def test_run_is_deleted_from_history_but_never_while_it_works(tmp_path: Path) -> None:
    gate = asyncio.Event()
    client = _client(read_gate=gate)
    app = create_app(
        db_path=tmp_path / "runs.db",
        client_factory=lambda _s: client,
        governor_factory=_zero_governor,
        frontend_dist_dir=tmp_path / "no-dist",
    )
    service: UnsaveService = app.state.service
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http:
        run_id = service.start_run(
            "creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=True, review=True
        )
        assert (await http.post(f"/api/runs/{run_id}/delete")).status_code == 409
        gate.set()
        await service.wait_for_run(run_id)

        app.state.store.record_scan_request(1000.0, True)
        assert (await http.post(f"/api/runs/{run_id}/delete")).json() == {"deleted": True}
        assert app.state.store.get_scan_request_times(1000.0) == [(1000.0, True)]
        assert (await http.post(f"/api/runs/{run_id}/delete")).status_code == 404
        assert (await http.get("/api/runs")).json() == []
    with sqlite3.connect(tmp_path / "runs.db") as conn:
        for table in ("saved_items", "seen_media"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
    # What the scan found is still saved, so the index keeps it.
    assert app.state.store.get_saved_index_summary("42").indexed_count == 3


async def test_report_names_the_account_that_ran_the_scan(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    scanned = await _scanned(_service(store, _client()))
    owner = _session().cookies["ds_user_id"]
    assert (scanned.viewer_user_id, scanned.viewer_username) == (owner, None)

    store.get_or_create_saved_index_state(owner, "owner_name")
    store.get_or_create_saved_index_state("43", "somebody_else")
    for report in (store.get_report(scanned.run_id), *store.list_reports()):
        assert report is not None
        assert (report.viewer_user_id, report.viewer_username) == (owner, "owner_name")


async def _app_with_scan(tmp_path: Path, client: ReviewClient, **kwargs: object) -> tuple[FastAPI, str]:
    app = create_app(
        db_path=tmp_path / "runs.db",
        client_factory=lambda _s: client,
        frontend_dist_dir=tmp_path / "no-dist",
        **{"cookie_extractor": lambda _p, _c: _session(), "governor_factory": _zero_governor, **kwargs},  # type: ignore[arg-type]
    )
    return app, (await _scanned(app.state.service)).run_id


def _http(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1")


async def test_expired_links_of_one_post_are_read_again_without_a_scan(tmp_path: Path) -> None:
    client = _client()
    app, run_id = await _app_with_scan(tmp_path, client)
    before = app.state.store.get_report(run_id)
    client.posts_fetch_calls.clear()
    client.status_calls.clear()
    client.detail_media = [
        MediaFile(image=None, video="https://x.fbcdn.net/new.mp4", is_video=True),
        MediaFile(image="https://x.fbcdn.net/new.jpg"),
    ]
    async with _http(app) as http:
        fresh = RunReport.model_validate(
            (await http.post(f"/api/runs/{run_id}/refresh-links/2")).json()
        )

    assert (client.status_calls, client.posts_fetch_calls, client.unsave_calls) == (["P2"], [], [])
    changed = {"thumbnail_url": "https://x.fbcdn.net/new.jpg", "media": client.detail_media}
    expected = [i.model_copy(update=changed) if i.media_pk == "2" else i for i in before.kept_items]
    assert fresh == before.model_copy(update={"kept_items": expected, "updated_at": fresh.updated_at})
    assert app.state.store.get_report(run_id) == fresh


async def test_refresh_is_refused_without_asking_instagram(tmp_path: Path) -> None:
    client = _client()
    cookies = _session()
    app, run_id = await _app_with_scan(tmp_path, client, cookie_extractor=lambda _p, _c: cookies)
    client.status_calls.clear()
    async with _http(app) as http:
        url = f"/api/runs/{run_id}/refresh-links"
        assert (await http.post("/api/runs/missing/refresh-links/2")).status_code == 404
        assert (await http.post(f"{url}/99")).status_code == 409
        cookies = _session().model_copy(update={"cookies": {"sessionid": "x", "ds_user_id": "43"}})
        assert "innego konta" in (await http.post(f"{url}/2")).json()["detail"]
        cookies = _session()
        app.state.store.update_progress(run_id, abort_code=AbortCode.CHECKPOINT_REQUIRED)
        assert (await http.post(f"{url}/2")).status_code == 409
    assert client.status_calls == []


async def test_nothing_else_asks_instagram_during_a_refresh(tmp_path: Path) -> None:
    client = _client()
    app, run_id = await _app_with_scan(tmp_path, client)
    client.detail_media = [MediaFile(image="https://x.fbcdn.net/new.jpg")]
    asked, answer = asyncio.Event(), asyncio.Event()
    original = client.fetch_media_details

    async def slow(code: str) -> tuple[bool, list[MediaFile]]:
        asked.set()
        await answer.wait()
        return await original(code)

    client.fetch_media_details = slow  # type: ignore[method-assign]
    async with _http(app) as http:
        url = f"/api/runs/{run_id}/refresh-links"
        first = asyncio.create_task(http.post(f"{url}/2"))
        await asyncio.wait_for(asked.wait(), 5)
        assert (await http.post(f"{url}/1")).status_code == 409
        assert (await http.post("/api/runs", json={"target_username": "creator"})).status_code == 409
        assert (await http.post(f"/api/runs/{run_id}/delete")).status_code == 409
        tick = await app.state.saved_index_service.trigger_tick(_session())
        assert tick.reason == "scan_active"
        answer.set()
        assert (await first).status_code == 200
        assert (await http.post(f"{url}/1")).status_code == 200


async def test_failed_refresh_keeps_the_old_links_and_reports_an_alarm(tmp_path: Path) -> None:
    client = _client()
    app, run_id = await _app_with_scan(tmp_path, client)
    before = app.state.store.get_report(run_id)

    async def checkpoint(_code: str) -> tuple[bool, list[MediaFile]]:
        raise InstagramSafetyAbort(AbortCode.CHECKPOINT_REQUIRED, "checkpoint", retryable_read=False)

    async with _http(app) as http:
        url = f"/api/runs/{run_id}/refresh-links/2"
        no_links = await http.post(url)
        assert (no_links.status_code, "nie podał linków" in no_links.json()["detail"]) == (502, True)
        assert app.state.store.get_saved_index_summary("42").cooldown_until is None
        client.fetch_media_details = checkpoint  # type: ignore[method-assign]
        client.closed = False
        assert (await http.post(url)).json()["detail"] == "checkpoint"
    assert client.closed is True
    assert app.state.store.get_report(run_id) == before
    assert app.state.store.get_saved_index_summary("42").cooldown_until is not None


async def test_refresh_sends_two_requests_and_both_count_to_the_hourly_limit(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    run_id = (await _scanned(_service(store, _client()))).run_id
    limit = SAFETY_PRESETS[SafetyPresetName.CONSERVATIVE].max_requests_per_hour
    link = {"image_versions2": {"candidates": [{"width": 1, "height": 1, "url": "https://x.fbcdn.net/n.jpg"}]}}
    details = {"xdt_api__v1__media__shortcode__web_info": {"items": [{"has_viewer_saved": True, **link}]}}
    sent: list[int] = []
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    def refresh(already_sent: int) -> tuple[UnsaveService, MockTransport]:
        transport = MockTransport([_html_bootstrap(None), _gql_resp({"data": details})])
        governor = RateGovernor(
            SAFETY_PRESETS[SafetyPresetName.CONSERVATIVE],
            clock=lambda: 1000.0,
            sleep_fn=sleep,
            history=[(900.0, False)] * already_sent,
            on_request=lambda _at, _write: sent.append(1),
        )
        client = InstagramClient(_session(), transport=transport)
        return UnsaveService(store, lambda _s: client, lambda _p: governor), transport

    service, transport = refresh(limit - 2)
    await service.refresh_links(run_id, "2", _session())
    assert (len(transport.calls), len(sent)) == (2, 2)

    service, transport = refresh(limit)
    with pytest.raises(HourlyLimitError, match="59 min"):
        await service.refresh_links(run_id, "2", _session())
    assert (len(transport.calls), len(sent)) == (0, 2)
    assert max(slept) < 10
