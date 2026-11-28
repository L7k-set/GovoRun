"""Наблюдение за сессией Windows: блокировка, сон, RDP, завершение, secure desktop.

Зачем: во время записи приложение не должно держать микрофон открытым, если
пользователь заблокировал экран (Win+L), ушёл в сон, отключился по RDP, увидел
UAC-запрос или завершает Windows (EC-04/EC-05). Watcher ловит эти переходы и
ТОЛЬКО зовёт переданные колбэки: аудио, UI, сети и модели здесь нет.

Окно сообщений — скрытое top-level окно (`WS_POPUP` + `WS_EX_TOOLWINDOW`), а не
message-only (`HWND_MESSAGE`). Причина: message-only окна не получают broadcast-
сообщения, а `WM_POWERBROADCAST`, `WM_QUERYENDSESSION`, `WM_ENDSESSION` именно
broadcast-ные; `WTSRegisterSessionNotification` для message-only окна тоже не
документирован. Окно никогда не показывается и не попадает на панель задач.

Константы WTS взяты из `WTSSAPI.H` и совпадают с `win32ts`/`WTSSESSION_NOTIFICATION`:
`WTS_CONSOLE_CONNECT=1`, `CONSOLE_DISCONNECT=2`, `REMOTE_CONNECT=3`,
`REMOTE_DISCONNECT=4`, `SESSION_LOGON=5`, `SESSION_LOGOFF=6`, `SESSION_LOCK=7`,
`SESSION_UNLOCK=8`.

Secure desktop детектится best-effort: `OpenInputDesktop` + `GetUserObjectInformationW`
по таймеру. Любая ошибка детекта только пишется в debug и не роняет watcher.
Безопасным считается только desktop `Default`: `Winlogon` — это как раз logon
screen и secure desktop UAC, то есть запись там возобновлять нельзя.
"""
from __future__ import annotations

import ctypes
import logging
import threading
from ctypes import wintypes
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# --- сообщения -----------------------------------------------------------
WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
WM_TIMER = 0x0113
WM_QUIT = 0x0012
WM_POWERBROADCAST = 0x0218
WM_WTSSESSION_CHANGE = 0x02B1

# --- WTS_SESSION_* / WTS_*_CONNECT (WTSSAPI.H) ---------------------------
WTS_CONSOLE_CONNECT = 0x0001
WTS_CONSOLE_DISCONNECT = 0x0002
WTS_REMOTE_CONNECT = 0x0003
WTS_REMOTE_DISCONNECT = 0x0004
WTS_SESSION_LOGON = 0x0005
WTS_SESSION_LOGOFF = 0x0006
WTS_SESSION_LOCK = 0x0007
WTS_SESSION_UNLOCK = 0x0008
WTS_SESSION_REMOTE_CONTROL = 0x0009

# --- PBT_APM* ------------------------------------------------------------
PBT_APMSUSPEND = 0x0004
PBT_APMRESUMECRITICAL = 0x0006
PBT_APMRESUMESUSPEND = 0x0007
PBT_APMRESUMEAUTOMATIC = 0x0012

NOTIFY_FOR_THIS_SESSION = 0x0000

# --- стили окна ----------------------------------------------------------
WS_POPUP = 0x80000000
WS_EX_TOOLWINDOW = 0x00000080

# --- рабочий стол --------------------------------------------------------
DESKTOP_READOBJECTS = 0x0001
DESKTOP_SWITCHDESKTOP = 0x0100
UOI_NAME = 2
SAFE_DESKTOPS = ("Default",)

