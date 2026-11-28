"""Минимальные события контроллера. Только команды и метрики, никогда текст."""
from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Event:
    """Базовое событие с монотонной меткой времени."""

    timestamp: float = field(default_factory=time.monotonic, kw_only=True)


@dataclass(frozen=True)
class PttStart(Event):
    """Нажата клавиша push-to-talk."""


@dataclass(frozen=True)
class PttStop(Event):
    """Отпущена клавиша push-to-talk."""


@dataclass(frozen=True)
class Toggle(Event):
    """Переключение записи."""


@dataclass(frozen=True)
class Cancel(Event):
    """Отмена текущей диктовки."""


@dataclass(frozen=True)
class CopyLast(Event):
    """Скопировать текст последнего результата в буфер обмена."""


@dataclass(frozen=True)
class UndoLast(Event):
    """Отменить последнюю вставку в том же окне (Ctrl+Z)."""


@dataclass(frozen=True)
class Quit(Event):
    """Запрос выхода приложения."""


@dataclass(frozen=True)
class SessionFinished(Event):
    """Метрики завершённой сессии; распознанный текст не включается.

    `chars` — только длина итогового текста после strip, чтобы можно было
    оценить сессию по логу, не сохраняя сам текст.
    """

    audio_seconds: float = 0.0
    chunks: int = 0
    decode_seconds: float = 0.0
    chars: int = 0


@dataclass(frozen=True)
class SessionAbort(Event):
    """Прервать текущую сессию без вставки и без SessionFinished.

    Причина — только короткая метка (`lock`, `sleep`, `rdp_disconnect`,
    `secure_desktop`, `logoff`, `session_end`), без текста и путей.
    """

    reason: str


@dataclass(frozen=True)
class SessionRestored(Event):
    """Сессия снова доступна: снять флаг прерывания, запись не начинать."""


@dataclass(frozen=True)
class Shutdown(Event):
    """Завершение Windows/выход из системы: прервать и остановить контроллер."""

    reason: str
