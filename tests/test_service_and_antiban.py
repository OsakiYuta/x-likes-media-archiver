import hashlib
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import requests
from PIL import Image

from archiver import __version__
from archiver.browser import build_clean_user_agent, parse_cookie_header
from archiver.config import (
    DEFAULT_HOST,
    MAX_BACKUPS,
    MAX_RESTORE_SNAPSHOTS,
    _is_fallback_profile_path,
    _windows_token_profile_dir,
    hash_password,
    load_settings,
    resolve_local_app_data,
    resolve_user_profile_env,
    verify_password,
    write_settings_dict,
)
from archiver.updater import UpdateChecker, is_newer_version
from archiver.downloader import download_media, retry_media_rows
from archiver.engine import trailing_archived_streak
from archiver.errors import LoginRequiredError, SettingsCorruptError, risk_error_from_graphql_errors
from archiver.notifier import build_webhook_payload
from archiver.parser import DownloadReceipt, Media, Tweet
from archiver.scheduler import ArchiverService, compute_next_run_time, is_in_quiet_hours
from archiver.server import ArchiverHTTPServer
from archiver.storage import (
    ArchiveDatabase,
    backup_database,
    backup_dir_for,
    list_backups,
    read_archive_authors,
    read_archive_insights,
    resolve_media_path,
    restore_database,
    save_post_metadata,
    store_media_path,
)


class AntiBotAndStorageTests(unittest.TestCase):
    def test_service_worker_cache_purge_removes_registrations_only(self):
        from archiver.browser import purge_service_worker_cache

        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            default = profile / "Default"
            sw = default / "Service Worker" / "CacheStorage"
            cache = default / "Cache"
            code = default / "Code Cache"
            cookies = default / "Cookies"
            for target in (sw, cache, code):
                target.mkdir(parents=True, exist_ok=True)
                (target / "blob").write_bytes(b"x")
            cookies.write_bytes(b"session")

            purge_service_worker_cache(profile)

            self.assertFalse((default / "Service Worker").exists())
            # Blocking or wiping the JS cache stops the timeline from rendering,
            # so only the Service Worker registration may be dropped.
            self.assertTrue(cache.is_dir(), "普通缓存必须保留")
            self.assertTrue(code.is_dir(), "JS 缓存必须保留")
            self.assertTrue(cookies.is_file(), "登录 Cookie 必须保留")

    def test_cookie_parser_strips_prefix_and_sets_httponly_per_cookie(self):
        raw = "Cookie: auth_token=secret123; ct0=csrf456; twid=u%3D1\r\n"
        cookies = {c["name"]: c for c in parse_cookie_header(raw)}
        self.assertTrue(cookies["auth_token"]["httpOnly"])
        self.assertEqual(cookies["auth_token"]["sameSite"], "None")
        self.assertFalse(cookies["ct0"]["httpOnly"])
        self.assertEqual(cookies["ct0"]["sameSite"], "Lax")
        self.assertFalse(cookies["twid"]["httpOnly"])

    def test_clean_user_agent_strips_headless_chrome_marker(self):
        ua = build_clean_user_agent(
            "msedge",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0",
        )
        self.assertNotIn("HeadlessChrome", ua)
        self.assertIn("Chrome/158.0.0.0", ua)

    def test_graphql_auth_error_codes_trigger_login_required(self):
        self.assertIsInstance(risk_error_from_graphql_errors([{"code": 32}]), LoginRequiredError)
        self.assertIsInstance(risk_error_from_graphql_errors([{"code": 239}]), LoginRequiredError)

    def test_relative_media_path_storage_and_legacy_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "archive"
            author_dir = root / "Author (@user)"
            author_dir.mkdir(parents=True)
            file_path = author_dir / "20261129_1_01.jpg"
            file_path.write_bytes(b"img")

            stored = store_media_path(root, file_path)
            self.assertEqual(stored, "Author (@user)/20261129_1_01.jpg")
            self.assertEqual(resolve_media_path(root, stored), file_path)

            # Simulate moved archive with old drive absolute path in DB
            legacy_abs = r"Z:\OldDrive\OldArchive\Author (@user)\20261129_1_01.jpg"
            self.assertEqual(resolve_media_path(root, legacy_abs), file_path)

    def test_save_post_metadata_preserves_legacy_tags_and_skips_redundant_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            tweet = Tweet("101", "42", "pub", "hello", "2026", "https://x.com/pub/status/101", (), "Pub")
            meta_file = folder / "101.json"
            meta_file.write_text(
                json.dumps(
                    {
                        "post_id": "101",
                        "author_id": "42",
                        "author_handle": "pub",
                        "text": "hello",
                        "created_at": "2026",
                        "post_url": "https://x.com/pub/status/101",
                        "media": [],
                        "author_name": "Pub",
                        "archived_at": "2026-01-01T00:00:00+00:00",
                        "legacy_tags": ["old_tag"],
                    }
                ),
                encoding="utf-8",
            )
            self.assertFalse(save_post_metadata(tweet, folder))
            updated_tweet = Tweet("101", "42", "pub", "edited", "2026", "https://x.com/pub/status/101", (), "Pub")
            self.assertTrue(save_post_metadata(updated_tweet, folder))
            loaded = json.loads(meta_file.read_text(encoding="utf-8"))
            self.assertEqual(loaded["legacy_tags"], ["old_tag"])
            self.assertEqual(loaded["text"], "edited")

    def test_early_stop_trailing_streak_requires_done_files_and_no_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            db = ArchiveDatabase(output)
            try:
                tweets = []
                for idx in range(1, 5):
                    pid = str(idx)
                    url = f"https://pbs.twimg.com/{pid}.jpg?name=orig"
                    media = Media(url, "image", "jpg")
                    t = Tweet(pid, "42", "pub", "txt", "", f"https://x.com/pub/status/{pid}", (media,))
                    tweets.append(t)
                    db.touch_post(t)
                    target = output / "@pub" / f"{pid}_01.jpg"
                    target.parent.mkdir(exist_ok=True)
                    if idx >= 3:
                        target.write_bytes(b"ok")
                        db.record_media(pid, media, target, DownloadReceipt("h", 2, "image/jpeg"))
                    else:
                        db.record_media_failure(pid, media, target, "timeout")
                # Posts 3 and 4 are done; post 2 failed -> trailing streak is 2
                self.assertEqual(trailing_archived_streak(db, tweets), 2)
            finally:
                db.close()

    def test_download_retries_transient_error_and_marks_404_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            target = output / "a.jpg"
            bad_resp = Mock(status_code=503)
            ok_resp = Mock()
            ok_resp.raise_for_status = Mock()
            ok_resp.headers = {"Content-Type": "image/jpeg", "Content-Length": "4"}
            ok_resp.iter_content = Mock(return_value=[b"data"])
            ok_cm = Mock(__enter__=Mock(return_value=ok_resp), __exit__=Mock(return_value=False))
            bad_cm = Mock(
                __enter__=Mock(side_effect=requests.HTTPError("503", response=bad_resp)),
                __exit__=Mock(return_value=False),
            )
            session = Mock()
            session.get = Mock(side_effect=[bad_cm, ok_cm])
            with patch("archiver.downloader._sleep_cancelable"):
                receipt = download_media(session, "https://pbs.twimg.com/a.jpg", target)
            self.assertEqual(receipt.byte_size, 4)
            self.assertEqual(session.get.call_count, 2)

            db = ArchiveDatabase(output)
            try:
                t = Tweet("77", "42", "pub", "", "", "https://x.com/pub/status/77", ())
                m = Media("https://pbs.twimg.com/gone.jpg", "image", "jpg")
                db.touch_post(t)
                db.record_media_failure("77", m, output / "gone.jpg", "prev")
                resp_404 = Mock(status_code=404)
                with (
                    patch(
                        "archiver.downloader.download_media",
                        side_effect=requests.HTTPError("404", response=resp_404),
                    ),
                    patch("archiver.downloader._sleep_cancelable"),
                ):
                    ok, failed = retry_media_rows(
                        db,
                        requests.Session(),
                        [{"post_id": "77", "source_url": m.source_url, "kind": "image", "target_path": "gone.jpg"}],
                        lambda _: None,
                    )
                self.assertEqual((ok, failed), (0, 0))
                state = db.connection.execute("SELECT state FROM media WHERE post_id='77'").fetchone()[0]
                self.assertEqual(state, "gone")
            finally:
                db.close()


