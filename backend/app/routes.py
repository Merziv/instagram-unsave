from __future__ import annotations

import asyncio
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, BackgroundTasks, Body, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from backend.app.firefox_cookies import CookieExtractionError, open_in_firefox
from backend.app.instagram_client import _SECURITY_ABORT_CODES
from backend.app.media_download import (
    DownloadError,
    LinkExpiredError,
    download_post,
    find_download,
)
from backend.app.models import (
    AbortCode,
    AppInfo,
    FirefoxProfileInfo,
    OpenPostRequest,
    PostDownload,
    RunCreateRequest,
    RunEstimate,
    RunReport,
    SavedIndexSettingsRequest,
    SavedIndexSummary,
    SavedIndexTickRequest,
    SavedIndexTickResponse,
    SavedItemRecord,
    SessionCookies,
    SessionSummary,
    SessionVerifyRequest,
    ShutdownRequest,
    UnsaveSelectedRequest,
    UpdateApplyResult,
    UpdateCheckResult,
    UpdateStatus,
)
from backend.app.rate_limiter import InstagramSafetyAbort
from backend.app.run_store import RunStore
from backend.app.runtime_paths import (
    get_current_executable_path,
    get_downloads_dir,
    get_github_repo,
    get_updates_dir,
    is_frozen,
)
from backend.app.saved_index_service import SavedIndexService
from backend.app.self_update import stage_windows_self_update
from backend.app.unsave_service import (
    ActiveRunConflictError,
    HourlyLimitError,
    RunAccountMismatchError,
    RunNotResumableError,
    ScanPausedError,
    UnsaveService,
)
from backend.app.updater import UpdateError
from backend.app.version import APP_VERSION

_USERNAME_RE = re.compile(r"^[a-z0-9._]{1,30}$")
_RESERVED_PATHS = frozenset(
    {"p", "reel", "reels", "stories", "explore", "accounts", "direct", "tv"}
)
_ALLOWED_PROFILE_TABS = frozenset({"reels", "tagged", "channel", "feed"})
_INSTAGRAM_HOSTS = frozenset({"instagram.com", "www.instagram.com", "m.instagram.com"})

router = APIRouter(prefix="/api")


