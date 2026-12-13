"""Isolated subprocess worker entry point communicating via JSON lines."""

from __future__ import annotations

import json
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from archiver.browser import import_cookie_header_with_meta, verify_firefox_login
from archiver.config import DEFAULT_EARLY_STOP_CONSECUTIVE, DEFAULT_MAX_POSTS, append_log_file
from archiver.downloader import retry_failed_media
from archiver.engine import LikesArchiver
from archiver.errors import (
    DownloadCancelled,
    LoginRequiredError,
    RiskControlError,
)
from archiver.firefox_cookies import FirefoxCookieError, read_firefox_session
from archiver.storage import backup_database, restore_database, verify_local_archive


def _emit(event_type: str, **payload: Any) -> None:
    line = json.dumps({"type": event_type, **payload}, ensure_ascii=False)
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _log(message: str) -> None:
    append_log_file(message)
    _emit("log", message=message)


def run_worker_cli(action: str) -> int:
    """Execute one isolated task specified via JSON on stdin."""
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError("Worker 任务参数格式无效")
    except Exception as exc:
        _emit("error", message=f"无法读取任务参数: {exc}")
        return 1

    cancel_file_text = str(payload.get("cancel_file") or "").strip()
    cancel_file = Path(cancel_file_text) if cancel_file_text else None
    cancel_event = threading.Event()
    stop_watcher = threading.Event()
    archiver_ref: list[LikesArchiver] = []

    def watch_cancel() -> None:
        if cancel_file is None:
            return
        while not stop_watcher.wait(0.2):
            if cancel_file.exists():
                cancel_event.set()
                if archiver_ref:
                    archiver_ref[0].cancel()
                break

    watcher = threading.Thread(target=watch_cancel, daemon=True, name="worker-cancel-watcher")
    watcher.start()

    try:
        if action == "sync":
            output_dir = Path(str(payload["output_dir"]))
            username = str(payload["username"])
            max_posts = int(payload.get("max_posts", DEFAULT_MAX_POSTS))
            mode = str(payload.get("mode", "incremental"))
            automatic = bool(payload.get("automatic", False))
            early_stop = int(payload.get("early_stop_consecutive", DEFAULT_EARLY_STOP_CONSECUTIVE))
            proxy_url = str(payload.get("proxy_url") or "")
            user_agent = str(payload.get("user_agent") or "")
            cookie_source = str(payload.get("cookie_source") or "manual")
            firefox_profile_path = str(payload.get("firefox_profile_path") or "")
            firefox_account_id = str(payload.get("firefox_account_id") or "")
            archiver = LikesArchiver(
                output_dir,
                username,
                max_posts,
                _log,
                headless=True,
                mode=mode,
                early_stop_consecutive=early_stop,
                proxy_url=proxy_url,
                user_agent=user_agent,
                cookie_source=cookie_source,
                firefox_profile_path=firefox_profile_path,
                firefox_expected_user_id=firefox_account_id,
            )
            archiver_ref.append(archiver)
            archiver.run(automatic=automatic)
            _emit(
                "result",
                data={
                    "cancelled": archiver.cancelled.is_set(),
                    "early_stopped": archiver.last_early_stopped,
                    "detected_user_agent": archiver.detected_user_agent,
                    "firefox_user_id": archiver.firefox_user_id,
                    "firefox_screen_name": archiver.detected_screen_name
                    or (archiver.username if archiver.cookie_source == "firefox" else ""),
                },
            )
            return 0

        if action == "import_cookie":
            cookie_text = str(payload.get("cookie_text") or "")
            username = str(payload.get("username") or "")
            proxy_url = str(payload.get("proxy_url") or "")
            count, detected_ua = import_cookie_header_with_meta(
                cookie_text, username, _log, proxy_url=proxy_url
            )
            _emit("result", data={"count": count, "detected_user_agent": detected_ua})
            return 0

        if action == "verify_firefox":
            profile_path = str(payload.get("firefox_profile_path") or "")
            username = str(payload.get("username") or "")
            proxy_url = str(payload.get("proxy_url") or "")
            session = read_firefox_session(profile_path)
            _log(f"Firefox profile：{session.profile_dir}（UID {session.user_id}）")
            try:
                screen_name, detected_ua = verify_firefox_login(
                    session, username, _log, proxy_url=proxy_url
                )
            except LoginRequiredError as exc:
                # A failed verification is a configuration problem, not an X
                # risk signal, so it must not pause automatic archiving.
                raise RuntimeError(str(exc)) from exc
            _emit(
                "result",
                data={
                    "screen_name": screen_name,
                    "user_id": session.user_id,
                    "detected_user_agent": detected_ua,
                },
            )
            return 0

        if action == "retry_failed":
            output_dir = Path(str(payload["output_dir"]))
            proxy_url = str(payload.get("proxy_url") or "")
            user_agent = str(payload.get("user_agent") or "")
            succeeded, failed = retry_failed_media(
                output_dir,
                _log,
                cancelled=cancel_event.is_set,
                proxy_url=proxy_url,
                user_agent=user_agent,
            )
            _emit("result", data={"succeeded": succeeded, "failed": failed})
            return 0

        if action == "verify":
            output_dir = Path(str(payload["output_dir"]))
            result = verify_local_archive(output_dir, _log)
            _emit("result", data=asdict(result))
            return 0

        if action == "backup":
            if cancel_event.is_set():
                raise DownloadCancelled("任务已取消")
            output_dir = Path(str(payload["output_dir"]))
            target = backup_database(output_dir)
            _emit("result", data={"target": str(target)})
            return 0

        if action == "restore":
            if cancel_event.is_set():
                raise DownloadCancelled("任务已取消")
            output_dir = Path(str(payload["output_dir"]))
            backup_path = Path(str(payload["backup_path"]))
            restore_database(output_dir, backup_path)
            _emit("result", data={"restored": True})
            return 0

        _emit("error", message=f"未知 worker 动作: {action}")
        return 1

    except DownloadCancelled as exc:
        _emit("cancelled", message=str(exc))
        return 0
    except (LoginRequiredError, FirefoxCookieError) as exc:
        archiver = archiver_ref[0] if archiver_ref else None
        if archiver is not None and archiver.cookie_source == "firefox":
            _emit(
                "login_expired",
                message=str(exc),
                data={
                    "fingerprint": archiver.firefox_fingerprint,
                    "profile_path": archiver.firefox_profile_path,
                },
            )
            return 2
        if isinstance(exc, RiskControlError):
            _emit("risk_control", message=str(exc))
            return 2
        _emit("error", message=str(exc))
        return 1
    except RiskControlError as exc:
        _emit("risk_control", message=str(exc))
        return 2
    except Exception as exc:
        _emit("error", message=str(exc))
        return 1
    finally:
        stop_watcher.set()
        if cancel_file is not None:
            try:
                cancel_file.unlink(missing_ok=True)
            except OSError:
                pass
        time.sleep(0.02)
