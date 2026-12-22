"""Rate-limit governor, periodic cooldown scheduler, and Instagram block signal classifier."""

from __future__ import annotations

import asyncio
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar
from urllib.parse import urlsplit

from backend.app.models import AbortCode, SafetyPresetName

T = TypeVar("T")
WINDOW_SECONDS = 3600.0
CooldownCallback = Callable[[float, str], Awaitable[None]]


async def await_or_cancel(
    coro: Awaitable[T],
    cancel_event: asyncio.Event,
    cancel_exc_factory: Callable[[], BaseException],
    *,
    extra_cancel_check: Callable[[], bool] | None = None,
) -> T:
    """Await *coro* while racing *cancel_event*; cleanly close/cancel *coro* on abort."""
    if cancel_event.is_set() or (
        extra_cancel_check is not None and extra_cancel_check()
    ):
        close_fn = getattr(coro, "close", None)
        if callable(close_fn):
            close_fn()
        raise cancel_exc_factory()

    work_task = asyncio.ensure_future(coro)
    cancel_task = asyncio.create_task(cancel_event.wait())
    try:
        done, _pending = await asyncio.wait(
            {work_task, cancel_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_task in done and not work_task.done():
            raise cancel_exc_factory()
        return await work_task
    finally:
        # Also when the caller itself is cancelled: the work must not go on without it.
        work_task.cancel()
        cancel_task.cancel()
        await asyncio.gather(work_task, cancel_task, return_exceptions=True)


@dataclass(frozen=True)
class SafetyConfig:
    read_delay_range: tuple[float, float]
    write_delay_range: tuple[float, float]
    pages_per_cooldown: int
    page_cooldown_range: tuple[float, float]
    writes_per_cooldown: int
    write_cooldown_range: tuple[float, float]
    max_requests_per_hour: int
    max_writes_per_hour: int
    max_429_read_retries: int  # also for network errors and HTTP 5xx
    backoff_base_seconds: float


SAFETY_PRESETS: dict[SafetyPresetName, SafetyConfig] = {
    SafetyPresetName.CONSERVATIVE: SafetyConfig(
        read_delay_range=(2.5, 5.5),
        write_delay_range=(3.5, 7.0),
        pages_per_cooldown=15,
        page_cooldown_range=(25.0, 45.0),
        writes_per_cooldown=10,
        write_cooldown_range=(15.0, 30.0),
        max_requests_per_hour=120,
        max_writes_per_hour=40,
        max_429_read_retries=2,
        backoff_base_seconds=60.0,
    ),
    SafetyPresetName.BALANCED: SafetyConfig(
        read_delay_range=(1.5, 3.2),
        write_delay_range=(2.5, 5.0),
        pages_per_cooldown=25,
        page_cooldown_range=(15.0, 25.0),
        writes_per_cooldown=15,
        write_cooldown_range=(10.0, 20.0),
        max_requests_per_hour=180,
        max_writes_per_hour=60,
        max_429_read_retries=2,
        backoff_base_seconds=45.0,
    ),
}


class InstagramSafetyAbort(Exception):
    """Raised when Instagram returns an auth, safety, or rate-limit signal."""

    def __init__(
        self,
        code: AbortCode,
        reason: str,
        retryable_read: bool = False,
    ) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.retryable_read = retryable_read


def classify_response_error(
    status_code: int,
    body: dict[str, Any] | None,
    content_type: str,
    location_header: str | None = None,
) -> InstagramSafetyAbort | None:
    """Classify an Instagram HTTP response into a safety abort or None if OK."""
    if 300 <= status_code < 400:
        location = (location_header or "").lower()
        path = urlsplit(location).path
        if "/accounts/login" in path:
            return InstagramSafetyAbort(
                AbortCode.LOGIN_REDIRECT,
                f"Instagram przekierował żądanie (HTTP {status_code}) na logowanie — sesja wygasła lub została zablokowana.",
                retryable_read=False,
            )
        if "/challenge" in path:
            return InstagramSafetyAbort(
                AbortCode.CHALLENGE_REQUIRED,
                "Instagram przekierował na weryfikację bezpieczeństwa (challenge).",
                retryable_read=False,
            )
        if "/checkpoint" in path:
            return InstagramSafetyAbort(
                AbortCode.CHECKPOINT_REQUIRED,
                "Instagram przekierował na kontrolę konta (checkpoint).",
                retryable_read=False,
            )
        return InstagramSafetyAbort(
            AbortCode.LOGIN_REDIRECT,
            f"Instagram przekierował żądanie (HTTP {status_code}) na logowanie — sesja wygasła lub została zablokowana.",
            retryable_read=False,
        )

    ctype = (content_type or "").lower()
    if ("json" not in ctype and "javascript" not in ctype) or not isinstance(body, dict):
        if status_code == 429:
            return InstagramSafetyAbort(
                AbortCode.RATE_LIMITED,
                "Instagram ograniczył liczbę zapytań (HTTP 429).",
                retryable_read=True,
            )
        if status_code >= 500:
            return InstagramSafetyAbort(
                AbortCode.NETWORK_ERROR,
                f"Instagram zwrócił błąd serwera (HTTP {status_code}) bez poprawnego obiektu JSON.",
                retryable_read=True,
            )
        return InstagramSafetyAbort(
            AbortCode.SESSION_EXPIRED,
            f"Instagram zwrócił odpowiedź bez poprawnego obiektu JSON ({content_type or 'brak typu'}, HTTP {status_code}) — prawdopodobnie strona logowania lub wygasła sesja.",
            retryable_read=False,
        )

    message = str(body.get("message") or "").strip()
    error_type = str(body.get("error_type") or "").strip()
    feedback_title = str(body.get("feedback_title") or "").strip()
    feedback_message = str(body.get("feedback_message") or "").strip()
    status_val = str(body.get("status") or "").strip().lower()

    raw_errors = body.get("errors")
    gql_errors: list[dict[str, Any]] = (
        [e for e in raw_errors if isinstance(e, dict)] if isinstance(raw_errors, list) else []
    )
    gql_messages: list[str] = []
    gql_requires_reauth = False
    gql_rate_limited = False
    for err in gql_errors:
        if err.get("requires_reauth") is True:
            gql_requires_reauth = True
        if err.get("code") == 1675004:
            gql_rate_limited = True
        for field_name in ("message", "summary", "description"):
            val = err.get(field_name)
            if isinstance(val, str) and val.strip():
                gql_messages.append(val.strip())

    combined = " ".join(
        part.lower()
        for part in (message, error_type, feedback_title, feedback_message, *gql_messages)
        if part
    )

    if "checkpoint_required" in combined or bool(body.get("checkpoint_url")):
        return InstagramSafetyAbort(
            AbortCode.CHECKPOINT_REQUIRED,
            "Instagram wymaga potwierdzenia konta (checkpoint_required). Przerwano natychmiast dla bezpieczeństwa konta.",
            retryable_read=False,
        )

    if "challenge_required" in combined or bool(body.get("challenge")):
        return InstagramSafetyAbort(
            AbortCode.CHALLENGE_REQUIRED,
            "Instagram wymaga dodatkowej weryfikacji (challenge_required). Przerwano natychmiast dla bezpieczeństwa konta.",
            retryable_read=False,
        )

    if "sentry_block" in combined or body.get("sentry_block") is True:
        return InstagramSafetyAbort(
            AbortCode.SENTRY_BLOCK,
            "Instagram aktywował blokadę ochronną (sentry_block). Przerwano natychmiast dla bezpieczeństwa konta.",
            retryable_read=False,
        )

    if "feedback_required" in combined or bool(body.get("feedback_required")):
        return InstagramSafetyAbort(
            AbortCode.FEEDBACK_REQUIRED,
            "Instagram tymczasowo zablokował wykonywanie akcji (feedback_required). Przerwano natychmiast dla bezpieczeństwa konta.",
            retryable_read=False,
        )

    if (
        bool(body.get("require_login"))
        or gql_requires_reauth
        or "login_required" in combined
        or "not_logged_in" in combined
        or status_code == 401
    ):
        return InstagramSafetyAbort(
            AbortCode.SESSION_EXPIRED,
            "Sesja Instagrama wygasła lub wymaga ponownego zalogowania w Firefoxie (login_required).",
            retryable_read=False,
        )

    if (
        status_code == 429
        or gql_rate_limited
        or "please wait a few minutes" in combined
        or "rate_limit" in combined
        or "throttled" in combined
    ):
        return InstagramSafetyAbort(
            AbortCode.RATE_LIMITED,
            "Instagram ograniczył tempo zapytań (HTTP 429 / rate limit).",
            retryable_read=True,
        )

    if status_code == 403:
        return InstagramSafetyAbort(
            AbortCode.SESSION_EXPIRED,
            f"Instagram odrzucił autoryzację żądania (HTTP 403: {message or 'brak dostępu'}).",
            retryable_read=False,
        )

    data_val = body.get("data")
    data_empty = (
        not data_val
        or (isinstance(data_val, dict) and all(v is None for v in data_val.values()))
    )
    if gql_errors and data_empty:
        detail = gql_messages[0] if gql_messages else "błąd GraphQL"
        return InstagramSafetyAbort(
            AbortCode.NETWORK_ERROR,
            f"Instagram zwrócił błąd GraphQL: {detail}.",
            retryable_read=status_code >= 500,
        )

    if status_code >= 400 or status_val == "fail":
        detail = message or error_type or status_val or f"HTTP {status_code}"
        return InstagramSafetyAbort(
            AbortCode.NETWORK_ERROR,
            f"Instagram zwrócił nieoczekiwany błąd (HTTP {status_code}: {detail}).",
            retryable_read=status_code >= 500,
        )

    return None


class RateGovernor:
    """Enforces randomized delays, periodic cooldown breaks, and hourly sliding budgets."""

    def __init__(
        self,
        config: SafetyConfig,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
        history: Sequence[tuple[float, bool]] = (),
        on_request: Callable[[float, bool], None] | None = None,
    ) -> None:
        self.config = config
        self._clock = clock
        self._sleep_fn = sleep_fn
        self._rng = rng if rng is not None else random.Random()
        # (time, is_write) of earlier requests still counted by the hourly limits.
        self._request_timestamps = deque(at for at, _ in history)
        self._write_timestamps = deque(at for at, is_write in history if is_write)
        self._on_request = on_request
        self._read_count = 0
        self._write_count = 0

    def _record_request(self, *, is_write: bool) -> None:
        now = self._clock()
        self._request_timestamps.append(now)
        if is_write:
            self._write_timestamps.append(now)
        if self._on_request is not None:
            self._on_request(now, is_write)

    def _prune(self, timestamps: deque[float], now: float) -> None:
        cutoff = now - WINDOW_SECONDS
        while timestamps and timestamps[0] <= cutoff:
            timestamps.popleft()

    async def _enforce_hourly_budgets(
        self,
        *,
        is_write: bool,
        on_cooldown: CooldownCallback | None,
    ) -> float:
        slept = 0.0
        while True:
            now = self._clock()
            self._prune(self._request_timestamps, now)
            if is_write:
                self._prune(self._write_timestamps, now)

            req_wait = 0.0
            if (
                self.config.max_requests_per_hour > 0
                and len(self._request_timestamps) >= self.config.max_requests_per_hour
            ):
                req_wait = max(0.0, self._request_timestamps[0] + WINDOW_SECONDS - now + 1.0)

            write_wait = 0.0
            if (
                is_write
                and self.config.max_writes_per_hour > 0
                and len(self._write_timestamps) >= self.config.max_writes_per_hour
            ):
                write_wait = max(0.0, self._write_timestamps[0] + WINDOW_SECONDS - now + 1.0)

            wait_seconds = max(req_wait, write_wait)
            if wait_seconds <= 0.0:
                break

            if write_wait >= req_wait and write_wait > 0.0:
                msg = (
                    f"Osiągnięto godzinny limit operacji odzapisu ({self.config.max_writes_per_hour}/h). "
                    f"Przerwa bezpieczeństwa ({wait_seconds:.0f} s)..."
                )
            else:
                msg = (
                    f"Osiągnięto godzinny limit zapytań ({self.config.max_requests_per_hour}/h). "
                    f"Przerwa bezpieczeństwa ({wait_seconds:.0f} s)..."
                )

            if on_cooldown is not None:
                await on_cooldown(wait_seconds, msg)
            before = self._clock()
            await self._sleep_fn(wait_seconds)
            slept += wait_seconds
            if self._clock() <= before:
                break

        return slept

    async def wait_before_read(
        self,
        on_cooldown: CooldownCallback | None = None,
    ) -> float:
        slept = 0.0
        if (
            self.config.pages_per_cooldown > 0
            and self._read_count > 0
            and self._read_count % self.config.pages_per_cooldown == 0
        ):
            cooldown = self._rng.uniform(*self.config.page_cooldown_range)
            if on_cooldown is not None:
                await on_cooldown(
                    cooldown,
                    f"Przerwa bezpieczeństwa (ochrona przed rate limit) po {self._read_count} stronach ({cooldown:.0f} s)...",
                )
            await self._sleep_fn(cooldown)
            slept += cooldown
        else:
            delay = self._rng.uniform(*self.config.read_delay_range)
            await self._sleep_fn(delay)
            slept += delay

        slept += await self._enforce_hourly_budgets(is_write=False, on_cooldown=on_cooldown)
        self._record_request(is_write=False)
        self._read_count += 1
        return slept

    async def wait_before_write(
        self,
        on_cooldown: CooldownCallback | None = None,
    ) -> float:
        slept = 0.0
        if (
            self.config.writes_per_cooldown > 0
            and self._write_count > 0
            and self._write_count % self.config.writes_per_cooldown == 0
        ):
            cooldown = self._rng.uniform(*self.config.write_cooldown_range)
            if on_cooldown is not None:
                await on_cooldown(
                    cooldown,
                    f"Przerwa bezpieczeństwa (ochrona przed rate limit) po {self._write_count} operacjach odzapisu ({cooldown:.0f} s)...",
                )
            await self._sleep_fn(cooldown)
            slept += cooldown
        else:
            delay = self._rng.uniform(*self.config.write_delay_range)
            await self._sleep_fn(delay)
            slept += delay

        slept += await self._enforce_hourly_budgets(is_write=True, on_cooldown=on_cooldown)
        self._record_request(is_write=True)
        self._write_count += 1
        return slept

    async def estimate_seconds(self, *, writes: int, reads: int) -> float:
        """Return how long these requests would wait, counted on a fake clock."""
        start = now = self._clock()

        async def skip(seconds: float) -> None:
            nonlocal now
            now += seconds

        # A fixed seed, so the same number of items always shows the same time.
        trial = RateGovernor(self.config, clock=lambda: now, sleep_fn=skip, rng=random.Random(0))
        trial._request_timestamps = self._request_timestamps.copy()
        trial._write_timestamps = self._write_timestamps.copy()
        for _ in range(writes):
            await trial.wait_before_write()
        for _ in range(reads):
            await trial.wait_before_read()
        return now - start

    async def wait_for_backoff(
        self,
        attempt: int,
        reason: str,
        on_cooldown: CooldownCallback | None = None,
    ) -> float:
        exponent = max(0, attempt)
        base_wait = self.config.backoff_base_seconds * (2**exponent)
        jitter = self._rng.uniform(0.0, self.config.backoff_base_seconds * 0.25)
        delay = base_wait + jitter
        if on_cooldown is not None:
            await on_cooldown(delay, f"{reason} Ponowienie za {delay:.0f} s...")
        await self._sleep_fn(delay)
        slept = delay + await self._enforce_hourly_budgets(
            is_write=False, on_cooldown=on_cooldown
        )
        self._record_request(is_write=False)
        return slept
