from __future__ import annotations

import asyncio
import math
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TypeVar

from backend.app.instagram_client import (
    _SECURITY_ABORT_CODES,
    FeedPage,
    InstagramClient,
)
from backend.app.models import (
    AbortCode,
    CountBreakdown,
    ItemStatus,
    MediaItem,
    MediaKind,
    RunEvent,
    RunPhase,
    RunReport,
    RunStatus,
    SafetyPresetName,
    SavedIndexItem,
    SavedIndexPage,
    SavedItemRecord,
    SessionCookies,
    VerificationReport,
    VerificationStatus,
    utc_now_iso,
)
from backend.app.rate_limiter import (
    InstagramSafetyAbort,
    RateGovernor,
    await_or_cancel,
)
from backend.app.run_store import RunCheckpoint, RunStore

T = TypeVar("T")

_RESUMABLE_ABORT_CODES = frozenset(
    {
        AbortCode.RATE_LIMITED,
        AbortCode.USER_CANCELLED,
        AbortCode.NETWORK_ERROR,
        AbortCode.SESSION_EXPIRED,
        AbortCode.LOGIN_REDIRECT,
    }
)


_STILL_SAVED_UPDATE = {
    "current_saved": True,
    "status": ItemStatus.STILL_SAVED,
    "error_reason": "Element nadal jest zapisany po weryfikacji read-only.",
}
_VERIFIED_UPDATE = {
    "current_saved": False,
    "status": ItemStatus.UNSAVED_VERIFIED,
    "error_reason": None,
}


class ActiveRunConflictError(Exception):
    pass


class RunNotResumableError(Exception):
    pass


class RunAccountMismatchError(Exception):
    pass


class HourlyLimitError(Exception):
    pass


class ScanPausedError(Exception):
    pass


class _UserCancelledError(Exception):
    pass


@dataclass
class _RunProgressState:
    phase: RunPhase
    viewer_user_id: str = ""
    scanned_posts: int = 0
    scanned_reels: int = 0
    tracked_saved_pks: set[str] = field(default_factory=set)
    unsaved_pks: set[str] = field(default_factory=set)
    failed_pks: set[str] = field(default_factory=set)
    restore_phase: RunPhase | None = None
    index_is_complete: bool | None = None  # None: not checked in this scan yet


def _viewer_user_id(session: SessionCookies) -> str:
    return str(session.cookies.get("ds_user_id") or "").strip()


def _next_cursor(page: FeedPage, seen_cursors: set[str]) -> str | None:
    """Return the next page's cursor, or None at the real end of the feed."""
    if not page.more_available:
        return None
    cursor = page.next_max_id
    if cursor is None or cursor in seen_cursors:
        problem = "nie podał jej kursora" if cursor is None else "powtórzył poprzedni kursor"
        raise InstagramSafetyAbort(
            AbortCode.NETWORK_ERROR,
            f"Instagram zapowiedział kolejną stronę listy, ale {problem} "
            "— przerwano, aby nie uznać uciętej listy za pełną.",
            retryable_read=False,
        )
    seen_cursors.add(cursor)
    return cursor


async def _await_or_cancel(coro: Awaitable[T], cancel_event: asyncio.Event) -> T:
    return await await_or_cancel(coro, cancel_event, _UserCancelledError)


