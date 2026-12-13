"""Domain exceptions and X risk-control detection helpers."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

CHALLENGE_URL_MARKERS = ("/i/flow/login", "/account/access", "/i/flow/consent")


class ArchiveInUseError(RuntimeError):
    """Raised when another copy of the app owns the selected archive."""


class SettingsCorruptError(RuntimeError):
    """Raised when settings.json exists but cannot be parsed and no backup is usable.

    Deliberately fatal: falling back to defaults would silently drop the
    configured archive folder and disable the access password while the console
    keeps listening on the LAN.
    """


class RiskControlError(RuntimeError):
    """Raised when X signals the account may be challenged, limited, or blocked.

    Automatic archiving is paused immediately whenever this escapes a run, so the
    account stops receiving requests until the user decides what to do.
    """


class LoginRequiredError(RiskControlError):
    def __init__(self, message: str = "X 登录会话已失效。请重新粘贴 Cookie 导入登录后再继续。"):
        super().__init__(message)


class AccountChallengeError(RiskControlError):
    def __init__(self, message: str = "X 要求完成安全验证。请手动打开 x.com 完成验证后再重试。"):
        super().__init__(message)


class RateLimitedError(RiskControlError):
    def __init__(self, message: str = "X 返回 429，请求过于频繁。已停止请求以保护账号，请稍后再试。"):
        super().__init__(message)


class AccessDeniedError(RiskControlError):
    def __init__(self, message: str = "X 返回 403 拒绝访问。请检查账号状态或稍后再试。"):
        super().__init__(message)


class LikesDataUnavailableError(RiskControlError):
    def __init__(self, message: str = "点赞数据解析异常，可能是验证页或接口变更。已停止以保护账号。"):
        super().__init__(message)


class SessionUnavailableError(RuntimeError):
    """Raised when the page opened but never rendered a signed-in timeline.

    Deliberately outside RiskControlError: a dead session is not a risk-control
    signal, so a Firefox-backed run can re-read cookies and retry without
    pausing automatic archiving as if X had rate-limited the account.
    """


class FirefoxAccountMismatchError(RuntimeError):
    """Raised when the Firefox session belongs to a different X account."""


class DownloadCancelled(RuntimeError):
    """Raised internally when the user cancels while a media transfer runs."""


class RunTimeoutError(RuntimeError):
    """Raised when a worker subprocess exceeds its configured wall-clock timeout."""


def looks_like_challenge(url: str) -> bool:
    """Return True when the URL points at a login or verification challenge page."""
    lowered = (url or "").lower()
    if not lowered:
        return False
    path = urlsplit(lowered).path.rstrip("/")
    if path in {"/login", "/i/flow/login"}:
        return True
    return any(marker in lowered for marker in CHALLENGE_URL_MARKERS)


def risk_error_from_api_status(status_counts: dict[int, int]) -> RiskControlError | None:
    """Map non-2xx GraphQL status codes to a protective error."""
    if status_counts.get(429):
        return RateLimitedError(f"X 接口返回 429（共 {status_counts[429]} 次），请求过于频繁。")
    if status_counts.get(401):
        return LoginRequiredError(f"X 接口返回 401（共 {status_counts[401]} 次），登录会话已失效。")
    if status_counts.get(403):
        return AccessDeniedError(f"X 接口返回 403（共 {status_counts[403]} 次），可能需要重新验证账号。")
    return None


def risk_error_from_graphql_errors(errors: list[dict[str, Any]]) -> RiskControlError | None:
    """Map GraphQL error codes that indicate account-level trouble."""
    for error in errors:
        code = error.get("code")
        if code == 88:
            return RateLimitedError("X 接口提示请求频率超限（错误码 88）。")
        if code in {32, 239}:
            return LoginRequiredError(f"X 接口提示认证凭据无效或已过期（错误码 {code}）。")
        if code in {63, 64}:
            return AccountChallengeError(f"X 接口提示账号状态异常（错误码 {code}）。")
        if code == 326:
            return AccountChallengeError("X 接口提示账号需要登录验证（错误码 326）。")
    return None


def media_download_risk_error(status_code: Any) -> RiskControlError | None:
    """Map an HTTP status from a media CDN response to a protective error."""
    if status_code == 429:
        return RateLimitedError("媒体下载收到 429，已中止本轮任务以保护账号。")
    if status_code == 401:
        return LoginRequiredError("媒体下载收到 401，登录会话已失效。")
    return None
