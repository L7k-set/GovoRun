"""WH_MOUSE_LL-хук для боковых кнопок и колеса (mouse_x1 / x2 / middle).

Хук слушает WM_XBUTTONDOWN/UP и WM_MBUTTONDOWN/UP и НИКОГДА не подавляет
сообщение: результат всегда `CallNextHookEx`. Message loop крутится в отдельном
потоке, колбэки лишь публикуют события в очередь контроллера.
"""
from __future__ import annotations

import ctypes
import logging
import threading
from ctypes import wintypes
from typing import Callable

from core.errors import HotkeyError

logger = logging.getLogger(__name__)

WH_MOUSE_LL = 14
WM_XBUTTONDOWN = 0x020B
WM_XBUTTONUP = 0x020C
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_QUIT = 0x0012
XBUTTON1 = 0x0001
XBUTTON2 = 0x0002

ButtonCallback = Callable[[str, bool], None]  # (mouse_x1|mouse_x2, pressed)


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_ulonglong),
    ]


class MouseHook:
    """Низкоуровневый хук мыши с message loop в отдельном потоке."""

    def __init__(self, on_button: ButtonCallback, api=None) -> None:
        self._on_button = on_button
        self._api = api if api is not None else self._default_api()
        self._hook_handle = None
        self._proc_ref = None  # держим ссылку, иначе GC соб callable
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._thread_ready = threading.Event()
        self._thread_id: int | None = None
        self._lock = threading.Lock()

    @staticmethod
    def _default_api():
        if not hasattr(ctypes, "WinDLL"):
            raise HotkeyError("WH_MOUSE_LL доступен только на Windows")
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except OSError as exc:
            raise HotkeyError(f"не удалось загрузить user32/kernel32: {exc}") from exc

        # Без явных сигнатур ctypes считает restype = c_int и обрезает
        # 64-битные HMODULE/HHOOK: GetModuleHandleW возвращал усечённое
        # значение, а SetWindowsHookExW падал с ERROR_MOD_NOT_FOUND (126).
        hook_proc_type = ctypes.WINFUNCTYPE(
            ctypes.c_longlong, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
        )
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        user32.SetWindowsHookExW.argtypes = [
            ctypes.c_int,
            hook_proc_type,
            wintypes.HINSTANCE,
            wintypes.DWORD,
        ]
        user32.SetWindowsHookExW.restype = wintypes.HHOOK
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        user32.CallNextHookEx.argtypes = [
            wintypes.HHOOK,
            ctypes.c_int,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.CallNextHookEx.restype = ctypes.c_longlong
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.GetMessageW.restype = wintypes.LONG
        user32.PostThreadMessageW.argtypes = [
            wintypes.DWORD,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.PostThreadMessageW.restype = wintypes.BOOL
        return user32, kernel32

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def handle(self):
        """HHOOK или None, если хук не установлен."""
        return self._hook_handle

    @property
    def is_healthy(self) -> bool:
        """Поток message loop жив и handle валиден."""
        return self.is_running and bool(self._hook_handle)

    def restart(self) -> None:
        """Переустановить хук: stop() → start()."""
        self.stop()
        self.start()

    def start(self) -> None:
        """Установить хук и запустить message loop."""
        with self._lock:
            if self.is_running:
                return
            user32, kernel32 = self._api
            hook_proc_type = ctypes.WINFUNCTYPE(
                ctypes.c_longlong, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM
            )
            self._proc_ref = hook_proc_type(self._hook_callback)
            module = kernel32.GetModuleHandleW(None)
            handle = user32.SetWindowsHookExW(
                WH_MOUSE_LL, self._proc_ref, module, 0
            )
            if not handle:
                self._proc_ref = None
                raise HotkeyError("SetWindowsHookExW(WH_MOUSE_LL) вернул 0")
            self._hook_handle = handle

            self._stop_event.clear()
            self._thread_ready.clear()
            self._thread = threading.Thread(
                target=self._run_loop, name="govorun-mouse-hook", daemon=True
            )
            self._thread.start()
            self._thread_ready.wait(timeout=2.0)
            logger.debug("mouse_hook_started thread=%s", self._thread_id)

    def _run_loop(self) -> None:
        user32, _ = self._api
        self._thread_id = threading.get_ident()
        self._thread_ready.set()
        msg = wintypes.MSG()
        while not self._stop_event.is_set():
            result = user32.GetMessageW(ctypes.byref(msg), 0, 0, 0)
            if result <= 0 or msg.message == WM_QUIT:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def stop(self) -> None:
        """Снять хук и остановить message loop (идемпотентно)."""
        with self._lock:
            user32, _ = self._api
            if self._hook_handle is not None:
                try:
                    user32.UnhookWindowsHookEx(self._hook_handle)
                except Exception as exc:  # pragma: no cover — лучшая попытка
                    logger.debug("mouse_hook_unhook_error error=%s", exc)
                self._hook_handle = None
            self._stop_event.set()
            thread = self._thread
            if thread is not None and thread.is_alive() and self._thread_id:
                try:
                    user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
                except Exception as exc:  # pragma: no cover
                    logger.debug("mouse_hook_quit_error error=%s", exc)
                thread.join(timeout=2.0)
            self._thread = None
            self._proc_ref = None
            logger.debug("mouse_hook_stopped")

    def _hook_callback(self, nCode: int, wParam: int, lParam: int) -> int:
        """Колбэк WH_MOUSE_LL: только публикация события, без подавления клика."""
        user32, _ = self._api
        if nCode >= 0 and wParam in (
            WM_XBUTTONDOWN,
            WM_XBUTTONUP,
            WM_MBUTTONDOWN,
            WM_MBUTTONUP,
        ):
            try:
                button = None
                if wParam in (WM_MBUTTONDOWN, WM_MBUTTONUP):
                    button = "mouse_middle"
                else:
                    info = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    hiword = (int(info.mouseData) >> 16) & 0xFFFF
                    if hiword & XBUTTON1:
                        button = "mouse_x1"
                    elif hiword & XBUTTON2:
                        button = "mouse_x2"
                if button is not None:
                    pressed = wParam in (WM_XBUTTONDOWN, WM_MBUTTONDOWN)
                    logger.info("mouse_button button=%s pressed=%s", button, pressed)
                    self._on_button(button, pressed)
            except Exception as exc:
                # Хук не должен ронять систему или PortAudio — логируем и идём дальше.
                logger.debug("mouse_hook_callback_error error=%s", type(exc).__name__)
        return user32.CallNextHookEx(self._hook_handle, nCode, wParam, lParam)

    def handle_button(self, button: str, pressed: bool) -> None:
        """Прямой вызов обработчика (используется тестами и HotkeyManager)."""
        self._on_button(button, pressed)
