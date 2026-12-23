from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from backend.app.instagram_client import _SECURITY_ABORT_CODES
from backend.app.models import (
    SavedIndexPage,
    SavedIndexSummary,
    SavedIndexTickResponse,
    SessionCookies,
    parse_utc_iso,
)
from backend.app.rate_limiter import InstagramSafetyAbort, await_or_cancel
from backend.app.run_store import RunStore, SavedIndexStateRow

PAGE_SIZE = 50
MIN_REQUEST_GAP_SECONDS = 30.0
NEW_POSTS_CHECK_SECONDS = 3 * 3600.0
FULL_READ_INTERVAL = timedelta(days=30)
ERROR_PAUSE_SECONDS = 3600.0
SAFETY_PAUSE_SECONDS = 24 * 3600.0
# shortcut: a guess, because Instagram may count posts that its list hides. Replace after the first complete index.
MIN_COMPLETE_COVERAGE = 95.0


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class _IndexCancelledError(Exception):
    pass


class SavedIndexService:
    def __init__(
        self,
        store: RunStore,
        client_factory: Callable[[SessionCookies], Any],
        has_active_scan: Callable[[], bool],
        *,
        is_update_active: Callable[[], bool] | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._client_factory = client_factory
        self._has_active_scan = has_active_scan
        self._is_update_active = is_update_active
        self._now_fn = now_fn or _utc_now

        self._active_task: asyncio.Task[None] | None = None
        self._active_viewer_id: str | None = None
        self._cancel_event: asyncio.Event | None = None
        self._draining_tasks: set[asyncio.Task[None]] = set()
        self._tick_lock = asyncio.Lock()
        # A list that leads back to a cursor from its own set would be read in circles.
        self._history_cursors: set[str] = set()
        self._new_posts_cursors: set[str] = set()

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
            return SavedIndexSummary()
        now = self._now_fn()
        summary = self._store.get_saved_index_summary(
            resolved_id,
            running=self.is_running(resolved_id),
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
        pause = self._store.get_scan_pause(resolved_id, now)
        if pause is not None:
            summary.scan_paused_until = pause.end.isoformat()
            summary.scan_blocked = pause.blocked
        return summary

    async def set_auto_enabled(
        self, viewer_user_id: str, enabled: bool
    ) -> SavedIndexSummary:
        self._store.update_saved_index_state(viewer_user_id, auto_enabled=enabled)
        if not enabled and self.is_running(viewer_user_id):
            await self.pause_and_wait(timeout=2.0)
        return self.get_summary(viewer_user_id)

    def record_account_alarm(self, viewer_user_id: str, exc: InstagramSafetyAbort) -> None:
        self._store.pause_account(viewer_user_id, exc.code, self._now_fn())
        self.record_safety_cooldown(viewer_user_id, exc.reason)

    def record_safety_cooldown(
        self, viewer_user_id: str, reason: str, seconds: float = SAFETY_PAUSE_SECONDS
    ) -> None:
        if not viewer_user_id:
            return
        cooldown_until = (self._now_fn() + timedelta(seconds=seconds)).isoformat()
        self._store.update_saved_index_state(
            viewer_user_id,
            cooldown_until=cooldown_until,
            last_error=reason,
        )

    def record_item_unsaved(self, viewer_user_id: str, media_pk: str) -> None:
        if not viewer_user_id or not media_pk:
            return
        self._store.remove_saved_index_item(viewer_user_id, media_pk)

    def _cancel_active_request(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
        if self._active_task is not None and not self._active_task.done():
            self._draining_tasks.add(self._active_task)

    async def pause_and_wait(self, timeout: float = 2.0) -> None:
        self._cancel_active_request()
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

    async def wait_until_idle(self) -> None:
        pending = [
            t
            for t in ({self._active_task} | set(self._draining_tasks))
            if t is not None and not t.done()
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def shutdown(self) -> None:
        await self.pause_and_wait(timeout=2.0)

    async def trigger_tick(self, session: SessionCookies) -> SavedIndexTickResponse:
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
                # Two accounts must not send requests at the same time.
                await self.pause_and_wait(timeout=2.0)

            state = self._store.get_or_create_saved_index_state(viewer_user_id)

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
            if (
                cooldown_dt is not None and cooldown_dt > now
            ) or self._store.get_scan_pause(viewer_user_id, now) is not None:
                return SavedIndexTickResponse(
                    started=False,
                    reason="cooldown_active",
                    summary=self.get_summary(viewer_user_id),
                )
            if cooldown_dt is not None:
                self._store.update_saved_index_state(
                    viewer_user_id, cooldown_until=None, last_error=None
                )

            last_request_dt = parse_utc_iso(state.last_batch_at)
            if (
                last_request_dt is not None
                and (now - last_request_dt).total_seconds() < MIN_REQUEST_GAP_SECONDS
            ):
                return SavedIndexTickResponse(
                    started=False,
                    reason="too_soon",
                    summary=self.get_summary(viewer_user_id),
                )

            next_page = self._choose_next_page(state, now)
            if next_page is None:
                return SavedIndexTickResponse(
                    started=False,
                    reason="up_to_date",
                    summary=self.get_summary(viewer_user_id),
                )
            part, cursor = next_page

            cancel_event = asyncio.Event()
            self._cancel_event = cancel_event
            self._active_viewer_id = viewer_user_id
            task = asyncio.create_task(
                self._read_page(
                    viewer_user_id=viewer_user_id,
                    session=session,
                    part=part,
                    cursor=cursor,
                    cancel_event=cancel_event,
                )
            )
            self._active_task = task
            return SavedIndexTickResponse(
                started=True,
                reason=None,
                summary=self.get_summary(viewer_user_id),
            )

    def _choose_next_page(
        self, state: SavedIndexStateRow, now: datetime
    ) -> tuple[str, str | None] | None:
        read_before = state.tail_complete or state.tail_cursor is not None
        last_check = parse_utc_iso(
            self._store.get_last_saved_index_request_at(state.viewer_user_id, "head")
        )
        if read_before and (
            last_check is None or (now - last_check).total_seconds() >= NEW_POSTS_CHECK_SECONDS
        ):
            return "head", None
        if state.head_gap_cursor:
            return "gap", state.head_gap_cursor.splitlines()[-1]
        next_full_read = parse_utc_iso(state.next_full_read_at)
        if (
            not state.tail_complete
            or state.tail_cursor
            or next_full_read is None
            or next_full_read <= now
        ):
            return "tail", state.tail_cursor
        return None

    async def read_new_posts(
        self,
        viewer_user_id: str,
        read_page: Callable[[str | None], Awaitable[SavedIndexPage]],
    ) -> bool:
        """Bring the index up to date for a scan. False when saved posts may be missing from it."""
        if not self._store.get_or_create_saved_index_state(viewer_user_id).tail_complete:
            return False
        part, cursor = "head", None
        while True:
            self._record_request(viewer_user_id, part)
            try:
                page = await read_page(cursor)
            except InstagramSafetyAbort as exc:
                if exc.code in _SECURITY_ABORT_CODES:
                    raise
                if cursor is not None and "HTTP 400" in exc.reason:
                    self._drop_cursor(viewer_user_id, part)
                return False
            self._store_page(viewer_user_id, part, cursor, page)
            gaps = self._gap_cursors(viewer_user_id)
            if not gaps:
                break
            part, cursor = "gap", gaps[-1]
        summary = self.get_summary(viewer_user_id)
        return summary.tail_complete and (summary.coverage_percent or 0) >= MIN_COMPLETE_COVERAGE

    def _record_request(self, viewer_user_id: str, part: str) -> None:
        now_iso = self._now_fn().isoformat()
        self._store.update_saved_index_state(viewer_user_id, last_batch_at=now_iso)
        self._store.record_saved_index_request(viewer_user_id, part, now_iso=now_iso)

    async def _read_page(
        self,
        *,
        viewer_user_id: str,
        session: SessionCookies,
        part: str,
        cursor: str | None,
        cancel_event: asyncio.Event,
    ) -> None:
        current_task = asyncio.current_task()
        client = self._client_factory(session)
        try:
            if cancel_event.is_set() or self._has_active_scan():
                return
            # The first page of the history holds the newest posts too.
            self._record_request(viewer_user_id, "head" if cursor is None else part)
            page = await await_or_cancel(
                client.fetch_saved_posts_page(max_id=cursor, count=PAGE_SIZE),
                cancel_event,
                _IndexCancelledError,
                extra_cancel_check=self._has_active_scan,
            )
            self._store_page(viewer_user_id, part, cursor, page)
        except (_IndexCancelledError, asyncio.CancelledError):
            pass
        except InstagramSafetyAbort as exc:
            if exc.code in _SECURITY_ABORT_CODES:
                self.record_account_alarm(viewer_user_id, exc)
            elif cursor is not None and "HTTP 400" in exc.reason:
                self._drop_cursor(viewer_user_id, part)
            else:
                self.record_safety_cooldown(viewer_user_id, exc.reason, ERROR_PAUSE_SECONDS)
        except Exception as exc:
            self.record_safety_cooldown(
                viewer_user_id, f"Błąd indeksowania zapisanych: {exc}", ERROR_PAUSE_SECONDS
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

    def _store_page(
        self, viewer_user_id: str, part: str, cursor: str | None, page: SavedIndexPage
    ) -> None:
        read_cursors = self._history_cursors if part == "tail" else self._new_posts_cursors
        if cursor is not None:
            read_cursors.add(cursor)
        else:
            read_cursors.clear()
            if part == "tail":
                self._store.start_full_saved_index_read(viewer_user_id)
        pks = {item.media_pk for item in page.items}
        # One known post is not enough: a post removed and saved again returns to the top.
        only_known = bool(pks) and pks == self._store.get_saved_index_known_pks(
            viewer_user_id, list(pks)
        )
        self._store.upsert_saved_index_items(viewer_user_id, page.items)
        next_cursor = page.next_max_id if page.more_available else None
        goes_back = next_cursor in read_cursors

        state = self._store.get_or_create_saved_index_state(viewer_user_id)
        if next_cursor is None and (
            part == "tail" or not state.tail_complete or state.tail_cursor
        ):
            self._finish_full_read(viewer_user_id)
            return
        if part == "tail":
            if goes_back:
                self._drop_cursor(viewer_user_id, part)
                return
            self._store.update_saved_index_state(
                viewer_user_id, tail_cursor=next_cursor, last_error=None
            )
            return

        # One line per burst of new posts, the newest last: a new burst must not replace an open gap.
        gaps = self._gap_cursors(viewer_user_id)
        if part == "gap":
            gaps.pop()
        if next_cursor and not only_known:
            if goes_back:
                self._drop_cursor(viewer_user_id, part)
                return
            gaps.append(next_cursor)
        self._store.update_saved_index_state(
            viewer_user_id, head_gap_cursor="\n".join(gaps) or None, last_error=None
        )

    def _gap_cursors(self, viewer_user_id: str) -> list[str]:
        state = self._store.get_or_create_saved_index_state(viewer_user_id)
        return (state.head_gap_cursor or "").splitlines()

    def _finish_full_read(self, viewer_user_id: str) -> None:
        self._store.drop_saved_index_items_missing_from_list(viewer_user_id, MIN_COMPLETE_COVERAGE)
        self._store.update_saved_index_state(
            viewer_user_id,
            head_gap_cursor=None,
            tail_cursor=None,
            tail_complete=True,
            next_full_read_at=(self._now_fn() + FULL_READ_INTERVAL).isoformat(),
            last_error=None,
        )

    def _drop_cursor(self, viewer_user_id: str, part: str) -> None:
        reason = "Instagram nie podał dalszej części zapisanych."
        if part == "tail" and self._store.get_or_create_saved_index_state(
            viewer_user_id
        ).tail_complete:
            # Only a repeated read has failed, so no post is missing from the index.
            self._store.update_saved_index_state(
                viewer_user_id,
                tail_cursor=None,
                next_full_read_at=(self._now_fn() + FULL_READ_INTERVAL).isoformat(),
            )
        else:
            # shortcut: re-reads pages already indexed (about 540 for 27k posts). Upgrade if cursors die often.
            self._store.update_saved_index_state(
                viewer_user_id, head_gap_cursor=None, tail_cursor=None, tail_complete=False
            )
            reason += " Indeks zacznie od początku."
        self.record_safety_cooldown(viewer_user_id, reason, ERROR_PAUSE_SECONDS)
