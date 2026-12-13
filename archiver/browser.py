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

from archiver.config import NAVIGATION_TIMEOUT_MS, PROFILE_DIR, SCROLL_STEP_DELAY_MS, app_path
from archiver.errors import LoginRequiredError, looks_like_challenge
from archiver.firefox_cookies import FirefoxSession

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

    X's current front end strips data-testid attributes from the DOM, so the
    classification leans on framework-independent signals: the side-nav
    avatar image, the compose link, and the login entry point. When the
    session is dead the shell still loads, but those markers never appear
    and no timeline request is issued at all — which looks identical to an
    empty Likes list unless the DOM is inspected.
    """
    script = """
    () => {
      const q = (selector) => Boolean(document.querySelector(selector));
      return {
        account: q('[data-testid="SideNav_AccountSwitcher_Button"]'),
        avatar: q('header[role="banner"] img[src*="profile_images"]'),
        compose: q('a[href="/compose/post"], a[href^="/compose/tweet"]'),
        login: q('[data-testid="loginButton"], a[href="/login"], a[href^="/i/flow/login"]'),
        column: q('[data-testid="primaryColumn"], main[role="main"]'),
      };
    }
    """
    try:
        probe = page.evaluate(script)
    except Exception:
        return "unknown"
    if not isinstance(probe, dict):
        return "unknown"
    signed_in = bool(probe.get("account") or probe.get("avatar") or probe.get("compose"))
    if probe.get("login") and not signed_in:
        return "logged-out"
    if signed_in:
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


def read_signed_in_handle(page: Any) -> str:
    """Return the handle of the signed-in account, or an empty string."""
    script = """
    () => {
      const nonHandles = new Set([
        'i', 'home', 'explore', 'notifications', 'messages',
        'settings', 'search', 'compose', 'jobs', 'bookmarks',
        'communities', 'lists', 'premium', 'grok', 'tos',
        'privacy', 'logout', 'login',
      ]);
      const extractFromHref = (href) => {
        if (!href) return '';
        const path = href.split('?')[0].split('#')[0];
        const parts = path.split('/').filter(Boolean);
        if (parts.length !== 1) return '';
        const seg = parts[0];
        if (!/^[A-Za-z0-9_]{1,15}$/.test(seg) || nonHandles.has(seg.toLowerCase())) return '';
        return seg;
      };
      const link = document.querySelector('[data-testid="AppTabBar_Profile_Link"]');
      if (link) {
        const seg = extractFromHref(link.getAttribute('href') || '');
        if (seg) return '/' + seg;
      }
      const bannerAvatar = document.querySelector(
        'header[role="banner"] a[href^="/"] img[src*="profile_images"]'
      );
      const avatarAnchor = bannerAvatar ? bannerAvatar.closest('a[href^="/"]') : null;
      if (avatarAnchor) {
        const seg = extractFromHref(avatarAnchor.getAttribute('href') || '');
        if (seg) return '/' + seg;
      }
      const switcher = document.querySelector('[data-testid="SideNav_AccountSwitcher_Button"]');
      const bannerButtons = switcher
        ? [switcher]
        : Array.from(document.querySelectorAll('header[role="banner"] button'));
      for (const btn of bannerButtons) {
        if (!switcher && !btn.querySelector('img[src*="profile_images"]')) continue;
        const text = btn.textContent || '';
        const match = text.match(/@([A-Za-z0-9_]{1,15})\\b/);
        if (match) return '/' + match[1];
      }
      const navLinks = document.querySelectorAll('header[role="banner"] nav a[href^="/"]');
      for (const navLink of navLinks) {
        const seg = extractFromHref(navLink.getAttribute('href') || '');
        if (seg) return '/' + seg;
      }
      return '';
    }
    """
    try:
        handle = page.evaluate(script)
    except Exception:
        return ""
    return str(handle or "").strip().strip("/").lstrip("@").split("/")[0].lower()


def install_session_cookies(context: Any, cookies: list[dict[str, Any]]) -> None:
    """Replace the app profile's cookies with a fresh Firefox-backed session."""
    context.clear_cookies()
    if cookies:
        context.add_cookies(cookies)


