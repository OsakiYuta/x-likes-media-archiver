import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from archiver.browser import (
    detect_login_state,
    import_cookie_header,
    parse_cookie_header,
    read_signed_in_handle,
)
from archiver.config import MAX_BACKUPS, interval_label
from archiver.downloader import download_media, retry_media_rows
from archiver.engine import LikesArchiver
from archiver.errors import (
    AccessDeniedError,
    AccountChallengeError,
    DownloadCancelled,
    LikesDataUnavailableError,
    LoginRequiredError,
    RateLimitedError,
    looks_like_challenge,
    media_download_risk_error,
    risk_error_from_api_status,
    risk_error_from_graphql_errors,
)
from archiver.parser import (
    DownloadReceipt,
    Media,
    Tweet,
    embedded_likes_from_body,
    empty_timeline_error,
    is_user_timeline_payload,
    likes_response_has_known_structure,
    merge_likes_pages,
    parse_likes_response,
    sanitize_component,
)
from archiver.storage import (
    ArchiveDatabase,
    ArchiveRunLock,
    backup_database,
    backup_dir_for,
    list_backups,
    read_archive_authors,
    read_archive_failures,
    read_archive_insights,
    restore_database,
    verify_local_archive,
)


class LikesParserTests(unittest.TestCase):
    @staticmethod
    def _timeline_payload(*tweets: dict) -> dict:
        return {
            "data": {
                "timeline": {
                    "instructions": [
                        {
                            "entries": [
                                {
                                    "content": {
                                        "itemContent": {"tweet_results": {"result": tweet}}
                                    }
                                }
                                for tweet in tweets
                            ]
                        }
                    ]
                }
            }
        }

    def test_extracts_original_image_and_highest_bitrate_video(self):
        node = {
                        "__typename": "Tweet",
                        "rest_id": "100",
                        "core": {
                            "user_results": {
                                "result": {
                                    "__typename": "User",
                                    "rest_id": "42",
                                    "legacy": {"screen_name": "publisher"},
                                }
                            }
                        },
                        "legacy": {
                            "full_text": "hello",
                            "created_at": "Thu Aug 21 00:00:00 +0000 2026",
                            "extended_entities": {
                                "media": [
                                    {
                                        "type": "photo",
                                        "media_url_https": "https://pbs.twimg.com/media/a?format=jpg&name=small",
                                    },
                                    {
                                        "type": "video",
                                        "video_info": {
                                            "variants": [
                                                {"content_type": "application/x-mpegURL", "url": "https://example/hls.m3u8"},
                                                {"content_type": "video/mp4", "bitrate": 832000, "url": "https://video.twimg.com/low.mp4"},
                                                {"content_type": "video/mp4", "bitrate": 2176000, "url": "https://video.twimg.com/high.mp4"},
                                            ]
                                        },
                                    },
                                ]
                            },
                        },
        }
        payload = self._timeline_payload(node)
        tweets = parse_likes_response(payload)
        self.assertEqual(len(tweets), 1)
        self.assertEqual(tweets[0].author_id, "42")
        self.assertEqual(tweets[0].media[0].source_url, "https://pbs.twimg.com/media/a?format=jpg&name=orig")
        self.assertEqual(tweets[0].media[1].source_url, "https://video.twimg.com/high.mp4")

    def test_parser_ignores_a_quoted_tweet_that_is_not_a_timeline_item(self):
        def node(post_id: str) -> dict:
            return {
                "__typename": "Tweet",
                "rest_id": post_id,
                "core": {"user_results": {"result": {"rest_id": "42", "legacy": {"screen_name": "publisher"}}}},
                "legacy": {"full_text": post_id},
            }

        liked = node("liked")
        liked["quoted_status_result"] = {"result": node("quoted_only")}
        tweets = parse_likes_response(self._timeline_payload(liked))
        self.assertEqual([tweet.post_id for tweet in tweets], ["liked"])

    def test_parser_reads_current_user_core_inside_visibility_wrapper(self):
        node = {
            "__typename": "Tweet",
            "rest_id": "100",
            "core": {
                "user_results": {
                    "result": {
                        "__typename": "UserWithVisibilityResults",
                        "user": {
                            "__typename": "User",
                            "rest_id": "42",
                            "core": {"screen_name": "publisher", "name": "发布者显示名"},
                        },
                    }
                }
            },
            "legacy": {"full_text": "hello", "user_id_str": "42"},
        }
        tweets = parse_likes_response(self._timeline_payload(node))
        self.assertEqual(len(tweets), 1)
        self.assertEqual(tweets[0].author_id, "42")
        self.assertEqual(tweets[0].author_handle, "publisher")
        self.assertEqual(tweets[0].author_name, "发布者显示名")

    def test_parser_reads_favorites_by_time_timeline_entries(self):
        node = {
            "__typename": "Tweet",
            "rest_id": "100",
            "core": {
                "user_results": {
                    "result": {"__typename": "User", "rest_id": "42", "legacy": {"screen_name": "publisher"}}
                }
            },
            "legacy": {"full_text": "hello"},
        }
        payload = {
            "data": {
                "user_result_by_rest_id": {
                    "result": {
                        "favorites_by_time_timeline_v2": {
                            "timeline": {
                                "instructions": [
                                    {
                                        "entries": [
                                            {
                                                "content": {
                                                    "content": {
                                                        "tweet_results": {"result": node}
                                                    }
                                                }
                                            }
                                        ]
                                    }
                                ]
                            }
                        }
                    }
                }
            }
        }
        tweets = parse_likes_response(payload)
        self.assertEqual([tweet.post_id for tweet in tweets], ["100"])

    def test_merging_pages_keeps_likes_request_order_not_post_id_order(self):
        def tweet(post_id: str) -> Tweet:
            return Tweet(post_id, "42", "publisher", "", "", f"https://x.com/publisher/status/{post_id}", ())

        merged = merge_likes_pages({1: [tweet("999")], 0: [tweet("100")]})
        self.assertEqual([item.post_id for item in merged], ["100", "999"])

    def test_rejects_windows_path_characters(self):
        self.assertEqual(sanitize_component('a:/b*?', 'fallback'), 'a__b__')

    def test_dedup_index_requires_the_downloaded_file_to_exist(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            db = ArchiveDatabase(output)
            try:
                tweet = Tweet("100", "42", "publisher", "text", "", "https://x.com/publisher/status/100", ())
                media = Media("https://video.twimg.com/example.mp4", "video", "mp4")
                target = output / "@publisher__42" / "100_01.mp4"
                target.parent.mkdir()
                target.write_bytes(b"media")
                db.touch_post(tweet)
                db.record_media(tweet.post_id, media, target, DownloadReceipt("digest", 5, "video/mp4"))
                self.assertEqual(db.downloaded_path(tweet.post_id, media.source_url), target)
                target.unlink()
                self.assertIsNone(db.downloaded_path(tweet.post_id, media.source_url))
            finally:
                db.close()

    def test_archiver_reuses_the_same_media_url_for_another_liked_post(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            database = ArchiveDatabase(output)
            source_url = "https://pbs.twimg.com/media/shared.jpg?name=orig"
            try:
                original = Tweet("100", "42", "first", "", "", "https://x.com/first/status/100", ())
                original_target = output / "@first" / "100_01.jpg"
                original_target.parent.mkdir()
                original_target.write_bytes(b"shared-media")
                database.touch_post(original)
                database.record_media(
                    original.post_id,
                    Media(source_url, "image", "jpg"),
                    original_target,
                    DownloadReceipt(hashlib.sha256(b"shared-media").hexdigest(), 12, "image/jpeg"),
                )
                liked_again = Tweet(
                    "101", "43", "second", "", "", "https://x.com/second/status/101",
                    (Media(source_url, "image", "jpg"),),
                )
                archiver = LikesArchiver(output, "owner", 10, lambda _message: None)
                with patch("archiver.engine.download_media") as download:
                    new, skipped, failed = archiver._archive_posts([liked_again], [], database)
                self.assertEqual((new, skipped, failed), (0, 1, 0))
                download.assert_not_called()
                target_row = database.connection.execute(
                    "SELECT target_path FROM media WHERE post_id = ?", ("101",)
                ).fetchone()
                self.assertIsNotNone(target_row)
                target = output / target_row[0]
                self.assertTrue(target.is_file())
                self.assertEqual(target.read_bytes(), b"shared-media")
            finally:
                database.close()

    def test_archiver_stops_after_two_consecutive_media_403_responses(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            database = ArchiveDatabase(output)
            try:
                tweet = Tweet(
                    "102", "42", "publisher", "", "", "https://x.com/publisher/status/102",
                    (
                        Media("https://video.twimg.com/one.mp4", "video", "mp4"),
                        Media("https://video.twimg.com/two.mp4", "video", "mp4"),
                    ),
                )
                response = Mock(status_code=403)
                download = Mock(side_effect=requests.HTTPError("forbidden", response=response))
                archiver = LikesArchiver(output, "owner", 10, lambda _message: None)
                with patch("archiver.engine.download_media", download):
                    with self.assertRaises(AccessDeniedError):
                        archiver._archive_posts([tweet], [], database)
                self.assertEqual(download.call_count, 2)
                self.assertEqual(
                    database.connection.execute("SELECT COUNT(*) FROM media WHERE state = 'failed'").fetchone()[0],
                    2,
                )
            finally:
                database.close()

    def test_media_download_honors_a_cancel_before_opening_a_network_request(self):
        with tempfile.TemporaryDirectory() as directory:
            session = Mock()
            with self.assertRaises(DownloadCancelled):
                download_media(session, "https://example.invalid/media.jpg", Path(directory) / "media.jpg", cancelled=lambda: True)
            session.get.assert_not_called()

    def test_cancelled_archiver_does_not_enter_a_browser_wait(self):
        archiver = LikesArchiver(Path("."), "owner", 10, lambda _message: None)
        archiver.cancel()
        page = Mock()
        self.assertFalse(archiver._wait_for_page(page, 3_000))
        page.wait_for_timeout.assert_not_called()

    def test_author_folder_is_readable_and_stays_stable_when_handle_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            database = ArchiveDatabase(output)
            try:
                original = Tweet(
                    "100", "42", "first_handle", "text", "", "https://x.com/first_handle/status/100", (), "第一作者"
                )
                renamed = Tweet(
                    "101", "42", "new_handle", "text", "", "https://x.com/new_handle/status/101", (), "新的显示名"
                )
                first_folder = database.author_folder_for(original)
                second_folder = database.author_folder_for(renamed)
                self.assertEqual(first_folder, second_folder)
                self.assertEqual(first_folder.name, "第一作者 (@first_handle)")
                row = database.connection.execute(
                    "SELECT author_handle, folder_name FROM authors WHERE author_id = '42'"
                ).fetchone()
                self.assertEqual(row, ("new_handle", "第一作者 (@first_handle)"))
            finally:
                database.close()

    def test_archive_owner_and_failed_download_are_persisted(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            db = ArchiveDatabase(output)
            try:
                db.ensure_archive_owner("one_account")
                with self.assertRaises(ValueError):
                    db.ensure_archive_owner("another_account")
                tweet = Tweet("101", "42", "publisher", "text", "", "https://x.com/publisher/status/101", ())
                media = Media("https://video.twimg.com/fail.mp4", "video", "mp4")
                db.touch_post(tweet)
                db.record_media_failure(tweet.post_id, media, output / "failed.mp4", "network timeout")
                row = db.connection.execute(
                    "SELECT state, attempts, last_error FROM media WHERE post_id = ?", (tweet.post_id,)
                ).fetchone()
                self.assertEqual(row, ("failed", 1, "network timeout"))
                run_id = db.start_run("one_account", automatic=False)
                db.finish_run(
                    run_id,
                    state="completed_with_errors",
                    posts_found=1,
                    media_downloaded=0,
                    media_skipped=0,
                    media_failed=1,
                )
                self.assertEqual(
                    db.connection.execute("SELECT state FROM runs WHERE run_id = ?", (run_id,)).fetchone()[0],
                    "completed_with_errors",
                )
            finally:
                db.close()

    def test_local_verification_reports_digest_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            db = ArchiveDatabase(output)
            try:
                tweet = Tweet("102", "42", "publisher", "text", "", "https://x.com/publisher/status/102", ())
                media = Media("https://pbs.twimg.com/image.jpg", "image", "jpg")
                target = output / "@publisher__42" / "102_01.jpg"
                target.parent.mkdir()
                target.write_bytes(b"expected bytes")
                db.touch_post(tweet)
                db.record_media(tweet.post_id, media, target, DownloadReceipt("not-the-real-digest", 14, "image/jpeg"))
                result = db.verify_media()
                self.assertEqual(result.indexed, 1)
                self.assertEqual(result.mismatched, 1)
                self.assertEqual(result.verified, 0)
            finally:
                db.close()

    def test_archive_lock_refuses_a_second_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            first = ArchiveRunLock(output)
            first.acquire()
            try:
                with self.assertRaises(RuntimeError):
                    ArchiveRunLock(output).acquire()
            finally:
                first.release()

    def test_automatic_interval_has_a_safe_default(self):
        self.assertEqual(interval_label(60), "每 1 小时")
        self.assertEqual(interval_label(999), "每 1.5 小时")


class SchemaMigrationTests(unittest.TestCase):
    def test_migration_upgrades_legacy_schema_and_backfills_authors(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            # Build a database with the legacy schema by hand: media lacks the
            # bookkeeping columns and the authors table does not exist yet.
            raw = sqlite3.connect(output / "x_likes_archive.db")
            raw.executescript(
                """
                CREATE TABLE archive_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE posts (
                  post_id TEXT PRIMARY KEY, author_id TEXT NOT NULL,
                  author_handle TEXT NOT NULL, post_url TEXT NOT NULL,
                  crawled_at TEXT NOT NULL, last_seen_at TEXT NOT NULL
                );
                CREATE TABLE media (
                  post_id TEXT NOT NULL, source_url TEXT NOT NULL,
                  kind TEXT NOT NULL, target_path TEXT NOT NULL,
                  downloaded_at TEXT NOT NULL, sha256 TEXT,
                  state TEXT NOT NULL DEFAULT 'done',
                  PRIMARY KEY (post_id, source_url),
                  FOREIGN KEY (post_id) REFERENCES posts(post_id)
                );
                CREATE TABLE runs (
                  run_id TEXT PRIMARY KEY, username TEXT NOT NULL, automatic INTEGER NOT NULL,
                  started_at TEXT NOT NULL, finished_at TEXT, state TEXT NOT NULL,
                  posts_found INTEGER NOT NULL DEFAULT 0,
                  media_downloaded INTEGER NOT NULL DEFAULT 0,
                  media_skipped INTEGER NOT NULL DEFAULT 0,
                  media_failed INTEGER NOT NULL DEFAULT 0, detail TEXT
                );
                """
            )
            for post_id in ("A", "B", "C"):
                raw.execute(
                    "INSERT INTO posts VALUES (?, '42', 'publisher', ?, '2026', '2026')",
                    (post_id, f"https://x.com/publisher/status/{post_id}"),
                )
            raw.execute(
                "INSERT INTO media VALUES ('A', 'https://x/a.jpg', 'image', 'a.jpg', '2026', 'd', 'done')"
            )
            raw.execute(
                "INSERT INTO media VALUES ('C', 'https://x/c.jpg', 'image', 'c.jpg', '2026', NULL, 'failed')"
            )
            raw.commit()
            raw.close()
            database = ArchiveDatabase(output)
            try:
                # The legacy media table gains the failure-bookkeeping columns
                # on open, and the publisher referenced by old posts is
                # registered in the new authors mapping.
                columns = {
                    row[1]
                    for row in database.connection.execute("PRAGMA table_info(media)")
                }
                self.assertLessEqual(
                    {"byte_size", "content_type", "attempts", "last_error", "updated_at"},
                    columns,
                )
                authors = dict(
                    database.connection.execute(
                        "SELECT author_id, author_handle FROM authors"
                    ).fetchall()
                )
                self.assertEqual(authors, {"42": "publisher"})
            finally:
                database.close()


class RiskControlTests(unittest.TestCase):
    def test_cookie_header_parsing(self):
        text = 'auth_token="abc123"; ct0=xyz; guest_id=42; auth_token=dup; broken'
        cookies = parse_cookie_header(text)
        names = [cookie["name"] for cookie in cookies]
        self.assertEqual(names, ["auth_token", "ct0", "guest_id"])
        self.assertEqual(cookies[0]["value"], "abc123")  # quotes stripped
        self.assertEqual(cookies[0]["domain"], ".x.com")
        self.assertTrue(cookies[0]["secure"])
        # Without expires Playwright writes session cookies that vanish when
        # the headless browser closes, so persistence is required here.
        import time as time_module

        self.assertGreater(cookies[0]["expires"], time_module.time() + 364 * 24 * 3600)

    def test_cookie_header_requires_auth_token_and_ct0(self):
        with self.assertRaises(Exception) as caught:
            import_cookie_header("ct0=xyz; guest_id=42", "someone", lambda _m: None)
        self.assertIn("auth_token", str(caught.exception))
        with self.assertRaises(Exception) as caught:
            import_cookie_header("auth_token=abc; guest_id=42", "someone", lambda _m: None)
        self.assertIn("ct0", str(caught.exception))

    def test_failed_cookie_validation_restores_the_previous_persistent_session(self):
        class FakePage:
            url = "https://x.com/home"

            def goto(self, url, **_kwargs):
                self.url = url

            def wait_for_timeout(self, _milliseconds):
                return None

            def evaluate(self, _script):
                return ""  # Account identity unavailable: validation must fail closed.

        class FakeContext:
            def __init__(self):
                self.saved = [{"name": "old", "value": "session", "domain": ".x.com", "path": "/"}]
                self.pages = [FakePage()]
                self.closed = False

            def cookies(self):
                return list(self.saved)

            def clear_cookies(self):
                self.saved = []

            def add_cookies(self, cookies):
                self.saved.extend(cookies)

            def close(self):
                self.closed = True

        context = FakeContext()
        playwright_manager = Mock()
        playwright_manager.__enter__ = Mock(return_value=object())
        playwright_manager.__exit__ = Mock(return_value=False)
        with (
            patch("archiver.browser.sync_playwright", return_value=playwright_manager),
            patch("archiver.browser.launch_x_browser", return_value=context),
        ):
            with self.assertRaises(LoginRequiredError):
                import_cookie_header("auth_token=new; ct0=csrf", "owner", lambda _message: None)
        self.assertEqual(context.saved, [{"name": "old", "value": "session", "domain": ".x.com", "path": "/"}])
        self.assertTrue(context.closed)

    def test_challenge_urls_are_detected(self):
        for url in (
            "https://x.com/login",
            "https://x.com/i/flow/login",
            "https://x.com/account/access",
            "https://x.com/i/flow/consent",
        ):
            self.assertTrue(looks_like_challenge(url), url)
        self.assertFalse(looks_like_challenge("https://x.com/someone/likes"))
        self.assertFalse(looks_like_challenge(""))

    def test_api_status_codes_map_to_protective_errors(self):
        self.assertIsInstance(risk_error_from_api_status({429: 3}), RateLimitedError)
        self.assertIsInstance(risk_error_from_api_status({401: 1}), LoginRequiredError)
        self.assertIsInstance(risk_error_from_api_status({403: 1}), AccessDeniedError)
        self.assertIsNone(risk_error_from_api_status({200: 5, 404: 2}))
        self.assertIsNone(risk_error_from_api_status({}))

    def test_media_download_status_codes_keep_one_403_as_an_item_failure(self):
        self.assertIsInstance(media_download_risk_error(429), RateLimitedError)
        self.assertIsInstance(media_download_risk_error(401), LoginRequiredError)
        self.assertIsNone(media_download_risk_error(403))
        self.assertIsNone(media_download_risk_error(500))
        self.assertIsNone(media_download_risk_error(None))

    def test_graphql_error_codes_map_to_protective_errors(self):
        self.assertIsInstance(
            risk_error_from_graphql_errors([{"code": 88}]), RateLimitedError
        )
        for code in (63, 64, 326):
            self.assertIsInstance(
                risk_error_from_graphql_errors([{"code": code}]), AccountChallengeError
            )
        self.assertIsNone(risk_error_from_graphql_errors([{"code": 144}]))
        self.assertIsNone(risk_error_from_graphql_errors([]))


class ArchiveInsightsTests(unittest.TestCase):
    def _seed_runs_and_failures(self, output: Path) -> None:
        database = ArchiveDatabase(output)
        try:
            database.ensure_archive_owner("archiver")
            run_id = database.start_run("archiver", automatic=False)
            database.finish_run(
                run_id,
                state="completed_with_errors",
                posts_found=2,
                media_downloaded=1,
                media_skipped=1,
                media_failed=1,
                detail="seed",
            )
            tweet = Tweet("200", "42", "publisher", "text", "", "https://x.com/publisher/status/200", ())
            media = Media("https://video.twimg.com/broken.mp4", "video", "mp4")
            database.touch_post(tweet)
            database.author_folder_for(tweet)
            database.record_media_failure(tweet.post_id, media, output / "broken.mp4", "timeout")
        finally:
            database.close()

    def test_insights_missing_database_reports_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(read_archive_insights(Path(directory)), {"available": False})

    def test_insights_report_runs_and_failed_media(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            self._seed_runs_and_failures(output)
            insights = read_archive_insights(output)
            self.assertTrue(insights["available"])
            self.assertEqual(insights["summary"]["runs"], 1)
            self.assertEqual(insights["summary"]["downloaded"], 1)
            self.assertEqual(insights["summary"]["failed"], 1)
            self.assertEqual(len(insights["runs"]), 1)
            self.assertEqual(insights["runs"][0]["state"], "completed_with_errors")
            self.assertEqual(insights["failed_count"], 1)
            self.assertEqual(insights["failed"][0]["source_url"], "https://video.twimg.com/broken.mp4")
            self.assertEqual(insights["failed"][0]["author_handle"], "publisher")
            self.assertEqual(insights["failed"][0]["attempts"], 1)
            self.assertEqual(len(insights["authors"]), 1)
            self.assertEqual(insights["authors"][0]["author_handle"], "publisher")
            self.assertEqual(insights["authors"][0]["posts_count"], 1)
            self.assertIsNone(insights["verification"])

    def test_author_browser_paginates_and_searches_beyond_the_first_500_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            database = ArchiveDatabase(output)
            try:
                database.connection.executemany(
                    """
                    INSERT INTO authors(author_id, author_handle, author_name, author_alias, folder_name, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?, '', ?, 'now', ?)
                    """,
                    [
                        (str(index), f"author_{index}", f"作者 {index}", f"@author_{index}", f"{index:04d}")
                        for index in range(605)
                    ],
                )
                database.connection.commit()
            finally:
                database.close()
            second_page = read_archive_authors(output, limit=60, offset=600)
            self.assertTrue(second_page["available"])
            self.assertEqual(second_page["total"], 605)
            self.assertEqual(len(second_page["authors"]), 5)
            searched = read_archive_authors(output, query="author_604", limit=60)
            self.assertEqual(searched["total"], 1)
            self.assertEqual(searched["authors"][0]["author_handle"], "author_604")

    def test_failed_media_browser_paginates_every_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            database = ArchiveDatabase(output)
            try:
                database.ensure_archive_owner("archiver")
                for index in range(65):
                    post_id = str(7000 + index)
                    tweet = Tweet(post_id, "42", "publisher", "", "", f"https://x.com/publisher/status/{post_id}", ())
                    media = Media(f"https://video.twimg.com/{post_id}.mp4", "video", "mp4")
                    database.touch_post(tweet)
                    database.record_media_failure(post_id, media, output / f"{post_id}.mp4", "timeout")
            finally:
                database.close()
            page = read_archive_failures(output, kind="video", limit=60, offset=60)
            self.assertTrue(page["available"])
            self.assertEqual(page["total"], 65)
            self.assertEqual(len(page["failed"]), 5)


class LikesStructureSignalTests(unittest.TestCase):
    def test_known_envelope_with_tweets_is_recognized(self):
        payload = {
            "data": {
                "timeline": {
                    "instructions": [
                        {"entries": [{"content": {"itemContent": {"tweet_results": {"result": {}}}}}]}
                    ]
                }
            }
        }
        self.assertTrue(likes_response_has_known_structure(payload))

    def test_empty_likes_still_carries_the_envelope(self):
        payload = {"data": {"user": {"result": {"timeline_v2": {"timeline": {"instructions": []}}}}}}
        self.assertTrue(likes_response_has_known_structure(payload))

    def test_reshaped_response_is_not_recognized(self):
        payload = {"data": {"user": {"result": {"profile": {"sections": []}}}}}
        self.assertFalse(likes_response_has_known_structure(payload))

    def test_non_dict_payload_is_not_recognized(self):
        self.assertFalse(likes_response_has_known_structure(None))
        self.assertFalse(likes_response_has_known_structure([1, 2, 3]))


class EmptyTimelineErrorTests(unittest.TestCase):
    def test_parse_failures_raise_data_unavailable(self):
        error = empty_timeline_error({0: []}, parse_failures=1)
        self.assertIsInstance(error, LikesDataUnavailableError)

    def test_no_response_at_all_is_a_plain_failure(self):
        error = empty_timeline_error({}, parse_failures=0)
        self.assertIsInstance(error, RuntimeError)
        self.assertNotIsInstance(error, LikesDataUnavailableError)

    def test_valid_empty_pages_mean_a_genuinely_empty_account(self):
        self.assertIsNone(empty_timeline_error({0: []}, parse_failures=0))
        self.assertIsNone(empty_timeline_error({0: [], 1: []}, parse_failures=0))


class BackupRestoreTests(unittest.TestCase):
    def _make_database(self, output: Path) -> None:
        database = ArchiveDatabase(output)
        try:
            database.ensure_archive_owner("archiver")
        finally:
            database.close()

    def test_backup_creates_file_and_is_listed(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            self._make_database(output)
            target = backup_database(output)
            self.assertTrue(target.is_file())
            self.assertEqual(target.parent, backup_dir_for(output))
            self.assertEqual(list_backups(output), [target])

    def test_backup_keeps_only_the_newest_backups(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            self._make_database(output)
            backup_dir_for(output).mkdir(parents=True, exist_ok=True)
            for index in range(MAX_BACKUPS):
                stale = backup_dir_for(output) / f"x_likes_archive_20200101_{index:06d}.db"
                stale.write_bytes(b"")
            backup_database(output)
            backups = list_backups(output)
            self.assertEqual(len(backups), MAX_BACKUPS)
            self.assertNotIn("20200101_000000", backups[0].name)

    def test_backup_rotation_never_evicts_before_restore_snapshots(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            self._make_database(output)
            backup_dir = backup_dir_for(output)
            backup_dir.mkdir(parents=True, exist_ok=True)
            snapshot_names = {
                f"x_likes_archive_20200102_00000{index}_before_restore.db" for index in range(2)
            }
            for name in snapshot_names:
                (backup_dir / name).write_bytes(b"")
            for index in range(MAX_BACKUPS + 2):
                (backup_dir / f"x_likes_archive_20200101_{index:06d}.db").write_bytes(b"")
            backup_database(output)
            remaining = {path.name for path in list_backups(output)}
            self.assertTrue(snapshot_names <= remaining)
            regular = [name for name in remaining if "_before_restore" not in name]
            self.assertEqual(len(regular), MAX_BACKUPS)
            self.assertNotIn("x_likes_archive_20200101_000000.db", regular)

    def test_restore_rolls_the_index_back(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            self._make_database(output)
            backup = backup_database(output)
            database = ArchiveDatabase(output)
            try:
                tweet = Tweet("300", "42", "publisher", "text", "", "https://x.com/publisher/status/300", ())
                database.touch_post(tweet)
            finally:
                database.close()
            restore_database(output, backup)
            database = ArchiveDatabase(output)
            try:
                self.assertIsNone(
                    database.connection.execute(
                        "SELECT 1 FROM posts WHERE post_id = '300'"
                    ).fetchone()
                )
            finally:
                database.close()
            # The atomic swap must not leave a staging file behind.
            self.assertFalse((output / ".x_likes_archive.db.restore-tmp").exists())
            self.assertTrue(any("before_restore" in path.name for path in list_backups(output)))

    def test_restore_failure_keeps_current_database_intact(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            self._make_database(output)
            backup = backup_database(output)
            database = ArchiveDatabase(output)
            try:
                tweet = Tweet("301", "42", "publisher", "text", "", "https://x.com/publisher/status/301", ())
                database.touch_post(tweet)
            finally:
                database.close()
            # Simulate the staging copy failing mid-restore (disk full, etc.).
            with patch("archiver.storage.shutil.copyfile", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    restore_database(output, backup)
            database = ArchiveDatabase(output)
            try:
                self.assertIsNotNone(
                    database.connection.execute(
                        "SELECT 1 FROM posts WHERE post_id = '301'"
                    ).fetchone()
                )
            finally:
                database.close()
            self.assertFalse((output / ".x_likes_archive.db.restore-tmp").exists())

    def test_failed_atomic_swap_keeps_current_database_usable(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            self._make_database(output)
            backup = backup_database(output)
            database = ArchiveDatabase(output)
            try:
                database.touch_post(
                    Tweet("302", "42", "publisher", "text", "", "https://x.com/publisher/status/302", ())
                )
            finally:
                database.close()
            original_replace = Path.replace

            def fail_staging_swap(path: Path, target: Path):
                if path.name == ".x_likes_archive.db.restore-tmp":
                    raise OSError("target locked")
                return original_replace(path, target)

            with patch.object(Path, "replace", new=fail_staging_swap):
                with self.assertRaises(OSError):
                    restore_database(output, backup)
            database = ArchiveDatabase(output)
            try:
                self.assertIsNotNone(
                    database.connection.execute("SELECT 1 FROM posts WHERE post_id = '302'").fetchone()
                )
            finally:
                database.close()

    def test_restore_rejects_files_without_archive_tables(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            self._make_database(output)
            foreign = Path(directory) / "foreign.db"
            connection = sqlite3.connect(foreign)
            connection.execute("CREATE TABLE unrelated(value TEXT)")
            connection.commit()
            connection.close()
            with self.assertRaises(ValueError):
                restore_database(output, foreign)

    def test_restore_rejects_a_valid_backup_from_another_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "current"
            other = Path(directory) / "other"
            output.mkdir()
            other.mkdir()
            self._make_database(output)
            self._make_database(other)
            foreign_backup = backup_database(other)
            with self.assertRaisesRegex(ValueError, "其他归档库"):
                restore_database(output, foreign_backup)
            database = ArchiveDatabase(output)
            try:
                self.assertEqual(database.get_meta("archive_username"), "archiver")
            finally:
                database.close()

    def test_verification_result_is_persisted_for_the_maintenance_page(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            database = ArchiveDatabase(output)
            try:
                tweet = Tweet("400", "42", "publisher", "text", "", "https://x.com/publisher/status/400", ())
                media = Media("https://pbs.twimg.com/ok.jpg", "image", "jpg")
                target = output / "@publisher__42" / "400_01.jpg"
                target.parent.mkdir()
                target.write_bytes(b"media")
                digest = hashlib.sha256(b"media").hexdigest()
                database.touch_post(tweet)
                database.record_media(
                    tweet.post_id, media, target, DownloadReceipt(digest, 5, "image/jpeg")
                )
            finally:
                database.close()
            result = verify_local_archive(output)
            self.assertEqual(result.verified, 1)
            insights = read_archive_insights(output)
            self.assertEqual(insights["verification"]["verified"], 1)
            self.assertEqual(insights["verification"]["indexed"], 1)
            self.assertIn("at", insights["verification"])
            json.dumps(insights["verification"])  # must stay serializable


class RetryMediaTests(unittest.TestCase):
    def _failed_rows(self, output: Path) -> list[dict[str, object]]:
        database = ArchiveDatabase(output)
        try:
            database.ensure_archive_owner("archiver")
            for index, post_id in enumerate(("501", "502"), start=1):
                tweet = Tweet(
                    post_id, "42", "publisher", "text", "", f"https://x.com/publisher/status/{post_id}", ()
                )
                media = Media(f"https://video.twimg.com/{post_id}.mp4", "video", "mp4")
                target = output / "@publisher__42" / f"{post_id}_01.mp4"
                database.touch_post(tweet)
                database.record_media_failure(tweet.post_id, media, target, "first failure")
        finally:
            database.close()
        return [
            {
                "post_id": post_id,
                "source_url": f"https://video.twimg.com/{post_id}.mp4",
                "kind": "video",
                "target_path": str(output / "@publisher__42" / f"{post_id}_01.mp4"),
            }
            for post_id in ("501", "502")
        ]

    def test_retry_rows_recover_failed_media(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            rows = self._failed_rows(output)
            database = ArchiveDatabase(output)
            try:
                with (
                    patch("archiver.downloader.download_media", return_value=DownloadReceipt("digest", 5, "video/mp4")),
                    patch("archiver.downloader.time.sleep"),
                ):
                    succeeded, failed_count = retry_media_rows(
                        database, requests.Session(), rows, lambda _message: None
                    )
                self.assertEqual((succeeded, failed_count), (2, 0))
                states = database.connection.execute(
                    "SELECT state FROM media ORDER BY post_id"
                ).fetchall()
                self.assertEqual([row[0] for row in states], ["done", "done"])
            finally:
                database.close()

    def test_retry_rows_abort_immediately_on_rate_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            rows = self._failed_rows(output)
            database = ArchiveDatabase(output)
            response = Mock(status_code=429)
            download = Mock(side_effect=requests.HTTPError("too many requests", response=response))
            try:
                with (
                    patch("archiver.downloader.download_media", download),
                    patch("archiver.downloader.time.sleep"),
                ):
                    with self.assertRaises(RateLimitedError):
                        retry_media_rows(database, requests.Session(), rows, lambda _m: None)
                self.assertEqual(download.call_count, 1)
            finally:
                database.close()

    def test_retry_rows_record_one_403_then_stop_after_the_second(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            rows = self._failed_rows(output)
            database = ArchiveDatabase(output)
            response = Mock(status_code=403)
            download = Mock(side_effect=requests.HTTPError("forbidden", response=response))
            try:
                with (
                    patch("archiver.downloader.download_media", download),
                    patch("archiver.downloader.time.sleep"),
                ):
                    with self.assertRaises(AccessDeniedError):
                        retry_media_rows(database, requests.Session(), rows, lambda _m: None)
                self.assertEqual(download.call_count, 2)
            finally:
                database.close()

    def test_retry_rows_honors_cancel_before_issuing_a_request(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            rows = self._failed_rows(output)
            database = ArchiveDatabase(output)
            download = Mock()
            try:
                with patch("archiver.downloader.download_media", download):
                    with self.assertRaises(DownloadCancelled):
                        retry_media_rows(
                            database,
                            requests.Session(),
                            rows,
                            lambda _m: None,
                            cancelled=lambda: True,
                        )
                self.assertEqual(download.call_count, 0)
            finally:
                database.close()

    def test_failed_media_unlimited_scan_returns_every_row(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            database = ArchiveDatabase(output)
            try:
                database.ensure_archive_owner("archiver")
                for index in range(205):
                    post_id = f"9{index:03d}"
                    tweet = Tweet(
                        post_id, "42", "publisher", "text", "", f"https://x.com/publisher/status/{post_id}", ()
                    )
                    media = Media(f"https://video.twimg.com/{post_id}.mp4", "video", "mp4")
                    database.touch_post(tweet)
                    database.record_media_failure(
                        post_id, media, output / f"{post_id}.mp4", "boom"
                    )
                # The default 200-row window is for UI display only; the retry
                # path must be able to see every failure.
                self.assertEqual(len(database.failed_media()), 200)
                self.assertEqual(len(database.failed_media(limit=None)), 205)
            finally:
                database.close()

    def test_retry_rows_record_ordinary_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            rows = self._failed_rows(output)
            database = ArchiveDatabase(output)
            try:
                with (
                    patch("archiver.downloader.download_media", side_effect=RuntimeError("bad content type")),
                    patch("archiver.downloader.time.sleep"),
                ):
                    succeeded, failed_count = retry_media_rows(
                        database, requests.Session(), rows, lambda _m: None
                    )
                self.assertEqual((succeeded, failed_count), (0, 2))
                row = database.connection.execute(
                    "SELECT attempts, last_error FROM media WHERE post_id = '501'"
                ).fetchone()
                self.assertEqual(row[0], 2)
                self.assertEqual(row[1], "bad content type")
            finally:
                database.close()


class UserTimelineSniffTests(unittest.TestCase):
    def test_user_timeline_payloads_are_recognized_and_home_rejected(self):
        self.assertTrue(is_user_timeline_payload({"data": {"user": {"result": {}}}}))
        self.assertTrue(
            is_user_timeline_payload({"data": {"user_result_by_rest_id": {"result": {}}}})
        )
        self.assertFalse(
            is_user_timeline_payload({"data": {"home": {}, "user_result_by_rest_id": {}}})
        )
        self.assertFalse(is_user_timeline_payload({"data": {"home": {"home_timeline_urt": {}}}}))
        self.assertFalse(is_user_timeline_payload({"data": {}}))
        self.assertFalse(is_user_timeline_payload(None))
        self.assertFalse(is_user_timeline_payload([1, 2]))


class EmbeddedBodyTests(unittest.TestCase):
    @staticmethod
    def _record(**fields) -> dict:
        record = {
            "core": {
                "created_at_ms": fields["created_at_ms"],
                "name": fields["name"],
                "screen_name": fields["screen_name"],
            },
            "created_at_ms": fields["created_at_ms"],
            "display_text_range": [0, 5],
            "full_text": fields["full_text"],
            "hashtag_entities": [],
            "edit_tweet_ids": [fields["post_id"]],
            "user_id_str": fields["user_id"],
        }
        record.update(fields.get("extra", {}))
        return record

    def _body(self) -> str:
        quote_wrapper = self._record(
            created_at_ms=1700000000001, name="乙", screen_name="author_b",
            full_text="quote wrapper", post_id="222", user_id="6",
            extra={
                "quoted_status_permalink": {"expanded": "https://x.com/author_c/status/333"},
                "quoted_tweet_results": {"id": "q1", "rest_id": "333"},
            },
        )
        quoted_inner = self._record(
            created_at_ms=1699999999000, name="丙", screen_name="author_c",
            full_text="quoted text", post_id="333", user_id="7",
        )
        photo_post = self._record(
            created_at_ms=1700000000002, name="作者甲", screen_name="author_a",
            full_text="photo post", post_id="111", user_id="5",
            extra={
                "extended_entities": {"media": [
                    {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/abc.jpg?format=jpg&name=large"},
                    {"type": "photo", "media_url_https": "https://pbs.twimg.com/media/abc.jpg?format=jpg&name=large"},
                ]},
                "note_tweet": {"note_tweet_results": {"id": "n1", "result": {"text": "long note body"}}},
            },
        )
        video_post = self._record(
            created_at_ms=1700000000003, name="丁", screen_name="author_d",
            full_text="video post", post_id="444", user_id="8",
            extra={
                "extended_entities": {"media": [
                    {"type": "video", "video_info": {"variants": [
                        {"bitrate": 832000, "content_type": "application/x-mpegURL", "url": "https://video.twimg.com/hls.m3u8"},
                        {"bitrate": 2176000, "content_type": "video/mp4", "url": "https://video.twimg.com/high.mp4?tag=12"},
                    ]}},
                ]},
            },
        )
        timeline = json.dumps(
            [quote_wrapper, quoted_inner, photo_post, video_post],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return json.dumps({"data": timeline}, ensure_ascii=False)

    def test_extracted_likes_keep_order_and_exclude_quoted_records(self):
        tweets = embedded_likes_from_body(self._body())
        self.assertEqual([tweet.post_id for tweet in tweets], ["222", "111", "444"])

    def test_author_fields_come_from_the_nearest_core_block(self):
        tweets = embedded_likes_from_body(self._body())
        wrapper = tweets[0]
        self.assertEqual((wrapper.author_handle, wrapper.author_id, wrapper.author_name), ("author_b", "6", "乙"))
        self.assertEqual(wrapper.post_url, "https://x.com/author_b/status/222")
        self.assertEqual(wrapper.created_at, "Tue Nov 14 22:13:20 +0000 2023")

    def test_note_text_beats_truncated_full_text_and_media_urls_upgraded(self):
        tweets = embedded_likes_from_body(self._body())
        photo = tweets[1]
        self.assertEqual(photo.text, "long note body")
        self.assertEqual(
            photo.media,
            (Media("https://pbs.twimg.com/media/abc.jpg?format=jpg&name=orig", "image", "jpg"),),
        )
        video = tweets[2]
        self.assertEqual(video.text, "video post")
        self.assertEqual(
            video.media,
            (Media("https://video.twimg.com/high.mp4?tag=12", "video", "mp4"),),
        )

    def test_media_url_stops_before_a_unescaped_closing_quote(self):
        # The history page mixes escaped field names with an unescaped quote
        # after media_url_https; a greedy escaped-string capture would swallow
        # the following JSON and produce a 404 media URL.
        body = self._body().replace(
            'https://pbs.twimg.com/media/abc.jpg?format=jpg&name=large\\"',
            'https://pbs.twimg.com/media/abc.jpg","original_info\\"',
        )
        tweets = embedded_likes_from_body(body)
        photo = next(tweet for tweet in tweets if tweet.post_id == "111")
        self.assertEqual(
            photo.media,
            (Media("https://pbs.twimg.com/media/abc.jpg?name=orig", "image", "jpg"),),
        )

    def test_bodies_without_embedded_tweets_yield_nothing(self):
        self.assertEqual(embedded_likes_from_body(""), [])
        self.assertEqual(embedded_likes_from_body("<html><body>plain</body></html>"), [])

    def test_multi_video_tweet_keeps_best_variant_for_each_video(self):
        record = self._record(
            created_at_ms=1700000000010,
            name="双视频",
            screen_name="author_mv",
            full_text="two videos",
            post_id="555",
            user_id="9",
            extra={
                "extended_entities": {
                    "media": [
                        {
                            "type": "video",
                            "video_info": {
                                "variants": [
                                    {"bitrate": 400000, "content_type": "video/mp4", "url": "https://video.twimg.com/v1_low.mp4"},
                                    {"bitrate": 1200000, "content_type": "video/mp4", "url": "https://video.twimg.com/v1_high.mp4"},
                                ]
                            },
                        },
                        {
                            "type": "video",
                            "video_info": {
                                "variants": [
                                    {"bitrate": 500000, "content_type": "video/mp4", "url": "https://video.twimg.com/v2_low.mp4"},
                                    {"bitrate": 2400000, "content_type": "video/mp4", "url": "https://video.twimg.com/v2_high.mp4"},
                                ]
                            },
                        },
                    ]
                }
            },
        )
        body = json.dumps({"data": json.dumps([record], separators=(",", ":"))})
        tweets = embedded_likes_from_body(body)
        self.assertEqual(len(tweets), 1)
        self.assertEqual(
            [m.source_url for m in tweets[0].media],
            ["https://video.twimg.com/v1_high.mp4", "https://video.twimg.com/v2_high.mp4"],
        )

    def test_edited_tweet_uses_latest_edit_id_and_ignores_mention_screen_name(self):
        record = self._record(
            created_at_ms=1700000000020,
            name="作者",
            screen_name="real_author",
            full_text="edited post",
            post_id="100",
            user_id="10",
        )
        record["edit_tweet_ids"] = ["100", "101"]
        # Simulate a mention/reply screen_name serialized between core and created_at_ms
        raw_inner = json.dumps([record], separators=(",", ":"), ensure_ascii=False).replace(
            '"created_at_ms":1700000000020,"display_text_range"',
            '"in_reply_to_screen_name":"mentioned_other","screen_name":"mentioned_other","created_at_ms":1700000000020,"display_text_range"',
            1,
        )
        body = json.dumps({"data": raw_inner}, ensure_ascii=False)
        tweets = embedded_likes_from_body(body)
        self.assertEqual(len(tweets), 1)
        self.assertEqual(tweets[0].post_id, "101")
        self.assertEqual(tweets[0].author_handle, "real_author")
        self.assertEqual(tweets[0].author_name, "作者")


class LoginStateTests(unittest.TestCase):
    @staticmethod
    def _page_with_probe(probe: object) -> Mock:
        page = Mock()
        page.evaluate.return_value = probe
        return page

    def test_login_detection_works_when_testids_are_stripped(self):
        new_dom = {"account": False, "avatar": True, "compose": True, "login": False, "column": True}
        self.assertEqual(detect_login_state(self._page_with_probe(new_dom)), "logged-in")
        stripped_dom = {"account": False, "avatar": False, "compose": False, "login": True, "column": False}
        self.assertEqual(detect_login_state(self._page_with_probe(stripped_dom)), "logged-out")
        shell_dom = {"account": False, "avatar": False, "compose": False, "login": False, "column": True}
        self.assertEqual(detect_login_state(self._page_with_probe(shell_dom)), "shell-only")

    def test_login_detection_fails_closed_on_broken_pages(self):
        self.assertEqual(detect_login_state(self._page_with_probe(None)), "unknown")
        broken = Mock()
        broken.evaluate.side_effect = RuntimeError("page closed")
        self.assertEqual(detect_login_state(broken), "unknown")

    def test_read_signed_in_handle_scopes_dom_and_normalizes(self):
        page = Mock()
        page.evaluate.return_value = " /@Owner_Name "
        self.assertEqual(read_signed_in_handle(page), "owner_name")
        script = page.evaluate.call_args[0][0]
        self.assertIn('header[role="banner"]', script)
        self.assertNotIn("document.querySelector('img[src*=\"profile_images\"]')", script)


class GraphQLCaptureScopingTests(unittest.TestCase):
    def test_unrelated_graphql_403_and_errors_do_not_abort_hashed_likes_timeline(self):
        likes_payload = {
            "data": {
                "user_result_by_rest_id": {
                    "result": {
                        "favorites_by_time_timeline_v2": {
                            "timeline": {
                                "instructions": [
                                    {
                                        "entries": [
                                            {
                                                "content": {
                                                    "content": {
                                                        "tweet_results": {
                                                            "result": {
                                                                "__typename": "Tweet",
                                                                "rest_id": "9001",
                                                                "core": {
                                                                    "user_results": {
                                                                        "result": {
                                                                            "__typename": "User",
                                                                            "rest_id": "42",
                                                                            "legacy": {"screen_name": "pub"},
                                                                        }
                                                                    }
                                                                },
                                                                "legacy": {"full_text": "ok"},
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        ]
                                    }
                                ]
                            }
                        }
                    }
                }
            }
        }
        handlers: dict[str, list] = {"request": [], "response": []}
        page = Mock()
        page.url = "https://x.com/owner/likes"
        page.on.side_effect = lambda event, fn: handlers[event].append(fn)

        def fake_goto(url: str, **_kwargs):
            # 1) Unrelated GraphQL 403
            r403 = Mock(url="https://x.com/i/api/graphql/xyz/OtherOp", status=403)
            # 2) Unrelated GraphQL payload with non-empty data and rate-limit error
            r_err = Mock(
                url="https://x.com/i/api/graphql/xyz/SidebarOp",
                status=200,
            )
            r_err.json.return_value = {"data": {"viewer": {}}, "errors": [{"code": 88}]}
            # 3) Hashed likes timeline payload (no "likes" in URL)
            r_likes = Mock(
                url="https://x.com/i/api/graphql/abc123/HashOp",
                status=200,
                request=Mock(method="GET", url="https://x.com/i/api/graphql/abc123/HashOp", post_data=""),
            )
            r_likes.json.return_value = likes_payload
            for resp in (r403, r_err, r_likes):
                for fn in handlers["response"]:
                    fn(resp)

        page.goto.side_effect = fake_goto
        context = Mock()
        context.pages = [page]
        context.cookies.return_value = []
        playwright_cm = Mock(__enter__=Mock(return_value=Mock()), __exit__=Mock(return_value=False))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / "archive"
            archiver = LikesArchiver(output, "owner", max_posts=1, log=lambda _m: None)
            with (
                patch("archiver.config.APP_DIR", root),
                patch("archiver.engine.sync_playwright", return_value=playwright_cm),
                patch("archiver.engine.launch_x_browser", return_value=context),
                patch("archiver.engine.extract_user_agent", return_value="UA"),
                patch.object(LikesArchiver, "_archive_posts", return_value=(0, 0, 0)) as archive_mock,
            ):
                archiver.run(automatic=False)
            archive_mock.assert_called_once()
            archived_posts = archive_mock.call_args[0][0]
            self.assertEqual([t.post_id for t in archived_posts], ["9001"])


if __name__ == "__main__":
    unittest.main()
