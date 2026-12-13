"""Read the X login session from a Firefox profile without modifying it.

Firefox keeps cookies in a SQLite database that is in WAL mode while the
browser is running, so the newest cookies only exist in the ``-wal`` file.
This module copies the three database files to a temporary directory and
queries the copy; the original profile is never opened for reading/writing by
SQLite and its modification time stays untouched.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

COOKIE_NAMES = ("auth_token", "ct0", "twid")
COOKIE_DB_FILES = ("cookies.sqlite", "cookies.sqlite-wal", "cookies.sqlite-shm")
# `.x.com`/`x.com` is the modern host; the twitter.com copies are older
# leftovers and must only be used when no x.com row exists.
PRIMARY_HOSTS = frozenset({"x.com", "www.x.com"})
SECONDARY_HOSTS = frozenset({"twitter.com", "www.twitter.com"})
MS_TIMESTAMP_FLOOR = 10**12
COPY_ATTEMPTS = 3
COPY_RETRY_DELAY_SECONDS = 0.2
TEMP_DIR_PREFIX = "xlike-firefox-"
# A cookie copy never legitimately lives this long, so anything older belongs to
# a process that was killed before its cleanup could run.
STALE_TEMP_SECONDS = 30 * 60


class FirefoxCookieError(RuntimeError):
    """Raised when the configured Firefox profile cannot provide an X session."""


@dataclass(frozen=True)
class FirefoxCookie:
    name: str
    value: str
    expiry_ms: int
    host: str


@dataclass(frozen=True)
class FirefoxSession:
    """A validated auth_token/ct0/twid triple read from one Firefox container."""

    profile_dir: Path
    cookies: tuple[FirefoxCookie, ...]
    user_id: str
    container: str
    container_count: int

    def value(self, name: str) -> str:
        for cookie in self.cookies:
            if cookie.name == name:
                return cookie.value
        return ""

    @property
    def auth_token(self) -> str:
        return self.value("auth_token")

    @property
    def ct0(self) -> str:
        return self.value("ct0")

    @property
    def twid(self) -> str:
        return self.value("twid")

    @property
    def fingerprint(self) -> str:
        """Short non-reversible marker used to detect a re-login."""
        material = f"{self.auth_token}\x1f{self.ct0}".encode("utf-8")
        return hashlib.sha256(material).hexdigest()[:12]

    def playwright_cookies(self) -> list[dict[str, Any]]:
        """Convert the session to Playwright cookie dictionaries for x.com."""
        converted: list[dict[str, Any]] = []
        for cookie in self.cookies:
            http_only = cookie.name == "auth_token"
            converted.append(
                {
                    "name": cookie.name,
                    "value": cookie.value,
                    "domain": ".x.com",
                    "path": "/",
                    "expires": cookie.expiry_ms / 1000 if cookie.expiry_ms else -1,
                    "secure": True,
                    "httpOnly": http_only,
                    "sameSite": "None" if http_only else "Lax",
                }
            )
        return converted


def resolve_profile_dir(profile_path: str | Path) -> Path:
    """Validate an explicitly configured Firefox profile path.

    Only the configured directory is accepted: no globbing and no scanning of
    sibling profiles, so two accounts can never be mixed by accident.
    """
    cleaned = str(profile_path or "").strip().strip('"').strip("'")
    if not cleaned:
        raise FirefoxCookieError("尚未配置 Firefox profile 路径。")
    if "*" in cleaned or "?" in cleaned:
        raise FirefoxCookieError("Firefox profile 路径不能包含通配符，请填写完整绝对路径。")
    path = Path(cleaned).expanduser()
    if not path.is_absolute():
        raise FirefoxCookieError(f"Firefox profile 必须是绝对路径：{cleaned}")
    if path.is_file():
        if path.name.lower() != "cookies.sqlite":
            raise FirefoxCookieError(f"请填写 Firefox profile 目录，而不是文件：{path}")
        path = path.parent
    if not path.is_dir():
        raise FirefoxCookieError(f"Firefox profile 目录不存在：{path}")
    if not (path / "cookies.sqlite").is_file():
        raise FirefoxCookieError(f"该目录下没有 cookies.sqlite：{path}")
    return path


def _normalized_host(host: str) -> str:
    return (host or "").strip().lower().lstrip(".")


def _host_rank(host: str) -> int:
    normalized = _normalized_host(host)
    if normalized in PRIMARY_HOSTS:
        return 2
    if normalized in SECONDARY_HOSTS:
        return 1
    return 0


def _expiry_ms(raw: Any) -> int:
    """Normalize Firefox expiry to milliseconds.

    Firefox 162 stores milliseconds, older profiles store seconds. Treat 0 as
    a session cookie and keep it; an expired cookie is always discarded.
    """
    try:
        value = int(raw or 0)
    except (TypeError, ValueError):
        return 0
    if value <= 0:
        return 0
    return value if value >= MS_TIMESTAMP_FLOOR else value * 1000


def parse_user_id(twid: str) -> str:
    """Extract the numeric user id from a twid cookie value."""
    decoded = unquote(str(twid or "").strip().strip('"'))
    match = re.search(r"(?:^|[;&])u=(\d+)", decoded)
    if not match:
        raise FirefoxCookieError("twid Cookie 无法解析出用户 ID，请确认 Firefox 已登录 x.com。")
    return match.group(1)


def _sweep_stale_temp_dirs() -> None:
    """Remove cookie copies abandoned by a killed process.

    The copies hold a plaintext auth_token, and a hard kill skips the cleanup
    in read_firefox_session, so leftovers would otherwise stay on disk forever.
    Only directories older than STALE_TEMP_SECONDS are touched, which keeps a
    concurrently running reader's copy safe.
    """
    try:
        root = Path(tempfile.gettempdir())
        cutoff = time.time() - STALE_TEMP_SECONDS
        candidates = list(root.glob(f"{TEMP_DIR_PREFIX}*"))
    except OSError:
        return
    for candidate in candidates:
        try:
            if candidate.is_dir() and candidate.stat().st_mtime < cutoff:
                shutil.rmtree(candidate, ignore_errors=True)
        except OSError:
            continue


def _copy_profile_database(profile_dir: Path) -> Path:
    """Copy cookies.sqlite plus WAL/SHM siblings into a throwaway directory."""
    temp_dir = Path(tempfile.mkdtemp(prefix=TEMP_DIR_PREFIX))
    source = profile_dir / "cookies.sqlite"
    try:
        for name in COOKIE_DB_FILES:
            candidate = profile_dir / name
            if not candidate.is_file():
                continue
            last_error: OSError | None = None
            for attempt in range(COPY_ATTEMPTS):
                try:
                    shutil.copy2(candidate, temp_dir / name)
                    last_error = None
                    break
                except OSError as exc:
                    last_error = exc
                    if attempt + 1 < COPY_ATTEMPTS:
                        time.sleep(COPY_RETRY_DELAY_SECONDS)
            if last_error is not None:
                raise last_error
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    # Ensure the base database exists even if it vanished between checks.
    if not (temp_dir / "cookies.sqlite").is_file():
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise FirefoxCookieError(f"无法读取 cookies.sqlite：{source}")
    return temp_dir


def _query_cookie_rows(database: Path) -> list[sqlite3.Row]:
    connection = sqlite3.connect(str(database), timeout=5)
    try:
        connection.row_factory = sqlite3.Row
        columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(moz_cookies)")
        }
        if not columns:
            raise FirefoxCookieError("cookies.sqlite 中没有 moz_cookies 表，不是有效的 Firefox profile。")
        if "originAttributes" in columns:
            container_expr = "COALESCE(originAttributes, '')"
        else:
            container_expr = "''"
        placeholders = ",".join("?" for _ in COOKIE_NAMES)
        query = (
            "SELECT host, name, value, expiry, "
            f"{container_expr} AS container FROM moz_cookies "
            f"WHERE name IN ({placeholders})"
        )
        return list(connection.execute(query, COOKIE_NAMES))
    finally:
        connection.close()


def _select_session(rows: list[sqlite3.Row], profile_dir: Path) -> FirefoxSession:
    now_ms = int(time.time() * 1000)
    groups: dict[str, dict[str, FirefoxCookie]] = {}
    for row in rows:
        rank = _host_rank(str(row["host"] or ""))
        if rank <= 0:
            continue
        name = str(row["name"] or "")
        if name not in COOKIE_NAMES:
            continue
        expiry_ms = _expiry_ms(row["expiry"])
        if expiry_ms and expiry_ms < now_ms:
            continue
        container = str(row["container"] or "")
        candidate = FirefoxCookie(name, str(row["value"] or ""), expiry_ms, str(row["host"] or ""))
        bucket = groups.setdefault(container, {})
        current = bucket.get(name)
        if current is None or (
            rank,
            candidate.expiry_ms,
        ) > (
            _host_rank(current.host),
            current.expiry_ms,
        ):
            bucket[name] = candidate

    complete: list[tuple[str, dict[str, FirefoxCookie]]] = []
    partial: list[tuple[str, dict[str, FirefoxCookie]]] = []
    for container, bucket in groups.items():
        if all(name in bucket for name in COOKIE_NAMES):
            complete.append((container, bucket))
        elif bucket:
            partial.append((container, bucket))

    if not complete:
        missing: list[str] = []
        present: set[str] = set()
        for _, bucket in partial:
            present.update(bucket)
        for name in COOKIE_NAMES:
            if name not in present:
                missing.append(name)
        if missing:
            raise FirefoxCookieError(
                "Firefox profile 中没有找到可用的 X 登录 Cookie（缺少 "
                + "、".join(missing)
                + "）。请在 Firefox 打开 x.com 并确认已登录。"
            )
        raise FirefoxCookieError(
            "Firefox profile 中没有找到 x.com 的登录 Cookie。请在 Firefox 打开 x.com 并确认已登录。"
        )

    if len(complete) > 1:
        # Multi-Account Containers keep one row set per container. Mixing rows
        # from two containers produces a random session, so always take one
        # complete container deterministically: the one with the latest token.
        complete.sort(
            key=lambda item: (
                item[1]["auth_token"].expiry_ms,
                item[1]["ct0"].expiry_ms,
            ),
            reverse=True,
        )
    container, bucket = complete[0]
    ordered = tuple(bucket[name] for name in COOKIE_NAMES)
    user_id = parse_user_id(bucket["twid"].value)
    return FirefoxSession(
        profile_dir=profile_dir,
        cookies=ordered,
        user_id=user_id,
        container=container,
        container_count=len(complete),
    )


def read_firefox_session(profile_path: str | Path) -> FirefoxSession:
    """Return a usable X session from one explicitly configured Firefox profile."""
    profile_dir = resolve_profile_dir(profile_path)
    _sweep_stale_temp_dirs()
    last_error: Exception | None = None
    for attempt in range(COPY_ATTEMPTS):
        temp_dir: Path | None = None
        try:
            temp_dir = _copy_profile_database(profile_dir)
            rows = _query_cookie_rows(temp_dir / "cookies.sqlite")
            return _select_session(rows, profile_dir)
        except sqlite3.DatabaseError as exc:
            # A copy taken mid-write can be unreadable; retry with a fresh one.
            last_error = exc
            if attempt + 1 < COPY_ATTEMPTS:
                time.sleep(COPY_RETRY_DELAY_SECONDS)
        except OSError as exc:
            last_error = exc
            if attempt + 1 < COPY_ATTEMPTS:
                time.sleep(COPY_RETRY_DELAY_SECONDS)
        finally:
            if temp_dir is not None:
                shutil.rmtree(temp_dir, ignore_errors=True)
    raise FirefoxCookieError(f"读取 Firefox cookies.sqlite 失败：{last_error}")
