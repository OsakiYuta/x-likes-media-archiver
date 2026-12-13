"""Configuration, settings persistence, service lock, and logging utilities."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import hmac
import json
import msvcrt
import os
import secrets
import sys
import threading
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

from archiver.errors import ArchiveInUseError, SettingsCorruptError

APP_NAME = "XLikeArchiver"
APP_TITLE = "X 点赞媒体归档器"


def _is_fallback_profile_path(path_text: str) -> bool:
    """Return True when a profile path points at Windows' Default or systemprofile."""
    cleaned = (path_text or "").strip()
    if not cleaned:
        return True
    parts = [part.lower() for part in Path(cleaned).parts]
    if "systemprofile" in parts:
        return True
    for index in range(len(parts) - 1):
        if parts[index] == "users" and parts[index + 1] == "default":
            return True
    return False


def _windows_token_profile_dir() -> Path | None:
    """Resolve the real user's profile directory from the current process token SID."""
    if os.name != "nt" or winreg is None:
        return None
    try:
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        token_query = 0x0008
        token_user = 1

        class _SidAndAttributes(ctypes.Structure):
            _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wt.DWORD)]

        class _TokenUser(ctypes.Structure):
            _fields_ = [("User", _SidAndAttributes)]

        advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
        advapi32.OpenProcessToken.restype = wt.BOOL
        advapi32.GetTokenInformation.argtypes = [
            wt.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wt.DWORD,
            ctypes.POINTER(wt.DWORD),
        ]
        advapi32.GetTokenInformation.restype = wt.BOOL
        advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.LPWSTR)]
        advapi32.ConvertSidToStringSidW.restype = wt.BOOL
        kernel32.GetCurrentProcess.restype = wt.HANDLE
        kernel32.CloseHandle.argtypes = [wt.HANDLE]
        kernel32.CloseHandle.restype = wt.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p

        token = wt.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), token_query, ctypes.byref(token)):
            return None
        try:
            size = wt.DWORD(0)
            advapi32.GetTokenInformation(token, token_user, None, 0, ctypes.byref(size))
            if size.value <= 0:
                return None
            buf = ctypes.create_string_buffer(size.value)
            if not advapi32.GetTokenInformation(token, token_user, buf, size.value, ctypes.byref(size)):
                return None
            tu = ctypes.cast(buf, ctypes.POINTER(_TokenUser)).contents
            sid_ptr = wt.LPWSTR()
            if not advapi32.ConvertSidToStringSidW(tu.User.Sid, ctypes.byref(sid_ptr)):
                return None
            try:
                sid = sid_ptr.value
            finally:
                kernel32.LocalFree(sid_ptr)
        finally:
            kernel32.CloseHandle(token)

        if not sid:
            return None
        reg_path = rf"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\{sid}"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, reg_path) as key:
            val, _ = winreg.QueryValueEx(key, "ProfileImagePath")
        expanded = os.path.expandvars(str(val or "")).strip()
        if expanded and not _is_fallback_profile_path(expanded):
            return Path(expanded)
    except Exception:
        return None
    return None


def resolve_local_app_data(env: Mapping[str, str] | None = None) -> Path:
    """Resolve LocalAppData, avoiding Default/systemprofile during S4U cold boots."""
    source = os.environ if env is None else env
    raw_local = (source.get("LOCALAPPDATA") or "").strip()
    if raw_local and not _is_fallback_profile_path(raw_local):
        return Path(raw_local)
    if os.name == "nt":
        profile_dir = _windows_token_profile_dir()
        if profile_dir is not None:
            return profile_dir / "AppData" / "Local"
    return Path(raw_local) if raw_local else Path.home() / "AppData" / "Local"


