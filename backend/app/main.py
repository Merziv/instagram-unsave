from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.app.firefox_cookies import extract_instagram_cookies, list_firefox_profiles
from backend.app.folder_dialog import choose_folder, open_path
from backend.app.instagram_client import InstagramClient
from backend.app.models import (
    FirefoxProfileInfo,
    SafetyPresetName,
    SavedIndexPage,
    SessionCookies,
)
from backend.app.rate_limiter import SAFETY_PRESETS, RateGovernor
from backend.app.routes import router
from backend.app.run_store import RunStore
from backend.app.runtime_paths import (
    get_current_executable_path,
    get_default_db_path,
    get_frontend_dist_dir,
)
from backend.app.saved_index_service import SavedIndexService
from backend.app.self_update import stage_windows_self_update
from backend.app.unsave_service import UnsaveService
from backend.app.updater import GitHubReleaseUpdater
from backend.app.version import APP_VERSION

_ALLOWED_ORIGINS = [
    "http://127.0.0.1:5173",
    "http://localhost:5173",
]
_ALLOWED_ORIGINS_SET = frozenset(_ALLOWED_ORIGINS)
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver"})


def _default_client_factory(session: SessionCookies) -> InstagramClient:
    return InstagramClient(session)


def _default_governor_factory(store: RunStore) -> Callable[[SafetyPresetName], RateGovernor]:
    """Hourly limits protect the account, so each run continues the count kept in SQLite."""

    def _factory(preset: SafetyPresetName) -> RateGovernor:
        return RateGovernor(
            SAFETY_PRESETS[preset],
            clock=time.time,  # the stored times must still mean something after a restart
            history=store.get_scan_request_times(time.time()),
            on_request=store.record_scan_request,
        )

    return _factory


