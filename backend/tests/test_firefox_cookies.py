import json
import sqlite3
import time
from pathlib import Path

import pytest

from backend.app.firefox_cookies import (
    CookieExtractionError,
    extract_instagram_cookies,
    list_firefox_profiles,
)
from backend.app.models import (
    AbortCode,
    CountBreakdown,
    FirefoxProfileInfo,
    ItemStatus,
    MediaItem,
    MediaKind,
    RunCreateRequest,
    RunEvent,
    RunPhase,
    RunReport,
    RunStatus,
    SafetyPresetName,
    SavedItemRecord,
    SessionCookies,
    SessionSummary,
    SessionVerifyRequest,
    VerificationReport,
    VerificationStatus,
)


def _seed_firefox_dir(
    tmp_path: Path, wal_uncheckpointed: bool = False
) -> sqlite3.Connection | None:
    prof_dir = tmp_path / "Profiles" / "abc123.default-release"
    prof_dir.mkdir(parents=True)
    (tmp_path / "profiles.ini").write_text(
        "[Profile0]\nName=default-release\nIsRelative=1\nPath=Profiles/abc123.default-release\nDefault=1\n",
        encoding="utf-8",
    )
    (prof_dir / "containers.json").write_text(
        json.dumps(
            {
                "identities": [
                    {"userContextId": 2, "name": "Work", "public": True},
                    {"userContextId": 5, "name": "InternalOnly", "public": False},
                ]
            }
        ),
        encoding="utf-8",
    )
    db_path = prof_dir / "cookies.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        "CREATE TABLE moz_cookies (name TEXT, value TEXT, host TEXT, path TEXT, expiry INTEGER, originAttributes TEXT)"
    )
    future = int(time.time()) + 3600
    past = int(time.time()) - 3600
    conn.executemany(
        "INSERT INTO moz_cookies VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("sessionid", "default_sess", ".instagram.com", "/", future, ""),
            ("ds_user_id", "111", ".instagram.com", "/", future, ""),
            ("csrftoken", "csrf_default", ".instagram.com", "/", future, ""),
            ("mid", "session_cookie_zero_exp", ".instagram.com", "/", 0, ""),
            ("expired_tok", "old", ".instagram.com", "/", past, ""),
            ("other_site", "ignore_me", ".example.com", "/", future, ""),
            ("sessionid", "work_sess", ".instagram.com", "/", future, "^userContextId=2"),
            ("ds_user_id", "222", ".instagram.com", "/", future, "^userContextId=2"),
            ("csrftoken", "csrf_work", ".instagram.com", "/", future, "^userContextId=2"),
        ],
    )
    conn.commit()
    if wal_uncheckpointed:
        # Leave connection open with WAL uncheckpointed to simulate running Firefox
        conn.execute("PRAGMA wal_autocheckpoint = 0;")
        conn.execute(
            "UPDATE moz_cookies SET value = 'fresh_wal_sess' WHERE name = 'sessionid' AND originAttributes = ''"
        )
        conn.commit()
        return conn  # caller closes after extraction
    conn.close()
    return None


def test_lists_profiles_and_containers(tmp_path: Path):
    _seed_firefox_dir(tmp_path)
    profiles = list_firefox_profiles(firefox_root=tmp_path)
    assert len(profiles) == 1
    assert profiles[0].name == "default-release"
    assert profiles[0].is_default is True
    assert profiles[0].containers == ["Work"]


def test_extracts_default_and_container_cookies_filtering_expired(tmp_path: Path):
    _seed_firefox_dir(tmp_path)
    default_session = extract_instagram_cookies(firefox_root=tmp_path)
    assert default_session.cookies["sessionid"] == "default_sess"
    assert default_session.cookies["ds_user_id"] == "111"
    assert default_session.cookies["csrftoken"] == "csrf_default"
    assert default_session.cookies["mid"] == "session_cookie_zero_exp"
    assert "expired_tok" not in default_session.cookies
    assert "other_site" not in default_session.cookies

    none_container_session = extract_instagram_cookies(
        profile="default-release", container="none", firefox_root=tmp_path
    )
    assert none_container_session.cookies["sessionid"] == "default_sess"
    assert none_container_session.container is None

    work_session = extract_instagram_cookies(
        profile="default-release", container="Work", firefox_root=tmp_path
    )
    assert work_session.cookies["sessionid"] == "work_sess"
    assert work_session.cookies["ds_user_id"] == "222"
    assert work_session.container == "Work"


def test_reads_uncheckpointed_wal_cookies_without_locking_source(tmp_path: Path):
    open_conn = _seed_firefox_dir(tmp_path, wal_uncheckpointed=True)
    assert open_conn is not None
    try:
        wal_file = tmp_path / "Profiles" / "abc123.default-release" / "cookies.sqlite-wal"
        assert wal_file.exists() and wal_file.stat().st_size > 0
        session = extract_instagram_cookies(firefox_root=tmp_path)
        assert session.cookies["sessionid"] == "fresh_wal_sess"
    finally:
        open_conn.close()


def test_raises_when_required_sessionid_missing(tmp_path: Path):
    _seed_firefox_dir(tmp_path)
    db_path = tmp_path / "Profiles" / "abc123.default-release" / "cookies.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM moz_cookies WHERE name = 'sessionid'")
        conn.commit()
    with pytest.raises(CookieExtractionError, match="sessionid"):
        extract_instagram_cookies(firefox_root=tmp_path)