def describe_login_page(page: Any) -> str:
    """Return a short, cookie-free description of the current X page."""
    url = title = html = ""
    try:
        url = str(page.url or "")
    except Exception:
        pass
    try:
        title = str(page.title() or "")
    except Exception:
        pass
    try:
        html = str(page.content() or "")
    except Exception:
        pass
    try:
        state = detect_login_state(page)
    except Exception:
        state = "unknown"
    lowered = html.lower()
    return (
        f"URL={url[:140]}；诊断={state}；标题={title[:80]}；"
        f"HTML={len(html)} 字节；登录入口={'/i/flow/login' in lowered or 'loginbutton' in lowered}；"
        f"账号字段={'\"screen_name\"' in lowered}"
    )


def capture_login_diagnostic(page: Any, log: Callable[[str], None]) -> None:
    """Log the page state and keep one screenshot for support diagnosis."""
    log(describe_login_page(page))
    try:
        target = app_path() / "login-diagnostic.png"
        page.screenshot(path=str(target), full_page=False)
        log(f"登录诊断截图：{target}")
    except Exception as exc:
        log(f"登录诊断截图失败：{exc}")


def _apply_cookies_and_verify(
    cookies: list[dict[str, Any]],
    username: str,
    log: Callable[[str], None],
    *,
    proxy_url: str = "",
    source_label: str = "Cookie",
) -> tuple[int, str, str]:
    """Persist cookies into the app profile and verify the signed-in account.

    Returns (cookie count, detected user agent, detected handle). The previous
    session is restored when verification fails, so a bad profile can never
    silently replace a working login.
    """
    log(f"已读取 {len(cookies)} 条 Cookie，正在写入本程序会话…")
    detected_ua = ""
    detected_handle = ""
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
            page.wait_for_timeout(3_500)
            detected_ua = extract_user_agent(page)
            if looks_like_challenge(page.url):
                raise LoginRequiredError(
                    f"{source_label}已写入但 x.com 仍未识别为登录状态。"
                    "请在 Firefox 或浏览器中确认 x.com 处于已登录状态后重试。"
                )
            detected_handle = read_signed_in_handle(page)
            if not detected_handle:
                # X's heavy client shell sometimes needs another beat before the
                # side-nav profile link exists.
                page.wait_for_timeout(3_000)
                detected_handle = read_signed_in_handle(page)
            if detected_handle and detected_handle != username.lower():
                raise LoginRequiredError(
                    f"当前登录的是 @{detected_handle}，与配置的 @{username} 不一致。"
                    "请确认读取的是正确账号的登录态。"
                )
            if not detected_handle:
                capture_login_diagnostic(page, log)
                raise LoginRequiredError(
                    "无法读取当前登录账号，无法确认会话归属。"
                    "为避免使用错误账号，本次操作已取消，请稍后重试。"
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
    return len(cookies), detected_ua, detected_handle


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
    count, detected_ua, _ = _apply_cookies_and_verify(
        cookies,
        username,
        log,
        proxy_url=proxy_url,
        source_label="Cookie",
    )
    return count, detected_ua


def verify_firefox_login(
    session: FirefoxSession,
    username: str,
    log: Callable[[str], None],
    *,
    proxy_url: str = "",
) -> tuple[str, str]:
    """Store a Firefox session in the app profile and verify its account.

    Returns (detected handle, detected user agent).
    """
    username = username.lstrip("@").strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", username):
        raise ValueError("请输入要核验的 X 用户名（不带 @）。")
    _, detected_ua, detected_handle = _apply_cookies_and_verify(
        session.playwright_cookies(),
        username,
        log,
        proxy_url=proxy_url,
        source_label="Firefox 登录态",
    )
    return detected_handle, detected_ua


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
