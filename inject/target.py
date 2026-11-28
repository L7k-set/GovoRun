"""Проверка целевого окна вставки: процесс, elevaton, класс, sensitive apps.

WinAPI вызывается через ctypes; для unit-тестов API подменяется через
`inject.target._api`. Заголовки окон и текст не читаются и не логируются —
только exe, класс и факты (elevated/unknown).
"""
from __future__ import annotations

import ctypes
import logging
import ntpath
from ctypes import wintypes
from dataclasses import dataclass
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION_CLASS = 20
MAX_EXE_PATH = 32768
MAX_CLASS_NAME = 256

# Классы оболочки/рабочего стола: текст туда не вставляем.
_SHELL_CLASSES = {
    "shelldll_defview",
    "progman",
    "workerw",
    "cabinetwclass",
    "explorewclass",
}
_TEXT_CLASS_PREFIXES = ("edit", "richedit", "scintilla")
# Известные нетекстовые контейнеры (в играх и UWP-оболочке).
_NON_TEXT_CLASSES = {"directuihwnd"}

# Сравниваем basename без .exe и без регистра.
_SENSITIVE_EXE_KEYS = {
    "keepass",
    "1password",
    "bitwarden",
    "kpm",
    "kpm_isolation",
    "kpm_service",
    "kpm_tray",
    "kpm_viewer",
    "kpm_worker",
    "kpmui",
    "kasperskypasswordmanager",
    "kaspersky password manager",
    "consent",
    "windowssecurity",
}


@dataclass(frozen=True)
class TargetInfo:
    """Снимок активного окна на старте диктовки."""

    hwnd: int
    pid: int
    exe: Optional[str]
    elevated: bool
    class_name: str
    profile: str = "default"


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


class TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]


class WindowsTargetApi:
    """Реальные WinAPI-вызовы; создаётся лениво."""

    def __init__(self) -> None:
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

        self._user32.GetForegroundWindow.argtypes = []
        self._user32.GetForegroundWindow.restype = wintypes.HWND
        self._user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self._user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        self._user32.GetClassNameW.argtypes = [
            wintypes.HWND,
            wintypes.LPWSTR,
            ctypes.c_int,
        ]
        self._user32.GetClassNameW.restype = ctypes.c_int
        self._user32.GetGUIThreadInfo.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(GUITHREADINFO),
        ]
        self._user32.GetGUIThreadInfo.restype = wintypes.BOOL

        self._kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        self._kernel32.OpenProcess.restype = wintypes.HANDLE
        self._kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self._kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel32.CloseHandle.restype = wintypes.BOOL

        self._advapi32.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        self._advapi32.OpenProcessToken.restype = wintypes.BOOL
        self._advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self._advapi32.GetTokenInformation.restype = wintypes.BOOL

    def foreground_hwnd(self) -> int:
        hwnd = self._user32.GetForegroundWindow()
        return int(hwnd or 0)

    def window_pid(self, hwnd: int) -> tuple[int, int]:
        pid = wintypes.DWORD()
        thread_id = self._user32.GetWindowThreadProcessId(
            wintypes.HWND(hwnd), ctypes.byref(pid)
        )
        return int(pid.value), int(thread_id or 0)

    def process_exe(self, pid: int) -> Optional[str]:
        handle = self._kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return None
        try:
            buffer = ctypes.create_unicode_buffer(MAX_EXE_PATH)
            size = wintypes.DWORD(MAX_EXE_PATH)
            ok = self._kernel32.QueryFullProcessImageNameW(
                handle, 0, buffer, ctypes.byref(size)
            )
            return buffer.value if ok and buffer.value else None
        finally:
            self._kernel32.CloseHandle(handle)

    def is_elevated(self, pid: int) -> bool:
        process = self._kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not process:
            # Не смогли открыть процесс — считаем elevated (fail-safe).
            return True
        token = wintypes.HANDLE()
        try:
            if not self._advapi32.OpenProcessToken(
                process, TOKEN_QUERY, ctypes.byref(token)
            ):
                return True
            elevation = TOKEN_ELEVATION()
            returned = wintypes.DWORD()
            ok = self._advapi32.GetTokenInformation(
                token,
                TOKEN_ELEVATION_CLASS,
                ctypes.byref(elevation),
                ctypes.sizeof(elevation),
                ctypes.byref(returned),
            )
            if not ok:
                return True
            return bool(elevation.TokenIsElevated)
        finally:
            if token:
                self._kernel32.CloseHandle(token)
            self._kernel32.CloseHandle(process)

    def class_name(self, hwnd: int) -> str:
        buffer = ctypes.create_unicode_buffer(MAX_CLASS_NAME)
        length = self._user32.GetClassNameW(
            wintypes.HWND(hwnd), buffer, MAX_CLASS_NAME
        )
        return buffer.value if length else ""

    def caret_hwnd(self, thread_id: int) -> int:
        info = GUITHREADINFO()
        info.cbSize = ctypes.sizeof(info)
        if not self._user32.GetGUIThreadInfo(thread_id, ctypes.byref(info)):
            return 0
        return int(info.hwndCaret or 0)


