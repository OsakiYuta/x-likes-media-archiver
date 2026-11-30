"""Core LikesArchiver engine with incremental early-stop and anti-bot pacing."""

from __future__ import annotations

import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import requests
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from archiver.browser import (
    detect_login_state,
    extract_user_agent,
    human_scroll_step,
    launch_x_browser,
    purge_service_worker_cache,
)
from archiver.config import (
    BROWSER_WAIT_SLICE_MS,
    DEFAULT_EARLY_STOP_CONSECUTIVE,
    MAX_CONSECUTIVE_MEDIA_ACCESS_DENIED,
    MEDIA_DELAY_RANGE,
    NAVIGATION_TIMEOUT_MS,
    PROFILE_DIR,
    app_path,
)
from archiver.downloader import (
    GONE_HTTP_CODES,
    download_media,
    make_request_session,
    materialize_existing_media,
)
from archiver.errors import (
    AccessDeniedError,
    DownloadCancelled,
    LikesDataUnavailableError,
    LoginRequiredError,
    RiskControlError,
    media_download_risk_error,
    risk_error_from_api_status,
    risk_error_from_graphql_errors,
    looks_like_challenge,
)
from archiver.parser import (
    Tweet,
    empty_timeline_error,
    likes_response_has_known_structure,
    merge_likes_pages,
    parse_likes_response,
)
from archiver.storage import (
    ArchiveDatabase,
    ArchiveRunLock,
    save_post_metadata,
)


def trailing_archived_streak(database: ArchiveDatabase, ordered_posts: list[Tweet]) -> int:
    """Count trailing consecutive posts that are already fully archived on disk."""
    streak = 0
    for tweet in reversed(ordered_posts):
        if database.is_post_fully_archived(tweet.post_id, [m.source_url for m in tweet.media]):
            streak += 1
        else:
            break
    return streak


