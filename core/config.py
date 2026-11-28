"""JSON-конфиг v1: defaults, загрузка, валидация, миграции, атомарная запись."""
from __future__ import annotations

import copy
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any

from core import paths
from core.errors import ConfigError
from winplat import hotkey_spec

logger = logging.getLogger(__name__)
SUPPORTED_VERSION = 1
_last_hotkey_issues: tuple[hotkey_spec.ResolutionIssue, ...] = ()
_RANGES: dict[tuple[str, ...], tuple[int, int]] = {
    ("hotkeys", "push_to_talk_hold_ms"): (0, 2000),
    ("audio", "max_record_seconds"): (1, 1200),
    ("audio", "vad", "min_speech_ms"): (0, 5000),
    ("audio", "vad", "silence_ms"): (0, 10000),
    ("audio", "vad", "threshold_db"): (-100, 0),
    ("stt", "threads"): (0, 64),
    ("stt", "max_chunk_seconds"): (1, 24),
    ("stt", "unload_after_minutes"): (0, 1440),
    ("injection", "paste_delay_ms"): (0, 5000),
    ("injection", "modifier_wait_ms"): (0, 5000),
    ("history", "max_entries"): (0, 1000),
    ("history", "retention_days"): (0, 3650),
}
_ENUMS: dict[tuple[str, ...], set[str]] = {
    ("text", "clean_fillers"): {"off", "soft", "aggressive"},
    ("stt", "engine"): {"gigaam"},
    ("audio", "vad", "engine"): {"energy"},
    ("injection", "mode"): {"clipboard", "unicode"},
    ("ui", "theme"): {"system", "light", "dark"},
    ("ui", "language"): {"ru"},
    ("logging", "level"): {"DEBUG", "INFO", "WARNING", "ERROR"},
}