def test_raises_when_required_csrftoken_or_ds_user_id_missing(tmp_path: Path):
    _seed_firefox_dir(tmp_path)
    db_path = tmp_path / "Profiles" / "abc123.default-release" / "cookies.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM moz_cookies WHERE name = 'csrftoken'")
        conn.commit()
    with pytest.raises(CookieExtractionError, match="csrftoken"):
        extract_instagram_cookies(firefox_root=tmp_path)


def test_raises_when_profile_or_container_not_found(tmp_path: Path):
    _seed_firefox_dir(tmp_path)
    with pytest.raises(CookieExtractionError, match="missing-profile"):
        extract_instagram_cookies(profile="missing-profile", firefox_root=tmp_path)
    with pytest.raises(CookieExtractionError, match="NonExistent"):
        extract_instagram_cookies(
            profile="default-release", container="NonExistent", firefox_root=tmp_path
        )


def test_installs_ini_and_direct_profile_path_supported(tmp_path: Path):
    prof_a = tmp_path / "Profiles" / "aaa.first"
    prof_b = tmp_path / "Profiles" / "bbb.second"
    prof_a.mkdir(parents=True)
    prof_b.mkdir(parents=True)
    (tmp_path / "profiles.ini").write_text(
        "[Profile0]\nName=first\nIsRelative=1\nPath=Profiles/aaa.first\n\n"
        "[Profile1]\nName=second\nIsRelative=1\nPath=Profiles/bbb.second\n",
        encoding="utf-8",
    )
    (tmp_path / "installs.ini").write_text(
        "[4F96D1932A9F858E]\nDefault=Profiles/bbb.second\nLocked=1\n",
        encoding="utf-8",
    )
    future = int(time.time()) + 3600
    for prof_dir, sess in [(prof_a, "sess_a"), (prof_b, "sess_b")]:
        with sqlite3.connect(prof_dir / "cookies.sqlite") as conn:
            conn.execute(
                "CREATE TABLE moz_cookies (name TEXT, value TEXT, host TEXT, path TEXT, expiry INTEGER, originAttributes TEXT)"
            )
            conn.executemany(
                "INSERT INTO moz_cookies VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("sessionid", sess, ".instagram.com", "/", future, ""),
                    ("ds_user_id", "1", ".instagram.com", "/", future, ""),
                    ("csrftoken", "tok", ".instagram.com", "/", future, ""),
                ],
            )
            conn.commit()

    profiles = list_firefox_profiles(firefox_root=tmp_path)
    by_name = {p.name: p for p in profiles}
    assert by_name["second"].is_default is True
    assert by_name["first"].is_default is False

    default_sess = extract_instagram_cookies(firefox_root=tmp_path)
    assert default_sess.cookies["sessionid"] == "sess_b"

    direct_sess = extract_instagram_cookies(profile=str(prof_a), firefox_root=tmp_path)
    assert direct_sess.cookies["sessionid"] == "sess_a"


def test_session_cookies_repr_and_str_mask_secrets():
    session = SessionCookies(
        cookies={
            "sessionid": "SUPER_SECRET_SESSION_123",
            "csrftoken": "SUPER_SECRET_CSRF_456",
            "ds_user_id": "999",
        },
        profile_name="default-release",
        container=None,
    )
    rendered_repr = repr(session)
    rendered_str = str(session)
    for rendered in (rendered_repr, rendered_str):
        assert "SUPER_SECRET_SESSION_123" not in rendered
        assert "SUPER_SECRET_CSRF_456" not in rendered
        assert "default-release" in rendered


def test_domain_models_and_enums_match_contract():
    assert len(AbortCode) == 13
    assert MediaKind.POST.value == "post"
    assert MediaKind.REEL.value == "reel"
    assert RunStatus.PARTIAL_SUCCESS.value == "partial_success"
    assert RunPhase.COOLDOWN.value == "cooldown"
    assert ItemStatus.UNSAVED_VERIFIED.value == "unsaved_verified"
    assert SafetyPresetName.CONSERVATIVE.value == "conservative"
    assert VerificationStatus.SKIPPED_ABORT.value == "skipped_abort"

    profile = FirefoxProfileInfo(
        name="default-release", path="/tmp/prof", is_default=True, containers=["Work"]
    )
    summary = SessionSummary(valid=True, user_id="1", username="tester", profile_name=profile.name)
    req = RunCreateRequest(target_username="@tester")
    verify_req = SessionVerifyRequest(profile="default-release", container="Work")
    media = MediaItem(
        media_pk="1",
        code="ABC",
        kind=MediaKind.POST,
        url="https://www.instagram.com/p/ABC/",
        has_viewer_saved=True,
    )
    record = SavedItemRecord(
        media_pk=media.media_pk,
        code=media.code,
        kind=media.kind,
        url=media.url,
        initial_saved=True,
        current_saved=False,
        status=ItemStatus.UNSAVED_VERIFIED,
    )
    verif = VerificationReport(
        status=VerificationStatus.COMPLETED,
        verified_saved=CountBreakdown(total=0, posts=0, reels=0),
    )
    report = RunReport(
        run_id="run-1",
        target_username="tester",
        status=RunStatus.SUCCESS,
        phase=RunPhase.COMPLETED,
        safety_preset=req.safety_preset,
        unsaved_items=[record],
        verification=verif,
    )
    event = RunEvent(
        run_id="run-1",
        event_type="done",
        phase=RunPhase.COMPLETED,
        status=RunStatus.SUCCESS,
        report=report,
    )
    assert summary.valid is True
    assert verify_req.container == "Work"
    assert event.report is not None and event.report.run_id == "run-1"
