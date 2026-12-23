import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend.app.instagram_client import FeedPage, ProfileInfo
from backend.app.models import (
    AbortCode,
    CountBreakdown,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaKind,
    RunPhase,
    RunStatus,
    SafetyPresetName,
    SavedIndexItem,
    SavedIndexPage,
    SavedItemRecord,
    SessionCookies,
    VerificationStatus,
)
from backend.app.rate_limiter import InstagramSafetyAbort, RateGovernor, SafetyConfig
from backend.app.run_store import RunStore
from backend.app.unsave_service import (
    ActiveRunConflictError,
    RunNotResumableError,
    ScanPausedError,
    UnsaveService,
)


def _zero_delay_config(*, max_429_read_retries: int = 2) -> SafetyConfig:
    return SafetyConfig(
        read_delay_range=(0.0, 0.0),
        write_delay_range=(0.0, 0.0),
        pages_per_cooldown=1000,
        page_cooldown_range=(0.0, 0.0),
        writes_per_cooldown=1000,
        write_cooldown_range=(0.0, 0.0),
        max_requests_per_hour=100000,
        max_writes_per_hour=100000,
        max_429_read_retries=max_429_read_retries,
        backoff_base_seconds=0.0,
    )


def _zero_governor(_preset: SafetyPresetName) -> RateGovernor:
    async def no_sleep(_seconds: float) -> None:
        return None

    return RateGovernor(
        _zero_delay_config(),
        clock=lambda: 1000.0,
        sleep_fn=no_sleep,
        rng=random.Random(1),
    )


def _session() -> SessionCookies:
    return SessionCookies(
        cookies={"sessionid": "s_secret", "ds_user_id": "42", "csrftoken": "c_secret"},
        profile_name="default-release",
        container=None,
    )


def _post(pk: str, saved: bool) -> MediaItem:
    return MediaItem(
        media_pk=pk,
        code=f"P{pk}",
        kind=MediaKind.POST,
        url=f"https://www.instagram.com/p/P{pk}/",
        has_viewer_saved=saved,
    )


def _reel(pk: str, saved: bool) -> MediaItem:
    return MediaItem(
        media_pk=pk,
        code=f"R{pk}",
        kind=MediaKind.REEL,
        url=f"https://www.instagram.com/reel/R{pk}/",
        has_viewer_saved=saved,
    )


@dataclass
class FakeInstagramClient:
    profile: ProfileInfo
    post_pages: dict[str | None, list[MediaItem]]
    reel_pages: dict[str | None, list[MediaItem]]
    post_next: dict[str | None, tuple[str | None, bool]] = field(default_factory=dict)
    reel_next: dict[str | None, tuple[str | None, bool]] = field(default_factory=dict)
    saved_state: dict[str, bool] = field(default_factory=dict)
    silent_unsave_pks: set[str] = field(default_factory=set)
    unsave_errors: dict[str, list[Exception]] = field(default_factory=dict)
    detail_media: list[MediaFile] = field(default_factory=list)
    read_gate: asyncio.Event | None = None
    unsave_calls: list[str] = field(default_factory=list)
    unsave_calls_during_verify: list[str] = field(default_factory=list)
    posts_fetch_calls: list[str | None] = field(default_factory=list)
    reels_fetch_calls: list[str | None] = field(default_factory=list)
    closed: bool = False
    in_verify_phase: bool = False

    def __post_init__(self) -> None:
        if not self.saved_state:
            for page in list(self.post_pages.values()) + list(self.reel_pages.values()):
                for item in page:
                    self.saved_state[item.media_pk] = item.has_viewer_saved

    def _materialize(self, items: list[MediaItem]) -> list[MediaItem]:
        return [
            item.model_copy(update={"has_viewer_saved": self.saved_state.get(item.media_pk, item.has_viewer_saved)})
            for item in items
        ]

    async def get_profile(self, username: str) -> ProfileInfo:
        if self.read_gate is not None:
            await self.read_gate.wait()
        return self.profile

    async def fetch_media_details(self, code: str) -> tuple[bool, list[MediaFile]]:
        return await self.fetch_media_saved_status(code), self.detail_media  # type: ignore[attr-defined]

    async def fetch_posts_page(
        self, user_id: str, max_id: str | None = None, count: int = 33
    ) -> FeedPage:
        if self.read_gate is not None:
            await self.read_gate.wait()
        self.posts_fetch_calls.append(max_id)
        raw = self.post_pages.get(max_id, [])
        nxt, more = self.post_next.get(max_id, (None, False))
        return FeedPage(items=self._materialize(raw), next_max_id=nxt, more_available=more)

    async def fetch_reels_page(
        self, user_id: str, max_id: str | None = None, page_size: int = 12
    ) -> FeedPage:
        if self.read_gate is not None:
            await self.read_gate.wait()
        self.reels_fetch_calls.append(max_id)
        raw = self.reel_pages.get(max_id, [])
        nxt, more = self.reel_next.get(max_id, (None, False))
        return FeedPage(items=self._materialize(raw), next_max_id=nxt, more_available=more)

    async def unsave_media(self, media_pk: str) -> None:
        self.unsave_calls.append(media_pk)
        if self.in_verify_phase:
            self.unsave_calls_during_verify.append(media_pk)
        err_queue = self.unsave_errors.get(media_pk)
        if err_queue:
            raise err_queue.pop(0)
        if media_pk not in self.silent_unsave_pks:
            self.saved_state[media_pk] = False

    async def aclose(self) -> None:
        self.closed = True