def default_config() -> dict:
    """Схема v1 из config.default.json — единственный источник defaults."""
    candidates = [
        paths.default_config_path(),
        Path(__file__).resolve().parent.parent / "config.default.json",
    ]
    for candidate in candidates:
        try:
            with candidate.open(encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                return copy.deepcopy(data)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            logger.warning("default_config_unreadable error=%s", type(exc).__name__)
    raise ConfigError("Не найден шаблон config.default.json.")


def _get(cfg: dict, path: tuple[str, ...]) -> Any:
    node: Any = cfg
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _set(cfg: dict, path: tuple[str, ...], value: Any) -> None:
    node = cfg
    for key in path[:-1]:
        if not isinstance(node.get(key), dict):
            node[key] = {}
        node = node[key]
    node[path[-1]] = value


def _deep_merge(base: dict, overlay: dict) -> dict:
    """Добавить пользовательские поля, не затирая отсутствующие в overlay."""
    result = copy.deepcopy(base)
    for key, value in overlay.items():
        if key not in result:
            continue
        if isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _warn_unknown_keys(data: dict, template: dict, prefix: str = "") -> None:
    """В лог — только имена ключей; неизвестные ключи удаляются из схемы."""
    for key in list(data):
        dotted = f"{prefix}.{key}" if prefix else str(key)
        if key not in template:
            logger.warning("config_unknown_key key=%s", dotted)
            del data[key]
            continue
        value = data[key]
        # Пустой dict в шаблоне (`profiles.overrides`) — пользовательский
        # словарь с динамическими ключами, его элементы не «неизвестные».
        if isinstance(value, dict) and isinstance(template[key], dict) and template[key]:
            _warn_unknown_keys(value, template[key], dotted)


def migrate(cfg: dict, from_version: int) -> dict:
    """Привести схему v1 к полному виду, сохранив пользовательские значения."""
    if not isinstance(cfg, dict):
        raise ConfigError("Ожидался JSON-объект с настройками.")
    if not isinstance(from_version, int) or isinstance(from_version, bool):
        from_version = 0
    if from_version > SUPPORTED_VERSION:
        raise ConfigError(f"unknown config version: {from_version}")

    result = default_config()
    legacy = {
        "push_to_talk": ("hotkeys", "push_to_talk"),
        "toggle": ("hotkeys", "toggle"),
        "quit": ("hotkeys", "quit"),
    }
    if from_version == 0:
        for old_key, new_path in legacy.items():
            if old_key in cfg:
                _set(result, new_path, cfg[old_key])
        if isinstance(cfg.get("clean_fillers"), bool):
            result["text"]["clean_fillers"] = (
                "soft" if cfg["clean_fillers"] else "off"
            )
        if "threads" in cfg:
            result["stt"]["threads"] = cfg["threads"]
    else:
        _warn_unknown_keys(cfg, result)

    merged = _deep_merge(result, cfg)
    for old_key in legacy:
        merged.pop(old_key, None)
    merged.pop("clean_fillers", None)
    merged.pop("threads", None)
    merged["config_version"] = SUPPORTED_VERSION
    return merged


def _repair(cfg: dict, template: dict, prefix: str = "") -> None:
    for key, expected in template.items():
        dotted = f"{prefix}.{key}" if prefix else str(key)
        value = cfg.get(key)
        # It is valid for the user to disable replacements explicitly.
        # The default is a non-empty bundled dictionary, but null/empty must
        # not be silently rewritten back to it.
        if dotted == "text.dictionary_path" and value is None:
            continue
        # Старые конфиги не содержат этот флаг: включаем замены без warning.
        if dotted == "text.dictionary_enabled" and value is None:
            cfg[key] = True
            continue
        if isinstance(expected, dict):
            if not isinstance(value, dict):
                cfg[key] = copy.deepcopy(expected)
                logger.warning("config_key_repaired key=%s", dotted)
                continue
            _repair(value, expected, dotted)
            continue
        valid = (
            (expected is None and value is None)
            or (expected is None and isinstance(value, str))
            or (isinstance(expected, bool) and isinstance(value, bool))
            or (
                isinstance(expected, int)
                and not isinstance(expected, bool)
                and isinstance(value, int)
                and not isinstance(value, bool)
            )
            or (isinstance(expected, str) and isinstance(value, str))
            or (isinstance(expected, list) and isinstance(value, list))
        )
        if not valid:
            cfg[key] = copy.deepcopy(expected)
            logger.warning("config_key_repaired key=%s", dotted)


def _check_constraints(cfg: dict) -> None:
    template = default_config()
    for path, (low, high) in _RANGES.items():
        value = _get(cfg, path)
        if isinstance(value, int) and not isinstance(value, bool):
            if not low <= value <= high:
                _set(cfg, path, _get(template, path))
                logger.warning("config_range_repaired key=%s", ".".join(path))
    for path, allowed in _ENUMS.items():
        value = _get(cfg, path)
        if value not in allowed:
            _set(cfg, path, _get(template, path))
            logger.warning("config_enum_repaired key=%s", ".".join(path))
    _resolve_hotkeys(cfg)

    overrides = cfg["profiles"].get("overrides")
    if not isinstance(overrides, dict):
        cfg["profiles"]["overrides"] = {}
        return
    allowed_fields = {"paste", "capitalize", "trailing_period"}
    for exe, rule in list(overrides.items()):
        if not isinstance(exe, str) or not isinstance(rule, dict):
            del overrides[exe]
            logger.warning("config_profile_repaired")
            continue
        for field in list(rule):
            if field not in allowed_fields:
                del rule[field]
                logger.warning("config_profile_field_dropped field=%s", field)


def last_hotkey_issues() -> tuple[hotkey_spec.ResolutionIssue, ...]:
    """Исправления горячих клавиш последнего validate/load (только память)."""
    return _last_hotkey_issues


def _resolve_hotkeys(cfg: dict) -> None:
    global _last_hotkey_issues
    raw = cfg.get("hotkeys")
    if not isinstance(raw, dict):
        raw = {}
    resolution = hotkey_spec.resolve_config(raw)
    resolved = dict(resolution.bindings)
    for key, value in raw.items():
        if key not in hotkey_spec.ROLES:
            resolved[key] = value
    cfg["hotkeys"] = resolved
    _last_hotkey_issues = resolution.issues
    for issue in resolution.issues:
        logger.warning(
            "config_hotkey_resolved role=%s reason=%s",
            issue.role,
            issue.reason,
        )


def validate(cfg: dict) -> dict:
    """Исправить некорректные значения; неизвестные ключи — только warning."""
    if not isinstance(cfg, dict) or cfg.get("config_version") != SUPPORTED_VERSION:
        raw_version = cfg.get("config_version") if isinstance(cfg, dict) else type(cfg).__name__
        raise ConfigError(f"unsupported config version: {raw_version}")
    _warn_unknown_keys(cfg, default_config())
    _repair(cfg, default_config())
    _check_constraints(cfg)
    return cfg


def save(cfg: dict, path: Path | None = None) -> None:
    """Атомарная запись: .tmp → os.replace; перед записью — .bak."""
    validate(cfg)
    target = Path(path) if path is not None else paths.config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file():
        shutil.copy2(target, target.with_name(target.name + ".bak"))
    tmp = target.with_name(target.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(cfg, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()


def _quarantine(target: Path) -> None:
    try:
        shutil.copy2(target, target.with_name(target.name + ".bad"))
        logger.warning("config_quarantined file=%s", target.name)
    except OSError as exc:
        logger.warning("config_quarantine_failed error=%s", type(exc).__name__)


def _read_json(target: Path) -> dict | None:
    try:
        with target.open(encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        logger.warning("config_read_failed file=%s error=%s", target.name, type(exc).__name__)
        return None
    if not isinstance(data, dict):
        logger.warning("config_shape_invalid file=%s", target.name)
        return None
    return data


def ensure_user_config(path: Path | None = None) -> dict:
    """Создать пользовательский конфиг из шаблона, если его ещё нет."""
    target = Path(path) if path is not None else paths.config_path()
    if target.is_file():
        return load(target)
    cfg = default_config()
    try:
        save(cfg, target)
        logger.info("config_created file=%s", target.name)
    except OSError as exc:
        # Fail soft: при отсутствии прав работаем с defaults в памяти.
        logger.warning("config_write_denied file=%s error=%s", target.name, type(exc).__name__)
    return cfg


def load(path: Path | None = None) -> dict:
    """Прочитать конфиг; битый — карантин + defaults,legacy — миграция."""
    target = Path(path) if path is not None else paths.config_path()
    if not target.is_file():
        return ensure_user_config(target)

    raw = _read_json(target)
    if raw is None:
        _quarantine(target)
        cfg = default_config()
        try:
            save(cfg, target)
        except OSError as exc:
            logger.warning(
                "config_write_denied file=%s error=%s", target.name, type(exc).__name__
            )
        return cfg

    version = raw.get("config_version", 0)
    if not isinstance(version, int) or isinstance(version, bool):
        version = 0
    if version > SUPPORTED_VERSION:
        raise ConfigError(f"unknown config version: {version}")

    cfg = migrate(raw, version) if version != SUPPORTED_VERSION else copy.deepcopy(raw)
    cfg = validate(cfg)
    if version != SUPPORTED_VERSION:
        try:
            save(cfg, target)
        except OSError as exc:
            logger.warning(
                "config_write_denied file=%s error=%s", target.name, type(exc).__name__
            )
    return cfg
