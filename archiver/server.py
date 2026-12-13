"""Local/LAN HTTP server, SSE log stream, Range media streaming, and thumbnail cache."""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import queue
import re
import secrets
import sqlite3
import sys
import threading
import time
import uuid
from http import cookies as http_cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from PIL import Image, ImageOps

from archiver.config import THUMB_CACHE_DIR, append_log_file, verify_password
from archiver.notifier import send_webhook_notification
from archiver.scheduler import ArchiverService
from archiver.storage import (
    ArchiveDatabase,
    backup_dir_for,
    list_backups,
    read_archive_authors,
    read_archive_failures,
    read_archive_insights,
    read_author_detail,
    read_recent_runs,
)

SESSION_COOKIE_NAME = "xla_session"
SESSION_MAX_AGE_SECONDS = 30 * 24 * 3600

# Bump when thumbnail geometry or encoding changes so stale cache files are not
# served under the old dimensions.
THUMBNAIL_VERSION = 2
THUMBNAIL_SIZE = 360
THUMBNAIL_QUALITY = 82

_AUTHORS_CACHE_TTL_SECONDS = 8.0
_AUTHORS_CACHE_MAX_ENTRIES = 64
_authors_cache: dict[str, tuple[float, str, bytes]] = {}
_authors_cache_lock = threading.Lock()


def _normalize_authority(netloc: str, scheme: str = "") -> str:
    value = (netloc or "").strip().lower()
    lowered_scheme = (scheme or "").strip().lower()
    if lowered_scheme == "http" and value.endswith(":80"):
        return value[:-3]
    if lowered_scheme == "https" and value.endswith(":443"):
        return value[:-4]
    return value


def _database_version(database_path: Path) -> str:
    """Cheap change token for the archive DB, including the WAL sidecar.

    Writes land in the WAL first, so the main file's mtime can stay unchanged
    while data is being appended; both files are part of the token.
    """
    parts: list[str] = []
    for candidate in (database_path, database_path.with_name(database_path.name + "-wal")):
        try:
            stat = candidate.stat()
            parts.append(f"{stat.st_mtime_ns}:{stat.st_size}")
        except OSError:
            parts.append("-")
    return "|".join(parts)


def _authors_cache_get(key: str) -> tuple[str, bytes] | None:
    now = time.monotonic()
    with _authors_cache_lock:
        entry = _authors_cache.get(key)
        if entry is None:
            return None
        expires_at, etag, body = entry
        if expires_at < now:
            _authors_cache.pop(key, None)
            return None
        return etag, body


def _authors_cache_put(key: str, etag: str, body: bytes) -> None:
    with _authors_cache_lock:
        if len(_authors_cache) >= _AUTHORS_CACHE_MAX_ENTRIES:
            for stale_key in list(_authors_cache)[: _AUTHORS_CACHE_MAX_ENTRIES // 4]:
                _authors_cache.pop(stale_key, None)
        _authors_cache[key] = (time.monotonic() + _AUTHORS_CACHE_TTL_SECONDS, etag, body)


def resolve_web_root() -> Path:
    """Locate static web UI assets in both source and PyInstaller frozen layouts."""
    candidates = [
        Path(__file__).resolve().parent / "web",
        Path(sys.executable).resolve().parent / "archiver" / "web",
    ]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "archiver" / "web")
    for path in candidates:
        if (path / "index.html").is_file():
            return path
    return candidates[0]


def _guess_mime_type(path: Path) -> str:
    ext = path.suffix.lower()
    explicit = {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml",
        ".ico": "image/x-icon",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".mp4": "video/mp4",
        ".mov": "video/quicktime",
    }
    if ext in explicit:
        return explicit[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _parse_range_header(header_value: str, total_size: int) -> tuple[int, int] | None:
    """Parse a single HTTP Byte Range header; return (start, end) inclusive or None if invalid."""
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header_value.strip())
    if not match:
        return None
    start_str, end_str = match.group(1), match.group(2)
    if not start_str and not end_str:
        return None
    if not start_str:
        suffix_len = int(end_str)
        if suffix_len <= 0:
            return None
        start = max(0, total_size - suffix_len)
        end = total_size - 1
        return start, end
    start = int(start_str)
    end = int(end_str) if end_str else total_size - 1
    if start >= total_size or start > end:
        return None
    return start, min(end, total_size - 1)


