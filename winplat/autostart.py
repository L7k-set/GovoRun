"""Автозапуск GovoRun: один фасад над HKCU\\Run и Startup-ярлыком.

Только API: приложение не включает автозапуск само. Единственный `LaunchSpec`
описывает команду запуска; режим (`dev`/`portable`/`installed`) выбирает, какой
канал основной. Остальные правила — миграция, устранение дубля, отказ от чужих
записей — написаны один раз и работают одинаково для настроек, мастера и sync.

Реестр трогается через `winreg` (импорт ленивый), ошибки не роняют запуск:
`is_enabled`/`set_enabled` возвращают факт успеха, `sync` пишет INFO.
"""
from __future__ import annotations

import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from core.paths import PRODUCT_NAME, app_dir, portable_mode
from winplat import launch, shortcuts

logger = logging.getLogger(__name__)

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = PRODUCT_NAME
AUTOSTART_FLAG = launch.AUTOSTART_FLAG
APP_SCRIPT = launch.APP_SCRIPT
PYTHONW = launch.PYTHONW

_MODE_DEV = "dev"
_MODE_PORTABLE = "portable"
_MODE_INSTALLED = "installed"


@dataclass(frozen=True)
class _ChannelState:
    present: bool = False
    command: str | None = None
    exact: bool = False
    related: bool = False
    error: bool = False


def _winreg():
    import winreg

    return winreg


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


def _spec() -> launch.LaunchSpec:
    return launch.spec_for(interpreter=_interpreter(), app_root=app_dir())


def current_command() -> str:
    """Команда автозапуска для текущего режима: frozen или dev."""
    return _spec().run_command()


def _close(winreg, key) -> None:
    try:
        winreg.CloseKey(key)
    except Exception as exc:  # noqa: BLE001 — закрытие best-effort
        logger.debug("autostart_close_failed error=%s", type(exc).__name__)


def _open(winreg, access: int, create: bool = False):
    try:
        return winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, access
        )
    except FileNotFoundError:
        if not create:
            raise
        return winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, RUN_KEY, 0, access
        )


def _read_value_checked() -> tuple[Optional[str], bool]:
    """Сырое значение Run и флаг недоступности реестра."""
    winreg = _winreg()
    try:
        key = _open(winreg, winreg.KEY_QUERY_VALUE)
    except FileNotFoundError:
        return None, False
    except OSError as exc:
        logger.debug("autostart_read_failed error=%s", type(exc).__name__)
        return None, True
    try:
        value, _kind = winreg.QueryValueEx(key, VALUE_NAME)
    except FileNotFoundError:
        return None, False
    except OSError as exc:
        logger.debug("autostart_read_failed error=%s", type(exc).__name__)
        return None, True
    finally:
        _close(winreg, key)
    if not isinstance(value, str) or not value.strip():
        return None, False
    return value, False


def _read_value() -> Optional[str]:
    value, _error = _read_value_checked()
    return value


def _write(command: str) -> None:
    winreg = _winreg()
    key = _open(winreg, winreg.KEY_SET_VALUE, create=True)
    try:
        winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, command)
    finally:
        _close(winreg, key)


def _delete() -> bool:
    """Удалить запись; True — значение было и удалено.

    OSError (нет доступа) пробрасывается: вызывающий решает, это сбой или
    best-effort. Отсутствие ключа/значения — не ошибка.
    """
    winreg = _winreg()
    try:
        key = _open(winreg, winreg.KEY_SET_VALUE)
    except FileNotFoundError:
        return False
    try:
        try:
            winreg.DeleteValue(key, VALUE_NAME)
        except FileNotFoundError:
            return False
        return True
    finally:
        _close(winreg, key)


def stored_command() -> Optional[str]:
    """Команда, записанная в Run (для настроек и диагностики)."""
    return _read_value()


def _frozen() -> bool:
    return getattr(sys, "frozen", False)


def _mode() -> str:
    """Dev не делает автоматических записей; frozen — portable или installed."""
    if not _frozen():
        return _MODE_DEV
    return _MODE_PORTABLE if portable_mode() else _MODE_INSTALLED


def _primary(mode: str) -> str:
    return "startup" if mode == _MODE_PORTABLE else "run"


def _run_state(spec: launch.LaunchSpec) -> _ChannelState:
    value, error = _read_value_checked()
    return _ChannelState(
        present=value is not None,
        command=value,
        exact=spec.matches(value),
        related=value is not None and launch.looks_like(value),
        error=error,
    )


def _lnk_state(spec: launch.LaunchSpec) -> _ChannelState:
    try:
        present = shortcuts.is_startup_enabled()
    except OSError as exc:
        logger.debug("autostart_startup_read_failed error=%s", type(exc).__name__)
        return _ChannelState(error=True)
    if not present:
        return _ChannelState()
    try:
        read = shortcuts.read_spec(shortcuts.startup_path())
    except Exception as exc:  # noqa: BLE001 — PowerShell/COM best-effort
        logger.debug("autostart_startup_read_failed error=%s", type(exc).__name__)
        return _ChannelState(present=True, error=True)
    if read is None:
        return _ChannelState(present=True, error=True)
    command = read.run_command()
    return _ChannelState(
        present=True,
        command=command,
        exact=spec.matches(command),
        related=launch.looks_like(command),
    )


