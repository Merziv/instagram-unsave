from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from backend.app.models import (
    AbortCode,
    MediaKind,
    SavedIndexItem,
    SavedIndexPage,
    SavedIndexTickResponse,
    SessionCookies,
)
from backend.app.rate_limiter import InstagramSafetyAbort
from backend.app.run_store import RunStore
from backend.app.saved_index_service import SavedIndexService


EXPIRED_CURSOR = InstagramSafetyAbort(
    AbortCode.NETWORK_ERROR, "Instagram zwrócił nieoczekiwany błąd (HTTP 400: fail)."
)


def _session(user_id: str = "99") -> SessionCookies:
    return SessionCookies(
        cookies={"sessionid": "s1", "ds_user_id": user_id, "csrftoken": "csrf1"},
        profile_name="default-release",
        container=None,
    )


def _item(pk: str, author: str, kind: MediaKind = MediaKind.POST) -> SavedIndexItem:
    return SavedIndexItem(
        media_pk=pk,
        code=f"CODE_{pk}",
        kind=kind,
        author_username=author,
        author_user_id=f"u_{author}",
    )


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 21, 18, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: Any) -> None:
        self.now = self.now + timedelta(**kwargs)


class FakeSavedClient:
    def __init__(
        self,
        pages: dict[str | None, SavedIndexPage | Exception],
        *,
        on_fetch: Any = None,
    ) -> None:
        self.pages = dict(pages)
        self.calls: list[tuple[str | None, int]] = []
        self.closed = False
        self._on_fetch = on_fetch

    async def fetch_saved_posts_page(
        self, max_id: str | None = None, *, count: int = 50
    ) -> SavedIndexPage:
        self.calls.append((max_id, count))
        if self._on_fetch is not None:
            res = self._on_fetch(max_id, count)
            if asyncio.iscoroutine(res):
                await res
        entry = self.pages[max_id]
        if isinstance(entry, Exception):
            raise entry
        return entry

    async def aclose(self) -> None:
        self.closed = True


def _page(*items: SavedIndexItem, next_max_id: str | None = None) -> SavedIndexPage:
    return SavedIndexPage(
        items=list(items), next_max_id=next_max_id, more_available=next_max_id is not None
    )


def _service(store: RunStore, client: Any, clock: FakeClock, **options: Any) -> SavedIndexService:
    return SavedIndexService(
        store=store,
        client_factory=client if callable(client) else lambda _s: client,
        has_active_scan=options.pop("has_active_scan", lambda: False),
        now_fn=clock,
        **options,
    )


async def _tick(svc: SavedIndexService, user_id: str = "99") -> SavedIndexTickResponse:
    response = await svc.trigger_tick(_session(user_id))
    await svc.wait_until_idle()
    return response


async def _ticks(svc: SavedIndexService, clock: FakeClock, count: int, **gap: Any) -> None:
    for _ in range(count):
        clock.advance(**(gap or {"minutes": 5}))
        await _tick(svc)


def _cursors(client: FakeSavedClient) -> list[str | None]:
    return [cursor for cursor, _count in client.calls]


