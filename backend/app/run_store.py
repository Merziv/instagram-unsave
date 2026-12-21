"""SQLite persistence for resumable scan runs, pagination cursors, and reports."""

from __future__ import annotations

import sqlite3
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from backend.app.models import (
    AbortCode,
    CountBreakdown,
    ItemStatus,
    MediaKind,
    RunPhase,
    RunReport,
    RunStatus,
    SafetyPresetName,
    SavedItemRecord,
    VerificationReport,
    VerificationStatus,
    utc_now_iso,
)

_UNSET = object()

_GREEN_STATUSES = frozenset({ItemStatus.UNSAVED_VERIFIED, ItemStatus.UNSAVED_UNVERIFIED})
_RED_STATUSES = frozenset(
    {
        ItemStatus.STILL_SAVED,
        ItemStatus.UNSAVE_FAILED,
        ItemStatus.DETECTED_NOT_ATTEMPTED,
    }
)


def _count_breakdown(items: list[SavedItemRecord]) -> CountBreakdown:
    posts = sum(1 for item in items if item.kind == MediaKind.POST)
    reels = sum(1 for item in items if item.kind == MediaKind.REEL)
    return CountBreakdown(total=posts + reels, posts=posts, reels=reels)


@dataclass
class RunCheckpoint:
    run_id: str
    target_username: str
    target_user_id: str | None
    posts_cursor: str | None
    reels_cursor: str | None
    posts_done: bool
    reels_done: bool
    verify_after: bool
    safety_preset: SafetyPresetName