class SchedulerAndWebhookTests(unittest.TestCase):
    def test_lan_access_is_default_and_password_is_optional(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                patch("archiver.config.APP_DIR", root),
                patch("archiver.config.SETTINGS_PATH", root / "settings.json"),
                patch("archiver.scheduler.APP_DIR", root),
            ):
                svc = ArchiverService(start_scheduler=False)
                self.assertEqual(DEFAULT_HOST, "0.0.0.0")
                self.assertEqual(svc.get_settings()["host"], DEFAULT_HOST)
                saved = svc.update_user_settings({"access_password": "s3cret"})
                self.assertTrue(saved["has_password"])
                saved = svc.update_user_settings({"access_password": "__CLEAR__"})
                self.assertFalse(saved["has_password"])

    def test_configured_listen_host_is_never_overridden(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            settings_path.write_text(json.dumps({"host": "127.0.0.1"}), encoding="utf-8")
            with (
                patch("archiver.config.APP_DIR", root),
                patch("archiver.config.SETTINGS_PATH", settings_path),
                patch("archiver.scheduler.APP_DIR", root),
            ):
                svc = ArchiverService(start_scheduler=False)
                self.assertEqual(svc.get_settings()["host"], "127.0.0.1")

    def test_output_dir_lookup_does_not_query_scheduled_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "archive"
            settings_path = root / "settings.json"
            settings_path.write_text(json.dumps({"output_dir": str(archive)}), encoding="utf-8")
            with (
                patch("archiver.config.APP_DIR", root),
                patch("archiver.config.SETTINGS_PATH", settings_path),
                patch("archiver.scheduler.APP_DIR", root),
                patch(
                    "archiver.scheduler.read_autostart_state",
                    return_value={"registered": False},
                ) as state_probe,
            ):
                svc = ArchiverService(start_scheduler=False)
                state_probe.reset_mock()
                self.assertEqual(svc.output_dir(), str(archive))
                state_probe.assert_not_called()
                svc.stop()

    def test_autostart_toggle_uses_s4u_boot_task_and_reports_mode(self):
        from archiver import startup

        with (
            patch.object(startup, "_run_powershell", return_value=(0, "boot")) as runner,
            patch.object(startup, "invalidate_autostart_cache"),
        ):
            ok, message = startup.set_autostart(True)
        self.assertTrue(ok)
        self.assertIn("无需登录", message)
        script = runner.call_args[0][0]
        self.assertIn("-LogonType S4U", script)
        self.assertIn("-AtStartup", script)

        with (
            patch.object(startup, "_run_powershell", return_value=(0, "existing-boot")),
            patch.object(startup, "invalidate_autostart_cache"),
        ):
            ok, message = startup.set_autostart(True)
        self.assertTrue(ok)
        self.assertIn("无需登录", message)

        with (
            patch.object(startup, "_run_powershell", return_value=(0, "logon-interactive")),
            patch.object(startup, "invalidate_autostart_cache"),
        ):
            ok, message = startup.set_autostart(True)
        self.assertTrue(ok)
        self.assertIn("需用户登录", message)

    def test_disabling_autostart_never_unregisters_or_stops_the_task(self):
        from archiver import startup

        with (
            patch.object(startup, "_run_powershell", return_value=(0, "disabled")) as runner,
            patch.object(startup, "invalidate_autostart_cache"),
        ):
            ok, message = startup.set_autostart(False)
        self.assertTrue(ok)
        self.assertIn("不受影响", message)
        script = runner.call_args[0][0]
        self.assertIn("Disable-ScheduledTask", script)
        self.assertNotIn("Unregister-ScheduledTask", script)
        self.assertNotIn("Stop-ScheduledTask", script)

    def test_autostart_state_reports_disabled_task_as_off(self):
        from archiver import startup

        disabled = "present|S4U|Disabled|XLikesMediaArchiverService\nabsent||||"
        with patch.object(startup, "_run_powershell", return_value=(0, disabled)):
            state = startup.read_autostart_state(cached=False)
        self.assertTrue(state["registered"])
        self.assertFalse(state["enabled"])
        self.assertFalse(state["tray_registered"])

        running = "present|S4U|Running|XLikesMediaArchiverService\npresent|Interactive|Ready|XLikesMediaArchiverTray"
        with patch.object(startup, "_run_powershell", return_value=(0, running)):
            state = startup.read_autostart_state(cached=False)
        self.assertTrue(state["enabled"])
        self.assertTrue(state["running"])
        self.assertTrue(state["tray_registered"])

        with patch.object(startup, "_run_powershell", return_value=(0, "absent||||")):
            state = startup.read_autostart_state(cached=False)
        self.assertFalse(state["registered"])

    def test_quiet_hours_and_jitter_schedule(self):
        self.assertTrue(is_in_quiet_hours(datetime(2026, 11, 29, 2, 30), "01:00", "08:00"))
        self.assertFalse(is_in_quiet_hours(datetime(2026, 11, 29, 9, 0), "01:00", "08:00"))
        self.assertTrue(is_in_quiet_hours(datetime(2026, 11, 29, 23, 30), "23:00", "07:00"))

        with patch("archiver.scheduler.random.uniform", return_value=1.0), patch(
            "archiver.scheduler.random.randint", return_value=10
        ):
            nxt = compute_next_run_time(
                datetime(2026, 11, 29, 0, 30),
                interval_minutes=90,
                jitter_ratio=0.25,
                quiet_enabled=True,
                quiet_start="01:00",
                quiet_end="08:00",
            )
            self.assertEqual(nxt, datetime(2026, 11, 29, 8, 10))

    def test_webhook_payload_adapters(self):
        feishu = build_webhook_payload(
            "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
            event="risk_control",
            title="告警",
            message="触发429",
        )
        self.assertEqual(feishu["msg_type"], "text")
        bark = build_webhook_payload(
            "https://api.day.app/key123", event="risk_control", title="告警", message="触发429"
        )
        self.assertEqual(bark["title"], "告警")

    def test_backend_risk_control_pauses_auto_without_ui_and_fires_webhook(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            app_dir = Path(tmp)
            with (
                patch("archiver.config.APP_DIR", app_dir),
                patch("archiver.config.SETTINGS_PATH", settings_path),
                patch("archiver.scheduler.APP_DIR", app_dir),
                patch("archiver.scheduler.send_webhook_notification", return_value=(True, "ok")) as mock_hook,
            ):
                svc = ArchiverService(start_scheduler=False)
                svc.update_user_settings(
                    {
                        "output_dir": str(app_dir),
                        "username": "owner",
                        "auto_enabled": True,
                        "webhook_url": "https://example.invalid/hook",
                        "webhook_events": ["risk_control"],
                    }
                )
                svc._active_task = {"task_id": "1", "action": "sync", "label": "自动增量同步"}
                svc._handle_task_completion(
                    svc._active_task,
                    {"type": "risk_control", "message": "X 接口返回 429"},
                )
                import time

                time.sleep(0.15)
                snap = svc.status_snapshot()
                self.assertFalse(snap["auto_enabled"])
                self.assertTrue(snap["risk_paused"])
                self.assertIn("429", snap["risk_pause_reason"])
                self.assertIsNone(svc.next_auto_run)
                self.assertTrue(mock_hook.called)

    def test_subprocess_timeout_triggers_force_kill(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            settings_path = app_dir / "settings.json"
            with (
                patch("archiver.config.APP_DIR", app_dir),
                patch("archiver.config.SETTINGS_PATH", settings_path),
                patch("archiver.scheduler.APP_DIR", app_dir),
                patch("archiver.scheduler.SUBPROCESS_GRACE_SECONDS", 0.05),
                patch("archiver.scheduler.kill_process_tree") as mock_kill,
            ):
                svc = ArchiverService(start_scheduler=False)
                svc._settings["run_timeout_seconds"] = 0.05

                class FakeProc:
                    pid = 43210
                    stdin = io.StringIO()
                    stdout = iter([])
                    stderr = io.StringIO("")
                    _poll = None

                    def poll(self):
                        return self._poll

                    def wait(self):
                        import time

                        time.sleep(0.25)
                        self._poll = 1
                        return 1

                with patch.object(svc, "_spawn_worker_process", return_value=FakeProc()):
                    task = {"task_id": "t1", "action": "sync", "label": "测试超时"}
                    svc._active_task = task
                    svc._run_worker_subprocess(task, {}, app_dir / "cancel.flag")

                self.assertTrue(mock_kill.called)
                mock_kill.assert_called_with(43210)
                self.assertEqual(svc._last_task_summary["outcome"], "error")
                self.assertIn("超时", svc._last_task_summary["message"])


class WebServerIntegrationTests(unittest.TestCase):
    def test_http_server_auth_range_thumbnail_and_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "archive"
            author_dir = archive / "Test (@testuser)"
            author_dir.mkdir(parents=True)
            img_path = author_dir / "pic.jpg"
            img = Image.new("RGB", (800, 600), color=(220, 100, 80))
            buf = io.BytesIO()
            img.save(buf, format="JPEG")
            img_path.write_bytes(buf.getvalue())

            vid_path = author_dir / "clip.mp4"
            vid_path.write_bytes(b"0123456789" * 10)

            db = ArchiveDatabase(archive)
            try:
                t = Tweet("1", "99", "testuser", "caption", "2026", "https://x.com/testuser/status/1", (), "Test")
                db.touch_post(t)
                db.author_folder_for(t)
                db.record_media("1", Media("https://pbs/pic.jpg", "image", "jpg"), img_path, DownloadReceipt("a", img_path.stat().st_size, "image/jpeg"))
                db.record_media("1", Media("https://vid/clip.mp4", "video", "mp4"), vid_path, DownloadReceipt("b", 100, "video/mp4"))
            finally:
                db.close()

            settings_path = root / "settings.json"
            thumb_dir = root / "thumbs"
            with (
                patch("archiver.config.APP_DIR", root),
                patch("archiver.config.SETTINGS_PATH", settings_path),
                patch("archiver.config.THUMB_CACHE_DIR", thumb_dir),
                patch("archiver.server.THUMB_CACHE_DIR", thumb_dir),
                patch("archiver.scheduler.APP_DIR", root),
            ):
                pwd_hash = hash_password("s3cret")
                settings_path.write_text(
                    json.dumps({"output_dir": str(archive), "username": "testuser", "access_password_hash": pwd_hash}),
                    encoding="utf-8",
                )
                self.assertTrue(verify_password("s3cret", pwd_hash))
                svc = ArchiverService(start_scheduler=False)
                server = ArchiverHTTPServer(("127.0.0.1", 0), svc)
                port = server.server_address[1]
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    base = f"http://127.0.0.1:{port}"
                    # Static index loads without auth
                    with urlopen(f"{base}/") as resp:
                        self.assertEqual(resp.status, 200)
                        index_html = resp.read().decode("utf-8")
                    self.assertIn("X 点赞媒体归档器", index_html)
                    self.assertNotIn("set-lan-access", index_html)

                    # C1
                    r_icon = requests.get(f"{base}/favicon.ico", timeout=5)
                    self.assertEqual(r_icon.status_code, 200)
                    self.assertEqual(r_icon.headers["Content-Type"], "image/x-icon")
                    self.assertEqual(r_icon.headers["Cache-Control"], "no-cache")
                    self.assertGreater(len(r_icon.content), 0)

                    # Protected API returns 401 without session
                    r_unauth = requests.get(f"{base}/api/status", timeout=5)
                    self.assertEqual(r_unauth.status_code, 401)

                    # Login sets HttpOnly cookie
                    client = requests.Session()
                    r_login = client.post(f"{base}/api/auth/login", json={"password": "s3cret"}, timeout=5)
                    self.assertEqual(r_login.status_code, 200)

                    # Authors API, star toggle & detail API
                    r_authors = client.get(f"{base}/api/authors", timeout=5)
                    self.assertEqual(r_authors.status_code, 200)
                    self.assertEqual(r_authors.json()["total"], 1)
                    authors_etag = r_authors.headers.get("ETag")
                    self.assertTrue(authors_etag)
                    r_revalidated = client.get(
                        f"{base}/api/authors",
                        headers={"If-None-Match": authors_etag},
                        timeout=5,
                    )
                    self.assertEqual(r_revalidated.status_code, 304)
                    self.assertEqual(r_revalidated.headers.get("ETag"), authors_etag)
                    self.assertEqual(
                        client.get(f"{base}/api/authors?limit=abc", timeout=5).status_code, 400
                    )
                    self.assertEqual(
                        client.get(f"{base}/api/authors/99?offset=x", timeout=5).status_code, 400
                    )
                    self.assertEqual(
                        client.get(f"{base}/api/failures?limit=nope", timeout=5).status_code, 400
                    )

                    r_star = client.put(f"{base}/api/authors/99/star", json={"starred": True}, timeout=5)
                    self.assertEqual(r_star.status_code, 200)
                    self.assertTrue(r_star.json()["is_starred"])
                    r_starred = client.get(f"{base}/api/authors?starred_only=1", timeout=5).json()
                    self.assertEqual(r_starred["total"], 1)
                    self.assertEqual(r_starred["starred_total"], 1)
                    self.assertTrue(r_starred["authors"][0]["covers"])

                    r_unstar = client.put(f"{base}/api/authors/99/star", json={"starred": False}, timeout=5)
                    self.assertEqual(r_unstar.status_code, 200)
                    self.assertEqual(client.get(f"{base}/api/authors?starred_only=1", timeout=5).json()["total"], 0)

                    # Thumbnail generation
                    r_thumb = client.get(
                        f"{base}/media/thumb",
                        params={"path": "Test (@testuser)/pic.jpg"},
                        timeout=5,
                    )
                    self.assertEqual(r_thumb.status_code, 200)
                    self.assertEqual(r_thumb.headers["Content-Type"], "image/jpeg")

                    # Video Range 206 streaming
                    r_range = client.get(
                        f"{base}/media/file",
                        params={"path": "Test (@testuser)/clip.mp4"},
                        headers={"Range": "bytes=10-19"},
                        timeout=5,
                    )
                    self.assertEqual(r_range.status_code, 206)
                    self.assertEqual(r_range.headers["Content-Range"], "bytes 10-19/100")
                    self.assertEqual(r_range.content, b"0123456789")

                    # Path traversal blocked
                    r_trav = client.get(
                        f"{base}/media/file",
                        params={"path": "../../settings.json"},
                        timeout=5,
                    )
                    self.assertEqual(r_trav.status_code, 403)
                finally:
                    svc.stop()
                    server.shutdown()
                    server.server_close()


class AuthorGalleryFeatureTests(unittest.TestCase):
    def test_author_starring_random_seed_and_indexes(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            db = ArchiveDatabase(output)
            try:
                for idx in range(1, 31):
                    aid = str(1000000000000000000 + idx * 7919)
                    t = Tweet(
                        str(idx),
                        aid,
                        f"user_{idx:02d}",
                        "hi",
                        "2026",
                        f"https://x.com/user_{idx:02d}/status/{idx}",
                        (),
                        f"User {idx:02d}",
                    )
                    db.touch_post(t)
                    db.author_folder_for(t)
                indexes = {
                    row[1]
                    for row in db.connection.execute(
                        "SELECT type, name FROM sqlite_master WHERE type='index'"
                    ).fetchall()
                }
                self.assertLessEqual(
                    {"idx_posts_author_id", "idx_media_post_state_dl", "idx_authors_starred_seen"},
                    indexes,
                )
                self.assertTrue(db.set_author_starred(str(1000000000000000000 + 5 * 7919), True))
                self.assertFalse(db.set_author_starred("nonexistent", True))
                self.assertEqual(
                    db.connection.execute("PRAGMA synchronous").fetchone()[0],
                    1,
                )

                # Starred-first & starred-only
                starred_first = read_archive_authors(output, sort="starred", limit=10)
                self.assertEqual(starred_first["starred_total"], 1)
                self.assertEqual(starred_first["authors"][0]["author_handle"], "user_05")
                only_starred = read_archive_authors(output, starred_only=True, limit=10)
                self.assertEqual(only_starred["total"], 1)

                # Random pagination with same seed is deterministic and disjoint
                p1 = read_archive_authors(output, sort="random", seed=12345, limit=15, offset=0)
                p2 = read_archive_authors(output, sort="random", seed=12345, limit=15, offset=15)
                ids1 = [a["author_id"] for a in p1["authors"]]
                ids2 = [a["author_id"] for a in p2["authors"]]
                self.assertEqual(len(ids1), 15)
                self.assertEqual(len(ids2), 15)
                self.assertEqual(len(set(ids1) | set(ids2)), 30)

                p1_other = read_archive_authors(output, sort="random", seed=99999, limit=15, offset=0)
                self.assertNotEqual(ids1, [a["author_id"] for a in p1_other["authors"]])

                # Insights without authors skips author aggregation
                insights = read_archive_insights(output, include_authors=False)
                self.assertTrue(insights["available"])
                self.assertEqual(insights["authors"], [])
            finally:
                db.close()

    def test_thumbnail_generation_is_safe_under_concurrency(self):
        from concurrent.futures import ThreadPoolExecutor

        from archiver.server import _get_or_create_thumbnail

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "thumbs"
            cache.mkdir()
            source = root / "pic.jpg"
            Image.new("RGB", (1600, 1200), color=(200, 80, 60)).save(source, format="JPEG")
            with patch("archiver.server.THUMB_CACHE_DIR", cache):
                with ThreadPoolExecutor(max_workers=8) as pool:
                    results = list(
                        pool.map(lambda _: _get_or_create_thumbnail(source, "pic.jpg"), range(8))
                    )
            self.assertTrue(all(path is not None for path in results))
            self.assertEqual(len({str(path) for path in results}), 1)
            self.assertEqual(len(list(cache.glob("*.jpg"))), 1)
            self.assertEqual(list(cache.glob("*.tmp")), [])


class WindowsProfileResolutionTests(unittest.TestCase):
    def test_is_fallback_profile_path(self):
        self.assertTrue(_is_fallback_profile_path(""))
        self.assertTrue(_is_fallback_profile_path(r"C:\Users\Default\AppData\Local"))
        self.assertTrue(_is_fallback_profile_path(r"C:\Users\Default"))
        self.assertTrue(
            _is_fallback_profile_path(r"C:\Windows\System32\config\systemprofile\AppData\Local")
        )
        self.assertFalse(_is_fallback_profile_path(r"C:\Users\Administrator\AppData\Local"))
        self.assertFalse(_is_fallback_profile_path(r"C:\Users\default_user\AppData\Local"))
        self.assertFalse(_is_fallback_profile_path(r"D:\tmp\default\app"))

    def test_resolve_local_app_data_recovers_from_default_profile(self):
        with (
            patch("archiver.config.os.name", "nt"),
            patch(
                "archiver.config._windows_token_profile_dir",
                return_value=Path(r"C:\Users\Administrator"),
            ) as mock_token_dir,
        ):
            resolved = resolve_local_app_data({"LOCALAPPDATA": r"C:\Users\Default\AppData\Local"})
            self.assertEqual(resolved, Path(r"C:\Users\Administrator\AppData\Local"))
            mock_token_dir.assert_called_once()

    def test_resolve_local_app_data_preserves_normal_profile(self):
        with patch("archiver.config._windows_token_profile_dir") as mock_token_dir:
            resolved = resolve_local_app_data({"LOCALAPPDATA": r"C:\Users\Alice\AppData\Local"})
            self.assertEqual(resolved, Path(r"C:\Users\Alice\AppData\Local"))
            mock_token_dir.assert_not_called()

    def test_resolve_user_profile_env_repairs_fallback_env(self):
        with (
            patch("archiver.config.os.name", "nt"),
            patch(
                "archiver.config._windows_token_profile_dir",
                return_value=Path(r"C:\Users\Administrator"),
            ) as mock_token_dir,
        ):
            env = resolve_user_profile_env(
                {
                    "LOCALAPPDATA": r"C:\Users\Default\AppData\Local",
                    "USERPROFILE": r"C:\Users\Default",
                    "PATH": "C:\\Windows\\System32",
                }
            )
            self.assertEqual(env["USERPROFILE"], r"C:\Users\Administrator")
            self.assertEqual(env["LOCALAPPDATA"], r"C:\Users\Administrator\AppData\Local")
            self.assertEqual(env["APPDATA"], r"C:\Users\Administrator\AppData\Roaming")
            self.assertEqual(env["PATH"], "C:\\Windows\\System32")
            mock_token_dir.assert_called_once()

    def test_resolve_user_profile_env_preserves_normal_env(self):
        with patch("archiver.config._windows_token_profile_dir") as mock_token_dir:
            env = resolve_user_profile_env(
                {
                    "LOCALAPPDATA": r"C:\Users\Alice\AppData\Local",
                    "USERPROFILE": r"C:\Users\Alice",
                }
            )
            self.assertEqual(env["USERPROFILE"], r"C:\Users\Alice")
            self.assertEqual(env["LOCALAPPDATA"], r"C:\Users\Alice\AppData\Local")
            mock_token_dir.assert_not_called()

    def test_windows_token_profile_dir_returns_real_profile_on_windows(self):
        if os.name != "nt":
            self.skipTest("Windows only")
        profile_dir = _windows_token_profile_dir()
        self.assertIsNotNone(profile_dir)
        self.assertFalse(_is_fallback_profile_path(str(profile_dir)))


class UpdateCheckerTests(unittest.TestCase):
    def test_version_comparison(self):
        self.assertTrue(is_newer_version("1.2.1", "1.2.0"))
        self.assertTrue(is_newer_version("v1.10.0", "v1.2.0"))
        self.assertTrue(is_newer_version("1.2.0", "1.2.0-rc.1"))
        self.assertFalse(is_newer_version("1.2.0", "v1.2"))
        self.assertFalse(is_newer_version("v1.1.1", "1.2.0"))
        self.assertFalse(is_newer_version("invalid", "1.2.0"))
        self.assertFalse(is_newer_version("1.2.0", ""))

    def test_update_checker_detects_new_release_and_caches(self):
        mock_resp = Mock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "tag_name": "v1.3.0",
            "name": "v1.3.0 更新",
            "body": "- 新增功能 A\n- 修复问题 B",
            "html_url": "https://github.com/OsakiYuta/x-likes-media-archiver/releases/tag/v1.3.0",
            "published_at": "2026-12-08T00:00:00Z",
            "draft": False,
            "prerelease": False,
        }
        checker = UpdateChecker(current_version="1.2.0", ttl_seconds=3600)
        with patch("archiver.updater.requests.get", return_value=mock_resp) as mock_get:
            first = checker.check(proxy_url="http://127.0.0.1:7890")
            self.assertEqual(first["status"], "update_available")
            self.assertTrue(first["has_update"])
            self.assertEqual(first["latest_version"], "1.3.0")
            self.assertIn("新增功能 A", first["release_notes"])
            self.assertEqual(
                first["release_url"],
                "https://github.com/OsakiYuta/x-likes-media-archiver/releases/tag/v1.3.0",
            )
            self.assertEqual(mock_get.call_count, 1)
            self.assertEqual(
                mock_get.call_args.kwargs["proxies"],
                {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"},
            )

            cached = checker.check(force=False)
            self.assertEqual(cached["latest_version"], "1.3.0")
            self.assertEqual(mock_get.call_count, 1)

            forced = checker.check(force=True)
            self.assertEqual(forced["latest_version"], "1.3.0")
            self.assertEqual(mock_get.call_count, 2)

    def test_update_checker_handles_up_to_date_errors_and_unsafe_url(self):
        checker = UpdateChecker(current_version="1.2.0", ttl_seconds=3600)

        same_resp = Mock()
        same_resp.status_code = 200
        same_resp.json.return_value = {
            "tag_name": "v1.2.0",
            "html_url": "javascript:alert(1)",
        }
        with patch("archiver.updater.requests.get", return_value=same_resp):
            res = checker.check(force=True)
            self.assertEqual(res["status"], "up_to_date")
            self.assertFalse(res["has_update"])
            self.assertEqual(res["release_url"], checker.releases_url)

        evil_resp = Mock()
        evil_resp.status_code = 200
        evil_resp.json.return_value = {
            "tag_name": "v1.9.0",
            "html_url": "http://evil.com/phishing",
        }
        with patch("archiver.updater.requests.get", return_value=evil_resp):
            res = checker.check(force=True)
            self.assertTrue(res["has_update"])
            self.assertEqual(res["release_url"], checker.releases_url)

        rate_resp = Mock()
        rate_resp.status_code = 403
        with patch("archiver.updater.requests.get", return_value=rate_resp):
            res = checker.check(force=True)
            self.assertEqual(res["status"], "error")
            self.assertFalse(res["has_update"])
            self.assertIn("受限", res["error"])

        with patch("archiver.updater.requests.get", side_effect=requests.Timeout("timed out")):
            res = checker.check(force=True)
            self.assertEqual(res["status"], "error")
            self.assertFalse(res["has_update"])
            self.assertIn("无法连接 GitHub", res["error"])

    def test_http_api_update_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            settings_path.write_text("{}", encoding="utf-8")
            with (
                patch("archiver.config.APP_DIR", root),
                patch("archiver.config.SETTINGS_PATH", settings_path),
                patch("archiver.scheduler.APP_DIR", root),
                patch("archiver.scheduler.read_autostart_state", return_value={"registered": False}),
            ):
                svc = ArchiverService(start_scheduler=False)
                server = ArchiverHTTPServer(("127.0.0.1", 0), svc)
                port = server.server_address[1]
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    base = f"http://127.0.0.1:{port}"
                    with urlopen(f"{base}/api/status", timeout=5) as resp:
                        st = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(st["version"], __version__)
                    self.assertEqual(st["update"]["status"], "unchecked")

                    with urlopen(f"{base}/api/update", timeout=5) as resp:
                        upd = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(upd["status"], "unchecked")

                    mock_resp = Mock()
                    mock_resp.status_code = 200
                    mock_resp.json.return_value = {
                        "tag_name": "v9.9.0",
                        "name": "v9.9.0",
                        "body": "new release",
                        "html_url": "https://github.com/OsakiYuta/x-likes-media-archiver/releases/tag/v9.9.0",
                    }
                    with patch("archiver.updater.requests.get", return_value=mock_resp):
                        req = Request(
                            f"{base}/api/actions/check-update",
                            data=b"{}",
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        with urlopen(req, timeout=5) as resp:
                            self.assertEqual(resp.status, 200)
                            checked = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(checked["has_update"])
                    self.assertEqual(checked["latest_version"], "9.9.0")

                    with urlopen(f"{base}/api/status", timeout=5) as resp:
                        st_after = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(st_after["update"]["has_update"])
                    self.assertEqual(st_after["update"]["latest_version"], "9.9.0")
                finally:
                    svc.stop()
                    server.shutdown()
                    server.server_close()


class SecurityAndHardeningTests(unittest.TestCase):
    def test_verify_password_strips_surrounding_whitespace_like_hash(self):
        stored = hash_password("  my-pass  ")
        self.assertTrue(verify_password("my-pass", stored))
        self.assertTrue(verify_password("  my-pass\n", stored))
        self.assertFalse(verify_password("wrong", stored))

    def test_settings_corrupt_recovers_from_bak_and_fails_closed_without_bak(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            with (
                patch("archiver.config.APP_DIR", root),
                patch("archiver.config.SETTINGS_PATH", settings_path),
            ):
                write_settings_dict({"output_dir": "D:/GoodArchive", "username": "owner"})
                settings_path.write_text("{corrupt", encoding="utf-8")
                recovered = load_settings()
                self.assertEqual(recovered["output_dir"], "D:/GoodArchive")
                self.assertEqual(recovered["username"], "owner")

                bak_path = root / "settings.json.bak"
                bak_path.write_text("{also-corrupt", encoding="utf-8")
                with self.assertRaises(SettingsCorruptError):
                    load_settings()
                self.assertTrue(settings_path.is_file(), "坏文件不得被删除")
                log_text = (root / "app.log").read_text(encoding="utf-8")
                self.assertIn("已停止启动", log_text)

    def test_backup_and_restore_prune_both_families_to_their_caps(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            db = ArchiveDatabase(output)
            db.close()
            bdir = backup_dir_for(output)
            bdir.mkdir(parents=True, exist_ok=True)
            for idx in range(MAX_BACKUPS + 2):
                p = bdir / f"x_likes_archive_20260101_{idx:06d}.db"
                p.write_bytes(b"old")
                os.utime(p, (1000 + idx, 1000 + idx))
            for idx in range(MAX_RESTORE_SNAPSHOTS + 2):
                p = bdir / f"x_likes_archive_20260101_{idx:06d}_before_restore.db"
                p.write_bytes(b"snap")
                os.utime(p, (2000 + idx, 2000 + idx))

            latest = backup_database(output)
            restore_database(output, latest)

            all_backups = list_backups(output)
            regular = [p for p in all_backups if "_before_restore" not in p.name]
            snapshots = [p for p in all_backups if "_before_restore" in p.name]
            self.assertEqual(len(regular), MAX_BACKUPS)
            self.assertEqual(len(snapshots), MAX_RESTORE_SNAPSHOTS)

    def test_open_existing_handles_author_star_alias_and_409_on_locked_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            db = ArchiveDatabase(archive)
            tweet = Tweet("1", "author_1", "pub", "hi", "", "https://x.com/pub/status/1", ())
            db.touch_post(tweet)
            db.author_folder_for(tweet)
            db.close()

            settings_path = root / "settings.json"
            settings_path.write_text(json.dumps({"output_dir": str(archive)}), encoding="utf-8")
            with (
                patch("archiver.config.APP_DIR", root),
                patch("archiver.config.SETTINGS_PATH", settings_path),
                patch("archiver.scheduler.APP_DIR", root),
                patch("archiver.scheduler.read_autostart_state", return_value={"registered": False}),
            ):
                svc = ArchiverService(start_scheduler=False)
                server = ArchiverHTTPServer(("127.0.0.1", 0), svc)
                port = server.server_address[1]
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    base = f"http://127.0.0.1:{port}"
                    req_star = Request(
                        f"{base}/api/authors/author_1/star",
                        data=json.dumps({"starred": True}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="PUT",
                    )
                    with urlopen(req_star, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertTrue(json.loads(resp.read().decode("utf-8"))["is_starred"])

                    req_alias = Request(
                        f"{base}/api/authors/author_1/alias",
                        data=json.dumps({"alias": "备注名"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="PUT",
                    )
                    with urlopen(req_alias, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)

                    with patch.object(ArchiveDatabase, "set_author_starred", side_effect=sqlite3.OperationalError("database is locked")):
                        req_locked = Request(
                            f"{base}/api/authors/author_1/star",
                            data=json.dumps({"starred": False}).encode("utf-8"),
                            headers={"Content-Type": "application/json"},
                            method="PUT",
                        )
                        with self.assertRaises(HTTPError) as ctx:
                            urlopen(req_locked, timeout=5)
                        self.assertEqual(ctx.exception.code, 409)
                        ctx.exception.close()
                finally:
                    svc.stop()
                    server.shutdown()
                    server.server_close()

    def test_cross_site_guard_allows_ui_navigation_and_blocks_foreign_api(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings_path = root / "settings.json"
            settings_path.write_text("{}", encoding="utf-8")
            with (
                patch("archiver.config.APP_DIR", root),
                patch("archiver.config.SETTINGS_PATH", settings_path),
                patch("archiver.scheduler.APP_DIR", root),
                patch("archiver.scheduler.read_autostart_state", return_value={"registered": False}),
            ):
                svc = ArchiverService(start_scheduler=False)
                server = ArchiverHTTPServer(("127.0.0.1", 0), svc)
                port = server.server_address[1]
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    base = f"http://127.0.0.1:{port}"

                    # External dashboard link opening Web UI (foreign Referer on GET /) -> 200
                    req_nav = Request(f"{base}/", headers={"Referer": "http://router.local/apps"})
                    with urlopen(req_nav, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)

                    # Same-origin Origin & default-port normalization -> 200
                    req_same = Request(f"{base}/api/status", headers={"Origin": base})
                    with urlopen(req_same, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                    req_norm = Request(
                        f"{base}/api/status",
                        headers={"Host": "nas.local:80", "Origin": "http://nas.local"},
                    )
                    with urlopen(req_norm, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)

                    # Cross-site requests -> 403
                    blocked = [
                        Request(f"{base}/", headers={"Origin": "http://evil.example"}),
                        Request(f"{base}/api/status", headers={"Origin": "http://evil.example"}),
                        Request(f"{base}/api/status", headers={"Referer": "http://evil.example/p"}),
                        Request(f"{base}/api/status", headers={"Origin": "null"}),
                        Request(
                            f"{base}/api/actions/cancel",
                            data=b"{}",
                            headers={"Origin": "http://evil.example", "Content-Type": "application/json"},
                            method="POST",
                        ),
                        Request(
                            f"{base}/api/settings",
                            data=b"{}",
                            headers={"Referer": "http://evil.example/p", "Content-Type": "application/json"},
                            method="PUT",
                        ),
                    ]
                    for req in blocked:
                        with self.assertRaises(HTTPError, msg=f"Expected 403 for {req.full_url} {req.headers}") as ctx:
                            urlopen(req, timeout=5)
                        self.assertEqual(ctx.exception.code, 403)
                        ctx.exception.close()
                finally:
                    svc.stop()
                    server.shutdown()
                    server.server_close()


if __name__ == "__main__":
    unittest.main()
