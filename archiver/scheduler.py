"""Background scheduler, subprocess isolation, timeout watchdog, and event bus."""

from __future__ import annotations

import json
import os
import queue
import random
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from archiver import __version__
from archiver.config import (
    APP_DIR,
    DEFAULT_EARLY_STOP_CONSECUTIVE,
    DEFAULT_INTERVAL_MINUTES,
    DEFAULT_JITTER_RATIO,
    DEFAULT_MAX_POSTS,
    DEFAULT_RUN_TIMEOUT_SECONDS,
    PROFILE_DIR,
    append_log_file,
    load_settings,
    program_command,
    resolve_user_profile_env,
    tail_log_lines,
    update_settings,
)
from archiver.notifier import send_webhook_notification
from archiver.startup import read_autostart_state, set_autostart
from archiver.storage import ensure_database_upgraded, read_archive_insights
from archiver.updater import UpdateChecker
from archiver.firefox_cookies import (
    FirefoxCookieError,
    read_firefox_session,
    resolve_profile_dir,
)

SCHEDULER_TICK_SECONDS = 15
SUBPROCESS_GRACE_SECONDS = 15
LOGIN_WATCH_INTERVAL_SECONDS = 60


def _parse_hhmm(text: str, default_minutes: int) -> int:
    match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", str(text or ""))
    if not match:
        return default_minutes
    hour, minute = int(match.group(1)), int(match.group(2))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour * 60 + minute
    return default_minutes


def is_in_quiet_hours(moment: datetime, quiet_start: str, quiet_end: str) -> bool:
    """Return True if local time of `moment` falls inside [quiet_start, quiet_end)."""
    start_mins = _parse_hhmm(quiet_start, 60)
    end_mins = _parse_hhmm(quiet_end, 480)
    if start_mins == end_mins:
        return False
    current_mins = moment.hour * 60 + moment.minute
    if start_mins < end_mins:
        return start_mins <= current_mins < end_mins
    return current_mins >= start_mins or current_mins < end_mins


def compute_next_run_time(
    now: datetime,
    interval_minutes: int,
    jitter_ratio: float = DEFAULT_JITTER_RATIO,
    quiet_enabled: bool = True,
    quiet_start: str = "01:00",
    quiet_end: str = "08:00",
) -> datetime:
    """Calculate the next automatic run slot with jitter and quiet-hours deferral."""
    base_seconds = max(300, int(interval_minutes) * 60)
    ratio = max(0.0, min(0.5, float(jitter_ratio)))
    jittered_seconds = max(300.0, base_seconds * random.uniform(1.0 - ratio, 1.0 + ratio))
    candidate = now + timedelta(seconds=jittered_seconds)

    if quiet_enabled and is_in_quiet_hours(candidate, quiet_start, quiet_end):
        end_mins = _parse_hhmm(quiet_end, 480)
        end_hour, end_minute = divmod(end_mins, 60)
        wake = candidate.replace(hour=end_hour, minute=end_minute, second=0, microsecond=0)
        if wake <= candidate:
            wake += timedelta(days=1)
        candidate = wake + timedelta(minutes=random.randint(5, 25))
    return candidate


def kill_process_tree(pid: int) -> None:
    """Force-terminate a subprocess and its Chromium children on Windows."""
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass


