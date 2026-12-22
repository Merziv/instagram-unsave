"""Tests for the ultra-safe automatic local saved-posts index service."""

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
    SessionCookies,
)
from backend.app.rate_limiter import InstagramSafetyAbort
from backend.app.run_store import RunStore
from backend.app.saved_index_service import SavedIndexConfig, SavedIndexService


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


async def _no_sleep(_seconds: float) -> None:
    await asyncio.sleep(0)


async def test_first_batch_populates_up_to_six_pages_and_respects_25_min_gap_on_restart(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    pages: dict[str | None, SavedIndexPage | Exception] = {}
    for i in range(8):
        cur = None if i == 0 else f"CUR_{i}"
        nxt = f"CUR_{i + 1}"
        pages[cur] = SavedIndexPage(
            items=[_item(f"p{i}_1", "alice"), _item(f"p{i}_2", "bob", MediaKind.REEL)],
            next_max_id=nxt,
            more_available=True,
        )

    clients: list[FakeSavedClient] = []

    def _factory(_sess: SessionCookies) -> FakeSavedClient:
        c = FakeSavedClient(pages)
        clients.append(c)
        return c

    svc = SavedIndexService(
        store=store,
        client_factory=_factory,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )

    resp1 = await svc.trigger_tick(_session("99"))
    assert resp1.started is True
    await svc.wait_for_batch()

    assert len(clients) == 1
    assert len(clients[0].calls) == 6
    assert all(cnt == 50 for _, cnt in clients[0].calls)
    assert clients[0].closed is True

    summary = svc.get_summary("99")
    assert summary.indexed_count == 12
    assert summary.requests_last_24h == 6
    assert summary.running is False
    assert store.get_or_create_saved_index_state("99").tail_cursor == "CUR_6"

    # Rapid restart 5 minutes later must be blocked by 25-minute minimum gap.
    clock.advance(minutes=5)
    resp2 = await svc.trigger_tick(_session("99"))
    assert resp2.started is False
    assert resp2.reason == "min_batch_gap"
    assert len(clients) == 1


async def test_subsequent_batch_runs_head_sync_stopping_at_known_pk_then_tail_backfill(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    store.get_or_create_saved_index_state("99", "me")
    store.upsert_saved_index_items(
        "99",
        [_item("old_1", "alice"), _item("old_2", "alice")],
    )
    store.update_saved_index_state(
        "99",
        tail_cursor="TAIL_1",
        last_batch_at=(clock() - timedelta(minutes=30)).isoformat(),
    )

    pages: dict[str | None, SavedIndexPage | Exception] = {
        None: SavedIndexPage(
            items=[_item("new_1", "charlie"), _item("old_1", "alice")],
            next_max_id="HEAD_2",
            more_available=True,
        ),
        "TAIL_1": SavedIndexPage(
            items=[_item("deep_1", "bob")],
            next_max_id="TAIL_2",
            more_available=True,
        ),
        "TAIL_2": SavedIndexPage(
            items=[_item("deep_2", "bob")],
            next_max_id=None,
            more_available=False,
        ),
    }
    client = FakeSavedClient(pages)
    svc = SavedIndexService(
        store=store,
        client_factory=lambda _s: client,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )

    resp = await svc.trigger_tick(_session("99"))
    assert resp.started is True
    await svc.wait_for_batch()

    # 1 head call (stopped on known old_1) + 2 tail calls until more_available=False
    assert [cur for cur, _ in client.calls] == [None, "TAIL_1", "TAIL_2"]
    summary = svc.get_summary("99")
    assert summary.indexed_count == 5
    assert summary.tail_complete is True
    assert summary.requests_last_24h == 3


async def test_daily_budget_30_blocks_further_batches_until_window_expires(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    store.get_or_create_saved_index_state("99", "me")
    for i in range(30):
        store.record_saved_index_request(
            "99", "tail", now_iso=(clock() - timedelta(hours=1, seconds=i)).isoformat()
        )

    called = False

    def _factory(_s: SessionCookies) -> FakeSavedClient:
        nonlocal called
        called = True
        return FakeSavedClient({})

    svc = SavedIndexService(
        store=store,
        client_factory=_factory,
        has_active_scan=lambda: False,
        sleep_fn=_no_sleep,
        now_fn=clock,
    )

    resp = await svc.trigger_tick(_session("99"))
    assert resp.started is False
    assert resp.reason == "daily_budget_reached"
    assert called is False


async def test_security_or_429_abort_sets_24h_cooldown_with_zero_retries_and_closes_client(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    client = FakeSavedClient(
        {
            None: InstagramSafetyAbort(
                AbortCode.RATE_LIMITED,
                "HTTP 429 rate limit",
                retryable_read=True,
            )
        }
    )
    svc = SavedIndexService(
        store=store,
        client_factory=lambda _s: client,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )

    resp = await svc.trigger_tick(_session("99"))
    assert resp.started is True
    await svc.wait_for_batch()

    assert len(client.calls) == 1  # zero retries
    assert client.closed is True
    summary = svc.get_summary("99")
    assert summary.cooldown_until is not None
    assert summary.last_error is not None

    clock.advance(hours=2)
    blocked = await svc.trigger_tick(_session("99"))
    assert blocked.started is False
    assert blocked.reason == "cooldown_active"


@pytest.mark.parametrize(
    "dead_page",
    [
        InstagramSafetyAbort(
            AbortCode.NETWORK_ERROR, "Instagram zwrócił nieoczekiwany błąd (HTTP 400: fail)."
        ),
        SavedIndexPage(items=[], next_max_id="DEAD", more_available=True),
    ],
    ids=["expired", "repeated"],
)
async def test_dead_tail_cursor_restarts_the_history_from_the_top_in_the_next_batch(
    tmp_path: Path, dead_page: SavedIndexPage | Exception
) -> None:
    db = tmp_path / "runs.db"
    RunStore(db)
    with sqlite3.connect(db) as conn:  # a database where an older version gave up for good
        conn.execute(
            "ALTER TABLE saved_index_state ADD COLUMN cursor_expired INTEGER NOT NULL DEFAULT 1"
        )
    store = RunStore(db)
    clock = FakeClock()
    store.upsert_saved_index_items("99", [_item(pk, "alice") for pk in ("k1", "k2", "k3")])
    store.update_saved_index_state(
        "99",
        tail_cursor="DEAD",
        last_batch_at=(clock() - timedelta(hours=1)).isoformat(),
    )
    client = FakeSavedClient(
        {
            "DEAD": dead_page,
            None: SavedIndexPage(items=[_item("k1", "alice")], next_max_id="P2", more_available=True),
            "P2": SavedIndexPage(items=[_item("k2", "alice")], next_max_id="P3", more_available=True),
            "P3": SavedIndexPage(items=[_item("k3", "alice")], next_max_id="P4", more_available=True),
            "P4": SavedIndexPage(items=[_item("deep", "bob")], next_max_id=None, more_available=False),
        }
    )
    svc = SavedIndexService(
        store=store,
        client_factory=lambda _s: client,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )

    await svc.trigger_tick(_session("99"))
    await svc.wait_for_batch()
    assert [cur for cur, _ in client.calls] == [None, "DEAD"]
    assert "od początku" in (svc.get_summary("99").last_error or "")

    clock.advance(minutes=35)
    await svc.trigger_tick(_session("99"))
    await svc.wait_for_batch()
    summary = svc.get_summary("99")
    assert [cur for cur, _ in client.calls][2:] == [None, None, "P2", "P3", "P4"]
    assert summary.tail_complete is True
    assert summary.indexed_count == 4
    assert summary.last_error is None


async def test_pause_for_scan_cancels_in_flight_batch_and_blocks_during_active_scan(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    scan_active = False
    entered_sleep = asyncio.Event()

    pages: dict[str | None, SavedIndexPage | Exception] = {
        None: SavedIndexPage(items=[_item("p1", "alice")], next_max_id="CUR_1", more_available=True),
        "CUR_1": SavedIndexPage(items=[_item("p2", "bob")], next_max_id="CUR_2", more_available=True),
    }
    client = FakeSavedClient(pages)

    async def _slow_sleep(_seconds: float) -> None:
        entered_sleep.set()
        await asyncio.sleep(30.0)

    svc = SavedIndexService(
        store=store,
        client_factory=lambda _s: client,
        has_active_scan=lambda: scan_active,
        config=SavedIndexConfig(inter_page_delay_range=(5.0, 5.0)),
        sleep_fn=_slow_sleep,
        now_fn=clock,
    )

    resp = await svc.trigger_tick(_session("99"))
    assert resp.started is True
    await asyncio.wait_for(entered_sleep.wait(), timeout=2.0)

    scan_active = True
    await svc.pause_and_wait(timeout=2.0)

    # Page 1 persisted and cursor kept; page 2 never fetched.
    assert [cur for cur, _ in client.calls] == [None]
    assert client.closed is True
    assert svc.get_summary("99").indexed_count == 1
    assert store.get_or_create_saved_index_state("99").tail_cursor == "CUR_1"

    blocked = await svc.trigger_tick(_session("99"))
    assert blocked.started is False
    assert blocked.reason == "scan_active"


async def test_account_switch_and_auto_disabled_cancel_and_isolate(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    entered_sleep = asyncio.Event()

    async def _slow_sleep(_seconds: float) -> None:
        entered_sleep.set()
        await asyncio.sleep(30.0)

    client_a = FakeSavedClient(
        {
            None: SavedIndexPage(items=[_item("a1", "author_a")], next_max_id="A1", more_available=True),
            "A1": SavedIndexPage(items=[_item("a2", "author_a")], next_max_id=None, more_available=False),
        }
    )
    client_b = FakeSavedClient(
        {
            None: SavedIndexPage(items=[_item("b1", "author_b")], next_max_id=None, more_available=False),
        }
    )

    svc = SavedIndexService(
        store=store,
        client_factory=lambda s: client_a if s.cookies.get("ds_user_id") == "11" else client_b,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(5.0, 5.0)),
        sleep_fn=_slow_sleep,
        now_fn=clock,
    )

    resp_a = await svc.trigger_tick(_session("11"))
    assert resp_a.started is True
    await asyncio.wait_for(entered_sleep.wait(), timeout=2.0)

    updated = await svc.set_auto_enabled("11", False)
    assert updated.auto_enabled is False
    assert updated.running is False
    assert client_a.closed is True
    assert (await svc.trigger_tick(_session("11"))).reason == "auto_disabled"

    svc_fast = SavedIndexService(
        store=store,
        client_factory=lambda _s: client_b,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )
    resp_b = await svc_fast.trigger_tick(_session("22"))
    assert resp_b.started is True
    await svc_fast.wait_for_batch()

    assert [a.username for a in svc_fast.get_summary("11").top_authors] == ["author_a"]
    assert [a.username for a in svc_fast.get_summary("22").top_authors] == ["author_b"]


async def test_account_switch_waits_for_previous_batch_before_starting_new_one(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    in_flight: set[str] = set()
    overlap_detected = False
    a_entered = asyncio.Event()

    async def _on_fetch_a(_cur: str | None, _cnt: int) -> None:
        nonlocal overlap_detected
        if in_flight:
            overlap_detected = True
        in_flight.add("11")
        a_entered.set()
        try:
            await asyncio.sleep(10.0)
        finally:
            in_flight.discard("11")

    async def _on_fetch_b(_cur: str | None, _cnt: int) -> None:
        nonlocal overlap_detected
        if in_flight:
            overlap_detected = True
        in_flight.add("22")
        try:
            await asyncio.sleep(0)
        finally:
            in_flight.discard("22")

    client_a = FakeSavedClient(
        {None: SavedIndexPage(items=[_item("a1", "auth_a")], next_max_id=None, more_available=False)},
        on_fetch=_on_fetch_a,
    )
    client_b = FakeSavedClient(
        {None: SavedIndexPage(items=[_item("b1", "auth_b")], next_max_id=None, more_available=False)},
        on_fetch=_on_fetch_b,
    )

    svc = SavedIndexService(
        store=store,
        client_factory=lambda s: client_a if s.cookies.get("ds_user_id") == "11" else client_b,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )

    r_a = await svc.trigger_tick(_session("11"))
    assert r_a.started is True
    await asyncio.wait_for(a_entered.wait(), timeout=2.0)

    r_b = await svc.trigger_tick(_session("22"))
    assert r_b.started is True
    assert client_a.closed is True
    await svc.wait_for_batch()
    assert client_b.closed is True
    assert overlap_detected is False
    assert [a.username for a in svc.get_summary("22").top_authors] == ["auth_b"]


async def test_pause_and_wait_drains_in_flight_fetch_before_returning(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    fetch_started = asyncio.Event()

    async def _blocking_fetch(_cur: str | None, _cnt: int) -> None:
        fetch_started.set()
        await asyncio.sleep(10.0)

    client = FakeSavedClient(
        {None: SavedIndexPage(items=[_item("p1", "alice")], next_max_id=None, more_available=False)},
        on_fetch=_blocking_fetch,
    )
    svc = SavedIndexService(
        store=store,
        client_factory=lambda _s: client,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )

    r = await svc.trigger_tick(_session("99"))
    assert r.started is True
    await asyncio.wait_for(fetch_started.wait(), timeout=2.0)

    await svc.pause_and_wait(timeout=2.0)
    assert client.closed is True
    assert svc.is_running() is False


async def test_transient_network_error_and_single_zero_insert_tail_page_do_not_brick_backfill(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    store.get_or_create_saved_index_state("99", "me")
    store.upsert_saved_index_items("99", [_item("k1", "alice"), _item("k2", "alice")])
    store.update_saved_index_state(
        "99",
        tail_cursor="TAIL_A",
        last_batch_at=(clock() - timedelta(hours=1)).isoformat(),
    )

    # Batch 1: transient NETWORK_ERROR on tail must keep the cursor.
    client1 = FakeSavedClient(
        {
            None: SavedIndexPage(items=[_item("k1", "alice")], next_max_id="H2", more_available=True),
            "TAIL_A": InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR, "Błąd połączenia sieciowego: timeout", retryable_read=False
            ),
        }
    )
    svc1 = SavedIndexService(
        store=store,
        client_factory=lambda _s: client1,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )
    await svc1.trigger_tick(_session("99"))
    await svc1.wait_for_batch()
    assert store.get_or_create_saved_index_state("99").tail_cursor == "TAIL_A"

    # Batch 2: single zero-insert tail page with a fresh cursor advances cleanly and fetches new items on next page.
    clock.advance(minutes=35)
    client2 = FakeSavedClient(
        {
            None: SavedIndexPage(items=[_item("k1", "alice")], next_max_id="H2", more_available=True),
            "TAIL_A": SavedIndexPage(items=[_item("k2", "alice")], next_max_id="TAIL_B", more_available=True),
            "TAIL_B": SavedIndexPage(items=[_item("k3", "bob")], next_max_id=None, more_available=False),
        }
    )
    svc2 = SavedIndexService(
        store=store,
        client_factory=lambda _s: client2,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )
    await svc2.trigger_tick(_session("99"))
    await svc2.wait_for_batch()
    s2 = svc2.get_summary("99")
    assert s2.tail_complete is True
    assert s2.indexed_count == 3


async def test_head_sync_persists_head_gap_cursor_when_over_two_pages_of_new_saves_arrive(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    store.get_or_create_saved_index_state("99", "me")
    store.upsert_saved_index_items("99", [_item("old_anchor", "alice")])
    store.update_saved_index_state(
        "99",
        tail_cursor=None,
        tail_complete=True,
        last_batch_at=(clock() - timedelta(hours=1)).isoformat(),
    )

    # 3 pages of brand-new saves before reaching old_anchor.
    pages: dict[str | None, SavedIndexPage | Exception] = {
        None: SavedIndexPage(items=[_item("new_1", "bob")], next_max_id="GAP_1", more_available=True),
        "GAP_1": SavedIndexPage(items=[_item("new_2", "bob")], next_max_id="GAP_2", more_available=True),
        "GAP_2": SavedIndexPage(
            items=[_item("new_3", "charlie"), _item("old_anchor", "alice")],
            next_max_id="OLD_NEXT",
            more_available=True,
        ),
    }
    client = FakeSavedClient(pages)
    svc = SavedIndexService(
        store=store,
        client_factory=lambda _s: client,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )

    # Batch 1 fetches head pages 1 and 2, hits max_head_requests_per_batch=2, persists head_gap_cursor="GAP_2".
    await svc.trigger_tick(_session("99"))
    await svc.wait_for_batch()
    assert store.get_or_create_saved_index_state("99").head_gap_cursor == "GAP_2"
    assert svc.get_summary("99").indexed_count == 3  # old_anchor, new_1, new_2

    # Batch 2 resumes head_gap_cursor="GAP_2", captures new_3, hits old_anchor, clears head_gap_cursor.
    clock.advance(minutes=35)
    await svc.trigger_tick(_session("99"))
    await svc.wait_for_batch()
    assert store.get_or_create_saved_index_state("99").head_gap_cursor is None
    assert svc.get_summary("99").indexed_count == 4  # new_3 captured, not lost!


async def test_concurrent_trigger_tick_during_account_switch_spawns_only_one_batch(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    a_entered = asyncio.Event()
    b_started_count = 0

    async def _on_fetch_a(_cur: str | None, _cnt: int) -> None:
        a_entered.set()
        await asyncio.sleep(10.0)

    async def _on_fetch_b(_cur: str | None, _cnt: int) -> None:
        nonlocal b_started_count
        b_started_count += 1
        await asyncio.sleep(0.05)

    client_a = FakeSavedClient(
        {None: SavedIndexPage(items=[_item("a1", "auth_a")], next_max_id=None, more_available=False)},
        on_fetch=_on_fetch_a,
    )

    def _factory(s: SessionCookies) -> FakeSavedClient:
        if s.cookies.get("ds_user_id") == "11":
            return client_a
        return FakeSavedClient(
            {None: SavedIndexPage(items=[_item("b1", "auth_b")], next_max_id=None, more_available=False)},
            on_fetch=_on_fetch_b,
        )

    svc = SavedIndexService(
        store=store,
        client_factory=_factory,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )

    first = await svc.trigger_tick(_session("11"))
    assert first.started is True
    await asyncio.wait_for(a_entered.wait(), timeout=2.0)

    r1, r2 = await asyncio.gather(
        svc.trigger_tick(_session("22")),
        svc.trigger_tick(_session("22")),
    )
    await svc.wait_for_batch()

    assert sorted([r1.started, r2.started]) == [False, True]
    rejected = r1 if not r1.started else r2
    assert rejected.reason in {"already_running", "min_batch_gap"}
    assert b_started_count == 1


async def test_head_only_sync_and_expired_cooldown_clear_stale_last_error(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    store.get_or_create_saved_index_state("99", "me")
    store.upsert_saved_index_items("99", [_item("k1", "alice")])
    store.update_saved_index_state(
        "99",
        tail_complete=True,
        last_error="Błąd połączenia sieciowego: timeout",
        last_batch_at=(clock() - timedelta(hours=1)).isoformat(),
    )

    client = FakeSavedClient(
        {
            None: SavedIndexPage(
                items=[_item("k1", "alice")],
                next_max_id=None,
                more_available=False,
            )
        }
    )
    svc = SavedIndexService(
        store=store,
        client_factory=lambda _s: client,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )

    res = await svc.trigger_tick(_session("99"))
    assert res.started is True
    await svc.wait_for_batch()
    assert svc.get_summary("99").last_error is None

    # Expired cooldown while auto_enabled=False must also clear stale last_error in get_summary().
    svc.record_safety_cooldown("99", "HTTP 429 rate limit")
    await svc.set_auto_enabled("99", False)
    assert svc.get_summary("99").cooldown_until is not None
    assert svc.get_summary("99").last_error == "HTTP 429 rate limit"

    clock.advance(hours=25)
    after_expiry = svc.get_summary("99")
    assert after_expiry.cooldown_until is None
    assert after_expiry.last_error is None


async def test_second_burst_of_new_saves_keeps_the_gap_left_by_the_first(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    store.upsert_saved_index_items("99", [_item("old", "alice"), _item("burst1_top", "bob")])
    store.update_saved_index_state(
        "99",
        head_gap_cursor="GAP_OF_BURST_1",
        tail_complete=True,
        last_batch_at=(clock() - timedelta(hours=1)).isoformat(),
    )
    client = FakeSavedClient(
        {
            None: SavedIndexPage(items=[_item("n1", "bob")], next_max_id="N2", more_available=True),
            "N2": SavedIndexPage(items=[_item("n2", "bob")], next_max_id="N3", more_available=True),
            "N3": SavedIndexPage(
                items=[_item("n3", "bob"), _item("burst1_top", "bob")],
                next_max_id="X",
                more_available=True,
            ),
            "GAP_OF_BURST_1": SavedIndexPage(
                items=[_item("burst1_rest", "bob"), _item("old", "alice")],
                next_max_id="Y",
                more_available=True,
            ),
        }
    )
    svc = SavedIndexService(
        store=store,
        client_factory=lambda _s: client,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )

    for _ in range(2):
        await svc.trigger_tick(_session("99"))
        await svc.wait_for_batch()
        clock.advance(minutes=35)

    assert store.get_saved_index_known_pks("99", ["n3", "burst1_rest"]) == {"n3", "burst1_rest"}
    assert store.get_or_create_saved_index_state("99").head_gap_cursor is None


async def test_dead_gap_cursor_is_dropped_and_does_not_block_the_older_history(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    store.upsert_saved_index_items("99", [_item("new", "bob"), _item("old", "alice")])
    store.update_saved_index_state(
        "99",
        head_gap_cursor="OLDER_GAP\nDEAD_GAP",
        tail_cursor="DEEP",
        last_batch_at=(clock() - timedelta(hours=1)).isoformat(),
    )
    client = FakeSavedClient(
        {
            None: SavedIndexPage(items=[_item("new", "bob")], next_max_id="X", more_available=True),
            "DEAD_GAP": InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR, "Instagram zwrócił nieoczekiwany błąd (HTTP 400: fail)."
            ),
            "OLDER_GAP": SavedIndexPage(
                items=[_item("in_gap", "bob"), _item("old", "alice")],
                next_max_id="Y",
                more_available=True,
            ),
            "DEEP": SavedIndexPage(items=[_item("deep", "eve")], next_max_id=None, more_available=False),
        }
    )
    svc = SavedIndexService(
        store=store,
        client_factory=lambda _s: client,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )

    await svc.trigger_tick(_session("99"))
    await svc.wait_for_batch()

    assert [cur for cur, _ in client.calls] == [None, "DEAD_GAP", "OLDER_GAP", "DEEP"]
    assert store.get_or_create_saved_index_state("99").head_gap_cursor is None
    assert svc.get_summary("99").tail_complete is True


async def test_posts_added_by_a_scan_do_not_hide_newer_saves_from_the_background_index(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path / "runs.db")
    clock = FakeClock()
    store.upsert_saved_index_items("99", [_item("scanned", "alice")], from_scan=True)
    pages: dict[str | None, SavedIndexPage | Exception] = {
        None: SavedIndexPage(items=[_item("new", "bob"), _item("old", "bob")], next_max_id=None, more_available=False),
    }
    clients: list[FakeSavedClient] = []

    def _factory(_session: SessionCookies) -> FakeSavedClient:
        clients.append(FakeSavedClient(pages))
        return clients[-1]

    svc = SavedIndexService(
        store=store,
        client_factory=_factory,
        has_active_scan=lambda: False,
        config=SavedIndexConfig(inter_page_delay_range=(0.0, 0.0)),
        sleep_fn=_no_sleep,
        now_fn=clock,
    )
    await svc.trigger_tick(_session("99"))
    await svc.wait_for_batch()
    # A scan is not a first batch, so the list is read once from the top and not twice.
    assert clients[0].calls == [(None, 50)]
    assert svc.get_summary("99").indexed_count == 3

    pages[None] = SavedIndexPage(items=[_item("n1", "bob"), _item("scanned", "alice")], next_max_id="P2", more_available=True)
    pages["P2"] = SavedIndexPage(items=[_item("n2", "bob"), _item("new", "bob")], next_max_id="P3", more_available=True)
    clock.advance(minutes=30)
    await svc.trigger_tick(_session("99"))
    await svc.wait_for_batch()
    assert [cursor for cursor, _count in clients[1].calls] == [None, "P2"]
    assert svc.get_summary("99").indexed_count == 5
    # The list has now shown this post too, so from here on it counts as known.
    assert store.get_saved_index_known_pks("99", ["scanned"]) == {"scanned"}
    store.upsert_saved_index_items("99", [_item("scanned", "alice")], from_scan=True)
    assert store.get_saved_index_known_pks("99", ["scanned"]) == {"scanned"}