def resolve_user_profile_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return an env dict with repaired USERPROFILE/LOCALAPPDATA/APPDATA if fallback."""
    resolved = dict(os.environ if env is None else env)
    if os.name == "nt" and (
        _is_fallback_profile_path(resolved.get("LOCALAPPDATA", ""))
        or _is_fallback_profile_path(resolved.get("USERPROFILE", ""))
    ):
        profile_dir = _windows_token_profile_dir()
        if profile_dir is not None:
            resolved["USERPROFILE"] = str(profile_dir)
            resolved["LOCALAPPDATA"] = str(profile_dir / "AppData" / "Local")
            resolved["APPDATA"] = str(profile_dir / "AppData" / "Roaming")
    return resolved


APP_DIR = resolve_local_app_data() / APP_NAME
PROFILE_DIR = APP_DIR / "browser-profile"
SETTINGS_PATH = APP_DIR / "settings.json"
SERVICE_LOCK_PATH = APP_DIR / "service.lock"
THUMB_CACHE_DIR = APP_DIR / "thumb-cache"

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8765
DEFAULT_MAX_POSTS = 100
DEFAULT_INTERVAL_MINUTES = 90
INTERVAL_OPTIONS = {
    "每 1 小时": 60,
    "每 1.5 小时": 90,
    "每 2 小时": 120,
    "每 3 小时": 180,
    "每 6 小时": 360,
}
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)

MEDIA_DELAY_RANGE = (1.2, 2.8)
SCROLL_STEP_DELAY_MS = (2_000, 4_200)
NAVIGATION_TIMEOUT_MS = 30_000
BROWSER_WAIT_SLICE_MS = 250
MEDIA_CONNECT_TIMEOUT_SECONDS = 20
MEDIA_READ_TIMEOUT_SECONDS = 30
MAX_MEDIA_BYTES = 2 * 1024 * 1024 * 1024
MAX_BACKUPS = 10
MAX_RESTORE_SNAPSHOTS = 5
BACKUP_DIR_NAME = "backups"
MAX_CONSECUTIVE_MEDIA_ACCESS_DENIED = 2
DEFAULT_EARLY_STOP_CONSECUTIVE = 10
DEFAULT_RUN_TIMEOUT_SECONDS = 1800
DEFAULT_JITTER_RATIO = 0.25

LOG_FILE_NAME = "app.log"
LOG_FILE_MAX_BYTES = 5 * 1024 * 1024
_LOG_FILE_LOCK = threading.Lock()

GITHUB_REPO = "OsakiYuta/x-likes-media-archiver"
GITHUB_RELEASES_URL = f"https://github.com/{GITHUB_REPO}/releases"
GITHUB_LATEST_RELEASE_API = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
UPDATE_CHECK_TTL_SECONDS = 12 * 3600
UPDATE_CHECK_ERROR_TTL_SECONDS = 15 * 60
UPDATE_CHECK_TIMEOUT_SECONDS = 10

DEFAULT_SETTINGS: dict[str, Any] = {
    "output_dir": "",
    "username": "",
    "cookie_source": "manual",
    "firefox_profile_path": "",
    "firefox_account_id": "",
    "firefox_account_screen_name": "",
    "login_paused": False,
    "login_pause_reason": "",
    "login_paused_at": "",
    "login_pause_fingerprint": "",
    "max_posts": str(DEFAULT_MAX_POSTS),
    "auto_enabled": False,
    "interval_minutes": DEFAULT_INTERVAL_MINUTES,
    "host": DEFAULT_HOST,
    "port": DEFAULT_PORT,
    "access_password_hash": "",
    "jitter_ratio": DEFAULT_JITTER_RATIO,
    "quiet_hours_enabled": True,
    "quiet_start": "01:00",
    "quiet_end": "08:00",
    "early_stop_consecutive": DEFAULT_EARLY_STOP_CONSECUTIVE,
    "proxy_url": "",
    "webhook_url": "",
    "webhook_events": ["risk_control", "error"],
    "run_timeout_seconds": DEFAULT_RUN_TIMEOUT_SECONDS,
    "risk_paused": False,
    "risk_pause_reason": "",
    "risk_paused_at": "",
    "last_user_agent": "",
    "autostart_enabled": False,
}


def app_path() -> Path:
    """Return the user data path and create it on demand."""
    APP_DIR.mkdir(parents=True, exist_ok=True)
    return APP_DIR


def _settings_backup_path() -> Path:
    """Return the last-known-good copy path for the current settings file.

    Derived on every call rather than cached at import time so that a patched
    SETTINGS_PATH (tests, alternate profiles) never writes the backup into the
    real user data directory.
    """
    return SETTINGS_PATH.with_name(f"{SETTINGS_PATH.name}.bak")


def _parse_settings_file(path: Path) -> dict[str, Any] | None:
    """Parse one settings file, or return None when it does not exist."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SettingsCorruptError(f"无法读取设置文件 {path.name}：{exc}") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SettingsCorruptError(f"设置文件 {path.name} 已损坏：{exc}") from exc
    if not isinstance(raw, dict):
        raise SettingsCorruptError(f"设置文件 {path.name} 的顶层不是 JSON 对象。")
    return raw


def load_settings() -> dict[str, Any]:
    """Load persisted settings merged with defaults.

    A missing file is a normal first run and yields the defaults. A file that
    exists but cannot be parsed is never silently replaced with defaults: that
    would drop the configured archive folder and turn the access password off
    while the console keeps listening on the LAN. The last known-good copy is
    used instead; with no usable copy the damaged file is left in place and
    every call keeps failing, so the state can never degrade on its own.
    """
    merged = dict(DEFAULT_SETTINGS)
    try:
        raw = _parse_settings_file(SETTINGS_PATH)
    except SettingsCorruptError as exc:
        append_log_file(f"{exc} 正在尝试使用上一次成功保存的设置副本。")
        try:
            raw = _parse_settings_file(_settings_backup_path())
        except SettingsCorruptError:
            raw = None
        if raw is None:
            # The damaged file is deliberately not moved aside: removing it
            # would make the next call see a missing file and fall back to
            # defaults, which is exactly the silent downgrade being prevented.
            fatal_message = (
                f"设置文件 {SETTINGS_PATH} 已损坏且没有可用的备份副本，"
                "已停止启动以免丢失归档目录与访问密码。请修复或删除该文件后重试。"
            )
            append_log_file(fatal_message)
            raise SettingsCorruptError(fatal_message) from exc
        append_log_file(f"已从 {_settings_backup_path().name} 恢复设置。")
    if raw:
        merged.update(raw)
    return merged


