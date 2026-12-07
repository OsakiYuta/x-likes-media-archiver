"""GitHub Releases update checker with TTL cache and proxy support."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any

import requests

from archiver import __version__
from archiver.config import (
    GITHUB_LATEST_RELEASE_API,
    GITHUB_RELEASES_URL,
    UPDATE_CHECK_ERROR_TTL_SECONDS,
    UPDATE_CHECK_TIMEOUT_SECONDS,
    UPDATE_CHECK_TTL_SECONDS,
)


def _parse_version(text: str) -> tuple[tuple[int, ...], bool] | None:
    """Parse a semantic version string into (numeric_parts, is_prerelease)."""
    cleaned = (text or "").strip()
    if cleaned.startswith(("v", "V")):
        cleaned = cleaned[1:].strip()
    if not cleaned:
        return None
    core_and_pre = cleaned.split("+", 1)[0]
    core_str, _, pre = core_and_pre.partition("-")
    parts_raw = core_str.split(".")
    if not parts_raw:
        return None
    parts: list[int] = []
    for segment in parts_raw:
        if not segment.isdigit():
            return None
        parts.append(int(segment))
    return tuple(parts), bool(pre.strip())


def is_newer_version(latest: str, current: str) -> bool:
    """Return True when `latest` represents a strictly newer version than `current`."""
    parsed_latest = _parse_version(latest)
    parsed_current = _parse_version(current)
    if parsed_latest is None or parsed_current is None:
        return False
    latest_core, latest_pre = parsed_latest
    current_core, current_pre = parsed_current
    width = max(len(latest_core), len(current_core))
    latest_padded = latest_core + (0,) * (width - len(latest_core))
    current_padded = current_core + (0,) * (width - len(current_core))
    if latest_padded != current_padded:
        return latest_padded > current_padded
    return not latest_pre and current_pre


def _safe_release_url(url: str, fallback: str) -> str:
    cleaned = (url or "").strip()
    if cleaned.startswith("https://github.com/"):
        return cleaned
    return fallback


class UpdateChecker:
    """Thread-safe GitHub Releases latest-version checker with TTL caching."""

    def __init__(
        self,
        *,
        current_version: str = __version__,
        api_url: str = GITHUB_LATEST_RELEASE_API,
        releases_url: str = GITHUB_RELEASES_URL,
        ttl_seconds: float = UPDATE_CHECK_TTL_SECONDS,
        error_ttl_seconds: float = UPDATE_CHECK_ERROR_TTL_SECONDS,
        timeout_seconds: float = UPDATE_CHECK_TIMEOUT_SECONDS,
    ):
        self.current_version = str(current_version or __version__).strip().lstrip("vV")
        self.api_url = api_url
        self.releases_url = releases_url
        self.ttl_seconds = float(ttl_seconds)
        self.error_ttl_seconds = float(error_ttl_seconds)
        self.timeout_seconds = float(timeout_seconds)
        self._lock = threading.Lock()
        self._cached: dict[str, Any] | None = None
        self._checked_monotonic: float = 0.0
        self._checking: bool = False

    def _base_payload(self) -> dict[str, Any]:
        return {
            "current_version": self.current_version,
            "latest_version": "",
            "tag_name": "",
            "release_name": "",
            "release_notes": "",
            "release_url": self.releases_url,
            "releases_url": self.releases_url,
            "published_at": "",
            "has_update": False,
            "status": "unchecked",
            "checked_at": "",
            "error": "",
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            if self._cached is None:
                return self._base_payload()
            return dict(self._cached)

    def is_stale(self) -> bool:
        with self._lock:
            if self._cached is None:
                return True
            ttl = (
                self.error_ttl_seconds
                if self._cached.get("status") == "error"
                else self.ttl_seconds
            )
            return (time.monotonic() - self._checked_monotonic) >= ttl

    def check(self, proxy_url: str = "", *, force: bool = False) -> dict[str, Any]:
        """Fetch latest release metadata from GitHub (or return cached result)."""
        with self._lock:
            if not force and self._cached is not None:
                ttl = (
                    self.error_ttl_seconds
                    if self._cached.get("status") == "error"
                    else self.ttl_seconds
                )
                if (time.monotonic() - self._checked_monotonic) < ttl:
                    return dict(self._cached)

        result = self._base_payload()
        checked_at = datetime.now(timezone.utc).isoformat()
        result["checked_at"] = checked_at

        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"XLikeArchiver/{self.current_version}",
        }
        proxy = (proxy_url or "").strip()
        proxies = {"http": proxy, "https": proxy} if proxy else None

        try:
            resp = requests.get(
                self.api_url,
                headers=headers,
                proxies=proxies,
                timeout=self.timeout_seconds,
            )
            if resp.status_code == 404:
                result["status"] = "up_to_date"
            elif resp.status_code in {403, 429}:
                result["status"] = "error"
                result["error"] = "GitHub API 请求受限，请稍后再试或配置代理。"
            elif resp.status_code != 200:
                result["status"] = "error"
                result["error"] = f"检查更新失败（HTTP {resp.status_code}）。"
            else:
                data = resp.json()
                if not isinstance(data, dict):
                    raise ValueError("GitHub 返回数据格式异常")
                if data.get("draft") or data.get("prerelease"):
                    result["status"] = "up_to_date"
                else:
                    tag_name = str(data.get("tag_name") or "").strip()
                    latest_version = tag_name.lstrip("vV").strip()
                    has_update = is_newer_version(latest_version, self.current_version)
                    result["tag_name"] = tag_name
                    result["latest_version"] = latest_version
                    result["release_name"] = str(data.get("name") or tag_name).strip()
                    result["release_notes"] = str(data.get("body") or "").strip()[:4000]
                    result["release_url"] = _safe_release_url(
                        str(data.get("html_url") or ""), self.releases_url
                    )
                    result["published_at"] = str(data.get("published_at") or "").strip()
                    result["has_update"] = has_update
                    result["status"] = "update_available" if has_update else "up_to_date"
        except (requests.RequestException, ValueError) as exc:
            result["status"] = "error"
            result["error"] = f"无法连接 GitHub 检查更新：{exc}"

        with self._lock:
            self._cached = dict(result)
            self._checked_monotonic = time.monotonic()
        return dict(result)
