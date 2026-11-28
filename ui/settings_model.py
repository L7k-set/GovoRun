"""Data layer окна настроек GovoRun: P0-поля, dirty, валидация, атомарное сохранение.

Здесь нет Tk, app, inject и engine: модуль можно тестировать и использовать без
графики. Работает только с уже разобранным dict-конфигом (`core.config`), сам
файл не создаёт и не мигрирует ничего сверх `config.load`/`config.save`.

P0 — только реально работающие поля. Всё остальное (`audio.vad.*`,
`injection.paste_delay_ms`, `logging.*`, `profiles.overrides`, ...) считается
advanced: `to_settings(base)` возвращает глубокую копию `base`, поэтому такие
ключи сохраняются без изменений. Ключи вне схемы `config.default.json` всё
равно отбрасываются `core.config.validate` при записи — это существующая
политика ядра, data layer её не расширяет и `config_version` не меняет.

Автозапуск в config.json не хранится: только `autostart_enabled()` /
`autostart_apply()` через `winplat.autostart` (портable → Startup-ярлык).
"""
from __future__ import annotations

import copy
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core import config, paths
from core.errors import ConfigError, HotkeyError
from winplat import autostart, hotkey_spec, shortcuts

logger = logging.getLogger(__name__)

THEME_VALUES = ("system", "light", "dark")
FILLER_VALUES = ("off", "soft", "aggressive")
THREADS_MIN, THREADS_MAX = 0, 8          # 0 — авто
CHUNK_MIN, CHUNK_MAX = 1, 24             # секунды
UNLOAD_MIN, UNLOAD_MAX = 0, 1440         # минуты
HOLD_MIN, HOLD_MAX = 0, 2000             # мс, как в winplat.hotkeys
HISTORY_ENTRIES_MIN, HISTORY_ENTRIES_MAX = 0, 1000   # 0 — без лимита
HISTORY_RETENTION_MIN, HISTORY_RETENTION_MAX = 0, 3650  # 0 — без удаления по возрасту

# Пути config.json, которые обновляет data layer. Всё вне списка — advanced.
P0_PATHS: tuple[tuple[str, ...], ...] = (
    ("ui", "theme"),
    ("ui", "sounds"),
    ("audio", "device"),
    ("audio", "device_hostapi"),
    ("audio", "prefer_communication_device"),
    ("audio", "detect_muted_mic"),
    ("hotkeys", "push_to_talk"),
    ("hotkeys", "push_to_talk_alt"),
    ("hotkeys", "toggle"),
    ("hotkeys", "cancel"),
    ("hotkeys", "copy_last"),
    ("hotkeys", "quit"),
    ("hotkeys", "push_to_talk_hold_ms"),
    ("text", "clean_fillers"),
    ("text", "dictionary_enabled"),
    ("text", "dictionary_path"),
    ("injection", "sensitive_apps"),
    ("injection", "app_profiles"),
    ("stt", "threads"),
    ("stt", "max_chunk_seconds"),
    ("stt", "unload_after_minutes"),
    ("history", "enabled"),
    ("history", "max_entries"),
    ("history", "retention_days"),
)


class SettingsError(ConfigError):
    """Настройки не сохранены; `errors` — человекочитаемый список для UI."""

    default_user_message = (
        "Не удалось сохранить настройки. Проверьте выделенные поля и повторите."
    )

    def __init__(
        self,
        errors: list[str] | str,
        *,
        detail: str = "",
    ) -> None:
        self.errors = [errors] if isinstance(errors, str) else list(errors)
        super().__init__(detail or "; ".join(self.errors) or "invalid settings")


def _section(settings: dict, name: str) -> dict:
    value = settings.get(name)
    return value if isinstance(value, dict) else {}


def _as_str(value: Any, default: str) -> str:
    return value.strip() if isinstance(value, str) else default


