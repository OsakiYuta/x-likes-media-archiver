"""Entry point for X Likes Media Archiver background service and worker."""

from __future__ import annotations

import argparse
import signal
import threading
import webbrowser

from archiver.config import (
    APP_TITLE,
    DEFAULT_HOST,
    DEFAULT_PORT,
    ServiceInstanceLock,
    app_icon_file,
    append_log_file,
    load_settings,
)
from archiver.errors import ArchiveInUseError, SettingsCorruptError
from archiver.scheduler import ArchiverService
from archiver.server import ArchiverHTTPServer
from archiver.startup import stop_service_task
from archiver.tray import ServiceTray
from archiver.worker_runner import run_worker_cli


def _service_url(port: int) -> str:
    return f"http://127.0.0.1:{port}/"


def _run_tray() -> int:
    """Standalone notification-area helper inside the signed-in desktop session."""
    try:
        settings = load_settings()
    except SettingsCorruptError as exc:
        append_log_file(f"启动中止：{exc}")
        return 1
    port = int(settings.get("port") or DEFAULT_PORT)
    url = _service_url(port)

    tray: ServiceTray
    try:
        tray = ServiceTray(
            app_icon_file(),
            on_open=lambda: webbrowser.open(url),
            on_exit=stop_service_task,
            on_error=append_log_file,
        )
    except (OSError, FileNotFoundError) as exc:
        append_log_file(f"通知区进程无法加载图标：{exc}")
        return 1

    tray.start()
    if tray.thread is None:
        append_log_file("通知区进程未启动：当前会话没有可用的桌面。")
        return 1
    append_log_file(f"{APP_TITLE}托盘图标已在通知区显示。")
    tray.wait()
    return 0


def _run_service(*, open_browser: bool, host: str | None, port: int | None) -> int:
    try:
        settings = load_settings()
    except SettingsCorruptError as exc:
        append_log_file(f"启动中止：{exc}")
        return 1
    bind_host = host or str(settings.get("host") or DEFAULT_HOST)
    bind_port = int(port or settings.get("port") or DEFAULT_PORT)
    browser_url = _service_url(bind_port)

    instance_lock = ServiceInstanceLock()
    try:
        instance_lock.acquire()
    except ArchiveInUseError:
        append_log_file("检测到后台服务已在运行。")
        if open_browser:
            webbrowser.open(browser_url)
        return 0

    try:
        service = ArchiverService(start_scheduler=True)
    except SettingsCorruptError as exc:
        append_log_file(f"启动中止：{exc}")
        instance_lock.release()
        return 1
    server = ArchiverHTTPServer((bind_host, bind_port), service)
    append_log_file(f"{APP_TITLE}后台服务启动成功，监听 {bind_host}:{bind_port}。")
    stopping = threading.Event()

    def handle_stop(*_: object) -> None:
        if stopping.is_set():
            return
        stopping.set()
        service.stop()
        threading.Thread(target=server.shutdown, name="x-likes-http-stop", daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, handle_stop)
            except (ValueError, OSError):
                pass

    if open_browser:
        webbrowser.open(browser_url)

    # The service runs in whichever session raised it. A notification-area icon
    # only exists inside an interactive desktop, so a session-0 boot task skips
    # it and the separate logon task owns the icon instead.
    tray: ServiceTray | None = None
    if open_browser:
        try:
            tray = ServiceTray(
                app_icon_file(),
                on_open=lambda: webbrowser.open(browser_url),
                on_exit=handle_stop,
                on_error=append_log_file,
            )
            tray.start()
        except (OSError, FileNotFoundError) as exc:
            append_log_file(f"通知区图标未启动：{exc}")
            tray = None

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        if tray is not None:
            tray.stop()
        service.stop()
        server.server_close()
        instance_lock.release()
        append_log_file(f"{APP_TITLE}后台服务已安全退出。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"{APP_TITLE}后台服务")
    parser.add_argument("--worker", help="运行内部隔离 worker 动作")
    parser.add_argument("--service", action="store_true", help="以静默后台服务模式启动（不弹出浏览器）")
    parser.add_argument("--tray", action="store_true", help="仅启动通知区图标（需桌面会话）")
    parser.add_argument("--no-browser", action="store_true", help="启动服务但不自动打开浏览器")
    parser.add_argument("--host", help="覆盖监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, help="覆盖监听端口（默认 8765）")
    args = parser.parse_args(argv)

    if args.worker:
        return run_worker_cli(args.worker)
    if args.tray:
        return _run_tray()

    open_browser = not (args.service or args.no_browser)
    return _run_service(open_browser=open_browser, host=args.host, port=args.port)


if __name__ == "__main__":
    raise SystemExit(main())