class LikesArchiver:
    def __init__(
        self,
        output_dir: Path,
        username: str,
        max_posts: int,
        log: Callable[[str], None],
        *,
        headless: bool = True,
        mode: str = "incremental",
        early_stop_consecutive: int = DEFAULT_EARLY_STOP_CONSECUTIVE,
        proxy_url: str = "",
        user_agent: str = "",
    ):
        self.output_dir = output_dir
        self.username = username.lstrip("@").strip()
        self.max_posts = max_posts
        self.log = log
        self.headless = headless
        self.mode = mode if mode in {"incremental", "deep"} else "incremental"
        self.early_stop_consecutive = max(0, int(early_stop_consecutive))
        self.proxy_url = proxy_url.strip()
        self.user_agent = user_agent.strip()
        self.detected_user_agent = ""
        self.last_gone_count = 0
        self.last_early_stopped = False
        self.cancelled = threading.Event()

    def cancel(self) -> None:
        self.cancelled.set()

    def _wait_for_page(self, page: Any, milliseconds: int) -> bool:
        """Wait in short slices so a cancel never waits for an arbitrary sleep."""
        remaining = milliseconds
        while remaining > 0:
            if self.cancelled.is_set():
                return False
            current = min(BROWSER_WAIT_SLICE_MS, remaining)
            page.wait_for_timeout(current)
            remaining -= current
        return not self.cancelled.is_set()

    def _author_dir(self, tweet: Tweet, database: ArchiveDatabase) -> Path:
        return database.author_folder_for(tweet)

    def _archive_posts(
        self, posts: list[Tweet], browser_cookies: list[dict[str, Any]], database: ArchiveDatabase
    ) -> tuple[int, int, int]:
        import random

        session = make_request_session(
            browser_cookies,
            user_agent=self.detected_user_agent or self.user_agent,
            proxy_url=self.proxy_url,
        )
        new_media = skipped_media = errors = gone_count = 0
        access_denied_streak = 0
        try:
            for post_index, tweet in enumerate(posts, start=1):
                if self.cancelled.is_set():
                    break
                database.touch_post(tweet)
                folder = self._author_dir(tweet, database)
                save_post_metadata(tweet, folder)
                if not tweet.media:
                    self.log(f"[{post_index}/{len(posts)}] {tweet.post_id}: 没有可下载的图片或 MP4 视频")
                    continue
                for media_index, media in enumerate(tweet.media, start=1):
                    if self.cancelled.is_set():
                        break
                    known = database.downloaded_path(tweet.post_id, media.source_url)
                    if known:
                        skipped_media += 1
                        self.log(f"已去重: {known.name}")
                        continue
                    stamp = datetime.now().strftime("%Y%m%d")
                    filename = f"{stamp}_{tweet.post_id}_{media_index:02d}.{media.extension}"
                    target = folder / filename
                    reusable = database.reusable_media(media.source_url)
                    if reusable is not None:
                        source, receipt = reusable
                        try:
                            materialize_existing_media(source, target)
                            database.record_media(tweet.post_id, media, target, receipt)
                            skipped_media += 1
                            self.log(f"已复用本地媒体: {source.name} → {target.name}")
                            continue
                        except OSError as exc:
                            self.log(f"本地媒体复用失败，改为下载: {exc}")
                    try:
                        self.log(f"下载 {media.kind}: @{tweet.author_handle} / {target.name}")
                        receipt = download_media(
                            session, media.source_url, target, cancelled=self.cancelled.is_set
                        )
                        database.record_media(tweet.post_id, media, target, receipt)
                        new_media += 1
                        access_denied_streak = 0
                    except DownloadCancelled:
                        self.log("已取消当前下载，正在停止归档。")
                        self.last_gone_count = gone_count
                        return new_media, skipped_media, errors
                    except requests.RequestException as exc:
                        status_code = getattr(getattr(exc, "response", None), "status_code", None)
                        risk = media_download_risk_error(status_code)
                        if risk is not None:
                            raise risk from exc
                        if status_code in GONE_HTTP_CODES:
                            gone_count += 1
                            database.record_media_gone(
                                tweet.post_id,
                                media,
                                target,
                                f"HTTP {status_code}: 媒体或原帖已失效",
                            )
                            access_denied_streak = 0
                            self.log(f"媒体已失效 (HTTP {status_code})，已标记跳过: {target.name}")
                        else:
                            errors += 1
                            database.record_media_failure(tweet.post_id, media, target, str(exc))
                            self.log(f"下载失败 {target.name}: {exc}")
                            if status_code == 403:
                                access_denied_streak += 1
                                if access_denied_streak >= MAX_CONSECUTIVE_MEDIA_ACCESS_DENIED:
                                    raise AccessDeniedError(
                                        f"媒体连续收到 {access_denied_streak} 次 403，已停止本轮任务以保护账号。"
                                    ) from exc
                            else:
                                access_denied_streak = 0
                    except (OSError, RuntimeError) as exc:
                        errors += 1
                        database.record_media_failure(tweet.post_id, media, target, str(exc))
                        access_denied_streak = 0
                        self.log(f"下载失败 {target.name}: {exc}")
                    if self.cancelled.wait(random.uniform(*MEDIA_DELAY_RANGE)):
                        break
            self.last_gone_count = gone_count
            return new_media, skipped_media, errors
        finally:
            session.close()

    def run(self, automatic: bool = False) -> None:
        if not self.username or not re.fullmatch(r"[A-Za-z0-9_]{1,15}", self.username):
            raise ValueError("请输入自己的 X 用户名（1–15 位字母、数字或下划线，不带 @）。")
        self.output_dir.mkdir(parents=True, exist_ok=True)
        app_path()
        self.last_gone_count = 0
        self.last_early_stopped = False
        with ArchiveRunLock(self.output_dir):
            database = ArchiveDatabase(self.output_dir)
            run_id = ""
            selected: list[Tweet] = []
            new_media = skipped_media = errors = 0
            early_stopped = False
            try:
                database.ensure_archive_owner(self.username)
                run_id = database.start_run(self.username, automatic)
                posts: dict[str, Tweet] = {}
                likes_pages: dict[int, list[Tweet]] = {}
                likes_request_order: dict[str, int] = {}
                next_request_order = 0
                api_status_counts: dict[int, int] = {}
                graphql_errors: list[dict[str, Any]] = []
                parse_failures = 0
                seen_graphql_urls: list[str] = []
                self.log("启动已登录的浏览器会话…")
                with sync_playwright() as playwright:
                    context = launch_x_browser(
                        playwright,
                        headless=self.headless,
                        proxy_url=self.proxy_url,
                        user_agent=self.user_agent,
                    )
                    page = context.pages[0] if context.pages else context.new_page()

                    def likes_request_key(request: Any) -> str:
                        body = getattr(request, "post_data", None) or ""
                        return f"{getattr(request, 'method', 'GET')}\x1f{request.url}\x1f{body}"

                    def capture_request(request: Any) -> None:
                        nonlocal next_request_order
                        url = request.url
                        if "/i/api/graphql/" in url and seen_graphql_urls is not None:
                            if len(seen_graphql_urls) < 12 and url not in seen_graphql_urls:
                                seen_graphql_urls.append(url)
                                self.log(f"观测到 GraphQL 请求: {url.split('/i/api/graphql/')[-1][:90]}")
                        if "/i/api/graphql/" not in url or "Likes" not in url:
                            return
                        key = likes_request_key(request)
                        if key not in likes_request_order:
                            likes_request_order[key] = next_request_order
                            next_request_order += 1

                    def capture_response(response: Any) -> None:
                        nonlocal parse_failures, next_request_order
                        url = response.url
                        if "/i/api/graphql/" not in url or "Likes" not in url:
                            return
                        if response.status >= 400:
                            api_status_counts[response.status] = api_status_counts.get(response.status, 0) + 1
                            if response.status not in {401, 403, 429}:
                                self.log(f"X Likes 接口返回异常状态码 HTTP {response.status}")
                            return
                        try:
                            payload = response.json()
                        except Exception as exc:
                            parse_failures += 1
                            self.log(f"无法解析一页点赞数据: {exc}")
                            return
                        if isinstance(payload, dict) and isinstance(payload.get("errors"), list):
                            graphql_errors.extend(
                                item for item in payload["errors"] if isinstance(item, dict)
                            )
                        key = likes_request_key(response.request)
                        sequence = likes_request_order.get(key)
                        if sequence is None:
                            sequence = next_request_order
                            likes_request_order[key] = sequence
                            next_request_order += 1
                        parsed = parse_likes_response(payload)
                        if not parsed and not likes_response_has_known_structure(payload):
                            parse_failures += 1
                            self.log("一页点赞数据的结构无法识别，按解析失败处理。")
                            return
                        likes_pages[sequence] = parsed
                        for tweet in parsed:
                            posts[tweet.post_id] = tweet

                    def risk_error() -> RiskControlError | None:
                        return risk_error_from_api_status(api_status_counts) or (
                            risk_error_from_graphql_errors(graphql_errors)
                        )

                    page.on("request", capture_request)
                    page.on("response", capture_response)
                    try:
                        self.log(f"打开 @{self.username} 的点赞页…")
                        try:
                            page.goto(
                                f"https://x.com/{self.username}/likes",
                                wait_until="domcontentloaded",
                                timeout=NAVIGATION_TIMEOUT_MS,
                            )
                        except PlaywrightError as exc:
                            if "Download is starting" not in str(exc):
                                raise
                            # The page answered the navigation with a download.
                            # Drop the stale site cache and reload once so a
                            # single bad browser state cannot fail the run.
                            self.log("页面被当作下载处理，正在清理站点缓存后重试一次…")
                            purge_service_worker_cache(PROFILE_DIR)
                            page.goto(
                                f"https://x.com/{self.username}/likes",
                                wait_until="domcontentloaded",
                                timeout=NAVIGATION_TIMEOUT_MS,
                            )
                        ua = extract_user_agent(page)
                        if ua:
                            self.detected_user_agent = ua
                        if not self._wait_for_page(page, 3_000):
                            self.log("已在页面加载阶段收到取消请求，正在安全关闭浏览器会话。")
                        if not self.cancelled.is_set():
                            if looks_like_challenge(page.url):
                                raise LoginRequiredError(
                                    "当前浏览器未登录 X。请先粘贴 Cookie 导入登录。"
                                )
                            challenge = risk_error()
                            if challenge is not None:
                                raise challenge

                            no_new_rounds = 0
                            previous_count = 0
                            max_rounds = 10_000 if self.max_posts == 0 else max(12, self.max_posts // 3 + 8)
                            for round_number in range(max_rounds):
                                if self.cancelled.is_set():
                                    break
                                challenge = risk_error()
                                if challenge is not None:
                                    raise challenge
                                if not self._wait_for_page(page, 1_500):
                                    break
                                challenge = risk_error()
                                if challenge is not None:
                                    raise challenge

                                ordered = merge_likes_pages(likes_pages)
                                current_count = len(ordered)
                                self.log(f"已发现 {current_count} 条点赞帖子（第 {round_number + 1} 轮）")

                                if (
                                    self.mode == "incremental"
                                    and self.early_stop_consecutive > 0
                                    and ordered
                                    and trailing_archived_streak(database, ordered) >= self.early_stop_consecutive
                                ):
                                    early_stopped = True
                                    self.log(
                                        f"已连续匹配 {self.early_stop_consecutive} 条历史已归档帖子，触发增量早停（停止继续翻页）。"
                                    )
                                    break

                                if self.max_posts and current_count >= self.max_posts:
                                    break

                                if round_number > 0:
                                    if current_count == previous_count:
                                        no_new_rounds += 1
                                    else:
                                        no_new_rounds = 0
                                    if no_new_rounds >= 4:
                                        self.log("点赞页不再加载新内容，结束发现阶段。")
                                        break
                                previous_count = current_count

                                if not human_scroll_step(page, lambda ms: self._wait_for_page(page, ms)):
                                    break

                        selected = merge_likes_pages(likes_pages)
                        if self.max_posts:
                            selected = selected[: self.max_posts]
                        if not selected and not self.cancelled.is_set() and not likes_pages:
                            # No timeline request was ever seen. Give the page
                            # one clean reload with a fresh Service Worker scope
                            # before reporting that the session is unusable.
                            self.log("未捕获到点赞时间线，正在清理站点缓存后重新加载一次…")
                            purge_service_worker_cache(PROFILE_DIR)
                            try:
                                page.goto(
                                    "https://x.com/home",
                                    wait_until="domcontentloaded",
                                    timeout=NAVIGATION_TIMEOUT_MS,
                                )
                                self._wait_for_page(page, 2_500)
                                page.goto(
                                    f"https://x.com/{self.username}/likes",
                                    wait_until="domcontentloaded",
                                    timeout=NAVIGATION_TIMEOUT_MS,
                                )
                                self._wait_for_page(page, 4_000)
                            except PlaywrightError as exc:
                                self.log(f"重新加载失败: {exc}")
                            selected = merge_likes_pages(likes_pages)
                            if self.max_posts:
                                selected = selected[: self.max_posts]
                            self.log(f"重新加载后已发现 {len(selected)} 条点赞帖子。")
                        if not selected and not self.cancelled.is_set() and not likes_pages:
                            # Still no timeline request at all: the page never
                            # reached the signed-in app shell. This is a broken
                            # or expired session, not a risk-control signal, so
                            # it must not pause automatic archiving.
                            login_marker = detect_login_state(page)
                            self.log(f"页面登录状态诊断：{login_marker}；页面地址 {page.url[:80]}")
                            raise RuntimeError(
                                f"页面已打开但未渲染出 X 时间线（诊断：{login_marker}）。"
                                "请确认账号与网络正常，或重新导入 Cookie 后重试。"
                            )
                        if not self.cancelled.is_set():
                            challenge = risk_error()
                            if challenge is not None:
                                raise challenge
                            if not selected:
                                empty_error = empty_timeline_error(likes_pages, parse_failures)
                                if empty_error is not None:
                                    raise empty_error
                                self.log("点赞时间线没有可归档的内容，本次运行完成。")
                        if selected and not self.cancelled.is_set():
                            self.log(f"开始归档 {len(selected)} 条帖子…")
                        cookies = context.cookies()
                    finally:
                        context.close()

                if selected and not self.cancelled.is_set():
                    new_media, skipped_media, errors = self._archive_posts(selected, cookies, database)
                self.last_early_stopped = early_stopped
                if self.cancelled.is_set():
                    database.finish_run(
                        run_id,
                        state="cancelled",
                        posts_found=len(selected),
                        media_downloaded=new_media,
                        media_skipped=skipped_media,
                        media_failed=errors,
                        media_gone=self.last_gone_count,
                        early_stopped=early_stopped,
                        detail="用户取消",
                    )
                    self.log(f"已取消。新增 {new_media}，去重跳过 {skipped_media}，失败 {errors}。")
                else:
                    run_state = "completed_with_errors" if errors else "completed"
                    detail = "增量早停" if early_stopped else ("深度补扫" if self.mode == "deep" else "")
                    database.finish_run(
                        run_id,
                        state=run_state,
                        posts_found=len(selected),
                        media_downloaded=new_media,
                        media_skipped=skipped_media,
                        media_failed=errors,
                        media_gone=self.last_gone_count,
                        early_stopped=early_stopped,
                        detail=detail,
                    )
                    self.log(
                        f"完成。新增 {new_media} 个媒体文件，去重跳过 {skipped_media} 个，"
                        f"失效跳过 {self.last_gone_count} 个，失败 {errors} 个。"
                    )
            except Exception as exc:
                if run_id:
                    database.finish_run(
                        run_id,
                        state="failed",
                        posts_found=len(selected),
                        media_downloaded=new_media,
                        media_skipped=skipped_media,
                        media_failed=errors,
                        media_gone=self.last_gone_count,
                        early_stopped=early_stopped,
                        detail=str(exc),
                    )
                raise
            finally:
                database.close()
