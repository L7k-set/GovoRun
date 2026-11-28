"""Буфер обмена: снимок всех поддержанных форматов и восстановление.

Текст, картинки (DIB/DIBV5), файлы (HDROP), HTML и RTF снимаются через
WinAPI (`EnumClipboardFormats`/`GetClipboardData`/`SetClipboardData`) и
возвращаются после вставки. `pyperclip` остаётся текстовым fallback и
совместимым API для orchestrator; содержимое буфера не логируется — только
форматы/размеры и типы ошибок.
"""
from __future__ import annotations

import ctypes
import logging
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Optional, Protocol

from core.errors import InjectionError

logger = logging.getLogger(__name__)

CF_TEXT = 1
CF_DIB = 8
CF_UNICODETEXT = 13
CF_HDROP = 15
CF_DIBV5 = 17

HTML_FORMAT_NAME = "HTML Format"
RTF_FORMAT_NAME = "Rich Text Format"

SUPPORTED_STATIC_FORMATS = frozenset(
    {CF_TEXT, CF_UNICODETEXT, CF_DIB, CF_DIBV5, CF_HDROP}
)

OPEN_ATTEMPTS = 3
OPEN_DELAY_S = 0.05
GMEM_MOVEABLE = 0x0002


@dataclass(frozen=True)
class ClipboardSnapshot:
    """Сырые байты форматов буфера: format_id -> bytes."""

    formats: dict[int, bytes]


class ClipboardApi(Protocol):
    def open(self) -> bool:
        ...

    def close(self) -> None:
        ...

    def empty(self) -> bool:
        ...

    def enum_formats(self) -> list[int]:
        ...

    def register_format(self, name: str) -> int:
        ...

    def get_bytes(self, fmt: int) -> Optional[bytes]:
        ...

    def set_bytes(self, fmt: int, data: bytes) -> bool:
        ...


class WindowsClipboardApi:
    """Реальные WinAPI-вызовы буфера; создаётся лениво."""

    def __init__(self) -> None:
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._registered: dict[str, int] = {}

        self._user32.OpenClipboard.argtypes = [wintypes.HWND]
        self._user32.OpenClipboard.restype = wintypes.BOOL
        self._user32.CloseClipboard.argtypes = []
        self._user32.CloseClipboard.restype = wintypes.BOOL
        self._user32.EmptyClipboard.argtypes = []
        self._user32.EmptyClipboard.restype = wintypes.BOOL
        self._user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
        self._user32.EnumClipboardFormats.restype = wintypes.UINT
        self._user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
        self._user32.RegisterClipboardFormatW.restype = wintypes.UINT
        self._user32.GetClipboardData.argtypes = [wintypes.UINT]
        self._user32.GetClipboardData.restype = wintypes.HANDLE
        self._user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        self._user32.SetClipboardData.restype = wintypes.HANDLE

        self._kernel32.GlobalSize.argtypes = [wintypes.HANDLE]
        self._kernel32.GlobalSize.restype = ctypes.c_size_t
        self._kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
        self._kernel32.GlobalLock.restype = wintypes.LPVOID
        self._kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
        self._kernel32.GlobalUnlock.restype = wintypes.BOOL
        self._kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        self._kernel32.GlobalAlloc.restype = wintypes.HANDLE
        self._kernel32.GlobalFree.argtypes = [wintypes.HANDLE]
        self._kernel32.GlobalFree.restype = wintypes.HANDLE

    def open(self) -> bool:
        return bool(self._user32.OpenClipboard(None))

    def close(self) -> None:
        self._user32.CloseClipboard()

    def empty(self) -> bool:
        return bool(self._user32.EmptyClipboard())

    def enum_formats(self) -> list[int]:
        formats: list[int] = []
        fmt = 0
        while True:
            fmt = int(self._user32.EnumClipboardFormats(fmt) or 0)
            if not fmt:
                break
            formats.append(fmt)
        return formats

    def register_format(self, name: str) -> int:
        if name not in self._registered:
            self._registered[name] = int(
                self._user32.RegisterClipboardFormatW(name) or 0
            )
        return self._registered[name]

    def get_bytes(self, fmt: int) -> Optional[bytes]:
        handle = self._user32.GetClipboardData(fmt)
        if not handle:
            return None
        size = int(self._kernel32.GlobalSize(handle) or 0)
        if size <= 0:
            return None
        pointer = self._kernel32.GlobalLock(handle)
        if not pointer:
            return None
        try:
            return ctypes.string_at(pointer, size)
        finally:
            self._kernel32.GlobalUnlock(handle)

    def set_bytes(self, fmt: int, data: bytes) -> bool:
        if not data:
            return False
        handle = self._kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            return False
        pointer = self._kernel32.GlobalLock(handle)
        if not pointer:
            self._kernel32.GlobalFree(handle)
            return False
        try:
            ctypes.memmove(pointer, data, len(data))
        finally:
            self._kernel32.GlobalUnlock(handle)
        if not self._user32.SetClipboardData(fmt, handle):
            self._kernel32.GlobalFree(handle)
            return False
        return True


_API: Optional[WindowsClipboardApi] = None


def _api() -> WindowsClipboardApi:
    global _API
    if _API is None:
        _API = WindowsClipboardApi()
    return _API


def _open(api: ClipboardApi) -> bool:
    """OpenClipboard с retry 3×50 мс; True — буфер открыт."""
    for attempt in range(OPEN_ATTEMPTS):
        if api.open():
            return True
        if attempt + 1 < OPEN_ATTEMPTS:
            logger.debug("clipboard_open_retry attempt=%d", attempt + 1)
            time.sleep(OPEN_DELAY_S)
    return False