def _foreign(state: _ChannelState) -> bool:
    """Канал заведомо занят чужой записью: перезаписывать её нельзя."""
    return not state.error and state.present and not (state.related or state.exact)


def _write_run(spec: launch.LaunchSpec, state: _ChannelState) -> bool:
    if _foreign(state):
        logger.warning("autostart_foreign_run_skip")
        return False
    try:
        _write(spec.run_command())
    except OSError as exc:
        logger.warning("autostart_write_failed error=%s", type(exc).__name__)
        return False
    return True


def _write_startup(spec: launch.LaunchSpec, state: _ChannelState) -> bool:
    if _foreign(state):
        logger.warning("autostart_foreign_startup_skip")
        return False
    try:
        return bool(shortcuts.set_startup(True))
    except Exception as exc:  # noqa: BLE001 — PowerShell best-effort
        logger.warning("autostart_startup_write_failed error=%s", type(exc).__name__)
        return False


def _clear_run(state: _ChannelState) -> bool:
    if not state.error and not (state.present and state.related):
        if state.present:
            logger.warning("autostart_foreign_run_skip")
        return True
    try:
        return _delete()
    except OSError as exc:
        logger.warning("autostart_disable_failed error=%s", type(exc).__name__)
        return False


def _clear_startup(state: _ChannelState) -> bool:
    if not state.error and not (state.present and state.related):
        if state.present:
            logger.warning("autostart_foreign_startup_skip")
        return True
    try:
        return bool(shortcuts.set_startup(False))
    except Exception as exc:  # noqa: BLE001 — PowerShell best-effort
        logger.warning("autostart_startup_disable_failed error=%s", type(exc).__name__)
        return False


def is_enabled() -> bool:
    """Включён ли автозапуск: только наш Run/Startup, не чужой."""
    spec = _spec()
    run = _run_state(spec)
    if run.exact or run.related:
        return True
    startup = _lnk_state(spec)
    if startup.exact or startup.related:
        return True
    # Нечитаемый, но существующий ярлык нельзя уверенно назвать чужим.
    return bool(startup.present and startup.error)


def set_enabled(enabled: bool) -> bool:
    """Включить/выключить автозапуск во всех каналах, без дублей.

    Явное действие пользователя работает и в dev-режиме; только `sync()`
    воздерживается от автоматических записей при запуске из исходников.
    """
    spec = _spec()
    mode = _mode()
    primary = _primary(mode)
    run = _run_state(spec)
    startup = _lnk_state(spec)

    if enabled:
        primary_state = run if primary == "run" else startup
        if _foreign(primary_state):
            logger.warning(
                "autostart_foreign_run_skip"
                if primary == "run"
                else "autostart_foreign_startup_skip"
            )
            return False
        ok = (
            _write_run(spec, run)
            if primary == "run"
            else _write_startup(spec, startup)
        )
        # Второй канал убираем только если он наш; чужую запись не трогаем.
        other_ok = (
            _clear_startup(startup) if primary == "run" else _clear_run(run)
        )
        logger.info("autostart_enabled mode=%s", mode)
        return bool(ok and other_ok)

    ok = _clear_run(run) and _clear_startup(startup)
    logger.info("autostart_disabled mode=%s removed=%s", mode, ok)
    return bool(ok)


def sync() -> None:
    """Сверить каналы с текущим путём и режимом запуска.

    Dev: только чтение и лог. Portable: убрать Run, обновить свой Startup-ярлык.
    Installed: перенести унаследованный ярлык в Run и убрать дубль; чужой Run
    не перезаписывается. Все изменения — с INFO, чтобы не менять систему молча.
    """
    spec = _spec()
    mode = _mode()
    run = _run_state(spec)
    startup = _lnk_state(spec)

    if mode == _MODE_DEV:
        if run.related or startup.related:
            logger.info(
                "autostart_dev_untouched run=%s startup=%s",
                run.related,
                startup.related,
            )
        else:
            logger.debug("autostart_absent")
        return

    if mode == _MODE_PORTABLE:
        if run.related:
            try:
                removed = _delete()
            except OSError as exc:
                logger.warning(
                    "autostart_remove_failed error=%s", type(exc).__name__
                )
            else:
                if removed:
                    logger.info("autostart_removed reason=portable")
        elif run.present:
            logger.warning("autostart_foreign_run_skip")
        try:
            shortcuts.sync_startup()
        except Exception as exc:  # noqa: BLE001 — portable startup best-effort
            logger.warning(
                "portable_startup_sync_failed error=%s", type(exc).__name__
            )
        if not run.related and not run.present:
            logger.debug("autostart_absent")
        return

    # installed: основной канал — Run, второй — унаследованный Startup-ярлык.
    if run.error or startup.error:
        logger.warning("autostart_channel_unavailable")
    if _foreign(run):
        logger.warning("autostart_foreign_run_skip")
        return
    if startup.related:
        if run.related:
            if not run.exact and _write_run(spec, run):
                logger.info("autostart_repaired")
            _clear_startup(startup)
        elif _write_run(spec, run):
            _clear_startup(startup)
            logger.info("autostart_migrated")
        return
    if run.exact:
        logger.info("autostart_current")
        if startup.present:
            logger.warning("autostart_foreign_startup_skip")
        return
    if run.related:
        if _write_run(spec, run):
            logger.info("autostart_repaired")
        return
    if not run.present and not startup.present:
        logger.debug("autostart_absent")
