"""Shared Pydantic v2 domain models and enums for the Instagram Unsave backend."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_utc_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        parsed = datetime.fromisoformat(ts)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


class MediaKind(str, Enum):
    POST = "post"
    REEL = "reel"


class RunStatus(str, Enum):
    RUNNING = "running"
    SUCCESS = "success"
    PARTIAL_SUCCESS = "partial_success"
    FAILED = "failed"


class RunPhase(str, Enum):
    INITIALIZING = "initializing"
    SCANNING_POSTS = "scanning_posts"
    SCANNING_REELS = "scanning_reels"
    REVIEW = "review"
    UNSAVING = "unsaving"
    COOLDOWN = "cooldown"
    VERIFYING = "verifying"
    COMPLETED = "completed"
    ABORTED = "aborted"


class ItemStatus(str, Enum):
    UNSAVED_VERIFIED = "unsaved_verified"
    UNSAVED_UNVERIFIED = "unsaved_unverified"
    STILL_SAVED = "still_saved"
    UNSAVE_FAILED = "unsave_failed"
    DETECTED_NOT_ATTEMPTED = "detected_not_attempted"


class SafetyPresetName(str, Enum):
    CONSERVATIVE = "conservative"
    BALANCED = "balanced"


class VerificationStatus(str, Enum):
    PENDING = "pending"
    COMPLETED = "completed"
    SKIPPED_DISABLED = "skipped_disabled"
    SKIPPED_ABORT = "skipped_abort"
    FAILED = "failed"


class AbortCode(str, Enum):
    RATE_LIMITED = "RATE_LIMITED"
    CHECKPOINT_REQUIRED = "CHECKPOINT_REQUIRED"
    CHALLENGE_REQUIRED = "CHALLENGE_REQUIRED"
    SESSION_EXPIRED = "SESSION_EXPIRED"
    FEEDBACK_REQUIRED = "FEEDBACK_REQUIRED"
    SENTRY_BLOCK = "SENTRY_BLOCK"
    LOGIN_REDIRECT = "LOGIN_REDIRECT"
    PROFILE_NOT_FOUND = "PROFILE_NOT_FOUND"
    PROFILE_PRIVATE = "PROFILE_PRIVATE"
    SCHEMA_MISSING_SAVED_FLAG = "SCHEMA_MISSING_SAVED_FLAG"
    NETWORK_ERROR = "NETWORK_ERROR"
    USER_CANCELLED = "USER_CANCELLED"
    VERIFICATION_FAILED = "VERIFICATION_FAILED"


class FirefoxProfileInfo(BaseModel):
    name: str
    path: str
    is_default: bool = False
    containers: list[str] = Field(default_factory=list)


class SessionCookies(BaseModel):
    cookies: dict[str, str]
    profile_name: str
    container: str | None = None
    profile_path: str | None = None

    def _masked_cookies(self) -> dict[str, str]:
        return {key: "***" for key in sorted(self.cookies.keys())}

    def __repr_args__(self) -> list[tuple[str | None, Any]]:
        return [
            ("profile_name", self.profile_name),
            ("container", self.container),
            ("profile_path", self.profile_path),
            ("cookies", self._masked_cookies()),
        ]

    def __repr__(self) -> str:
        return (
            f"SessionCookies(profile_name={self.profile_name!r}, "
            f"container={self.container!r}, "
            f"cookies={self._masked_cookies()!r})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class SessionVerifyRequest(BaseModel):
    profile: str | None = None
    container: str | None = None


class OpenPostRequest(BaseModel):
    url: str = Field(pattern=r"^https://www\.instagram\.com/(p|reel)/[A-Za-z0-9_-]+/$")
    profile: str | None = None


class SessionSummary(BaseModel):
    valid: bool
    user_id: str | None = None
    username: str | None = None
    profile_name: str | None = None
    container: str | None = None
    saved_total_count: int | None = None
    error: str | None = None


class MediaFile(BaseModel):
    """One photo or video of a post. A video keeps its cover in *image*."""

    image: str | None = None
    video: str | None = None
    is_video: bool = False


class MediaItem(BaseModel):
    media_pk: str
    code: str
    kind: MediaKind
    url: str
    has_viewer_saved: bool | None
    thumbnail_url: str | None = None
    media: list[MediaFile] = Field(default_factory=list)
    author_username: str | None = None


class SavedItemRecord(BaseModel):
    media_pk: str
    code: str
    kind: MediaKind
    url: str
    initial_saved: bool = True
    current_saved: bool = False
    status: ItemStatus
    error_reason: str | None = None
    thumbnail_url: str | None = None
    media: list[MediaFile] = Field(default_factory=list)


class CountBreakdown(BaseModel):
    total: int = 0
    posts: int = 0
    reels: int = 0


class VerificationReport(BaseModel):
    status: VerificationStatus = VerificationStatus.PENDING
    verified_saved: CountBreakdown | None = None
    scanned_posts: int = 0
    scanned_reels: int = 0
    discrepancy_urls: list[str] = Field(default_factory=list)
    error: str | None = None
    verified_at: str | None = None


class RunCreateRequest(BaseModel):
    target_username: str
    profile: str | None = None
    container: str | None = None
    safety_preset: SafetyPresetName = SafetyPresetName.CONSERVATIVE
    verify_after: bool = True
    review: bool = False


class UnsaveSelectedRequest(BaseModel):
    media_pks: list[str] = Field(min_length=1)
    profile: str | None = None
    container: str | None = None


class RunEstimate(BaseModel):
    seconds: int


class PostDownload(BaseModel):
    folder: str
    saved: int = 0
    skipped: int = 0
    complete: bool = True


class RunReport(BaseModel):
    run_id: str
    target_username: str
    target_user_id: str | None = None
    # The account whose session ran it. None in runs saved before this was recorded.
    viewer_user_id: str | None = None
    viewer_username: str | None = None
    status: RunStatus
    phase: RunPhase
    safety_preset: SafetyPresetName
    verify_after: bool = True
    review: bool = False
    can_select: bool = False
    scanned_posts: int = 0
    scanned_reels: int = 0
    initial_saved: CountBreakdown = Field(default_factory=CountBreakdown)
    current_saved: CountBreakdown = Field(default_factory=CountBreakdown)
    unsaved_items: list[SavedItemRecord] = Field(default_factory=list)
    remaining_items: list[SavedItemRecord] = Field(default_factory=list)
    # Items of a review run that the user has not picked. They stay saved.
    kept_items: list[SavedItemRecord] = Field(default_factory=list)
    verification: VerificationReport = Field(default_factory=VerificationReport)
    abort_code: AbortCode | None = None
    abort_reason: str | None = None
    resumable: bool = False
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
    finished_at: str | None = None


class RunEvent(BaseModel):
    run_id: str
    event_type: str
    phase: RunPhase
    status: RunStatus
    message: str = ""
    scanned_posts: int = 0
    scanned_reels: int = 0
    detected_saved: int = 0
    unsaved_count: int = 0
    failed_count: int = 0
    cooldown_seconds: float | None = None
    report: RunReport | None = None
    timestamp: str = Field(default_factory=utc_now_iso)


class AppInfo(BaseModel):
    version: str
    github_repo: str
    is_frozen: bool
    can_self_update: bool


class ShutdownRequest(BaseModel):
    force: bool = False


class UpdateStatus(str, Enum):
    UP_TO_DATE = "up_to_date"
    UPDATE_AVAILABLE = "update_available"
    ERROR = "error"


class UpdateCheckResult(BaseModel):
    status: UpdateStatus
    current_version: str
    latest_version: str | None = None
    release_url: str | None = None
    release_notes: str | None = None
    asset_name: str | None = None
    asset_size: int | None = None
    download_url: str | None = None
    checksum_url: str | None = None
    can_self_update: bool = False
    error: str | None = None


class UpdateApplyResult(BaseModel):
    status: Literal["updating", "manual_required"]
    target_version: str
    message: str
    release_url: str | None = None


class SavedIndexItem(BaseModel):
    media_pk: str
    code: str
    kind: MediaKind
    author_username: str
    author_user_id: str | None = None


class SavedIndexPage(BaseModel):
    items: list[SavedIndexItem] = Field(default_factory=list)
    next_max_id: str | None = None
    more_available: bool = False


class SavedAuthorStat(BaseModel):
    username: str
    total: int
    posts: int
    reels: int


class SavedIndexSummary(BaseModel):
    viewer_user_id: str | None = None
    viewer_username: str | None = None
    total_saved_count: int | None = None
    indexed_count: int = 0
    indexed_posts: int = 0
    indexed_reels: int = 0
    coverage_percent: float | None = None
    auto_enabled: bool = True
    running: bool = False
    tail_complete: bool = False
    requests_last_24h: int = 0
    daily_limit: int = 30
    last_batch_at: str | None = None
    cooldown_until: str | None = None
    last_error: str | None = None
    top_authors: list[SavedAuthorStat] = Field(default_factory=list)


class SavedIndexSettingsRequest(BaseModel):
    viewer_user_id: str | None = None
    auto_enabled: bool


class SavedIndexTickRequest(BaseModel):
    profile: str | None = None
    container: str | None = None


class SavedIndexTickResponse(BaseModel):
    started: bool
    reason: str | None = None
    summary: SavedIndexSummary | None = None