async def test_full_success_with_posts_reels_and_read_only_verification(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("1", True), _post("2", False)]},
        reel_pages={None: [_reel("3", True), _reel("4", False)]},
    )
    unsave_count_before_verify: list[int] = []

    original_fetch_posts = client.fetch_posts_page

    async def tracking_fetch_posts(user_id: str, max_id: str | None = None, count: int = 33) -> FeedPage:
        if len(client.posts_fetch_calls) >= 1:
            client.in_verify_phase = True
            unsave_count_before_verify.append(len(client.unsave_calls))
        return await original_fetch_posts(user_id, max_id=max_id, count=count)

    client.fetch_posts_page = tracking_fetch_posts  # type: ignore[method-assign]

    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=True)
    report = await service.wait_for_run(run_id)

    assert report.status == RunStatus.SUCCESS
    assert report.phase == RunPhase.COMPLETED
    assert report.scanned_posts == 2
    assert report.scanned_reels == 2
    assert report.initial_saved == CountBreakdown(total=2, posts=1, reels=1)
    assert report.current_saved == CountBreakdown(total=0, posts=0, reels=0)
    assert len(report.unsaved_items) == 2
    assert all(i.status == ItemStatus.UNSAVED_VERIFIED for i in report.unsaved_items)
    assert report.remaining_items == []
    assert report.verification.status == VerificationStatus.COMPLETED
    assert report.verification.verified_saved == CountBreakdown(total=0, posts=0, reels=0)
    assert client.unsave_calls == ["1", "3"]
    assert client.unsave_calls_during_verify == []
    assert len(unsave_count_before_verify) == 1
    assert client.closed is True


async def test_success_when_zero_saved_items_found(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "clean_user", False, False),
        post_pages={None: [_post("1", False)]},
        reel_pages={None: [_reel("2", False)]},
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run("clean_user", _session(), SafetyPresetName.CONSERVATIVE, verify_after=True)
    report = await service.wait_for_run(run_id)

    assert report.status == RunStatus.SUCCESS
    assert report.initial_saved == CountBreakdown(total=0, posts=0, reels=0)
    assert report.current_saved == CountBreakdown(total=0, posts=0, reels=0)
    assert report.unsaved_items == []
    assert report.remaining_items == []
    assert report.verification.status == VerificationStatus.COMPLETED
    assert client.unsave_calls == []
    assert client.closed is True


async def test_handles_over_1000_posts_across_multiple_pages(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    post_pages: dict[str | None, list[MediaItem]] = {}
    post_next: dict[str | None, tuple[str | None, bool]] = {}
    saved_pks = {"15", "300", "650", "999", "1150"}

    idx = 1
    for page_num in range(35):
        cursor = None if page_num == 0 else f"p_{page_num}"
        next_cursor = f"p_{page_num + 1}" if page_num < 34 else None
        items: list[MediaItem] = []
        for _ in range(33):
            pk = str(idx)
            items.append(_post(pk, pk in saved_pks))
            idx += 1
        post_pages[cursor] = items
        post_next[cursor] = (next_cursor, next_cursor is not None)

    client = FakeInstagramClient(
        profile=ProfileInfo("555", "mega_creator", False, True),
        post_pages=post_pages,
        reel_pages={None: []},
        post_next=post_next,
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run("mega_creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=True)
    report = await service.wait_for_run(run_id)

    assert report.status == RunStatus.SUCCESS
    assert report.scanned_posts == 1155
    assert report.scanned_reels == 0
    assert report.initial_saved == CountBreakdown(total=5, posts=5, reels=0)
    assert report.current_saved == CountBreakdown(total=0, posts=0, reels=0)
    assert {i.media_pk for i in report.unsaved_items} == saved_pks
    assert report.remaining_items == []
    assert report.verification.status == VerificationStatus.COMPLETED
    assert report.verification.scanned_posts == 1155


async def test_partial_success_on_mid_run_rate_limit_and_resumes_from_checkpoint(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={
            None: [_post("1", True), _post("2", True)],
            "cur_2": [_post("3", True)],
        },
        post_next={
            None: ("cur_2", True),
            "cur_2": (None, False),
        },
        reel_pages={None: []},
        unsave_errors={
            "2": [InstagramSafetyAbort(AbortCode.RATE_LIMITED, "HTTP 429 rate limit", retryable_read=True)]
        },
    )
    now = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
        now_fn=lambda: now,
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=True)
    first_report = await service.wait_for_run(run_id)

    assert first_report.status == RunStatus.PARTIAL_SUCCESS
    assert first_report.phase == RunPhase.ABORTED
    assert [i.media_pk for i in first_report.unsaved_items] == ["1"]
    assert [i.media_pk for i in first_report.remaining_items] == ["2"]
    assert first_report.abort_code == AbortCode.RATE_LIMITED
    assert first_report.verification.status == VerificationStatus.SKIPPED_ABORT
    assert first_report.resumable is True

    # Resume with the same shared state (429 error already popped)
    client.closed = False
    with pytest.raises(ScanPausedError):
        service.resume_run(run_id, _session())
    now += timedelta(hours=1)
    resumed_id = service.resume_run(run_id, _session())
    assert resumed_id == run_id
    final_report = await service.wait_for_run(run_id)

    assert final_report.status == RunStatus.SUCCESS
    assert final_report.phase == RunPhase.COMPLETED
    assert final_report.scanned_posts == 3
    assert final_report.initial_saved == CountBreakdown(total=3, posts=3, reels=0)
    assert final_report.current_saved == CountBreakdown(total=0, posts=0, reels=0)
    assert {i.media_pk for i in final_report.unsaved_items} == {"1", "2", "3"}
    assert final_report.remaining_items == []
    assert final_report.verification.status == VerificationStatus.COMPLETED
    assert final_report.abort_code is None
    assert final_report.abort_reason is None
    assert final_report.resumable is False
    # Item 1 was unsaved before the resume.
    assert client.unsave_calls.count("1") == 1


async def test_failed_on_checkpoint_keeps_detected_links_red_with_abort_reason(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("1", True), _post("2", True)]},
        reel_pages={None: []},
        unsave_errors={
            "1": [
                InstagramSafetyAbort(
                    AbortCode.CHECKPOINT_REQUIRED,
                    "Instagram wymaga checkpoint_required",
                    retryable_read=False,
                )
            ]
        },
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=True)
    report = await service.wait_for_run(run_id)

    assert report.status == RunStatus.FAILED
    assert report.phase == RunPhase.ABORTED
    assert report.unsaved_items == []
    assert [i.media_pk for i in report.remaining_items] == ["1"]
    assert report.remaining_items[0].status == ItemStatus.UNSAVE_FAILED
    assert report.abort_code == AbortCode.CHECKPOINT_REQUIRED
    assert report.abort_reason and "checkpoint_required" in report.abort_reason
    assert report.verification.status == VerificationStatus.SKIPPED_ABORT
    assert client.closed is True