# WTS-код → (действие, причина). Никаких других побочных эффектов у маппинга нет.
_WTS_ABORT = {
    WTS_SESSION_LOCK: "lock",
    WTS_REMOTE_DISCONNECT: "rdp_disconnect",
    WTS_CONSOLE_DISCONNECT: "console_disconnect",
}
_WTS_RESTORE = {
    WTS_SESSION_UNLOCK: "unlock",
    WTS_REMOTE_CONNECT: "rdp_connect",
    WTS_CONSOLE_CONNECT: "console_connect",
}
_WTS_SHUTDOWN = {
    WTS_SESSION_LOGOFF: "logoff",
}
_POWER_ABORT = {
    PBT_APMSUSPEND: "sleep",
}
_POWER_RESTORE = {
    PBT_APMRESUMEAUTOMATIC: "resume",
    PBT_APMRESUMESUSPEND: "resume",
    PBT_APMRESUMECRITICAL: "resume",
}

AbortCallback = Callable[[str], None]
RestoreCallback = Callable[[], None]
ShutdownCallback = Callable[[str], None]
DesktopProbe = Callable[[], Optional[str]]

# На не-Windows `WINFUNCTYPE` отсутствует; модуль всё равно должен импортироваться.
if hasattr(ctypes, "WINFUNCTYPE"):  # pragma: no branch — на Windows всегда True
    WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_longlong, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )

    class WNDCLASSEXW(ctypes.Structure):
        """WNDCLASSEXW: только поля, нужные для скрытого окна."""

        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

else:  # pragma: no cover — не-Windows
    WNDPROC = None
    WNDCLASSEXW = None


