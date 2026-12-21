"""Two-phase Instagram unsave and read-only verification orchestrator."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TypeVar

from backend.app.instagram_client import FeedPage, InstagramClient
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
    SavedItemRecord,
    SessionCookies,
    VerificationReport,
    VerificationStatus,
)
from backend.app.rate_limiter import InstagramSafetyAbort, RateGovernor
from backend.app.run_store import RunStore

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


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ActiveRunConflictError(Exception):
    """Raised when attempting to start/resume/verify while another run is active."""


class _UserCancelledError(Exception):
    """Internal sentinel raised when the user requests safe stop."""


@dataclass
class _RunProgressState:
    phase: RunPhase
    scanned_posts: int = 0
    scanned_reels: int = 0
    tracked_saved_pks: set[str] = field(default_factory=set)
    unsaved_pks: set[str] = field(default_factory=set)
    failed_pks: set[str] = field(default_factory=set)
    restore_phase: RunPhase | None = None


async def _await_or_cancel(coro: Awaitable[T], cancel_event: asyncio.Event) -> T:
    if cancel_event.is_set():
        close_fn = getattr(coro, "close", None)
        if callable(close_fn):
            close_fn()
        raise _UserCancelledError()

    work_task = asyncio.ensure_future(coro)
    cancel_task = asyncio.create_task(cancel_event.wait())
    try:
        done, _pending = await asyncio.wait(
            {work_task, cancel_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_task in done and not work_task.done():
            work_task.cancel()
            try:
                await work_task
            except asyncio.CancelledError:
                pass
            raise _UserCancelledError()
        return await work_task
    finally:
        if not cancel_task.done():
            cancel_task.cancel()
            try:
                await cancel_task
            except asyncio.CancelledError:
                pass


class UnsaveService:
    """Coordinates scanning, immediate unsaving, read-only verification, resume, and SSE events."""

    def __init__(
        self,
        store: RunStore,
        client_factory: Callable[[SessionCookies], InstagramClient],
        governor_factory: Callable[[SafetyPresetName], RateGovernor],
    ) -> None:
        self._store = store
        self._client_factory = client_factory
        self._governor_factory = governor_factory
        self._active_run_id: str | None = None
        self._active_task: asyncio.Task[None] | None = None
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._subscribers: dict[str, list[asyncio.Queue[RunEvent | None]]] = {}

    def has_active_run(self) -> bool:
        return self._active_task is not None and not self._active_task.done()

    def _ensure_no_active_run(self) -> None:
        if self.has_active_run():
            raise ActiveRunConflictError(
                "Inna operacja jest już w toku. Zatrzymaj ją lub poczekaj na zakończenie."
            )

    def _launch_task(self, run_id: str, coro: Awaitable[None]) -> None:
        cancel_event = asyncio.Event()
        self._cancel_events[run_id] = cancel_event
        task = asyncio.create_task(coro)  # type: ignore[arg-type]
        self._active_run_id = run_id
        self._active_task = task
        self._tasks[run_id] = task

    def start_run(
        self,
        target_username: str,
        session: SessionCookies,
        safety_preset: SafetyPresetName,
        verify_after: bool = True,
    ) -> str:
        self._ensure_no_active_run()
        run_id = self._store.create_run(target_username, safety_preset, verify_after)
        self._launch_task(run_id, self._execute_scan_and_unsave(run_id, session))
        return run_id

    def resume_run(self, run_id: str, session: SessionCookies) -> str:
        self._ensure_no_active_run()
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
        self._ensure_no_active_run()
        self._store.get_checkpoint(run_id)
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
        self._launch_task(run_id, self._execute_verify_only(run_id, session))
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
        self._broadcast(run_id, event)

    def _init_state_from_report(self, run_id: str, phase: RunPhase) -> _RunProgressState:
        existing = self._store.get_report(run_id)
        if existing is None:
            return _RunProgressState(phase=phase)
        unsaved_pks = {item.media_pk for item in existing.unsaved_items}
        failed_pks = {item.media_pk for item in existing.remaining_items}
        return _RunProgressState(
            phase=phase,
            scanned_posts=existing.scanned_posts,
            scanned_reels=existing.scanned_reels,
            tracked_saved_pks=unsaved_pks | failed_pks,
            unsaved_pks=unsaved_pks,
            failed_pks=failed_pks,
        )

    def _make_cooldown_hook(
        self, run_id: str, state: _RunProgressState
    ) -> Callable[[float, str], Awaitable[None]]:
        async def _on_cooldown(seconds: float, message: str) -> None:
            if state.phase != RunPhase.COOLDOWN:
                state.restore_phase = state.phase
            state.phase = RunPhase.COOLDOWN
            self._store.update_progress(run_id, phase=RunPhase.COOLDOWN)
            self._emit(
                run_id,
                event_type="cooldown",
                message=message,
                state=state,
                cooldown_seconds=seconds,
            )

        return _on_cooldown

    def _restore_phase_after_cooldown(self, run_id: str, state: _RunProgressState) -> None:
        if state.phase == RunPhase.COOLDOWN and state.restore_phase is not None:
            state.phase = state.restore_phase
            state.restore_phase = None
            self._store.update_progress(run_id, phase=state.phase)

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
        self._restore_phase_after_cooldown(run_id, state)

        attempt = 0
        while True:
            if cancel_event.is_set():
                raise _UserCancelledError()
            try:
                return await _await_or_cancel(fn(), cancel_event)
            except InstagramSafetyAbort as exc:
                if not exc.retryable_read or attempt >= governor.config.max_429_read_retries:
                    raise
                await _await_or_cancel(
                    governor.wait_for_backoff(attempt, on_cooldown=on_cooldown),
                    cancel_event,
                )
                self._restore_phase_after_cooldown(run_id, state)
                attempt += 1

    async def _unsave_item(
        self,
        run_id: str,
        media_pk: str,
        code: str,
        kind: MediaKind,
        url: str,
        client: InstagramClient,
        governor: RateGovernor,
        cancel_event: asyncio.Event,
        state: _RunProgressState,
    ) -> None:
        on_cooldown = self._make_cooldown_hook(run_id, state)
        state.tracked_saved_pks.add(media_pk)
        state.failed_pks.add(media_pk)
        self._store.upsert_saved_item(
            run_id,
            SavedItemRecord(
                media_pk=media_pk,
                code=code,
                kind=kind,
                url=url,
                initial_saved=True,
                current_saved=True,
                status=ItemStatus.DETECTED_NOT_ATTEMPTED,
                error_reason=None,
            ),
        )

        if cancel_event.is_set():
            raise _UserCancelledError()

        await _await_or_cancel(
            governor.wait_before_write(on_cooldown=on_cooldown),
            cancel_event,
        )
        self._restore_phase_after_cooldown(run_id, state)

        if cancel_event.is_set():
            raise _UserCancelledError()

        try:
            await client.unsave_media(media_pk)
        except InstagramSafetyAbort as exc:
            self._store.upsert_saved_item(
                run_id,
                SavedItemRecord(
                    media_pk=media_pk,
                    code=code,
                    kind=kind,
                    url=url,
                    initial_saved=True,
                    current_saved=True,
                    status=ItemStatus.UNSAVE_FAILED,
                    error_reason=exc.reason,
                ),
            )
            self._emit(
                run_id,
                event_type="item",
                message=f"Nie udało się usunąć z zapisanych: {url}",
                state=state,
            )
            raise
        except Exception as exc:
            reason = f"Nieoczekiwany błąd podczas usuwania z zapisanych: {exc}"
            self._store.upsert_saved_item(
                run_id,
                SavedItemRecord(
                    media_pk=media_pk,
                    code=code,
                    kind=kind,
                    url=url,
                    initial_saved=True,
                    current_saved=True,
                    status=ItemStatus.UNSAVE_FAILED,
                    error_reason=reason,
                ),
            )
            raise InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR, reason, retryable_read=False
            ) from exc

        state.failed_pks.discard(media_pk)
        state.unsaved_pks.add(media_pk)
        self._store.upsert_saved_item(
            run_id,
            SavedItemRecord(
                media_pk=media_pk,
                code=code,
                kind=kind,
                url=url,
                initial_saved=True,
                current_saved=False,
                status=ItemStatus.UNSAVED_UNVERIFIED,
                error_reason=None,
            ),
        )
        self._emit(
            run_id,
            event_type="item",
            message=f"Usunięto z zapisanych: {url}",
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

    async def _scan_feed_pass(
        self,
        run_id: str,
        *,
        is_reels: bool,
        target_user_id: str,
        initial_cursor: str | None,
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

            for item in page.items:
                if cancel_event.is_set():
                    raise _UserCancelledError()

                is_new = self._store.record_seen_media(run_id, item.media_pk, item.kind)
                if is_new:
                    if item.kind == MediaKind.REEL:
                        state.scanned_reels += 1
                    else:
                        state.scanned_posts += 1
                elif is_reels:
                    # Already scanned (and unsaved if needed) during the main posts grid pass.
                    continue

                if item.media_pk in state.unsaved_pks:
                    continue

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

                if not is_saved:
                    continue

                await self._unsave_item(
                    run_id,
                    item.media_pk,
                    item.code,
                    item.kind,
                    item.url,
                    client,
                    governor,
                    cancel_event,
                    state,
                )

            has_next = bool(
                page.more_available
                and page.next_max_id is not None
                and page.next_max_id not in seen_cursors
            )
            if has_next:
                cursor = page.next_max_id
                assert cursor is not None
                seen_cursors.add(cursor)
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

    async def _run_verification_pass(
        self,
        run_id: str,
        target_user_id: str,
        client: InstagramClient,
        governor: RateGovernor,
        cancel_event: asyncio.Event,
        state: _RunProgressState,
    ) -> VerificationReport:
        """Read-only re-scan of posts and reels. Never issues unsave_media calls."""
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

                has_next = bool(
                    page.more_available
                    and page.next_max_id is not None
                    and page.next_max_id not in seen_cursors
                )
                if has_next:
                    cursor = page.next_max_id
                    assert cursor is not None
                    seen_cursors.add(cursor)
                else:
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
                    run_id,
                    SavedItemRecord(
                        media_pk=item.media_pk,
                        code=item.code,
                        kind=item.kind,
                        url=item.url,
                        initial_saved=item.initial_saved,
                        current_saved=True,
                        status=ItemStatus.STILL_SAVED,
                        error_reason="Element nadal jest zapisany po weryfikacji read-only.",
                    ),
                )
                discrepancy_urls.append(item.url)
            else:
                self._store.upsert_saved_item(
                    run_id,
                    SavedItemRecord(
                        media_pk=item.media_pk,
                        code=item.code,
                        kind=item.kind,
                        url=item.url,
                        initial_saved=item.initial_saved,
                        current_saved=False,
                        status=ItemStatus.UNSAVED_VERIFIED,
                        error_reason=None,
                    ),
                )

        for item in existing_remaining:
            if item.media_pk in still_saved_by_pk:
                self._store.upsert_saved_item(
                    run_id,
                    SavedItemRecord(
                        media_pk=item.media_pk,
                        code=item.code,
                        kind=item.kind,
                        url=item.url,
                        initial_saved=item.initial_saved,
                        current_saved=True,
                        status=ItemStatus.STILL_SAVED,
                        error_reason=item.error_reason
                        or "Element nadal jest zapisany po weryfikacji read-only.",
                    ),
                )
            else:
                state.failed_pks.discard(item.media_pk)
                state.unsaved_pks.add(item.media_pk)
                self._store.upsert_saved_item(
                    run_id,
                    SavedItemRecord(
                        media_pk=item.media_pk,
                        code=item.code,
                        kind=item.kind,
                        url=item.url,
                        initial_saved=item.initial_saved,
                        current_saved=False,
                        status=ItemStatus.UNSAVED_VERIFIED,
                        error_reason=None,
                    ),
                )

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
            verified_at=_utc_now_iso(),
        )
        self._store.update_verification(run_id, verification)
        return verification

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
        self._cancel_events.pop(run_id, None)

    async def _execute_scan_and_unsave(
        self, run_id: str, session: SessionCookies
    ) -> None:
        checkpoint = self._store.get_checkpoint(run_id)
        client = self._client_factory(session)
        governor = self._governor_factory(checkpoint.safety_preset)
        cancel_event = self._cancel_events[run_id]
        state = self._init_state_from_report(run_id, RunPhase.INITIALIZING)

        try:
            self._emit(
                run_id,
                event_type="progress",
                message=f"Inicjalizacja skanowania profilu @{checkpoint.target_username}...",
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
                for pending_item in retry_candidates:
                    if cancel_event.is_set():
                        raise _UserCancelledError()
                    await self._unsave_item(
                        run_id,
                        pending_item.media_pk,
                        pending_item.code,
                        pending_item.kind,
                        pending_item.url,
                        client,
                        governor,
                        cancel_event,
                        state,
                    )

            if not checkpoint.posts_done:
                await self._scan_feed_pass(
                    run_id,
                    is_reels=False,
                    target_user_id=target_user_id,
                    initial_cursor=checkpoint.posts_cursor,
                    client=client,
                    governor=governor,
                    cancel_event=cancel_event,
                    state=state,
                )

            if not checkpoint.reels_done:
                await self._scan_feed_pass(
                    run_id,
                    is_reels=True,
                    target_user_id=target_user_id,
                    initial_cursor=checkpoint.reels_cursor,
                    client=client,
                    governor=governor,
                    cancel_event=cancel_event,
                    state=state,
                )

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
                except _UserCancelledError:
                    reason = "Weryfikacja read-only została zatrzymana przez użytkownika."
                    self._store.update_verification(
                        run_id,
                        VerificationReport(
                            status=VerificationStatus.SKIPPED_ABORT, error=reason
                        ),
                    )
                    final_status = self._derive_final_status(
                        run_id,
                        aborted=True,
                        verify_after=True,
                        verification_status=VerificationStatus.SKIPPED_ABORT,
                    )
                    self._store.finalize_run(
                        run_id,
                        final_status,
                        RunPhase.ABORTED,
                        AbortCode.USER_CANCELLED,
                        reason,
                        resumable=False,
                    )
                    return
                except InstagramSafetyAbort as exc:
                    self._store.update_verification(
                        run_id,
                        VerificationReport(
                            status=VerificationStatus.FAILED, error=exc.reason
                        ),
                    )
                    abort_code = (
                        AbortCode.VERIFICATION_FAILED
                        if exc.code == AbortCode.NETWORK_ERROR
                        else exc.code
                    )
                    final_status = self._derive_final_status(
                        run_id,
                        aborted=True,
                        verify_after=True,
                        verification_status=VerificationStatus.FAILED,
                    )
                    self._store.finalize_run(
                        run_id,
                        final_status,
                        RunPhase.ABORTED,
                        abort_code,
                        exc.reason,
                        resumable=False,
                    )
                    return
                except Exception as exc:
                    reason = f"Błąd podczas weryfikacji read-only: {exc}"
                    self._store.update_verification(
                        run_id,
                        VerificationReport(
                            status=VerificationStatus.FAILED, error=reason
                        ),
                    )
                    final_status = self._derive_final_status(
                        run_id,
                        aborted=True,
                        verify_after=True,
                        verification_status=VerificationStatus.FAILED,
                    )
                    self._store.finalize_run(
                        run_id,
                        final_status,
                        RunPhase.ABORTED,
                        AbortCode.VERIFICATION_FAILED,
                        reason,
                        resumable=False,
                    )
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
            reason = "Operacja została bezpiecznie zatrzymana przez użytkownika."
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
                AbortCode.USER_CANCELLED,
                reason,
                resumable=True,
            )
        except InstagramSafetyAbort as exc:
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
                exc.code,
                exc.reason,
                resumable=exc.code in _RESUMABLE_ABORT_CODES,
            )
        except Exception as exc:
            reason = f"Nieoczekiwany błąd podczas skanowania: {exc}"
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
                AbortCode.NETWORK_ERROR,
                reason,
                resumable=True,
            )
        finally:
            try:
                await client.aclose()
            finally:
                self._finish_and_notify(run_id, state)

    async def _execute_verify_only(
        self, run_id: str, session: SessionCookies
    ) -> None:
        checkpoint = self._store.get_checkpoint(run_id)
        client = self._client_factory(session)
        governor = self._governor_factory(checkpoint.safety_preset)
        cancel_event = self._cancel_events[run_id]
        state = self._init_state_from_report(run_id, RunPhase.VERIFYING)
        still_resumable = not (checkpoint.posts_done and checkpoint.reels_done)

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
                resumable=still_resumable and final_status != RunStatus.SUCCESS,
            )
        except _UserCancelledError:
            reason = "Weryfikacja read-only została zatrzymana przez użytkownika."
            self._store.update_verification(
                run_id,
                VerificationReport(status=VerificationStatus.SKIPPED_ABORT, error=reason),
            )
            final_status = self._derive_final_status(
                run_id,
                aborted=True,
                verify_after=True,
                verification_status=VerificationStatus.SKIPPED_ABORT,
            )
            self._store.finalize_run(
                run_id,
                final_status,
                RunPhase.ABORTED,
                AbortCode.USER_CANCELLED,
                reason,
                resumable=still_resumable,
            )
        except InstagramSafetyAbort as exc:
            self._store.update_verification(
                run_id,
                VerificationReport(status=VerificationStatus.FAILED, error=exc.reason),
            )
            abort_code = (
                AbortCode.VERIFICATION_FAILED
                if exc.code == AbortCode.NETWORK_ERROR
                else exc.code
            )
            final_status = self._derive_final_status(
                run_id,
                aborted=True,
                verify_after=True,
                verification_status=VerificationStatus.FAILED,
            )
            self._store.finalize_run(
                run_id,
                final_status,
                RunPhase.ABORTED,
                abort_code,
                exc.reason,
                resumable=still_resumable,
            )
        except Exception as exc:
            reason = f"Błąd podczas weryfikacji read-only: {exc}"
            self._store.update_verification(
                run_id,
                VerificationReport(status=VerificationStatus.FAILED, error=reason),
            )
            final_status = self._derive_final_status(
                run_id,
                aborted=True,
                verify_after=True,
                verification_status=VerificationStatus.FAILED,
            )
            self._store.finalize_run(
                run_id,
                final_status,
                RunPhase.ABORTED,
                AbortCode.VERIFICATION_FAILED,
                reason,
                resumable=still_resumable,
            )
        finally:
            try:
                await client.aclose()
            finally:
                self._finish_and_notify(run_id, state)