async def test_deduplicates_shared_reel_and_flags_silent_unsave_failure_during_verification(
    tmp_path: Path,
):
    store = RunStore(tmp_path / "runs.db")
    shared_reel = _reel("pk_shared", True)
    normal_post = _post("pk_ok", True)
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [normal_post, shared_reel]},
        reel_pages={None: [shared_reel]},
        silent_unsave_pks={"pk_shared"},
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=True)
    report = await service.wait_for_run(run_id)

    # The reel was in both feeds.
    assert client.unsave_calls.count("pk_shared") == 1
    assert client.unsave_calls.count("pk_ok") == 1
    assert report.scanned_posts == 1
    assert report.scanned_reels == 1

    # The check found pk_shared still saved.
    assert report.status == RunStatus.PARTIAL_SUCCESS
    assert report.phase == RunPhase.COMPLETED
    assert [i.media_pk for i in report.unsaved_items] == ["pk_ok"]
    assert report.unsaved_items[0].status == ItemStatus.UNSAVED_VERIFIED
    assert [i.media_pk for i in report.remaining_items] == ["pk_shared"]
    assert report.remaining_items[0].status == ItemStatus.STILL_SAVED
    assert report.initial_saved == CountBreakdown(total=2, posts=1, reels=1)
    assert report.current_saved == CountBreakdown(total=1, posts=0, reels=1)
    assert report.verification.status == VerificationStatus.COMPLETED
    assert report.verification.discrepancy_urls == [shared_reel.url]


async def test_repeated_pagination_cursor_aborts_without_infinite_loop(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "loopy", False, True),
        post_pages={
            None: [_post("1", False)],
            "same_cursor": [_post("2", False)],
        },
        post_next={
            None: ("same_cursor", True),
            "same_cursor": ("same_cursor", True),  # the cursor does not move
        },
        reel_pages={None: []},
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run("loopy", _session(), SafetyPresetName.CONSERVATIVE, verify_after=False)
    report = await service.wait_for_run(run_id)

    assert report.status == RunStatus.FAILED
    assert report.abort_code == AbortCode.NETWORK_ERROR
    assert report.resumable is True
    assert report.scanned_posts == 2
    assert client.posts_fetch_calls == [None, "same_cursor"]


async def test_private_unfollowed_profile_aborts_cleanly(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("777", "secret_acct", is_private=True, followed_by_viewer=False),
        post_pages={},
        reel_pages={},
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run("secret_acct", _session(), SafetyPresetName.CONSERVATIVE, verify_after=True)
    report = await service.wait_for_run(run_id)

    assert report.status == RunStatus.FAILED
    assert report.abort_code == AbortCode.PROFILE_PRIVATE
    assert report.abort_reason is not None
    assert report.resumable is False
    assert client.posts_fetch_calls == []
    assert client.closed is True


async def test_single_active_run_lock_and_stop_and_sse_events(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    gate = asyncio.Event()
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("1", True)]},
        reel_pages={None: []},
        read_gate=gate,
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=True)
    assert service.has_active_run() is True

    with pytest.raises(ActiveRunConflictError):
        service.start_run("other", _session(), SafetyPresetName.CONSERVATIVE)

    events = []

    async def collect_events() -> None:
        async for ev in service.subscribe(run_id):
            events.append(ev)

    sub_task = asyncio.create_task(collect_events())
    await asyncio.sleep(0)
    assert service.request_stop(run_id) is True
    gate.set()

    report = await service.wait_for_run(run_id)
    await sub_task

    assert service.has_active_run() is False
    assert report.abort_code == AbortCode.USER_CANCELLED
    assert report.resumable is True
    assert events[-1].event_type == "done"
    assert events[-1].report is not None
    assert events[-1].report.abort_code == AbortCode.USER_CANCELLED