class RunStore:
    """Thread-safe SQLite WAL store for scan checkpoints and reports (never stores cookies)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA foreign_keys = ON;")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    target_username TEXT NOT NULL,
                    target_user_id TEXT,
                    status TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    safety_preset TEXT NOT NULL,
                    verify_after INTEGER NOT NULL,
                    posts_cursor TEXT,
                    reels_cursor TEXT,
                    posts_done INTEGER NOT NULL DEFAULT 0,
                    reels_done INTEGER NOT NULL DEFAULT 0,
                    scanned_posts INTEGER NOT NULL DEFAULT 0,
                    scanned_reels INTEGER NOT NULL DEFAULT 0,
                    verification_json TEXT NOT NULL,
                    abort_code TEXT,
                    abort_reason TEXT,
                    resumable INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT
                );

                CREATE TABLE IF NOT EXISTS seen_media (
                    run_id TEXT NOT NULL,
                    media_pk TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    PRIMARY KEY (run_id, media_pk),
                    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS saved_items (
                    run_id TEXT NOT NULL,
                    media_pk TEXT NOT NULL,
                    code TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    url TEXT NOT NULL,
                    initial_saved INTEGER NOT NULL,
                    current_saved INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    error_reason TEXT,
                    PRIMARY KEY (run_id, media_pk),
                    FOREIGN KEY (run_id) REFERENCES runs(run_id) ON DELETE CASCADE
                );
                """
            )

    def create_run(
        self,
        target_username: str,
        safety_preset: SafetyPresetName,
        verify_after: bool,
    ) -> str:
        run_id = uuid.uuid4().hex
        now = utc_now_iso()
        initial_verification = VerificationReport().model_dump_json()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id,
                    target_username,
                    status,
                    phase,
                    safety_preset,
                    verify_after,
                    verification_json,
                    created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    target_username,
                    RunStatus.RUNNING.value,
                    RunPhase.INITIALIZING.value,
                    safety_preset.value,
                    1 if verify_after else 0,
                    initial_verification,
                    now,
                    now,
                ),
            )
        return run_id

    def update_progress(
        self,
        run_id: str,
        *,
        phase: RunPhase | None = None,
        target_user_id: str | None = None,
        posts_cursor: str | None | object = _UNSET,
        reels_cursor: str | None | object = _UNSET,
        posts_done: bool | None = None,
        reels_done: bool | None = None,
        scanned_posts: int | None = None,
        scanned_reels: int | None = None,
        status: RunStatus | None = None,
        abort_code: AbortCode | None | object = _UNSET,
        abort_reason: str | None | object = _UNSET,
        resumable: bool | None = None,
        finished_at: str | None | object = _UNSET,
    ) -> None:
        assignments: list[str] = []
        values: list[object] = []

        if phase is not None:
            assignments.append("phase = ?")
            values.append(phase.value)
        if status is not None:
            assignments.append("status = ?")
            values.append(status.value)
        if target_user_id is not None:
            assignments.append("target_user_id = ?")
            values.append(target_user_id)
        if posts_cursor is not _UNSET:
            assignments.append("posts_cursor = ?")
            values.append(posts_cursor)
        if reels_cursor is not _UNSET:
            assignments.append("reels_cursor = ?")
            values.append(reels_cursor)
        if posts_done is not None:
            assignments.append("posts_done = ?")
            values.append(1 if posts_done else 0)
        if reels_done is not None:
            assignments.append("reels_done = ?")
            values.append(1 if reels_done else 0)
        if scanned_posts is not None:
            assignments.append("scanned_posts = ?")
            values.append(scanned_posts)
        if scanned_reels is not None:
            assignments.append("scanned_reels = ?")
            values.append(scanned_reels)
        if abort_code is not _UNSET:
            assignments.append("abort_code = ?")
            values.append(abort_code.value if isinstance(abort_code, AbortCode) else abort_code)
        if abort_reason is not _UNSET:
            assignments.append("abort_reason = ?")
            values.append(abort_reason)
        if resumable is not None:
            assignments.append("resumable = ?")
            values.append(1 if resumable else 0)
        if finished_at is not _UNSET:
            assignments.append("finished_at = ?")
            values.append(finished_at)

        assignments.append("updated_at = ?")
        values.append(utc_now_iso())
        values.append(run_id)

        sql = f"UPDATE runs SET {', '.join(assignments)} WHERE run_id = ?"
        with self._connect() as conn:
            cur = conn.execute(sql, values)
            if cur.rowcount == 0:
                raise KeyError(f"Run '{run_id}' not found.")

    def record_seen_media(self, run_id: str, media_pk: str, kind: MediaKind) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO seen_media (run_id, media_pk, kind) VALUES (?, ?, ?)",
                (run_id, media_pk, kind.value),
            )
            return cur.rowcount > 0

    def record_seen_media_batch(
        self, run_id: str, items: Sequence[tuple[str, MediaKind]]
    ) -> int:
        if not items:
            return 0
        with self._connect() as conn:
            before = conn.total_changes
            conn.executemany(
                "INSERT OR IGNORE INTO seen_media (run_id, media_pk, kind) VALUES (?, ?, ?)",
                [(run_id, media_pk, kind.value) for media_pk, kind in items],
            )
            return conn.total_changes - before

    def get_seen_pks(self, run_id: str) -> set[str]:
        with self._connect() as conn:
            seen_rows = conn.execute(
                "SELECT media_pk FROM seen_media WHERE run_id = ?", (run_id,)
            ).fetchall()
        return {r["media_pk"] for r in seen_rows}

    def upsert_saved_item(self, run_id: str, item: SavedItemRecord) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO saved_items (
                    run_id,
                    media_pk,
                    code,
                    kind,
                    url,
                    initial_saved,
                    current_saved,
                    status,
                    error_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, media_pk) DO UPDATE SET
                    code = excluded.code,
                    kind = excluded.kind,
                    url = excluded.url,
                    initial_saved = excluded.initial_saved,
                    current_saved = excluded.current_saved,
                    status = excluded.status,
                    error_reason = excluded.error_reason
                """,
                (
                    run_id,
                    item.media_pk,
                    item.code,
                    item.kind.value,
                    item.url,
                    1 if item.initial_saved else 0,
                    1 if item.current_saved else 0,
                    item.status.value,
                    item.error_reason,
                ),
            )

    def update_verification(self, run_id: str, verification: VerificationReport) -> None:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE runs SET verification_json = ?, updated_at = ? WHERE run_id = ?",
                (verification.model_dump_json(), utc_now_iso(), run_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Run '{run_id}' not found.")

    def finalize_run(
        self,
        run_id: str,
        status: RunStatus,
        phase: RunPhase,
        abort_code: AbortCode | None = None,
        abort_reason: str | None = None,
        resumable: bool = False,
    ) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE runs
                SET status = ?,
                    phase = ?,
                    abort_code = ?,
                    abort_reason = ?,
                    resumable = ?,
                    updated_at = ?,
                    finished_at = ?
                WHERE run_id = ?
                """,
                (
                    status.value,
                    phase.value,
                    abort_code.value if abort_code is not None else None,
                    abort_reason,
                    1 if resumable else 0,
                    now,
                    now,
                    run_id,
                ),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Run '{run_id}' not found.")

    def recover_interrupted_runs(self) -> int:
        """Mark stale 'running' rows from a prior crash/forced exit as aborted and resumable."""
        now = utc_now_iso()
        reason = (
            "Operacja została przerwana przez zamknięcie lub restart aplikacji. "
            "Możesz wznowić ją od ostatniego punktu zatrzymania."
        )
        green_values = tuple(s.value for s in _GREEN_STATUSES)
        with self._connect() as conn:
            stale_rows = conn.execute(
                "SELECT run_id, verification_json FROM runs WHERE status = ?",
                (RunStatus.RUNNING.value,),
            ).fetchall()
            if not stale_rows:
                return 0
            for row in stale_rows:
                rid = row["run_id"]
                has_unsaved = (
                    conn.execute(
                        "SELECT 1 FROM saved_items WHERE run_id = ? AND status IN (?, ?) LIMIT 1",
                        (rid, green_values[0], green_values[1]),
                    ).fetchone()
                    is not None
                )
                recovered_status = (
                    RunStatus.PARTIAL_SUCCESS if has_unsaved else RunStatus.FAILED
                )
                verification = VerificationReport.model_validate_json(
                    row["verification_json"]
                )
                if verification.status == VerificationStatus.PENDING:
                    verification = VerificationReport(
                        status=VerificationStatus.SKIPPED_ABORT
                    )
                conn.execute(
                    """
                    UPDATE runs
                    SET status = ?,
                        phase = ?,
                        abort_code = ?,
                        abort_reason = ?,
                        resumable = 1,
                        verification_json = ?,
                        updated_at = ?,
                        finished_at = ?
                    WHERE run_id = ?
                    """,
                    (
                        recovered_status.value,
                        RunPhase.ABORTED.value,
                        AbortCode.NETWORK_ERROR.value,
                        reason,
                        verification.model_dump_json(),
                        now,
                        now,
                        rid,
                    ),
                )
        return len(stale_rows)

    def get_checkpoint(self, run_id: str) -> RunCheckpoint:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"Run '{run_id}' not found.")

        return RunCheckpoint(
            run_id=row["run_id"],
            target_username=row["target_username"],
            target_user_id=row["target_user_id"],
            posts_cursor=row["posts_cursor"],
            reels_cursor=row["reels_cursor"],
            posts_done=bool(row["posts_done"]),
            reels_done=bool(row["reels_done"]),
            verify_after=bool(row["verify_after"]),
            safety_preset=SafetyPresetName(row["safety_preset"]),
        )

    def _build_report(
        self, run_row: sqlite3.Row, item_rows: list[sqlite3.Row]
    ) -> RunReport:
        saved_items = [
            SavedItemRecord(
                media_pk=r["media_pk"],
                code=r["code"],
                kind=MediaKind(r["kind"]),
                url=r["url"],
                initial_saved=bool(r["initial_saved"]),
                current_saved=bool(r["current_saved"]),
                status=ItemStatus(r["status"]),
                error_reason=r["error_reason"],
            )
            for r in item_rows
        ]

        unsaved_items = [item for item in saved_items if item.status in _GREEN_STATUSES]
        remaining_items = [item for item in saved_items if item.status in _RED_STATUSES]

        initial_saved = _count_breakdown([item for item in saved_items if item.initial_saved])
        verification = VerificationReport.model_validate_json(run_row["verification_json"])

        if (
            verification.status == VerificationStatus.COMPLETED
            and verification.verified_saved is not None
        ):
            current_saved = verification.verified_saved
        else:
            current_saved = _count_breakdown(
                [item for item in saved_items if item.current_saved]
            )

        abort_code_raw = run_row["abort_code"]
        return RunReport(
            run_id=run_row["run_id"],
            target_username=run_row["target_username"],
            target_user_id=run_row["target_user_id"],
            status=RunStatus(run_row["status"]),
            phase=RunPhase(run_row["phase"]),
            safety_preset=SafetyPresetName(run_row["safety_preset"]),
            verify_after=bool(run_row["verify_after"]),
            scanned_posts=int(run_row["scanned_posts"]),
            scanned_reels=int(run_row["scanned_reels"]),
            initial_saved=initial_saved,
            current_saved=current_saved,
            unsaved_items=unsaved_items,
            remaining_items=remaining_items,
            verification=verification,
            abort_code=AbortCode(abort_code_raw) if abort_code_raw else None,
            abort_reason=run_row["abort_reason"],
            resumable=bool(run_row["resumable"]),
            created_at=run_row["created_at"],
            updated_at=run_row["updated_at"],
            finished_at=run_row["finished_at"],
        )

    def get_report(self, run_id: str) -> RunReport | None:
        with self._connect() as conn:
            run_row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if run_row is None:
                return None
            item_rows = conn.execute(
                "SELECT * FROM saved_items WHERE run_id = ? ORDER BY rowid ASC",
                (run_id,),
            ).fetchall()
        return self._build_report(run_row, item_rows)

    def list_reports(self, limit: int = 20) -> list[RunReport]:
        with self._connect() as conn:
            run_rows = conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
            if not run_rows:
                return []
            run_ids = [row["run_id"] for row in run_rows]
            placeholders = ", ".join("?" for _ in run_ids)
            all_item_rows = conn.execute(
                f"SELECT * FROM saved_items WHERE run_id IN ({placeholders}) ORDER BY rowid ASC",
                run_ids,
            ).fetchall()

        items_by_run: dict[str, list[sqlite3.Row]] = {}
        for item_row in all_item_rows:
            items_by_run.setdefault(item_row["run_id"], []).append(item_row)

        return [
            self._build_report(run_row, items_by_run.get(run_row["run_id"], []))
            for run_row in run_rows
        ]
