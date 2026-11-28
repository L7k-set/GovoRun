"""Звуковые сигналы через winsound.Beep — без аудиофайлов и блокировок UI.

Ошибки воспроизведения НЕ роняют приложение: пишется debug-лог. Звук старта
вызывается контроллером только после первого аудиоблока, а не в хуке.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Короткие сигналы: start — повышенный, stop — пониженный, error — двойной.
BEEPS: dict[str, tuple[tuple[int, int], ...]] = {
    "start": ((880, 60),),
    "stop": ((660, 60),),
    "error": ((220, 90), (180, 90)),
}


class Sounds:
    """Проигрыватель сигналов. `enabled=False` отключает все звуки."""

    def __init__(self, enabled: bool = True, beep=None) -> None:
        self.enabled = enabled
        self._beep = beep  # инъекция для тестов; по умолчанию winsound.Beep

    def _win_beep(self, frequency: int, duration: int) -> None:
        if self._beep is not None:
            self._beep(frequency, duration)
            return
        try:
            import winsound  # только Windows
        except ImportError:  # pragma: no cover — не-Windows окружение
            logger.debug("winsound_unavailable")
            return
        winsound.Beep(frequency, duration)

    def play(self, name: str) -> None:
        if not self.enabled:
            return
        tones = BEEPS.get(name)
        if not tones:
            return
        try:
            for frequency, duration in tones:
                self._win_beep(frequency, duration)
        except Exception as exc:
            logger.debug("beep_failed name=%s error=%s", name, type(exc).__name__)

    def start(self) -> None:
        self.play("start")

    def stop(self) -> None:
        self.play("stop")

    def error(self) -> None:
        self.play("error")


def sounds_from_config(settings: Any) -> Sounds:
    """Создать Sounds согласно ui.sounds из конфига (по умолчанию включено)."""
    get = settings.get if hasattr(settings, "get") else lambda key, default=None: default
    ui = get("ui", {}) or {}
    enabled = ui.get("sounds", True) if hasattr(ui, "get") else True
    return Sounds(enabled=bool(enabled))