async def test_verify_only_pass_after_disabled_verification(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("1", True)]},
        reel_pages={None: []},
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=False)
    first = await service.wait_for_run(run_id)
    assert first.status == RunStatus.SUCCESS
    assert first.verification.status == VerificationStatus.SKIPPED_DISABLED
    assert first.unsaved_items[0].status == ItemStatus.UNSAVED_UNVERIFIED

    client.closed = False
    client.in_verify_phase = True
    service.start_verify_only(run_id, _session())
    verified = await service.wait_for_run(run_id)

    assert verified.status == RunStatus.SUCCESS
    assert verified.verification.status == VerificationStatus.COMPLETED
    assert verified.unsaved_items[0].status == ItemStatus.UNSAVED_VERIFIED
    assert client.unsave_calls_during_verify == []


async def test_read_429_retries_with_backoff_and_emits_cooldown_event(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("1", False)]},
        reel_pages={None: []},
    )
    read_attempts = 0
    original_fetch_posts = client.fetch_posts_page

    async def flaky_fetch_posts(user_id: str, max_id: str | None = None, count: int = 33) -> FeedPage:
        nonlocal read_attempts
        read_attempts += 1
        if read_attempts == 1:
            raise InstagramSafetyAbort(AbortCode.RATE_LIMITED, "HTTP 429", retryable_read=True)
        return await original_fetch_posts(user_id, max_id=max_id, count=count)

    client.fetch_posts_page = flaky_fetch_posts  # type: ignore[method-assign]

    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=False)
    events = []
    async for ev in service.subscribe(run_id):
        events.append(ev)

    report = await service.wait_for_run(run_id)
    assert report.status == RunStatus.SUCCESS
    assert read_attempts == 2
    assert any(ev.event_type == "cooldown" and ev.phase == RunPhase.COOLDOWN for ev in events)
    assert events[-1].event_type == "done"


async def test_stopping_while_a_scan_waits_out_a_rate_limit_starts_the_pause(tmp_path: Path) -> None:
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: []},
        reel_pages={None: []},
    )
    waiting = asyncio.Event()
    limited = False

    async def limit(user_id: str, max_id: str | None = None, count: int = 33) -> FeedPage:
        nonlocal limited
        limited = True
        raise InstagramSafetyAbort(AbortCode.RATE_LIMITED, "HTTP 429", retryable_read=True)

    async def sleep(_seconds: float) -> None:
        if limited:
            waiting.set()
            await asyncio.Event().wait()

    client.fetch_posts_page = limit  # type: ignore[method-assign]
    service = UnsaveService(
        store=RunStore(tmp_path / "runs.db"),
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=lambda _p: RateGovernor(_zero_delay_config(), sleep_fn=sleep),
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE)
    await asyncio.wait_for(waiting.wait(), 5)
    assert service.request_stop(run_id)
    report = await asyncio.wait_for(service.wait_for_run(run_id), 5)

    assert (report.abort_code, report.resumable) == (AbortCode.USER_CANCELLED, True)
    with pytest.raises(ScanPausedError):
        service.resume_run(run_id, _session())


async def test_wait_after_a_rate_limit_survives_a_killed_process(tmp_path: Path) -> None:
    db = tmp_path / "runs.db"
    now = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: []},
        reel_pages={None: []},
    )
    read_posts = client.fetch_posts_page
    waits: list[float] = []
    waiting = asyncio.Event()

    async def limit(user_id: str, max_id: str | None = None, count: int = 33) -> FeedPage:
        raise InstagramSafetyAbort(AbortCode.RATE_LIMITED, "HTTP 429", retryable_read=True)

    async def sleep(seconds: float) -> None:
        if seconds:
            waits.append(seconds)
            waiting.set()
            await asyncio.Event().wait()

    config = replace(_zero_delay_config(), backoff_base_seconds=60.0)
    client.fetch_posts_page = limit  # type: ignore[method-assign]
    killed = UnsaveService(
        store=RunStore(db),
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=lambda _p: RateGovernor(config, sleep_fn=sleep),
        now_fn=lambda: now,
    )
    run_id = killed.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE)
    await asyncio.wait_for(waiting.wait(), 5)

    store = RunStore(db)
    store.recover_interrupted_runs()
    restarted = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
        now_fn=lambda: now,
    )
    client.fetch_posts_page = read_posts  # type: ignore[method-assign]
    [seconds] = waits
    now += timedelta(seconds=seconds - 1)
    with pytest.raises(ScanPausedError):
        restarted.resume_run(run_id, _session())
    now += timedelta(seconds=1)
    restarted.resume_run(run_id, _session())
    assert (await restarted.wait_for_run(run_id)).status == RunStatus.SUCCESS

    killed.request_stop(run_id)
    await asyncio.wait_for(killed.wait_for_run(run_id), 5)


