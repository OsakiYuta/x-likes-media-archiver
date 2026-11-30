"""Anti-detection Chromium/Edge launcher, cookie parser, and human-like scrolling."""

from __future__ import annotations

import random
import re
import shutil
import time
from pathlib import Path
from typing import Any, Callable

try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from archiver.config import NAVIGATION_TIMEOUT_MS, PROFILE_DIR, SCROLL_STEP_DELAY_MS
from archiver.errors import LoginRequiredError, looks_like_challenge

HTTP_ONLY_COOKIES = frozenset({"auth_token", "kdt", "_twitter_sess"})
REALISTIC_VIEWPORTS = (
    {"width": 1366, "height": 768},
    {"width": 1440, "height": 900},
    {"width": 1536, "height": 864},
    {"width": 1600, "height": 900},
    {"width": 1920, "height": 1080},
)
PROFILE_LOCK_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie")


def cleanup_stale_profile_locks(profile_dir: Path) -> None:
    """Remove orphaned Chromium lock files before launching a persistent profile."""
    if not profile_dir.exists():
        return
    for name in PROFILE_LOCK_FILES:
        lock_file = profile_dir / name
        try:
            lock_file.unlink(missing_ok=True)
        except OSError:
            pass


def purge_service_worker_cache(profile_dir: Path) -> None:
    """Delete only the Service Worker registrations of a persistent profile.

    A stale registration makes the site intercept the timeline navigation and
    answer it with a download, which aborts the whole run. Cookies, logins and
    the JS cache all live elsewhere, so this is lossless and leaves the
    timeline able to render normally afterwards.
    """
    default_dir = profile_dir / "Default"
    targets = [
        # Service Worker registrations are the usual cause of a navigation being
        # answered with a download, so that name must be dropped wholesale.
        default_dir / "Service Worker",
        profile_dir / "BrowserMetrics",
    ]
    for target in targets:
        try:
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.is_file():
                target.unlink(missing_ok=True)
        except OSError:
            pass


def parse_cookie_header(text: str) -> list[dict[str, Any]]:
    """Parse a pasted cookie header from DevTools into Playwright cookie dicts."""
    cleaned = re.sub(r"^\s*cookie\s*:\s*", "", (text or "").strip(), flags=re.IGNORECASE)
    expires = int(time.time()) + 365 * 24 * 3600
    cookies: list[dict[str, Any]] = []
    seen: set[str] = set()
    for part in cleaned.replace("\r", " ").replace("\n", " ").split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        value = value.strip().strip('"')
        if not name or name in seen:
            continue
        seen.add(name)
        is_http_only = name in HTTP_ONLY_COOKIES
        cookies.append(
            {
                "name": name,
                "value": value,
                "domain": ".x.com",
                "path": "/",
                "expires": expires,
                "secure": True,
                "httpOnly": is_http_only,
                "sameSite": "None" if is_http_only else "Lax",
            }
        )
    return cookies


def _read_browser_major_version(channel: str | None) -> str:
    """Read installed Chrome/Edge major version from Windows registry."""
    if winreg is None:
        return ""
    if channel == "chrome":
        keys = [r"SOFTWARE\Google\Chrome\BLBeacon"]
    elif channel == "msedge":
        keys = [
            r"SOFTWARE\Microsoft\Edge\BLBeacon",
            r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{56EB18F8-B008-4CBD-B6D2-8C97FE7E9062}",
        ]
    else:
        return ""
    for reg_path in keys:
        value_name = "version" if "BLBeacon" in reg_path else "pv"
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(root, reg_path) as handle:
                    ver, _ = winreg.QueryValueEx(handle, value_name)
                    major = str(ver or "").split(".", 1)[0].strip()
                    if major.isdigit():
                        return major
            except OSError:
                continue
    return ""


def build_clean_user_agent(channel: str | None, override: str = "") -> str:
    """Return a clean desktop User-Agent without HeadlessChrome markers."""
    cleaned = (override or "").strip().replace("HeadlessChrome/", "Chrome/")
    if cleaned:
        return cleaned
    major = _read_browser_major_version(channel)
    if not major:
        return ""
    base = (
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )
    if channel == "msedge":
        return f"{base} Edg/{major}.0.0.0"
    return base


