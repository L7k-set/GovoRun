"""Локальный отчёт для поддержки: без сети, без истории и без текста диктовок.

В архив попадают только обезличенные сведения: версия, конфиг с заменёнными
путями на «—», список устройств, последние строки лога и тип/версия среды.
Никаких сетевых вызовов и чтения history.jsonl здесь нет.
"""
from __future__ import annotations

import json
import logging
import platform
import re
import sys
from collections import deque
from pathlib import Path
from typing import Any, Iterable
from zipfile import ZIP_DEFLATED, ZipFile

from core import paths

logger = logging.getLogger(__name__)

MAX_LOG_LINES = 200
REDACTED = "—"
_SENSITIVE_KEYS = {"dictionary_path", "path", "device", "device_hostapi"}
_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\|[/\\]|~[/\\])")
_TEXT_PREFIXES = ("text:", "transcript:", "dictation:")


class SupportReportError(OSError):
    """Ошибка локальной записи; сообщение не содержит путей и текста."""

    def __init__(self) -> None:
        super().__init__("support report write failed")


def _is_sensitive_key(key: Any) -> bool:
    text = str(key).casefold()
    return text in _SENSITIVE_KEYS or text.endswith("_path")


def _redact(value: Any) -> Any:
    """Рекурсивно заменить пути и чувствительные поля на «—»."""
    if isinstance(value, str):
        return REDACTED if _PATH_RE.search(value) else value
    if isinstance(value, Path):
        return REDACTED
    if isinstance(value, dict):
        return {
            str(key): REDACTED if _is_sensitive_key(key) else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_redact(item) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return REDACTED


def _clean_line(line: str) -> str:
    """Убрать путь или строку с распознанным текстом; оставить тип ошибки."""
    stripped = str(line).strip()
    if not stripped:
        return ""
    lowered = stripped.casefold()
    if any(lowered.startswith(prefix) for prefix in _TEXT_PREFIXES):
        return ""
    if "history.jsonl" in lowered or "text:" in lowered:
        return ""
    return REDACTED if _PATH_RE.search(stripped) else stripped


def _log_lines(log_tail: Any, limit: int = MAX_LOG_LINES) -> list[str]:
    """Не более `limit` последних строк; history.jsonl не читается."""
    if log_tail is None:
        return []
    if isinstance(log_tail, Path):
        try:
            raw = log_tail.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            logger.warning("support_log_read_failed error=%s", type(exc).__name__)
            return []
    elif isinstance(log_tail, str):
        raw = log_tail.splitlines()
    elif isinstance(log_tail, Iterable):
        try:
            raw = [str(item) for item in log_tail]
        except (TypeError, ValueError) as exc:
            logger.warning("support_log_shape_failed error=%s", type(exc).__name__)
            return []
    else:
        logger.warning("support_log_shape_failed error=%s", type(log_tail).__name__)
        return []
    tail = deque((_clean_line(item) for item in raw[-limit:]), maxlen=limit)
    return [item for item in tail if item]


def _device_lines(device_lines: Any) -> list[str]:
    """Только имена/типы устройств; любые пути заменяются на «—»."""
    if device_lines is None:
        return []
    if isinstance(device_lines, (str, Path)):
        items: Iterable[Any] = [device_lines]
    elif isinstance(device_lines, Iterable):
        items = device_lines
    else:
        return [type(device_lines).__name__]
    result: list[str] = []
    for item in items:
        if isinstance(item, BaseException):
            result.append(type(item).__name__)
            continue
        cleaned = _clean_line(str(item))
        if cleaned:
            result.append(cleaned)
    return result


def log_tail_from_dir(log_dir: Path | None = None, limit: int = MAX_LOG_LINES) -> str:
    """Прочитать последние строки самого свежего *.log; только локальный диск."""
    directory = Path(log_dir) if log_dir is not None else paths.log_dir()
    try:
        logs = sorted(
            (item for item in directory.glob("*.log") if item.is_file()),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
    except OSError as exc:
        logger.warning("support_log_dir_failed error=%s", type(exc).__name__)
        return ""
    if not logs:
        return ""
    try:
        lines = logs[0].read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        logger.warning("support_log_read_failed error=%s", type(exc).__name__)
        return ""
    return "\n".join(lines[-limit:]) + ("\n" if lines else "")


def _env_text(version: Any) -> str:
    """Сведения о среде без путей и без значений переменных окружения."""
    rows = (
        ("version", str(version)),
        ("os", platform.system()),
        ("arch", platform.machine()),
        ("python", platform.python_version()),
        ("frozen", str(bool(getattr(sys, "frozen", False))).lower()),
        ("portable", str(bool(paths.portable_mode())).lower()),
    )
    return "".join(f"{key}={_redact(value)}\n" for key, value in rows)


def build_support_report(
    dest: Path,
    *,
    version: Any,
    config: Any,
    device_lines: Any,
    log_tail: Any,
) -> Path:
    """Собрать ZIP-отчёт и вернуть путь к нему. Сеть не используется."""
    target = Path(dest)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            config_text = json.dumps(
                _redact(config), ensure_ascii=False, indent=2, sort_keys=True
            )
        except (TypeError, ValueError) as exc:
            logger.warning("support_config_serialize_failed error=%s", type(exc).__name__)
            config_text = json.dumps({"error": type(exc).__name__}, ensure_ascii=False)
        devices_text = "".join(f"{line}\n" for line in _device_lines(device_lines))
        log_text = "".join(f"{line}\n" for line in _log_lines(log_tail))
        with ZipFile(target, "w", ZIP_DEFLATED) as archive:
            archive.writestr("version.txt", f"{_redact(str(version))}\n")
            archive.writestr("config.sanitized.json", config_text + "\n")
            archive.writestr("devices.txt", devices_text)
            archive.writestr("log_tail.txt", log_text)
            archive.writestr("env.txt", _env_text(version))
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("support_report_write_failed error=%s", type(exc).__name__)
        raise SupportReportError() from None
    return target
