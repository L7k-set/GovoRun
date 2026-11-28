"""Локальный сигнал завершения запущенного GovoRun.

Установщик вызывает ``GovoRun.exe --quit``. Запущенный экземпляр слушает
именованное событие и завершает работу, не требуя taskkill или PowerShell.
"""
from __future__ import annotations

import ctypes
import logging
import threading
from ctypes import wintypes
from typing import Callable

logger = logging.getLogger(__name__)

QUIT_EVENT_NAME = r"Local\GovoRunQuit"
EVENT_MODIFY_STATE = 0x0002
SYNCHRONIZE = 0x00100000
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x00000102
INFINITE = 0xFFFFFFFF


def _kernel32():
    return ctypes.windll.kernel32


def request_quit() -> bool:
    """Разбудить запущенный экземпляр; False — слушателя нет."""
    kernel32 = _kernel32()
    open_event = kernel32.OpenEventW
    open_event.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    open_event.restype = wintypes.HANDLE
    handle = open_event(EVENT_MODIFY_STATE, False, QUIT_EVENT_NAME)
    if not handle:
        logger.debug("quit_signal_absent")
        return False
    try:
        if not kernel32.SetEvent(handle):
            logger.warning("quit_signal_failed error=SetEvent")
            return False
        logger.info("quit_signal_sent")
        return True
    finally:
        kernel32.CloseHandle(handle)


class QuitListener:
    """Слушает именованное событие и вызывает callback ровно один раз."""

    def __init__(self) -> None:
        self._handle: int | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._callback: Callable[[], None] | None = None

    def start(self, callback: Callable[[], None]) -> None:
        if self._thread is not None:
            return
        kernel32 = _kernel32()
        create_event = kernel32.CreateEventW
        create_event.argtypes = [
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        create_event.restype = wintypes.HANDLE
        handle = create_event(None, True, False, QUIT_EVENT_NAME)
        if not handle:
            raise ctypes.WinError()
        self._handle = handle
        self._callback = callback
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._wait,
            name="govorun-quit-listener",
            daemon=True,
        )
        self._thread.start()
        logger.info("quit_listener_started")

    def _wait(self) -> None:
        kernel32 = _kernel32()
        wait = kernel32.WaitForSingleObject
        wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        wait.restype = wintypes.DWORD
        while not self._stop.is_set():
            result = wait(self._handle, 250)
            if result == WAIT_OBJECT_0:
                if self._stop.is_set():
                    return
                kernel32.ResetEvent(self._handle)
                callback = self._callback
                if callback is not None:
                    try:
                        callback()
                    except Exception as exc:  # noqa: BLE001 — сигнал не должен ронять поток
                        logger.warning(
                            "quit_signal_callback_failed error=%s",
                            type(exc).__name__,
                        )
                return
            if result == WAIT_TIMEOUT:
                continue

    def stop(self) -> None:
        self._stop.set()
        handle = self._handle
        if handle:
            try:
                _kernel32().SetEvent(handle)
            except Exception as exc:  # noqa: BLE001 — best-effort
                logger.debug("quit_signal_stop_failed error=%s", type(exc).__name__)
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        if handle:
            _kernel32().CloseHandle(handle)
        self._handle = None
        self._thread = None
        self._callback = None
        logger.info("quit_listener_stopped")
