"""Reliable media downloader with exponential backoff and retry helpers."""

from __future__ import annotations

import hashlib
import os
import random
import shutil
import time
from pathlib import Path
from typing import Any, Callable

import requests

from archiver.config import (
    DEFAULT_USER_AGENT,
    MAX_CONSECUTIVE_MEDIA_ACCESS_DENIED,
    MAX_MEDIA_BYTES,
    MEDIA_CONNECT_TIMEOUT_SECONDS,
    MEDIA_DELAY_RANGE,
    MEDIA_READ_TIMEOUT_SECONDS,
)
from archiver.errors import (
    AccessDeniedError,
    DownloadCancelled,
    media_download_risk_error,
)
from archiver.parser import DownloadReceipt, Media
from archiver.storage import ArchiveDatabase, ArchiveRunLock, resolve_media_path

TRANSIENT_HTTP_CODES = frozenset({500, 502, 503, 504})
GONE_HTTP_CODES = frozenset({404, 410})
MAX_DOWNLOAD_ATTEMPTS = 3


def make_request_session(
    cookies: list[dict[str, Any]],
    *,
    user_agent: str = "",
    proxy_url: str = "",
) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": user_agent.strip() or DEFAULT_USER_AGENT,
            "Referer": "https://x.com/",
        }
    )
    proxy = proxy_url.strip()
    if proxy:
        session.proxies.update({"http": proxy, "https": proxy})
    for cookie in cookies:
        if cookie.get("name") and cookie.get("value"):
            session.cookies.set(
                cookie["name"],
                cookie["value"],
                domain=cookie.get("domain") or None,
                path=cookie.get("path") or "/",
            )
    return session


def _sleep_cancelable(seconds: float, cancelled: Callable[[], bool] | None, cancel_message: str) -> None:
    if seconds <= 0:
        return
    if cancelled is None:
        time.sleep(seconds)
        return
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if cancelled():
            raise DownloadCancelled(cancel_message)
        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))


def _download_once(
    session: requests.Session,
    source: str,
    target: Path,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> DownloadReceipt:
    if cancelled and cancelled():
        raise DownloadCancelled("下载已取消")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".part")
    digest = hashlib.sha256()
    byte_size = 0
    try:
        with session.get(
            source,
            stream=True,
            timeout=(MEDIA_CONNECT_TIMEOUT_SECONDS, MEDIA_READ_TIMEOUT_SECONDS),
        ) as response:
            response.raise_for_status()
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type.startswith("text/") or content_type in {"application/json", "application/xml"}:
                raise RuntimeError(f"服务器返回的不是媒体文件（Content-Type: {content_type or '未知'}）")
            expected_size = response.headers.get("Content-Length")
            with temporary.open("wb") as file:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if cancelled and cancelled():
                        raise DownloadCancelled("下载已取消")
                    if chunk:
                        file.write(chunk)
                        digest.update(chunk)
                        byte_size += len(chunk)
                        if byte_size > MAX_MEDIA_BYTES:
                            raise RuntimeError(
                                f"媒体文件超过 {MAX_MEDIA_BYTES // (1024 * 1024)} MB 上限，已中止下载"
                            )
            if byte_size == 0:
                raise RuntimeError("媒体响应为空，未写入文件")
            if expected_size and expected_size.isdigit() and byte_size != int(expected_size):
                raise OSError(f"媒体文件长度不完整：应为 {expected_size} 字节，实际为 {byte_size} 字节")
        temporary.replace(target)
        return DownloadReceipt(digest.hexdigest(), byte_size, content_type)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _is_transient_exception(exc: Exception) -> bool:
    if isinstance(exc, (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError)):
        return True
    if isinstance(exc, requests.HTTPError):
        status = getattr(getattr(exc, "response", None), "status_code", None)
        return status in TRANSIENT_HTTP_CODES
    if isinstance(exc, OSError):
        return True
    return False