async def test_resolves_reels_only_unknown_saved_flag_while_skipping_shared_reels(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    shared_reel_in_posts = MediaItem(
        media_pk="pk_shared",
        code="RSHARED",
        kind=MediaKind.REEL,
        url="https://www.instagram.com/reel/RSHARED/",
        has_viewer_saved=True,
    )
    shared_reel_in_clips = MediaItem(
        media_pk="pk_shared",
        code="RSHARED",
        kind=MediaKind.REEL,
        url="https://www.instagram.com/reel/RSHARED/",
        has_viewer_saved=None,
    )
    reels_only_saved = MediaItem(
        media_pk="pk_only",
        code="RONLY",
        kind=MediaKind.REEL,
        url="https://www.instagram.com/reel/RONLY/",
        has_viewer_saved=None,
    )

    saved_state = {"RONLY": True}
    detail_lookups: list[str] = []

    class ReelsDetailClient(FakeInstagramClient):
        async def fetch_reels_page(
            self, user_id: str, max_id: str | None = None, page_size: int = 12
        ) -> FeedPage:
            return FeedPage(
                items=[shared_reel_in_clips, reels_only_saved],
                next_max_id=None,
                more_available=False,
            )

        async def fetch_media_saved_status(self, code: str) -> bool:
            detail_lookups.append(code)
            return saved_state.get(code, False)

        async def unsave_media(self, media_pk: str) -> None:
            await super().unsave_media(media_pk)
            if media_pk == "pk_only":
                saved_state["RONLY"] = False

    client = ReelsDetailClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [shared_reel_in_posts]},
        reel_pages={None: [shared_reel_in_clips, reels_only_saved]},
        saved_state={"pk_shared": True},
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )

    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=True)
    report = await service.wait_for_run(run_id)

    assert report.status == RunStatus.SUCCESS
    assert report.initial_saved == CountBreakdown(total=2, posts=0, reels=2)
    assert report.current_saved == CountBreakdown(total=0, posts=0, reels=0)
    assert set(client.unsave_calls) == {"pk_shared", "pk_only"}
    # The posts pass already had the shared reel, so only RONLY needs a lookup.
    assert detail_lookups == ["RONLY", "RONLY"]  # once in Pass 1, once in Pass 2 read-only verification


async def test_resume_retries_reels_only_item_interrupted_during_detail_lookup(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    reels_only_saved = MediaItem(
        media_pk="pk_only_retry",
        code="RONLY_RETRY",
        kind=MediaKind.REEL,
        url="https://www.instagram.com/reel/RONLY_RETRY/",
        has_viewer_saved=None,
    )
    saved_state = {"RONLY_RETRY": True}
    detail_attempts = 0

    class FlakyDetailClient(FakeInstagramClient):
        async def fetch_reels_page(
            self, user_id: str, max_id: str | None = None, page_size: int = 12
        ) -> FeedPage:
            return FeedPage(items=[reels_only_saved], next_max_id=None, more_available=False)

        async def fetch_media_saved_status(self, code: str) -> bool:
            nonlocal detail_attempts
            detail_attempts += 1
            if detail_attempts == 1:
                raise InstagramSafetyAbort(
                    AbortCode.NETWORK_ERROR,
                    "HTTP 500 during reel detail lookup",
                    retryable_read=False,
                )
            return saved_state.get(code, False)

        async def unsave_media(self, media_pk: str) -> None:
            await super().unsave_media(media_pk)
            if media_pk == "pk_only_retry":
                saved_state["RONLY_RETRY"] = False

    client = FlakyDetailClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: []},
        reel_pages={None: [reels_only_saved]},
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )

    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=True)
    first = await service.wait_for_run(run_id)
    assert first.status == RunStatus.FAILED
    assert first.abort_code == AbortCode.NETWORK_ERROR
    assert first.resumable is True
    assert "pk_only_retry" not in store.get_seen_pks(run_id)

    client.closed = False
    service.resume_run(run_id, _session())
    final = await service.wait_for_run(run_id)
    assert final.status == RunStatus.SUCCESS
    assert [i.media_pk for i in final.unsaved_items] == ["pk_only_retry"]
    assert final.current_saved == CountBreakdown(total=0, posts=0, reels=0)


async def test_non_resumable_checkpoint_abort_cannot_resume_and_stays_non_resumable_after_verify(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("1", True)]},
        reel_pages={None: []},
        unsave_errors={
            "1": [
                InstagramSafetyAbort(
                    AbortCode.CHECKPOINT_REQUIRED,
                    "checkpoint_required",
                    retryable_read=False,
                )
            ]
        },
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=True)
    aborted = await service.wait_for_run(run_id)
    assert aborted.resumable is False
    assert run_id not in service._tasks
    service._now_fn = lambda: datetime.now(timezone.utc) + timedelta(days=1)

    with pytest.raises(RunNotResumableError):
        service.resume_run(run_id, _session())

    client.closed = False
    service.start_verify_only(run_id, _session())
    verified = await service.wait_for_run(run_id)
    assert verified.resumable is False
    assert run_id not in service._tasks


