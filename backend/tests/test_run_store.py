from datetime import datetime, timedelta, timezone
import sqlite3
from pathlib import Path

import pytest

from backend.app.models import (
    AbortCode,
    CountBreakdown,
    ItemStatus,
    MediaKind,
    RunPhase,
    RunStatus,
    SafetyPresetName,
    SavedAuthorStat,
    SavedIndexItem,
    SavedItemRecord,
    VerificationReport,
    VerificationStatus,
)
from backend.app.run_store import RunStore


def test_persists_checkpoints_dedups_seen_pks_and_builds_grouped_report(tmp_path: Path):
    db = tmp_path / "runs.db"
    store = RunStore(db)
    run_id = store.create_run("creator", SafetyPresetName.CONSERVATIVE, verify_after=True)
    assert store.record_seen_media_batch(run_id, [("pk1", MediaKind.POST)]) == 1
    assert store.record_seen_media_batch(run_id, [("pk1", MediaKind.REEL)]) == 0  # deduplicated
    assert store.record_seen_media_batch(
        run_id, [("pk1", MediaKind.POST), ("pk2", MediaKind.REEL)]
    ) == 1

    store.upsert_saved_item(
        run_id,
        SavedItemRecord(
            media_pk="pk1",
            code="P1",
            kind=MediaKind.POST,
            url="https://www.instagram.com/p/P1/",
            initial_saved=True,
            current_saved=False,
            status=ItemStatus.UNSAVED_VERIFIED,
            error_reason=None,
        ),
    )
    store.upsert_saved_item(
        run_id,
        SavedItemRecord(
            media_pk="pk2",
            code="R2",
            kind=MediaKind.REEL,
            url="https://www.instagram.com/reel/R2/",
            initial_saved=True,
            current_saved=True,
            status=ItemStatus.UNSAVE_FAILED,
            error_reason="429",
        ),
    )
    store.update_progress(
        run_id,
        phase=RunPhase.SCANNING_REELS,
        target_user_id="555",
        posts_done=True,
        reels_cursor="cur_r2",
        scanned_posts=1050,
        scanned_reels=40,
    )
    store.finalize_run(
        run_id,
        RunStatus.PARTIAL_SUCCESS,
        RunPhase.ABORTED,
        AbortCode.RATE_LIMITED,
        "Rate limit",
        resumable=True,
    )

    reopened = RunStore(db)
    cp = reopened.get_checkpoint(run_id)
    assert cp.run_id == run_id
    assert cp.target_username == "creator"
    assert cp.target_user_id == "555"
    assert cp.posts_done is True
    assert cp.reels_done is False
    assert cp.reels_cursor == "cur_r2"
    assert cp.verify_after is True
    assert cp.safety_preset == SafetyPresetName.CONSERVATIVE
    assert reopened.get_seen_pks(run_id) == {"pk1", "pk2"}

    report = reopened.get_report(run_id)
    assert report is not None
    assert report.status == RunStatus.PARTIAL_SUCCESS
    assert report.phase == RunPhase.ABORTED
    assert report.scanned_posts == 1050
    assert report.scanned_reels == 40
    assert report.initial_saved == CountBreakdown(total=2, posts=1, reels=1)
    assert report.current_saved == CountBreakdown(total=1, posts=0, reels=1)
    assert [i.media_pk for i in report.unsaved_items] == ["pk1"]
    assert [i.media_pk for i in report.remaining_items] == ["pk2"]
    assert report.abort_code == AbortCode.RATE_LIMITED
    assert report.abort_reason == "Rate limit"
    assert report.resumable is True
    assert report.finished_at is not None


def test_schema_contains_no_cookie_or_session_columns_and_uses_wal(tmp_path: Path):
    db = tmp_path / "runs.db"
    RunStore(db)
    raw_schema = db.read_bytes()
    assert b"sessionid" not in raw_schema
    assert b"csrftoken" not in raw_schema
    with sqlite3.connect(db) as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert mode.lower() == "wal"


