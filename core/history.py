"""Opt-in JSONL-журнал последних диктовок.

Текст диктовок никогда не попадает в логи: как в файл журнала, так и в
`app.log` пишутся только служебные счётчики без содержимого.
"""
from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core import paths

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HistoryEntry:
    """Одна запись журнала: ISO-время, текст и опциональное имя приложения."""

    timestamp: str
    text: str
    app: str | None = None


def history_path() -> Path:
    """Файл журнала в каталоге данных GovoRun (portable — рядом с exe)."""
    return paths.history_path()


def _history_settings(settings: Any) -> Any:
    if isinstance(settings, Mapping):
        section = settings.get("history")
    else:
        section = getattr(settings, "history", None)
    return section if section is not None else {}


def _value(section: Any, key: str, default: Any) -> Any:
    if isinstance(section, Mapping):
        value = section.get(key, default)
    else:
        value = getattr(section, key, default)
    return default if value is None else value


def _int_value(section: Any, key: str, default: int) -> int:
    value = _value(section, key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _read_items(path: Path) -> list[tuple[datetime | None, str, HistoryEntry | None]]:
    """Прочитать строки: битые строки сохраняются как есть, но не читаются."""
    items: list[tuple[datetime | None, str, HistoryEntry | None]] = []
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.debug("history_read_failed error=%s", type(exc).__name__)
        return items
    for line in content.splitlines():
        raw = line.rstrip("\r\n")
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            items.append((None, raw, None))
            continue
        if not isinstance(data, dict):
            items.append((None, raw, None))
            continue
        text = data.get("text")
        timestamp = _parse_timestamp(data.get("timestamp"))
        if not isinstance(text, str) or timestamp is None:
            items.append((None, raw, None))
            continue
        app = data.get("app")
        entry = HistoryEntry(
            timestamp=data["timestamp"],
            text=text,
            app=app if isinstance(app, str) and app else None,
        )
        items.append((timestamp, raw, entry))
    return items


def _prune(path: Path, max_entries: int, retention_days: int) -> None:
    items = _read_items(path)
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=retention_days)
        if retention_days > 0
        else None
    )
    kept = [
        item
        for item in items
        if cutoff is None or item[0] is None or item[0] >= cutoff
    ]
    if max_entries > 0:
        newest_first: list[tuple[datetime | None, str, HistoryEntry | None]] = []
        valid = 0
        for index in range(len(kept) - 1, -1, -1):
            item = kept[index]
            if item[0] is not None:
                valid += 1
                if valid > max_entries:
                    continue
            newest_first.append(item)
        kept = list(reversed(newest_first))
    if len(kept) == len(items):
        return
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            for _, raw, _ in kept:
                handle.write(raw + "\n")
        os.replace(tmp, path)
    except OSError as exc:
        logger.debug("history_prune_failed error=%s", type(exc).__name__)
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def append(settings: Any, text: str, app: str | None = None) -> bool:
    """Добавить диктовку, если история включена; вернуть факт записи."""
    if not isinstance(text, str) or not text.strip():
        return False
    section = _history_settings(settings)
    if _value(section, "enabled", False) is not True:
        return False

    max_entries = _int_value(section, "max_entries", 50)
    retention_days = _int_value(section, "retention_days", 30)
    record: dict[str, str] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "text": text,
    }
    if isinstance(app, str) and app:
        record["app"] = app

    path = history_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        if max_entries > 0 or retention_days > 0:
            _prune(path, max_entries, retention_days)
    except OSError as exc:
        logger.debug("history_write_failed error=%s", type(exc).__name__)
        return False
    return True


def read(limit: int | None = None) -> list[HistoryEntry]:
    """Вернуть записи в хронологическом порядке; `limit` — последние N."""
    path = history_path()
    if not path.is_file():
        return []
    entries = [item[2] for item in _read_items(path) if item[2] is not None]
    if limit is None:
        return entries
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return []
    return entries[-limit:]


def clear() -> None:
    """Удалить файл журнала, если он существует."""
    try:
        history_path().unlink(missing_ok=True)
    except OSError as exc:
        logger.debug("history_clear_failed error=%s", type(exc).__name__)


def count() -> int:
    """Количество корректных записей; битые строки не учитываются."""
    return len(read())
