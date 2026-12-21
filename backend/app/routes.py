"""FastAPI REST and SSE API routes for the Instagram Unsave backend."""

from __future__ import annotations

import re
import sys
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from backend.app.firefox_cookies import CookieExtractionError
from backend.app.models import (
    AppInfo,
    FirefoxProfileInfo,
    RunCreateRequest,
    RunReport,
    SessionSummary,
    SessionVerifyRequest,
    ShutdownRequest,
)
from backend.app.rate_limiter import InstagramSafetyAbort
from backend.app.run_store import RunStore
from backend.app.runtime_paths import get_github_repo, is_frozen
from backend.app.unsave_service import ActiveRunConflictError, UnsaveService
from backend.app.version import APP_VERSION

_USERNAME_RE = re.compile(r"^[a-z0-9._]{1,30}$")
_RESERVED_PATHS = frozenset(
    {"p", "reel", "reels", "stories", "explore", "accounts", "direct", "tv"}
)
_ALLOWED_PROFILE_TABS = frozenset({"reels", "tagged", "channel", "feed"})
_INSTAGRAM_HOSTS = frozenset({"instagram.com", "www.instagram.com", "m.instagram.com"})

router = APIRouter(prefix="/api")


def normalize_instagram_username(raw: str) -> str:
    """Normalize a raw handle, @handle, or Instagram profile URL into a lowercase username."""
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

    try:
        session = cookie_extractor(payload.profile, payload.container)
    except CookieExtractionError as exc:
        return SessionSummary(
            valid=False,
            profile_name=payload.profile,
            container=payload.container,
            error=str(exc),
        )

    client = client_factory(session)
    try:
        user_id, username = await client.verify_session()
    except InstagramSafetyAbort as exc:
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

    return SessionSummary(
        valid=True,
        user_id=user_id,
        username=username,
        profile_name=session.profile_name,
        container=session.container,
        error=None,
    )


@router.post("/runs", response_model=RunReport, status_code=201)
async def create_run(request: Request, req: RunCreateRequest) -> RunReport:
    try:
        normalized_username = normalize_instagram_username(req.target_username)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    service: UnsaveService = request.app.state.service
    store: RunStore = request.app.state.store
    cookie_extractor = request.app.state.cookie_extractor

    if service.has_active_run():
        raise HTTPException(
            status_code=409,
            detail="Inna operacja jest już w toku. Zatrzymaj ją lub poczekaj na zakończenie.",
        )

    try:
        session = cookie_extractor(req.profile, req.container)
    except CookieExtractionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        run_id = service.start_run(
            normalized_username,
            session,
            req.safety_preset,
            verify_after=req.verify_after,
        )
    except ActiveRunConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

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


@router.post("/runs/{run_id}/resume", response_model=RunReport)
async def resume_run(
    request: Request,
    run_id: str,
    req: SessionVerifyRequest | None = Body(default=None),
) -> RunReport:
    payload = req or SessionVerifyRequest()
    store: RunStore = request.app.state.store
    service: UnsaveService = request.app.state.service
    cookie_extractor = request.app.state.cookie_extractor

    if store.get_report(run_id) is None:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.")

    if service.has_active_run():
        raise HTTPException(
            status_code=409,
            detail="Inna operacja jest już w toku. Zatrzymaj ją lub poczekaj na zakończenie.",
        )

    try:
        session = cookie_extractor(payload.profile, payload.container)
    except CookieExtractionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        service.resume_run(run_id, session)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.") from exc
    except ActiveRunConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    report = store.get_report(run_id)
    if report is None:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.")
    return report


@router.post("/runs/{run_id}/verify", response_model=RunReport)
async def verify_run(
    request: Request,
    run_id: str,
    req: SessionVerifyRequest | None = Body(default=None),
) -> RunReport:
    payload = req or SessionVerifyRequest()
    store: RunStore = request.app.state.store
    service: UnsaveService = request.app.state.service
    cookie_extractor = request.app.state.cookie_extractor

    if store.get_report(run_id) is None:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.")

    if service.has_active_run():
        raise HTTPException(
            status_code=409,
            detail="Inna operacja jest już w toku. Zatrzymaj ją lub poczekaj na zakończenie.",
        )

    try:
        session = cookie_extractor(payload.profile, payload.container)
    except CookieExtractionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        service.start_verify_only(run_id, session)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.") from exc
    except ActiveRunConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    report = store.get_report(run_id)
    if report is None:
        raise HTTPException(status_code=404, detail=f"Nie znaleziono operacji '{run_id}'.")
    return report
