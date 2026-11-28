"""Проверка Windows Clipboard History / Cloud Clipboard (EC-09, T-4.9).

Только чтение реестра `HKCU\\Software\\Microsoft\\Clipboard`. Настройки не
меняются; содержимое буфера обмена не читается и не логируется. При отсутствии
значения или любой ошибке возвращается `None` (unknown) — без исключения.
"""
from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger(__name__)

REGISTRY_PATH = r"Software\Microsoft\Clipboard"
HISTORY_VALUES = ("EnableClipboardHistory",)
CLOUD_VALUES = ("CloudClipboardAutomaticUpload", "CloudClipboardEnabled")


def _read_dword(names: tuple[str, ...]) -> Optional[bool]:
    """True/False по всем найденным значениям; unknown — если нет или ошибка."""
    try:
        import winreg  # только на Windows; импорт ленивый
    except ImportError:
        return None

    key = None
    found: list[Optional[bool]] = []
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, REGISTRY_PATH)
        for name in names:
            try:
                value, _value_type = winreg.QueryValueEx(key, name)
            except FileNotFoundError:
                continue
            if isinstance(value, (bool, int)):
                found.append(bool(value))
            else:
                # Неожиданный тип — не догадываемся о состоянии.
                found.append(None)
    except Exception as exc:  # noqa: BLE001 — реестр может быть недоступен
        logger.debug("clipboard_registry_unavailable error=%s", type(exc).__name__)
        return None
    finally:
        if key is not None:
            close = getattr(key, "Close", None)
            if callable(close):
                close()

    if any(item is True for item in found):
        return True
    if found and all(item is False for item in found):
        return False
    return None


def is_history_enabled() -> Optional[bool]:
    """True/False — история буфера включена/выключена; None — неизвестно."""
    return _read_dword(HISTORY_VALUES)


def is_cloud_upload_enabled() -> Optional[bool]:
    """True/False — облачная выгрузка включена/выключена; None — неизвестно."""
    return _read_dword(CLOUD_VALUES)
