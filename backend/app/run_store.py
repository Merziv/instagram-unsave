"""SQLite persistence for resumable scan runs, pagination cursors, and reports."""

from __future__ import annotations

import sqlite3
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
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
    SavedAuthorStat,
    SavedIndexItem,
    SavedIndexSummary,
    SavedItemRecord,
    VerificationReport,
    VerificationStatus,
    parse_utc_iso,
    utc_now_iso,
)
from backend.app.rate_limiter import WINDOW_SECONDS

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
    viewer_user_id: str | None = None


@dataclass
class SavedIndexStateRow:
    viewer_user_id: str
    viewer_username: str | None
    total_saved_count: int | None
    auto_enabled: bool
    head_gap_cursor: str | None
    tail_cursor: str | None
    tail_complete: bool
    last_batch_at: str | None
    cooldown_until: str | None
    last_error: str | None
    updated_at: str


def _resolve_utc_now(ts: str | None) -> datetime:
    return parse_utc_iso(ts) or datetime.now(timezone.utc)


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
                    finished_at TEXT,
                    viewer_user_id TEXT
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

                CREATE TABLE IF NOT EXISTS saved_index_state (
                    viewer_user_id TEXT PRIMARY KEY,
                    viewer_username TEXT,
                    total_saved_count INTEGER,
                    auto_enabled INTEGER NOT NULL DEFAULT 1,
                    head_gap_cursor TEXT,
                    tail_cursor TEXT,
                    tail_complete INTEGER NOT NULL DEFAULT 0,
                    last_batch_at TEXT,
                    cooldown_until TEXT,
                    last_error TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS saved_index_items (
                    viewer_user_id TEXT NOT NULL,
                    media_pk TEXT NOT NULL,
                    code TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    author_username TEXT NOT NULL,
                    author_user_id TEXT,
                    discovered_at TEXT NOT NULL,
                    PRIMARY KEY (viewer_user_id, media_pk)
                );

                DROP INDEX IF EXISTS idx_saved_index_items_author;

                CREATE INDEX IF NOT EXISTS idx_saved_index_items_author_kind
                    ON saved_index_items(viewer_user_id, author_username, kind);

                CREATE TABLE IF NOT EXISTS saved_index_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    viewer_user_id TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    endpoint TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_saved_index_requests_viewer_time
                    ON saved_index_requests(viewer_user_id, requested_at);

                CREATE TABLE IF NOT EXISTS scan_requests (
                    requested_at REAL NOT NULL,
                    is_write INTEGER NOT NULL
                );
                """
            )
            state_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(saved_index_state)").fetchall()
            }
            if "head_gap_cursor" not in state_cols:
                conn.execute(
                    "ALTER TABLE saved_index_state ADD COLUMN head_gap_cursor TEXT"
                )
            run_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(runs)").fetchall()
            }
            if "viewer_user_id" not in run_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN viewer_user_id TEXT")

    def create_run(
        self,
        target_username: str,
        safety_preset: SafetyPresetName,
        verify_after: bool,
        viewer_user_id: str | None = None,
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
                    updated_at,
                    viewer_user_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    viewer_user_id or None,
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
        """Mark stale 'running' rows from a prior crash/forced exit as aborted."""
        now = utc_now_iso()
        green_values = tuple(s.value for s in _GREEN_STATUSES)
        with self._connect() as conn:
            stale_rows = conn.execute(
                """
                SELECT run_id, phase, posts_done, reels_done, resumable, verification_json
                FROM runs
                WHERE status = ?
                """,
                (RunStatus.RUNNING.value,),
            ).fetchall()
            for row in stale_rows:
                rid = row["run_id"]
                posts_done = bool(row["posts_done"])
                reels_done = bool(row["reels_done"])
                if posts_done and reels_done:
                    recovered_resumable = False
                elif row["phase"] == RunPhase.VERIFYING.value:
                    recovered_resumable = bool(row["resumable"])
                else:
                    recovered_resumable = True

                if recovered_resumable:
                    reason = (
                        "Operacja została przerwana przez zamknięcie lub restart aplikacji. "
                        "Możesz wznowić ją od ostatniego punktu zatrzymania."
                    )
                elif row["phase"] == RunPhase.VERIFYING.value:
                    reason = (
                        "Weryfikacja read-only została przerwana przez zamknięcie lub restart aplikacji. "
                        "Możesz uruchomić ponowną weryfikację read-only."
                    )
                else:
                    reason = "Operacja została przerwana przez zamknięcie lub restart aplikacji."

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
                        resumable = ?,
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
                        1 if recovered_resumable else 0,
                        verification.model_dump_json(),
                        now,
                        now,
                        rid,
                    ),
                )
            # Only a resumed scan reads this list, so other runs do not need it.
            conn.execute(
                "DELETE FROM seen_media WHERE run_id IN (SELECT run_id FROM runs WHERE resumable = 0)"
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
            viewer_user_id=row["viewer_user_id"],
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

        current_saved = _count_breakdown([item for item in saved_items if item.current_saved])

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

    @staticmethod
    def _row_to_saved_index_state(row: sqlite3.Row) -> SavedIndexStateRow:
        return SavedIndexStateRow(
            viewer_user_id=row["viewer_user_id"],
            viewer_username=row["viewer_username"],
            total_saved_count=(
                int(row["total_saved_count"])
                if row["total_saved_count"] is not None
                else None
            ),
            auto_enabled=bool(row["auto_enabled"]),
            head_gap_cursor=row["head_gap_cursor"],
            tail_cursor=row["tail_cursor"],
            tail_complete=bool(row["tail_complete"]),
            last_batch_at=row["last_batch_at"],
            cooldown_until=row["cooldown_until"],
            last_error=row["last_error"],
            updated_at=row["updated_at"],
        )

    def get_or_create_saved_index_state(
        self,
        viewer_user_id: str,
        viewer_username: str | None = None,
    ) -> SavedIndexStateRow:
        now = utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM saved_index_state WHERE viewer_user_id = ?",
                (viewer_user_id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO saved_index_state (
                        viewer_user_id,
                        viewer_username,
                        auto_enabled,
                        updated_at
                    ) VALUES (?, ?, 1, ?)
                    """,
                    (viewer_user_id, viewer_username, now),
                )
                row = conn.execute(
                    "SELECT * FROM saved_index_state WHERE viewer_user_id = ?",
                    (viewer_user_id,),
                ).fetchone()
            elif viewer_username and row["viewer_username"] != viewer_username:
                conn.execute(
                    """
                    UPDATE saved_index_state
                    SET viewer_username = ?, updated_at = ?
                    WHERE viewer_user_id = ?
                    """,
                    (viewer_username, now, viewer_user_id),
                )
                row = conn.execute(
                    "SELECT * FROM saved_index_state WHERE viewer_user_id = ?",
                    (viewer_user_id,),
                ).fetchone()
            assert row is not None
            return self._row_to_saved_index_state(row)

    def update_saved_index_state(
        self,
        viewer_user_id: str,
        *,
        viewer_username: str | None | object = _UNSET,
        total_saved_count: int | None | object = _UNSET,
        auto_enabled: bool | object = _UNSET,
        head_gap_cursor: str | None | object = _UNSET,
        tail_cursor: str | None | object = _UNSET,
        tail_complete: bool | object = _UNSET,
        last_batch_at: str | None | object = _UNSET,
        cooldown_until: str | None | object = _UNSET,
        last_error: str | None | object = _UNSET,
    ) -> None:
        now = utc_now_iso()
        assignments: list[str] = []
        values: list[object] = []

        if viewer_username is not _UNSET:
            assignments.append("viewer_username = ?")
            values.append(viewer_username)
        if total_saved_count is not _UNSET:
            assignments.append("total_saved_count = ?")
            values.append(total_saved_count)
        if auto_enabled is not _UNSET:
            assignments.append("auto_enabled = ?")
            values.append(1 if auto_enabled else 0)
        if head_gap_cursor is not _UNSET:
            assignments.append("head_gap_cursor = ?")
            values.append(head_gap_cursor)
        if tail_cursor is not _UNSET:
            assignments.append("tail_cursor = ?")
            values.append(tail_cursor)
        if tail_complete is not _UNSET:
            assignments.append("tail_complete = ?")
            values.append(1 if tail_complete else 0)
        if last_batch_at is not _UNSET:
            assignments.append("last_batch_at = ?")
            values.append(last_batch_at)
        if cooldown_until is not _UNSET:
            assignments.append("cooldown_until = ?")
            values.append(cooldown_until)
        if last_error is not _UNSET:
            assignments.append("last_error = ?")
            values.append(last_error)

        assignments.append("updated_at = ?")
        values.append(now)
        values.append(viewer_user_id)

        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO saved_index_state (
                    viewer_user_id, auto_enabled, updated_at
                ) VALUES (?, 1, ?)
                """,
                (viewer_user_id, now),
            )
            conn.execute(
                f"UPDATE saved_index_state SET {', '.join(assignments)} WHERE viewer_user_id = ?",
                values,
            )

    def get_saved_index_known_pks(
        self,
        viewer_user_id: str,
        candidate_pks: Sequence[str],
    ) -> set[str]:
        unique_pks = list(dict.fromkeys(str(pk) for pk in candidate_pks if pk))
        if not unique_pks:
            return set()
        placeholders = ", ".join("?" for _ in unique_pks)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT media_pk
                FROM saved_index_items
                WHERE viewer_user_id = ? AND media_pk IN ({placeholders})
                """,
                [viewer_user_id, *unique_pks],
            ).fetchall()
        return {str(row["media_pk"]) for row in rows}

    def upsert_saved_index_items(
        self,
        viewer_user_id: str,
        items: Sequence[SavedIndexItem],
    ) -> int:
        if not items:
            return 0
        now = utc_now_iso()
        inserted = 0
        with self._connect() as conn:
            for item in items:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO saved_index_items (
                        viewer_user_id,
                        media_pk,
                        code,
                        kind,
                        author_username,
                        author_user_id,
                        discovered_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        viewer_user_id,
                        item.media_pk,
                        item.code,
                        item.kind.value,
                        item.author_username,
                        item.author_user_id,
                        now,
                    ),
                )
                if cur.rowcount > 0:
                    inserted += 1
        return inserted

    def remove_saved_index_item(
        self,
        viewer_user_id: str,
        media_pk: str,
    ) -> bool:
        """Drop an unsaved post from the index; True if it was indexed. The total always drops."""
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM saved_index_items
                WHERE viewer_user_id = ? AND media_pk = ?
                """,
                (viewer_user_id, media_pk),
            )
            removed = cur.rowcount > 0
            conn.execute(
                """
                UPDATE saved_index_state
                SET total_saved_count = total_saved_count - 1,
                    updated_at = ?
                WHERE viewer_user_id = ? AND total_saved_count > 0
                """,
                (now, viewer_user_id),
            )
        return removed

    def record_scan_request(self, requested_at: float, is_write: bool) -> None:
        """Persist one request time (Unix seconds) and drop times outside the hourly window."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO scan_requests (requested_at, is_write) VALUES (?, ?)",
                (requested_at, int(is_write)),
            )
            conn.execute(
                "DELETE FROM scan_requests WHERE requested_at NOT BETWEEN ? AND ?",
                (requested_at - WINDOW_SECONDS, requested_at),
            )

    def get_scan_request_times(self, now: float) -> list[tuple[float, bool]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT requested_at, is_write
                FROM scan_requests
                WHERE requested_at BETWEEN ? AND ?
                ORDER BY requested_at
                """,
                (now - WINDOW_SECONDS, now),
            ).fetchall()
        return [(row["requested_at"], bool(row["is_write"])) for row in rows]

    def record_saved_index_request(
        self,
        viewer_user_id: str,
        endpoint: str,
        *,
        now_iso: str | None = None,
    ) -> None:
        now_dt = _resolve_utc_now(now_iso)
        cutoff_48h = (now_dt - timedelta(hours=48)).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO saved_index_requests (viewer_user_id, requested_at, endpoint)
                VALUES (?, ?, ?)
                """,
                (viewer_user_id, now_dt.isoformat(), endpoint),
            )
            conn.execute(
                "DELETE FROM saved_index_requests WHERE requested_at < ?",
                (cutoff_48h,),
            )

    def count_saved_index_requests_24h(
        self,
        viewer_user_id: str,
        *,
        now_iso: str | None = None,
    ) -> int:
        now_dt = _resolve_utc_now(now_iso)
        cutoff_24h = (now_dt - timedelta(hours=24)).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM saved_index_requests
                WHERE viewer_user_id = ? AND requested_at >= ?
                """,
                (viewer_user_id, cutoff_24h),
            ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def get_latest_saved_index_viewer_id(self) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT viewer_user_id
                FROM saved_index_state
                ORDER BY updated_at DESC, rowid DESC
                LIMIT 1
                """
            ).fetchone()
        return str(row["viewer_user_id"]) if row is not None else None

    def get_saved_index_summary(
        self,
        viewer_user_id: str,
        *,
        running: bool = False,
        daily_limit: int = 30,
        top_limit: int = 15,
        now_iso: str | None = None,
    ) -> SavedIndexSummary:
        now_dt = _resolve_utc_now(now_iso)
        cutoff_24h = (now_dt - timedelta(hours=24)).isoformat()
        with self._connect() as conn:
            state_row = conn.execute(
                "SELECT * FROM saved_index_state WHERE viewer_user_id = ?",
                (viewer_user_id,),
            ).fetchone()
            counts_row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_cnt,
                    SUM(CASE WHEN kind = 'post' THEN 1 ELSE 0 END) AS posts_cnt,
                    SUM(CASE WHEN kind = 'reel' THEN 1 ELSE 0 END) AS reels_cnt
                FROM saved_index_items
                WHERE viewer_user_id = ?
                """,
                (viewer_user_id,),
            ).fetchone()
            author_rows = conn.execute(
                """
                SELECT
                    author_username,
                    COUNT(*) AS total_cnt,
                    SUM(CASE WHEN kind = 'post' THEN 1 ELSE 0 END) AS posts_cnt,
                    SUM(CASE WHEN kind = 'reel' THEN 1 ELSE 0 END) AS reels_cnt
                FROM saved_index_items
                WHERE viewer_user_id = ?
                GROUP BY author_username
                ORDER BY total_cnt DESC, author_username ASC
                LIMIT ?
                """,
                (viewer_user_id, top_limit),
            ).fetchall()
            req_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM saved_index_requests
                WHERE viewer_user_id = ? AND requested_at >= ?
                """,
                (viewer_user_id, cutoff_24h),
            ).fetchone()

        indexed_count = int(counts_row["total_cnt"] or 0) if counts_row is not None else 0
        indexed_posts = int(counts_row["posts_cnt"] or 0) if counts_row is not None else 0
        indexed_reels = int(counts_row["reels_cnt"] or 0) if counts_row is not None else 0
        requests_24h = int(req_row["cnt"] or 0) if req_row is not None else 0

        state = self._row_to_saved_index_state(state_row) if state_row is not None else None
        total_saved = state.total_saved_count if state is not None else None
        coverage: float | None = None
        if total_saved is not None and total_saved > 0:
            coverage = round(min(100.0, (indexed_count * 100.0) / total_saved), 1)
        elif total_saved == 0:
            coverage = 100.0

        top_authors = [
            SavedAuthorStat(
                username=str(r["author_username"]),
                total=int(r["total_cnt"] or 0),
                posts=int(r["posts_cnt"] or 0),
                reels=int(r["reels_cnt"] or 0),
            )
            for r in author_rows
        ]

        return SavedIndexSummary(
            viewer_user_id=viewer_user_id,
            viewer_username=state.viewer_username if state is not None else None,
            total_saved_count=total_saved,
            indexed_count=indexed_count,
            indexed_posts=indexed_posts,
            indexed_reels=indexed_reels,
            coverage_percent=coverage,
            auto_enabled=state.auto_enabled if state is not None else True,
            running=running,
            tail_complete=state.tail_complete if state is not None else False,
            requests_last_24h=requests_24h,
            daily_limit=daily_limit,
            last_batch_at=state.last_batch_at if state is not None else None,
            cooldown_until=state.cooldown_until if state is not None else None,
            last_error=state.last_error if state is not None else None,
            top_authors=top_authors,
        )
