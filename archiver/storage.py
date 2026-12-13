"""SQLite archive index, locking, backup/restore, verification, and read queries."""

from __future__ import annotations

import hashlib
import json
import msvcrt
import shutil
import sqlite3
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from archiver.config import BACKUP_DIR_NAME, MAX_BACKUPS, MAX_RESTORE_SNAPSHOTS
from archiver.errors import ArchiveInUseError
from archiver.parser import (
    ArchiveVerification,
    DownloadReceipt,
    Media,
    Tweet,
    readable_author_folder_name,
    sanitize_component,
)


class ArchiveRunLock:
    """A Windows advisory lock that is released automatically if the process exits."""

    def __init__(self, output_dir: Path):
        self.path = output_dir / ".x_likes_archive.lock"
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
            raise ArchiveInUseError("这个归档目录正在被另一份 X 点赞媒体归档器使用。") from exc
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

    def __enter__(self) -> ArchiveRunLock:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


def store_media_path(output_dir: Path, target: Path) -> str:
    """Store paths relative to output_dir (POSIX style) when possible."""
    try:
        rel = target.resolve().relative_to(output_dir.resolve())
        return rel.as_posix()
    except ValueError:
        return str(target)


def resolve_media_path(output_dir: Path, stored_path: str) -> Path:
    """Resolve a stored media path (relative or legacy absolute) under output_dir."""
    text = (stored_path or "").strip()
    if not text:
        return output_dir
    candidate = Path(text)
    if not candidate.is_absolute():
        return output_dir / candidate
    if candidate.is_file():
        return candidate
    # Fallback for moved archives with legacy absolute paths in SQLite.
    if candidate.parent.name:
        relocated = output_dir / candidate.parent.name / candidate.name
        if relocated.is_file() or relocated.parent.is_dir():
            return relocated
    direct = output_dir / candidate.name
    if direct.is_file():
        return direct
    return candidate


def to_relative_media_path(output_dir: Path, stored_path: str) -> str | None:
    """Return a clean POSIX path relative to output_dir if inside it, else None."""
    resolved = resolve_media_path(output_dir, stored_path)
    try:
        rel = resolved.resolve().relative_to(output_dir.resolve())
        return rel.as_posix()
    except ValueError:
        return None


def save_post_metadata(tweet: Tweet, folder: Path) -> bool:
    """Write or update post JSON metadata only when needed, preserving extra keys."""
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{tweet.post_id}.json"
    core_payload: dict[str, Any] = {
        "post_id": tweet.post_id,
        "author_id": tweet.author_id,
        "author_handle": tweet.author_handle,
        "text": tweet.text,
        "created_at": tweet.created_at,
        "post_url": tweet.post_url,
        "media": [asdict(item) for item in tweet.media],
        "author_name": tweet.author_name,
    }
    existing: dict[str, Any] = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError):
            existing = {}
        if existing and all(existing.get(key) == value for key, value in core_payload.items()):
            return False

    merged = dict(existing)
    merged.update(core_payload)
    merged["archived_at"] = existing.get("archived_at") or datetime.now(timezone.utc).isoformat()
    temporary = target.with_suffix(".json.part")
    temporary.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(target)
    return True