class _Win32SessionApi:
    """Тонкая обёртка над user32/kernel32/wtsapi32 — всё WinAPI в одном месте.

    Watcher работает через этот интерфейс, поэтому тесты подменяют его целиком
    и не создают реальных окон, хуков и таймеров.
    """

    CLASS_NAME = "GovoRunSessionWatcher"
    TIMER_ID = 1

    def __init__(self) -> None:
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
        self._register_signatures()

    # -- сигнатуры --------------------------------------------------------
    def _register_signatures(self) -> None:
        user32 = self._user32
        kernel32 = self._kernel32
        wtsapi32 = self._wtsapi32

        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        user32.RegisterClassExW.restype = wintypes.ATOM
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
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        user32.DefWindowProcW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.DefWindowProcW.restype = ctypes.c_longlong
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.GetMessageW.restype = ctypes.c_int
        user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.restype = ctypes.c_longlong
        user32.PostThreadMessageW.argtypes = [
            wintypes.DWORD,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.PostThreadMessageW.restype = wintypes.BOOL
        user32.SetTimer.argtypes = [
            wintypes.HWND,
            ctypes.c_size_t,
            wintypes.UINT,
            ctypes.c_void_p,
        ]
        user32.SetTimer.restype = ctypes.c_size_t
        user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        user32.GetUserObjectInformationW.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetUserObjectInformationW.restype = wintypes.BOOL
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        user32.CloseDesktop.restype = wintypes.BOOL

        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        wtsapi32.WTSRegisterSessionNotification.argtypes = [wintypes.HWND, wintypes.DWORD]
        wtsapi32.WTSRegisterSessionNotification.restype = wintypes.BOOL
        wtsapi32.WTSUnRegisterSessionNotification.argtypes = [wintypes.HWND]
        wtsapi32.WTSUnRegisterSessionNotification.restype = wintypes.BOOL

    # -- окно -------------------------------------------------------------
    def create_window(self, wndproc) -> int:
        """Создать скрытое top-level окно; вернуть HWND или бросить OSError."""
        instance = self._kernel32.GetModuleHandleW(None)
        window_class = WNDCLASSEXW()
        window_class.cbSize = ctypes.sizeof(WNDCLASSEXW)
        window_class.style = 0
        window_class.lpfnWndProc = wndproc
        window_class.cbClsExtra = 0
        window_class.cbWndExtra = 0
        window_class.hInstance = instance
        window_class.hIcon = None
        window_class.hCursor = None
        window_class.hbrBackground = None
        window_class.lpszMenuName = None
        window_class.lpszClassName = self.CLASS_NAME
        window_class.hIconSm = None

        if not self._user32.RegisterClassExW(ctypes.byref(window_class)):
            error = ctypes.get_last_error()
            # ERROR_CLASS_ALREADY_EXISTS (1410) — класс остался от прерванного
            # start(); окно всё равно можно создать.
            if error != 1410:
                raise ctypes.WinError(error)

        hwnd = self._user32.CreateWindowExW(
            WS_EX_TOOLWINDOW,
            self.CLASS_NAME,
            "GovoRunSessionWatcher",
            WS_POPUP,
            0,
            0,
            0,
            0,
            None,
            None,
            instance,
            None,
        )
        if not hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        return int(hwnd)

    def destroy_window(self, hwnd: int) -> None:
        self._user32.DestroyWindow(hwnd)

    def def_window_proc(self, hwnd, msg, wparam, lparam) -> int:
        return int(self._user32.DefWindowProcW(hwnd, msg, wparam, lparam))

    # -- сессия и питание -------------------------------------------------
    def register_session(self, hwnd: int) -> bool:
        return bool(
            self._wtsapi32.WTSRegisterSessionNotification(hwnd, NOTIFY_FOR_THIS_SESSION)
        )

    def unregister_session(self, hwnd: int) -> None:
        self._wtsapi32.WTSUnRegisterSessionNotification(hwnd)

    def set_timer(self, hwnd: int, interval_ms: int) -> None:
        self._user32.SetTimer(hwnd, self.TIMER_ID, int(interval_ms), None)

    def post_quit(self, thread_id: int) -> None:
        self._user32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0)

    def current_thread_id(self) -> int:
        return int(self._kernel32.GetCurrentThreadId())

    def last_error(self) -> int:
        return int(ctypes.get_last_error())

    def message_loop(self, wndproc=None) -> None:
        """Блокирующий цикл сообщений потока до WM_QUIT."""
        msg = wintypes.MSG()
        while True:
            result = self._user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if result <= 0:  # 0 — WM_QUIT, -1 — ошибка
                break
            self._user32.TranslateMessage(ctypes.byref(msg))
            self._user32.DispatchMessageW(ctypes.byref(msg))

    # -- рабочий стол -----------------------------------------------------
    def input_desktop_name(self) -> Optional[str]:
        """Имя текущего input desktop или None, если детект недоступен."""
        desktop = self._user32.OpenInputDesktop(
            0, False, DESKTOP_READOBJECTS | DESKTOP_SWITCHDESKTOP
        )
        if not desktop:
            logger.debug("input_desktop_open_failed error=%d", ctypes.get_last_error())
            return None
        try:
            buffer = ctypes.create_unicode_buffer(256)
            needed = wintypes.DWORD(0)
            ok = self._user32.GetUserObjectInformationW(
                desktop, UOI_NAME, buffer, ctypes.sizeof(buffer), ctypes.byref(needed)
            )
            if not ok:
                logger.debug(
                    "input_desktop_name_failed error=%d", ctypes.get_last_error()
                )
                return None
            return buffer.value or None
        finally:
            self._user32.CloseDesktop(desktop)


def _default_api() -> _Win32SessionApi:
    if not hasattr(ctypes, "WinDLL"):
        raise OSError("SessionWatcher доступен только на Windows")
    return _Win32SessionApi()


