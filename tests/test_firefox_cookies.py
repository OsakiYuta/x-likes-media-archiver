"""Tests for reading the X session out of a Firefox profile."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from archiver.errors import AccessDeniedError, LoginRequiredError, SessionUnavailableError
from archiver.firefox_cookies import (
    STALE_TEMP_SECONDS,
    TEMP_DIR_PREFIX,
    FirefoxCookieError,
    _sweep_stale_temp_dirs,
    parse_user_id,
    read_firefox_session,
    resolve_profile_dir,
)
from archiver.scheduler import ArchiverService
from archiver.worker_runner import run_worker_cli

SCHEMA = """
CREATE TABLE moz_cookies (
    id INTEGER PRIMARY KEY,
    originAttributes TEXT NOT NULL DEFAULT '',
    name TEXT,
    value TEXT,
    host TEXT,
    path TEXT,
    expiry INTEGER,
    lastAccessed INTEGER,
    creationTime INTEGER,
    isSecure INTEGER,
    isHttpOnly INTEGER,
    inBrowserElement INTEGER DEFAULT 0,
    sameSite INTEGER DEFAULT 0,
    rawSameSite INTEGER DEFAULT 0,
    schemeMap INTEGER DEFAULT 0,
    isPartitionedAttributeSet INTEGER DEFAULT 0
)
"""


def create_profile(
    root: Path,
    rows: list[tuple[str, str, str, str, str, int, int, int, int]],
    *,
    wal: bool = False,
) -> tuple[Path, sqlite3.Connection]:
    profile = root / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(profile / "cookies.sqlite"))
    if wal:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute(SCHEMA)
    connection.executemany(
        "INSERT INTO moz_cookies "
        "(originAttributes, name, value, host, path, expiry, isSecure, isHttpOnly, sameSite) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    connection.commit()
    return profile, connection


def session_rows(
    *,
    auth: str = "auth-value",
    ct0: str = "ct0-value",
    twid: str = "u%3D12345",
    host: str = ".x.com",
    expiry_ms: int | None = None,
    container: str = "",
) -> list[tuple[str, str, str, str, str, int, int, int, int]]:
    expiry = expiry_ms if expiry_ms is not None else int(time.time() * 1000) + 3_600_000
    return [
        (container, "auth_token", auth, host, "/", expiry, 1, 1, 0),
        (container, "ct0", ct0, host, "/", expiry, 1, 0, 0),
        (container, "twid", twid, host, "/", expiry, 1, 0, 0),
    ]


class FirefoxCookieReaderTests(unittest.TestCase):
    def test_reads_session_and_prefers_x_domain_over_twitter(self):
        with tempfile.TemporaryDirectory() as tmp:
            now_ms = int(time.time() * 1000)
            rows = session_rows()
            rows.append(
                ("", "auth_token", "legacy", ".twitter.com", "/", now_ms + 9_999_999, 1, 1, 0)
            )
            profile, connection = create_profile(Path(tmp), rows)
            try:
                session = read_firefox_session(profile)
            finally:
                connection.close()
            self.assertEqual(session.auth_token, "auth-value")
            self.assertEqual(session.ct0, "ct0-value")
            self.assertEqual(session.user_id, "12345")
            self.assertEqual(session.profile_dir, profile.resolve())
            self.assertEqual(session.container_count, 1)

    def test_expired_millisecond_cookie_is_discarded(self):
        with tempfile.TemporaryDirectory() as tmp:
            now_ms = int(time.time() * 1000)
            rows = session_rows(expiry_ms=now_ms - 60_000)
            rows[1] = ("", "ct0", "ct0-value", ".x.com", "/", now_ms + 3_600_000, 1, 0, 0)
            rows[2] = ("", "twid", "u%3D12345", ".x.com", "/", now_ms + 3_600_000, 1, 0, 0)
            profile, connection = create_profile(Path(tmp), rows)
            try:
                with self.assertRaises(FirefoxCookieError) as ctx:
                    read_firefox_session(profile)
            finally:
                connection.close()
            self.assertIn("auth_token", str(ctx.exception))
            self.assertNotIn("auth-value", str(ctx.exception))

    def test_seconds_expiry_is_still_supported(self):
        with tempfile.TemporaryDirectory() as tmp:
            future_seconds = int(time.time()) + 3_600
            rows = session_rows(expiry_ms=future_seconds)
            profile, connection = create_profile(Path(tmp), rows)
            try:
                session = read_firefox_session(profile)
            finally:
                connection.close()
            self.assertEqual(session.user_id, "12345")

    def test_wal_content_is_read_and_original_database_is_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile, connection = create_profile(Path(tmp), session_rows(), wal=True)
            try:
                self.assertTrue((profile / "cookies.sqlite-wal").is_file())
                mtime_before = (profile / "cookies.sqlite").stat().st_mtime_ns
                session = read_firefox_session(profile)
                mtime_after = (profile / "cookies.sqlite").stat().st_mtime_ns
            finally:
                connection.close()
            self.assertEqual(session.auth_token, "auth-value")
            self.assertEqual(mtime_after, mtime_before, "读取不得修改 Firefox 原库")

    def test_missing_cookie_names_are_reported_without_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = session_rows()[:2]  # auth_token + ct0, no twid
            profile, connection = create_profile(Path(tmp), rows)
            try:
                with self.assertRaises(FirefoxCookieError) as ctx:
                    read_firefox_session(profile)
            finally:
                connection.close()
            message = str(ctx.exception)
            self.assertIn("twid", message)
            self.assertNotIn("auth-value", message)
            self.assertNotIn("ct0-value", message)

    def test_containers_are_never_mixed(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = session_rows(container="")
            rows = [row for row in rows if row[1] != "ct0"]
            rows.extend(session_rows(auth="other-auth", ct0="other-ct0", twid="u%3D999", container="userContextId=1"))
            profile, connection = create_profile(Path(tmp), rows)
            try:
                session = read_firefox_session(profile)
            finally:
                connection.close()
            self.assertEqual(session.container, "userContextId=1")
            self.assertEqual(session.auth_token, "other-auth")
            self.assertEqual(session.ct0, "other-ct0")
            self.assertEqual(session.user_id, "999")
            self.assertEqual(session.container_count, 1)

    def test_playwright_cookie_attributes_match_the_manual_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile, connection = create_profile(Path(tmp), session_rows())
            try:
                session = read_firefox_session(profile)
            finally:
                connection.close()
            cookies = {cookie["name"]: cookie for cookie in session.playwright_cookies()}
            self.assertTrue(cookies["auth_token"]["httpOnly"])
            self.assertEqual(cookies["auth_token"]["sameSite"], "None")
            self.assertFalse(cookies["ct0"]["httpOnly"])
            self.assertEqual(cookies["ct0"]["sameSite"], "Lax")
            self.assertEqual(cookies["auth_token"]["domain"], ".x.com")
            self.assertGreater(cookies["auth_token"]["expires"], time.time())

    def test_twid_user_id_decoding(self):
        self.assertEqual(parse_user_id("u%3D1633820995319652354"), "1633820995319652354")
        self.assertEqual(parse_user_id("u=42"), "42")
        with self.assertRaises(FirefoxCookieError):
            parse_user_id("no-user-id")

    def test_profile_path_must_be_explicit_and_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FirefoxCookieError):
                resolve_profile_dir("relative/profile")
            with self.assertRaises(FirefoxCookieError):
                resolve_profile_dir(str(Path(tmp) / "*"))
            with self.assertRaises(FirefoxCookieError):
                resolve_profile_dir(str(Path(tmp) / "missing"))
            with self.assertRaises(FirefoxCookieError):
                resolve_profile_dir(str(Path(tmp)))

    def test_fingerprint_changes_when_tokens_rotate(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile, connection = create_profile(Path(tmp), session_rows())
            try:
                first = read_firefox_session(profile).fingerprint
            finally:
                connection.close()
            connection = sqlite3.connect(str(profile / "cookies.sqlite"))
            connection.execute("UPDATE moz_cookies SET value='new-auth' WHERE name='auth_token'")
            connection.commit()
            connection.close()
            second = read_firefox_session(profile).fingerprint
            self.assertNotEqual(first, second)
            self.assertEqual(len(first), 12)


class FirefoxLoginRecoveryTests(unittest.TestCase):
    def _settings(self, profile: Path, root: Path, **overrides: object) -> dict[str, object]:
        data: dict[str, object] = {
            "output_dir": str(root / "archive"),
            "username": "owner",
            "cookie_source": "firefox",
            "firefox_profile_path": str(profile),
            "firefox_account_id": "12345",
            "firefox_account_screen_name": "owner",
            "auto_enabled": True,
        }
        data.update(overrides)
        return data

    def test_login_expired_pauses_then_recovers_on_new_firefox_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile, connection = create_profile(root, session_rows())
            connection.close()
            settings_path = root / "settings.json"
            settings_path.write_text(json.dumps(self._settings(profile, root)), encoding="utf-8")
            with (
                patch("archiver.config.APP_DIR", root),
                patch("archiver.config.SETTINGS_PATH", settings_path),
                patch("archiver.scheduler.APP_DIR", root),
                patch("archiver.scheduler.send_webhook_notification", return_value=(True, "ok")),
            ):
                service = ArchiverService(start_scheduler=False)
                self.assertEqual(service._cookie_source_error, "")
                self.assertIsNotNone(service.next_auto_run)
                service._active_task = {"task_id": "1", "action": "sync", "label": "自动增量同步"}
                service._handle_task_completion(
                    service._active_task,
                    {
                        "type": "login_expired",
                        "message": "X 接口返回 401",
                        "data": {"fingerprint": read_firefox_session(profile).fingerprint},
                    },
                )
                snapshot = service.status_snapshot()
                self.assertTrue(snapshot["login_paused"])
                self.assertFalse(snapshot["risk_paused"])
                self.assertTrue(snapshot["auto_enabled"])
                self.assertIsNone(service.next_auto_run)

                connection = sqlite3.connect(str(profile / "cookies.sqlite"))
                connection.execute("UPDATE moz_cookies SET value='rotated-auth' WHERE name='auth_token'")
                connection.execute("UPDATE moz_cookies SET value='rotated-ct0' WHERE name='ct0'")
                connection.commit()
                connection.close()

                assert service._login_watch is not None
                service._login_watch["last_checked"] = 0.0
                service._check_login_watch_unlocked()
                snapshot = service.status_snapshot()
                self.assertFalse(snapshot["login_paused"])
                self.assertIsNotNone(service.next_auto_run)

    def test_startup_refuses_firefox_profile_bound_to_another_account(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile, connection = create_profile(root, session_rows())
            connection.close()
            settings_path = root / "settings.json"
            settings_path.write_text(
                json.dumps(self._settings(profile, root, firefox_account_id="999")), encoding="utf-8"
            )
            with (
                patch("archiver.config.APP_DIR", root),
                patch("archiver.config.SETTINGS_PATH", settings_path),
                patch("archiver.scheduler.APP_DIR", root),
            ):
                service = ArchiverService(start_scheduler=False)
                self.assertTrue(service._cookie_source_error)
                self.assertIsNone(service.next_auto_run)
                with self.assertRaises(ValueError) as ctx:
                    service.start_sync()
                self.assertIn("不一致", str(ctx.exception))

    def test_relative_firefox_path_is_rejected_on_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            settings_path.write_text(json.dumps({"username": "owner"}), encoding="utf-8")
            with (
                patch("archiver.config.APP_DIR", root),
                patch("archiver.config.SETTINGS_PATH", settings_path),
                patch("archiver.scheduler.APP_DIR", root),
            ):
                service = ArchiverService(start_scheduler=False)
                with self.assertRaises(ValueError):
                    service.update_user_settings(
                        {"cookie_source": "firefox", "firefox_profile_path": "relative/profile"}
                    )

    def test_verify_action_requires_firefox_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            settings_path.write_text(json.dumps({"username": "owner"}), encoding="utf-8")
            with (
                patch("archiver.config.APP_DIR", root),
                patch("archiver.config.SETTINGS_PATH", settings_path),
                patch("archiver.scheduler.APP_DIR", root),
            ):
                service = ArchiverService(start_scheduler=False)
                with self.assertRaises(ValueError):
                    service.start_verify_firefox()

    def test_sweep_stale_temp_dirs_removes_expired_and_keeps_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_root = Path(tmp)
            stale = temp_root / f"{TEMP_DIR_PREFIX}stale"
            fresh = temp_root / f"{TEMP_DIR_PREFIX}fresh"
            other = temp_root / "unrelated-dir"
            for d in (stale, fresh, other):
                d.mkdir()
                (d / "cookies.sqlite").write_bytes(b"secret")
            old_ts = time.time() - STALE_TEMP_SECONDS - 60
            os.utime(stale, (old_ts, old_ts))
            with patch("archiver.firefox_cookies.tempfile.gettempdir", return_value=str(temp_root)):
                _sweep_stale_temp_dirs()
            self.assertFalse(stale.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue(other.exists())

    def test_firefox_worker_event_classification_matches_error_type(self):
        payload = json.dumps(
            {
                "output_dir": "D:/tmp-archive",
                "username": "owner",
                "cookie_source": "firefox",
                "firefox_profile_path": "D:/ff-profile",
            }
        )
        cases = [
            (SessionUnavailableError("transient"), 1, "error"),
            (AccessDeniedError("403"), 2, "risk_control"),
            (LoginRequiredError("401"), 2, "login_expired"),
        ]
        for exc, expected_code, expected_event in cases:
            archiver_instance = Mock()
            archiver_instance.cookie_source = "firefox"
            archiver_instance.firefox_fingerprint = "fp123"
            archiver_instance.firefox_profile_path = "D:/ff-profile"
            archiver_instance.run.side_effect = exc
            stdout_buf = io.StringIO()
            with (
                patch("archiver.worker_runner.sys.stdin", io.StringIO(payload)),
                patch("archiver.worker_runner.sys.stdout", stdout_buf),
                patch("archiver.worker_runner.append_log_file"),
                patch("archiver.worker_runner.LikesArchiver", return_value=archiver_instance),
            ):
                code = run_worker_cli("sync")
            self.assertEqual(code, expected_code)
            events = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
            self.assertEqual(events[-1]["type"], expected_event)