def normalize_instagram_username(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        raise ValueError("Podaj nazwę użytkownika lub link do profilu Instagrama.")

    lowered = text.lower()
    is_url = lowered.startswith(("http://", "https://")) or lowered.startswith(
        ("instagram.com/", "www.instagram.com/", "m.instagram.com/")
    )

    if is_url:
        url_str = text if "://" in text else f"https://{text}"
        parsed = urlsplit(url_str)
        host = (parsed.hostname or "").lower()
        if host not in _INSTAGRAM_HOSTS:
            raise ValueError("Podany link musi prowadzić do serwisu instagram.com.")

        segments = [seg for seg in parsed.path.split("/") if seg]
        if not segments:
            raise ValueError("Link Instagrama nie zawiera nazwy profilu.")

        candidate = segments[0].lower()
        if candidate in _RESERVED_PATHS:
            raise ValueError(
                "Podaj link do profilu użytkownika, a nie do posta, rolki lub sekcji serwisu."
            )

        if len(segments) >= 2:
            if len(segments) > 2 or segments[1].lower() not in _ALLOWED_PROFILE_TABS:
                raise ValueError(
                    "Podaj link do profilu użytkownika, a nie do pojedynczego posta lub rolki."
                )
    else:
        if text.startswith("@"):
            text = text[1:]
        candidate = text.lower()
        if candidate in _RESERVED_PATHS:
            raise ValueError(f"Nieprawidłowa nazwa użytkownika Instagrama: '{candidate}'.")

    if not _USERNAME_RE.match(candidate):
        raise ValueError(
            "Nieprawidłowa nazwa użytkownika Instagrama (dozwolone: litery, cyfry, kropki i podkreślenia, 1–30 znaków)."
        )

    return candidate


_HARD_SESSION_ABORT_CODES = frozenset(
    {
        AbortCode.CHECKPOINT_REQUIRED,
        AbortCode.CHALLENGE_REQUIRED,
        AbortCode.SENTRY_BLOCK,
        AbortCode.SESSION_EXPIRED,
        AbortCode.LOGIN_REDIRECT,
    }
)


async def _pause_saved_index(request: Request) -> None:
    saved_index_service: SavedIndexService | None = getattr(
        request.app.state, "saved_index_service", None
    )
    if saved_index_service is None:
        return
    await saved_index_service.pause_and_wait()


def _ensure_no_active_update(request: Request) -> None:
    update_lock: asyncio.Lock | None = getattr(
        request.app.state, "update_apply_lock", None
    )
    if getattr(request.app.state, "update_staged", False) or (
        update_lock is not None and update_lock.locked()
    ):
        raise HTTPException(
            status_code=409,
            detail="Trwa instalacja aktualizacji aplikacji. Poczekaj na jej zakończenie.",
        )


@router.get("/app/info", response_model=AppInfo)
async def get_app_info() -> AppInfo:
    frozen = is_frozen()
    return AppInfo(
        version=APP_VERSION,
        github_repo=get_github_repo(),
        is_frozen=frozen,
        can_self_update=frozen and sys.platform == "win32",
    )


@router.post("/app/heartbeat")
async def app_heartbeat(request: Request) -> dict[str, bool]:
    on_heartbeat = getattr(request.app.state, "on_heartbeat", None)
    if callable(on_heartbeat):
        on_heartbeat()
    return {"ok": True}


@router.post("/app/shutdown")
async def shutdown_app(
    request: Request,
    req: ShutdownRequest | None = Body(default=None),
) -> dict[str, bool]:
    payload = req or ShutdownRequest()
    service: UnsaveService = request.app.state.service

    if service.has_active_run() and not payload.force:
        raise HTTPException(
            status_code=409,
            detail="Operacja skanowania jest w toku. Zatrzymaj ją lub użyj force=true, aby zamknąć aplikację.",
        )

    shutdown_callback = getattr(request.app.state, "shutdown_callback", None)
    if not callable(shutdown_callback):
        return {"shutting_down": False}

    if payload.force and service.has_active_run():
        service.request_stop_active()
    shutdown_callback()
    return {"shutting_down": True}


@router.get("/update/check", response_model=UpdateCheckResult)
async def check_for_update(request: Request) -> UpdateCheckResult:
    updater = request.app.state.updater_service
    return await updater.check_for_update()


@router.post("/update/apply", response_model=UpdateApplyResult)
async def apply_update(
    request: Request,
    background_tasks: BackgroundTasks,
) -> UpdateApplyResult:
    service: UnsaveService = request.app.state.service
    if service.has_active_run():
        raise HTTPException(
            status_code=409,
            detail="Zatrzymaj aktywne skanowanie przed instalacją aktualizacji.",
        )

    if getattr(request.app.state, "update_staged", False):
        raise HTTPException(
            status_code=409,
            detail="Aktualizacja została już przygotowana i aplikacja uruchamia się ponownie.",
        )

    update_lock: asyncio.Lock | None = getattr(request.app.state, "update_apply_lock", None)
    if update_lock is not None and update_lock.locked():
        raise HTTPException(
            status_code=409,
            detail="Aktualizacja jest już w toku.",
        )

    async with (update_lock if update_lock is not None else nullcontext()):
        if getattr(request.app.state, "update_staged", False):
            raise HTTPException(
                status_code=409,
                detail="Aktualizacja została już przygotowana i aplikacja uruchamia się ponownie.",
            )

        if service.has_active_run():
            raise HTTPException(
                status_code=409,
                detail="Zatrzymaj aktywne skanowanie przed instalacją aktualizacji.",
            )

        updater = request.app.state.updater_service
        check: UpdateCheckResult = await updater.check_for_update()

        if check.status == UpdateStatus.ERROR:
            raise HTTPException(
                status_code=502,
                detail=check.error or "Nie udało się sprawdzić aktualizacji.",
            )

        if check.status != UpdateStatus.UPDATE_AVAILABLE or not check.latest_version:
            raise HTTPException(
                status_code=400,
                detail="Aplikacja jest już aktualna.",
            )

        current_exe_provider = getattr(
            request.app.state,
            "current_exe_provider",
            get_current_executable_path,
        )
        current_exe = current_exe_provider() if callable(current_exe_provider) else None
        if (
            not check.can_self_update
            or current_exe is None
            or Path(current_exe).name.lower() in {"python.exe", "pythonw.exe"}
        ):
            return UpdateApplyResult(
                status="manual_required",
                target_version=check.latest_version,
                message=(
                    "Automatyczna aktualizacja działa tylko w wersji przenośnej (.exe). "
                    "Pobierz nowe wydanie ręcznie z GitHuba."
                ),
                release_url=check.release_url,
            )

        version_dir_name = check.latest_version.strip()
        if (
            not version_dir_name
            or version_dir_name in {".", ".."}
            or "/" in version_dir_name
            or "\\" in version_dir_name
            or Path(version_dir_name).name != version_dir_name
        ):
            raise HTTPException(
                status_code=502,
                detail="Nieprawidłowy numer wersji aktualizacji.",
            )

        configured_updates_dir = getattr(request.app.state, "updates_dir", None)
        updates_dir = (
            Path(configured_updates_dir)
            if configured_updates_dir is not None
            else get_updates_dir()
        )

        try:
            staged = await updater.download_and_verify_update(
                check,
                updates_dir / version_dir_name,
            )
        except UpdateError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        await _pause_saved_index(request)

        if service.has_active_run():
            raise HTTPException(
                status_code=409,
                detail="Zatrzymaj aktywne skanowanie przed instalacją aktualizacji.",
            )

        update_stager = getattr(
            request.app.state,
            "update_stager",
            stage_windows_self_update,
        )
        try:
            update_stager(Path(current_exe), Path(staged), updates_dir)
        except (OSError, ValueError) as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Nie udało się uruchomić instalatora aktualizacji: {exc}",
            ) from exc

        request.app.state.update_staged = True

        shutdown_callback = getattr(request.app.state, "shutdown_callback", None)
        if callable(shutdown_callback):
            async def _trigger_shutdown() -> None:
                shutdown_callback()

            background_tasks.add_task(_trigger_shutdown)

        return UpdateApplyResult(
            status="updating",
            target_version=check.latest_version,
            message=(
                f"Pobrano i zweryfikowano wersję v{check.latest_version}. "
                "Aplikacja uruchomi się ponownie..."
            ),
            release_url=check.release_url,
        )