class ArchiverService:
    """Long-lived controller managing isolated worker subprocesses and scheduling."""

    def __init__(self, *, start_scheduler: bool = True):
        self._lock = threading.RLock()
        self._settings = load_settings()
        self._logs: deque[str] = deque(tail_log_lines(200), maxlen=300)
        self._subscribers: list[queue.Queue[tuple[str, Any]]] = []
        self._active_task: dict[str, Any] | None = None
        self._active_process: subprocess.Popen[str] | None = None
        self._cancel_file: Path | None = None
        self._worker_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._scheduler_thread: threading.Thread | None = None
        self.next_auto_run: datetime | None = None
        self._last_task_summary: dict[str, Any] | None = None
        self._update_checker = UpdateChecker(current_version=__version__)
        self._update_thread: threading.Thread | None = None
        self._cookie_source_error = ""
        self._login_watch: dict[str, Any] | None = None

        if self._settings.get("output_dir"):
            ensure_database_upgraded(Path(str(self._settings["output_dir"])))

        try:
            self._reconcile_autostart_flag()
        except Exception as exc:
            append_log_file(f"开机启动状态同步失败：{exc}")

        self._validate_cookie_source_unlocked(announce=True)
        firefox_mode = str(self._settings.get("cookie_source") or "manual") == "firefox"
        if firefox_mode and (self._settings.get("login_paused") or self._cookie_source_error):
            self._login_watch = {
                "fingerprint": str(self._settings.get("login_pause_fingerprint") or ""),
                "last_checked": 0.0,
                "error": "",
            }
        if (
            self._settings.get("auto_enabled")
            and not self._settings.get("risk_paused")
            and not self._settings.get("login_paused")
            and not self._cookie_source_error
        ):
            self._schedule_next_unlocked()

        if start_scheduler:
            self._maybe_trigger_background_update_check()
            self._scheduler_thread = threading.Thread(
                target=self._scheduler_loop,
                name="x-likes-service-scheduler",
                daemon=True,
            )
            self._scheduler_thread.start()

    def is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def get_password_hash(self) -> str:
        with self._lock:
            return str(self._settings.get("access_password_hash") or "")

    def stop(self) -> None:
        self._stop_event.set()
        self.cancel_active_task()

    def subscribe(self) -> queue.Queue[tuple[str, Any]]:
        q: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=256)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[tuple[str, Any]]) -> None:
        with self._lock:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass

    def _broadcast(self, event_name: str, payload: Any) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for q in subscribers:
            try:
                q.put_nowait((event_name, payload))
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait((event_name, payload))
                except queue.Empty:
                    pass

    def _append_log(self, message: str, *, persist: bool = True) -> None:
        if persist:
            append_log_file(message)
        stamped = f"{datetime.now().strftime('%H:%M:%S')}  {message}"
        with self._lock:
            self._logs.append(stamped)
        self._broadcast("log", {"line": stamped})

    def output_dir(self) -> str:
        """Return the configured archive directory without querying OS task state."""
        with self._lock:
            return str(self._settings.get("output_dir") or "").strip()

    def get_settings(self) -> dict[str, Any]:
        with self._lock:
            data = dict(self._settings)
        data["has_password"] = bool(data.pop("access_password_hash", ""))
        data.pop("firefox_account_id", None)
        data.pop("login_pause_fingerprint", None)
        autostart = read_autostart_state()
        data["autostart_registered"] = bool(autostart.get("registered"))
        data["autostart_enabled"] = bool(data.get("autostart_enabled"))
        data["autostart_logon_type"] = (
            str(autostart.get("logon_type") or "") if autostart.get("registered") else ""
        )
        data["tray_autostart_registered"] = bool(autostart.get("tray_registered"))
        return data

    def _reconcile_autostart_flag(self) -> None:
        """Align the persisted flag with the registered task on service start."""
        autostart = read_autostart_state(cached=False)
        registered = bool(autostart.get("registered"))
        live_enabled = registered and bool(autostart.get("enabled"))
        with self._lock:
            current = bool(self._settings.get("autostart_enabled"))
            if not registered and current:
                self._settings = update_settings({"autostart_enabled": False})
            elif live_enabled and not current:
                self._settings = update_settings({"autostart_enabled": True})

    def set_autostart(self, enabled: bool) -> tuple[bool, str]:
        ok, message = set_autostart(enabled)
        if ok:
            with self._lock:
                self._settings = update_settings({"autostart_enabled": bool(enabled)})
        return ok, message

    def _validate_cookie_source_unlocked(self, *, announce: bool = False) -> None:
        """Validate the Firefox source without launching a browser."""
        source = str(self._settings.get("cookie_source") or "manual")
        if source != "firefox":
            self._cookie_source_error = ""
            return
        try:
            session = read_firefox_session(str(self._settings.get("firefox_profile_path") or ""))
        except FirefoxCookieError as exc:
            message = str(exc)
            if message != self._cookie_source_error:
                append_log_file(f"Firefox 登录来源不可用：{message}")
            self._cookie_source_error = message
            return
        bound_id = str(self._settings.get("firefox_account_id") or "")
        bound_name = str(self._settings.get("firefox_account_screen_name") or "")
        if bound_id and session.user_id != bound_id:
            message = (
                f"Firefox profile 当前登录账号（UID {session.user_id}）与已绑定账号"
                f"@{bound_name or '未知'}（UID {bound_id}）不一致，已拒绝归档。"
            )
            if message != self._cookie_source_error:
                append_log_file(f"Firefox 登录来源不可用：{message}")
            self._cookie_source_error = message
            return
        recovered = bool(self._cookie_source_error)
        self._cookie_source_error = ""
        if not (announce or recovered):
            return
        if bound_name:
            append_log_file(
                f"登录来源：Firefox profile {session.profile_dir}；"
                f"登录账号 @{bound_name}（UID {session.user_id}，twid 校验通过）。"
            )
        else:
            append_log_file(
                f"登录来源：Firefox profile {session.profile_dir}；"
                "尚未绑定账号，首次同步或手动校验后绑定。"
            )

    def _arm_login_watch_unlocked(self, fingerprint: str) -> None:
        self._login_watch = {
            "fingerprint": str(fingerprint or ""),
            "last_checked": 0.0,
            "error": "",
        }

    def _check_login_watch_unlocked(self) -> None:
        """Recover automatically once the Firefox profile has a usable session.

        Polling the cookie database is cheap and silent; a full request is only
        made again after the token fingerprint actually changes, so a failed
        login never turns into a 3-minute retry loop against X.
        """
        if self._login_watch is None:
            return
        now = time.monotonic()
        if now - float(self._login_watch.get("last_checked") or 0.0) < LOGIN_WATCH_INTERVAL_SECONDS:
            return
        self._login_watch["last_checked"] = now
        path = str(self._settings.get("firefox_profile_path") or "")
        try:
            session = read_firefox_session(path)
        except FirefoxCookieError as exc:
            message = str(exc)
            if message != self._login_watch.get("error"):
                self._login_watch["error"] = message
                self._append_log(f"等待 Firefox 登录态恢复：{message}")
            return
        same_fingerprint = session.fingerprint == self._login_watch.get("fingerprint")
        expected_id = str(self._settings.get("firefox_account_id") or "")
        if expected_id and session.user_id != expected_id:
            bound_name = str(self._settings.get("firefox_account_screen_name") or "")
            mismatch_key = f"{session.fingerprint}:{session.user_id}"
            if self._login_watch.get("error") != mismatch_key:
                self._login_watch["error"] = mismatch_key
                self._append_log(
                    f"Firefox 已重新登录，但账号（UID {session.user_id}）与绑定账号"
                    f"@{bound_name or '未知'} 不一致，仍需人工处理。"
                )
            self._login_watch["fingerprint"] = session.fingerprint
            return
        if same_fingerprint:
            if self._settings.get("login_paused") or not self._cookie_source_error:
                return
        if self._settings.get("login_paused"):
            self._append_log("检测到 Firefox 登录态已更新，正在恢复自动同步。")
            self._settings = update_settings(
                {
                    "login_paused": False,
                    "login_pause_reason": "",
                    "login_paused_at": "",
                    "login_pause_fingerprint": "",
                }
            )
        else:
            self._append_log("Firefox 登录来源已恢复。")
        self._cookie_source_error = ""
        self._login_watch = None
        if self._settings.get("auto_enabled") and not self._settings.get("risk_paused"):
            self.next_auto_run = datetime.now()
        else:
            self._append_log("自动同步当前为关闭状态；可手动开始同步。")
        self._broadcast("status", self.status_snapshot())

    def update_user_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        clean: dict[str, Any] = {}
        allowed = {
            "output_dir",
            "username",
            "cookie_source",
            "firefox_profile_path",
            "max_posts",
            "auto_enabled",
            "interval_minutes",
            "host",
            "port",
            "jitter_ratio",
            "quiet_hours_enabled",
            "quiet_start",
            "quiet_end",
            "early_stop_consecutive",
            "proxy_url",
            "webhook_url",
            "webhook_events",
            "run_timeout_seconds",
        }
        for key, value in patch.items():
            if key not in allowed:
                continue
            if key == "username":
                clean[key] = str(value or "").strip().lstrip("@")
            elif key == "output_dir":
                clean[key] = str(value or "").strip()
            elif key == "cookie_source":
                source = str(value or "manual").strip().lower()
                if source not in {"manual", "firefox"}:
                    raise ValueError("登录来源只能是手动导入 Cookie 或 Firefox。")
                clean[key] = source
            elif key == "firefox_profile_path":
                clean[key] = str(value or "").strip().strip('"')
            elif key == "max_posts":
                parsed = int(value)
                if parsed < 0:
                    raise ValueError("帖子上限不能为负数")
                clean[key] = str(parsed)
            elif key == "interval_minutes":
                parsed = int(value)
                if parsed < 15 or parsed > 1440:
                    raise ValueError("检查间隔需在 15 到 1440 分钟之间")
                clean[key] = parsed
            elif key == "port":
                parsed = int(value)
                if not (1024 <= parsed <= 65535):
                    raise ValueError("端口需在 1024 到 65535 之间")
                clean[key] = parsed
            elif key == "jitter_ratio":
                parsed = float(value)
                clean[key] = max(0.0, min(0.5, parsed))
            elif key == "early_stop_consecutive":
                clean[key] = max(0, int(value))
            elif key == "run_timeout_seconds":
                clean[key] = max(120, int(value))
            elif key in {"auto_enabled", "quiet_hours_enabled"}:
                clean[key] = bool(value)
            elif key == "webhook_events":
                clean[key] = [str(item) for item in (value or [])]
            else:
                clean[key] = str(value or "").strip()

        if "access_password" in patch:
            from archiver.config import hash_password

            pwd = str(patch["access_password"] or "")
            if pwd == "__CLEAR__":
                clean["access_password_hash"] = ""
            elif pwd:
                clean["access_password_hash"] = hash_password(pwd)

        with self._lock:
            previous = dict(self._settings)
            candidate = dict(previous)
            candidate.update(clean)
            if str(candidate.get("cookie_source") or "manual") == "firefox":
                try:
                    resolve_profile_dir(str(candidate.get("firefox_profile_path") or ""))
                except FirefoxCookieError as exc:
                    raise ValueError(str(exc)) from exc
            configuration_changed = False
            if "cookie_source" in clean and clean["cookie_source"] != str(
                previous.get("cookie_source") or "manual"
            ):
                configuration_changed = True
            if "username" in clean and clean["username"] != str(previous.get("username") or ""):
                clean["firefox_account_id"] = ""
                clean["firefox_account_screen_name"] = ""
                configuration_changed = True
            if "firefox_profile_path" in clean and clean["firefox_profile_path"] != str(
                previous.get("firefox_profile_path") or ""
            ):
                clean["firefox_account_id"] = ""
                clean["firefox_account_screen_name"] = ""
                configuration_changed = True
            if configuration_changed:
                clean["login_paused"] = False
                clean["login_pause_reason"] = ""
                clean["login_paused_at"] = ""
                clean["login_pause_fingerprint"] = ""
            merged = update_settings(clean)
            if merged.get("auto_enabled"):
                if not merged.get("output_dir") or not merged.get("username"):
                    merged = update_settings({"auto_enabled": False})
                    raise ValueError("开启自动同步前请先填写归档目录与 X 用户名。")
                if merged.get("risk_paused"):
                    merged = update_settings(
                        {"risk_paused": False, "risk_pause_reason": "", "risk_paused_at": ""}
                    )
            self._settings = merged
            if configuration_changed:
                self._login_watch = None
            self._validate_cookie_source_unlocked(announce=configuration_changed)
            if (
                self._cookie_source_error
                and str(merged.get("cookie_source") or "manual") == "firefox"
                and self._login_watch is None
            ):
                self._arm_login_watch_unlocked(
                    str(merged.get("login_pause_fingerprint") or "")
                )
            if merged.get("output_dir"):
                ensure_database_upgraded(Path(str(merged["output_dir"])))
            if (
                merged.get("auto_enabled")
                and not merged.get("risk_paused")
                and not merged.get("login_paused")
                and not self._cookie_source_error
            ):
                self._schedule_next_unlocked()
            else:
                self.next_auto_run = None
        self._broadcast("status", self.status_snapshot())
        return self.get_settings()

    def clear_risk_pause(self) -> dict[str, Any]:
        with self._lock:
            self._settings = update_settings(
                {
                    "risk_paused": False,
                    "risk_pause_reason": "",
                    "risk_paused_at": "",
                    "login_paused": False,
                    "login_pause_reason": "",
                    "login_paused_at": "",
                    "login_pause_fingerprint": "",
                }
            )
            self._login_watch = None
            if (
                self._settings.get("auto_enabled")
                and not self._settings.get("login_paused")
                and not self._cookie_source_error
            ):
                self._schedule_next_unlocked()
        self._append_log("已手动解除风控暂停告警。")
        self._broadcast("status", self.status_snapshot())
        return self.status_snapshot()

    def clear_browser_session(self) -> None:
        with self._lock:
            if self._active_task is not None:
                raise RuntimeError("任务运行期间无法清除登录会话。")
            if PROFILE_DIR.exists():
                shutil.rmtree(PROFILE_DIR, ignore_errors=False)
            self._settings = update_settings({"auto_enabled": False})
            self.next_auto_run = None
            firefox_mode = str(self._settings.get("cookie_source") or "manual") == "firefox"
        if firefox_mode:
            self._append_log("已清除本机 X 登录会话，并关闭自动同步；Firefox profile 未做任何修改。")
        else:
            self._append_log("已清除本机 X 登录会话，并关闭自动同步。")
        self._broadcast("status", self.status_snapshot())

    def has_browser_session(self) -> bool:
        with self._lock:
            if str(self._settings.get("cookie_source") or "manual") == "firefox":
                return bool(self._settings.get("firefox_profile_path")) and not self._cookie_source_error
        return PROFILE_DIR.exists() and any(PROFILE_DIR.iterdir())

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            settings = dict(self._settings)
            output_dir = Path(settings["output_dir"]) if settings.get("output_dir") else None
            active = dict(self._active_task) if self._active_task else None
            next_run_iso = self.next_auto_run.isoformat() if self.next_auto_run else None
            in_quiet = (
                is_in_quiet_hours(
                    datetime.now(),
                    str(settings.get("quiet_start") or "01:00"),
                    str(settings.get("quiet_end") or "08:00"),
                )
                if settings.get("quiet_hours_enabled")
                else False
            )
            logs = list(self._logs)
            last_summary = dict(self._last_task_summary) if self._last_task_summary else None
            if str(settings.get("cookie_source") or "manual") == "firefox":
                has_session = bool(settings.get("firefox_profile_path")) and not self._cookie_source_error
            else:
                has_session = PROFILE_DIR.exists() and any(PROFILE_DIR.iterdir())

        insights = (
            read_archive_insights(output_dir, include_authors=False)
            if output_dir
            else {"available": False}
        )
        return {
            "version": __version__,
            "update": self._update_checker.snapshot(),
            "busy": active is not None,
            "active_task": active,
            "has_session": has_session,
            "auto_enabled": bool(settings.get("auto_enabled")),
            "next_auto_run": next_run_iso,
            "in_quiet_hours": in_quiet,
            "risk_paused": bool(settings.get("risk_paused")),
            "risk_pause_reason": settings.get("risk_pause_reason") or "",
            "risk_paused_at": settings.get("risk_paused_at") or "",
            "login_source": str(settings.get("cookie_source") or "manual"),
            "firefox_profile_path": settings.get("firefox_profile_path") or "",
            "firefox_account_screen_name": settings.get("firefox_account_screen_name") or "",
            "cookie_source_error": self._cookie_source_error,
            "login_paused": bool(settings.get("login_paused")),
            "login_pause_reason": settings.get("login_pause_reason") or "",
            "login_paused_at": settings.get("login_paused_at") or "",
            "last_summary": last_summary,
            "insights": insights,
            "logs": logs,
        }

    def get_update_status(self) -> dict[str, Any]:
        return self._update_checker.snapshot()

    def check_for_updates(self, *, force: bool = False) -> dict[str, Any]:
        with self._lock:
            proxy_url = str(self._settings.get("proxy_url") or "")
        result = self._update_checker.check(proxy_url=proxy_url, force=force)
        self._broadcast("status", self.status_snapshot())
        return result

    def _maybe_trigger_background_update_check(self) -> None:
        if self._stop_event.is_set() or not self._update_checker.is_stale():
            return
        with self._lock:
            if self._update_thread is not None and self._update_thread.is_alive():
                return

            def _run() -> None:
                try:
                    self.check_for_updates(force=False)
                except Exception:
                    pass

            thread = threading.Thread(
                target=_run,
                name="x-likes-update-check",
                daemon=True,
            )
            self._update_thread = thread
            thread.start()

    def _schedule_next_unlocked(self) -> None:
        self.next_auto_run = compute_next_run_time(
            datetime.now(),
            int(self._settings.get("interval_minutes") or DEFAULT_INTERVAL_MINUTES),
            float(self._settings.get("jitter_ratio") or DEFAULT_JITTER_RATIO),
            bool(self._settings.get("quiet_hours_enabled", True)),
            str(self._settings.get("quiet_start") or "01:00"),
            str(self._settings.get("quiet_end") or "08:00"),
        )

    def _scheduler_loop(self) -> None:
        while not self._stop_event.wait(SCHEDULER_TICK_SECONDS):
            try:
                self._scheduler_tick()
                self._maybe_trigger_background_update_check()
            except Exception as exc:
                append_log_file(f"调度线程异常: {exc}")

    def _scheduler_tick(self) -> None:
        with self._lock:
            if self._active_task is not None:
                return
            if self._login_watch is not None:
                self._check_login_watch_unlocked()
                return
            if self._settings.get("login_paused"):
                return
            if not self._settings.get("auto_enabled") or self._settings.get("risk_paused"):
                return
            if self._cookie_source_error:
                return
            if self.next_auto_run is None:
                self._schedule_next_unlocked()
                return
            if datetime.now() < self.next_auto_run:
                return
            output_dir = str(self._settings.get("output_dir") or "").strip()
            username = str(self._settings.get("username") or "").strip()
            if not output_dir or not username:
                append_log_file("自动同步到点但目录或用户名为空，已顺延下一轮。")
                self._schedule_next_unlocked()
                return
            try:
                max_posts = int(self._settings.get("max_posts") or DEFAULT_MAX_POSTS)
            except (TypeError, ValueError):
                max_posts = DEFAULT_MAX_POSTS
            if max_posts <= 0:
                max_posts = DEFAULT_MAX_POSTS
            self._start_task_unlocked(
                "sync",
                "自动增量同步",
                {
                    "output_dir": output_dir,
                    "username": username,
                    "max_posts": max_posts,
                    "mode": "incremental",
                    "automatic": True,
                    "early_stop_consecutive": int(
                        self._settings.get("early_stop_consecutive", DEFAULT_EARLY_STOP_CONSECUTIVE)
                    ),
                    "proxy_url": str(self._settings.get("proxy_url") or ""),
                    "user_agent": str(self._settings.get("last_user_agent") or ""),
                    **self._cookie_source_payload_unlocked(),
                },
                automatic=True,
            )

    def _cookie_source_payload_unlocked(self) -> dict[str, str]:
        return {
            "cookie_source": str(self._settings.get("cookie_source") or "manual"),
            "firefox_profile_path": str(self._settings.get("firefox_profile_path") or ""),
            "firefox_account_id": str(self._settings.get("firefox_account_id") or ""),
        }

    def start_sync(self, *, mode: str = "incremental", max_posts: int | None = None) -> dict[str, Any]:
        with self._lock:
            settings = dict(self._settings)
            output_dir = str(settings.get("output_dir") or "").strip()
            username = str(settings.get("username") or "").strip()
            if not output_dir or not username:
                raise ValueError("请先配置归档目录与 X 用户名。")
            if (
                str(settings.get("cookie_source") or "manual") == "firefox"
                and self._cookie_source_error
                and not settings.get("login_paused")
            ):
                raise ValueError(self._cookie_source_error)
            resolved_max = (
                int(max_posts)
                if max_posts is not None
                else int(settings.get("max_posts") or DEFAULT_MAX_POSTS)
            )
            label = "深度补扫" if mode == "deep" else "手动增量同步"
            task = self._start_task_unlocked(
                "sync",
                label,
                {
                    "output_dir": output_dir,
                    "username": username,
                    "max_posts": resolved_max,
                    "mode": mode,
                    "automatic": False,
                    "early_stop_consecutive": int(
                        settings.get("early_stop_consecutive", DEFAULT_EARLY_STOP_CONSECUTIVE)
                    ),
                    "proxy_url": str(settings.get("proxy_url") or ""),
                    "user_agent": str(settings.get("last_user_agent") or ""),
                    **self._cookie_source_payload_unlocked(),
                },
                automatic=False,
            )
            if settings.get("login_paused"):
                self._settings = update_settings(
                    {
                        "login_paused": False,
                        "login_pause_reason": "",
                        "login_paused_at": "",
                        "login_pause_fingerprint": "",
                    }
                )
                self._login_watch = None
                self._broadcast("status", self.status_snapshot())
            return task

    def start_verify_firefox(self) -> dict[str, Any]:
        with self._lock:
            settings = dict(self._settings)
            if str(settings.get("cookie_source") or "manual") != "firefox":
                raise ValueError("请先把登录来源切换为 Firefox。")
            username = str(settings.get("username") or "").strip()
            if not username:
                raise ValueError("请先填写 X 用户名再校验 Firefox 登录态。")
            try:
                resolve_profile_dir(str(settings.get("firefox_profile_path") or ""))
            except FirefoxCookieError as exc:
                raise ValueError(str(exc)) from exc
            return self._start_task_unlocked(
                "verify_firefox",
                "校验 Firefox 登录",
                {
                    "firefox_profile_path": str(settings.get("firefox_profile_path") or ""),
                    "username": username,
                    "proxy_url": str(settings.get("proxy_url") or ""),
                },
                automatic=False,
            )

    def start_import_cookie(self, cookie_text: str, username: str | None = None) -> dict[str, Any]:
        with self._lock:
            target_user = (username or str(self._settings.get("username") or "")).strip().lstrip("@")
            if not target_user:
                raise ValueError("请先填写你的 X 用户名再导入 Cookie。")
            if not cookie_text.strip():
                raise ValueError("请粘贴从浏览器复制的 Cookie 内容。")
            return self._start_task_unlocked(
                "import_cookie",
                "导入 Cookie",
                {
                    "cookie_text": cookie_text,
                    "username": target_user,
                    "proxy_url": str(self._settings.get("proxy_url") or ""),
                },
                automatic=False,
            )

    def start_maintenance_action(self, action: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        labels = {
            "retry_failed": "重试失败项",
            "verify": "离线完整性校验",
            "backup": "数据库备份",
            "restore": "数据库恢复",
        }
        if action not in labels:
            raise ValueError(f"不支持的维护动作: {action}")
        with self._lock:
            output_dir = str(self._settings.get("output_dir") or "").strip()
            if not output_dir:
                raise ValueError("请先配置归档目录。")
            payload = {
                "output_dir": output_dir,
                "proxy_url": str(self._settings.get("proxy_url") or ""),
                "user_agent": str(self._settings.get("last_user_agent") or ""),
            }
            if extra:
                payload.update(extra)
            return self._start_task_unlocked(action, labels[action], payload, automatic=False)

    def cancel_active_task(self) -> bool:
        with self._lock:
            if self._active_task is None:
                return False
            cancel_file = self._cancel_file
            proc = self._active_process
        if cancel_file is not None:
            try:
                cancel_file.parent.mkdir(parents=True, exist_ok=True)
                cancel_file.write_text("cancel", encoding="utf-8")
            except OSError:
                pass
        self._append_log("已请求取消当前任务，正在等待安全收尾…")
        if proc is not None and proc.poll() is None:
            threading.Timer(SUBPROCESS_GRACE_SECONDS, self._force_kill_if_running, args=(proc,)).start()
        return True

    def _force_kill_if_running(self, proc: subprocess.Popen[str]) -> None:
        if proc.poll() is None:
            self._append_log("任务取消响应超时，强制终止子进程树。")
            kill_process_tree(proc.pid)

    def _spawn_worker_process(self, action: str) -> subprocess.Popen[str]:
        cmd = program_command(["--worker", action])
        env = resolve_user_profile_env()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    def _start_task_unlocked(
        self,
        action: str,
        label: str,
        payload: dict[str, Any],
        *,
        automatic: bool,
    ) -> dict[str, Any]:
        if self._active_task is not None:
            raise RuntimeError(f"当前正在执行“{self._active_task['label']}”，请等待完成后再操作。")
        cancel_file = APP_DIR / f".cancel_{uuid.uuid4().hex}.flag"
        cancel_file.unlink(missing_ok=True)
        payload["cancel_file"] = str(cancel_file)
        task_info = {
            "task_id": uuid.uuid4().hex,
            "action": action,
            "label": label,
            "automatic": automatic,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        self._active_task = task_info
        self._cancel_file = cancel_file
        self._append_log(f"开始{label}…")
        self._broadcast("status", self.status_snapshot())
        self._worker_thread = threading.Thread(
            target=self._run_worker_subprocess,
            args=(task_info, payload, cancel_file),
            name=f"worker-{action}",
            daemon=True,
        )
        self._worker_thread.start()
        return dict(task_info)

    def _run_worker_subprocess(
        self,
        task_info: dict[str, Any],
        payload: dict[str, Any],
        cancel_file: Path,
    ) -> None:
        action = task_info["action"]
        timeout_seconds = int(self._settings.get("run_timeout_seconds") or DEFAULT_RUN_TIMEOUT_SECONDS)
        proc: subprocess.Popen[str] | None = None
        timed_out = threading.Event()
        final_event: dict[str, Any] = {"type": "error", "message": "子进程异常退出，未返回结果"}

        def on_timeout() -> None:
            timed_out.set()
            try:
                cancel_file.parent.mkdir(parents=True, exist_ok=True)
                cancel_file.write_text("timeout", encoding="utf-8")
            except OSError:
                pass
            self._append_log(f"{task_info['label']}超过 {timeout_seconds} 秒未完成，准备强杀超时子进程…")
            time.sleep(SUBPROCESS_GRACE_SECONDS)
            if proc is not None and proc.poll() is None:
                kill_process_tree(proc.pid)

        timer = threading.Timer(timeout_seconds, on_timeout)
        timer.daemon = True
        try:
            proc = self._spawn_worker_process(action)
            with self._lock:
                self._active_process = proc
            timer.start()
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(payload, ensure_ascii=False))
            proc.stdin.close()

            # Drain stderr concurrently: reading stdout to EOF first can
            # deadlock when the child fills the stderr pipe (~64KB).
            stderr_chunks: list[str] = []

            def drain_stderr() -> None:
                assert proc is not None and proc.stderr is not None
                try:
                    for err_line in proc.stderr:
                        stderr_chunks.append(err_line)
                        if len(stderr_chunks) > 400:
                            del stderr_chunks[:200]
                except (OSError, ValueError):
                    pass

            stderr_reader: threading.Thread | None = None
            if proc.stderr is not None:
                stderr_reader = threading.Thread(
                    target=drain_stderr, daemon=True, name="worker-stderr-reader"
                )
                stderr_reader.start()

            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    self._append_log(line)
                    continue
                msg_type = msg.get("type")
                if msg_type == "log":
                    self._append_log(str(msg.get("message") or ""), persist=False)
                elif msg_type in {"result", "risk_control", "login_expired", "cancelled", "error"}:
                    final_event = msg

            exit_code = proc.wait()
            if stderr_reader is not None:
                stderr_reader.join(timeout=2)
            stderr_text = "".join(stderr_chunks).strip()
            if timed_out.is_set():
                final_event = {
                    "type": "error",
                    "message": f"{task_info['label']}运行超时（>{timeout_seconds}s）已强制终止。",
                }
            elif exit_code != 0 and final_event.get("type") == "error" and stderr_text:
                final_event = {"type": "error", "message": stderr_text[-500:]}
        except Exception as exc:
            final_event = {"type": "error", "message": str(exc)}
        finally:
            timer.cancel()
            try:
                cancel_file.unlink(missing_ok=True)
            except OSError:
                pass
            self._handle_task_completion(task_info, final_event)

    def _handle_task_completion(self, task_info: dict[str, Any], event: dict[str, Any]) -> None:
        event_type = str(event.get("type") or "error")
        action = task_info["action"]
        webhook_to_send: tuple[str, str, str, str] | None = None

        with self._lock:
            self._active_task = None
            self._active_process = None
            self._cancel_file = None

            if event_type == "result":
                data = event.get("data") or {}
                ua = str(data.get("detected_user_agent") or "").strip()
                if ua and ua != self._settings.get("last_user_agent"):
                    self._settings = update_settings({"last_user_agent": ua})
                firefox_mode = str(self._settings.get("cookie_source") or "manual") == "firefox"
                if firefox_mode and action in {"sync", "verify_firefox"}:
                    screen_name = (
                        str(data.get("screen_name") or data.get("firefox_screen_name") or "")
                        .strip()
                        .lstrip("@")
                    )
                    user_id = str(data.get("user_id") or data.get("firefox_user_id") or "").strip()
                    if screen_name and user_id:
                        patch: dict[str, Any] = {}
                        if str(self._settings.get("firefox_account_id") or "") != user_id:
                            patch["firefox_account_id"] = user_id
                        if (
                            str(self._settings.get("firefox_account_screen_name") or "")
                            != screen_name
                        ):
                            patch["firefox_account_screen_name"] = screen_name
                        if patch:
                            self._settings = update_settings(patch)
                            self._append_log(
                                f"已绑定 Firefox 登录账号：@{screen_name}（UID {user_id}）。"
                            )
                    self._cookie_source_error = ""
                    if self._settings.get("login_paused"):
                        self._settings = update_settings(
                            {
                                "login_paused": False,
                                "login_pause_reason": "",
                                "login_paused_at": "",
                                "login_pause_fingerprint": "",
                            }
                        )
                        self._login_watch = None
                        self._append_log("Firefox 登录态已恢复，登录暂停已解除。")
                if action in {"import_cookie", "verify_firefox"} and self._settings.get("risk_paused"):
                    self._settings = update_settings(
                        {"risk_paused": False, "risk_pause_reason": "", "risk_paused_at": ""}
                    )
                self._last_task_summary = {
                    "action": action,
                    "label": task_info["label"],
                    "outcome": "cancelled" if data.get("cancelled") else "success",
                    "data": data,
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                }
                if (
                    self._settings.get("auto_enabled")
                    and not self._settings.get("risk_paused")
                    and not self._settings.get("login_paused")
                    and not self._cookie_source_error
                ):
                    self._schedule_next_unlocked()

            elif event_type == "login_expired":
                reason = str(event.get("message") or "Firefox 登录态已失效")
                now_iso = datetime.now(timezone.utc).isoformat()
                fingerprint = str((event.get("data") or {}).get("fingerprint") or "")
                self._settings = update_settings(
                    {
                        "login_paused": True,
                        "login_pause_reason": reason,
                        "login_paused_at": now_iso,
                        "login_pause_fingerprint": fingerprint,
                    }
                )
                self.next_auto_run = None
                self._arm_login_watch_unlocked(fingerprint)
                self._last_task_summary = {
                    "action": action,
                    "label": task_info["label"],
                    "outcome": "login_expired",
                    "message": reason,
                    "finished_at": now_iso,
                }
                webhook_url = str(self._settings.get("webhook_url") or "").strip()
                webhook_events = set(self._settings.get("webhook_events") or [])
                if webhook_url and "error" in webhook_events:
                    webhook_to_send = (
                        webhook_url,
                        "error",
                        "X 点赞归档器需要重新登录",
                        f"{reason}\n自动同步已暂停；检测到 Firefox 重新登录后会自动恢复。",
                    )

            elif event_type == "risk_control":
                reason = str(event.get("message") or "触发 X 风控限制")
                now_iso = datetime.now(timezone.utc).isoformat()
                self._settings = update_settings(
                    {
                        "auto_enabled": False,
                        "risk_paused": True,
                        "risk_pause_reason": reason,
                        "risk_paused_at": now_iso,
                    }
                )
                self.next_auto_run = None
                self._last_task_summary = {
                    "action": action,
                    "label": task_info["label"],
                    "outcome": "risk_control",
                    "message": reason,
                    "finished_at": now_iso,
                }
                webhook_url = str(self._settings.get("webhook_url") or "").strip()
                webhook_events = set(self._settings.get("webhook_events") or [])
                if webhook_url and "risk_control" in webhook_events:
                    webhook_to_send = (
                        webhook_url,
                        "risk_control",
                        "X 点赞归档器已触发风控熔断",
                        f"{reason}\n后台自动同步已立即暂停，请登录管理面板处理。",
                    )

            elif event_type == "cancelled":
                self._last_task_summary = {
                    "action": action,
                    "label": task_info["label"],
                    "outcome": "cancelled",
                    "message": str(event.get("message") or "已取消"),
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                }
                if (
                    self._settings.get("auto_enabled")
                    and not self._settings.get("risk_paused")
                    and not self._settings.get("login_paused")
                    and not self._cookie_source_error
                ):
                    self._schedule_next_unlocked()

            else:
                reason = str(event.get("message") or "执行失败")
                self._last_task_summary = {
                    "action": action,
                    "label": task_info["label"],
                    "outcome": "error",
                    "message": reason,
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                }
                if str(self._settings.get("cookie_source") or "manual") == "firefox":
                    self._validate_cookie_source_unlocked()
                    if self._cookie_source_error and self._login_watch is None:
                        self._arm_login_watch_unlocked(
                            str(self._settings.get("login_pause_fingerprint") or "")
                        )
                if (
                    self._settings.get("auto_enabled")
                    and not self._settings.get("risk_paused")
                    and not self._settings.get("login_paused")
                    and not self._cookie_source_error
                ):
                    self._schedule_next_unlocked()
                webhook_url = str(self._settings.get("webhook_url") or "").strip()
                webhook_events = set(self._settings.get("webhook_events") or [])
                if webhook_url and "error" in webhook_events:
                    webhook_to_send = (
                        webhook_url,
                        "error",
                        f"X 点赞归档器任务失败（{task_info['label']}）",
                        reason,
                    )
            proxy_url = str(self._settings.get("proxy_url") or "")

        if event_type == "risk_control":
            self._append_log(f"风控熔断：{event.get('message')} — 已立即暂停自动同步！")
        elif event_type == "login_expired":
            self._append_log(
                f"登录态失效：{event.get('message')} — 已暂停自动同步，"
                "等待 Firefox 重新登录后自动恢复。"
            )
        elif event_type == "error":
            self._append_log(f"{task_info['label']}失败：{event.get('message')}")
        elif event_type == "cancelled":
            self._append_log(f"{task_info['label']}已取消。")
        else:
            self._append_log(f"{task_info['label']}已结束。")

        self._broadcast("status", self.status_snapshot())
        if webhook_to_send is not None:
            url, evt, title, msg = webhook_to_send
            threading.Thread(
                target=self._send_webhook_async,
                args=(url, evt, title, msg, proxy_url),
                daemon=True,
                name="webhook-sender",
            ).start()

    def _send_webhook_async(
        self, webhook_url: str, event: str, title: str, message: str, proxy_url: str
    ) -> None:
        ok, detail = send_webhook_notification(
            webhook_url, event=event, title=title, message=message, proxy_url=proxy_url
        )
        self._append_log(f"Webhook 通知（{event}）：{detail}")