async def test_unsave_service_notifies_on_item_unsaved_once_and_updates_saved_index(
    tmp_path: Path,
) -> None:
    from backend.app.models import SavedIndexItem

    store = RunStore(tmp_path / "runs.db")
    store.get_or_create_saved_index_state("42", "me")
    store.update_saved_index_state("42", total_saved_count=5)
    store.upsert_saved_index_items(
        "42",
        [
            SavedIndexItem(
                media_pk="1", code="POST1", kind=MediaKind.POST, author_username="creator"
            ),
            SavedIndexItem(
                media_pk="2", code="POST2", kind=MediaKind.POST, author_username="other"
            ),
        ],
    )

    events: list[tuple[str, str]] = []

    def _on_unsaved(viewer_id: str, media_pk: str) -> None:
        events.append((viewer_id, media_pk))
        store.remove_saved_index_item(viewer_id, media_pk)

    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("1", True)]},
        reel_pages={None: []},
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
        on_item_unsaved=_on_unsaved,
    )

    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=True)
    report = await service.wait_for_run(run_id)
    assert report.status == RunStatus.SUCCESS
    assert events == [("42", "1")]

    summary = store.get_saved_index_summary("42")
    assert summary.indexed_count == 1
    assert summary.total_saved_count == 4
    assert [a.username for a in summary.top_authors] == ["other"]


async def test_scan_drops_posts_unsaved_in_the_browser_from_the_index(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    # The session check has already read the lower total.
    store.update_saved_index_state("42", total_saved_count=5)
    for viewer in ("42", "77"):
        store.upsert_saved_index_items(
            viewer,
            [
                SavedIndexItem(media_pk=pk, code=pk, kind=MediaKind.POST, author_username="creator")
                for pk in ("1", "2", "3", "other")
            ],
        )
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("1", True), _post("2", False)]},
        reel_pages={None: [_reel("3", None)]},  # type: ignore[arg-type]
    )

    async def fetch_media_saved_status(_code: str) -> bool:
        return False

    client.fetch_media_saved_status = fetch_media_saved_status  # type: ignore[attr-defined]
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE, review=True)
    await service.wait_for_run(run_id)

    left = {pk for pk in ("1", "2", "3", "other") if store.is_in_saved_index("42", pk)}
    assert left == {"1", "other"}
    assert store.get_saved_index_summary("42").total_saved_count == 5
    assert store.get_saved_index_summary("77").indexed_count == 4


async def test_verification_emits_per_page_sse_progress_and_strips_viewer_user_id(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    notified: list[tuple[str, str]] = []
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={
            None: [_post("1", True)],
            "c2": [_post("2", False)],
        },
        post_next={None: ("c2", True), "c2": (None, False)},
        reel_pages={None: [_reel("3", False)]},
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
        on_item_unsaved=lambda vid, pk: notified.append((vid, pk)),
    )

    padded_session = SessionCookies(
        cookies={"sessionid": "s1", "ds_user_id": " 42 ", "csrftoken": "csrf1"},
        profile_name="default-release",
        container=None,
    )
    run_id = service.start_run(
        "creator", padded_session, SafetyPresetName.CONSERVATIVE, verify_after=True
    )
    verification_messages: list[str] = []
    async for evt in service.subscribe(run_id):
        if evt.event_type == "verification":
            verification_messages.append(evt.message)

    assert notified == [("42", "1")]
    # Initial banner + 3 page progress events (2 post pages + 1 reel page).
    assert len(verification_messages) >= 4
    assert any("sprawdzono 2 postów i 1 rolek" in msg for msg in verification_messages)


async def test_crash_during_verification_cooldown_keeps_blocked_run_non_resumable(
    tmp_path: Path,
) -> None:
    db = tmp_path / "runs.db"
    store = RunStore(db)
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("1", True)]},
        reel_pages={None: []},
        unsave_errors={
            "1": [InstagramSafetyAbort(AbortCode.CHECKPOINT_REQUIRED, "checkpoint_required")]
        },
    )
    resumable_after_crash: list[bool] = []
    in_backoff = False

    async def crash_probe_sleep(_seconds: float) -> None:
        if in_backoff and not resumable_after_crash:
            # What a restarted app would decide if this process died right now.
            RunStore(db).recover_interrupted_runs()
            report = store.get_report(run_id)
            assert report is not None
            resumable_after_crash.append(report.resumable)

    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=lambda _p: RateGovernor(
            _zero_delay_config(), clock=lambda: 1000.0, sleep_fn=crash_probe_sleep
        ),
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE)
    aborted = await service.wait_for_run(run_id)
    assert aborted.resumable is False
    service._now_fn = lambda: datetime.now(timezone.utc) + timedelta(days=1)

    async def rate_limited_once(
        user_id: str, max_id: str | None = None, count: int = 33
    ) -> FeedPage:
        nonlocal in_backoff
        if not in_backoff:
            in_backoff = True
            raise InstagramSafetyAbort(AbortCode.RATE_LIMITED, "HTTP 429", retryable_read=True)
        return FeedPage(items=[], next_max_id=None, more_available=False)

    client.fetch_posts_page = rate_limited_once  # type: ignore[method-assign]
    service.start_verify_only(run_id, _session())
    await service.wait_for_run(run_id)

    assert resumable_after_crash == [False]


@pytest.mark.parametrize("broken_next", ["same", None], ids=["repeated", "missing"])
async def test_verification_with_broken_next_cursor_does_not_complete(
    tmp_path: Path, broken_next: str | None
) -> None:
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("1", True)], "same": []},
        reel_pages={None: []},
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run(
        "creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=False
    )
    await service.wait_for_run(run_id)

    client.post_next = {None: ("same", True), "same": (broken_next, True)}
    service.start_verify_only(run_id, _session())
    report = await service.wait_for_run(run_id)

    assert report.verification.status == VerificationStatus.FAILED
    assert [i.status for i in report.unsaved_items] == [ItemStatus.UNSAVED_UNVERIFIED]