def launch_x_browser(
    playwright: Any,
    *,
    headless: bool = True,
    user_data_dir: Path | None = None,
    proxy_url: str = "",
    user_agent: str = "",
) -> Any:
    """Launch an anti-detection Chrome/Edge persistent context."""
    profile_dir = user_data_dir or PROFILE_DIR
    cleanup_stale_profile_locks(profile_dir)
    viewport = random.choice(REALISTIC_VIEWPORTS)
    failures: list[Exception] = []
    for channel in ("chrome", "msedge", None):
        args = [
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        if headless:
            args.append("--headless=new")
        options: dict[str, Any] = {
            "user_data_dir": str(profile_dir),
            "headless": headless,
            "viewport": viewport,
            "ignore_default_args": ["--enable-automation"],
            "args": args,
        }
        clean_ua = build_clean_user_agent(channel, user_agent)
        if clean_ua:
            options["user_agent"] = clean_ua
        if proxy_url.strip():
            options["proxy"] = {"server": proxy_url.strip()}
        if channel is not None:
            options["channel"] = channel
        try:
            context = playwright.chromium.launch_persistent_context(**options)
            if hasattr(context, "add_init_script"):
                context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
            return context
        except PlaywrightError as exc:
            failures.append(exc)
    raise RuntimeError(
        "无法启动浏览器。请确认这台电脑已安装 Google Chrome 或 Microsoft Edge，然后重试。"
    ) from failures[-1]


def extract_user_agent(page: Any) -> str:
    """Read navigator.userAgent from the live browser page."""
    try:
        ua = page.evaluate("() => navigator.userAgent || ''")
        return str(ua or "").strip().replace("HeadlessChrome/", "Chrome/")
    except Exception:
        return ""


def detect_login_state(page: Any) -> str:
    """Classify the loaded X page as 'logged-in', 'logged-out', or 'unknown'.

    A signed-in X page renders the primary navigation column and the account
    menu trigger. When the session is dead the shell still loads, but those
    markers never appear and no timeline request is issued at all — which looks
    identical to an empty Likes list unless the DOM is inspected.
    """
    script = """
    () => {
      const nav = document.querySelector('[data-testid="AppTabBar_Home_Link"]');
      const account = document.querySelector('[data-testid="SideNav_AccountSwitcher_Button"]');
      const login = document.querySelector('[data-testid="loginButton"], a[href="/login"]');
      const primaryColumn = document.querySelector('[data-testid="primaryColumn"]');
      return {
        nav: Boolean(nav),
        account: Boolean(account),
        login: Boolean(login),
        column: Boolean(primaryColumn),
      };
    }
    """
    try:
        probe = page.evaluate(script)
    except Exception:
        return "unknown"
    if not isinstance(probe, dict):
        return "unknown"
    if probe.get("login") and not probe.get("account"):
        return "logged-out"
    if probe.get("nav") and probe.get("account"):
        return "logged-in"
    if probe.get("column"):
        return "shell-only"
    return "unknown"


def human_scroll_step(page: Any, wait_fn: Callable[[int], bool]) -> bool:
    """Scroll down gradually with mouse wheel bursts until reaching the load zone."""
    try:
        x = random.randint(320, 920)
        y = random.randint(240, 620)
        page.mouse.move(x, y)
    except Exception:
        pass

    try:
        remaining = int(
            page.evaluate(
                "() => Math.max(0, document.body.scrollHeight - (window.scrollY + window.innerHeight))"
            )
            or 0
        )
    except Exception:
        remaining = 3000

    if remaining <= 120:
        try:
            page.mouse.wheel(0, random.randint(360, 620))
        except Exception:
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        return wait_fn(random.randint(*SCROLL_STEP_DELAY_MS))

    steps = random.randint(4, 7)
    per_step = max(380, remaining // steps)
    scrolled = 0
    for _ in range(steps):
        delta_y = max(320, per_step + random.randint(-90, 140))
        try:
            page.mouse.wheel(0, delta_y)
        except Exception:
            page.evaluate(f"window.scrollBy(0, {delta_y})")
        scrolled += delta_y
        if not wait_fn(random.randint(120, 280)):
            return False
        if scrolled >= remaining + 200:
            break

    return wait_fn(random.randint(*SCROLL_STEP_DELAY_MS))


def import_cookie_header_with_meta(
    text: str,
    username: str,
    log: Callable[[str], None],
    *,
    proxy_url: str = "",
) -> tuple[int, str]:
    """Validate and persist a pasted DevTools cookie header, returning (count, user_agent)."""
    username = username.lstrip("@").strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", username):
        raise ValueError("请输入要核验的 X 用户名（不带 @）。")
    cookies = parse_cookie_header(text)
    names = {cookie["name"] for cookie in cookies}
    if "auth_token" not in names:
        raise LoginRequiredError(
            "粘贴的内容里没有 auth_token。请确认复制的是 x.com 的 Cookie 请求头。"
        )
    if "ct0" not in names:
        raise LoginRequiredError(
            "粘贴的内容里没有 ct0（X 的防伪 Cookie）。请复制完整的 Cookie 请求头，不要只复制其中一段。"
        )
    log(f"解析到 {len(cookies)} 条 Cookie，正在写入本程序会话…")
    detected_ua = ""
    with sync_playwright() as playwright:
        target = launch_x_browser(playwright, headless=True, proxy_url=proxy_url)
        previous_cookies: list[dict[str, Any]] = []
        snapshot_taken = False
        committed = False
        try:
            previous_cookies = target.cookies()
            snapshot_taken = True
            target.clear_cookies()
            target.add_cookies(cookies)
            log("已写入，正在打开 x.com 验证登录状态…")
            page = target.pages[0] if target.pages else target.new_page()
            page.goto("https://x.com/home", wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS * 2)
            page.wait_for_timeout(2_500)
            detected_ua = extract_user_agent(page)
            if looks_like_challenge(page.url):
                raise LoginRequiredError(
                    "Cookie 已写入但 x.com 仍未识别为登录状态。"
                    "请回到浏览器确认 x.com 处于已登录状态，然后重新复制 Cookie 再导入。"
                )
            if username:
                handle = page.evaluate(
                    "() => { const link = document.querySelector"
                    "('[data-testid=\"AppTabBar_Profile_Link\"]');"
                    " return link ? (link.getAttribute('href') || '') : ''; }"
                )
                normalized = str(handle or "").strip("/").split("/")[0].lower()
                if normalized and normalized != username.lower():
                    raise LoginRequiredError(
                        f"导入的 Cookie 属于账号 @{normalized}，与当前填写的 @{username} 不一致。"
                        f"请确认复制的是 @{username} 已登录浏览器里的 Cookie。"
                    )
                if not normalized:
                    raise LoginRequiredError(
                        "无法读取当前登录账号，无法确认 Cookie 是否属于填写的用户名。"
                        "为避免写入错误会话，本次导入已取消，请稍后重试。"
                    )
                log(f"正在打开 @{username} 的点赞页验证读取权限…")
                page.goto(
                    f"https://x.com/{username}/likes",
                    wait_until="domcontentloaded",
                    timeout=NAVIGATION_TIMEOUT_MS * 2,
                )
                page.wait_for_timeout(2_000)
                if looks_like_challenge(page.url):
                    raise LoginRequiredError(
                        "登录有效但点赞页无法访问。请确认账号与用户名正确。"
                    )
            committed = True
        finally:
            if not committed and snapshot_taken:
                try:
                    target.clear_cookies()
                    if previous_cookies:
                        target.add_cookies(previous_cookies)
                except Exception as exc:
                    log(f"无法自动还原原有登录会话：{exc}")
            target.close()
    return len(cookies), detected_ua


def import_cookie_header(
    text: str,
    username: str,
    log: Callable[[str], None],
    *,
    proxy_url: str = "",
) -> int:
    """Compatibility wrapper returning imported cookie count."""
    count, _ = import_cookie_header_with_meta(text, username, log, proxy_url=proxy_url)
    return count