class SessionWatcher:
    """Слушает блокировку сессии, сон, RDP, завершение Windows и secure desktop.

    Колбэки вызываются из потока watcher и обязаны быть быстрыми: обычно это
    `controller.post(...)`. Исключение в колбэке логируется и не роняет watcher.
    `start()`/`stop()` идемпотентны.
    """

    def __init__(
        self,
        on_abort: Optional[AbortCallback] = None,
        on_restore: Optional[RestoreCallback] = None,
        on_shutdown: Optional[ShutdownCallback] = None,
        api=None,
        desktop_probe: Optional[DesktopProbe] = None,
        desktop_poll_ms: int = 500,
        safe_desktops=SAFE_DESKTOPS,
    ) -> None:
        self._on_abort = on_abort
        self._on_restore = on_restore
        self._on_shutdown = on_shutdown
        self._api = api
        self._desktop_probe = desktop_probe
        self._desktop_poll_ms = int(desktop_poll_ms)
        self._safe_desktops = tuple(safe_desktops)

        self._thread: threading.Thread | None = None
        self._hwnd: int | None = None
        self._thread_id: int | None = None
        self._proc_ref = None  # держим WNDPROC, иначе GC заберёт callable
        self._ready = threading.Event()
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._session_registered = False
        self._secure_desktop = False

    # ------------------------------------------------------------------ #
    # Публичный API
    # ------------------------------------------------------------------ #

    @property
    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def hwnd(self) -> int | None:
        return self._hwnd

    def start(self) -> None:
        """Создать окно и поток сообщений (идемпотентно)."""
        with self._lock:
            if self.is_running:
                return
            try:
                if self._api is None:
                    self._api = _default_api()
            except Exception as exc:
                # Без WTS приложение обязано продолжать работать.
                logger.warning(
                    "session_watcher_unavailable error=%s", type(exc).__name__
                )
                return
            self._stop_event.clear()
            self._ready.clear()
            self._proc_ref = self._make_wndproc()
            self._thread = threading.Thread(
                target=self._run, name="govorun-session-watcher", daemon=True
            )
            self._thread.start()
        self._ready.wait(timeout=2.0)
        logger.debug("session_watcher_start hwnd=%s", self._hwnd)

    def stop(self, timeout: float = 2.0) -> None:
        """Остановить поток и освободить окно (идемпотентно)."""
        with self._lock:
            thread = self._thread
            thread_id = self._thread_id
            api = self._api
            if thread is None:
                return
            self._stop_event.set()
            if api is not None and thread_id is not None and thread.is_alive():
                try:
                    api.post_quit(thread_id)
                except Exception as exc:  # pragma: no cover — лучшая попытка
                    logger.debug("session_watcher_quit_error error=%s", exc)
        if thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=timeout)
            if thread.is_alive():  # pragma: no cover — зависший message loop
                logger.warning("session_watcher_stop_timeout")
        with self._lock:
            self._thread = None
            self._hwnd = None
            self._thread_id = None
            self._proc_ref = None
            self._session_registered = False

    # ------------------------------------------------------------------ #
    # Разбор сообщений (тестируется без реального окна)
    # ------------------------------------------------------------------ #

    def handle_message(self, hwnd, msg: int, wparam: int, lparam: int) -> int | None:
        """Обработать сообщение окна. None — отдать DefWindowProc."""
        if msg == WM_WTSSESSION_CHANGE:
            return self._handle_wts(int(wparam))
        if msg == WM_POWERBROADCAST:
            return self._handle_power(int(wparam))
        if msg == WM_QUERYENDSESSION:
            # HWND получает право вето; мы его не используем — shutdown не блокируем.
            logger.info("session_end_query")
            return 1
        if msg == WM_ENDSESSION:
            # wParam == 0 — завершение отменено системой, реакции быть не должно.
            if int(wparam):
                self._emit_shutdown("session_end")
            else:
                logger.info("session_end_cancelled")
            return 0
        if msg == WM_TIMER:
            self.check_secure_desktop()
            return 0
        return None

    def check_secure_desktop(self) -> None:
        """Best-effort детект secure desktop; ошибки не выходят наружу."""
        probe = self._desktop_probe
        if probe is None:
            api = self._api
            if api is None:
                return
            probe = api.input_desktop_name
        try:
            name = probe()
        except Exception as exc:
            logger.debug("secure_desktop_probe_failed error=%s", type(exc).__name__)
            return
        if not name:
            logger.debug("secure_desktop_probe_unavailable")
            return
        secure = name not in self._safe_desktops
        if secure and not self._secure_desktop:
            self._secure_desktop = True
            logger.info("secure_desktop_detected desktop=%s", name)
            self._emit_abort("secure_desktop")
        elif not secure and self._secure_desktop:
            self._secure_desktop = False
            logger.info("secure_desktop_cleared desktop=%s", name)
            self._emit_restore("secure_desktop")

    # ------------------------------------------------------------------ #
    # Внутреннее
    # ------------------------------------------------------------------ #

    def _handle_wts(self, code: int) -> int:
        if code in _WTS_ABORT:
            self._emit_abort(_WTS_ABORT[code])
        elif code in _WTS_RESTORE:
            self._emit_restore(_WTS_RESTORE[code])
        elif code in _WTS_SHUTDOWN:
            self._emit_shutdown(_WTS_SHUTDOWN[code])
        else:
            logger.debug("wts_event_ignored code=%d", code)
        return 0

    def _handle_power(self, code: int) -> int:
        if code in _POWER_ABORT:
            self._emit_abort(_POWER_ABORT[code])
        elif code in _POWER_RESTORE:
            self._emit_restore(_POWER_RESTORE[code])
        else:
            logger.debug("power_event_ignored code=%d", code)
        return 1

    def _emit_abort(self, reason: str) -> None:
        logger.info("session_abort_signal reason=%s", reason)
        self._call(self._on_abort, reason, "abort")

    def _emit_restore(self, reason: str) -> None:
        logger.info("session_restore_signal reason=%s", reason)
        self._call(self._on_restore, None, "restore")

    def _emit_shutdown(self, reason: str) -> None:
        logger.info("session_shutdown_signal reason=%s", reason)
        self._call(self._on_shutdown, reason, "shutdown")

    @staticmethod
    def _call(callback, argument, name: str) -> None:
        if callback is None:
            return
        try:
            if argument is None:
                callback()
            else:
                callback(argument)
        except Exception as exc:  # колбэк не должен ронять поток watcher
            logger.warning(
                "session_callback_failed callback=%s error=%s", name, type(exc).__name__
            )

    def _make_wndproc(self):
        if WNDPROC is None:  # pragma: no cover — не-Windows
            return None
        return WNDPROC(self._window_proc)

    def _window_proc(self, hwnd, msg, wparam, lparam):
        try:
            result = self.handle_message(hwnd, msg, wparam, lparam)
        except Exception as exc:  # pragma: no cover — защита message loop
            logger.debug(
                "session_message_failed msg=%s error=%s", msg, type(exc).__name__
            )
            result = None
        if result is not None:
            return result
        api = self._api
        if api is None:  # pragma: no cover — api есть всегда после start()
            return 0
        return api.def_window_proc(hwnd, msg, wparam, lparam)

    def _run(self) -> None:
        api = self._api
        try:
            self._thread_id = api.current_thread_id()
            hwnd = api.create_window(self._proc_ref)
            self._hwnd = hwnd
            if api.register_session(hwnd):
                self._session_registered = True
            else:
                logger.warning("wts_register_failed error=%d", api.last_error())
            if self._desktop_poll_ms > 0:
                api.set_timer(hwnd, self._desktop_poll_ms)
            logger.info(
                "session_watcher_started wts=%s desktop_poll_ms=%d",
                self._session_registered,
                self._desktop_poll_ms,
            )
        except Exception as exc:
            logger.warning("session_watcher_window_failed error=%s", type(exc).__name__)
            self._ready.set()
            return

        self._ready.set()
        try:
            api.message_loop(self._proc_ref)
        finally:
            if self._session_registered:
                try:
                    api.unregister_session(hwnd)
                except Exception as exc:  # pragma: no cover
                    logger.debug("wts_unregister_error error=%s", exc)
                self._session_registered = False
            try:
                api.destroy_window(hwnd)
            except Exception as exc:  # pragma: no cover
                logger.debug("session_watcher_destroy_error error=%s", exc)
            self._hwnd = None
            logger.info("session_watcher_stopped")