def test_update_progress_unset_preserves_and_none_clears_cursors(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    run_id = store.create_run("creator", SafetyPresetName.BALANCED, verify_after=False)

    store.update_progress(run_id, posts_cursor="p_cur_1", reels_cursor="r_cur_1")
    cp = store.get_checkpoint(run_id)
    assert cp.posts_cursor == "p_cur_1"
    assert cp.reels_cursor == "r_cur_1"

    store.update_progress(run_id, scanned_posts=33)
    cp = store.get_checkpoint(run_id)
    assert cp.posts_cursor == "p_cur_1"
    assert cp.reels_cursor == "r_cur_1"

    store.update_progress(run_id, posts_cursor=None, posts_done=True)
    cp = store.get_checkpoint(run_id)
    assert cp.posts_cursor is None
    assert cp.posts_done is True
    assert cp.reels_cursor == "r_cur_1"


def test_verification_completed_drives_current_saved_and_upsert_moves_item_group(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    run_id = store.create_run("creator", SafetyPresetName.CONSERVATIVE, verify_after=True)

    # Green until the check
    store.upsert_saved_item(
        run_id,
        SavedItemRecord(
            media_pk="pk1",
            code="P1",
            kind=MediaKind.POST,
            url="https://www.instagram.com/p/P1/",
            initial_saved=True,
            current_saved=False,
            status=ItemStatus.UNSAVED_UNVERIFIED,
        ),
    )
    store.upsert_saved_item(
        run_id,
        SavedItemRecord(
            media_pk="pk2",
            code="R2",
            kind=MediaKind.REEL,
            url="https://www.instagram.com/reel/R2/",
            initial_saved=True,
            current_saved=False,
            status=ItemStatus.UNSAVED_UNVERIFIED,
        ),
    )

    mid_report = store.get_report(run_id)
    assert mid_report is not None
    assert len(mid_report.unsaved_items) == 2
    assert len(mid_report.remaining_items) == 0
    assert mid_report.current_saved == CountBreakdown(total=0, posts=0, reels=0)

    # Verification finds pk2 still saved (silent unsave failure) -> moves to red group
    store.upsert_saved_item(
        run_id,
        SavedItemRecord(
            media_pk="pk1",
            code="P1",
            kind=MediaKind.POST,
            url="https://www.instagram.com/p/P1/",
            initial_saved=True,
            current_saved=False,
            status=ItemStatus.UNSAVED_VERIFIED,
        ),
    )
    store.upsert_saved_item(
        run_id,
        SavedItemRecord(
            media_pk="pk2",
            code="R2",
            kind=MediaKind.REEL,
            url="https://www.instagram.com/reel/R2/",
            initial_saved=True,
            current_saved=True,
            status=ItemStatus.STILL_SAVED,
            error_reason="Still saved after read-only verification",
        ),
    )
    store.update_verification(
        run_id,
        VerificationReport(
            status=VerificationStatus.COMPLETED,
            verified_saved=CountBreakdown(total=1, posts=0, reels=1),
            scanned_posts=10,
            scanned_reels=5,
            discrepancy_urls=["https://www.instagram.com/reel/R2/"],
        ),
    )

    final_report = store.get_report(run_id)
    assert final_report is not None
    assert [i.media_pk for i in final_report.unsaved_items] == ["pk1"]
    assert [i.media_pk for i in final_report.remaining_items] == ["pk2"]
    assert final_report.initial_saved == CountBreakdown(total=2, posts=1, reels=1)
    assert final_report.current_saved == CountBreakdown(total=1, posts=0, reels=1)
    assert final_report.verification.status == VerificationStatus.COMPLETED
    assert final_report.verification.discrepancy_urls == ["https://www.instagram.com/reel/R2/"]


def test_list_reports_newest_first_with_limit_and_missing_run(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    r1 = store.create_run("user_one", SafetyPresetName.CONSERVATIVE, verify_after=True)
    r2 = store.create_run("user_two", SafetyPresetName.BALANCED, verify_after=False)
    r3 = store.create_run("user_three", SafetyPresetName.CONSERVATIVE, verify_after=True)

    reports = store.list_reports(limit=2)
    assert [r.run_id for r in reports] == [r3, r2]
    assert len(store.list_reports(limit=20)) == 3
    assert store.get_report("nonexistent") is None
    with pytest.raises(KeyError):
        store.get_checkpoint("nonexistent")


def test_recover_interrupted_runs_marks_stale_running_rows_resumable(tmp_path: Path):
    db = tmp_path / "runs.db"
    store = RunStore(db)

    stale_empty = store.create_run("user_empty", SafetyPresetName.CONSERVATIVE, verify_after=True)
    stale_partial = store.create_run("user_partial", SafetyPresetName.CONSERVATIVE, verify_after=True)
    store.upsert_saved_item(
        stale_partial,
        SavedItemRecord(
            media_pk="pk1",
            code="P1",
            kind=MediaKind.POST,
            url="https://www.instagram.com/p/P1/",
            initial_saved=True,
            current_saved=False,
            status=ItemStatus.UNSAVED_UNVERIFIED,
        ),
    )
    done_run = store.create_run("user_done", SafetyPresetName.BALANCED, verify_after=False)
    store.finalize_run(done_run, RunStatus.SUCCESS, RunPhase.COMPLETED, resumable=False)

    recovered = RunStore(db).recover_interrupted_runs()
    assert recovered == 2

    r_empty = store.get_report(stale_empty)
    assert r_empty is not None
    assert r_empty.status == RunStatus.FAILED
    assert r_empty.phase == RunPhase.ABORTED
    assert r_empty.resumable is True
    assert r_empty.verification.status == VerificationStatus.SKIPPED_ABORT
    assert r_empty.finished_at is not None

    r_partial = store.get_report(stale_partial)
    assert r_partial is not None
    assert r_partial.status == RunStatus.PARTIAL_SUCCESS
    assert r_partial.phase == RunPhase.ABORTED
    assert r_partial.resumable is True

    r_done = store.get_report(done_run)
    assert r_done is not None
    assert r_done.status == RunStatus.SUCCESS
    assert r_done.resumable is False


def test_recover_interrupted_runs_preserves_non_resumable_verify_and_completed_feeds(
    tmp_path: Path,
):
    db = tmp_path / "runs.db"
    store = RunStore(db)

    # Case 1: Run aborted with CHECKPOINT_REQUIRED (resumable=False) then crashed during verify-only.
    blocked_verify = store.create_run("blocked_user", SafetyPresetName.CONSERVATIVE, verify_after=True)
    store.finalize_run(
        blocked_verify,
        RunStatus.FAILED,
        RunPhase.ABORTED,
        AbortCode.CHECKPOINT_REQUIRED,
        "checkpoint",
        resumable=False,
    )
    store.update_progress(
        blocked_verify,
        status=RunStatus.RUNNING,
        phase=RunPhase.VERIFYING,
        abort_code=None,
        abort_reason=None,
        finished_at=None,
    )

    # Case 2: Feeds already finished (posts_done=1, reels_done=1) and crashed during verification.
    finished_feeds = store.create_run("done_feeds", SafetyPresetName.BALANCED, verify_after=False)
    store.update_progress(
        finished_feeds,
        status=RunStatus.RUNNING,
        phase=RunPhase.VERIFYING,
        posts_done=True,
        reels_done=True,
        resumable=False,
    )

    # Case 3: Interrupted during verify-only of an incomplete, resumable run keeps resumable=True.
    partial_verify = store.create_run("partial_verify", SafetyPresetName.CONSERVATIVE, verify_after=True)
    store.update_progress(
        partial_verify,
        status=RunStatus.RUNNING,
        phase=RunPhase.VERIFYING,
        posts_done=False,
        reels_done=False,
        resumable=True,
    )

    assert RunStore(db).recover_interrupted_runs() == 3

    r_blocked = store.get_report(blocked_verify)
    assert r_blocked is not None
    assert r_blocked.resumable is False
    assert r_blocked.phase == RunPhase.ABORTED

    r_feeds = store.get_report(finished_feeds)
    assert r_feeds is not None
    assert r_feeds.resumable is False

    r_partial = store.get_report(partial_verify)
    assert r_partial is not None
    assert r_partial.resumable is True


def test_saved_index_schema_has_no_cookie_columns_and_aggregates_top_authors(tmp_path: Path):
    db = tmp_path / "runs.db"
    store = RunStore(db)

    conn = sqlite3.connect(str(db))
    try:
        for table in ("saved_index_state", "saved_index_items", "saved_index_requests"):
            cols = {row[1].lower() for row in conn.execute(f"PRAGMA table_info({table})")}
            assert cols, f"table {table} must exist"
            assert not (cols & {"cookie", "cookies", "sessionid", "csrftoken"})
        idx_names = {
            row[1]
            for row in conn.execute("PRAGMA index_list(saved_index_items)").fetchall()
        }
        assert "idx_saved_index_items_author_kind" in idx_names
    finally:
        conn.close()

    state_a = store.get_or_create_saved_index_state("viewer_a", "alice")
    assert state_a.auto_enabled is True
    store.update_saved_index_state("viewer_a", total_saved_count=10)

    inserted = store.upsert_saved_index_items(
        "viewer_a",
        [
            SavedIndexItem(media_pk="1", code="C1", kind=MediaKind.POST, author_username="beta"),
            SavedIndexItem(media_pk="2", code="C2", kind=MediaKind.REEL, author_username="beta"),
            SavedIndexItem(media_pk="3", code="C3", kind=MediaKind.POST, author_username="alpha"),
            SavedIndexItem(media_pk="4", code="C4", kind=MediaKind.POST, author_username="alpha"),
            SavedIndexItem(media_pk="5", code="C5", kind=MediaKind.REEL, author_username="alpha"),
            SavedIndexItem(media_pk="5", code="C5", kind=MediaKind.REEL, author_username="alpha"),
        ],
    )
    assert inserted == 5
    assert store.get_saved_index_known_pks("viewer_a", ["1", "5", "999"]) == {"1", "5"}

    store.get_or_create_saved_index_state("viewer_b", "bob")
    store.upsert_saved_index_items(
        "viewer_b",
        [SavedIndexItem(media_pk="99", code="B99", kind=MediaKind.POST, author_username="other")],
    )

    summary_a = store.get_saved_index_summary("viewer_a", running=False, top_limit=10)
    assert summary_a.viewer_user_id == "viewer_a"
    assert summary_a.viewer_username == "alice"
    assert summary_a.total_saved_count == 10
    assert summary_a.indexed_count == 5
    assert summary_a.indexed_posts == 3
    assert summary_a.indexed_reels == 2
    assert summary_a.coverage_percent == 50.0
    assert summary_a.top_authors == [
        SavedAuthorStat(username="alpha", total=3, posts=2, reels=1),
        SavedAuthorStat(username="beta", total=2, posts=1, reels=1),
    ]

    summary_b = store.get_saved_index_summary("viewer_b")
    assert summary_b.indexed_count == 1
    assert [a.username for a in summary_b.top_authors] == ["other"]
    assert store.get_latest_saved_index_viewer_id() in {"viewer_a", "viewer_b"}


def test_every_unsaved_item_lowers_the_total_which_never_goes_below_zero(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    store.get_or_create_saved_index_state("viewer_1", "user1")
    store.update_saved_index_state("viewer_1", total_saved_count=2)
    store.upsert_saved_index_items(
        "viewer_1",
        [SavedIndexItem(media_pk="p1", code="P1", kind=MediaKind.POST, author_username="creator")],
    )

    # The background index may not have reached this post yet, but it is no longer saved.
    assert store.remove_saved_index_item("viewer_1", "not_indexed_pk") is False
    assert store.get_saved_index_summary("viewer_1").total_saved_count == 1

    assert store.remove_saved_index_item("viewer_1", "p1") is True
    summary = store.get_saved_index_summary("viewer_1")
    assert summary.indexed_count == 0
    assert summary.total_saved_count == 0
    assert summary.top_authors == []

    assert store.remove_saved_index_item("viewer_1", "p2") is False
    assert store.get_saved_index_summary("viewer_1").total_saved_count == 0


def test_saved_index_requests_24h_rolling_window_and_48h_prune(tmp_path: Path):
    db = tmp_path / "runs.db"
    store = RunStore(db)
    store.get_or_create_saved_index_state("viewer_1", "user1")

    now = datetime(2026, 12, 21, 18, 0, 0, tzinfo=timezone.utc)
    store.record_saved_index_request(
        "viewer_1", "tail", now_iso=(now - timedelta(hours=49)).isoformat()
    )
    store.record_saved_index_request(
        "viewer_1", "tail", now_iso=(now - timedelta(hours=25)).isoformat()
    )
    store.record_saved_index_request(
        "viewer_1", "head", now_iso=(now - timedelta(hours=2)).isoformat()
    )
    store.record_saved_index_request("viewer_1", "tail", now_iso=now.isoformat())

    summary = store.get_saved_index_summary("viewer_1", now_iso=now.isoformat())
    assert summary.requests_last_24h == 2
    last_head = store.get_last_saved_index_request_at("viewer_1", "head")
    assert last_head == (now - timedelta(hours=2)).isoformat()
    assert store.get_last_saved_index_request_at("viewer_2", "head") is None

    conn = sqlite3.connect(str(db))
    try:
        remaining_rows = conn.execute("SELECT COUNT(*) FROM saved_index_requests").fetchone()[0]
    finally:
        conn.close()
    assert remaining_rows == 3  # -49h row pruned on last record call


def test_runs_table_from_older_version_gains_viewer_user_id(tmp_path: Path) -> None:
    db = tmp_path / "runs.db"
    old_run = RunStore(db).create_run("old", SafetyPresetName.CONSERVATIVE, verify_after=True)
    with sqlite3.connect(db) as conn:
        conn.execute("ALTER TABLE runs DROP COLUMN viewer_user_id")

    store = RunStore(db)
    new_run = store.create_run(
        "new", SafetyPresetName.CONSERVATIVE, verify_after=True, viewer_user_id="42"
    )

    assert store.get_checkpoint(old_run).viewer_user_id is None
    assert store.get_checkpoint(new_run).viewer_user_id == "42"


def test_scan_request_times_keep_only_the_last_hour(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    now = 1_000_000.0
    store.record_scan_request(now - 3601.0, True)
    store.record_scan_request(now - 3599.0, True)
    store.record_scan_request(now - 10.0, False)

    assert store.get_scan_request_times(now) == [(now - 3599.0, True), (now - 10.0, False)]
    # After the system clock is set back, "future" times must not cause a pause of many hours.
    assert store.get_scan_request_times(now - 86_400.0) == []


def test_startup_drops_seen_media_of_runs_that_cannot_be_resumed(tmp_path: Path) -> None:
    store = RunStore(tmp_path / "runs.db")
    finished, resumable, crashed = (
        store.create_run(name, SafetyPresetName.CONSERVATIVE, verify_after=False)
        for name in ("finished", "resumable", "crashed")
    )
    for run_id in (finished, resumable, crashed):
        store.record_seen_media_batch(run_id, [("pk1", MediaKind.POST)])
    store.finalize_run(finished, RunStatus.SUCCESS, RunPhase.COMPLETED)
    store.finalize_run(resumable, RunStatus.FAILED, RunPhase.ABORTED, resumable=True)

    store.recover_interrupted_runs()
    store.recover_interrupted_runs()  # also when no run was interrupted

    assert store.get_seen_pks(finished) == set()
    assert store.get_seen_pks(resumable) == {"pk1"}
    assert store.get_seen_pks(crashed) == {"pk1"}


def test_scan_pause_grows_with_each_limit_of_one_account_and_survives_a_restart(
    tmp_path: Path,
) -> None:
    db = tmp_path / "runs.db"
    now = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)

    def pause_after_a_limit() -> timedelta:
        RunStore(db).pause_account("42", AbortCode.RATE_LIMITED, now)
        reopened = RunStore(db)
        assert reopened.get_scan_pause("43", now) is None
        pause = reopened.get_scan_pause("42", now)
        assert pause is not None and not pause.blocked
        return pause.end - now

    for hours in (1, 3, 12, 24, 24):
        pause = pause_after_a_limit()
        assert pause == timedelta(hours=hours)
        now += pause / 2
        assert pause_after_a_limit() == pause / 2
        now += pause / 2
        assert RunStore(db).get_scan_pause("42", now) is None

    now += timedelta(days=7)
    RunStore(db).record_limit_wait("42", now + timedelta(minutes=2))
    assert RunStore(db).get_scan_pause("42", now) == (now + timedelta(minutes=2), False)
    assert pause_after_a_limit() == timedelta(hours=1)


@pytest.mark.parametrize(
    "code",
    [
        AbortCode.CHECKPOINT_REQUIRED,
        AbortCode.CHALLENGE_REQUIRED,
        AbortCode.SENTRY_BLOCK,
        AbortCode.FEEDBACK_REQUIRED,
    ],
)
def test_a_block_pauses_the_account_for_a_day_also_during_a_shorter_pause(
    tmp_path: Path, code: AbortCode
) -> None:
    store = RunStore(tmp_path / "runs.db")
    now = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
    day = timedelta(hours=24)
    store.pause_account("42", AbortCode.RATE_LIMITED, now)
    now += timedelta(minutes=30)
    store.pause_account("42", code, now)
    assert store.get_scan_pause("42", now) == (now + day, True)

    now += day
    store.record_limit_wait("42", now + timedelta(minutes=2))
    assert store.get_scan_pause("42", now) == (now + timedelta(minutes=2), False)

    now += timedelta(days=6)
    store.pause_account("42", AbortCode.RATE_LIMITED, now)
    assert store.get_scan_pause("42", now) == (now + day, False)


@pytest.mark.parametrize("code", [AbortCode.SESSION_EXPIRED, AbortCode.LOGIN_REDIRECT])
def test_an_expired_sign_in_does_not_pause_the_account(tmp_path: Path, code: AbortCode) -> None:
    store = RunStore(tmp_path / "runs.db")
    now = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
    store.pause_account("42", code, now)
    assert store.get_scan_pause("42", now) is None