@router.get("/session/profiles", response_model=list[FirefoxProfileInfo])
async def get_session_profiles(request: Request) -> list[FirefoxProfileInfo]:
    profile_lister = request.app.state.profile_lister
    return profile_lister()


@router.post("/session/verify", response_model=SessionSummary)
async def verify_session(
    request: Request,
    req: SessionVerifyRequest | None = Body(default=None),
) -> SessionSummary:
    payload = req or SessionVerifyRequest()
    cookie_extractor = request.app.state.cookie_extractor
    client_factory = request.app.state.client_factory

    await _pause_saved_index(request)

    try:
        session = cookie_extractor(payload.profile, payload.container)
    except CookieExtractionError as exc:
        return SessionSummary(
            valid=False,
            profile_name=payload.profile,
            container=payload.container,
            error=str(exc),
        )

    store: RunStore = request.app.state.store
    viewer_id = str(session.cookies.get("ds_user_id") or "").strip()

    def last_known_summary() -> SessionSummary:
        known = store.get_or_create_saved_index_state(viewer_id)
        return SessionSummary(
            valid=True,
            user_id=viewer_id,
            username=known.viewer_username,
            profile_name=session.profile_name,
            container=session.container,
            saved_total_count=known.total_saved_count,
        )

    active_run_id = request.app.state.service.active_run_id
    if active_run_id is not None:
        # No request here: it would run next to the scan and outside its hourly limits.
        owner = store.get_checkpoint(active_run_id).viewer_user_id
        if not viewer_id or (owner and viewer_id != owner):
            return SessionSummary(
                valid=False,
                profile_name=session.profile_name,
                container=session.container,
                error="Trwa skanowanie z innego konta. Sprawdź tę sesję po jego zakończeniu.",
            )
        return last_known_summary()
    if store.get_scan_pause(viewer_id, datetime.now(timezone.utc)) is not None:
        return last_known_summary()

    client = client_factory(session)
    saved_total_count: int | None = None
    count_security_abort: InstagramSafetyAbort | None = None
    try:
        user_id, username = await client.verify_session()
        fetch_count = getattr(client, "fetch_saved_total_count", None)
        if callable(fetch_count):
            try:
                saved_total_count = await fetch_count()
            except InstagramSafetyAbort as exc:
                if exc.code in _SECURITY_ABORT_CODES:
                    count_security_abort = exc
                saved_total_count = None
            except Exception:
                saved_total_count = None
    except InstagramSafetyAbort as exc:
        # An expired sign-in is no alarm: after signing in again the index may go on.
        if exc.code in _SECURITY_ABORT_CODES - {
            AbortCode.SESSION_EXPIRED,
            AbortCode.LOGIN_REDIRECT,
        }:
            request.app.state.saved_index_service.record_account_alarm(viewer_id, exc)
        if exc.code == AbortCode.RATE_LIMITED:
            return last_known_summary()
        return SessionSummary(
            valid=False,
            profile_name=session.profile_name,
            container=session.container,
            error=exc.reason,
        )
    except Exception as exc:
        return SessionSummary(
            valid=False,
            profile_name=session.profile_name,
            container=session.container,
            error=f"Nie udało się zweryfikować sesji Instagrama: {exc}",
        )
    finally:
        await client.aclose()

    saved_index_service: SavedIndexService | None = getattr(
        request.app.state, "saved_index_service", None
    )
    if user_id:
        store.get_or_create_saved_index_state(user_id, username)
        if saved_total_count is not None:
            store.update_saved_index_state(
                user_id,
                viewer_username=username,
                total_saved_count=saved_total_count,
            )
        if count_security_abort is not None and saved_index_service is not None:
            record_alarm = getattr(saved_index_service, "record_account_alarm", None)
            if callable(record_alarm):
                record_alarm(user_id, count_security_abort)

    if count_security_abort is not None and count_security_abort.code in _HARD_SESSION_ABORT_CODES:
        return SessionSummary(
            valid=False,
            profile_name=session.profile_name,
            container=session.container,
            error=count_security_abort.reason,
        )

    return SessionSummary(
        valid=True,
        user_id=user_id,
        username=username,
        profile_name=session.profile_name,
        container=session.container,
        saved_total_count=saved_total_count,
        error=None,
    )