def create_app(
    db_path: Path | None = None,
    cookie_extractor: Callable[[str | None, str | None], SessionCookies] | None = None,
    profile_lister: Callable[[], list[FirefoxProfileInfo]] | None = None,
    client_factory: Callable[[SessionCookies], Any] | None = None,
    governor_factory: Callable[[SafetyPresetName], RateGovernor] | None = None,
    frontend_dist_dir: Path | None = None,
    shutdown_callback: Callable[[], None] | None = None,
    on_heartbeat: Callable[[], None] | None = None,
    updater_service: Any = None,
    update_stager: Callable[[Path, Path, Path], Path] | None = None,
    current_exe_provider: Callable[[], Path | None] | None = None,
    updates_dir: Path | None = None,
    saved_index_service: SavedIndexService | None = None,
    folder_chooser: Callable[[Path], Path | None] | None = None,
    path_opener: Callable[[Path], None] | None = None,
) -> FastAPI:
    resolved_db = Path(db_path) if db_path is not None else get_default_db_path()
    resolved_cookie_extractor = cookie_extractor or extract_instagram_cookies
    resolved_profile_lister = profile_lister or list_firefox_profiles
    resolved_client_factory = client_factory or _default_client_factory
    resolved_dist = (
        Path(frontend_dist_dir) if frontend_dist_dir is not None else get_frontend_dist_dir()
    )

    store = RunStore(resolved_db)
    store.recover_interrupted_runs()
    resolved_governor_factory = governor_factory or _default_governor_factory(store)
    update_apply_lock = asyncio.Lock()
    saved_index_holder: list[SavedIndexService] = []

    def _on_item_unsaved(viewer_user_id: str, media_pk: str) -> None:
        if saved_index_holder:
            saved_index_holder[0].record_item_unsaved(viewer_user_id, media_pk)

    def _on_account_alarm(viewer_user_id: str, reason: str) -> None:
        if saved_index_holder:
            saved_index_holder[0].record_safety_cooldown(viewer_user_id, reason)

    async def _read_new_saved_posts(
        viewer_user_id: str, read_page: Callable[[str | None], Awaitable[SavedIndexPage]]
    ) -> bool:
        return await saved_index_holder[0].read_new_posts(viewer_user_id, read_page)

    service = UnsaveService(
        store=store,
        client_factory=resolved_client_factory,
        governor_factory=resolved_governor_factory,
        on_item_unsaved=_on_item_unsaved,
        on_account_alarm=_on_account_alarm,
        read_new_saved_posts=_read_new_saved_posts,
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        yield
        idx_svc: SavedIndexService | None = getattr(
            application.state, "saved_index_service", None
        )
        if idx_svc is not None:
            await idx_svc.shutdown()
        svc: UnsaveService = application.state.service
        active_run_id = svc.active_run_id
        if active_run_id is not None and svc.request_stop_active():
            try:
                await asyncio.wait_for(svc.wait_for_run(active_run_id), timeout=2.0)
            except (asyncio.TimeoutError, KeyError):
                pass

    application = FastAPI(
        title="Instagram Saved-Posts Unsave App",
        version=APP_VERSION,
        lifespan=lifespan,
    )
    application.state.store = store
    application.state.service = service
    application.state.cookie_extractor = resolved_cookie_extractor
    application.state.profile_lister = resolved_profile_lister
    application.state.client_factory = resolved_client_factory
    application.state.governor_factory = resolved_governor_factory
    application.state.shutdown_callback = shutdown_callback
    application.state.on_heartbeat = on_heartbeat
    application.state.updater_service = (
        updater_service if updater_service is not None else GitHubReleaseUpdater()
    )
    application.state.update_stager = (
        update_stager if update_stager is not None else stage_windows_self_update
    )
    application.state.current_exe_provider = (
        current_exe_provider if current_exe_provider is not None else get_current_executable_path
    )
    application.state.updates_dir = Path(updates_dir) if updates_dir is not None else None
    application.state.update_apply_lock = update_apply_lock
    application.state.update_staged = False
    application.state.folder_chooser = folder_chooser or choose_folder
    application.state.path_opener = path_opener or open_path
    application.state.download_lock = asyncio.Lock()

    resolved_saved_index = (
        saved_index_service
        if saved_index_service is not None
        else SavedIndexService(
            store=store,
            client_factory=resolved_client_factory,
            has_active_scan=service.has_active_run,
            is_update_active=lambda: bool(
                application.state.update_staged or update_apply_lock.locked()
            ),
        )
    )
    saved_index_holder.append(resolved_saved_index)
    application.state.saved_index_service = resolved_saved_index

    application.add_middleware(
        CORSMiddleware,
        allow_origins=_ALLOWED_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Accept"],
    )

    @application.middleware("http")
    async def guard_local_api_requests(request: Request, call_next: Callable[..., Any]) -> Any:
        if request.url.path.startswith("/api/"):
            host_header = (request.headers.get("host") or "").strip()
            if host_header:
                hostname = (urlsplit(f"//{host_header}").hostname or "").lower()
                if hostname not in _LOCAL_HOSTS:
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Niedozwolony nagłówek Host."},
                    )

            if request.method == "POST":
                sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
                if sec_fetch_site == "cross-site":
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Odrzucono żądanie POST cross-site."},
                    )

                origin = (request.headers.get("origin") or "").strip()
                if origin:
                    same_origin = f"{request.url.scheme}://{host_header}" if host_header else ""
                    if origin not in _ALLOWED_ORIGINS_SET and origin != same_origin:
                        return JSONResponse(
                            status_code=403,
                            content={"detail": "Odrzucono żądanie POST z niedozwolonego źródła Origin."},
                        )

        return await call_next(request)

    application.include_router(router)

    if resolved_dist.is_dir():
        application.mount(
            "/",
            StaticFiles(directory=str(resolved_dist), html=True),
            name="frontend",
        )

    return application


if __name__ == "__main__":
    uvicorn.run("backend.app.main:create_app", host="127.0.0.1", port=8000, factory=True)