def _as_str_or_none(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _as_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return default


def _as_app_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [
        item.strip()
        for item in value
        if isinstance(item, str) and item.strip()
    ]


def _blank_to_none(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _expand_path(value: str) -> Path:
    return paths.resolve_dictionary_path(value) or Path(value)


_HOTKEY_ERROR_LABELS = {
    "hotkeys.push_to_talk_alt": "Дополнительная кнопка мыши",
    "hotkeys.push_to_talk": "Клавиша записи",
    "hotkeys.toggle": "Клавиша переключения",
    "hotkeys.cancel": "Клавиша отмены",
    "hotkeys.copy_last": "Клавиша копирования",
    "hotkeys.quit": "Клавиша выхода",
    "hotkeys.push_to_talk_hold_ms": "Удержание",
}


def friendly_hotkey_error(error: BaseException) -> str:
    """Убрать внутренние имена полей из сообщения валидатора."""
    text = str(error)
    for internal, label in _HOTKEY_ERROR_LABELS.items():
        text = text.replace(internal, label)
    return text


@dataclass
class SettingsDraft:
    """Черновик P0-настроек: одно поле — один рабочий ключ config.json."""

    theme: str = "system"
    sounds: bool = True
    audio_device: str | None = None
    audio_device_hostapi: str | None = None
    prefer_communication_device: bool = True
    detect_muted_mic: bool = True
    push_to_talk: str = "f9"
    push_to_talk_alt: str | None = None
    toggle: str | None = None
    cancel: str = "esc"
    copy_last: str = "ctrl+alt+c"
    quit: str = "ctrl+alt+q"
    hold_ms: int = 150
    clean_fillers: str = "soft"
    dictionary_enabled: bool = True
    dictionary_path: str | None = None
    sensitive_apps: list[str] = field(default_factory=list)
    app_profiles: bool = True
    threads: int = 0
    max_chunk_seconds: int = 24
    unload_after_minutes: int = 10
    history_enabled: bool = False
    history_max_entries: int = 50
    history_retention_days: int = 30

    # ------------------------------------------------------------------ load

    @classmethod
    def from_settings(cls, settings: dict) -> "SettingsDraft":
        """Собрать черновик из конфига; отсутствующие поля — defaults."""
        if not isinstance(settings, dict):
            settings = {}
        ui = _section(settings, "ui")
        audio = _section(settings, "audio")
        hotkeys = _section(settings, "hotkeys")
        text = _section(settings, "text")
        injection = _section(settings, "injection")
        stt = _section(settings, "stt")
        history = _section(settings, "history")
        return cls(
            theme=_as_str(ui.get("theme"), "system"),
            sounds=_as_bool(ui.get("sounds"), True),
            audio_device=_as_str_or_none(audio.get("device")),
            audio_device_hostapi=_as_str_or_none(audio.get("device_hostapi")),
            prefer_communication_device=_as_bool(
                audio.get("prefer_communication_device"), True
            ),
            detect_muted_mic=_as_bool(audio.get("detect_muted_mic"), True),
            push_to_talk=_as_str(hotkeys.get("push_to_talk"), "f9"),
            push_to_talk_alt=_as_str_or_none(hotkeys.get("push_to_talk_alt")),
            toggle=_as_str_or_none(hotkeys.get("toggle")),
            cancel=_as_str(hotkeys.get("cancel"), "esc"),
            copy_last=_as_str(hotkeys.get("copy_last"), "ctrl+alt+c"),
            quit=_as_str(hotkeys.get("quit"), "ctrl+alt+q"),
            hold_ms=_as_int(hotkeys.get("push_to_talk_hold_ms"), 150),
            clean_fillers=_as_str(text.get("clean_fillers"), "soft"),
            dictionary_enabled=_as_bool(text.get("dictionary_enabled"), True),
            dictionary_path=_as_str_or_none(text.get("dictionary_path")),
            sensitive_apps=_as_app_list(injection.get("sensitive_apps")),
            app_profiles=_as_bool(injection.get("app_profiles"), True),
            threads=_as_int(stt.get("threads"), 0),
            max_chunk_seconds=_as_int(stt.get("max_chunk_seconds"), 24),
            unload_after_minutes=_as_int(stt.get("unload_after_minutes"), 10),
            history_enabled=_as_bool(history.get("enabled"), False),
            history_max_entries=_as_int(history.get("max_entries"), 50),
            history_retention_days=_as_int(history.get("retention_days"), 30),
        )

    # ---------------------------------------------------------------- to dict

    def to_settings(self, base: dict) -> dict:
        """Копия `base` с обновлёнными только P0-путями; advanced не трогаем."""
        result = copy.deepcopy(base) if isinstance(base, dict) else {}
        values: dict[tuple[str, ...], Any] = {
            ("ui", "theme"): self.theme,
            ("ui", "sounds"): self.sounds,
            ("audio", "device"): _blank_to_none(self.audio_device),
            ("audio", "device_hostapi"): _blank_to_none(self.audio_device_hostapi),
            ("audio", "prefer_communication_device"): self.prefer_communication_device,
            ("audio", "detect_muted_mic"): self.detect_muted_mic,
            ("hotkeys", "push_to_talk"): self.push_to_talk,
            ("hotkeys", "push_to_talk_alt"): _blank_to_none(self.push_to_talk_alt),
            ("hotkeys", "toggle"): _blank_to_none(self.toggle),
            ("hotkeys", "cancel"): self.cancel,
            ("hotkeys", "copy_last"): self.copy_last,
            ("hotkeys", "quit"): self.quit,
            ("hotkeys", "push_to_talk_hold_ms"): self.hold_ms,
            ("text", "clean_fillers"): self.clean_fillers,
            ("text", "dictionary_enabled"): self.dictionary_enabled,
            ("text", "dictionary_path"): _blank_to_none(self.dictionary_path),
            ("injection", "sensitive_apps"): list(self.sensitive_apps),
            ("injection", "app_profiles"): self.app_profiles,
            ("stt", "threads"): self.threads,
            ("stt", "max_chunk_seconds"): self.max_chunk_seconds,
            ("stt", "unload_after_minutes"): self.unload_after_minutes,
            ("history", "enabled"): self.history_enabled,
            ("history", "max_entries"): self.history_max_entries,
            ("history", "retention_days"): self.history_retention_days,
        }
        for path, value in values.items():
            _set_path(result, path, value)
        return result

    # --------------------------------------------------------------- validate

    def validate(self) -> list[str]:
        """Человекочитаемые ошибки; никогда не бросает и не читает реальный словарь."""
        errors: list[str] = []

        if self.theme not in THEME_VALUES:
            errors.append("Тема: допустимо «system», «light» или «dark».")
        if self.clean_fillers not in FILLER_VALUES:
            errors.append("Фильтр слов-паразитов: допустимо «off», «soft» или «aggressive».")

        for name, value in (
            ("Звуки", self.sounds),
            ("Совместимость с communication-устройством", self.prefer_communication_device),
            ("Проверка выключенного микрофона", self.detect_muted_mic),
            ("Профили приложений", self.app_profiles),
            ("История", self.history_enabled),
            ("Свои замены", self.dictionary_enabled),
        ):
            if not isinstance(value, bool):
                errors.append(f"{name}: ожидается включено или выключено.")

        for name, value in (
            ("Устройство записи", self.audio_device),
            ("Хост-API устройства", self.audio_device_hostapi),
        ):
            if value is not None and not isinstance(value, str):
                errors.append(f"{name}: ожидается название или пустое значение.")

        errors.extend(self._validate_hotkeys())
        errors.extend(self._validate_ranges())
        errors.extend(self._validate_history())
        errors.extend(self._validate_dictionary())
        errors.extend(self._validate_sensitive_apps())
        return errors

    def _validate_hotkeys(self) -> list[str]:
        errors: list[str] = []
        values = {
            "push_to_talk": self.push_to_talk,
            "push_to_talk_alt": self.push_to_talk_alt,
            "toggle": self.toggle,
            "cancel": self.cancel,
            "copy_last": self.copy_last,
            "quit": self.quit,
        }
        for role, label in (
            ("push_to_talk", "Клавиша записи"),
            ("push_to_talk_alt", "Дополнительная привязка удержания"),
            ("toggle", "Клавиша переключения"),
            ("cancel", "Клавиша отмены"),
            ("copy_last", "Клавиша копирования"),
            ("quit", "Клавиша выхода"),
        ):
            normalized, error = hotkey_spec.validate(role, values[role])
            if error is not None:
                errors.append(f"{label}: {error}")

        if isinstance(self.hold_ms, bool) or not isinstance(self.hold_ms, int):
            errors.append("Удержание push-to-talk: ожидается целое число миллисекунд.")
        elif not HOLD_MIN <= self.hold_ms <= HOLD_MAX:
            errors.append(f"Удержание push-to-talk: допустимо {HOLD_MIN}..{HOLD_MAX} мс.")

        if errors:
            return errors

        for first, second in (
            ("push_to_talk", "push_to_talk_alt"),
            ("push_to_talk", "toggle"),
            ("push_to_talk_alt", "toggle"),
        ):
            if hotkey_spec.conflicts(values[first], values[second]):
                errors.append(
                    "Горячие клавиши: привязки записи не должны совпадать."
                )
        return errors

    def _validate_ranges(self) -> list[str]:
        errors: list[str] = []
        checks = (
            ("Потоки процессора", self.threads, THREADS_MIN, THREADS_MAX, "0 (авто) или 1..8"),
            ("Длина фрагмента", self.max_chunk_seconds, CHUNK_MIN, CHUNK_MAX, "1..24 секунды"),
            ("Выгрузка модели", self.unload_after_minutes, UNLOAD_MIN, UNLOAD_MAX, "0..1440 минут"),
        )
        for name, value, low, high, hint in checks:
            if isinstance(value, bool) or not isinstance(value, int):
                errors.append(f"{name}: ожидается целое число ({hint}).")
            elif not low <= value <= high:
                errors.append(f"{name}: допустимо {hint}.")
        return errors

    def _validate_history(self) -> list[str]:
        errors: list[str] = []
        checks = (
            (
                "История: лимит записей",
                self.history_max_entries,
                HISTORY_ENTRIES_MIN,
                HISTORY_ENTRIES_MAX,
                "0 (без лимита) или 1..1000",
            ),
            (
                "История: срок хранения",
                self.history_retention_days,
                HISTORY_RETENTION_MIN,
                HISTORY_RETENTION_MAX,
                "0 (без удаления по возрасту) или 1..3650 дней",
            ),
        )
        for name, value, low, high, hint in checks:
            if isinstance(value, bool) or not isinstance(value, int):
                errors.append(f"{name}: ожидается целое число ({hint}).")
            elif not low <= value <= high:
                errors.append(f"{name}: допустимо {hint}.")
        return errors

    def _validate_dictionary(self) -> list[str]:
        if not self.dictionary_enabled:
            return []
        value = _blank_to_none(self.dictionary_path)
        if value is None:
            return []
        if not isinstance(self.dictionary_path, str):
            return ["Словарь: путь должен быть строкой или пустым значением."]
        path = _expand_path(value)
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            # Путь намеренно не попадает ни в ошибку, ни в лог.
            return ["Файл словаря не найден, недоступен или не является UTF-8."]
        if path.suffix.lower() == ".json" or text.lstrip()[:1] in ("{", "["):
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                return [
                    "Файл словаря содержит ошибку JSON. "
                    "Исправьте его или отключите замены."
                ]
            if not isinstance(data, (dict, list)):
                return [
                    "Файл словаря должен содержать объект или список замен."
                ]
        return []

    def _validate_sensitive_apps(self) -> list[str]:
        if not isinstance(self.sensitive_apps, list):
            return ["Список защищённых приложений: ожидается список."]
        if any(not isinstance(item, str) or not item.strip() for item in self.sensitive_apps):
            return ["Список защищённых приложений: пустые имена недопустимы."]
        return []

    # ------------------------------------------------------------------ dirty

    def is_dirty(self, original: "SettingsDraft | dict | None") -> bool:
        """Отличается ли черновик от исходного: draft, dict-конфиг или None."""
        if original is None:
            return True
        if isinstance(original, dict):
            original = SettingsDraft.from_settings(original)
        return self != original

    # ------------------------------------------------------------------- save

    def save(self, path: Path | None = None) -> None:
        """Проверить, наложить P0 на текущий конфиг и записать атомарно.

        Ошибки валидации → SettingsError до任何 записи; ошибка записи → SettingsError,
        целевой файл остаётся прежним (core.config.save: .tmp → os.replace).
        """
        errors = self.validate()
        if errors:
            raise SettingsError(errors)

        target = Path(path) if path is not None else paths.config_path()
        try:
            base = config.load(target) if target.is_file() else config.default_config()
        except ConfigError:
            raise
        except OSError as exc:
            logger.warning("settings_save_base_failed error=%s", type(exc).__name__)
            raise SettingsError(
                "Не удалось прочитать текущие настройки.",
                detail=type(exc).__name__,
            ) from exc

        payload = self.to_settings(base)
        try:
            config.save(payload, target)
        except OSError as exc:
            logger.warning("settings_save_failed error=%s", type(exc).__name__)
            raise SettingsError(
                "Не удалось записать файл настроек.",
                detail=type(exc).__name__,
            ) from exc
        logger.info("settings_saved p0_only=True")


def _set_path(cfg: dict, path: tuple[str, ...], value: Any) -> None:
    node = cfg
    for key in path[:-1]:
        if not isinstance(node.get(key), dict):
            node[key] = {}
        node = node[key]
    node[path[-1]] = value


def from_settings(settings: dict) -> SettingsDraft:
    """Собрать SettingsDraft из dict-конфига (удобная обёртка для UI)."""
    return SettingsDraft.from_settings(settings)


def load(path: Path | None = None) -> tuple[SettingsDraft, dict]:
    """Прочитать конфиг и вернуть (черновик, полный settings) без записи P0."""
    settings = config.load(path)
    return SettingsDraft.from_settings(settings), settings


def autostart_enabled() -> bool:
    """Текущее состояние автозапуска; ошибки реестра/ярлыка → False."""
    try:
        return bool(autostart.is_enabled())
    except Exception as exc:  # noqa: BLE001 — настройки не должны падать из-за реестра
        logger.warning("autostart_read_failed error=%s", type(exc).__name__)
        return False


def autostart_apply(enabled: bool) -> bool:
    """Включить/выключить автозапуск; False — ошибка реестра или ярлыка."""
    try:
        return bool(autostart.set_enabled(bool(enabled)))
    except Exception as exc:  # noqa: BLE001 — реестр может быть недоступен
        logger.warning("autostart_apply_failed error=%s", type(exc).__name__)
        return False


def desktop_shortcut_enabled() -> bool:
    """Текущее состояние ярлыка GovoRun на рабочем столе."""
    try:
        return bool(shortcuts.is_desktop_enabled())
    except Exception as exc:  # noqa: BLE001 — окно не должно падать из-за Desktop
        logger.warning("desktop_shortcut_read_failed error=%s", type(exc).__name__)
        return False


def desktop_shortcut_apply(enabled: bool) -> bool:
    """Создать или удалить ярлык GovoRun на рабочем столе."""
    try:
        return bool(shortcuts.set_desktop(bool(enabled)))
    except Exception as exc:  # noqa: BLE001 — PowerShell/Desktop могут быть недоступны
        logger.warning("desktop_shortcut_apply_failed error=%s", type(exc).__name__)
        return False