@router.post("/open-post")
def open_post(req: OpenPostRequest) -> dict[str, bool]:
    try:
        open_in_firefox(req.url, req.profile)
    except CookieExtractionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=503, detail=f"Nie udało się otworzyć posta w Firefoksie: {exc}."
        ) from exc
    return {"ok": True}


@router.get("/saved-index", response_model=SavedIndexSummary)
async def get_saved_index(
    request: Request,
    viewer_user_id: str | None = Query(default=None),
    limit: int = Query(default=15, ge=1, le=10_000),
) -> SavedIndexSummary:
    saved_index_service: SavedIndexService = request.app.state.saved_index_service
    return saved_index_service.get_summary(viewer_user_id=viewer_user_id, top_limit=limit)


@router.post("/saved-index/settings", response_model=SavedIndexSummary)
async def update_saved_index_settings(
    request: Request,
    req: SavedIndexSettingsRequest,
) -> SavedIndexSummary:
    store: RunStore = request.app.state.store
    saved_index_service: SavedIndexService = request.app.state.saved_index_service
    viewer_id = req.viewer_user_id or store.get_latest_saved_index_viewer_id()
    if not viewer_id:
        raise HTTPException(
            status_code=400,
            detail="Najpierw zweryfikuj aktywną sesję Firefox, aby zmienić ustawienia indeksu.",
        )
    return await saved_index_service.set_auto_enabled(viewer_id, req.auto_enabled)


@router.post("/saved-index/tick", response_model=SavedIndexTickResponse)
async def trigger_saved_index_tick(
    request: Request,
    req: SavedIndexTickRequest | None = Body(default=None),
) -> SavedIndexTickResponse:
    payload = req or SavedIndexTickRequest()
    cookie_extractor = request.app.state.cookie_extractor
    saved_index_service: SavedIndexService = request.app.state.saved_index_service

    try:
        session = cookie_extractor(payload.profile, payload.container)
    except CookieExtractionError:
        return SavedIndexTickResponse(
            started=False,
            reason="cookie_error",
            summary=None,
        )

    return await saved_index_service.trigger_tick(session)


@router.post("/saved-index/cancel")
async def cancel_saved_index(request: Request) -> dict[str, bool]:
    await _pause_saved_index(request)
    return {"cancelled": True}


