"""Физические ядра и число потоков STT (T-2.4).

`GetLogicalProcessorInformationEx(RelationProcessorCore)` даёт именно физические
ядра: 8 ядер / 16 потоков — это 8, а не 16. При недоступности WinAPI —
`os.cpu_count()` как консервативный fallback.

Контракт `resolve_threads`: 0/None/битое значение → авто (min(8, ядра)),
явное 1..64 → как задано. Результат всегда ≥ 1, поэтому `giga_core.Engine`
получает конкретное число, а не «0 = его собственный авто».
"""
from __future__ import annotations

import ctypes
import logging
import os
import struct
from ctypes import wintypes
from typing import Any, Optional

logger = logging.getLogger(__name__)

RELATION_PROCESSOR_CORE = 0
MAX_AUTO_THREADS = 8
MIN_THREADS = 1
MAX_THREADS = 64


def _record_count(buffer: bytes) -> int:
    """Посчитать записи RelationProcessorCore в буфере WinAPI."""
    cores = 0
    offset = 0
    total = len(buffer)
    while offset + 8 <= total:
        relationship, size = struct.unpack_from("<II", buffer, offset)
        if size <= 0:  # защита от битого буфера: не зацикливаемся
            break
        if relationship == RELATION_PROCESSOR_CORE:
            cores += 1
        offset += size
    return cores


def _win32_physical_cores() -> int:
    """Физические ядра через GetLogicalProcessorInformationEx; ошибка — OSError."""
    if not hasattr(ctypes, "WinDLL"):
        raise OSError("WinAPI недоступен")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    func = kernel32.GetLogicalProcessorInformationEx
    func.argtypes = [
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
    ]
    func.restype = wintypes.BOOL

    length = wintypes.DWORD(0)
    # Первый вызов — только размер: ожидаем ERROR_INSUFFICIENT_BUFFER.
    func(RELATION_PROCESSOR_CORE, None, ctypes.byref(length))
    if length.value == 0:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_string_buffer(length.value)
    if not func(RELATION_PROCESSOR_CORE, buffer, ctypes.byref(length)):
        raise ctypes.WinError(ctypes.get_last_error())
    cores = _record_count(buffer.raw[: length.value])
    if cores <= 0:
        raise OSError("WinAPI не вернул ни одного физического ядра")
    return cores


def physical_cores() -> int:
    """Число физических ядер; при сбое — `os.cpu_count()` (не меньше 1)."""
    try:
        cores = int(_win32_physical_cores())
        if cores > 0:
            return cores
    except Exception as exc:  # noqa: BLE001 — fallback обязателен
        logger.debug("cpu_physical_fallback error=%s", type(exc).__name__)
    fallback = int(os.cpu_count() or 1)
    logger.debug("cpu_physical_fallback cores=%d", fallback)
    return max(1, fallback)


def auto_threads(cores: Optional[int] = None) -> int:
    """Авто-режим: min(8, физические ядра), но не меньше 1."""
    detected = physical_cores() if cores is None else int(cores)
    return max(MIN_THREADS, min(MAX_AUTO_THREADS, detected))


def resolve_threads(config_value: Any, cores: Optional[int] = None) -> int:
    """Разрешить `stt.threads`: 0/битое → авто, явное 1..64 → как задано."""
    detected = physical_cores() if cores is None else int(cores)
    auto = auto_threads(detected)
    value = config_value
    if isinstance(value, bool):
        resolved, source = auto, "auto"
    elif isinstance(value, int) and MIN_THREADS <= value <= MAX_THREADS:
        resolved, source = value, "explicit"
    else:
        resolved, source = auto, "auto"
    logger.info(
        "stt_threads_resolved threads=%d source=%s physical_cores=%d",
        resolved,
        source,
        detected,
    )
    return resolved
