"""Localhost-only FastAPI application factory and static frontend host."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from backend.app.firefox_cookies import extract_instagram_cookies, list_firefox_profiles
from backend.app.instagram_client import InstagramClient
from backend.app.models import (
    FirefoxProfileInfo,
    RunStatus,
    SafetyPresetName,
    SessionCookies,
)
from backend.app.rate_limiter import SAFETY_PRESETS, RateGovernor
from backend.app.routes import router
from backend.app.run_store import RunStore
from backend.app.unsave_service import UnsaveService

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_ALLOWED_ORIGINS = [
    "http://127.0.0.1:5173",
    "http://localhost:5173",
]


def _default_client_factory(session: SessionCookies) -> InstagramClient:
    return InstagramClient(session)


def _default_governor_factory(preset: SafetyPresetName) -> RateGovernor:
    return RateGovernor(SAFETY_PRESETS[preset])


def create_app(
    db_path: Path | None = None,
    cookie_extractor: Callable[[str | None, str | None], SessionCookies] | None = None,
    profile_lister: Callable[[], list[FirefoxProfileInfo]] | None = None,
    client_factory: Callable[[SessionCookies], Any] | None = None,
    governor_factory: Callable[[SafetyPresetName], RateGovernor] | None = None,
    frontend_dist_dir: Path | None = None,
) -> FastAPI:
    """Build and wire the localhost-only FastAPI application."""
    resolved_db = Path(db_path) if db_path is not None else (_PROJECT_ROOT / "data" / "runs.db")
    resolved_cookie_extractor = cookie_extractor or extract_instagram_cookies
    resolved_profile_lister = profile_lister or list_firefox_profiles
    resolved_client_factory = client_factory or _default_client_factory
    resolved_governor_factory = governor_factory or _default_governor_factory
    resolved_dist = (
        Path(frontend_dist_dir)
        if frontend_dist_dir is not None
        else (_PROJECT_ROOT / "frontend" / "dist")
    )

    store = RunStore(resolved_db)
    service = UnsaveService(
        store=store,
        client_factory=resolved_client_factory,
        governor_factory=resolved_governor_factory,
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        yield
        svc: UnsaveService = application.state.service
        if svc.has_active_run():
            for report in application.state.store.list_reports(limit=5):
                if report.status == RunStatus.RUNNING:
                    svc.request_stop(report.run_id)
                    try:
                        await asyncio.wait_for(svc.wait_for_run(report.run_id), timeout=2.0)
                    except (asyncio.TimeoutError, KeyError):
                        pass

    application = FastAPI(
        title="Instagram Saved-Posts Unsave App",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.state.store = store
    application.state.service = service
    application.state.cookie_extractor = resolved_cookie_extractor
    application.state.profile_lister = resolved_profile_lister
    application.state.client_factory = resolved_client_factory
    application.state.governor_factory = resolved_governor_factory

    application.add_middleware(
        CORSMiddleware,
        allow_origins=_ALLOWED_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Accept"],
    )

    application.include_router(router)

    if resolved_dist.is_dir():
        application.mount(
            "/",
            StaticFiles(directory=str(resolved_dist), html=True),
            name="frontend",
        )

    return application


app = create_app()

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)
