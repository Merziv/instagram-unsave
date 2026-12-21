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
    SavedItemRecord,
    VerificationReport,
    VerificationStatus,
)
from backend.app.run_store import RunStore


def test_persists_checkpoints_dedups_seen_pks_and_builds_grouped_report(tmp_path: Path):
    db = tmp_path / "runs.db"
    store = RunStore(db)
    run_id = store.create_run("creator", SafetyPresetName.CONSERVATIVE, verify_after=True)
    assert store.record_seen_media(run_id, "pk1", MediaKind.POST) is True
    assert store.record_seen_media(run_id, "pk1", MediaKind.REEL) is False  # deduplicated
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

    # Reopen from disk to prove durability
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

    # Omitting cursors leaves them untouched
    store.update_progress(run_id, scanned_posts=33)
    cp = store.get_checkpoint(run_id)
    assert cp.posts_cursor == "p_cur_1"
    assert cp.reels_cursor == "r_cur_1"

    # Passing None explicitly clears only that cursor
    store.update_progress(run_id, posts_cursor=None, posts_done=True)
    cp = store.get_checkpoint(run_id)
    assert cp.posts_cursor is None
    assert cp.posts_done is True
    assert cp.reels_cursor == "r_cur_1"


def test_verification_completed_drives_current_saved_and_upsert_moves_item_group(tmp_path: Path):
    store = RunStore(tmp_path / "runs.db")
    run_id = store.create_run("creator", SafetyPresetName.CONSERVATIVE, verify_after=True)

    # Initially optimistically marked unsaved (green)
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
