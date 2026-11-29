"""Entry point for X Likes Media Archiver background service and worker."""

from __future__ import annotations

import argparse
import signal
import threading
import webbrowser

from archiver.config import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    ServiceInstanceLock,
    app_icon_file,
    append_log_file,
    load_settings,
)
from archiver.errors import ArchiveInUseError
from archiver.scheduler import ArchiverService
from archiver.server import ArchiverHTTPServer
from archiver.worker_runner import run_worker_cli
from archiver.tray import ServiceTray


def _run_service(*, open_browser: bool, host: str | None, port: int | None) -> int:
    settings = load_settings()
    bind_host = host or str(settings.get("host") or DEFAULT_HOST)
    bind_port = int(port or settings.get("port") or DEFAULT_PORT)
    browser_url = f"http://127.0.0.1:{bind_port}/"

    instance_lock = ServiceInstanceLock()
    try:
        instance_lock.acquire()
    except ArchiveInUseError:
        append_log_file("检测到后台服务已在运行。")
        if open_browser:
            webbrowser.open(browser_url)
        return 0

    service = ArchiverService(start_scheduler=True)
    server = ArchiverHTTPServer((bind_host, bind_port), service)
    append_log_file(f"后台服务启动成功，监听 {bind_host}:{bind_port}。")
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

    tray = ServiceTray(
        app_icon_file(),
        on_open=lambda: webbrowser.open(browser_url),
        on_exit=handle_stop,
        on_error=append_log_file,
    )
    tray.start()

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        tray.stop()
        service.stop()
        server.server_close()
        instance_lock.release()
        append_log_file("后台服务已安全退出。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="X 点赞媒体归档器后台服务")
    parser.add_argument("--worker", help="运行内部隔离 worker 动作")
    parser.add_argument("--service", action="store_true", help="以静默后台服务模式启动（不弹出浏览器）")
    parser.add_argument("--no-browser", action="store_true", help="启动服务但不自动打开浏览器")
    parser.add_argument("--host", help="覆盖监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, help="覆盖监听端口（默认 8765）")
    args = parser.parse_args(argv)

    if args.worker:
        return run_worker_cli(args.worker)

    open_browser = not (args.service or args.no_browser)
    return _run_service(open_browser=open_browser, host=args.host, port=args.port)


if __name__ == "__main__":
    raise SystemExit(main())