def write_settings_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Atomically write the full settings dictionary to disk."""
    app_path()
    merged = dict(DEFAULT_SETTINGS)
    merged.update(data)
    payload = json.dumps(merged, ensure_ascii=False, indent=2)
    temporary = SETTINGS_PATH.with_suffix(".json.tmp")
    temporary.write_text(payload, encoding="utf-8")
    temporary.replace(SETTINGS_PATH)
    # Keep a last-known-good copy so a later corrupt settings.json can be
    # recovered instead of degrading to insecure defaults.
    backup_path = _settings_backup_path()
    backup_temporary = backup_path.with_name(f"{backup_path.name}.tmp")
    try:
        backup_temporary.write_text(payload, encoding="utf-8")
        backup_temporary.replace(backup_path)
    except OSError:
        backup_temporary.unlink(missing_ok=True)
    return merged


def update_settings(patch: dict[str, Any]) -> dict[str, Any]:
    """Merge a partial dictionary into persisted settings."""
    current = load_settings()
    current.update(patch)
    return write_settings_dict(current)


def interval_label(minutes: int) -> str:
    for label, value in INTERVAL_OPTIONS.items():
        if value == minutes:
            return label
    return "每 1.5 小时"


def hash_password(plain: str) -> str:
    """Hash a plain-text access password using PBKDF2-HMAC-SHA256."""
    password = plain.strip()
    if not password:
        return ""
    salt = secrets.token_hex(16)
    derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 120_000)
    return f"pbkdf2_sha256${salt}${derived.hex()}"


def verify_password(plain: str, stored_hash: str) -> bool:
    """Verify a plain-text access password against a stored PBKDF2 hash."""
    if not stored_hash:
        return True
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    _, salt, expected_hex = parts
    # Must normalise exactly like hash_password does, otherwise a password that
    # was saved with surrounding whitespace can never be entered the same way
    # again and the login form shows only dots, so the cause is invisible.
    derived = hashlib.pbkdf2_hmac("sha256", plain.strip().encode("utf-8"), salt.encode("ascii"), 120_000)
    return hmac.compare_digest(derived.hex(), expected_hex)


class ServiceInstanceLock:
    """Process-level single-instance advisory lock for the background service."""

    def __init__(self, lock_path: Path | None = None):
        self.path = lock_path or SERVICE_LOCK_PATH
        self._handle: Any | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            if self.path.stat().st_size == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            handle.close()
            raise ArchiveInUseError("另一份 X 点赞媒体归档器后台服务已经在运行中。") from exc
        self._handle = handle

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            self._handle.seek(0)
            msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self._handle.close()
            self._handle = None

    def __enter__(self) -> ServiceInstanceLock:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


def append_log_file(message: str) -> None:
    """Persist a log line to disk with 5MB rotation."""
    try:
        with _LOG_FILE_LOCK:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            target = APP_DIR / LOG_FILE_NAME
            if target.is_file() and target.stat().st_size > LOG_FILE_MAX_BYTES:
                target.replace(APP_DIR / f"{LOG_FILE_NAME}.1")
            with target.open("a", encoding="utf-8") as file:
                file.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  {message}\n")
    except Exception:
        pass


def tail_log_lines(limit: int = 200) -> list[str]:
    """Read the last `limit` lines from the persistent application log."""
    target = APP_DIR / LOG_FILE_NAME
    if not target.is_file() or limit <= 0:
        return []
    try:
        with _LOG_FILE_LOCK:
            lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-limit:]
    except OSError:
        return []


def app_icon_file() -> Path:
    """Locate the .ico used by the executable, tray icon, and browser favicon."""
    candidates = [
        Path(__file__).resolve().parents[1] / "icon.ico",
        Path(sys.executable).resolve().parent / "icon.ico",
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.insert(0, Path(meipass) / "icon.ico")
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError("找不到 icon.ico，请运行 generate_icon.py 重新生成。")


def program_command(arguments: list[str], entry_script: Path | None = None) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, *arguments]
    script = entry_script or (Path(__file__).resolve().parents[1] / "main.py")
    return [sys.executable, str(script), *arguments]
