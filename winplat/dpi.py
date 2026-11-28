"""DPI-awareness процесса (T-5.5): Per-Monitor V2 с fallback-ами.

Порядок: `SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2)` →
`SetProcessDpiAwareness(PROCESS_PER_MONITOR_DPI_AWARE)` → `SetProcessDPIAware()`.
Вызывается до создания трея (pystray рисует иконку по DPI процесса).
Идемпотентно: после успеха повторные вызовы ничего не делают. Ошибки — DEBUG.
"""
from __future__ import annotations

import ctypes
import logging
from typing import Optional, Protocol

logger = logging.getLogger(__name__)

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
PROCESS_PER_MONITOR_DPI_AWARE = 2


class DpiApi(Protocol):
    """Минимум WinAPI для DPI; подменяется в тестах."""

    def set_context(self) -> bool:
        ...

    def set_awareness(self) -> bool:
        ...

    def set_legacy(self) -> bool:
        ...


class WindowsDpiApi:
    """Реальные вызовы WinAPI; создаётся лениво."""

    def __init__(self) -> None:
        self._set_context = None
        self._set_awareness = None
        self._set_legacy = None
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
        except OSError as exc:  # pragma: no cover — user32 есть на Windows
            logger.debug("dpi_user32_unavailable error=%s", type(exc).__name__)
            return
        legacy = getattr(user32, "SetProcessDPIAware", None)
        if legacy is not None:
            legacy.argtypes = []
            legacy.restype = ctypes.c_bool
            self._set_legacy = legacy
        context = getattr(user32, "SetProcessDpiAwarenessContext", None)
        if context is not None:
            context.argtypes = [ctypes.c_void_p]
            context.restype = ctypes.c_bool
            self._set_context = context
        try:
            shcore = ctypes.WinDLL("shcore", use_last_error=True)
        except OSError as exc:
            logger.debug("dpi_shcore_unavailable error=%s", type(exc).__name__)
            shcore = None
        if shcore is not None:
            awareness = getattr(shcore, "SetProcessDpiAwareness", None)
            if awareness is not None:
                awareness.argtypes = [ctypes.c_int]
                awareness.restype = ctypes.c_int
                self._set_awareness = awareness

    def set_context(self) -> bool:
        if self._set_context is None:
            return False
        value = ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
        return bool(self._set_context(value))

    def set_awareness(self) -> bool:
        if self._set_awareness is None:
            return False
        return int(self._set_awareness(PROCESS_PER_MONITOR_DPI_AWARE)) == 0

    def set_legacy(self) -> bool:
        if self._set_legacy is None:
            return False
        return bool(self._set_legacy())


_API: Optional[WindowsDpiApi] = None
_APPLIED = False


def _api() -> Optional[WindowsDpiApi]:
    global _API
    if _API is None:
        try:
            _API = WindowsDpiApi()
        except Exception as exc:  # noqa: BLE001 — DPI не обязателен
            logger.debug("dpi_api_failed error=%s", type(exc).__name__)
            return None
    return _API


def set_per_monitor_v2(api: Optional[DpiApi] = None) -> bool:
    """Включить DPI-awareness; True — режим применён (в т.ч. повторно)."""
    global _APPLIED
    if _APPLIED:
        return True
    provider = api if api is not None else _api()
    if provider is None:
        return False

    steps = (
        ("context", provider.set_context),
        ("awareness", provider.set_awareness),
        ("legacy", provider.set_legacy),
    )
    for name, step in steps:
        try:
            if bool(step()):
                _APPLIED = True
                logger.debug("dpi_awareness_set step=%s", name)
                return True
        except Exception as exc:  # noqa: BLE001 — пробуем следующий способ
            logger.debug(
                "dpi_step_failed step=%s error=%s", name, type(exc).__name__
            )
    logger.debug("dpi_awareness_unavailable")
    return False