async def test_verification_leaves_items_it_did_not_see_unchanged(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("green", True), _post("red", True)]},
        reel_pages={None: []},
        unsave_errors={"red": [InstagramSafetyAbort(AbortCode.NETWORK_ERROR, "timeout")]},
    )
    notified: list[str] = []
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
        on_item_unsaved=lambda _viewer, pk: notified.append(pk),
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE)
    await service.wait_for_run(run_id)

    client.post_pages = {None: []}
    service.start_verify_only(run_id, _session())
    report = await service.wait_for_run(run_id)

    assert [(i.media_pk, i.status) for i in report.unsaved_items] == [
        ("green", ItemStatus.UNSAVED_UNVERIFIED)
    ]
    assert [(i.media_pk, i.status) for i in report.remaining_items] == [
        ("red", ItemStatus.UNSAVE_FAILED)
    ]
    assert report.current_saved == CountBreakdown(total=1, posts=1, reels=0)
    assert report.status == RunStatus.PARTIAL_SUCCESS
    assert notified == ["green"]


async def test_retry_pause_after_a_network_error_names_the_real_reason(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: []},
        reel_pages={None: []},
    )
    errors = [InstagramSafetyAbort(AbortCode.NETWORK_ERROR, "Brak sieci.", retryable_read=True)]
    original_fetch_posts = client.fetch_posts_page

    async def flaky_fetch_posts(
        user_id: str, max_id: str | None = None, count: int = 33
    ) -> FeedPage:
        if errors:
            raise errors.pop()
        return await original_fetch_posts(user_id, max_id=max_id, count=count)

    client.fetch_posts_page = flaky_fetch_posts  # type: ignore[method-assign]
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run(
        "creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=False
    )
    pauses = [
        ev.message async for ev in service.subscribe(run_id) if ev.event_type == "cooldown"
    ]

    report = store.get_report(run_id)
    assert report is not None
    assert report.status == RunStatus.SUCCESS
    assert [m.startswith("Brak sieci.") for m in pauses] == [True]


@pytest.mark.parametrize("stop_during_wait", [False, True], ids=["counted", "stopped"])
async def test_extra_client_request_waits_for_the_limiter(
    tmp_path: Path, stop_during_wait: bool
) -> None:
    store = RunStore(tmp_path / "runs.db")

    class FallbackClient(FakeInstagramClient):
        async def unsave_media(self, media_pk: str) -> None:
            if stop_during_wait:
                service.request_stop(run_id)
            await self.before_extra_request(True)  # type: ignore[attr-defined]
            await super().unsave_media(media_pk)

    client = FallbackClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("1", True)]},
        reel_pages={None: []},
    )
    writes: list[bool] = []

    async def no_sleep(_seconds: float) -> None:
        return None

    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=lambda _p: RateGovernor(
            _zero_delay_config(),
            clock=lambda: 1000.0,
            sleep_fn=no_sleep,
            on_request=lambda _at, is_write: writes.append(is_write) if is_write else None,
        ),
    )
    run_id = service.start_run(
        "creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=False
    )
    report = await service.wait_for_run(run_id)

    if stop_during_wait:
        assert report.abort_code == AbortCode.USER_CANCELLED
        assert report.remaining_items[0].status == ItemStatus.DETECTED_NOT_ATTEMPTED
        assert client.unsave_calls == []
    else:
        assert report.status == RunStatus.SUCCESS
        assert writes == [True, True]


@pytest.mark.parametrize(
    ("code", "still_resumable"),
    [(AbortCode.CHECKPOINT_REQUIRED, False), (AbortCode.NETWORK_ERROR, True)],
)
async def test_verify_only_alarm_takes_away_resume(
    tmp_path: Path, code: AbortCode, still_resumable: bool
) -> None:
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("1", True)]},
        reel_pages={None: []},
        unsave_errors={"1": [InstagramSafetyAbort(AbortCode.NETWORK_ERROR, "timeout")]},
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE)
    assert (await service.wait_for_run(run_id)).resumable is True

    async def failing_fetch(
        user_id: str, max_id: str | None = None, count: int = 33
    ) -> FeedPage:
        raise InstagramSafetyAbort(code, "stop")

    client.fetch_posts_page = failing_fetch  # type: ignore[method-assign]
    service.start_verify_only(run_id, _session())
    report = await service.wait_for_run(run_id)

    assert report.resumable is still_resumable


async def test_live_error_counter_skips_items_that_are_only_waiting(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("ok", True), _post("bad", True)]},
        reel_pages={None: []},
        unsave_errors={"bad": [InstagramSafetyAbort(AbortCode.NETWORK_ERROR, "timeout")]},
    )

    async def no_sleep(_seconds: float) -> None:
        return None

    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=lambda _p: RateGovernor(
            replace(_zero_delay_config(), writes_per_cooldown=1),
            clock=lambda: 1000.0,
            sleep_fn=no_sleep,
        ),
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE)
    events = [ev async for ev in service.subscribe(run_id)]

    # The pause before "bad" is no error, only its failure is.
    assert [ev.failed_count for ev in events if ev.event_type == "cooldown"] == [0]
    assert [ev.failed_count for ev in events if ev.event_type == "item"] == [0, 1]