@router.post("/runs", response_model=RunReport, status_code=201)
async def create_run(request: Request, req: RunCreateRequest) -> RunReport:
    try:
        normalized_username = normalize_instagram_username(req.target_username)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    service: UnsaveService = request.app.state.service
    store: RunStore = request.app.state.store
    cookie_extractor = request.app.state.cookie_extractor

    _ensure_no_active_update(request)
    if service.has_active_run():
        raise HTTPException(
            status_code=409,
            detail="Inna operacja jest już w toku. Zatrzymaj ją lub poczekaj na zakończenie.",
        )

    try:
        session = cookie_extractor(req.profile, req.container)
    except CookieExtractionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await _pause_saved_index(request)
    _ensure_no_active_update(request)

    try:
        run_id = service.start_run(
            normalized_username,
            session,
            req.safety_preset,
            verify_after=req.verify_after,
            review=req.review,
        )
    except ActiveRunConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ScanPausedError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc

    report = store.get_report(run_id)
    if report is None:
        raise HTTPException(status_code=500, detail="Nie udało się utworzyć raportu operacji.")
    return report


@router.get("/runs", response_model=list[RunReport])
async def list_runs(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
) -> list[RunReport]:
    store: RunStore = request.app.state.store
    return store.list_reports(limit=limit)


@router.get("/runs/{run_id}", response_model=RunReport)
async def get_run(request: Request, run_id: str) -> RunReport:
    store: RunStore = request.app.state.store
    report = store.get_report(run_id)
    if report is None:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.")
    return report


