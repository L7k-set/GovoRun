"""Гигиена памяти (T-4.10): затирание буферов и сброс ссылок.

Python не позволяет стереть содержимое `str` — `wipe_text()` лишь отпускает
локальную ссылку и возвращает `None`. Главное — не удерживать ссылки и не
писать текст в логи; PCM и bytearray обнуляются на месте. Интеграции в
контроллер/аудио здесь нет — только модули, вызываемые будущими задачами.
"""
from __future__ import annotations

import gc
from typing import Any, Optional


def wipe_array(buf: Any) -> bool:
    """Обнулить изменяемый буфер на месте (numpy/bytearray/memoryview).

    Возвращает True, если затирание удалось; False — для неизменяемых,
    недоступных для записи или неподдерживаемых объектов. Исключений не кидает.
    """
    if buf is None or isinstance(buf, (str, bytes, tuple)):
        return False
    try:
        if isinstance(buf, bytearray):
            buf[:] = bytes(len(buf))
            return True
        if isinstance(buf, memoryview):
            if buf.readonly or not buf.contiguous:
                return False
            buf[:] = bytes(buf.nbytes)
            return True
        # numpy.ndarray и совместимые буферы: без импорта numpy.
        if hasattr(buf, "dtype") and hasattr(buf, "fill") and hasattr(buf, "flags"):
            if not bool(buf.flags.writeable):
                try:
                    buf.flags.writeable = True
                except (ValueError, AttributeError):
                    return False
            buf.fill(0)
            return True
        return False
    except Exception:  # noqa: BLE001 — best-effort, без исключений наружу
        return False


def drop_and_collect(obj: Any = None) -> int:
    """Отпустить локальную ссылку и запустить сборку мусора.

    Не может удалить ссылку владельца: вызывающий должен сам обнулить свои
    поля. Возвращает число собранных объектов `gc.collect()`.
    """
    del obj
    return gc.collect()


def wipe_text(text: Optional[str] = None) -> None:
    """Best-effort «затирание» строки: вернуть None, ссылку не удерживать."""
    del text
    return None