async def test_resumed_run_does_not_count_waiting_items_as_errors(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    run_id = store.create_run("creator", SafetyPresetName.CONSERVATIVE, verify_after=False)
    for pk, status in (
        ("waiting", ItemStatus.DETECTED_NOT_ATTEMPTED),
        ("failed", ItemStatus.UNSAVE_FAILED),
    ):
        item = _post(pk, True)
        store.upsert_saved_item(
            run_id,
            SavedItemRecord(
                media_pk=pk,
                code=item.code,
                kind=item.kind,
                url=item.url,
                initial_saved=True,
                current_saved=True,
                status=status,
            ),
        )
    store.finalize_run(
        run_id, RunStatus.FAILED, RunPhase.ABORTED, AbortCode.NETWORK_ERROR, "x", resumable=True
    )
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: []},
        reel_pages={None: []},
    )
    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
    )

    service.resume_run(run_id, _session())
    first = await anext(service.subscribe(run_id))
    await service.wait_for_run(run_id)

    assert (first.detected_saved, first.failed_count) == (2, 1)


async def test_page_opened_during_a_pause_gets_the_pause_with_the_time_left(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    client = FakeInstagramClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [], "p2": []},
        reel_pages={None: []},
    )
    client.post_next = {None: ("p2", True)}
    pause_started, pause_over = asyncio.Event(), asyncio.Event()

    async def sleep(seconds: float) -> None:
        if seconds == 100.0:
            pause_started.set()
            await pause_over.wait()

    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=lambda _p: RateGovernor(
            replace(
                _zero_delay_config(), pages_per_cooldown=2, page_cooldown_range=(100.0, 100.0)
            ),
            clock=lambda: 1000.0,
            sleep_fn=sleep,
        ),
    )
    run_id = service.start_run(
        "creator", _session(), SafetyPresetName.CONSERVATIVE, verify_after=False
    )
    await pause_started.wait()
    await asyncio.sleep(0.05)

    stream = service.subscribe(run_id)
    first = await asyncio.wait_for(anext(stream), timeout=2.0)
    pause_over.set()
    rest = [ev async for ev in stream]

    assert first.event_type == "cooldown"
    assert first.phase == RunPhase.COOLDOWN
    assert first.cooldown_seconds is not None
    assert 90.0 < first.cooldown_seconds < 100.0
    assert rest[-1].event_type == "done"


@pytest.mark.parametrize(
    ("in_list", "complete", "asked"),
    [
        (["1", "3"], True, ["R3", "R5"]),  # R5 is known from an earlier scan only
        (["1", "3"], False, ["R3", "R4", "R5"]),
        (["3"], True, ["R3", "R4", "R5"]),  # the list misses post 1, which the grid shows as saved
    ],
    ids=["complete", "incomplete", "misses a saved post"],
)
async def test_with_a_complete_index_a_scan_asks_only_about_the_reels_in_it(
    tmp_path: Path, in_list: list[str], complete: bool, asked: list[str]
) -> None:
    store = RunStore(tmp_path / "runs.db")

    def indexed(pk: str) -> SavedIndexItem:
        return SavedIndexItem(
            media_pk=pk, code=f"R{pk}", kind=MediaKind.REEL, author_username="creator"
        )

    store.upsert_saved_index_items("42", [indexed(pk) for pk in in_list])
    store.upsert_saved_index_items("42", [indexed("5")], from_scan=True)
    lookups: list[str] = []

    class ReelsClient(FakeInstagramClient):
        async def fetch_saved_posts_page(self, max_id: str | None = None) -> SavedIndexPage:
            return SavedIndexPage(items=[], next_max_id=max_id, more_available=False)

        async def fetch_reels_page(
            self, user_id: str, max_id: str | None = None, page_size: int = 12
        ) -> FeedPage:
            reels = [_reel(pk, None) for pk in ("3", "4", "5")]  # type: ignore[arg-type]
            return FeedPage(items=reels, next_max_id=None, more_available=False)

        async def fetch_media_saved_status(self, code: str) -> bool:
            lookups.append(code)
            return code == "R3"

    client = ReelsClient(
        profile=ProfileInfo("555", "creator", False, True),
        post_pages={None: [_post("1", True)]},
        reel_pages={},
    )

    async def read_new_saved_posts(
        viewer_user_id: str, read_page: Callable[[str | None], Awaitable[SavedIndexPage]]
    ) -> bool:
        assert viewer_user_id == "42"
        await read_page(None)
        return complete

    service = UnsaveService(
        store=store,
        client_factory=lambda _s: client,  # type: ignore[arg-type, return-value]
        governor_factory=_zero_governor,
        read_new_saved_posts=read_new_saved_posts,
    )
    run_id = service.start_run("creator", _session(), SafetyPresetName.CONSERVATIVE, review=True)
    messages = [event.message async for event in service.subscribe(run_id)]
    report = await service.wait_for_run(run_id)

    assert lookups == asked
    assert messages.count("Doczytywanie nowych zapisanych...") == 1
    assert (report.scanned_posts, report.scanned_reels) == (1, 3)
    assert {item.media_pk for item in report.kept_items} == {"1", "3"}