def _get_or_create_thumbnail(file_path: Path, rel_path: str) -> Path | None:
    """Generate and cache a small JPEG thumbnail for image files."""
    if file_path.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        return None
    stat = file_path.stat()
    cache_key = hashlib.sha1(
        f"v{THUMBNAIL_VERSION}:{rel_path}:{stat.st_mtime_ns}:{stat.st_size}".encode("utf-8")
    ).hexdigest()
    THUMB_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached = THUMB_CACHE_DIR / f"{cache_key}.jpg"
    if cached.is_file():
        return cached
    try:
        with Image.open(file_path) as img:
            # JPEG decoders can downscale during decoding; this avoids decoding
            # a full 4K frame just to shrink it to a card cover.
            img.draft("RGB", (THUMBNAIL_SIZE, THUMBNAIL_SIZE))
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            elif img.mode == "L":
                img = img.convert("RGB")
            img.thumbnail((THUMBNAIL_SIZE, THUMBNAIL_SIZE), Image.Resampling.LANCZOS)
            # A shared .tmp name lets two cold requests for the same image
            # clobber each other; a unique staging file keeps the rename atomic.
            temp = cached.with_name(f"{cached.name}.{uuid.uuid4().hex}.tmp")
            try:
                img.save(temp, format="JPEG", quality=THUMBNAIL_QUALITY, optimize=True)
                temp.replace(cached)
            except Exception:
                temp.unlink(missing_ok=True)
                # Another thread may have won the race while we were encoding.
                if cached.is_file():
                    return cached
                return None
        return cached
    except Exception:
        return None


class ArchiverHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], service: ArchiverService):
        self.service = service
        self.web_root = resolve_web_root()
        self.session_secret = secrets.token_bytes(32)
        super().__init__(server_address, ArchiverRequestHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)

    def issue_session_token(self, password_hash: str) -> str:
        issued = str(int(time.time()))
        msg = f"{issued}:{password_hash}".encode("utf-8")
        sig = hmac.new(self.session_secret, msg, "sha256").hexdigest()
        return f"{issued}.{sig}"

    def verify_session_token(self, token: str, password_hash: str) -> bool:
        if not password_hash:
            return True
        if not token or "." not in token:
            return False
        issued_str, sig = token.split(".", 1)
        if not issued_str.isdigit():
            return False
        if time.time() - int(issued_str) > SESSION_MAX_AGE_SECONDS:
            return False
        msg = f"{issued_str}:{password_hash}".encode("utf-8")
        expected = hmac.new(self.session_secret, msg, "sha256").hexdigest()
        return hmac.compare_digest(sig, expected)


class ArchiverRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: ArchiverHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: Any, *, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, status: int, content_type: str, data: bytes, *, cache: str = "no-cache") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > 8 * 1024 * 1024:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        if not raw.strip():
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON 请求体必须是对象")
        return data

    def _password_hash(self) -> str:
        return self.server.service.get_password_hash()

    def _is_authenticated(self) -> bool:
        password_hash = self._password_hash()
        if not password_hash:
            return True
        cookie_header = self.headers.get("Cookie", "")
        if not cookie_header:
            return False
        parsed = http_cookies.SimpleCookie()
        try:
            parsed.load(cookie_header)
        except Exception:
            return False
        morsel = parsed.get(SESSION_COOKIE_NAME)
        if morsel is None:
            return False
        return self.server.verify_session_token(morsel.value, password_hash)

    def _require_auth(self) -> bool:
        if self._is_authenticated():
            return True
        self._send_json(401, {"error": "需要访问密码，请先登录。"})
        return False

    @staticmethod
    def _query_int(
        query: dict[str, list[str]],
        key: str,
        default: int,
        *,
        minimum: int = 0,
        maximum: int | None = None,
    ) -> int:
        raw = query.get(key, [str(default)])[0]
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise ValueError(f"参数 {key} 必须是整数") from None
        if maximum is not None:
            value = min(maximum, value)
        return max(minimum, value)

    def _output_dir(self) -> Path | None:
        # Deliberately avoids get_settings(): that one probes scheduled-task
        # state through a PowerShell subprocess, which is far too slow for a
        # per-request path helper.
        text = self.server.service.output_dir()
        return Path(text) if text else None

    def _safe_media_target(self, rel_path: str) -> Path | None:
        output_dir = self._output_dir()
        if output_dir is None or not rel_path:
            return None
        base = output_dir.resolve()
        candidate = (base / Path(unquote(rel_path))).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            return None
        return candidate

    def _open_archive_for_write(self, output_dir: Path) -> ArchiveDatabase:
        """Open the archive for a single author-level write.

        Skips schema setup so a star or alias click does not re-scan every post
        or fight a running sync for the write lock.
        """
        if not (output_dir / "x_likes_archive.db").is_file():
            raise FileNotFoundError("尚未建立归档数据库。")
        return ArchiveDatabase.open_existing(output_dir)

    def _reject_foreign_request(self, *, allow_foreign_referer: bool = False) -> bool:
        """Return True when the request came from another site.

        Any page on the internet can make the browser issue requests to
        127.0.0.1:8765, so the network boundary alone does not protect the
        console. A browser always labels a cross-site request with an Origin
        (or Referer) whose authority differs from Host, while a same-origin
        request always matches it. Comparing the two therefore needs no
        knowledge of this machine's own addresses and cannot reject a
        legitimate LAN request, whichever address, hostname or proxy the user
        reaches the console through. Requests carrying neither header are not
        from a browser and are left alone. Top-level static UI navigation
        allows a foreign Referer so bookmarks or LAN dashboards can open it.
        """
        host = (self.headers.get("Host", "") or "").strip().lower()
        headers_to_check = ("Origin",) if allow_foreign_referer else ("Origin", "Referer")
        for header in headers_to_check:
            value = self.headers.get(header, "")
            if not value:
                continue
            parsed = urlsplit(value)
            origin_authority = _normalize_authority(parsed.netloc, parsed.scheme)
            host_authority = _normalize_authority(host, parsed.scheme)
            if not origin_authority or origin_authority != host_authority:
                append_log_file(
                    f"已拒绝跨站请求（{header}={value[:80]}，Host={host[:80]}）"
                )
                self.close_connection = True
                self._send_json(403, {"error": "拒绝跨站请求"})
                return True
            break
        return False

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        path = parsed.path
        allow_foreign_referer = path in {"/", "/index.html", "/styles.css", "/app.js", "/favicon.ico"}
        if self._reject_foreign_request(allow_foreign_referer=allow_foreign_referer):
            return
        query = parse_qs(parsed.query)

        # Public static routes & auth status
        if path in {"/", "/index.html"}:
            return self._serve_static("index.html")
        if path in {"/styles.css", "/app.js", "/favicon.ico"}:
            return self._serve_static(path.lstrip("/"))
        if path == "/api/auth/status":
            pwd_hash = self._password_hash()
            return self._send_json(
                200,
                {
                    "password_required": bool(pwd_hash),
                    "authenticated": self._is_authenticated(),
                },
            )

        if not self._require_auth():
            return

        if path == "/api/status":
            return self._send_json(200, self.server.service.status_snapshot())

        if path == "/api/settings":
            return self._send_json(200, self.server.service.get_settings())

        if path == "/api/update":
            return self._send_json(200, self.server.service.get_update_status())

        if path == "/api/events":
            return self._handle_sse()

        if path == "/api/authors":
            output = self._output_dir()
            if output is None:
                return self._send_json(200, {"available": False, "total": 0, "starred_total": 0, "authors": []})
            q_text = query.get("q", [""])[0]
            sort = query.get("sort", ["recent"])[0]
            starred_only = query.get("starred_only", ["0"])[0].lower() in {"1", "true", "yes"}
            seed_raw = query.get("seed", [""])[0]
            seed = int(seed_raw) if seed_raw.lstrip("-").isdigit() else None
            try:
                limit = self._query_int(query, "limit", 36, minimum=1, maximum=200)
                offset = self._query_int(query, "offset", 0, minimum=0)
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            cache_key = (
                f"{_database_version(output / 'x_likes_archive.db')}"
                f"|{q_text}|{sort}|{int(starred_only)}|{seed}|{limit}|{offset}"
            )
            cached = _authors_cache_get(cache_key)
            if cached is None:
                payload = read_archive_authors(
                    output,
                    query=q_text,
                    sort=sort,
                    starred_only=starred_only,
                    seed=seed,
                    limit=limit,
                    offset=offset,
                    include_covers=True,
                )
                etag = '"' + hashlib.sha1(cache_key.encode("utf-8")).hexdigest()[:32] + '"'
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                _authors_cache_put(cache_key, etag, body)
            else:
                etag, body = cached
            if self.headers.get("If-None-Match", "").strip() == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "private, no-cache")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "private, no-cache")
            self.send_header("ETag", etag)
            self.end_headers()
            self.wfile.write(body)
            return

        if path.startswith("/api/authors/"):
            author_id = unquote(path[len("/api/authors/") :]).strip("/")
            if not author_id or "/" in author_id:
                return self._send_json(404, {"error": "无效的作者路径"})
            output = self._output_dir()
            if output is None:
                return self._send_json(404, {"error": "尚未配置归档目录"})
            kind = query.get("kind", [""])[0] or None
            try:
                limit = self._query_int(query, "limit", 60, minimum=1, maximum=200)
                offset = self._query_int(query, "offset", 0, minimum=0)
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            try:
                detail = read_author_detail(output, author_id, kind=kind, limit=limit, offset=offset)
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            if not detail.get("found"):
                return self._send_json(404, {"error": "找不到该作者"})
            return self._send_json(200, detail)

        if path == "/api/runs":
            output = self._output_dir()
            if output is None:
                return self._send_json(200, {"available": False, "runs": [], "summary": {}})
            insights = read_archive_insights(output, include_authors=False)
            runs = read_recent_runs(output, limit=40)
            return self._send_json(
                200,
                {
                    "available": bool(insights.get("available")),
                    "summary": insights.get("summary", {}),
                    "media_done": insights.get("media_done", 0),
                    "gone_count": insights.get("gone_count", 0),
                    "failed_count": insights.get("failed_count", 0),
                    "runs": runs,
                },
            )

        if path == "/api/failures":
            output = self._output_dir()
            if output is None:
                return self._send_json(200, {"available": False, "total": 0, "failed": []})
            state = query.get("state", ["failed"])[0]
            kind = query.get("kind", [""])[0] or None
            try:
                limit = self._query_int(query, "limit", 60, minimum=1, maximum=200)
                offset = self._query_int(query, "offset", 0, minimum=0)
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})
            try:
                return self._send_json(
                    200,
                    read_archive_failures(output, state=state, kind=kind, limit=limit, offset=offset),
                )
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})

        if path == "/api/backups":
            output = self._output_dir()
            if output is None:
                return self._send_json(200, {"backups": []})
            items = []
            for p in reversed(list_backups(output)):
                stat = p.stat()
                items.append(
                    {
                        "name": p.name,
                        "size": stat.st_size,
                        "mtime": stat.st_mtime,
                    }
                )
            return self._send_json(200, {"backups": items})

        if path == "/media/file":
            rel = query.get("path", [""])[0]
            return self._serve_media_file(rel)

        if path == "/media/thumb":
            rel = query.get("path", [""])[0]
            return self._serve_thumbnail(rel)

        self._send_json(404, {"error": "接口不存在"})

    def do_POST(self) -> None:  # noqa: N802
        if self._reject_foreign_request():
            return
        path = urlsplit(self.path).path

        if path == "/api/auth/login":
            try:
                body = self._read_json_body()
            except Exception as exc:
                return self._send_json(400, {"error": str(exc)})
            pwd_hash = self._password_hash()
            password = str(body.get("password") or "")
            if not verify_password(password, pwd_hash):
                return self._send_json(403, {"error": "访问密码错误"})
            token = self.server.issue_session_token(pwd_hash)
            cookie = (
                f"{SESSION_COOKIE_NAME}={token}; Path=/; Max-Age={SESSION_MAX_AGE_SECONDS}; "
                "HttpOnly; SameSite=Lax"
            )
            return self._send_json(200, {"authenticated": True}, extra_headers={"Set-Cookie": cookie})

        if path == "/api/auth/logout":
            cookie = f"{SESSION_COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
            return self._send_json(200, {"authenticated": False}, extra_headers={"Set-Cookie": cookie})

        if not self._require_auth():
            return

        try:
            body = self._read_json_body()
        except Exception as exc:
            return self._send_json(400, {"error": str(exc)})

        try:
            if path == "/api/actions/sync":
                mode = str(body.get("mode") or "incremental")
                max_posts_raw = body.get("max_posts")
                max_posts = int(max_posts_raw) if max_posts_raw is not None else None
                task = self.server.service.start_sync(mode=mode, max_posts=max_posts)
                return self._send_json(202, {"started": True, "task": task})

            if path == "/api/actions/cancel":
                cancelled = self.server.service.cancel_active_task()
                return self._send_json(200, {"cancelled": cancelled})

            if path == "/api/actions/import-cookie":
                cookie_text = str(body.get("cookie_text") or "")
                username = body.get("username")
                task = self.server.service.start_import_cookie(
                    cookie_text, str(username) if username is not None else None
                )
                return self._send_json(202, {"started": True, "task": task})

            if path == "/api/actions/verify-firefox":
                task = self.server.service.start_verify_firefox()
                return self._send_json(202, {"started": True, "task": task})

            if path == "/api/actions/clear-session":
                self.server.service.clear_browser_session()
                return self._send_json(200, {"cleared": True})

            if path == "/api/actions/retry-failed":
                task = self.server.service.start_maintenance_action("retry_failed")
                return self._send_json(202, {"started": True, "task": task})

            if path == "/api/actions/verify":
                task = self.server.service.start_maintenance_action("verify")
                return self._send_json(202, {"started": True, "task": task})

            if path == "/api/actions/backup":
                task = self.server.service.start_maintenance_action("backup")
                return self._send_json(202, {"started": True, "task": task})

            if path == "/api/actions/restore":
                filename = str(body.get("filename") or "").strip()
                output = self._output_dir()
                if output is None or not filename:
                    return self._send_json(400, {"error": "请指定要恢复的备份文件名"})
                bdir = backup_dir_for(output).resolve()
                target = (bdir / filename).resolve()
                try:
                    target.relative_to(bdir)
                except ValueError:
                    return self._send_json(403, {"error": "非法的备份文件路径"})
                if not target.is_file():
                    return self._send_json(404, {"error": "找不到指定备份文件"})
                task = self.server.service.start_maintenance_action(
                    "restore", {"backup_path": str(target)}
                )
                return self._send_json(202, {"started": True, "task": task})

            if path == "/api/actions/clear-risk-pause":
                return self._send_json(200, self.server.service.clear_risk_pause())

            if path == "/api/actions/check-update":
                return self._send_json(200, self.server.service.check_for_updates(force=True))

            if path == "/api/webhook/test":
                settings = self.server.service.get_settings()
                webhook_url = str(body.get("webhook_url") or settings.get("webhook_url") or "").strip()
                proxy_url = str(body.get("proxy_url") or settings.get("proxy_url") or "").strip()
                ok, detail = send_webhook_notification(
                    webhook_url,
                    event="test",
                    title="X 点赞媒体归档器 — Webhook 测试",
                    message="这是一条来自归档后台服务的测试通知，说明告警通道工作正常。",
                    proxy_url=proxy_url,
                )
                return self._send_json(200 if ok else 400, {"ok": ok, "detail": detail})
        except ValueError as exc:
            return self._send_json(400, {"error": str(exc)})
        except RuntimeError as exc:
            return self._send_json(409, {"error": str(exc)})

        self._send_json(404, {"error": "接口不存在"})

    def do_PUT(self) -> None:  # noqa: N802
        if self._reject_foreign_request():
            return
        path = urlsplit(self.path).path
        if not self._require_auth():
            return
        try:
            body = self._read_json_body()
        except Exception as exc:
            return self._send_json(400, {"error": str(exc)})

        if path == "/api/settings":
            try:
                updated = self.server.service.update_user_settings(body)
                return self._send_json(200, updated)
            except ValueError as exc:
                return self._send_json(400, {"error": str(exc)})

        if path == "/api/autostart":
            enabled = bool(body.get("enabled", True))
            ok, message = self.server.service.set_autostart(enabled)
            return self._send_json(200 if ok else 400, {"ok": ok, "message": message})

        if path.startswith("/api/authors/") and path.endswith("/alias"):
            author_id = unquote(path[len("/api/authors/") : -len("/alias")]).strip("/")
            output = self._output_dir()
            if output is None or not author_id:
                return self._send_json(400, {"error": "缺少归档目录或作者 ID"})
            alias = str(body.get("alias") or "").strip()
            try:
                db = self._open_archive_for_write(output)
            except FileNotFoundError as exc:
                return self._send_json(404, {"error": str(exc)})
            try:
                db.set_author_alias(author_id, alias)
            except sqlite3.Error as exc:
                return self._send_json(409, {"error": f"归档数据库暂时不可写：{exc}"})
            finally:
                db.close()
            return self._send_json(200, {"ok": True, "alias": alias})

        if path.startswith("/api/authors/") and path.endswith("/star"):
            author_id = unquote(path[len("/api/authors/") : -len("/star")]).strip("/")
            output = self._output_dir()
            if output is None or not author_id:
                return self._send_json(400, {"error": "缺少归档目录或作者 ID"})
            starred = bool(body.get("starred", True))
            try:
                db = self._open_archive_for_write(output)
            except FileNotFoundError as exc:
                return self._send_json(404, {"error": str(exc)})
            try:
                found = db.set_author_starred(author_id, starred)
            except sqlite3.Error as exc:
                return self._send_json(409, {"error": f"归档数据库暂时不可写：{exc}"})
            finally:
                db.close()
            if not found:
                return self._send_json(404, {"error": "找不到该作者"})
            return self._send_json(200, {"ok": True, "is_starred": starred})

        self._send_json(404, {"error": "接口不存在"})

    def _serve_static(self, filename: str) -> None:
        if filename == "favicon.ico":
            from archiver.config import app_icon_file

            try:
                payload = app_icon_file().read_bytes()
            except (OSError, FileNotFoundError):
                return self._send_json(404, {"error": "图标资源缺失"})
            return self._send_bytes(200, "image/x-icon", payload, cache="no-cache")
        target = (self.server.web_root / filename).resolve()
        try:
            target.relative_to(self.server.web_root.resolve())
        except ValueError:
            return self._send_json(403, {"error": "禁止访问"})
        if not target.is_file():
            return self._send_json(404, {"error": "资源不存在"})
        self._send_bytes(200, _guess_mime_type(target), target.read_bytes(), cache="no-cache")

    def _serve_media_file(self, rel_path: str) -> None:
        target = self._safe_media_target(rel_path)
        if target is None:
            return self._send_json(403, {"error": "非法的媒体路径"})
        if not target.is_file():
            return self._send_json(404, {"error": "媒体文件不存在"})

        size = target.stat().st_size
        mime = _guess_mime_type(target)
        range_header = self.headers.get("Range")
        if range_header:
            parsed_range = _parse_range_header(range_header, size)
            if parsed_range is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = parsed_range
            chunk_len = end - start + 1
            self.send_response(206)
            self.send_header("Content-Type", mime)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Length", str(chunk_len))
            self.send_header("Cache-Control", "private, max-age=3600")
            self.end_headers()
            try:
                with target.open("rb") as f:
                    f.seek(start)
                    remaining = chunk_len
                    while remaining > 0:
                        data = f.read(min(262144, remaining))
                        if not data:
                            break
                        self.wfile.write(data)
                        remaining -= len(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            return

        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        try:
            with target.open("rb") as f:
                while True:
                    data = f.read(262144)
                    if not data:
                        break
                    self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def _serve_thumbnail(self, rel_path: str) -> None:
        target = self._safe_media_target(rel_path)
        if target is None:
            return self._send_json(403, {"error": "非法的媒体路径"})
        if not target.is_file():
            return self._send_json(404, {"error": "媒体文件不存在"})
        thumb = _get_or_create_thumbnail(target, rel_path)
        if thumb is None:
            return self._send_json(404, {"error": "不支持生成缩略图"})
        try:
            stat = thumb.stat()
        except OSError:
            return self._send_json(404, {"error": "缩略图不可读"})
        etag = f'"{thumb.name}"'
        if self.headers.get("If-None-Match", "").strip() == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "public, max-age=604800")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(stat.st_size))
        # The filename is a content hash of path+mtime+size, so the bytes for a
        # given URL never change and the browser may keep them indefinitely.
        self.send_header("Cache-Control", "public, max-age=604800, immutable")
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", self.date_time_string(stat.st_mtime))
        self.end_headers()
        try:
            with thumb.open("rb") as handle:
                while True:
                    chunk = handle.read(262144)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def _handle_sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        sub = self.server.service.subscribe()
        try:
            snap = json.dumps(self.server.service.status_snapshot(), ensure_ascii=False)
            self.wfile.write(f"event: status\ndata: {snap}\n\n".encode("utf-8"))
            self.wfile.flush()
            while not self.server.service.is_stopped():
                try:
                    event_name, payload = sub.get(timeout=15)
                    data = json.dumps(payload, ensure_ascii=False)
                    self.wfile.write(f"event: {event_name}\ndata: {data}\n\n".encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            self.server.service.unsubscribe(sub)
