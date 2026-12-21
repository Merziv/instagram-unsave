"""Tests for rate limiting, cooldown scheduling, and Instagram block signal classification."""

from __future__ import annotations

import random

import pytest

from backend.app.models import AbortCode, SafetyPresetName
from backend.app.rate_limiter import (
    SAFETY_PRESETS,
    InstagramSafetyAbort,
    RateGovernor,
    SafetyConfig,
    classify_response_error,
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


async def test_applies_jitter_and_periodic_page_cooldown() -> None:
    clock = FakeClock()
    cfg = SafetyConfig(
        read_delay_range=(2.0, 4.0),
        write_delay_range=(3.0, 5.0),
        pages_per_cooldown=3,
        page_cooldown_range=(20.0, 30.0),
        writes_per_cooldown=2,
        write_cooldown_range=(10.0, 15.0),
        max_requests_per_hour=100,
        max_writes_per_hour=50,
        max_429_read_retries=2,
        backoff_base_seconds=60.0,
    )
    gov = RateGovernor(cfg, clock=clock, sleep_fn=clock.sleep, rng=random.Random(42))
    cooldown_events: list[tuple[float, str]] = []

    async def on_cd(sec: float, msg: str) -> None:
        cooldown_events.append((sec, msg))

    for _ in range(4):
        await gov.wait_before_read(on_cooldown=on_cd)

    assert len(cooldown_events) == 1
    assert 20.0 <= cooldown_events[0][0] <= 30.0
    assert cooldown_events[0][1]
    assert all(2.0 <= s <= 4.0 for s in clock.sleeps if s < 20.0)


async def test_applies_jitter_and_periodic_write_cooldown() -> None:
    clock = FakeClock()
    cfg = SafetyConfig(
        read_delay_range=(1.0, 2.0),
        write_delay_range=(3.0, 5.0),
        pages_per_cooldown=10,
        page_cooldown_range=(20.0, 30.0),
        writes_per_cooldown=2,
        write_cooldown_range=(10.0, 15.0),
        max_requests_per_hour=100,
        max_writes_per_hour=50,
        max_429_read_retries=2,
        backoff_base_seconds=60.0,
    )
    gov = RateGovernor(cfg, clock=clock, sleep_fn=clock.sleep, rng=random.Random(7))
    cooldown_events: list[tuple[float, str]] = []

    async def on_cd(sec: float, msg: str) -> None:
        cooldown_events.append((sec, msg))

    for _ in range(3):
        await gov.wait_before_write(on_cooldown=on_cd)

    assert len(cooldown_events) == 1
    assert 10.0 <= cooldown_events[0][0] <= 15.0
    assert cooldown_events[0][1]
    assert all(3.0 <= s <= 5.0 for s in clock.sleeps if s < 10.0)


async def test_enforces_hourly_request_budget_cap() -> None:
    clock = FakeClock()
    cfg = SafetyConfig(
        read_delay_range=(1.0, 1.0),
        write_delay_range=(1.0, 1.0),
        pages_per_cooldown=100,
        page_cooldown_range=(10.0, 10.0),
        writes_per_cooldown=100,
        write_cooldown_range=(10.0, 10.0),
        max_requests_per_hour=2,
        max_writes_per_hour=2,
        max_429_read_retries=2,
        backoff_base_seconds=60.0,
    )
    gov = RateGovernor(cfg, clock=clock, sleep_fn=clock.sleep, rng=random.Random(1))
    cooldown_events: list[tuple[float, str]] = []

    async def on_cd(sec: float, msg: str) -> None:
        cooldown_events.append((sec, msg))

    await gov.wait_before_read(on_cooldown=on_cd)
    await gov.wait_before_read(on_cooldown=on_cd)
    slept = await gov.wait_before_read(on_cooldown=on_cd)

    # Third request within 3600s window must wait until oldest timestamp expires
    assert slept >= 3598.0
    assert len(cooldown_events) == 1
    assert cooldown_events[0][0] >= 3598.0


async def test_enforces_hourly_write_budget_cap_independently() -> None:
    clock = FakeClock()
    cfg = SafetyConfig(
        read_delay_range=(1.0, 1.0),
        write_delay_range=(1.0, 1.0),
        pages_per_cooldown=100,
        page_cooldown_range=(10.0, 10.0),
        writes_per_cooldown=100,
        write_cooldown_range=(10.0, 10.0),
        max_requests_per_hour=100,
        max_writes_per_hour=2,
        max_429_read_retries=2,
        backoff_base_seconds=60.0,
    )
    gov = RateGovernor(cfg, clock=clock, sleep_fn=clock.sleep, rng=random.Random(2))
    cooldown_events: list[float] = []

    async def on_cd(sec: float, _msg: str) -> None:
        cooldown_events.append(sec)

    await gov.wait_before_write(on_cooldown=on_cd)
    await gov.wait_before_write(on_cooldown=on_cd)
    slept = await gov.wait_before_write(on_cooldown=on_cd)

    assert slept >= 3598.0
    assert len(cooldown_events) == 1
    assert cooldown_events[0] >= 3598.0


async def test_writes_also_respect_shared_hourly_request_budget() -> None:
    clock = FakeClock()
    cfg = SafetyConfig(
        read_delay_range=(1.0, 1.0),
        write_delay_range=(1.0, 1.0),
        pages_per_cooldown=100,
        page_cooldown_range=(10.0, 10.0),
        writes_per_cooldown=100,
        write_cooldown_range=(10.0, 10.0),
        max_requests_per_hour=2,
        max_writes_per_hour=10,
        max_429_read_retries=2,
        backoff_base_seconds=60.0,
    )
    gov = RateGovernor(cfg, clock=clock, sleep_fn=clock.sleep, rng=random.Random(3))

    await gov.wait_before_read()
    await gov.wait_before_read()
    slept = await gov.wait_before_write()

    assert slept >= 3598.0


async def test_sliding_window_prunes_expired_timestamps() -> None:
    clock = FakeClock()
    cfg = SafetyConfig(
        read_delay_range=(1.0, 1.0),
        write_delay_range=(1.0, 1.0),
        pages_per_cooldown=100,
        page_cooldown_range=(10.0, 10.0),
        writes_per_cooldown=100,
        write_cooldown_range=(10.0, 10.0),
        max_requests_per_hour=2,
        max_writes_per_hour=2,
        max_429_read_retries=2,
        backoff_base_seconds=60.0,
    )
    gov = RateGovernor(cfg, clock=clock, sleep_fn=clock.sleep, rng=random.Random(4))
    await gov.wait_before_read()
    await gov.wait_before_read()

    # Advance clock past the 3600s sliding window
    clock.now += 3601.0
    slept = await gov.wait_before_read()
    assert slept == 1.0


async def test_wait_for_backoff_grows_exponentially_and_notifies() -> None:
    clock = FakeClock()
    cfg = SAFETY_PRESETS[SafetyPresetName.CONSERVATIVE]
    gov = RateGovernor(cfg, clock=clock, sleep_fn=clock.sleep, rng=random.Random(5))
    events: list[tuple[float, str]] = []

    async def on_cd(sec: float, msg: str) -> None:
        events.append((sec, msg))

    first = await gov.wait_for_backoff(0, on_cooldown=on_cd)
    second = await gov.wait_for_backoff(1, on_cooldown=on_cd)

    assert first >= cfg.backoff_base_seconds
    assert second >= cfg.backoff_base_seconds * 2
    assert second > first
    assert len(events) == 2
    assert events[0][0] == first
    assert events[1][0] == second


@pytest.mark.parametrize(
    "status,body,ctype,loc,expected_code,expected_retryable",
    [
        (
            429,
            {"message": "Please wait a few minutes before you try again."},
            "application/json",
            None,
            AbortCode.RATE_LIMITED,
            True,
        ),
        (
            429,
            None,
            "text/html",
            None,
            AbortCode.RATE_LIMITED,
            True,
        ),
        (
            200,
            {"status": "fail", "message": "Please wait a few minutes before you try again."},
            "application/json",
            None,
            AbortCode.RATE_LIMITED,
            True,
        ),
        (
            400,
            {"message": "checkpoint_required", "checkpoint_url": "/challenge/"},
            "application/json",
            None,
            AbortCode.CHECKPOINT_REQUIRED,
            False,
        ),
        (
            400,
            {"message": "challenge_required"},
            "application/json",
            None,
            AbortCode.CHALLENGE_REQUIRED,
            False,
        ),
        (
            400,
            {"status": "fail", "message": "sentry_block"},
            "application/json",
            None,
            AbortCode.SENTRY_BLOCK,
            False,
        ),
        (
            400,
            {"status": "fail", "error_type": "sentry_block"},
            "application/json",
            None,
            AbortCode.SENTRY_BLOCK,
            False,
        ),
        (
            403,
            {"message": "login_required", "require_login": True},
            "application/json",
            None,
            AbortCode.SESSION_EXPIRED,
            False,
        ),
        (
            401,
            {"message": "unauthorized"},
            "application/json",
            None,
            AbortCode.SESSION_EXPIRED,
            False,
        ),
        (
            200,
            {"status": "fail", "message": "feedback_required"},
            "application/json",
            None,
            AbortCode.FEEDBACK_REQUIRED,
            False,
        ),
        (
            429,
            {"status": "fail", "message": "feedback_required"},
            "application/json",
            None,
            AbortCode.FEEDBACK_REQUIRED,
            False,
        ),
        (
            302,
            None,
            "text/html",
            "https://www.instagram.com/accounts/login/",
            AbortCode.LOGIN_REDIRECT,
            False,
        ),
        (
            302,
            None,
            "text/html",
            "https://www.instagram.com/challenge/action/123/",
            AbortCode.CHALLENGE_REQUIRED,
            False,
        ),
        (
            302,
            None,
            "text/html",
            "https://www.instagram.com/checkpoint/123/",
            AbortCode.CHECKPOINT_REQUIRED,
            False,
        ),
        (
            200,
            None,
            "text/html; charset=utf-8",
            None,
            AbortCode.SESSION_EXPIRED,
            False,
        ),
        (
            200,
            None,
            "application/json",
            None,
            AbortCode.SESSION_EXPIRED,
            False,
        ),
        (
            200,
            {"status": "fail", "message": "unknown_error"},
            "application/json",
            None,
            AbortCode.NETWORK_ERROR,
            False,
        ),
        (
            500,
            {"message": "internal_error"},
            "application/json",
            None,
            AbortCode.NETWORK_ERROR,
            False,
        ),
        (
            200,
            {"status": "ok"},
            "application/json",
            None,
            None,
            False,
        ),
        (
            200,
            {"data": {"user": {"id": "123"}}},
            "application/json; charset=utf-8",
            None,
            None,
            False,
        ),
    ],
)
def test_classify_response_error(
    status: int,
    body: dict | None,
    ctype: str,
    loc: str | None,
    expected_code: AbortCode | None,
    expected_retryable: bool,
) -> None:
    err = classify_response_error(status, body, ctype, loc)
    if expected_code is None:
        assert err is None
    else:
        assert isinstance(err, InstagramSafetyAbort)
        assert err.code == expected_code
        assert err.retryable_read is expected_retryable
        assert err.reason
        assert str(err) == err.reason


def test_presets_exist_with_conservative_stricter_than_balanced() -> None:
    c = SAFETY_PRESETS[SafetyPresetName.CONSERVATIVE]
    b = SAFETY_PRESETS[SafetyPresetName.BALANCED]

    assert c.max_requests_per_hour < b.max_requests_per_hour
    assert c.max_writes_per_hour < b.max_writes_per_hour
    assert c.read_delay_range[0] > b.read_delay_range[0]
    assert c.read_delay_range[1] > b.read_delay_range[1]
    assert c.write_delay_range[0] > b.write_delay_range[0]
    assert c.write_delay_range[1] > b.write_delay_range[1]
    assert c.pages_per_cooldown < b.pages_per_cooldown
    assert c.writes_per_cooldown < b.writes_per_cooldown
    assert c.page_cooldown_range[0] > b.page_cooldown_range[0]
    assert c.write_cooldown_range[0] > b.write_cooldown_range[0]
    assert c.backoff_base_seconds > b.backoff_base_seconds