class ArchiveDatabase:
    SCHEMA_VERSION = 5

    def __init__(self, output_dir: Path):
        self.output_dir = output_dir
        self.path = output_dir / "x_likes_archive.db"
        self.connection = sqlite3.connect(self.path)
        self.connection.execute("PRAGMA journal_mode=WAL")
        # WAL + NORMAL keeps commits crash-safe for the application while
        # avoiding an fsync per SQL statement on spinning disks.
        self.connection.execute("PRAGMA synchronous=NORMAL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA busy_timeout=5000")
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS archive_meta (
              key TEXT PRIMARY KEY,
              value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS posts (
              post_id TEXT PRIMARY KEY,
              author_id TEXT NOT NULL,
              author_handle TEXT NOT NULL,
              post_url TEXT NOT NULL,
              crawled_at TEXT NOT NULL,
              last_seen_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS authors (
              author_id TEXT PRIMARY KEY,
              author_handle TEXT NOT NULL,
              author_name TEXT NOT NULL DEFAULT '',
              author_alias TEXT NOT NULL DEFAULT '',
              folder_name TEXT NOT NULL,
              first_seen_at TEXT NOT NULL,
              last_seen_at TEXT NOT NULL,
              is_starred INTEGER NOT NULL DEFAULT 0,
              starred_at TEXT
            );
            CREATE TABLE IF NOT EXISTS media (
              post_id TEXT NOT NULL,
              source_url TEXT NOT NULL,
              kind TEXT NOT NULL,
              target_path TEXT NOT NULL,
              downloaded_at TEXT NOT NULL,
              sha256 TEXT,
              byte_size INTEGER,
              content_type TEXT,
              state TEXT NOT NULL DEFAULT 'done',
              attempts INTEGER NOT NULL DEFAULT 0,
              last_error TEXT,
              updated_at TEXT,
              PRIMARY KEY (post_id, source_url),
              FOREIGN KEY (post_id) REFERENCES posts(post_id)
            );
            CREATE TABLE IF NOT EXISTS runs (
              run_id TEXT PRIMARY KEY,
              username TEXT NOT NULL,
              automatic INTEGER NOT NULL,
              started_at TEXT NOT NULL,
              finished_at TEXT,
              state TEXT NOT NULL,
              posts_found INTEGER NOT NULL DEFAULT 0,
              media_downloaded INTEGER NOT NULL DEFAULT 0,
              media_skipped INTEGER NOT NULL DEFAULT 0,
              media_failed INTEGER NOT NULL DEFAULT 0,
              media_gone INTEGER NOT NULL DEFAULT 0,
              early_stopped INTEGER NOT NULL DEFAULT 0,
              detail TEXT
            );
            """
        )
        self._ensure_column("media", "byte_size", "INTEGER")
        self._ensure_column("media", "content_type", "TEXT")
        self._ensure_column("media", "state", "TEXT NOT NULL DEFAULT 'done'")
        self._ensure_column("media", "attempts", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("media", "last_error", "TEXT")
        self._ensure_column("media", "updated_at", "TEXT")
        self._ensure_column("authors", "author_alias", "TEXT NOT NULL DEFAULT ''")
        self._ensure_column("authors", "is_starred", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("authors", "starred_at", "TEXT")
        self._ensure_column("runs", "media_gone", "INTEGER NOT NULL DEFAULT 0")
        self._ensure_column("runs", "early_stopped", "INTEGER NOT NULL DEFAULT 0")
        self.connection.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_posts_author_id ON posts(author_id);
            CREATE INDEX IF NOT EXISTS idx_media_post_state_dl ON media(post_id, state, downloaded_at DESC);
            CREATE INDEX IF NOT EXISTS idx_authors_starred_seen ON authors(is_starred DESC, last_seen_at DESC);
            """
        )
        self._register_existing_authors()
        self.set_meta("schema_version", str(self.SCHEMA_VERSION))
        if not self.get_meta("archive_id"):
            self.set_meta("archive_id", uuid.uuid4().hex)
        self.connection.commit()

    @classmethod
    def open_existing(cls, output_dir: Path) -> "ArchiveDatabase":
        """Open an already-initialised archive without re-running schema setup.

        Schema creation, column migrations, index creation and the author
        backfill are all write operations. Running them on a per-request path
        contends with a sync worker for the write lock and re-scans every post
        on each call, so single-row requests must skip them. The caller is
        responsible for confirming the database file exists first.
        """
        instance = cls.__new__(cls)
        instance.output_dir = output_dir
        instance.path = output_dir / "x_likes_archive.db"
        instance.connection = sqlite3.connect(instance.path)
        instance.connection.execute("PRAGMA busy_timeout=5000")
        instance.connection.execute("PRAGMA journal_mode=WAL")
        instance.connection.execute("PRAGMA synchronous=NORMAL")
        instance.connection.execute("PRAGMA foreign_keys=ON")
        return instance

    def _ensure_column(self, table: str, name: str, definition: str) -> bool:
        columns = {row[1] for row in self.connection.execute(f"PRAGMA table_info({table})")}
        if name not in columns:
            self.connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            return True
        return False

    def _register_existing_authors(self) -> None:
        missing = self.connection.execute(
            """
            SELECT COUNT(*) FROM posts p
            WHERE NOT EXISTS (SELECT 1 FROM authors a WHERE a.author_id = p.author_id)
            """
        ).fetchone()[0]
        if not missing:
            return
        rows = self.connection.execute(
            """
            SELECT author_id, MAX(author_handle) AS author_handle, MAX(last_seen_at) AS last_seen_at
            FROM posts GROUP BY author_id
            """
        ).fetchall()
        for author_id, author_handle, last_seen_at in rows:
            media_row = self.connection.execute(
                """
                SELECT m.target_path
                FROM media m JOIN posts p ON p.post_id = m.post_id
                WHERE p.author_id = ?
                ORDER BY m.updated_at DESC LIMIT 1
                """,
                (author_id,),
            ).fetchone()
            legacy_folder = self.output_dir / (
                f"@{sanitize_component(str(author_handle), 'unknown')}__"
                f"{sanitize_component(str(author_id), 'unknown')}"
            )
            resolved_media = resolve_media_path(self.output_dir, str(media_row[0])) if media_row and str(media_row[0]).strip() else None
            folder_name = (
                resolved_media.parent.name
                if resolved_media is not None and resolved_media.parent != self.output_dir
                else legacy_folder.name if legacy_folder.is_dir()
                else readable_author_folder_name("", str(author_handle))
            )
            timestamp = str(last_seen_at or datetime.now(timezone.utc).isoformat())
            self.connection.execute(
                """
                INSERT OR IGNORE INTO authors(
                    author_id, author_handle, author_name, folder_name, first_seen_at, last_seen_at
                ) VALUES (?, ?, '', ?, ?, ?)
                """,
                (str(author_id), str(author_handle), folder_name, timestamp, timestamp),
            )

    def set_meta(self, key: str, value: str) -> None:
        self.connection.execute(
            "INSERT INTO archive_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def get_meta(self, key: str) -> str | None:
        row = self.connection.execute("SELECT value FROM archive_meta WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row else None

    def ensure_archive_owner(self, username: str) -> None:
        normalized = username.casefold()
        owner = self.get_meta("archive_username")
        if owner and owner.casefold() != normalized:
            raise ValueError(
                f"此归档目录已绑定 @{owner}。请为 @{username} 选择另一个目录，避免混合不同账号的点赞。"
            )
        if not owner:
            self.set_meta("archive_username", username)
        self.connection.commit()

    def start_run(self, username: str, automatic: bool) -> str:
        run_id = uuid.uuid4().hex
        self.connection.execute(
            """
            UPDATE runs
            SET state='interrupted', finished_at=?, detail='程序在运行期间退出，未正常结束'
            WHERE state='running'
            """,
            (datetime.now(timezone.utc).isoformat(),),
        )
        self.connection.execute(
            """
            INSERT INTO runs(run_id, username, automatic, started_at, state)
            VALUES (?, ?, ?, ?, 'running')
            """,
            (run_id, username, int(automatic), datetime.now(timezone.utc).isoformat()),
        )
        self.connection.commit()
        return run_id

    def finish_run(
        self,
        run_id: str,
        *,
        state: str,
        posts_found: int,
        media_downloaded: int,
        media_skipped: int,
        media_failed: int,
        media_gone: int = 0,
        early_stopped: bool = False,
        detail: str = "",
    ) -> None:
        self.connection.execute(
            """
            UPDATE runs
            SET finished_at=?, state=?, posts_found=?, media_downloaded=?, media_skipped=?,
                media_failed=?, media_gone=?, early_stopped=?, detail=?
            WHERE run_id=?
            """,
            (
                datetime.now(timezone.utc).isoformat(),
                state,
                posts_found,
                media_downloaded,
                media_skipped,
                media_failed,
                media_gone,
                int(early_stopped),
                detail[:1000],
                run_id,
            ),
        )
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def _dict_rows(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cursor = self.connection.execute(sql, parameters)
        columns = [description[0] for description in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def failed_media(self, limit: int | None = 200) -> list[dict[str, Any]]:
        """List retryable failed media rows, newest first; limit=None means every failure."""
        query = """
            SELECT m.post_id, m.source_url, m.kind, m.target_path, m.attempts,
                   m.last_error, m.updated_at, p.post_url, p.author_handle
            FROM media m LEFT JOIN posts p ON p.post_id = m.post_id
            WHERE m.state = 'failed'
            ORDER BY m.updated_at DESC
            """
        if limit is None:
            return self._dict_rows(query, ())
        return self._dict_rows(query + " LIMIT ?", (limit,))

    def failed_media_count(self) -> int:
        return int(
            self.connection.execute("SELECT COUNT(*) FROM media WHERE state = 'failed'").fetchone()[0]
        )

    def touch_post(self, tweet: Tweet) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.connection.execute(
            """
            INSERT INTO posts(post_id, author_id, author_handle, post_url, crawled_at, last_seen_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(post_id) DO UPDATE SET
              author_id=excluded.author_id,
              author_handle=excluded.author_handle,
              post_url=excluded.post_url,
              last_seen_at=excluded.last_seen_at
            """,
            (tweet.post_id, tweet.author_id, tweet.author_handle, tweet.post_url, now, now),
        )
        self.connection.commit()

    def author_folder_for(self, tweet: Tweet) -> Path:
        """Return one stable, readable directory per publisher ID."""
        now = datetime.now(timezone.utc).isoformat()
        row = self.connection.execute(
            "SELECT folder_name FROM authors WHERE author_id = ?", (tweet.author_id,)
        ).fetchone()
        if row:
            folder_name = str(row[0])
            self.connection.execute(
                """
                UPDATE authors
                SET author_handle=?, author_name=?, last_seen_at=?
                WHERE author_id=?
                """,
                (tweet.author_handle, tweet.author_name, now, tweet.author_id),
            )
            self.connection.commit()
            return self.output_dir / folder_name

        folder_name = readable_author_folder_name(tweet.author_name, tweet.author_handle)
        collision = self.connection.execute(
            "SELECT 1 FROM authors WHERE folder_name = ?", (folder_name,)
        ).fetchone()
        if collision:
            folder_name = f"{folder_name} · {sanitize_component(tweet.author_id, 'author')[-6:]}"
        self.connection.execute(
            """
            INSERT INTO authors(author_id, author_handle, author_name, author_alias, folder_name, first_seen_at, last_seen_at)
            VALUES (?, ?, ?, '', ?, ?, ?)
            """,
            (tweet.author_id, tweet.author_handle, tweet.author_name, folder_name, now, now),
        )
        self.connection.commit()
        return self.output_dir / folder_name

    def set_author_alias(self, author_id: str, alias: str) -> None:
        self.connection.execute(
            "UPDATE authors SET author_alias = ? WHERE author_id = ?",
            (sanitize_component(alias, ""), author_id),
        )
        self.connection.commit()

    def set_author_starred(self, author_id: str, starred: bool) -> bool:
        starred_at = datetime.now(timezone.utc).isoformat() if starred else None
        cursor = self.connection.execute(
            "UPDATE authors SET is_starred = ?, starred_at = ? WHERE author_id = ?",
            (1 if starred else 0, starred_at, author_id),
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def downloaded_path(self, post_id: str, source_url: str) -> Path | None:
        row = self.connection.execute(
            "SELECT target_path FROM media WHERE post_id = ? AND source_url = ? AND state = 'done'",
            (post_id, source_url),
        ).fetchone()
        if not row:
            return None
        resolved = resolve_media_path(self.output_dir, str(row[0]))
        if resolved.is_file():
            return resolved
        return None

    def is_post_fully_archived(self, post_id: str, expected_media_urls: Iterable[str]) -> bool:
        """Return True when a post is already in DB with no pending/missing media."""
        exists = self.connection.execute(
            "SELECT 1 FROM posts WHERE post_id = ?", (post_id,)
        ).fetchone()
        if not exists:
            return False
        rows = self.connection.execute(
            "SELECT source_url, target_path, state FROM media WHERE post_id = ?",
            (post_id,),
        ).fetchall()
        by_url: dict[str, tuple[str, str]] = {}
        for url, target_path, state in rows:
            if state == "failed":
                return False
            by_url[str(url)] = (str(target_path), str(state))
        urls = [str(url) for url in expected_media_urls]
        if not urls:
            return True
        for url in urls:
            entry = by_url.get(url)
            if entry is None:
                return False
            target_path, state = entry
            if state == "gone":
                continue
            if state != "done":
                return False
            if not resolve_media_path(self.output_dir, target_path).is_file():
                return False
        return True

    def reusable_media(self, source_url: str) -> tuple[Path, DownloadReceipt] | None:
        """Return an existing successful copy of the same canonical media URL."""
        row = self.connection.execute(
            """
            SELECT target_path, sha256, byte_size, content_type
            FROM media
            WHERE source_url = ? AND state = 'done'
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (source_url,),
        ).fetchone()
        if not row:
            return None
        path = resolve_media_path(self.output_dir, str(row[0]))
        if not path.is_file() or not row[1] or row[2] is None:
            return None
        if path.stat().st_size != int(row[2]):
            return None
        return path, DownloadReceipt(str(row[1]), int(row[2]), str(row[3] or ""))

    def record_media(self, post_id: str, media: Media, target: Path, receipt: DownloadReceipt) -> None:
        now = datetime.now(timezone.utc).isoformat()
        stored = store_media_path(self.output_dir, target)
        self.connection.execute(
            """
            INSERT INTO media(
              post_id, source_url, kind, target_path, downloaded_at, sha256,
              byte_size, content_type, state, attempts, last_error, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'done', 1, NULL, ?)
            ON CONFLICT(post_id, source_url) DO UPDATE SET
              kind=excluded.kind,
              target_path=excluded.target_path,
              downloaded_at=excluded.downloaded_at,
              sha256=excluded.sha256,
              byte_size=excluded.byte_size,
              content_type=excluded.content_type,
              state='done',
              attempts=media.attempts + 1,
              last_error=NULL,
              updated_at=excluded.updated_at
            """,
            (
                post_id,
                media.source_url,
                media.kind,
                stored,
                now,
                receipt.sha256,
                receipt.byte_size,
                receipt.content_type,
                now,
            ),
        )
        self.connection.commit()

    def record_media_failure(
        self, post_id: str, media: Media, target: Path, error: str, *, state: str = "failed"
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        stored = store_media_path(self.output_dir, target)
        self.connection.execute(
            """
            INSERT INTO media(
              post_id, source_url, kind, target_path, downloaded_at, sha256,
              state, attempts, last_error, updated_at
            )
            VALUES (?, ?, ?, ?, ?, NULL, ?, 1, ?, ?)
            ON CONFLICT(post_id, source_url) DO UPDATE SET
              kind=excluded.kind,
              target_path=excluded.target_path,
              state=excluded.state,
              attempts=media.attempts + 1,
              last_error=excluded.last_error,
              updated_at=excluded.updated_at
            """,
            (post_id, media.source_url, media.kind, stored, now, state, error[:1000], now),
        )
        self.connection.commit()

    def record_media_gone(self, post_id: str, media: Media, target: Path, error: str) -> None:
        self.record_media_failure(post_id, media, target, error, state="gone")

    def verify_media(self, log: Callable[[str], None] | None = None) -> ArchiveVerification:
        rows = self.connection.execute(
            "SELECT target_path, sha256 FROM media WHERE state = 'done' ORDER BY target_path"
        ).fetchall()
        failed = self.connection.execute("SELECT COUNT(*) FROM media WHERE state = 'failed'").fetchone()[0]
        verified = missing = mismatched = 0
        for index, (path_text, expected_digest) in enumerate(rows, start=1):
            path = resolve_media_path(self.output_dir, str(path_text))
            if not path.is_file():
                missing += 1
                if log:
                    log(f"校验缺失: {path.name}")
                continue
            digest = hashlib.sha256()
            try:
                with path.open("rb") as file:
                    for chunk in iter(lambda: file.read(1024 * 1024), b""):
                        digest.update(chunk)
            except OSError as exc:
                missing += 1
                if log:
                    log(f"无法读取 {path.name}: {exc}")
                continue
            if expected_digest and digest.hexdigest() != expected_digest:
                mismatched += 1
                if log:
                    log(f"校验不匹配: {path.name}")
            else:
                verified += 1
            if log and index % 50 == 0:
                log(f"正在校验本地归档：{index}/{len(rows)}")
        return ArchiveVerification(len(rows), verified, missing, mismatched, int(failed))


def _open_archive_readonly(database_path: Path) -> sqlite3.Connection:
    """Open archive data for UI browsing without becoming another writer."""
    connection = sqlite3.connect(f"{database_path.resolve().as_uri()}?mode=ro", uri=True)
    connection.execute("PRAGMA busy_timeout=3000")
    connection.row_factory = sqlite3.Row
    return connection


def ensure_database_upgraded(output_dir: Path) -> None:
    """Upgrade an existing archive DB to current schema and indexes if needed."""
    database_path = output_dir / "x_likes_archive.db"
    if not database_path.is_file():
        return
    try:
        conn = _open_archive_readonly(database_path)
        try:
            row = conn.execute(
                "SELECT value FROM archive_meta WHERE key = 'schema_version'"
            ).fetchone()
            version = int(row[0]) if row and str(row[0]).isdigit() else 0
        finally:
            conn.close()
    except sqlite3.Error:
        version = 0
    if version >= ArchiveDatabase.SCHEMA_VERSION:
        return
    try:
        with ArchiveRunLock(output_dir):
            db = ArchiveDatabase(output_dir)
            db.close()
    except (ArchiveInUseError, sqlite3.Error, OSError):
        pass


def read_archive_insights(output_dir: Path, *, include_authors: bool = True) -> dict[str, Any]:
    """Read history, failures, and the last verification without taking the run lock."""
    database_path = output_dir / "x_likes_archive.db"
    if not database_path.is_file():
        return {"available": False}
    try:
        connection = _open_archive_readonly(database_path)
        try:
            summary_row = connection.execute(
                """
                SELECT COUNT(*), COALESCE(SUM(media_downloaded), 0),
                       COALESCE(SUM(media_skipped), 0), COALESCE(SUM(media_failed), 0)
                FROM runs
                """
            ).fetchone()
            runs = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT *
                    FROM runs ORDER BY started_at DESC LIMIT 20
                    """
                )
            ]
            failed = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT m.post_id, m.source_url, m.kind, m.target_path, m.attempts,
                           m.last_error, m.updated_at, m.state, p.post_url, p.author_handle
                    FROM media m LEFT JOIN posts p ON p.post_id = m.post_id
                    WHERE m.state = 'failed'
                    ORDER BY m.updated_at DESC LIMIT 6
                    """
                )
            ]
            failed_count = int(
                connection.execute("SELECT COUNT(*) FROM media WHERE state = 'failed'").fetchone()[0]
            )
            gone_count = int(
                connection.execute("SELECT COUNT(*) FROM media WHERE state = 'gone'").fetchone()[0]
            )
            done_count = int(
                connection.execute("SELECT COUNT(*) FROM media WHERE state = 'done'").fetchone()[0]
            )
            authors: list[dict[str, Any]] = []
            if include_authors:
                author_table = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='authors'"
                ).fetchone()
                if author_table:
                    authors = [
                        dict(row)
                        for row in connection.execute(
                            """
                            SELECT a.author_id, a.author_handle, a.author_name, a.author_alias, a.folder_name,
                                   a.last_seen_at, COUNT(DISTINCT p.post_id) AS posts_count,
                                   COUNT(m.source_url) AS media_count, MIN(m.target_path) AS sample_path
                            FROM authors a
                            LEFT JOIN posts p ON p.author_id = a.author_id
                            LEFT JOIN media m ON m.post_id = p.post_id AND m.state = 'done'
                            GROUP BY a.author_id
                            ORDER BY a.last_seen_at DESC LIMIT 100
                            """
                        )
                    ]
                else:
                    authors = [
                        dict(row)
                        for row in connection.execute(
                            """
                            SELECT p.author_id, MAX(p.author_handle) AS author_handle,
                                   '' AS author_name, '' AS author_alias, '' AS folder_name,
                                   MAX(p.last_seen_at) AS last_seen_at,
                                   COUNT(DISTINCT p.post_id) AS posts_count,
                                   COUNT(m.source_url) AS media_count, MIN(m.target_path) AS sample_path
                            FROM posts p
                            LEFT JOIN media m ON m.post_id = p.post_id AND m.state = 'done'
                            GROUP BY p.author_id
                            ORDER BY last_seen_at DESC LIMIT 100
                            """
                        )
                    ]
            verification_row = connection.execute(
                "SELECT value FROM archive_meta WHERE key = 'last_verification'"
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return {"available": False}
    verification = None
    if verification_row:
        try:
            verification = json.loads(verification_row[0])
        except (json.JSONDecodeError, TypeError):
            verification = None
    return {
        "available": True,
        "summary": {
            "runs": int(summary_row[0]),
            "downloaded": int(summary_row[1]),
            "skipped": int(summary_row[2]),
            "failed": int(summary_row[3]),
        },
        "media_done": done_count,
        "gone_count": gone_count,
        "runs": runs,
        "failed": failed,
        "failed_count": failed_count,
        "authors": authors,
        "verification": verification,
    }


def _like_pattern(query: str) -> str:
    return "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def read_archive_authors(
    output_dir: Path,
    *,
    query: str = "",
    sort: str = "recent",
    starred_only: bool = False,
    seed: int | None = None,
    limit: int = 60,
    offset: int = 0,
    include_covers: bool = False,
) -> dict[str, Any]:
    """Read one searchable author page directly from SQLite without full-table JOINs."""
    database_path = output_dir / "x_likes_archive.db"
    if not database_path.is_file():
        return {"available": False, "total": 0, "starred_total": 0, "authors": []}
    if limit <= 0 or offset < 0:
        raise ValueError("作者分页参数无效")

    try:
        connection = _open_archive_readonly(database_path)
        try:
            has_authors = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='authors'"
            ).fetchone()
            if has_authors:
                cols = {row[1] for row in connection.execute("PRAGMA table_info(authors)")}
                has_starred = "is_starred" in cols
                starred_total = (
                    int(connection.execute("SELECT COUNT(*) FROM authors WHERE is_starred = 1").fetchone()[0])
                    if has_starred
                    else 0
                )
                clauses: list[str] = []
                bindings: list[Any] = []
                if starred_only:
                    if not has_starred:
                        return {"available": True, "total": 0, "starred_total": 0, "authors": []}
                    clauses.append("a.is_starred = 1")
                normalized = query.strip()
                if normalized:
                    pattern = _like_pattern(normalized)
                    clauses.append(
                        "("
                        "a.author_alias COLLATE NOCASE LIKE ? ESCAPE char(92) "
                        "OR a.author_name COLLATE NOCASE LIKE ? ESCAPE char(92) "
                        "OR a.author_handle COLLATE NOCASE LIKE ? ESCAPE char(92) "
                        "OR a.author_id LIKE ? ESCAPE char(92) "
                        "OR a.folder_name COLLATE NOCASE LIKE ? ESCAPE char(92)"
                        ")"
                    )
                    bindings.extend([pattern] * 5)
                where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
                total = int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM authors a {where_sql}", bindings
                    ).fetchone()[0]
                )

                starred_select = (
                    "a.is_starred AS is_starred, COALESCE(a.starred_at, '') AS starred_at"
                    if has_starred
                    else "0 AS is_starred, '' AS starred_at"
                )
                if sort in {"recent", "oldest", "starred", "random"}:
                    order_bindings: list[Any] = []
                    if sort == "random":
                        s = int(seed if seed is not None else 1) & 0x7FFFFFFF
                        mult = ((s * 1103515245 + 12345) & 0x7FFFFFFF) | 1
                        add = (s * 2654435761) & 0x7FFFFFFF
                        order_sql = (
                            "ORDER BY ((ABS(CAST(a.author_id AS INTEGER)) % 2147483647) * ? + ?) "
                            "% 2147483647, a.author_id"
                        )
                        order_bindings = [mult, add]
                    elif sort == "starred":
                        order_sql = (
                            "ORDER BY a.is_starred DESC, a.last_seen_at DESC"
                            if has_starred
                            else "ORDER BY a.last_seen_at DESC"
                        )
                    elif sort == "oldest":
                        order_sql = "ORDER BY a.last_seen_at ASC"
                    else:
                        order_sql = "ORDER BY a.last_seen_at DESC"

                    rows = [
                        dict(row)
                        for row in connection.execute(
                            f"""
                            SELECT a.author_id, a.author_handle, a.author_name, a.author_alias,
                                   a.folder_name, a.last_seen_at, {starred_select}
                            FROM authors a
                            {where_sql}
                            {order_sql}
                            LIMIT ? OFFSET ?
                            """,
                            [*bindings, *order_bindings, limit, offset],
                        )
                    ]
                    if rows:
                        author_ids = [str(r["author_id"]) for r in rows]
                        placeholders = ",".join("?" for _ in author_ids)
                        counts_by_id = {
                            str(r["author_id"]): (int(r["posts_count"]), int(r["media_count"]))
                            for r in connection.execute(
                                f"""
                                SELECT p.author_id,
                                       COUNT(DISTINCT p.post_id) AS posts_count,
                                       COUNT(m.source_url) AS media_count
                                FROM posts p
                                LEFT JOIN media m ON m.post_id = p.post_id AND m.state = 'done'
                                WHERE p.author_id IN ({placeholders})
                                GROUP BY p.author_id
                                """,
                                author_ids,
                            )
                        }
                        for row in rows:
                            pc, mc = counts_by_id.get(str(row["author_id"]), (0, 0))
                            row["posts_count"] = pc
                            row["media_count"] = mc
                else:
                    order_sql = (
                        "ORDER BY media_count DESC, a.last_seen_at DESC"
                        if sort == "media"
                        else "ORDER BY posts_count DESC, a.last_seen_at DESC"
                    )
                    rows = [
                        dict(row)
                        for row in connection.execute(
                            f"""
                            SELECT a.author_id, a.author_handle, a.author_name, a.author_alias,
                                   a.folder_name, a.last_seen_at, {starred_select},
                                   COUNT(DISTINCT p.post_id) AS posts_count,
                                   COUNT(m.source_url) AS media_count
                            FROM authors a
                            LEFT JOIN posts p ON p.author_id = a.author_id
                            LEFT JOIN media m ON m.post_id = p.post_id AND m.state = 'done'
                            {where_sql}
                            GROUP BY a.author_id
                            {order_sql}
                            LIMIT ? OFFSET ?
                            """,
                            [*bindings, limit, offset],
                        )
                    ]
            else:
                if starred_only:
                    return {"available": True, "total": 0, "starred_total": 0, "authors": []}
                starred_total = 0
                source = """
                    SELECT p.author_id, MAX(p.author_handle) AS author_handle,
                           '' AS author_name, '' AS author_alias, '' AS folder_name,
                           MAX(p.last_seen_at) AS last_seen_at,
                           0 AS is_starred, '' AS starred_at,
                           COUNT(DISTINCT p.post_id) AS posts_count,
                           COUNT(m.source_url) AS media_count
                    FROM posts p
                    LEFT JOIN media m ON m.post_id = p.post_id AND m.state = 'done'
                    GROUP BY p.author_id
                """
                bindings = []
                where = ""
                normalized = query.strip()
                if normalized:
                    pattern = _like_pattern(normalized)
                    where = (
                        "WHERE author_handle COLLATE NOCASE LIKE ? ESCAPE char(92) "
                        "OR author_id LIKE ? ESCAPE char(92)"
                    )
                    bindings = [pattern, pattern]
                total = int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM ({source}) AS author_rows {where}", bindings
                    ).fetchone()[0]
                )
                order_clause = (
                    "ORDER BY media_count DESC, last_seen_at DESC"
                    if sort == "media"
                    else "ORDER BY posts_count DESC, last_seen_at DESC"
                    if sort == "posts"
                    else "ORDER BY last_seen_at ASC"
                    if sort == "oldest"
                    else "ORDER BY last_seen_at DESC"
                )
                rows = [
                    dict(row)
                    for row in connection.execute(
                        f"SELECT * FROM ({source}) AS author_rows {where} "
                        f"{order_clause} LIMIT ? OFFSET ?",
                        [*bindings, limit, offset],
                    )
                ]

            if include_covers and rows:
                author_ids = [str(r["author_id"]) for r in rows]
                placeholders = ",".join("?" for _ in author_ids)
                covers_by_author: dict[str, list[dict[str, str]]] = {aid: [] for aid in author_ids}
                cover_rows = connection.execute(
                    f"""
                    SELECT author_id, kind, target_path FROM (
                        SELECT p.author_id, m.kind, m.target_path,
                               ROW_NUMBER() OVER (
                                   PARTITION BY p.author_id
                                   ORDER BY m.downloaded_at DESC, m.post_id DESC
                               ) AS rn
                        FROM posts p
                        JOIN media m ON m.post_id = p.post_id
                        WHERE p.author_id IN ({placeholders}) AND m.state = 'done'
                    )
                    WHERE rn <= 4
                    """,
                    author_ids,
                ).fetchall()
                for cover in cover_rows:
                    rel = to_relative_media_path(output_dir, str(cover["target_path"]))
                    if rel:
                        covers_by_author[str(cover["author_id"])].append(
                            {"kind": str(cover["kind"]), "rel_path": rel}
                        )
                for row in rows:
                    row["covers"] = covers_by_author.get(str(row["author_id"]), [])
        finally:
            connection.close()
    except sqlite3.Error:
        return {"available": False, "total": 0, "starred_total": 0, "authors": []}
    return {"available": True, "total": total, "starred_total": starred_total, "authors": rows}


def read_author_detail(
    output_dir: Path,
    author_id: str,
    *,
    kind: str | None = None,
    limit: int = 60,
    offset: int = 0,
) -> dict[str, Any]:
    """Read one author's profile and paginated media gallery."""
    database_path = output_dir / "x_likes_archive.db"
    if not database_path.is_file():
        return {"available": False, "found": False}
    if limit <= 0 or offset < 0:
        raise ValueError("作者媒体分页参数无效")
    if kind not in {None, "image", "video"}:
        raise ValueError("媒体类型参数无效")
    try:
        connection = _open_archive_readonly(database_path)
        try:
            has_authors = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='authors'"
            ).fetchone()
            if has_authors:
                cols = {row[1] for row in connection.execute("PRAGMA table_info(authors)")}
                starred_select = (
                    "a.is_starred AS is_starred, COALESCE(a.starred_at, '') AS starred_at"
                    if "is_starred" in cols
                    else "0 AS is_starred, '' AS starred_at"
                )
                author_row = connection.execute(
                    f"""
                    SELECT a.author_id, a.author_handle, a.author_name, a.author_alias, a.folder_name,
                           a.first_seen_at, a.last_seen_at, {starred_select},
                           COUNT(DISTINCT p.post_id) AS posts_count,
                           COUNT(m.source_url) AS media_count
                    FROM authors a
                    LEFT JOIN posts p ON p.author_id = a.author_id
                    LEFT JOIN media m ON m.post_id = p.post_id AND m.state = 'done'
                    WHERE a.author_id = ?
                    GROUP BY a.author_id
                    """,
                    (author_id,),
                ).fetchone()
            else:
                author_row = connection.execute(
                    """
                    SELECT p.author_id, MAX(p.author_handle) AS author_handle,
                           '' AS author_name, '' AS author_alias, '' AS folder_name,
                           MIN(p.crawled_at) AS first_seen_at, MAX(p.last_seen_at) AS last_seen_at,
                           0 AS is_starred, '' AS starred_at,
                           COUNT(DISTINCT p.post_id) AS posts_count,
                           COUNT(m.source_url) AS media_count
                    FROM posts p
                    LEFT JOIN media m ON m.post_id = p.post_id AND m.state = 'done'
                    WHERE p.author_id = ?
                    GROUP BY p.author_id
                    """,
                    (author_id,),
                ).fetchone()
            if not author_row:
                return {"available": True, "found": False}

            where = "WHERE p.author_id = ? AND m.state = 'done'" + (" AND m.kind = ?" if kind else "")
            bindings: list[Any] = [author_id] + ([kind] if kind else [])
            total = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM media m JOIN posts p ON p.post_id = m.post_id {where}",
                    bindings,
                ).fetchone()[0]
            )
            media_rows = [
                dict(row)
                for row in connection.execute(
                    f"""
                    SELECT m.post_id, m.source_url, m.kind, m.target_path, m.downloaded_at,
                           m.byte_size, m.content_type, p.post_url
                    FROM media m
                    JOIN posts p ON p.post_id = m.post_id
                    {where}
                    ORDER BY m.downloaded_at DESC, m.post_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    [*bindings, limit, offset],
                )
            ]
        finally:
            connection.close()
    except sqlite3.Error:
        return {"available": False, "found": False}

    post_meta_cache: dict[str, dict[str, Any]] = {}
    items: list[dict[str, Any]] = []
    for row in media_rows:
        resolved = resolve_media_path(output_dir, str(row["target_path"]))
        rel_path = to_relative_media_path(output_dir, str(row["target_path"]))
        post_id = str(row["post_id"])
        if post_id not in post_meta_cache:
            meta_file = resolved.parent / f"{post_id}.json"
            meta_data: dict[str, Any] = {}
            if meta_file.is_file():
                try:
                    loaded = json.loads(meta_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        meta_data = loaded
                except (OSError, json.JSONDecodeError):
                    meta_data = {}
            post_meta_cache[post_id] = meta_data
        meta = post_meta_cache[post_id]
        items.append(
            {
                "post_id": post_id,
                "post_url": row.get("post_url") or meta.get("post_url") or "",
                "kind": row["kind"],
                "filename": resolved.name,
                "rel_path": rel_path,
                "exists": resolved.is_file(),
                "downloaded_at": row["downloaded_at"],
                "byte_size": row["byte_size"],
                "text": str(meta.get("text") or ""),
                "created_at": str(meta.get("created_at") or ""),
            }
        )

    return {
        "available": True,
        "found": True,
        "author": dict(author_row),
        "total": total,
        "media": items,
    }


def read_archive_failures(
    output_dir: Path,
    *,
    state: str = "failed",
    kind: str | None = None,
    limit: int = 60,
    offset: int = 0,
) -> dict[str, Any]:
    """Read one inspectable page of failed/gone media."""
    database_path = output_dir / "x_likes_archive.db"
    if not database_path.is_file():
        return {"available": False, "total": 0, "failed": []}
    if limit <= 0 or offset < 0:
        raise ValueError("失败项分页参数无效")
    if kind not in {None, "image", "video"}:
        raise ValueError("失败项类型无效")
    if state not in {"failed", "gone", "all"}:
        raise ValueError("失败状态筛选无效")
    if state == "all":
        clauses = ["m.state IN ('failed', 'gone')"]
        bindings: list[Any] = []
    else:
        clauses = ["m.state = ?"]
        bindings = [state]
    if kind:
        clauses.append("m.kind = ?")
        bindings.append(kind)
    where = "WHERE " + " AND ".join(clauses)
    try:
        connection = _open_archive_readonly(database_path)
        try:
            total = int(connection.execute(f"SELECT COUNT(*) FROM media m {where}", bindings).fetchone()[0])
            rows = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT m.post_id, m.source_url, m.kind, m.target_path, m.attempts,
                           m.state, m.last_error, m.updated_at, p.post_url, p.author_handle
                    FROM media m LEFT JOIN posts p ON p.post_id = m.post_id
                    """
                    + where
                    + " ORDER BY m.updated_at DESC LIMIT ? OFFSET ?",
                    [*bindings, limit, offset],
                )
            ]
        finally:
            connection.close()
    except sqlite3.Error:
        return {"available": False, "total": 0, "failed": []}
    return {"available": True, "total": total, "failed": rows}


def read_recent_runs(output_dir: Path, limit: int = 30) -> list[dict[str, Any]]:
    database_path = output_dir / "x_likes_archive.db"
    if not database_path.is_file():
        return []
    try:
        connection = _open_archive_readonly(database_path)
        try:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)
                )
            ]
        finally:
            connection.close()
    except sqlite3.Error:
        return []


