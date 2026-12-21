"""Ultra-safe automatic background indexer for authenticated user's saved posts."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from backend.app.instagram_client import _SECURITY_ABORT_CODES
from backend.app.models import (
    SavedIndexSummary,
    SavedIndexTickResponse,
    SessionCookies,
    parse_utc_iso,
)
from backend.app.rate_limiter import InstagramSafetyAbort, await_or_cancel
from backend.app.run_store import RunStore


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class SavedIndexConfig:
    page_count: int = 50
    max_requests_per_batch: int = 6
    max_requests_per_24h: int = 30
    inter_page_delay_range: tuple[float, float] = (4.0, 7.5)
    min_batch_gap_seconds: float = 25 * 60.0
    safety_cooldown_seconds: float = 24 * 3600.0
    max_head_requests_per_batch: int = 2
    max_consecutive_zero_insert_tail_pages: int = 2


class _IndexCancelledError(Exception):
    """Internal sentinel raised when a background batch is paused or cancelled."""


class SavedIndexService:
    """Coordinates low-impact startup and periodic background indexing of saved posts."""

    def __init__(
        self,
        store: RunStore,
        client_factory: Callable[[SessionCookies], Any],
        has_active_scan: Callable[[], bool],
        *,
        is_update_active: Callable[[], bool] | None = None,
        config: SavedIndexConfig | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._client_factory = client_factory
        self._has_active_scan = has_active_scan
        self._is_update_active = is_update_active
        self._config = config or SavedIndexConfig()
        self._sleep_fn = sleep_fn or asyncio.sleep
        self._now_fn = now_fn or _utc_now

        self._active_task: asyncio.Task[None] | None = None
        self._active_viewer_id: str | None = None
        self._cancel_event: asyncio.Event | None = None
        self._draining_tasks: set[asyncio.Task[None]] = set()
        self._tick_lock = asyncio.Lock()

    def is_running(self, viewer_user_id: str | None = None) -> bool:
        if self._active_task is None or self._active_task.done():
            return False
        if viewer_user_id is None:
            return True
        return self._active_viewer_id == viewer_user_id

    def get_summary(
        self,
        viewer_user_id: str | None = None,
        *,
        top_limit: int = 15,
    ) -> SavedIndexSummary:
        resolved_id = viewer_user_id or self._store.get_latest_saved_index_viewer_id()
        if not resolved_id:
            return SavedIndexSummary(daily_limit=self._config.max_requests_per_24h)
        now = self._now_fn()
        summary = self._store.get_saved_index_summary(
            resolved_id,
            running=self.is_running(resolved_id),
            daily_limit=self._config.max_requests_per_24h,
            top_limit=top_limit,
            now_iso=now.isoformat(),
        )
        cooldown_dt = parse_utc_iso(summary.cooldown_until)
        if cooldown_dt is not None and cooldown_dt <= now:
            summary.cooldown_until = None
            summary.last_error = None
            self._store.update_saved_index_state(
                resolved_id, cooldown_until=None, last_error=None
            )
        return summary

    async def set_auto_enabled(
        self, viewer_user_id: str, enabled: bool
    ) -> SavedIndexSummary:
        self._store.update_saved_index_state(viewer_user_id, auto_enabled=enabled)
        if not enabled and self.is_running(viewer_user_id):
            await self.pause_and_wait(timeout=2.0)
        return self.get_summary(viewer_user_id)

    def record_safety_cooldown(self, viewer_user_id: str, reason: str) -> None:
        if not viewer_user_id:
            return
        cooldown_until = (
            self._now_fn() + timedelta(seconds=self._config.safety_cooldown_seconds)
        ).isoformat()
        self._store.update_saved_index_state(
            viewer_user_id,
            cooldown_until=cooldown_until,
            last_error=reason,
        )

    def record_item_unsaved(self, viewer_user_id: str, media_pk: str) -> None:
        if not viewer_user_id or not media_pk:
            return
        self._store.remove_saved_index_item(viewer_user_id, media_pk, decrement_total=True)

    def _cancel_active_batch(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
        if self._active_task is not None and not self._active_task.done():
            self._draining_tasks.add(self._active_task)

    async def pause_and_wait(self, timeout: float = 2.0) -> None:
        """Cancel any active/draining batch and wait for it to close its client before returning."""
        self._cancel_active_batch()
        pending = [
            t
            for t in ({self._active_task} | set(self._draining_tasks))
            if t is not None and not t.done()
        ]
        if not pending:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            for t in pending:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def wait_for_batch(self) -> None:
        pending = [
            t
            for t in ({self._active_task} | set(self._draining_tasks))
            if t is not None and not t.done()
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def shutdown(self) -> None:
        await self.pause_and_wait(timeout=2.0)

    async def trigger_tick(
        self,
        session: SessionCookies,
        *,
        viewer_username: str | None = None,
    ) -> SavedIndexTickResponse:
        viewer_user_id = str(session.cookies.get("ds_user_id") or "").strip()
        if not viewer_user_id:
            return SavedIndexTickResponse(started=False, reason="missing_viewer_id", summary=None)

        async with self._tick_lock:
            if self.is_running():
                if self._active_viewer_id == viewer_user_id:
                    return SavedIndexTickResponse(
                        started=False,
                        reason="already_running",
                        summary=self.get_summary(viewer_user_id),
                    )
                # Drain previous account's task cleanly so two accounts never hit Instagram concurrently.
                await self.pause_and_wait(timeout=2.0)

            state = self._store.get_or_create_saved_index_state(
                viewer_user_id, viewer_username
            )

            if not state.auto_enabled:
                return SavedIndexTickResponse(
                    started=False,
                    reason="auto_disabled",
                    summary=self.get_summary(viewer_user_id),
                )

            if self._has_active_scan():
                return SavedIndexTickResponse(
                    started=False,
                    reason="scan_active",
                    summary=self.get_summary(viewer_user_id),
                )

            if self._is_update_active is not None and self._is_update_active():
                return SavedIndexTickResponse(
                    started=False,
                    reason="update_active",
                    summary=self.get_summary(viewer_user_id),
                )

            now = self._now_fn()
            cooldown_dt = parse_utc_iso(state.cooldown_until)
            if cooldown_dt is not None:
                if cooldown_dt > now:
                    return SavedIndexTickResponse(
                        started=False,
                        reason="cooldown_active",
                        summary=self.get_summary(viewer_user_id),
                    )
                self._store.update_saved_index_state(
                    viewer_user_id, cooldown_until=None, last_error=None
                )

            summary_before = self.get_summary(viewer_user_id)
            if summary_before.requests_last_24h >= self._config.max_requests_per_24h:
                return SavedIndexTickResponse(
                    started=False,
                    reason="daily_budget_reached",
                    summary=summary_before,
                )

            if state.last_batch_at is not None:
                last_batch_dt = parse_utc_iso(state.last_batch_at)
                if last_batch_dt is not None:
                    elapsed = (now - last_batch_dt).total_seconds()
                    if elapsed < self._config.min_batch_gap_seconds:
                        return SavedIndexTickResponse(
                            started=False,
                            reason="min_batch_gap",
                            summary=summary_before,
                        )

            cancel_event = asyncio.Event()
            self._cancel_event = cancel_event
            self._active_viewer_id = viewer_user_id
            task = asyncio.create_task(
                self._run_batch(
                    viewer_user_id=viewer_user_id,
                    session=session,
                    cancel_event=cancel_event,
                    initial_indexed_count=summary_before.indexed_count,
                )
            )
            self._active_task = task
            return SavedIndexTickResponse(
                started=True,
                reason=None,
                summary=self.get_summary(viewer_user_id),
            )

    async def _await_cancellable(
        self,
        coro: Awaitable[Any],
        cancel_event: asyncio.Event,
    ) -> Any:
        return await await_or_cancel(
            coro,
            cancel_event,
            _IndexCancelledError,
            extra_cancel_check=self._has_active_scan,
        )

    def _next_delay(self) -> float:
        low, high = self._config.inter_page_delay_range
        if high <= 0:
            return 0.0
        return random.uniform(max(0.0, low), max(low, high))

    async def _run_batch(
        self,
        *,
        viewer_user_id: str,
        session: SessionCookies,
        cancel_event: asyncio.Event,
        initial_indexed_count: int,
    ) -> None:
        current_task = asyncio.current_task()
        client = self._client_factory(session)
        batch_requests = 0
        try:
            state = self._store.get_or_create_saved_index_state(viewer_user_id)
            now = self._now_fn()
            requests_24h = self._store.count_saved_index_requests_24h(
                viewer_user_id, now_iso=now.isoformat()
            )
            remaining_daily = max(0, self._config.max_requests_per_24h - requests_24h)
            batch_budget = min(self._config.max_requests_per_batch, remaining_daily)
            if batch_budget <= 0:
                return

            self._store.update_saved_index_state(
                viewer_user_id, last_batch_at=now.isoformat()
            )

            async def _fetch_page(max_id: str | None, endpoint: str) -> Any:
                nonlocal batch_requests
                if batch_requests > 0:
                    delay = self._next_delay()
                    if delay > 0:
                        await self._await_cancellable(
                            self._sleep_fn(delay), cancel_event
                        )
                if cancel_event.is_set() or self._has_active_scan():
                    raise _IndexCancelledError()
                req_now = self._now_fn()
                self._store.record_saved_index_request(
                    viewer_user_id, endpoint, now_iso=req_now.isoformat()
                )
                batch_requests += 1
                return await self._await_cancellable(
                    client.fetch_saved_posts_page(
                        max_id=max_id, count=self._config.page_count
                    ),
                    cancel_event,
                )

            # Phase A: Head sync (only when we already have indexed items; first batch starts tail from page 1).
            if initial_indexed_count > 0 and batch_requests < batch_budget:
                # Phase A1: Catch brand-new saves from top of feed (or resume unfinished head gap).
                head_cursor: str | None = None
                head_pages = 0
                hit_known = False
                while (
                    head_pages < self._config.max_head_requests_per_batch
                    and batch_requests < batch_budget
                ):
                    page = await _fetch_page(head_cursor, "head")
                    head_pages += 1
                    candidate_pks = [item.media_pk for item in page.items]
                    known_pks = self._store.get_saved_index_known_pks(
                        viewer_user_id, candidate_pks
                    )
                    self._store.upsert_saved_index_items(viewer_user_id, page.items)
                    if known_pks or not page.more_available or not page.next_max_id:
                        hit_known = True
                        break
                    head_cursor = page.next_max_id

                # If >max_head_requests_per_batch pages of new saves arrived, persist head_gap_cursor
                # so the next batch fills the gap instead of silently skipping older new saves.
                if not hit_known and head_cursor is not None:
                    self._store.update_saved_index_state(
                        viewer_user_id, head_gap_cursor=head_cursor
                    )
                else:
                    # Phase A2: Drain any persisted head_gap_cursor from an earlier burst of saves.
                    state = self._store.get_or_create_saved_index_state(viewer_user_id)
                    gap_cursor = state.head_gap_cursor
                    seen_gap_cursors: set[str] = {gap_cursor} if gap_cursor else set()
                    while gap_cursor is not None and batch_requests < batch_budget:
                        page = await _fetch_page(gap_cursor, "head")
                        candidate_pks = [item.media_pk for item in page.items]
                        known_pks = self._store.get_saved_index_known_pks(
                            viewer_user_id, candidate_pks
                        )
                        self._store.upsert_saved_index_items(viewer_user_id, page.items)
                        if (
                            known_pks
                            or not page.more_available
                            or not page.next_max_id
                            or page.next_max_id in seen_gap_cursors
                        ):
                            self._store.update_saved_index_state(
                                viewer_user_id, head_gap_cursor=None
                            )
                            gap_cursor = None
                            break
                        gap_cursor = page.next_max_id
                        seen_gap_cursors.add(gap_cursor)
                        self._store.update_saved_index_state(
                            viewer_user_id, head_gap_cursor=gap_cursor
                        )

                if head_pages > 0:
                    self._store.update_saved_index_state(
                        viewer_user_id, last_error=None
                    )

            # Phase B: Tail backfill deeper into saved history.
            state = self._store.get_or_create_saved_index_state(viewer_user_id)
            if not state.tail_complete and not state.cursor_expired:
                tail_cursor = state.tail_cursor
                seen_tail_cursors: set[str] = {tail_cursor} if tail_cursor else set()
                consecutive_zero_inserts = 0
                while batch_requests < batch_budget:
                    try:
                        page = await _fetch_page(tail_cursor, "tail")
                    except InstagramSafetyAbort as exc:
                        if exc.code in _SECURITY_ABORT_CODES:
                            raise
                        if tail_cursor is not None and "HTTP 400" in exc.reason:
                            self._store.update_saved_index_state(
                                viewer_user_id,
                                cursor_expired=True,
                                last_error=(
                                    "Kursor historii zapisanych wygasł po stronie Instagrama "
                                    "(nowo zapisane posty nadal są odświeżane)."
                                ),
                            )
                            return
                        raise

                    inserted = self._store.upsert_saved_index_items(
                        viewer_user_id, page.items
                    )

                    if not page.more_available or not page.next_max_id:
                        self._store.update_saved_index_state(
                            viewer_user_id,
                            tail_cursor=None,
                            tail_complete=True,
                            last_error=None,
                        )
                        break

                    if tail_cursor is not None and page.items and inserted == 0:
                        consecutive_zero_inserts += 1
                    else:
                        consecutive_zero_inserts = 0

                    if page.next_max_id in seen_tail_cursors or (
                        consecutive_zero_inserts
                        >= self._config.max_consecutive_zero_insert_tail_pages
                    ):
                        self._store.update_saved_index_state(
                            viewer_user_id,
                            cursor_expired=True,
                            last_error=(
                                "Kursor historii zapisanych przestał się przesuwać — "
                                "zatrzymano głębokie dociąganie."
                            ),
                        )
                        break

                    tail_cursor = page.next_max_id
                    seen_tail_cursors.add(tail_cursor)
                    self._store.update_saved_index_state(
                        viewer_user_id,
                        tail_cursor=tail_cursor,
                        last_error=None,
                    )

        except (_IndexCancelledError, asyncio.CancelledError):
            pass
        except InstagramSafetyAbort as exc:
            if exc.code in _SECURITY_ABORT_CODES:
                self.record_safety_cooldown(viewer_user_id, exc.reason)
            else:
                self._store.update_saved_index_state(
                    viewer_user_id,
                    last_error=exc.reason,
                )
        except Exception as exc:
            self._store.update_saved_index_state(
                viewer_user_id,
                last_error=f"Błąd indeksowania zapisanych: {exc}",
            )
        finally:
            try:
                aclose_fn = getattr(client, "aclose", None)
                if callable(aclose_fn):
                    await aclose_fn()
            finally:
                if current_task is not None:
                    self._draining_tasks.discard(current_task)
                if self._active_task is current_task:
                    self._active_viewer_id = None
                    self._active_task = None
                    self._cancel_event = None