_API: Optional[WindowsTargetApi] = None


def _api() -> WindowsTargetApi:
    global _API
    if _API is None:
        _API = WindowsTargetApi()
    return _API


def _exe_key(exe: Optional[str]) -> str:
    if not isinstance(exe, str) or not exe.strip():
        return ""
    name = ntpath.basename(exe.strip()).casefold()
    return name[:-4] if name.endswith(".exe") else name


def sensitive_exe(exe: Optional[str], extra: Optional[Iterable[str]] = None) -> bool:
    """Защищённое приложение по basename; регистр не важен."""
    key = _exe_key(exe)
    if not key:
        return False
    if key in _SENSITIVE_EXE_KEYS:
        return True
    if isinstance(extra, str):
        extra = [extra]
    for item in extra or ():
        if isinstance(item, str) and _exe_key(item) == key:
            return True
    return False


def is_elevated(hwnd: int) -> bool:
    """Elevated ли процесс окна; при ошибке — True (fail-safe)."""
    try:
        api = _api()
        pid, _thread = api.window_pid(hwnd)
        return bool(api.is_elevated(pid))
    except Exception as exc:  # noqa: BLE001 — WinAPI может быть недоступен
        logger.debug("target_elevation_failed error=%s", type(exc).__name__)
        return True


def profile_for_exe(exe: Optional[str], config: dict | None = None) -> str:
    """Профиль вывода по exe. Пока default; app_profiles появятся позже."""
    return "default"


def foreground_target(config: dict | None = None) -> Optional[TargetInfo]:
    """Снять активное окно; None — если окно/процесс не определились."""
    try:
        api = _api()
        hwnd = int(api.foreground_hwnd() or 0)
        if not hwnd:
            return None
        pid, _thread = api.window_pid(hwnd)
        exe = api.process_exe(pid)
        class_name = api.class_name(hwnd) or ""
        elevated = is_elevated(hwnd)
        return TargetInfo(
            hwnd=hwnd,
            pid=pid,
            exe=exe,
            elevated=elevated,
            class_name=class_name,
            profile=profile_for_exe(exe, config),
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("target_foreground_failed error=%s", type(exc).__name__)
        return None


def is_text_target(target: TargetInfo) -> bool:
    """Принимает ли окно текст; неизвестное окно считаем текстовым."""
    class_name = (target.class_name or "").strip()
    lower = class_name.casefold()

    if lower in _SHELL_CLASSES:
        return False
    if lower.startswith(_TEXT_CLASS_PREFIXES):
        return True
    if lower in _NON_TEXT_CLASSES:
        return False

    caret = 0
    try:
        api = _api()
        _pid, thread_id = api.window_pid(target.hwnd)
        caret = int(api.caret_hwnd(thread_id) or 0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("target_caret_failed error=%s", type(exc).__name__)
    if caret:
        return True

    logger.debug("target_unknown class=%s", class_name or "unknown")
    return True
