"""Windows notification-area control for the background service."""

from __future__ import annotations

import ctypes
import os
import threading
from ctypes import wintypes
from pathlib import Path
from typing import Callable

from archiver.config import APP_TITLE
from archiver.startup import is_autostart_enabled, set_autostart

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_COMMAND = 0x0111
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_APP = 0x8000
WM_TRAYICON = WM_APP + 1
NIM_ADD = 0x00000000
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
LR_DEFAULTSIZE = 0x0040
MF_STRING = 0x0000
MF_SEPARATOR = 0x0800
CS_DBLCLKS = 0x0008
TPM_RIGHTBUTTON = 0x0002
TPM_BOTTOMALIGN = 0x0020
MENU_OPEN = 1001
MENU_EXIT = 1002
MENU_AUTOSTART = 1003
_WPARAM = ctypes.c_size_t
_LPARAM = ctypes.c_ssize_t
_LRESULT = ctypes.c_ssize_t


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _NotifyIconData(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HANDLE),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", _GUID),
        ("hBalloonIcon", wintypes.HANDLE),
    ]


class _Msg(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", _WPARAM),
        ("lParam", _LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
        ("lPrivate", wintypes.DWORD),
    ]


if os.name == "nt":
    _WndProc = ctypes.WINFUNCTYPE(
        _LRESULT,
        wintypes.HWND,
        wintypes.UINT,
        _WPARAM,
        _LPARAM,
    )

    class _WndClass(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", _WndProc),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HANDLE),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]


class ServiceTray:
    def __init__(
        self,
        icon_path: Path,
        on_open: Callable[[], None],
        on_exit: Callable[[], None],
        on_error: Callable[[str], None] | None = None,
    ):
        self._icon_path = icon_path
        self._on_open = on_open
        self._on_exit = on_exit
        self._on_error = on_error
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stopped = threading.Event()
        self._hwnd: int | None = None
        self._hicon: int | None = None
        self._window_proc: object | None = None
        self._user32: object | None = None
        self._shell32: object | None = None
        self._class_name = f"XLikesMediaArchiverTray_{id(self):x}"

    def start(self) -> None:
        if os.name != "nt" or self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="x-likes-tray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2)

    def stop(self) -> None:
        self._stopped.set()
        if os.name == "nt" and self._hwnd:
            self._user32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)

    def wait(self) -> None:
        """Block until the message loop ends (used by the standalone tray process)."""
        while self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.5)

    @property
    def thread(self) -> threading.Thread | None:
        return self._thread

    def _notify_data(self) -> _NotifyIconData:
        data = _NotifyIconData()
        data.cbSize = ctypes.sizeof(data)
        data.hWnd = self._hwnd
        data.uID = 1
        data.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        data.uCallbackMessage = WM_TRAYICON
        data.hIcon = self._hicon
        data.szTip = APP_TITLE
        return data

    def _open_console(self) -> None:
        threading.Thread(target=self._on_open, name="x-likes-open-console", daemon=True).start()

    def _autostart_is_on(self) -> bool:
        try:
            return is_autostart_enabled()
        except Exception:
            return False

    def _toggle_autostart(self) -> None:
        def work() -> None:
            ok, message = set_autostart(not self._autostart_is_on())
            if self._on_error is not None and not ok:
                self._on_error(message)

        threading.Thread(target=work, name="x-likes-toggle-autostart", daemon=True).start()

    def _exit_service(self) -> None:
        self._remove_icon()
        if self._hwnd:
            self._user32.DestroyWindow(self._hwnd)
        threading.Thread(target=self._on_exit, name="x-likes-stop-service", daemon=True).start()

    def _remove_icon(self) -> None:
        if self._hwnd:
            self._shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._notify_data()))

    def _show_menu(self) -> None:
        user32 = self._user32
        menu = user32.CreatePopupMenu()
        if not menu:
            return
        try:
            user32.AppendMenuW(menu, MF_STRING, MENU_OPEN, "打开 Web 控制台")
            autostart = "关闭开机启动" if self._autostart_is_on() else "开启开机启动"
            user32.AppendMenuW(menu, MF_STRING, MENU_AUTOSTART, autostart)
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, MENU_EXIT, f"退出 {APP_TITLE}")
            point = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(point))
            user32.SetForegroundWindow(self._hwnd)
            user32.TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_BOTTOMALIGN, point.x, point.y, 0, self._hwnd, None)
        finally:
            user32.DestroyMenu(menu)

    def _window_proc_callback(self, hwnd: int, message: int, wparam: int, lparam: int) -> int:
        if message == WM_TRAYICON:
            if lparam == WM_RBUTTONUP:
                self._show_menu()
                return 0
            if lparam == WM_LBUTTONDBLCLK:
                self._open_console()
                return 0
        elif message == WM_COMMAND:
            command = int(wparam) & 0xFFFF
            if command == MENU_OPEN:
                self._open_console()
                return 0
            if command == MENU_EXIT:
                self._exit_service()
                return 0
            if command == MENU_AUTOSTART:
                self._toggle_autostart()
                return 0
        elif message == WM_DESTROY:
            self._remove_icon()
            self._user32.PostQuitMessage(0)
            return 0
        return self._user32.DefWindowProcW(hwnd, message, wparam, lparam)

    def _run(self) -> None:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            self._user32 = user32
            self._shell32 = shell32
            user32.RegisterClassW.argtypes = [ctypes.POINTER(_WndClass)]
            user32.RegisterClassW.restype = wintypes.ATOM
            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD,
                wintypes.LPCWSTR,
                wintypes.LPCWSTR,
                wintypes.DWORD,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.HWND,
                wintypes.HANDLE,
                wintypes.HINSTANCE,
                wintypes.LPVOID,
            ]
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.LoadImageW.argtypes = [
                wintypes.HINSTANCE,
                wintypes.LPCWSTR,
                wintypes.UINT,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.UINT,
            ]
            user32.LoadImageW.restype = wintypes.HANDLE
            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM]
            user32.DefWindowProcW.restype = _LRESULT
            user32.GetMessageW.argtypes = [ctypes.POINTER(_Msg), wintypes.HWND, wintypes.UINT, wintypes.UINT]
            user32.GetMessageW.restype = ctypes.c_int
            user32.DispatchMessageW.argtypes = [ctypes.POINTER(_Msg)]
            user32.DispatchMessageW.restype = _LRESULT
            user32.CreatePopupMenu.restype = wintypes.HANDLE
            user32.AppendMenuW.argtypes = [wintypes.HANDLE, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
            user32.TrackPopupMenu.argtypes = [
                wintypes.HANDLE,
                wintypes.UINT,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.HWND,
                wintypes.LPVOID,
            ]
            user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM]
            user32.DestroyWindow.argtypes = [wintypes.HWND]
            user32.DestroyIcon.argtypes = [wintypes.HANDLE]
            user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
            shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NotifyIconData)]
            shell32.Shell_NotifyIconW.restype = wintypes.BOOL
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
            self._window_proc = _WndProc(self._window_proc_callback)
            instance = kernel32.GetModuleHandleW(None)
            window_class = _WndClass()
            window_class.style = CS_DBLCLKS
            window_class.lpfnWndProc = self._window_proc
            window_class.hInstance = instance
            window_class.lpszClassName = self._class_name
            if not user32.RegisterClassW(ctypes.byref(window_class)):
                raise ctypes.WinError(ctypes.get_last_error())
            self._hwnd = user32.CreateWindowExW(0, self._class_name, self._class_name, 0, 0, 0, 0, 0, None, None, instance, None)
            if not self._hwnd:
                raise ctypes.WinError(ctypes.get_last_error())
            self._hicon = user32.LoadImageW(None, str(self._icon_path), IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
            if not self._hicon:
                raise ctypes.WinError(ctypes.get_last_error())
            if self._stopped.is_set():
                user32.DestroyWindow(self._hwnd)
                return
            if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self._notify_data())):
                raise ctypes.WinError(ctypes.get_last_error())
            self._ready.set()
            message = _Msg()
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
        except Exception as exc:
            if self._on_error is not None:
                self._on_error(f"通知区图标未启动：{exc}")
        finally:
            if os.name == "nt":
                self._remove_icon()
                if self._hicon:
                    self._user32.DestroyIcon(self._hicon)
            self._hwnd = None
            self._hicon = None
            self._user32 = None
            self._shell32 = None
            self._ready.set()