def _supported_formats(api: ClipboardApi) -> set[int]:
    supported = set(SUPPORTED_STATIC_FORMATS)
    for name in (HTML_FORMAT_NAME, RTF_FORMAT_NAME):
        try:
            fmt = int(api.register_format(name) or 0)
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "clipboard_format_register_failed name=%s error=%s",
                name,
                type(exc).__name__,
            )
            continue
        if fmt:
            supported.add(fmt)
    return supported


def snapshot_all() -> ClipboardSnapshot:
    """Снять все поддержанные форматы; ошибка доступа — `InjectionError`."""
    api = _api()
    if not _open(api):
        raise InjectionError(
            detail="clipboard_busy",
            user_message="Буфер обмена занят. Попробуйте повторить диктовку.",
        )
    try:
        supported = _supported_formats(api)
        formats: dict[int, bytes] = {}
        for fmt in api.enum_formats():
            if fmt not in supported:
                logger.debug("clipboard_format_skipped format=%d", fmt)
                continue
            try:
                data = api.get_bytes(fmt)
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "clipboard_format_failed format=%d error=%s",
                    fmt,
                    type(exc).__name__,
                )
                continue
            if not data:
                logger.debug("clipboard_format_empty format=%d", fmt)
                continue
            formats[fmt] = data
        logger.debug(
            "clipboard_snapshot formats=%d bytes=%d",
            len(formats),
            sum(len(value) for value in formats.values()),
        )
        return ClipboardSnapshot(formats)
    except InjectionError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise InjectionError(
            detail=f"clipboard_snapshot_failed type={type(exc).__name__}",
            user_message="Не удалось прочитать буфер обмена.",
        ) from exc
    finally:
        try:
            api.close()
        except Exception:  # pragma: no cover
            pass


def clear() -> None:
    """Очистить буфер best-effort; ошибки не поднимаются."""
    api = _api()
    if not _open(api):
        logger.warning("clipboard_clear_failed reason=busy")
        return
    try:
        api.empty()
    except Exception as exc:  # noqa: BLE001
        logger.warning("clipboard_clear_failed error=%s", type(exc).__name__)
    finally:
        try:
            api.close()
        except Exception:  # pragma: no cover
            pass


def restore(value) -> None:
    """Вернуть снимок буфера; текстовая строка поддерживается для совместимости."""
    if value is None:
        return
    if isinstance(value, str):
        _restore_text(value)
        return
    if not isinstance(value, ClipboardSnapshot):
        logger.warning(
            "clipboard_restore_unsupported type=%s", type(value).__name__
        )
        return
    if not value.formats:
        clear()
        return

    api = _api()
    if not _open(api):
        logger.warning("clipboard_restore_failed reason=busy")
        clear()
        return
    try:
        supported = _supported_formats(api)
        api.empty()
        restored = 0
        for fmt, data in value.formats.items():
            if fmt not in supported:
                logger.debug("clipboard_restore_format_skipped format=%d", fmt)
                continue
            try:
                if api.set_bytes(fmt, data):
                    restored += 1
                else:
                    logger.warning("clipboard_restore_format_failed format=%d", fmt)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "clipboard_restore_format_failed format=%d error=%s",
                    fmt,
                    type(exc).__name__,
                )
        if restored == 0:
            logger.warning("clipboard_restore_empty")
            try:
                api.empty()
            except Exception:  # pragma: no cover
                pass
        logger.debug("clipboard_restored formats=%d", restored)
    except Exception as exc:  # noqa: BLE001
        logger.warning("clipboard_restore_failed error=%s", type(exc).__name__)
        try:
            api.empty()
        except Exception:  # pragma: no cover
            pass
    finally:
        try:
            api.close()
        except Exception:  # pragma: no cover
            pass


def _restore_text(value: str) -> None:
    """Текстовая совместимость: вернуть строку через pyperclip."""
    try:
        _backend().copy(value)
    except Exception as exc:  # noqa: BLE001
        logger.warning("clipboard_restore_failed error=%s", type(exc).__name__)


# ---------------------------------------------------------------------- #
# Текстовый API (совместимость orchestrator и старых тестов)
# ---------------------------------------------------------------------- #


def _backend():
    """Импортировать pyperclip только в момент обращения к буферу."""
    import pyperclip

    return pyperclip


def snapshot() -> Optional[str]:
    """Прочитать текущий текст буфера; None — прочитать не удалось."""
    try:
        value = _backend().paste()
    except Exception as exc:  # noqa: BLE001 — буфер может быть занят/недоступен
        logger.debug("clipboard_snapshot_failed error=%s", type(exc).__name__)
        return None
    return value if isinstance(value, str) else None


def copy(text: str) -> None:
    """Положить текст в буфер обмена; ошибка — `InjectionError`."""
    if not isinstance(text, str):
        raise InjectionError(detail="clipboard_copy_non_text")
    try:
        _backend().copy(text)
    except Exception as exc:  # noqa: BLE001
        raise InjectionError(
            detail=f"clipboard_copy_failed type={type(exc).__name__}",
            user_message="Не удалось скопировать текст в буфер обмена.",
        ) from exc


class Clipboard:
    """Обёртка для orchestrator: полный снимок, текст и очистка."""

    def snapshot(self) -> ClipboardSnapshot:
        return snapshot_all()

    def copy(self, text: str) -> None:
        copy(text)

    def restore(self, value) -> None:
        restore(value)

    def clear(self) -> None:
        clear()