def backup_dir_for(output_dir: Path) -> Path:
    return output_dir / BACKUP_DIR_NAME


def list_backups(output_dir: Path) -> list[Path]:
    directory = backup_dir_for(output_dir)
    if not directory.is_dir():
        return []
    return sorted(directory.glob("x_likes_archive_*.db"))


def _database_metadata(database_path: Path) -> tuple[set[str], dict[str, str]]:
    """Read schema and archive identity from a database without changing it."""
    try:
        connection = sqlite3.connect(f"{database_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            tables = {
                str(row[0])
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            metadata = (
                {
                    str(key): str(value)
                    for key, value in connection.execute("SELECT key, value FROM archive_meta")
                }
                if "archive_meta" in tables
                else {}
            )
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise ValueError("所选文件不是有效的 SQLite 备份。") from exc
    return tables, metadata


def _next_backup_path(directory: Path, *, label: str = "") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"x_likes_archive_{datetime.now().strftime('%Y%m%d_%H%M%S')}{label}"
    candidate = directory / f"{stem}.db"
    suffix = 2
    while candidate.exists():
        candidate = directory / f"{stem}_{suffix}.db"
        suffix += 1
    return candidate


def _prune_backups(output_dir: Path) -> None:
    """Trim both backup families to their own caps, oldest first.

    Restore snapshots are excluded from the regular rotation on purpose so a
    backup run can never delete the safety net taken right before a restore.
    They still need a cap of their own, otherwise every restore leaves another
    full database copy behind forever.
    """
    backups = list_backups(output_dir)
    regular = [path for path in backups if "_before_restore" not in path.name]
    snapshots = [path for path in backups if "_before_restore" in path.name]
    for path in regular[: max(0, len(regular) - MAX_BACKUPS)]:
        path.unlink(missing_ok=True)
    for path in snapshots[: max(0, len(snapshots) - MAX_RESTORE_SNAPSHOTS)]:
        path.unlink(missing_ok=True)


def backup_database(output_dir: Path) -> Path:
    """Copy the archive database into the backups folder, keeping the newest MAX_BACKUPS."""
    database_path = output_dir / "x_likes_archive.db"
    if not database_path.is_file():
        raise FileNotFoundError("所选文件夹中没有 x_likes_archive.db，无法备份。")
    with ArchiveRunLock(output_dir):
        source = sqlite3.connect(database_path)
        try:
            target_dir = backup_dir_for(output_dir)
            target = _next_backup_path(target_dir)
            # Stage under a .tmp name: a cancelled or killed backup must never
            # leave a truncated .db that shows up in the backups list.
            staging = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
            try:
                destination = sqlite3.connect(staging)
                try:
                    source.backup(destination)
                finally:
                    destination.close()
                staging.replace(target)
            except Exception:
                staging.unlink(missing_ok=True)
                raise
        finally:
            source.close()
        _prune_backups(output_dir)
        return target


def restore_database(output_dir: Path, backup_path: Path) -> None:
    """Replace the current archive database with a validated backup copy."""
    if not backup_path.is_file():
        raise FileNotFoundError("找不到所选的备份文件。")
    tables, backup_metadata = _database_metadata(backup_path)
    if not {"posts", "media", "runs", "archive_meta"} <= tables:
        raise ValueError("所选备份缺少归档数据表，不是本程序的数据库备份。")
    with ArchiveRunLock(output_dir):
        target = output_dir / "x_likes_archive.db"
        staging = output_dir / ".x_likes_archive.db.restore-tmp"
        staging.unlink(missing_ok=True)
        try:
            shutil.copyfile(backup_path, staging)
            if target.exists():
                current_tables, current_metadata = _database_metadata(target)
                if not {"archive_meta"} <= current_tables:
                    raise ValueError("当前归档数据库缺少身份信息，无法安全恢复。")
                current_owner = current_metadata.get("archive_username", "").casefold()
                backup_owner = backup_metadata.get("archive_username", "").casefold()
                if current_owner and current_owner != backup_owner:
                    raise ValueError("所选备份属于其他 X 账号，已拒绝覆盖当前归档。")
                current_archive_id = current_metadata.get("archive_id", "")
                backup_archive_id = backup_metadata.get("archive_id", "")
                if current_archive_id and backup_archive_id and current_archive_id != backup_archive_id:
                    raise ValueError("所选备份属于其他归档库，已拒绝覆盖当前归档。")
                current = sqlite3.connect(target)
                try:
                    checkpoint = current.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    if checkpoint and int(checkpoint[0]):
                        raise ArchiveInUseError(
                            "当前归档数据库仍被其他程序占用，无法安全恢复备份。"
                        )
                finally:
                    current.close()
                rollback = _next_backup_path(backup_dir_for(output_dir), label="_before_restore")
                rollback_tmp = rollback.with_name(f"{rollback.name}.{uuid.uuid4().hex}.tmp")
                source = sqlite3.connect(target)
                try:
                    destination = sqlite3.connect(rollback_tmp)
                    try:
                        source.backup(destination)
                    finally:
                        destination.close()
                    rollback_tmp.replace(rollback)
                except Exception:
                    rollback_tmp.unlink(missing_ok=True)
                    raise
                finally:
                    source.close()
                if current_archive_id and not backup_archive_id:
                    staged = sqlite3.connect(staging)
                    try:
                        staged.execute(
                            "INSERT INTO archive_meta(key, value) VALUES ('archive_id', ?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (current_archive_id,),
                        )
                        staged.commit()
                    finally:
                        staged.close()
            for suffix in ("-wal", "-shm"):
                (output_dir / f"x_likes_archive.db{suffix}").unlink(missing_ok=True)
            staging.replace(target)
            _prune_backups(output_dir)
        finally:
            staging.unlink(missing_ok=True)


def verify_local_archive(output_dir: Path, log: Callable[[str], None] | None = None) -> ArchiveVerification:
    """Verify the local media index without opening X or a browser session."""
    database_path = output_dir / "x_likes_archive.db"
    if not database_path.is_file():
        raise FileNotFoundError("所选文件夹中没有 x_likes_archive.db，尚未建立可验证的归档。")
    with ArchiveRunLock(output_dir):
        database = ArchiveDatabase(output_dir)
        try:
            result = database.verify_media(log)
            database.set_meta(
                "last_verification",
                json.dumps(
                    {"at": datetime.now(timezone.utc).isoformat(), **asdict(result)},
                    ensure_ascii=False,
                ),
            )
            database.connection.commit()
            return result
        finally:
            database.close()