async def test_a_tick_reads_one_page_and_the_next_one_waits_half_a_minute(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    client = FakeSavedClient(
        {
            None: _page(_item("p1", "alice"), _item("p2", "bob", MediaKind.REEL), next_max_id="C1"),
            "C1": _page(_item("p3", "alice"), next_max_id="C2"),
        }
    )
    svc = _service(store, client, clock)

    assert (await _tick(svc)).started is True
    assert client.calls == [(None, 50)]
    assert client.closed is True
    summary = svc.get_summary("99")
    assert (summary.indexed_count, summary.requests_last_24h, summary.running) == (2, 1, False)

    # Also after a restart of the app.
    svc = _service(store, client, clock)
    clock.advance(seconds=29)
    refused = await _tick(svc)
    assert (refused.started, refused.reason) == (False, "too_soon")
    clock.advance(seconds=1)
    assert (await _tick(svc)).started is True
    assert _cursors(client) == [None, "C1"]


async def test_the_history_goes_on_between_checks_for_new_posts(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    pages = {f"C{i}": _page(_item(f"p{i}", "alice"), next_max_id=f"C{i + 1}") for i in range(1, 60)}
    client = FakeSavedClient({None: _page(_item("p0", "alice"), next_max_id="C1"), **pages})
    svc = _service(store, client, clock)

    await _ticks(svc, clock, 38)

    # The first page of the history is also the first check. The next one comes 3 h later.
    assert _cursors(client) == [None, *(f"C{i}" for i in range(1, 36)), None, "C36"]


async def test_requests_of_the_last_day_do_not_stop_the_next_one(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    store.update_saved_index_state("99", tail_cursor="DEEP")
    for minutes in range(5, 505, 5):
        store.record_saved_index_request(
            "99", "head", now_iso=(clock() - timedelta(minutes=minutes)).isoformat()
        )
    client = FakeSavedClient({"DEEP": _page(_item("p1", "alice"))})
    svc = _service(store, client, clock)

    assert (await _tick(svc)).started is True
    assert svc.get_summary("99").requests_last_24h == 101


async def test_a_complete_index_asks_only_for_new_posts_every_three_hours(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    # An account with nothing saved, where the first post comes later.
    client = FakeSavedClient({None: _page()})
    svc = _service(store, client, clock)
    await _tick(svc)
    assert svc.get_summary("99").tail_complete is True

    client.pages[None] = _page(_item("first", "alice"))
    await _ticks(svc, clock, 35)
    assert _cursors(client) == [None]
    refused = await _tick(svc)
    assert (refused.started, refused.reason) == (False, "up_to_date")

    await _ticks(svc, clock, 1)
    assert _cursors(client) == [None, None]
    assert svc.get_summary("99").indexed_count == 1


async def test_rate_limit_stops_all_requests_for_24_hours(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    client = FakeSavedClient(
        {None: InstagramSafetyAbort(AbortCode.RATE_LIMITED, "HTTP 429 rate limit", retryable_read=True)}
    )
    svc = _service(store, client, clock)

    await _tick(svc)
    assert client.closed is True
    summary = svc.get_summary("99")
    assert summary.last_error == "HTTP 429 rate limit"
    assert summary.scan_paused_until == (clock.now + timedelta(hours=1)).isoformat()

    await _ticks(svc, clock, 287)
    assert svc.get_summary("99").scan_paused_until is None
    assert len(client.calls) == 1
    assert (await _tick(svc)).reason == "cooldown_active"

    await _ticks(svc, clock, 1)
    assert len(client.calls) == 2


async def test_index_waits_as_long_as_a_scan_that_hit_the_limit(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    client = FakeSavedClient({None: _page(_item("p1", "alice"))})
    svc = _service(store, client, clock)
    store.record_limit_wait("99", clock.now + timedelta(seconds=60))

    assert (await _tick(svc)).reason == "cooldown_active"
    clock.advance(seconds=60)
    assert (await _tick(svc)).started is True


async def test_other_errors_pause_for_an_hour_and_keep_the_place(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    client = FakeSavedClient(
        {
            None: _page(_item("p1", "alice"), next_max_id="C1"),
            "C1": InstagramSafetyAbort(AbortCode.NETWORK_ERROR, "Instagram zwrócił nieoczekiwany błąd (HTTP 503)."),
        }
    )
    svc = _service(store, client, clock)

    await _ticks(svc, clock, 2)
    assert "HTTP 503" in (svc.get_summary("99").last_error or "")
    assert svc.get_summary("99").scan_paused_until is None
    client.pages["C1"] = _page(_item("p2", "bob"))
    await _ticks(svc, clock, 11)
    assert _cursors(client) == [None, "C1"]

    await _ticks(svc, clock, 1)
    assert _cursors(client) == [None, "C1", "C1"]
    summary = svc.get_summary("99")
    assert (summary.tail_complete, summary.indexed_count, summary.last_error) == (True, 2, None)


@pytest.mark.parametrize(
    "dead_page",
    [
        EXPIRED_CURSOR,
        _page(next_max_id="C2"),
        _page(next_max_id="C1"),
    ],
    ids=["expired", "repeats itself", "goes back"],
)
async def test_dead_tail_cursor_restarts_the_history_from_the_top_after_an_hour(
    tmp_path: Path, dead_page: SavedIndexPage | Exception
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    client = FakeSavedClient(
        {
            None: _page(_item("k1", "alice"), next_max_id="C1"),
            "C1": _page(_item("k2", "alice"), next_max_id="C2"),
            "C2": dead_page,
        }
    )
    svc = _service(store, client, clock)

    await _ticks(svc, clock, 3)
    assert _cursors(client) == [None, "C1", "C2"]
    assert "od początku" in (svc.get_summary("99").last_error or "")

    client.pages["C2"] = _page(_item("deep", "bob"))
    await _ticks(svc, clock, 11)
    assert len(client.calls) == 3
    await _ticks(svc, clock, 3)
    assert _cursors(client)[3:] == [None, "C1", "C2"]
    summary = svc.get_summary("99")
    assert (summary.tail_complete, summary.indexed_count, summary.last_error) == (True, 3, None)


async def test_opens_a_database_where_an_older_version_gave_up_on_the_cursor(tmp_path: Path) -> None:
    db = tmp_path / "runs.db"
    RunStore(db)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "ALTER TABLE saved_index_state ADD COLUMN cursor_expired INTEGER NOT NULL DEFAULT 1"
        )
    client = FakeSavedClient({None: _page(_item("p1", "alice"))})
    svc = _service(RunStore(db), client, FakeClock())
    await _tick(svc)
    assert svc.get_summary("99").tail_complete is True


async def test_a_scan_cancels_the_request_and_blocks_the_next_ones(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    scan_active = False
    fetch_started = asyncio.Event()

    async def _blocking_fetch(_cursor: str | None, _count: int) -> None:
        fetch_started.set()
        await asyncio.sleep(10.0)

    store.update_saved_index_state("99", tail_cursor="C1")
    store.record_saved_index_request("99", "head", now_iso=clock().isoformat())
    client = FakeSavedClient({"C1": _page(_item("p1", "alice"))}, on_fetch=_blocking_fetch)
    svc = _service(store, client, clock, has_active_scan=lambda: scan_active)

    assert (await svc.trigger_tick(_session("99"))).started is True
    await asyncio.wait_for(fetch_started.wait(), timeout=2.0)
    scan_active = True
    await svc.pause_and_wait(timeout=2.0)

    assert client.closed is True
    assert svc.is_running() is False
    assert svc.get_summary("99").indexed_count == 0
    assert svc.get_summary("99").cooldown_until is None
    assert store.get_or_create_saved_index_state("99").tail_cursor == "C1"

    clock.advance(minutes=5)
    assert (await _tick(svc)).reason == "scan_active"
    assert len(client.calls) == 1


async def test_turning_the_index_off_cancels_the_request(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    fetch_started = asyncio.Event()

    async def _blocking_fetch(_cursor: str | None, _count: int) -> None:
        fetch_started.set()
        await asyncio.sleep(10.0)

    client = FakeSavedClient({None: _page(_item("a1", "author_a"))}, on_fetch=_blocking_fetch)
    svc = _service(store, client, clock)
    await svc.trigger_tick(_session("99"))
    await asyncio.wait_for(fetch_started.wait(), timeout=2.0)

    updated = await svc.set_auto_enabled("99", False)
    assert (updated.auto_enabled, updated.running) == (False, False)
    assert client.closed is True
    clock.advance(minutes=5)
    assert (await _tick(svc)).reason == "auto_disabled"


async def test_accounts_have_separate_indexes_and_never_send_at_the_same_time(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    in_flight: set[str] = set()
    overlap_detected = False
    a_entered = asyncio.Event()

    def _slow_fetch(user_id: str, seconds: float) -> Any:
        async def _fetch(_cursor: str | None, _count: int) -> None:
            nonlocal overlap_detected
            overlap_detected = overlap_detected or bool(in_flight)
            in_flight.add(user_id)
            if user_id == "11":
                a_entered.set()
            try:
                await asyncio.sleep(seconds)
            finally:
                in_flight.discard(user_id)

        return _fetch

    client_a = FakeSavedClient({None: _page(_item("a1", "auth_a"))}, on_fetch=_slow_fetch("11", 10.0))
    client_b = FakeSavedClient({None: _page(_item("b1", "auth_b"))}, on_fetch=_slow_fetch("22", 0.05))
    svc = _service(
        store, lambda s: client_a if s.cookies["ds_user_id"] == "11" else client_b, clock
    )

    assert (await svc.trigger_tick(_session("11"))).started is True
    await asyncio.wait_for(a_entered.wait(), timeout=2.0)
    first, second = await asyncio.gather(
        svc.trigger_tick(_session("22")), svc.trigger_tick(_session("22"))
    )
    await svc.wait_until_idle()

    assert sorted([first.started, second.started]) == [False, True]
    assert client_a.closed is True
    assert client_b.closed is True
    assert len(client_b.calls) == 1
    assert overlap_detected is False
    assert svc.get_summary("11").top_authors == []
    assert [a.username for a in svc.get_summary("22").top_authors] == ["auth_b"]


async def test_new_posts_are_read_down_to_a_page_of_known_ones_before_the_history(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    store.upsert_saved_index_items("99", [_item("old", "alice"), _item("burst1_top", "bob")])
    store.update_saved_index_state("99", head_gap_cursor="GAP_OF_BURST_1", tail_cursor="DEEP")
    client = FakeSavedClient(
        {
            None: _page(_item("n1", "bob"), next_max_id="N2"),
            "N2": _page(_item("n2", "bob"), next_max_id="N3"),
            "N3": _page(_item("n3", "bob"), _item("burst1_top", "bob"), next_max_id="X"),
            "X": _page(_item("burst1_top", "bob"), next_max_id="X2"),
            "GAP_OF_BURST_1": _page(_item("burst1_rest", "bob"), _item("old", "alice"), next_max_id="Y"),
            "Y": _page(_item("old", "alice"), next_max_id="Y2"),
            "DEEP": _page(_item("deep", "eve")),
        }
    )
    svc = _service(store, client, clock)

    await _ticks(svc, clock, 7)

    assert _cursors(client) == [None, "N2", "N3", "X", "GAP_OF_BURST_1", "Y", "DEEP"]
    assert svc.get_summary("99").indexed_count == 7
    assert store.get_or_create_saved_index_state("99").head_gap_cursor is None


@pytest.mark.parametrize(
    "dead_page", [EXPIRED_CURSOR, _page(next_max_id="DEAD")], ids=["expired", "repeats itself"]
)
async def test_dead_gap_cursor_restarts_the_history_because_its_posts_are_missing(
    tmp_path: Path, dead_page: SavedIndexPage | Exception
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    store.upsert_saved_index_items("99", [_item("old", "alice")])
    store.update_saved_index_state("99", head_gap_cursor="OLDER_GAP\nDEAD", tail_complete=True)
    store.record_saved_index_request("99", "head", now_iso=clock().isoformat())
    client = FakeSavedClient({"DEAD": dead_page, None: _page(_item("in_gap", "bob"))})
    svc = _service(store, client, clock)

    await _ticks(svc, clock, 1)
    assert svc.get_summary("99").tail_complete is False
    await _ticks(svc, clock, 1, hours=1)

    assert _cursors(client) == ["DEAD", None]
    assert svc.get_summary("99").tail_complete is True


async def test_expired_pause_clears_its_error_also_when_the_index_is_off(tmp_path: Path) -> None:
    clock = FakeClock()
    svc = _service(RunStore(tmp_path / "runs.db"), FakeSavedClient({}), clock)
    svc.record_safety_cooldown("99", "HTTP 429 rate limit")
    await svc.set_auto_enabled("99", False)
    assert svc.get_summary("99").cooldown_until is not None
    assert svc.get_summary("99").last_error == "HTTP 429 rate limit"

    clock.advance(hours=25)
    after_expiry = svc.get_summary("99")
    assert after_expiry.cooldown_until is None
    assert after_expiry.last_error is None


async def test_posts_added_by_a_scan_do_not_hide_newer_saves_from_the_background_index(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    store.upsert_saved_index_items("99", [_item("scanned", "alice")], from_scan=True)
    client = FakeSavedClient({None: _page(_item("new", "bob"), _item("old", "bob"))})
    svc = _service(store, client, clock)
    await _tick(svc)
    assert svc.get_summary("99").tail_complete is True

    client.pages[None] = _page(_item("n1", "bob"), _item("scanned", "alice"), next_max_id="P2")
    client.pages["P2"] = _page(_item("n2", "bob"), _item("new", "bob"), next_max_id="P3")
    await _ticks(svc, clock, 1, hours=3)
    await _ticks(svc, clock, 1)
    assert _cursors(client) == [None, None, "P2"]
    assert svc.get_summary("99").indexed_count == 5
    # The list has now shown this post too, so from here on it counts as known.
    assert store.get_saved_index_known_pks("99", ["scanned"]) == {"scanned"}
    store.upsert_saved_index_items("99", [_item("scanned", "alice")], from_scan=True)
    assert store.get_saved_index_known_pks("99", ["scanned"]) == {"scanned"}


def _complete_index(store: RunStore, total: int = 2) -> None:
    store.upsert_saved_index_items("99", [_item("k1", "alice"), _item("k2", "bob")])
    store.update_saved_index_state("99", tail_complete=True, total_saved_count=total)


async def test_a_scan_reads_new_saves_down_to_a_page_of_known_posts(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    _complete_index(store, total=4)
    client = FakeSavedClient(
        {
            None: _page(_item("n1", "eve"), next_max_id="G"),
            "G": _page(_item("n2", "eve"), _item("k1", "alice"), next_max_id="X"),
            "X": _page(_item("k1", "alice"), _item("k2", "bob"), next_max_id="Y"),
        }
    )
    svc = _service(store, client, FakeClock())

    assert await svc.read_new_posts("99", client.fetch_saved_posts_page) is True
    assert _cursors(client) == [None, "G", "X"]
    assert store.get_saved_index_known_pks("99", ["n1", "n2"]) == {"n1", "n2"}
    assert svc.get_summary("99").requests_last_24h == 3


async def test_a_post_saved_again_does_not_hide_the_new_ones_below_it(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    _complete_index(store)
    client = FakeSavedClient(
        {
            None: _page(_item("n1", "eve"), _item("k2", "bob"), next_max_id="G"),
            "G": _page(_item("n2", "eve"), _item("k1", "alice")),
        }
    )
    await _service(store, client, FakeClock()).read_new_posts("99", client.fetch_saved_posts_page)
    assert store.get_saved_index_known_pks("99", ["n1", "n2"]) == {"n1", "n2"}


async def test_a_cursor_from_an_earlier_check_is_not_a_loop(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    client = FakeSavedClient(
        {
            None: _page(_item("a", "alice"), _item("b", "bob"), next_max_id="AFTER_B"),
            "AFTER_B": _page(_item("c", "bob"), next_max_id="AFTER_C"),
            "AFTER_C": _page(_item("d", "bob")),
        }
    )
    svc = _service(store, client, clock)
    await _ticks(svc, clock, 3)

    # One post removed and one saved, so the first page ends at the same place as before.
    for new in ("n1", "n2"):
        client.pages[None] = _page(_item(new, "eve"), _item("b", "bob"), next_max_id="AFTER_B")
        await _ticks(svc, clock, 1, hours=3)
        await _ticks(svc, clock, 1)
        summary = svc.get_summary("99")
        assert (summary.tail_complete, summary.last_error) == (True, None)
    assert _cursors(client)[3:] == [None, "AFTER_B", None, "AFTER_B"]


async def test_reading_new_posts_down_to_the_end_of_the_list_completes_the_history(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    store.upsert_saved_index_items("99", [_item("k1", "alice")])
    store.update_saved_index_state("99", tail_cursor="DEEP")
    client = FakeSavedClient(
        {
            None: _page(_item("n1", "bob"), _item("k1", "alice"), next_max_id="G"),
            "G": _page(_item("deep", "bob")),
        }
    )
    svc = _service(store, client, clock)
    await _ticks(svc, clock, 2)
    assert svc.get_summary("99").tail_complete is True
    clock.advance(minutes=5)
    assert (await _tick(svc)).reason == "up_to_date"


async def _read_once(
    tmp_path: Path, clock: FakeClock
) -> tuple[RunStore, FakeSavedClient, SavedIndexService]:
    store = RunStore(tmp_path / "runs.db")
    client = FakeSavedClient(
        {
            None: _page(_item("a", "alice"), _item("b", "bob"), next_max_id="C1"),
            "C1": _page(_item("c", "bob"), _item("d", "bob")),
        }
    )
    svc = _service(store, client, clock)
    await _ticks(svc, clock, 2)
    client.calls.clear()
    return store, client, svc


async def test_posts_removed_in_the_browser_leave_the_index_after_the_monthly_full_read(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    store, client, svc = await _read_once(tmp_path, clock)
    store.upsert_saved_index_items("99", [_item("hidden", "eve")], from_scan=True)
    store.update_saved_index_state("99", total_saved_count=3)
    client.pages[None] = _page(_item("a", "alice"), _item("b", "bob"), next_max_id="C1")
    client.pages["C1"] = _page(_item("c", "bob"))

    await _ticks(svc, clock, 1, days=29)
    clock.advance(minutes=5)
    assert (await _tick(svc)).reason == "up_to_date"
    assert _cursors(client) == [None]

    await _ticks(svc, clock, 1, days=1)
    await _ticks(svc, clock, 1)
    assert _cursors(client)[1:] == [None, None]
    summary = svc.get_summary("99")
    assert (summary.tail_complete, summary.indexed_count) == (True, 5)

    # The rest also after a restart of the app. The list may hide a post that a scan has found.
    svc = _service(store, client, clock)
    await _ticks(svc, clock, 1)
    assert _cursors(client)[3:] == ["C1"]
    summary = svc.get_summary("99")
    assert (summary.tail_complete, summary.indexed_count) == (True, 4)
    assert store.is_in_saved_index("99", "d") is False
    assert store.is_in_saved_index("99", "hidden") is True
    clock.advance(minutes=5)
    assert (await _tick(svc)).reason == "up_to_date"


async def test_a_full_read_of_an_emptied_list_empties_the_index(tmp_path: Path) -> None:
    clock = FakeClock()
    store, client, svc = await _read_once(tmp_path, clock)
    store.update_saved_index_state("99", total_saved_count=0)
    client.pages[None] = _page()
    await _ticks(svc, clock, 1, days=31)
    await _ticks(svc, clock, 1)
    assert svc.get_summary("99").indexed_count == 0


@pytest.mark.parametrize("total", [None, 4], ids=["total unknown", "list cut short"])
async def test_a_full_read_that_may_have_missed_posts_removes_nothing(
    tmp_path: Path, total: int | None
) -> None:
    clock = FakeClock()
    store, client, svc = await _read_once(tmp_path, clock)
    store.update_saved_index_state("99", total_saved_count=total)
    client.pages[None] = _page(_item("a", "alice"))

    await _ticks(svc, clock, 1, days=31)
    await _ticks(svc, clock, 1)
    assert _cursors(client) == [None, None]
    assert svc.get_summary("99").indexed_count == 4


async def test_a_dead_cursor_in_a_full_read_keeps_the_index_and_waits_for_the_next_one(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    store, client, svc = await _read_once(tmp_path, clock)
    store.update_saved_index_state("99", total_saved_count=4)
    client.pages["C1"] = EXPIRED_CURSOR

    await _ticks(svc, clock, 1, days=31)
    await _ticks(svc, clock, 2)
    assert _cursors(client) == [None, None, "C1"]
    summary = svc.get_summary("99")
    assert (summary.tail_complete, summary.indexed_count) == (True, 4)
    assert "od początku" not in (summary.last_error or "")

    await _ticks(svc, clock, 1, hours=4)
    clock.advance(minutes=5)
    assert (await _tick(svc)).reason == "up_to_date"


@pytest.mark.parametrize(
    ("change", "requests"),
    [
        ({"tail_complete": False, "tail_cursor": "DEEP"}, 0),
        ({"total_saved_count": None}, 1),
        ({"total_saved_count": 3}, 1),  # the list ended after 2 of 3 posts
    ],
    ids=["history not read", "total unknown", "list cut short"],
)
async def test_an_index_with_missing_posts_is_not_complete(
    tmp_path: Path, change: dict[str, Any], requests: int
) -> None:
    store = RunStore(tmp_path / "runs.db")
    _complete_index(store)
    store.update_saved_index_state("99", **change)
    client = FakeSavedClient({None: _page(_item("k1", "alice"), _item("k2", "bob"))})
    svc = _service(store, client, FakeClock())

    assert await svc.read_new_posts("99", client.fetch_saved_posts_page) is False
    assert len(client.calls) == requests


@pytest.mark.parametrize(
    "dead_page", [EXPIRED_CURSOR, _page(next_max_id="DEAD")], ids=["expired", "repeats itself"]
)
async def test_a_scan_goes_on_without_the_index_when_its_list_fails(
    tmp_path: Path, dead_page: SavedIndexPage | Exception
) -> None:
    store = RunStore(tmp_path / "runs.db")
    _complete_index(store)
    client = FakeSavedClient(
        {None: _page(_item("n1", "eve"), next_max_id="DEAD"), "DEAD": dead_page}
    )
    svc = _service(store, client, FakeClock())

    assert await svc.read_new_posts("99", client.fetch_saved_posts_page) is False
    assert svc.get_summary("99").tail_complete is False

    client.pages[None] = InstagramSafetyAbort(AbortCode.RATE_LIMITED, "HTTP 429")
    store.update_saved_index_state("99", tail_complete=True)
    with pytest.raises(InstagramSafetyAbort):
        await svc.read_new_posts("99", client.fetch_saved_posts_page)