@router.get("/runs/{run_id}/events")
async def stream_run_events(request: Request, run_id: str) -> StreamingResponse:
    service: UnsaveService = request.app.state.service
    try:
        event_iter = service.subscribe(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.") from exc

    async def _sse_generator() -> AsyncIterator[str]:
        try:
            async for event in event_iter:
                yield f"event: {event.event_type}\ndata: {event.model_dump_json()}\n\n"
        finally:
            aclose_fn = getattr(event_iter, "aclose", None)
            if callable(aclose_fn):
                await aclose_fn()

    return StreamingResponse(
        _sse_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/runs/{run_id}/stop")
async def stop_run(request: Request, run_id: str) -> dict[str, bool]:
    store: RunStore = request.app.state.store
    service: UnsaveService = request.app.state.service
    if store.get_report(run_id) is None:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.")
    return {"stopped": service.request_stop(run_id)}


@router.post("/runs/{run_id}/delete")
async def delete_run(request: Request, run_id: str) -> dict[str, bool]:
    if request.app.state.service.active_run_id == run_id:
        raise HTTPException(
            status_code=409, detail="Ta operacja jest w toku. Zatrzymaj ją przed usunięciem."
        )
    if not request.app.state.store.delete_run(run_id):
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.")
    return {"deleted": True}


def _download_folder(request: Request) -> Path:
    chosen = request.app.state.store.get_download_folder()
    return Path(chosen) if chosen else get_downloads_dir()


def _account_folder(request: Request, report: RunReport) -> Path:
    # The "@" also keeps names like "con", which Windows reserves, usable as a folder.
    return _download_folder(request) / f"@{report.target_username}"


def _find_item(report: RunReport | None, media_pk: str) -> SavedItemRecord:
    items = [*report.unsaved_items, *report.remaining_items, *report.kept_items] if report else []
    item = next((i for i in items if i.media_pk == media_pk), None)
    if item is None:
        raise HTTPException(status_code=404, detail="Nie znaleziono tego posta w historii.")
    return item


@router.get("/download-folder")
async def get_download_folder(request: Request) -> dict[str, str]:
    return {"folder": str(_download_folder(request))}


# Not async: the picker waits for the user in a worker thread.
@router.post("/download-folder/choose")
def choose_download_folder(request: Request) -> dict[str, str]:
    try:
        chosen = request.app.state.folder_chooser(_download_folder(request))
    except OSError as exc:
        raise HTTPException(
            status_code=503, detail=f"Nie udało się otworzyć okna wyboru folderu: {exc}"
        ) from exc
    if chosen is not None:
        request.app.state.store.set_download_folder(str(chosen))
    return {"folder": str(_download_folder(request))}


@router.post("/runs/{run_id}/download/{media_pk}", response_model=PostDownload)
async def download_run_post(
    request: Request,
    run_id: str,
    media_pk: str,
    file: int | None = Query(default=None, ge=1),
) -> PostDownload:
    report = request.app.state.store.get_report(run_id)
    item = _find_item(report, media_pk)
    try:
        # The large view can ask for a file that the running download of its post is writing.
        async with request.app.state.download_lock:
            return await download_post(item, _account_folder(request, report), file)
    except LinkExpiredError as exc:
        raise HTTPException(status_code=410, detail=str(exc)) from exc
    except DownloadError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(
            status_code=507, detail=f"Nie udało się zapisać pliku: {exc}"
        ) from exc


# Not async: starting the other program can take a moment.
@router.post("/runs/{run_id}/open-download")
def open_download(
    request: Request,
    run_id: str,
    media_pk: str | None = None,
    file: int = Query(default=1, ge=1),
) -> dict[str, bool]:
    """Open one downloaded file, or the folder of the account when no post is given."""
    report = request.app.state.store.get_report(run_id)
    if report is None:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.")
    folder = _account_folder(request, report)
    try:
        if media_pk is not None:
            target = find_download(_find_item(report, media_pk), folder, file)
        else:
            target = folder if folder.is_dir() else None
    except DownloadError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if target is None:
        raise HTTPException(
            status_code=404, detail="Nie ma tego już na dysku. Pobierz jeszcze raz."
        )
    try:
        request.app.state.path_opener(target)
    except OSError as exc:
        raise HTTPException(
            status_code=503, detail=f"Windows nie otworzył „{target.name}”: {exc}"
        ) from exc
    return {"ok": True}


async def _start_existing_run_action(
    request: Request,
    run_id: str,
    req: SessionVerifyRequest | None,
    action: Callable[[UnsaveService, str, SessionCookies], str | Awaitable[None]],
) -> RunReport:
    payload = req or SessionVerifyRequest()
    store: RunStore = request.app.state.store
    service: UnsaveService = request.app.state.service
    cookie_extractor = request.app.state.cookie_extractor

    if store.get_report(run_id) is None:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.")

    _ensure_no_active_update(request)
    if service.has_active_run():
        raise HTTPException(
            status_code=409,
            detail="Inna operacja jest już w toku. Zatrzymaj ją lub poczekaj na zakończenie.",
        )

    try:
        session = cookie_extractor(payload.profile, payload.container)
    except CookieExtractionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await _pause_saved_index(request)
    _ensure_no_active_update(request)

    try:
        started = action(service, run_id, session)
        if not isinstance(started, str):
            await started
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.") from exc
    except (ActiveRunConflictError, RunAccountMismatchError, RunNotResumableError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (HourlyLimitError, ScanPausedError) as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except InstagramSafetyAbort as exc:
        raise HTTPException(status_code=502, detail=exc.reason) from exc

    report = store.get_report(run_id)
    if report is None:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.")
    return report


@router.post("/runs/{run_id}/resume", response_model=RunReport)
async def resume_run(
    request: Request,
    run_id: str,
    req: SessionVerifyRequest | None = Body(default=None),
) -> RunReport:
    return await _start_existing_run_action(
        request,
        run_id,
        req,
        lambda svc, rid, sess: svc.resume_run(rid, sess),
    )


@router.post("/runs/{run_id}/unsave", response_model=RunReport)
async def unsave_selected(request: Request, run_id: str, req: UnsaveSelectedRequest) -> RunReport:
    return await _start_existing_run_action(
        request,
        run_id,
        SessionVerifyRequest(profile=req.profile, container=req.container),
        lambda svc, rid, sess: svc.start_unsave_selected(rid, req.media_pks, sess),
    )


@router.post("/runs/{run_id}/refresh-links/{media_pk}", response_model=RunReport)
async def refresh_links(
    request: Request,
    run_id: str,
    media_pk: str,
    req: SessionVerifyRequest | None = Body(default=None),
) -> RunReport:
    return await _start_existing_run_action(
        request,
        run_id,
        req,
        lambda svc, rid, sess: svc.refresh_links(rid, media_pk, sess),
    )


@router.get("/runs/{run_id}/estimate", response_model=RunEstimate)
async def estimate_unsave(
    request: Request,
    run_id: str,
    count: int = Query(ge=1, le=10_000),
) -> RunEstimate:
    service: UnsaveService = request.app.state.service
    try:
        seconds = await service.estimate_unsave_seconds(run_id, count)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.") from exc
    return RunEstimate(seconds=round(seconds))


@router.post("/runs/{run_id}/verify", response_model=RunReport)
async def verify_run(
    request: Request,
    run_id: str,
    req: SessionVerifyRequest | None = Body(default=None),
) -> RunReport:
    return await _start_existing_run_action(
        request,
        run_id,
        req,
        lambda svc, rid, sess: svc.start_verify_only(rid, sess),
    )