def download_media(
    session: requests.Session,
    source: str,
    target: Path,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> DownloadReceipt:
    """Download atomically with transient retry backoff and cooperative cancel."""
    for attempt in range(1, MAX_DOWNLOAD_ATTEMPTS + 1):
        try:
            return _download_once(session, source, target, cancelled=cancelled)
        except DownloadCancelled:
            raise
        except Exception as exc:
            if attempt < MAX_DOWNLOAD_ATTEMPTS and _is_transient_exception(exc):
                backoff = (1.5 * (2 ** (attempt - 1))) + random.uniform(0.2, 0.8)
                _sleep_cancelable(backoff, cancelled, "下载已取消")
                continue
            raise
    raise RuntimeError("媒体下载失败")


def materialize_existing_media(source: Path, target: Path) -> None:
    """Atomically expose an existing local media file at another archive path."""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".part")
    temporary.unlink(missing_ok=True)
    try:
        try:
            os.link(source, temporary)
        except OSError:
            shutil.copy2(source, temporary)
        temporary.replace(target)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def retry_media_rows(
    database: ArchiveDatabase,
    session: requests.Session,
    rows: list[dict[str, Any]],
    log: Callable[[str], None],
    *,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[int, int]:
    """Re-download failed media rows without touching x.com, aborting on risk control."""
    succeeded = failed_count = 0
    access_denied_streak = 0
    for index, row in enumerate(rows, start=1):
        if cancelled and cancelled():
            raise DownloadCancelled("重试已取消")
        target = resolve_media_path(database.output_dir, str(row["target_path"]))
        media = Media(row["source_url"], row["kind"], target.suffix.lstrip(".") or "jpg")
        try:
            log(f"[{index}/{len(rows)}] 重试下载 {target.name}")
            receipt = download_media(session, row["source_url"], target, cancelled=cancelled)
            database.record_media(row["post_id"], media, target, receipt)
            succeeded += 1
            access_denied_streak = 0
            log(f"重试成功: {target.name}")
        except DownloadCancelled:
            raise
        except requests.RequestException as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            risk = media_download_risk_error(status_code)
            if risk is not None:
                raise risk from exc
            if status_code in GONE_HTTP_CODES:
                database.record_media_gone(
                    row["post_id"], media, target, f"HTTP {status_code}: 媒体或原帖已失效"
                )
                access_denied_streak = 0
                log(f"永久失效 (HTTP {status_code}): {target.name}")
            else:
                failed_count += 1
                database.record_media_failure(row["post_id"], media, target, str(exc))
                log(f"重试失败 {target.name}: {exc}")
                if status_code == 403:
                    access_denied_streak += 1
                    if access_denied_streak >= MAX_CONSECUTIVE_MEDIA_ACCESS_DENIED:
                        raise AccessDeniedError(
                            f"媒体连续收到 {access_denied_streak} 次 403，已停止重试以保护账号。"
                        ) from exc
                else:
                    access_denied_streak = 0
        except (OSError, RuntimeError) as exc:
            failed_count += 1
            database.record_media_failure(row["post_id"], media, target, str(exc))
            access_denied_streak = 0
            log(f"重试失败 {target.name}: {exc}")
        _sleep_cancelable(random.uniform(*MEDIA_DELAY_RANGE), cancelled, "重试已取消")
    return succeeded, failed_count


def retry_failed_media(
    output_dir: Path,
    log: Callable[[str], None],
    *,
    cancelled: Callable[[], bool] | None = None,
    proxy_url: str = "",
    user_agent: str = "",
) -> tuple[int, int]:
    """Retry every failed media row directly via CDN without launching a browser."""
    with ArchiveRunLock(output_dir):
        database = ArchiveDatabase(output_dir)
        run_id = ""
        succeeded = failed_count = 0
        try:
            if cancelled and cancelled():
                raise DownloadCancelled("重试已取消")
            username = database.get_meta("archive_username") or ""
            if not username:
                raise ValueError("此归档尚未绑定账号，请先完成一次归档。")
            rows = database.failed_media(limit=None)
            if not rows:
                log("没有需要重试的失败项。")
                return 0, 0
            log(f"找到 {len(rows)} 个失败项，直接通过 CDN 重试（不访问 x.com）…")
            run_id = database.start_run(username, automatic=False)
            session = make_request_session([], user_agent=user_agent, proxy_url=proxy_url)
            try:
                succeeded, failed_count = retry_media_rows(
                    database, session, rows, log, cancelled=cancelled
                )
            finally:
                session.close()
            state = "completed_with_errors" if failed_count else "completed"
            database.finish_run(
                run_id,
                state=state,
                posts_found=0,
                media_downloaded=succeeded,
                media_skipped=0,
                media_failed=failed_count,
                detail="手动重试失败项",
            )
            return succeeded, failed_count
        except DownloadCancelled:
            if run_id:
                database.finish_run(
                    run_id,
                    state="cancelled",
                    posts_found=0,
                    media_downloaded=succeeded,
                    media_skipped=0,
                    media_failed=failed_count,
                    detail="用户取消失败项重试",
                )
            log(f"已取消重试。成功 {succeeded} 项，仍失败 {failed_count} 项。")
            raise
        except Exception as exc:
            if run_id:
                database.finish_run(
                    run_id,
                    state="failed",
                    posts_found=0,
                    media_downloaded=succeeded,
                    media_skipped=0,
                    media_failed=failed_count,
                    detail=str(exc),
                )
            raise
        finally:
            database.close()
