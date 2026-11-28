"""Один экземпляр GovoRun через именованный мьютекс Windows."""
from __future__ import annotations

import ctypes
import logging
from ctypes import wintypes

logger = logging.getLogger(__name__)

MUTEX_NAME = "Local\\GovoRun"
ERROR_ALREADY_EXISTS = 183


class SingleInstance:
    """Держит handle мьютекса до выхода приложения."""

    def __init__(self) -> None:
        self._handle: wintypes.HANDLE | None = None
        self.already_running = False

    def acquire(self) -> bool:
        """Вернуть False, если такой экземпляр уже запущен."""
        if self._handle is not None:
            return True

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            raise ctypes.WinError()

        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            self.already_running = True
            logger.info("mutex_already_held")
            return False

        self._handle = handle
        logger.info("mutex_acquired")
        return True

    def release(self) -> None:
        """Освободить мьютекс; безопасен при повторном вызове."""
        if self._handle is None:
            return
        ctypes.windll.kernel32.CloseHandle(self._handle)
        self._handle = None
        logger.info("mutex_released")
