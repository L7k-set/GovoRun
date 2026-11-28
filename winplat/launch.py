"""Единое описание команды запуска GovoRun.

Одно место для dev/frozen и для всех каналов: HKCU Run, Startup-ярлык и
desktop-ярлык строятся из одного `LaunchSpec`. Никаких Tk/реестра/PowerShell.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

from core.paths import app_dir

AUTOSTART_FLAG = "--autostart"
APP_SCRIPT = "app.py"
PYTHONW = "pythonw.exe"


@dataclass(frozen=True)
class LaunchSpec:
    """Цель, аргументы и рабочая папка запуска."""

    target: Path
    arguments: str
    working_dir: Path

    def run_command(self) -> str:
        """Представление для HKCU Run (кавычки вокруг пути обязательны)."""
        text = f'"{self.target}"'
        if self.arguments:
            text += f" {self.arguments}"
        return text

    def matches(self, command: str | None) -> bool:
        """Точное совпадение с сохранённой командой/spec."""
        if command is None:
            return False
        return normalized(command) == normalized(self.run_command())


def normalized(text: str | None) -> str:
    """Сравнение команд без учёта регистра, лишних пробелов и пустоты."""
    return " ".join((text or "").strip().casefold().split())


def looks_like(text: str | None) -> bool:
    """Команда относится к GovoRun, даже если путь уже устарел.

    Используется только для принятия решения «наш/чужой» перед миграцией
    или удалением. Чужую запись с тем же именем значения трогать нельзя.
    """
    value = normalized(text)
    if normalized(AUTOSTART_FLAG) not in value:
        return False
    return "govorun" in value or normalized(APP_SCRIPT) in value


def _interpreter() -> Path:
    """pythonw рядом с интерпретатором, иначе сам интерпретатор."""
    current = Path(sys.executable)
    candidate = current.with_name(PYTHONW)
    try:
        if candidate.is_file():
            return candidate
    except OSError:  # pragma: no cover — недоступный путь
        pass
    return current


def spec_for(
    *,
    autostart: bool = True,
    interpreter: Path | None = None,
    app_root: Path | None = None,
    frozen: bool | None = None,
    executable: str | None = None,
) -> LaunchSpec:
    """Spec для текущего запуска; параметры нужны тестам и совместимости."""
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    exe = sys.executable if executable is None else executable
    if is_frozen:
        target = Path(exe).resolve()
        arguments = AUTOSTART_FLAG if autostart else ""
    else:
        target = (interpreter or _interpreter()).resolve()
        script = ((app_root or app_dir()) / APP_SCRIPT).resolve()
        arguments = f'"{script}" {AUTOSTART_FLAG}' if autostart else ""
    return LaunchSpec(
        target=target,
        arguments=arguments.strip(),
        working_dir=target.parent,
    )


def current_spec() -> LaunchSpec:
    return spec_for()