class UnsaveService:
    def __init__(
        self,
        store: RunStore,
        client_factory: Callable[[SessionCookies], InstagramClient],
        governor_factory: Callable[[SafetyPresetName], RateGovernor],
        *,
        on_item_unsaved: Callable[[str, str], None] | None = None,
        on_account_alarm: Callable[[str, str], None] | None = None,
        read_new_saved_posts: (
            Callable[[str, Callable[[str | None], Awaitable[SavedIndexPage]]], Awaitable[bool]] | None
        ) = None,
        now_fn: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._store = store
        self._client_factory = client_factory
        self._governor_factory = governor_factory
        self._on_item_unsaved = on_item_unsaved
        self._on_account_alarm = on_account_alarm
        self._read_new_saved_posts = read_new_saved_posts
        self._now_fn = now_fn
        self._active_run_id: str | None = None
        self._active_task: asyncio.Task[None] | None = None
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._subscribers: dict[str, list[asyncio.Queue[RunEvent | None]]] = {}
        # (monotonic time, event) of the active run, for a page opened in the middle of it.
        self._last_event: tuple[float, RunEvent] | None = None

    def has_active_run(self) -> bool:
        return self._active_task is not None and not self._active_task.done()

    def has_open_stream(self) -> bool:
        return bool(self._subscribers)

    def _ensure_can_start(self, session: SessionCookies) -> None:
        if self.has_active_run():
            raise ActiveRunConflictError(
                "Inna operacja jest już w toku. Zatrzymaj ją lub poczekaj na zakończenie."
            )
        pause = self._store.get_scan_pause(_viewer_user_id(session), self._now_fn())
        if pause is not None:
            what = "zablokował działania" if pause.blocked else "ograniczył zapytania"
            raise ScanPausedError(
                f"Instagram {what} tego konta. "
                f"Skanowanie i usuwanie od {pause.end.astimezone():%d.%m, %H:%M}."
            )

    def _launch_task(self, run_id: str, coro: Awaitable[None]) -> None:
        cancel_event = asyncio.Event()
        self._cancel_events[run_id] = cancel_event
        task = asyncio.create_task(coro)  # type: ignore[arg-type]
        self._active_run_id = run_id
        self._active_task = task
        self._tasks[run_id] = task

    def _ensure_same_account(self, checkpoint: RunCheckpoint, session: SessionCookies) -> None:
        # Runs saved before this column existed have no known owner, so they are let through.
        owner = checkpoint.viewer_user_id
        if owner and owner != _viewer_user_id(session):
            raise RunAccountMismatchError(
                "Tę operację uruchomiono z innego konta Instagram niż wybrana sesja Firefox. "
                "Wybierz profil i kontener tamtego konta, a potem spróbuj ponownie."
            )

    def start_run(
        self,
        target_username: str,
        session: SessionCookies,
        safety_preset: SafetyPresetName,
        verify_after: bool = True,
        *,
        review: bool = False,
    ) -> str:
        self._ensure_can_start(session)
        run_id = self._store.create_run(
            target_username, safety_preset, verify_after, _viewer_user_id(session), review=review
        )
        self._launch_task(run_id, self._execute_scan_and_unsave(run_id, session))
        return run_id

    def resume_run(self, run_id: str, session: SessionCookies) -> str:
        self._ensure_can_start(session)
        report = self._store.get_report(run_id)
        if report is None:
            raise KeyError(f"Run '{run_id}' not found.")
        if not report.resumable:
            raise RunNotResumableError(
                "Tej operacji nie można wznowić (została już zakończona lub zatrzymana ze względów bezpieczeństwa konta)."
            )
        self._ensure_same_account(self._store.get_checkpoint(run_id), session)
        return self._restart(run_id, session)

    def start_unsave_selected(
        self, run_id: str, media_pks: Sequence[str], session: SessionCookies
    ) -> str:
        self._ensure_can_start(session)
        report = self._store.get_report(run_id)
        if report is None:
            raise KeyError(f"Run '{run_id}' not found.")
        if not report.can_select:
            raise RunNotResumableError(
                "W tej operacji nie można teraz wybierać postów do usunięcia "
                "(skan nie jest zakończony albo zatrzymano ją ze względów bezpieczeństwa konta)."
            )
        self._ensure_same_account(self._store.get_checkpoint(run_id), session)
        if not self._store.select_items(run_id, media_pks):
            raise RunNotResumableError("Zaznaczone posty zostały już usunięte z zapisanych.")
        return self._restart(run_id, session)

    async def refresh_links(self, run_id: str, media_pk: str, session: SessionCookies) -> None:
        """Read the photo and video links of one post again, because they expire after a few days."""
        self._ensure_can_start(session)
        report = self._store.get_report(run_id)
        if report is None:
            raise KeyError(f"Run '{run_id}' not found.")
        items = (*report.remaining_items, *report.kept_items)
        item = next((i for i in items if i.media_pk == media_pk), None)
        if item is None or not report.can_select:
            raise RunNotResumableError(
                "Nie można odświeżyć linków tego posta (nie ma go w galerii albo operację "
                "zatrzymano ze względów bezpieczeństwa konta)."
            )
        self._ensure_same_account(self._store.get_checkpoint(run_id), session)
        # As the active task it keeps scans, the author index and app updates away until it ends.
        self._active_run_id = run_id
        self._active_task = asyncio.create_task(
            self._read_links(run_id, item, report.safety_preset, session)
        )
        await self._active_task

    async def _read_links(
        self,
        run_id: str,
        item: SavedItemRecord,
        safety_preset: SafetyPresetName,
        session: SessionCookies,
    ) -> None:
        client = self._client_factory(session)
        governor = self._governor_factory(safety_preset)

        async def refuse_long_wait(seconds: float, _message: str) -> None:
            raise HourlyLimitError(
                "Limit zapytań na godzinę jest wykorzystany. "
                f"Spróbuj za {math.ceil(seconds / 60)} min."
            )

        async def wait_for_turn(_is_write: bool) -> None:
            await governor.wait_before_read(on_cooldown=refuse_long_wait)

        # A new client first loads a page for its tokens, so one refresh takes two requests.
        client.before_extra_request = wait_for_turn
        try:
            await wait_for_turn(False)
            _is_saved, media = await client.fetch_media_details(item.code)
        except InstagramSafetyAbort as exc:
            self._notify_account_alarm(_viewer_user_id(session), exc)
            raise
        finally:
            await client.aclose()
        if not media:
            raise InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR, "Instagram nie podał linków do tego posta."
            )
        image = next((file.image for file in media if file.image), item.thumbnail_url)
        self._store.upsert_saved_item(
            run_id, item.model_copy(update={"thumbnail_url": image, "media": media})
        )

    async def estimate_unsave_seconds(self, run_id: str, count: int) -> float:
        checkpoint = self._store.get_checkpoint(run_id)
        return await self._governor_factory(checkpoint.safety_preset).estimate_seconds(
            writes=count, reads=count if checkpoint.verify_after else 0
        )

    def _restart(self, run_id: str, session: SessionCookies) -> str:
        checkpoint = self._store.get_checkpoint(run_id)
        self._store.update_progress(
            run_id,
            status=RunStatus.RUNNING,
            phase=RunPhase.INITIALIZING,
            abort_code=None,
            abort_reason=None,
            resumable=False,
            finished_at=None,
        )
        if checkpoint.verify_after:
            self._store.update_verification(
                run_id, VerificationReport(status=VerificationStatus.PENDING)
            )
        self._launch_task(run_id, self._execute_scan_and_unsave(run_id, session))
        return run_id

    def start_verify_only(self, run_id: str, session: SessionCookies) -> str:
        self._ensure_can_start(session)
        report = self._store.get_report(run_id)
        if report is None:
            raise KeyError(f"Run '{run_id}' not found.")
        self._ensure_same_account(self._store.get_checkpoint(run_id), session)
        self._store.update_progress(
            run_id,
            status=RunStatus.RUNNING,
            phase=RunPhase.VERIFYING,
            abort_code=None,
            abort_reason=None,
            finished_at=None,
        )
        self._store.update_verification(
            run_id, VerificationReport(status=VerificationStatus.PENDING)
        )
        self._launch_task(
            run_id,
            self._execute_verify_only(
                run_id, session, preserve_resumable=report.resumable
            ),
        )
        return run_id

    @property
    def active_run_id(self) -> str | None:
        if not self.has_active_run():
            return None
        return self._active_run_id

    def request_stop(self, run_id: str) -> bool:
        if self._active_run_id != run_id or not self.has_active_run():
            return False
        cancel_event = self._cancel_events.get(run_id)
        if cancel_event is None:
            return False
        cancel_event.set()
        return True

    def request_stop_active(self) -> bool:
        if not self.has_active_run() or self._active_run_id is None:
            return False
        return self.request_stop(self._active_run_id)

    async def wait_for_run(self, run_id: str) -> RunReport:
        task = self._tasks.get(run_id)
        if task is not None:
            await task
        report = self._store.get_report(run_id)
        if report is None:
            raise KeyError(f"Run '{run_id}' not found.")
        return report

    def subscribe(self, run_id: str) -> AsyncIterator[RunEvent]:
        report = self._store.get_report(run_id)
        if report is None:
            raise KeyError(f"Run '{run_id}' not found.")

        async def _stream() -> AsyncIterator[RunEvent]:
            if self._active_run_id != run_id or not self.has_active_run():
                latest = self._store.get_report(run_id) or report
                yield RunEvent(
                    run_id=run_id,
                    event_type="done",
                    phase=latest.phase,
                    status=latest.status,
                    message=latest.abort_reason or "Operacja zakończona.",
                    scanned_posts=latest.scanned_posts,
                    scanned_reels=latest.scanned_reels,
                    detected_saved=latest.initial_saved.total,
                    unsaved_count=len(latest.unsaved_items),
                    failed_count=len(latest.remaining_items),
                    report=latest,
                )
                return

            queue: asyncio.Queue[RunEvent | None] = asyncio.Queue()
            self._subscribers.setdefault(run_id, []).append(queue)
            try:
                if self._last_event is not None:
                    emitted_at, last = self._last_event
                    if last.cooldown_seconds is not None:
                        left = last.cooldown_seconds - (time.monotonic() - emitted_at)
                        last = last.model_copy(update={"cooldown_seconds": max(0.0, left)})
                    yield last
                while True:
                    event = await queue.get()
                    if event is None:
                        break
                    yield event
                    if event.event_type == "done":
                        break
            finally:
                subs = self._subscribers.get(run_id)
                if subs and queue in subs:
                    subs.remove(queue)
                if subs is not None and not subs:
                    self._subscribers.pop(run_id, None)

        return _stream()

    def _broadcast(self, run_id: str, event: RunEvent | None) -> None:
        for queue in list(self._subscribers.get(run_id, ())):
            queue.put_nowait(event)

    def _emit(
        self,
        run_id: str,
        event_type: str,
        message: str,
        state: _RunProgressState,
        *,
        status: RunStatus = RunStatus.RUNNING,
        cooldown_seconds: float | None = None,
        report: RunReport | None = None,
    ) -> None:
        event = RunEvent(
            run_id=run_id,
            event_type=event_type,
            phase=state.phase,
            status=status,
            message=message,
            scanned_posts=state.scanned_posts,
            scanned_reels=state.scanned_reels,
            detected_saved=len(state.tracked_saved_pks),
            unsaved_count=len(state.unsaved_pks),
            failed_count=len(state.failed_pks),
            cooldown_seconds=cooldown_seconds,
            report=report,
        )
        self._last_event = (time.monotonic(), event)
        self._broadcast(run_id, event)

    def _init_state_from_report(
        self, run_id: str, phase: RunPhase, viewer_user_id: str = ""
    ) -> _RunProgressState:
        existing = self._store.get_report(run_id)
        if existing is None:
            return _RunProgressState(phase=phase, viewer_user_id=viewer_user_id)
        unsaved_pks = {item.media_pk for item in existing.unsaved_items}
        remaining_pks = {
            item.media_pk for item in (*existing.remaining_items, *existing.kept_items)
        }
        return _RunProgressState(
            phase=phase,
            viewer_user_id=viewer_user_id,
            scanned_posts=existing.scanned_posts,
            scanned_reels=existing.scanned_reels,
            tracked_saved_pks=unsaved_pks | remaining_pks,
            unsaved_pks=unsaved_pks,
            failed_pks={
                item.media_pk
                for item in existing.remaining_items
                if item.status != ItemStatus.DETECTED_NOT_ATTEMPTED
            },
        )

    def _notify_item_unsaved(self, viewer_user_id: str, media_pk: str) -> None:
        if self._on_item_unsaved is not None and viewer_user_id and media_pk:
            self._on_item_unsaved(viewer_user_id, media_pk)

    def _notify_account_alarm(self, viewer_user_id: str, exc: BaseException) -> None:
        if (
            not viewer_user_id
            or not isinstance(exc, InstagramSafetyAbort)
            or exc.code not in _SECURITY_ABORT_CODES
        ):
            return
        self._store.pause_account(viewer_user_id, exc.code, self._now_fn())
        if self._on_account_alarm is not None:
            self._on_account_alarm(viewer_user_id, exc.reason)

    def _make_cooldown_hook(
        self, run_id: str, state: _RunProgressState
    ) -> Callable[[float, str], Awaitable[None]]:
        async def _on_cooldown(seconds: float, message: str) -> None:
            if state.phase != RunPhase.COOLDOWN:
                state.restore_phase = state.phase
            # Live-only phase: crash recovery needs the real phase to stay in the DB.
            state.phase = RunPhase.COOLDOWN
            self._emit(
                run_id,
                event_type="cooldown",
                message=message,
                state=state,
                cooldown_seconds=seconds,
            )

        return _on_cooldown

    def _restore_phase_after_cooldown(self, state: _RunProgressState) -> None:
        if state.phase == RunPhase.COOLDOWN and state.restore_phase is not None:
            state.phase = state.restore_phase
            state.restore_phase = None

    def _limit_extra_requests(
        self,
        run_id: str,
        client: InstagramClient,
        governor: RateGovernor,
        cancel_event: asyncio.Event,
        state: _RunProgressState,
    ) -> None:
        """Put requests the client adds on its own under the same hourly limits."""
        on_cooldown = self._make_cooldown_hook(run_id, state)

        async def _before_extra_request(is_write: bool) -> None:
            wait = governor.wait_before_write if is_write else governor.wait_before_read
            await _await_or_cancel(wait(on_cooldown=on_cooldown), cancel_event)
            self._restore_phase_after_cooldown(state)

        client.before_extra_request = _before_extra_request

    async def _call_read_with_backoff(
        self,
        run_id: str,
        fn: Callable[[], Awaitable[T]],
        governor: RateGovernor,
        cancel_event: asyncio.Event,
        state: _RunProgressState,
    ) -> T:
        on_cooldown = self._make_cooldown_hook(run_id, state)
        await _await_or_cancel(
            governor.wait_before_read(on_cooldown=on_cooldown),
            cancel_event,
        )
        self._restore_phase_after_cooldown(state)

        attempt = 0
        while True:
            if cancel_event.is_set():
                raise _UserCancelledError()
            try:
                return await _await_or_cancel(fn(), cancel_event)
            except InstagramSafetyAbort as exc:
                if not exc.retryable_read or attempt >= governor.config.max_429_read_retries:
                    raise
                is_rate_limit = exc.code == AbortCode.RATE_LIMITED

                async def on_wait(seconds: float, message: str) -> None:
                    if is_rate_limit and state.viewer_user_id:
                        # Saved before the wait, because a killed process saves nothing.
                        self._store.record_limit_wait(
                            state.viewer_user_id, self._now_fn() + timedelta(seconds=seconds)
                        )
                    await on_cooldown(seconds, message)

                try:
                    await _await_or_cancel(
                        governor.wait_for_backoff(attempt, exc.reason, on_cooldown=on_wait),
                        cancel_event,
                    )
                except _UserCancelledError:
                    # Otherwise stopping and resuming would skip the wait.
                    self._notify_account_alarm(state.viewer_user_id, exc)
                    raise
                self._restore_phase_after_cooldown(state)
                attempt += 1

    def _record_detected(
        self, run_id: str, item: MediaItem | SavedItemRecord, state: _RunProgressState
    ) -> SavedItemRecord:
        record = SavedItemRecord(
            media_pk=item.media_pk,
            code=item.code,
            kind=item.kind,
            url=item.url,
            initial_saved=True,
            current_saved=True,
            status=ItemStatus.DETECTED_NOT_ATTEMPTED,
            thumbnail_url=item.thumbnail_url,
            media=item.media,
        )
        state.tracked_saved_pks.add(item.media_pk)
        self._store.upsert_saved_item(run_id, record)
        return record

    async def _unsave_item(
        self,
        run_id: str,
        item: MediaItem | SavedItemRecord,
        client: InstagramClient,
        governor: RateGovernor,
        cancel_event: asyncio.Event,
        state: _RunProgressState,
    ) -> None:
        on_cooldown = self._make_cooldown_hook(run_id, state)
        record = self._record_detected(run_id, item, state)

        if cancel_event.is_set():
            raise _UserCancelledError()

        await _await_or_cancel(
            governor.wait_before_write(on_cooldown=on_cooldown),
            cancel_event,
        )
        self._restore_phase_after_cooldown(state)

        if cancel_event.is_set():
            raise _UserCancelledError()

        try:
            await client.unsave_media(item.media_pk)
        except _UserCancelledError:
            raise
        except Exception as exc:
            reason = (
                exc.reason
                if isinstance(exc, InstagramSafetyAbort)
                else f"Nieoczekiwany błąd podczas usuwania z zapisanych: {exc}"
            )
            state.failed_pks.add(item.media_pk)
            self._store.upsert_saved_item(
                run_id,
                record.model_copy(
                    update={"status": ItemStatus.UNSAVE_FAILED, "error_reason": reason}
                ),
            )
            self._emit(
                run_id,
                event_type="item",
                message=f"Nie udało się usunąć z zapisanych: {item.url}",
                state=state,
            )
            if isinstance(exc, InstagramSafetyAbort):
                raise
            raise InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR, reason, retryable_read=False
            ) from exc

        state.failed_pks.discard(item.media_pk)
        state.unsaved_pks.add(item.media_pk)
        self._store.upsert_saved_item(
            run_id,
            record.model_copy(
                update={"current_saved": False, "status": ItemStatus.UNSAVED_UNVERIFIED}
            ),
        )
        self._notify_item_unsaved(state.viewer_user_id, item.media_pk)
        self._emit(
            run_id,
            event_type="item",
            message=f"Usunięto z zapisanych: {item.url}",
            state=state,
        )

    async def _resolve_target_user_id(
        self,
        run_id: str,
        target_username: str,
        existing_user_id: str | None,
        client: InstagramClient,
        governor: RateGovernor,
        cancel_event: asyncio.Event,
        state: _RunProgressState,
    ) -> str:
        if existing_user_id:
            setter = getattr(client, "set_target_username", None)
            if callable(setter):
                setter(existing_user_id, target_username)
            return existing_user_id

        profile = await self._call_read_with_backoff(
            run_id,
            lambda: client.get_profile(target_username),
            governor,
            cancel_event,
            state,
        )
        if profile.is_private and not profile.followed_by_viewer:
            raise InstagramSafetyAbort(
                AbortCode.PROFILE_PRIVATE,
                f"Profil '@{profile.username}' jest prywatny i nie jest obserwowany przez aktywne konto Firefox.",
                retryable_read=False,
            )

        self._store.update_progress(run_id, target_user_id=profile.user_id)
        return profile.user_id

    async def _index_rules_out(
        self,
        run_id: str,
        item: MediaItem,
        client: InstagramClient,
        governor: RateGovernor,
        cancel_event: asyncio.Event,
        state: _RunProgressState,
    ) -> bool:
        """True when a complete index shows that the post is not saved."""
        viewer_user_id = state.viewer_user_id
        if self._read_new_saved_posts is None or not viewer_user_id:
            return False
        if state.index_is_complete is None:

            async def read_page(cursor: str | None) -> SavedIndexPage:
                self._emit(
                    run_id,
                    event_type="progress",
                    message="Doczytywanie nowych zapisanych...",
                    state=state,
                )
                return await self._call_read_with_backoff(
                    run_id,
                    lambda: client.fetch_saved_posts_page(cursor),
                    governor,
                    cancel_event,
                    state,
                )

            state.index_is_complete = await self._read_new_saved_posts(viewer_user_id, read_page)
            # The list must hold every saved post that this scan has already found.
            still_saved = state.tracked_saved_pks - state.unsaved_pks
            if still_saved - self._store.get_saved_index_known_pks(
                viewer_user_id, list(still_saved)
            ):
                state.index_is_complete = False
        return state.index_is_complete and not self._store.is_in_saved_index(
            viewer_user_id, item.media_pk
        )

    async def _scan_feed_pass(
        self,
        run_id: str,
        *,
        is_reels: bool,
        review: bool,
        target_username: str,
        target_user_id: str,
        initial_cursor: str | None,
        seen_pks: set[str],
        client: InstagramClient,
        governor: RateGovernor,
        cancel_event: asyncio.Event,
        state: _RunProgressState,
    ) -> None:
        phase = RunPhase.SCANNING_REELS if is_reels else RunPhase.SCANNING_POSTS
        state.phase = phase
        self._store.update_progress(run_id, phase=phase)
        self._emit(
            run_id,
            event_type="progress",
            message="Skanowanie rolek..." if is_reels else "Skanowanie postów...",
            state=state,
        )

        cursor = initial_cursor
        seen_cursors: set[str] = set()
        if cursor is not None:
            seen_cursors.add(cursor)

        while True:
            if cancel_event.is_set():
                raise _UserCancelledError()

            cur_cursor = cursor
            if is_reels:
                page: FeedPage = await self._call_read_with_backoff(
                    run_id,
                    lambda c=cur_cursor: client.fetch_reels_page(target_user_id, max_id=c),
                    governor,
                    cancel_event,
                    state,
                )
            else:
                page = await self._call_read_with_backoff(
                    run_id,
                    lambda c=cur_cursor: client.fetch_posts_page(target_user_id, max_id=c),
                    governor,
                    cancel_event,
                    state,
                )

            pending_seen: list[tuple[str, MediaKind]] = []
            not_saved: list[str] = []
            try:
                for item in page.items:
                    if cancel_event.is_set():
                        raise _UserCancelledError()

                    already_seen = item.media_pk in seen_pks
                    if already_seen and is_reels:
                        # Already scanned (and unsaved if needed) during the main posts grid pass or prior resume.
                        continue

                    if item.media_pk in state.unsaved_pks:
                        if not already_seen:
                            seen_pks.add(item.media_pk)
                            pending_seen.append((item.media_pk, item.kind))
                            if item.kind == MediaKind.REEL:
                                state.scanned_reels += 1
                            else:
                                state.scanned_posts += 1
                        continue

                    if item.has_viewer_saved is not None:
                        is_saved = item.has_viewer_saved
                    elif await self._index_rules_out(
                        run_id, item, client, governor, cancel_event, state
                    ):
                        is_saved = False
                    else:
                        is_saved, media = await self._call_read_with_backoff(
                            run_id,
                            lambda code=item.code: client.fetch_media_details(code),
                            governor,
                            cancel_event,
                            state,
                        )
                        item = item.model_copy(update={"media": media or item.media})

                    if not already_seen:
                        seen_pks.add(item.media_pk)
                        pending_seen.append((item.media_pk, item.kind))
                        if item.kind == MediaKind.REEL:
                            state.scanned_reels += 1
                        else:
                            state.scanned_posts += 1

                    if not is_saved:
                        not_saved.append(item.media_pk)
                        continue

                    if state.viewer_user_id:
                        self._store.upsert_saved_index_items(
                            state.viewer_user_id,
                            [
                                SavedIndexItem(
                                    media_pk=item.media_pk,
                                    code=item.code,
                                    kind=item.kind,
                                    author_username=item.author_username or target_username,
                                )
                            ],
                            from_scan=True,
                        )

                    if review:
                        self._record_detected(run_id, item, state)
                        self._emit(
                            run_id,
                            event_type="item",
                            message=f"Znaleziono zapisany: {item.url}",
                            state=state,
                        )
                        continue

                    await self._unsave_item(
                        run_id, item, client, governor, cancel_event, state
                    )
            finally:
                if pending_seen:
                    self._store.record_seen_media_batch(run_id, pending_seen)
                if not_saved and state.viewer_user_id:
                    self._store.drop_from_saved_index(state.viewer_user_id, not_saved)

            cursor = _next_cursor(page, seen_cursors)
            if cursor is not None:
                if is_reels:
                    self._store.update_progress(
                        run_id,
                        reels_cursor=cursor,
                        scanned_posts=state.scanned_posts,
                        scanned_reels=state.scanned_reels,
                    )
                else:
                    self._store.update_progress(
                        run_id,
                        posts_cursor=cursor,
                        scanned_posts=state.scanned_posts,
                        scanned_reels=state.scanned_reels,
                    )
                self._emit(
                    run_id,
                    event_type="progress",
                    message=(
                        f"Przeskanowano {state.scanned_posts} postów i {state.scanned_reels} rolek..."
                    ),
                    state=state,
                )
            else:
                if is_reels:
                    self._store.update_progress(
                        run_id,
                        reels_cursor=None,
                        reels_done=True,
                        scanned_posts=state.scanned_posts,
                        scanned_reels=state.scanned_reels,
                    )
                else:
                    self._store.update_progress(
                        run_id,
                        posts_cursor=None,
                        posts_done=True,
                        scanned_posts=state.scanned_posts,
                        scanned_reels=state.scanned_reels,
                    )
                self._emit(
                    run_id,
                    event_type="progress",
                    message=(
                        f"Zakończono skanowanie {'rolek' if is_reels else 'postów'} "
                        f"({state.scanned_posts} postów, {state.scanned_reels} rolek)."
                    ),
                    state=state,
                )
                break

    async def _verify_unsaved_items(
        self,
        run_id: str,
        client: InstagramClient,
        governor: RateGovernor,
        cancel_event: asyncio.Event,
        state: _RunProgressState,
    ) -> VerificationReport:
        """Read-only check of unsaved items that are not confirmed yet, one request each."""
        # shortcut: hundreds of picked items cost more requests than reading the whole profile,
        # worth changing when such large selections become common.
        state.phase = RunPhase.VERIFYING
        self._store.update_progress(run_id, phase=RunPhase.VERIFYING)
        report = self._store.get_report(run_id)
        attempted = [
            item
            for item in (*report.unsaved_items, *report.remaining_items)
            if item.status
            not in (ItemStatus.DETECTED_NOT_ATTEMPTED, ItemStatus.UNSAVED_VERIFIED)
        ] if report else []

        discrepancy_urls: list[str] = []
        for number, item in enumerate(attempted, start=1):
            self._emit(
                run_id,
                event_type="verification",
                message=f"Weryfikacja read-only: {number} z {len(attempted)} zaznaczonych...",
                state=state,
            )
            is_saved = await self._call_read_with_backoff(
                run_id,
                lambda code=item.code: client.fetch_media_saved_status(code),
                governor,
                cancel_event,
                state,
            )
            if is_saved:
                state.unsaved_pks.discard(item.media_pk)
                state.failed_pks.add(item.media_pk)
                discrepancy_urls.append(item.url)
                update = _STILL_SAVED_UPDATE
            else:
                if item.media_pk not in state.unsaved_pks:
                    self._notify_item_unsaved(state.viewer_user_id, item.media_pk)
                state.failed_pks.discard(item.media_pk)
                state.unsaved_pks.add(item.media_pk)
                update = _VERIFIED_UPDATE
            self._store.upsert_saved_item(run_id, item.model_copy(update=update))

        verification = VerificationReport(
            status=VerificationStatus.COMPLETED,
            discrepancy_urls=discrepancy_urls,
            verified_at=utc_now_iso(),
        )
        self._store.update_verification(run_id, verification)
        return verification

    async def _run_verification_pass(
        self,
        run_id: str,
        target_user_id: str,
        client: InstagramClient,
        governor: RateGovernor,
        cancel_event: asyncio.Event,
        state: _RunProgressState,
    ) -> VerificationReport:
        if self._store.get_checkpoint(run_id).review:
            return await self._verify_unsaved_items(run_id, client, governor, cancel_event, state)

        state.phase = RunPhase.VERIFYING
        self._store.update_progress(run_id, phase=RunPhase.VERIFYING)
        self._emit(
            run_id,
            event_type="verification",
            message="Rozpoczęto weryfikację read-only profilu...",
            state=state,
        )

        seen_pks: set[str] = set()
        still_saved_by_pk: dict[str, MediaItem] = {}
        v_scanned_posts = 0
        v_scanned_reels = 0

        for is_reels in (False, True):
            cursor: str | None = None
            seen_cursors: set[str] = set()
            while True:
                if cancel_event.is_set():
                    raise _UserCancelledError()

                cur_cursor = cursor
                if is_reels:
                    page = await self._call_read_with_backoff(
                        run_id,
                        lambda c=cur_cursor: client.fetch_reels_page(target_user_id, max_id=c),
                        governor,
                        cancel_event,
                        state,
                    )
                else:
                    page = await self._call_read_with_backoff(
                        run_id,
                        lambda c=cur_cursor: client.fetch_posts_page(target_user_id, max_id=c),
                        governor,
                        cancel_event,
                        state,
                    )

                for item in page.items:
                    if item.media_pk in seen_pks:
                        continue
                    seen_pks.add(item.media_pk)
                    if item.kind == MediaKind.REEL:
                        v_scanned_reels += 1
                    else:
                        v_scanned_posts += 1

                    if item.has_viewer_saved is None:
                        is_saved = await self._call_read_with_backoff(
                            run_id,
                            lambda code=item.code: client.fetch_media_saved_status(code),
                            governor,
                            cancel_event,
                            state,
                        )
                    else:
                        is_saved = item.has_viewer_saved

                    if is_saved and item.media_pk not in still_saved_by_pk:
                        still_saved_by_pk[item.media_pk] = item

                self._emit(
                    run_id,
                    event_type="verification",
                    message=(
                        f"Weryfikacja read-only: sprawdzono {v_scanned_posts} postów "
                        f"i {v_scanned_reels} rolek..."
                    ),
                    state=state,
                )

                cursor = _next_cursor(page, seen_cursors)
                if cursor is None:
                    break

        existing_report = self._store.get_report(run_id)
        existing_unsaved = existing_report.unsaved_items if existing_report else []
        existing_remaining = existing_report.remaining_items if existing_report else []
        existing_by_pk: dict[str, SavedItemRecord] = {
            item.media_pk: item for item in (*existing_unsaved, *existing_remaining)
        }

        discrepancy_urls: list[str] = []
        for item in existing_unsaved:
            if item.media_pk in still_saved_by_pk:
                state.unsaved_pks.discard(item.media_pk)
                state.failed_pks.add(item.media_pk)
                self._store.upsert_saved_item(
                    run_id, item.model_copy(update=_STILL_SAVED_UPDATE)
                )
                discrepancy_urls.append(item.url)
            elif item.media_pk in seen_pks:
                self._store.upsert_saved_item(run_id, item.model_copy(update=_VERIFIED_UPDATE))

        for item in existing_remaining:
            if item.media_pk in still_saved_by_pk:
                self._store.upsert_saved_item(
                    run_id,
                    item.model_copy(
                        update={
                            **_STILL_SAVED_UPDATE,
                            "error_reason": item.error_reason
                            or _STILL_SAVED_UPDATE["error_reason"],
                        }
                    ),
                )
            elif item.media_pk in seen_pks:
                state.failed_pks.discard(item.media_pk)
                state.unsaved_pks.add(item.media_pk)
                self._store.upsert_saved_item(run_id, item.model_copy(update=_VERIFIED_UPDATE))
                self._notify_item_unsaved(state.viewer_user_id, item.media_pk)

        for pk, media in still_saved_by_pk.items():
            if pk not in existing_by_pk:
                state.tracked_saved_pks.add(pk)
                state.failed_pks.add(pk)
                self._store.upsert_saved_item(
                    run_id,
                    SavedItemRecord(
                        media_pk=media.media_pk,
                        code=media.code,
                        kind=media.kind,
                        url=media.url,
                        initial_saved=True,
                        current_saved=True,
                        status=ItemStatus.STILL_SAVED,
                        error_reason="Wykryto jako zapisany podczas weryfikacji read-only.",
                    ),
                )
                discrepancy_urls.append(media.url)

        verified_posts = sum(
            1 for media in still_saved_by_pk.values() if media.kind == MediaKind.POST
        )
        verified_reels = sum(
            1 for media in still_saved_by_pk.values() if media.kind == MediaKind.REEL
        )
        verification = VerificationReport(
            status=VerificationStatus.COMPLETED,
            verified_saved=CountBreakdown(
                total=verified_posts + verified_reels,
                posts=verified_posts,
                reels=verified_reels,
            ),
            scanned_posts=v_scanned_posts,
            scanned_reels=v_scanned_reels,
            discrepancy_urls=discrepancy_urls,
            error=None,
            verified_at=utc_now_iso(),
        )
        self._store.update_verification(run_id, verification)
        return verification

    def _finalize_verification_error(
        self,
        run_id: str,
        exc: BaseException,
        state: _RunProgressState,
        *,
        resumable: bool,
    ) -> None:
        self._notify_account_alarm(state.viewer_user_id, exc)
        if isinstance(exc, InstagramSafetyAbort) and exc.code not in _RESUMABLE_ABORT_CODES:
            resumable = False
        if isinstance(exc, _UserCancelledError):
            verification_status = VerificationStatus.SKIPPED_ABORT
            abort_code = AbortCode.USER_CANCELLED
            reason = "Weryfikacja read-only została zatrzymana przez użytkownika."
        elif isinstance(exc, InstagramSafetyAbort):
            verification_status = VerificationStatus.FAILED
            abort_code = (
                AbortCode.VERIFICATION_FAILED
                if exc.code == AbortCode.NETWORK_ERROR
                else exc.code
            )
            reason = exc.reason
        else:
            verification_status = VerificationStatus.FAILED
            abort_code = AbortCode.VERIFICATION_FAILED
            reason = f"Błąd podczas weryfikacji read-only: {exc}"

        self._store.update_verification(
            run_id,
            VerificationReport(status=verification_status, error=reason),
        )
        final_status = self._derive_final_status(
            run_id,
            aborted=True,
            verify_after=True,
            verification_status=verification_status,
        )
        self._store.finalize_run(
            run_id,
            final_status,
            RunPhase.ABORTED,
            abort_code,
            reason,
            resumable=resumable,
        )

    def _derive_final_status(
        self,
        run_id: str,
        *,
        aborted: bool,
        verify_after: bool,
        verification_status: VerificationStatus,
    ) -> RunStatus:
        report = self._store.get_report(run_id)
        unsaved_count = len(report.unsaved_items) if report else 0
        remaining_count = len(report.remaining_items) if report else 0
        verification_ok = (not verify_after) or (
            verification_status == VerificationStatus.COMPLETED
        )
        if not aborted and remaining_count == 0 and verification_ok:
            return RunStatus.SUCCESS
        if unsaved_count > 0:
            return RunStatus.PARTIAL_SUCCESS
        return RunStatus.FAILED

    def _finalize_scan_abort(
        self,
        run_id: str,
        checkpoint: RunCheckpoint,
        state: _RunProgressState,
        *,
        abort_code: AbortCode,
        reason: str,
        resumable: bool,
    ) -> None:
        self._store.update_progress(
            run_id,
            scanned_posts=state.scanned_posts,
            scanned_reels=state.scanned_reels,
        )
        self._store.update_verification(
            run_id,
            VerificationReport(status=VerificationStatus.SKIPPED_ABORT),
        )
        final_status = self._derive_final_status(
            run_id,
            aborted=True,
            verify_after=checkpoint.verify_after,
            verification_status=VerificationStatus.SKIPPED_ABORT,
        )
        self._store.finalize_run(
            run_id,
            final_status,
            RunPhase.ABORTED,
            abort_code,
            reason,
            resumable=resumable,
        )

    def _finish_and_notify(self, run_id: str, state: _RunProgressState) -> None:
        report = self._store.get_report(run_id)
        if report is not None:
            state.phase = report.phase
            state.scanned_posts = report.scanned_posts
            state.scanned_reels = report.scanned_reels
            self._emit(
                run_id,
                event_type="done",
                message=report.abort_reason or "Operacja zakończona.",
                state=state,
                status=report.status,
                report=report,
            )
        self._broadcast(run_id, None)
        if self._active_run_id == run_id:
            self._active_run_id = None
            self._active_task = None
            self._last_event = None
        self._cancel_events.pop(run_id, None)
        self._tasks.pop(run_id, None)

    async def _execute_scan_and_unsave(
        self, run_id: str, session: SessionCookies
    ) -> None:
        checkpoint = self._store.get_checkpoint(run_id)
        client = self._client_factory(session)
        governor = self._governor_factory(checkpoint.safety_preset)
        cancel_event = self._cancel_events[run_id]
        viewer_user_id = _viewer_user_id(session)
        state = self._init_state_from_report(
            run_id, RunPhase.INITIALIZING, viewer_user_id=viewer_user_id
        )
        self._limit_extra_requests(run_id, client, governor, cancel_event, state)

        try:
            self._emit(
                run_id,
                event_type="progress",
                message=f"Skanowanie profilu @{checkpoint.target_username}...",
                state=state,
            )
            target_user_id = await self._resolve_target_user_id(
                run_id,
                checkpoint.target_username,
                checkpoint.target_user_id,
                client,
                governor,
                cancel_event,
                state,
            )

            # Re-attempt any pending/failed items persisted before a pause/resume
            existing = self._store.get_report(run_id)
            if existing is not None:
                retry_candidates = [
                    item
                    for item in existing.remaining_items
                    if item.status
                    in (
                        ItemStatus.DETECTED_NOT_ATTEMPTED,
                        ItemStatus.UNSAVE_FAILED,
                        ItemStatus.STILL_SAVED,
                    )
                ]
                if checkpoint.review and retry_candidates:
                    state.phase = RunPhase.UNSAVING
                    self._store.update_progress(run_id, phase=RunPhase.UNSAVING)
                for pending_item in retry_candidates:
                    if cancel_event.is_set():
                        raise _UserCancelledError()
                    await self._unsave_item(
                        run_id, pending_item, client, governor, cancel_event, state
                    )

            seen_pks = self._store.get_seen_pks(run_id)

            if not checkpoint.posts_done:
                await self._scan_feed_pass(
                    run_id,
                    is_reels=False,
                    review=checkpoint.review,
                    target_username=checkpoint.target_username,
                    target_user_id=target_user_id,
                    initial_cursor=checkpoint.posts_cursor,
                    seen_pks=seen_pks,
                    client=client,
                    governor=governor,
                    cancel_event=cancel_event,
                    state=state,
                )

            if not checkpoint.reels_done:
                await self._scan_feed_pass(
                    run_id,
                    is_reels=True,
                    review=checkpoint.review,
                    target_username=checkpoint.target_username,
                    target_user_id=target_user_id,
                    initial_cursor=checkpoint.reels_cursor,
                    seen_pks=seen_pks,
                    client=client,
                    governor=governor,
                    cancel_event=cancel_event,
                    state=state,
                )

            scanned = self._store.get_report(run_id)
            if scanned and scanned.kept_items and not (
                scanned.unsaved_items or scanned.remaining_items
            ):
                self._store.finalize_run(run_id, RunStatus.SUCCESS, RunPhase.REVIEW)
                return

            if checkpoint.verify_after:
                try:
                    verification = await self._run_verification_pass(
                        run_id,
                        target_user_id,
                        client,
                        governor,
                        cancel_event,
                        state,
                    )
                except (_UserCancelledError, InstagramSafetyAbort, Exception) as exc:
                    self._finalize_verification_error(run_id, exc, state, resumable=False)
                    return

                final_status = self._derive_final_status(
                    run_id,
                    aborted=False,
                    verify_after=True,
                    verification_status=verification.status,
                )
                self._store.finalize_run(
                    run_id,
                    final_status,
                    RunPhase.COMPLETED,
                    abort_code=None,
                    abort_reason=None,
                    resumable=False,
                )
            else:
                self._store.update_verification(
                    run_id,
                    VerificationReport(status=VerificationStatus.SKIPPED_DISABLED),
                )
                final_status = self._derive_final_status(
                    run_id,
                    aborted=False,
                    verify_after=False,
                    verification_status=VerificationStatus.SKIPPED_DISABLED,
                )
                self._store.finalize_run(
                    run_id,
                    final_status,
                    RunPhase.COMPLETED,
                    abort_code=None,
                    abort_reason=None,
                    resumable=False,
                )

        except _UserCancelledError:
            self._finalize_scan_abort(
                run_id,
                checkpoint,
                state,
                abort_code=AbortCode.USER_CANCELLED,
                reason="Operacja zatrzymana przez użytkownika.",
                resumable=True,
            )
        except InstagramSafetyAbort as exc:
            self._notify_account_alarm(viewer_user_id, exc)
            self._finalize_scan_abort(
                run_id,
                checkpoint,
                state,
                abort_code=exc.code,
                reason=exc.reason,
                resumable=exc.code in _RESUMABLE_ABORT_CODES,
            )
        except Exception as exc:
            self._finalize_scan_abort(
                run_id,
                checkpoint,
                state,
                abort_code=AbortCode.NETWORK_ERROR,
                reason=f"Nieoczekiwany błąd podczas skanowania: {exc}",
                resumable=True,
            )
        finally:
            try:
                await client.aclose()
            finally:
                self._finish_and_notify(run_id, state)

    async def _execute_verify_only(
        self,
        run_id: str,
        session: SessionCookies,
        *,
        preserve_resumable: bool = False,
    ) -> None:
        checkpoint = self._store.get_checkpoint(run_id)
        client = self._client_factory(session)
        governor = self._governor_factory(checkpoint.safety_preset)
        cancel_event = self._cancel_events[run_id]
        viewer_user_id = _viewer_user_id(session)
        state = self._init_state_from_report(
            run_id, RunPhase.VERIFYING, viewer_user_id=viewer_user_id
        )
        self._limit_extra_requests(run_id, client, governor, cancel_event, state)

        try:
            target_user_id = await self._resolve_target_user_id(
                run_id,
                checkpoint.target_username,
                checkpoint.target_user_id,
                client,
                governor,
                cancel_event,
                state,
            )
            verification = await self._run_verification_pass(
                run_id,
                target_user_id,
                client,
                governor,
                cancel_event,
                state,
            )
            final_status = self._derive_final_status(
                run_id,
                aborted=False,
                verify_after=True,
                verification_status=verification.status,
            )
            self._store.finalize_run(
                run_id,
                final_status,
                RunPhase.COMPLETED,
                abort_code=None,
                abort_reason=None,
                resumable=preserve_resumable and final_status != RunStatus.SUCCESS,
            )
        except (_UserCancelledError, InstagramSafetyAbort, Exception) as exc:
            self._finalize_verification_error(
                run_id, exc, state, resumable=preserve_resumable
            )
        finally:
            try:
                await client.aclose()
            finally:
                self._finish_and_notify(run_id, state)
