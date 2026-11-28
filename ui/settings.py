"""Окно настроек GovoRun: P0-поля, привязанные к SettingsDraft.

Модуль не знает про app/tray: сохранение идёт только через ``ui.settings_model``,
закрытие — через ``on_close``-callback. Чистые helper-функции в верхней части
файла тестируются без Tk-root; Tk-код живёт в ``SettingsWindow``.
"""
from __future__ import annotations

import copy
import math
import os
import queue
import subprocess
import threading
import time
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any, Callable, Iterable

from PIL import Image, ImageTk

from core import config, history, paths
from core.errors import AudioError, HotkeyError
from core.version import __author__, __contact__, __release_date__, __version__
from ui import settings_model
from ui.controls import Field, LevelMeter, NumberField, Segmented, Select, Switch
from ui.settings_model import SettingsDraft, SettingsError
from ui.strings import t
from ui.theme import SPACING, apply_theme, resolve_mode, set_dpi_awareness
from winplat import hotkey_spec as hs
from winplat.hotkeys import parse_hotkey_spec

APP_TITLE = t("settings.title")
THEME_MODES = ("system", "light", "dark")
THEME_CHOICES = (
    ("system", t("theme.system")),
    ("light", t("theme.light")),
    ("dark", t("theme.dark")),
)
FILLER_CHOICES = (
    ("off", t("filler.off")),
    ("soft", t("filler.soft")),
    ("aggressive", t("filler.aggressive")),
)
STATUS_IDLE = t("status.idle")
STATUS_DIRTY = t("status.dirty")
DEFAULT_DEVICE_LABEL = t("device.default")
DISABLED_TOGGLE_LABEL = t("toggle.disabled")
MODEL_NAME = t("model.name")
MOUSE_HOTKEYS = ("mouse_x1", "mouse_x2", "mouse_middle")
MOUSE_LABELS = {
    "mouse_x1": t("mouse.back"),
    "mouse_x2": t("mouse.forward"),
    "mouse_middle": t("mouse.middle"),
}
CAPTURE_ALLOWED = {
    "push_to_talk": "F9",
    "toggle": "Ctrl+Alt+Space",
    "cancel": "Esc",
    "copy_last": "Ctrl+Alt+C",
    "quit": "Ctrl+Alt+Q",
}
HOTKEY_FIELDS = ("push_to_talk", "push_to_talk_alt", "toggle", "cancel", "copy_last", "quit")
MIC_TEST_SECONDS = 2.5
MIC_SILENCE_THRESHOLD_DBFS = -45.0

SIDEBAR_WIDTH = 190
BASE_WINDOW_SIZE = (1040, 720)
BASE_MIN_SIZE = (900, 600)
SCREEN_MARGIN = 60
CARD_PADDING = SPACING["lg"]
CONTENT_PADDING = SPACING["xl"]
BUTTON_PADDING = (SPACING["lg"], SPACING["sm"])
NAV_PADDING = (SPACING["md"], SPACING["sm"])
MIN_WRAP_WIDTH = 320
# Допуск только на округление geometry; не на скрытие реально обрезанного контента.
SCROLL_SLACK_PX = 2

# P0-поля черновика: значения приходят из контролов через _collect_values().
VALUE_FIELDS: tuple[tuple[str, str], ...] = (
    ("theme", "theme"),
    ("sounds", "sounds"),
    ("audio_device", "audio_device"),
    ("audio_device_hostapi", "audio_device_hostapi"),
    ("prefer_communication_device", "prefer_communication_device"),
    ("detect_muted_mic", "detect_muted_mic"),
    ("push_to_talk", "push_to_talk"),
    ("push_to_talk_alt", "push_to_talk_alt"),
    ("toggle", "toggle"),
    ("cancel", "cancel"),
    ("copy_last", "copy_last"),
    ("quit", "quit"),
    ("hold_ms", "hold_ms"),
    ("clean_fillers", "clean_fillers"),
    ("dictionary_path", "dictionary_path"),
    ("sensitive_apps", "sensitive_apps"),
    ("app_profiles", "app_profiles"),
    ("threads", "threads"),
    ("max_chunk_seconds", "max_chunk_seconds"),
    ("unload_after_minutes", "unload_after_minutes"),
    ("history_enabled", "history_enabled"),
    ("history_max_entries", "history_max_entries"),
    ("history_retention_days", "history_retention_days"),
)


@dataclass(frozen=True)
class Section:
    key: str
    label: str
    description: str


@dataclass(frozen=True)
class MicTestResult:
    """Результат проверки микрофона для статус-бара и уровня."""

    message: str
    error: bool = False
    peak_dbfs: float | None = None


SECTIONS: tuple[Section, ...] = (
    Section("general", t("nav.general"), t("section.general")),
    Section("audio", t("nav.audio"), t("section.audio")),
    Section("model", t("nav.model"), t("section.model")),
    Section("hotkeys", t("nav.hotkeys"), t("section.hotkeys")),
    Section("text", t("nav.text"), t("section.text")),
    Section("injection", t("nav.injection"), t("section.injection")),
    Section("history", t("nav.history"), t("section.history")),
    Section("about", t("nav.about"), t("section.about")),
)


def wrap_width_for(content_width: int) -> int:
    """Ширина переноса текста внутри карточки при текущей ширине контента."""
    return max(MIN_WRAP_WIDTH, int(content_width) - 2 * (CONTENT_PADDING + CARD_PADDING))


def scaled_window_geometry(
    scale: float,
    *,
    screen_width: int | None = None,
    screen_height: int | None = None,
) -> tuple[str, tuple[int, int]]:
    """Размер окна настроек от DPI с запасом от краёв экрана."""
    factor = max(1.0, float(scale))
    width = round(BASE_WINDOW_SIZE[0] * factor)
    height = round(BASE_WINDOW_SIZE[1] * factor)
    if screen_width is not None and screen_height is not None:
        width = min(width, max(BASE_WINDOW_SIZE[0], screen_width - 2 * SCREEN_MARGIN))
        height = min(height, max(BASE_WINDOW_SIZE[1], screen_height - 2 * SCREEN_MARGIN))
    return f"{width}x{height}", BASE_MIN_SIZE


# --------------------------------------------------------------------- helpers


def load_draft(settings: dict | None = None) -> tuple[SettingsDraft, SettingsDraft, dict]:
    """Вернуть (draft, original, settings). ``None`` читает конфиг через модель."""
    if settings is None:
        draft, full = settings_model.load()
    else:
        full = settings if isinstance(settings, dict) else {}
        draft = SettingsDraft.from_settings(full)
    return draft, copy.deepcopy(draft), full


def toggle_to_spec(value: Any) -> str | None:
    """Пустое поле и «Не назначено» → None, остальное — строка хоткея."""
    text = "" if value is None else str(value).strip()
    if not text or text.casefold() in {DISABLED_TOGGLE_LABEL.casefold(), "none", "off"}:
        return None
    return text


def parse_sensitive_apps(value: Any) -> list[str]:
    """Разобрать многострочный список exe-имён, пустые строки отбросить."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        items = value
    else:
        items = str(value).splitlines()
    return [str(item).strip() for item in items if str(item).strip()]


def format_sensitive_apps(items: Any) -> str:
    """Обратное преобразование: список exe-имён в текст для Text-виджета."""
    return "\n".join(parse_sensitive_apps(items))


def parse_int(value: Any, default: int) -> int:
    """Целое из строкового контрола; неверный ввод оставляет defaultValue."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def parse_threads(value: Any, default: int = 0) -> int:
    """«auto» и пустое поле → 0 (авто); остальное — целое 1..8."""
    text = "" if value is None else str(value).strip()
    if not text or text.casefold() == "auto":
        return 0
    return parse_int(text, default)


def modifiers_from_state(state: Any) -> dict[str, bool]:
    """Tk event.state или готовый dict → флаги ctrl/alt/shift."""
    if isinstance(state, dict):
        return {name: bool(state.get(name)) for name in ("ctrl", "alt", "shift")}
    value = int(state or 0)
    return {
        "ctrl": bool(value & (0x0004 | 0x0200)),
        "alt": bool(value & (0x0008 | 0x20000 | 0x80000)),
        "shift": bool(value & 0x0001),
    }


def _key_from_keycode(keycode: Any) -> str | None:
    """Windows VK из Tk event.keycode → canonical key (не зависит от раскладки)."""
    try:
        code = int(keycode or 0)
    except (TypeError, ValueError):
        return None
    if 65 <= code <= 90:
        return chr(code).lower()
    if 48 <= code <= 57:
        return chr(code)
    if 112 <= code <= 135:
        return f"f{code - 111}"
    return {
        8: "backspace",
        9: "tab",
        13: "enter",
        27: "esc",
        32: "space",
        33: "pageup",
        34: "pagedown",
        35: "end",
        36: "home",
        37: "left",
        38: "up",
        39: "right",
        40: "down",
        45: "insert",
        46: "delete",
    }.get(code)


def canonical_hotkey(modifiers: Any, keysym: Any, keycode: Any = None) -> str | None:
    """Собрать canonical-строку; keycode — fallback для русской раскладки/??."""
    flags = modifiers_from_state(modifiers)
    raw = str(keysym or "").strip().casefold()
    if raw in {"escape", "esc"}:
        return None
    if raw in {
        "control", "control_l", "control_r",
        "alt", "alt_l", "alt_r",
        "shift", "shift_l", "shift_r",
    }:
        return None
    key = {
        "return": "enter",
        "prior": "pageup",
        "next": "pagedown",
        "spacebar": "space",
    }.get(raw, raw)
    if key in MOUSE_HOTKEYS:
        return key if not any(flags.values()) else None
    if key not in hs.KEY_NAMES:
        key = _key_from_keycode(keycode) or ""
    if key not in hs.KEY_NAMES:
        return None
    parts = [name for name in ("ctrl", "alt", "shift") if flags[name]]
    parts.append(key)
    try:
        return hs.canonical("+".join(parts))
    except HotkeyError:
        return None


def _display_capture_key(keysym: Any, keycode: Any = None) -> str:
    raw = str(keysym or "").strip().casefold()
    key = raw if raw in hs.KEY_NAMES else (_key_from_keycode(keycode) or "")
    if key in hs.KEY_NAMES:
        try:
            return hs.format_binding(key)
        except HotkeyError:
            pass
    return "неизвестная клавиша"


def hotkey_payload(draft: SettingsDraft, field: str, value: str) -> dict[str, Any]:
    """Словарь для parse_hotkey_spec с одним заменённым полем."""
    payload: dict[str, Any] = {
        "push_to_talk": draft.push_to_talk,
        "push_to_talk_alt": draft.push_to_talk_alt,
        "toggle": draft.toggle,
        "cancel": draft.cancel,
        "copy_last": draft.copy_last,
        "quit": draft.quit,
        "push_to_talk_hold_ms": draft.hold_ms,
    }
    payload[field] = toggle_to_spec(value) if field == "toggle" else str(value).strip().lower()
    return payload


def validate_candidate(
    field: str,
    candidate: Any,
    draft: SettingsDraft,
    parser: Callable[[dict], Any] = parse_hotkey_spec,
) -> tuple[str | None, str | None]:
    """Проверить новый хоткей через единый модуль привязок."""
    normalized, error = hs.validate(field, candidate)
    if error is not None:
        return None, error
    if normalized is None:
        if field in {"toggle", "push_to_talk_alt"}:
            return None, None
        return None, t("error.hotkey_unsupported").format(value=str(candidate or ""))
    for name in HOTKEY_FIELDS:
        if name == field:
            continue
        existing = getattr(draft, name)
        if hs.conflicts(normalized, existing):
            label = t(f"hotkey.{name}") if t(f"hotkey.{name}") != f"[[hotkey.{name}]]" else name
            return None, t("error.hotkey_conflict").format(field=label)
    return normalized, None


def model_check_fn(model_dir: Path, *, quick: bool = True) -> Any:
    """Тонкая обёртка над scripts.check_model без загрузки ONNX."""
    from scripts.check_model import check_model

    return check_model(Path(model_dir), quick=quick)


def model_status_text(result: Any) -> str:
    """Короткий статус проверки модели: OK n/n или список проблем."""
    if result is None:
        return "—"
    if result.ok:
        return t("status.model_ok").format(passed=result.passed_count, total=result.total)
    errors = result.errors()[:3]
    return t("status.model_fail").format(
        passed=result.passed_count,
        total=result.total,
        errors="; ".join(errors) if errors else t("error.unknown"),
    )


def shorten_path(path: Any, limit: int = 64) -> str:
    """Сократить длинный путь для read-only поля; полный путь — в статусе."""
    text = str(path)
    if len(text) <= limit or limit < 8:
        return text
    head = (limit - 1) // 2
    tail = limit - head - 1
    return f"{text[:head]}…{text[-tail:]}"


def model_badge_state(message: str) -> tuple[str, str]:
    """Короткий бейдж и тон для результата проверки модели."""
    text = str(message)
    if text.startswith(t("status.model_ok").split("{", 1)[0]):
        return t("model.state.ready"), "ready"
    if text.startswith(t("status.model_fail").split("{", 1)[0]):
        return t("model.state.broken"), "broken"
    if text == t("status.model_checking"):
        return t("model.state.checking"), "checking"
    return t("state.model_unknown"), "unknown"


def run_model_check(
    path: Any,
    *,
    check_fn: Callable[..., Any] | None = None,
    after: Callable[[int, Callable[[], None]], None] | None = None,
    on_done: Callable[[str], None] | None = None,
    quick: bool = True,
) -> str:
    """Проверить модель и вернуть результат в Tk только через after(0, ...)."""
    checker = check_fn or model_check_fn
    try:
        result = checker(Path(path), quick=quick)
        message = model_status_text(result)
    except Exception as exc:  # noqa: BLE001 — отсутствие папки не должно ронять UI
        message = t("status.model_fail").format(passed=0, total=5, errors=type(exc).__name__)
    if on_done is not None:
        if after is not None:
            after(0, lambda: on_done(message))
        else:
            on_done(message)
    return message


def history_status_text(error: BaseException | str | None = None) -> str:
    """Статус очистки журнала: только тип ошибки, без текста записей."""
    if error is None:
        return t("status.history_cleared")
    name = error if isinstance(error, str) else type(error).__name__
    return t("status.history_clear_failed", error=name)


def clear_history_state(count: Any) -> str:
    """Кнопка очистки активна только при наличии записей."""
    try:
        empty = int(count) <= 0
    except (TypeError, ValueError):
        empty = True
    return "disabled" if empty else "normal"


def history_count(count_fn: Callable[[], int] | None = None) -> int:
    """Количество записей для состояния кнопки; ошибки чтения → 0."""
    try:
        value = (count_fn or history.count)()
    except Exception:  # noqa: BLE001 — отсутствие файла не должно ломать окно
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def clear_history_records(clear_fn: Callable[[], None] | None = None) -> BaseException | None:
    """Стереть журнал; вернуть исключение (или None), не логируя содержимое."""
    try:
        (clear_fn or history.clear)()
    except Exception as exc:  # noqa: BLE001 — ошибка показывается в статусе
        return exc
    return None


def _mic_error_result(exc: BaseException) -> MicTestResult:
    """В статус попадает только тип исключения, без путей и текста аудио."""
    return MicTestResult(
        t("status.mic_error").format(error=type(exc).__name__),
        error=True,
    )


def audio_levels(audio: Any) -> tuple[float, float]:
    """Вернуть (peak, RMS) в dBFS; пустой или нечисловой буфер → -inf."""
    if audio is None:
        return -math.inf, -math.inf
    try:
        flat = audio.reshape(-1) if hasattr(audio, "reshape") else audio
        samples: list[float] = []
        for sample in flat:
            value = abs(float(sample))
            if math.isfinite(value):
                samples.append(value)
    except (TypeError, ValueError):
        return -math.inf, -math.inf
    if not samples:
        return -math.inf, -math.inf
    peak = max(samples)
    rms = math.sqrt(sum(value * value for value in samples) / len(samples))
    peak_dbfs = 20.0 * math.log10(peak) if peak > 0 else -math.inf
    rms_dbfs = 20.0 * math.log10(rms) if rms > 0 else -math.inf
    return peak_dbfs, rms_dbfs


def format_level(value: Any) -> str:
    """Человекочитаемый dBFS: одна цифра после точки, −∞ для тишины."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if math.isnan(number):
        return "—"
    if number == -math.inf:
        return "−∞"
    if number == math.inf:
        return "∞"
    return f"{number:.1f}"


def mic_verdict(peak_dbfs: float) -> str:
    """Вердикт по peak: «Слышно» при > -45 dBFS, иначе «Тишина»."""
    try:
        value = float(peak_dbfs)
    except (TypeError, ValueError):
        value = -math.inf
    if math.isnan(value):
        value = -math.inf
    return t("mic.audible") if value > MIC_SILENCE_THRESHOLD_DBFS else t("mic.silent")


def mic_status_text(peak_dbfs: float, rms_dbfs: float) -> str:
    """Статус с вердиктом и уровнем peak в dBFS."""
    key = "status.mic_ok" if mic_verdict(peak_dbfs) == t("mic.audible") else "status.mic_silent"
    return t(key).format(peak=format_level(peak_dbfs), rms=format_level(rms_dbfs))


def make_audio_capture(*, device: str | None, device_hostapi: str | None) -> Any:
    """Ленивый импорт захвата: звуковой бэкенд не нужен чистым тестам."""
    from audio.capture import AudioCapture

    return AudioCapture(device=device, device_hostapi=device_hostapi)


def run_mic_test(
    *,
    device: str | None = None,
    device_hostapi: str | None = None,
    capture_factory: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    seconds: float = MIC_TEST_SECONDS,
    after: Callable[[int, Callable[[], None]], None] | None = None,
    on_done: Callable[[MicTestResult], None] | None = None,
) -> MicTestResult:
    """Записать 2,5 с в память и вернуть вердикт; результат в Tk — через after."""
    factory = capture_factory or make_audio_capture
    recorder: Any = None
    try:
        recorder = factory(device=device or None, device_hostapi=device_hostapi or None)
        recorder.open()
        recorder.start()
        sleep_fn(seconds)
        audio = recorder.stop()
        recorder.close()
        recorder = None
        peak_dbfs, rms_dbfs = audio_levels(audio)
        result = MicTestResult(
            mic_status_text(peak_dbfs, rms_dbfs), peak_dbfs=peak_dbfs
        )
    except (AudioError, OSError) as exc:
        result = _mic_error_result(exc)
    except Exception as exc:  # noqa: BLE001 — UI не должен падать из-за аудиобэкенда
        result = _mic_error_result(exc)

    if recorder is not None:
        try:
            recorder.close()
        except Exception:  # noqa: BLE001 — лучшая попытка закрыть поток
            pass
    if on_done is not None:
        if after is not None:
            after(0, lambda: on_done(result))
        else:
            on_done(result)
    return result


def draft_from_values(base: SettingsDraft, values: dict[str, Any]) -> SettingsDraft:
    """Скопировать черновик и наложить значения контролов строго по P0."""
    draft = copy.deepcopy(base)
    for field, key in VALUE_FIELDS:
        if key in values:
            setattr(draft, field, values[key])
    return draft


def save_draft(
    draft: SettingsDraft,
    values: dict[str, Any],
    *,
    save_fn: Callable[[SettingsDraft], None] | None = None,
    autostart_requested: Any = None,
    autostart_current: Any = None,
    autostart_apply_fn: Callable[[bool], bool] | None = None,
    on_saved: Callable[[SettingsDraft], None] | None = None,
    status: Callable[[str], None] = lambda _message: None,
    set_error: Callable[[bool], None] = lambda _flag: None,
) -> tuple[SettingsDraft | None, str]:
    """Валидировать, сохранить и применить автозапуск. Возврат: draft/сообщение.

    Ошибки валидации и записи показываются в status первыми 1–2 строками и не
    бросают исключение. Автозапуск применяется только при изменении; его отказ
    не отменяет уже сохранённый config.json.
    """
    candidate = draft_from_values(draft, values)
    errors = candidate.validate()
    if errors:
        message = t("error.prefix") + "; ".join(errors[:2])
        set_error(True)
        status(message)
        return None, message

    set_error(False)
    try:
        if save_fn is not None:
            save_fn(candidate)
        else:
            candidate.save()
    except SettingsError as exc:
        message = t("error.not_saved") + "; ".join(exc.errors[:2])
        set_error(True)
        status(message)
        return None, message
    except Exception as exc:  # noqa: BLE001 — UI не должен падать из-за диска/реестра
        message = t("error.not_saved") + type(exc).__name__
        set_error(True)
        status(message)
        return None, message

    saved = copy.deepcopy(candidate)
    result = t("status.saved")
    if autostart_requested is not None and bool(autostart_requested) != bool(autostart_current):
        applier = autostart_apply_fn or settings_model.autostart_apply
        try:
            applied = bool(applier(bool(autostart_requested)))
        except Exception:  # noqa: BLE001 — модель уже нормализует ошибки реестра
            applied = False
        if not applied:
            result = t("status.saved_autostart")

    if on_saved is not None:
        on_saved(saved)
    status(result)
    return saved, result


def cancel_draft(original: SettingsDraft) -> SettingsDraft:
    """Вернуть независимую копию исходного черновика."""
    return copy.deepcopy(original)


def audio_devices() -> list[tuple[str, str, str]]:
    """Список (label, name, hostapi) для combo; sounddevice необязателен."""
    choices = [(DEFAULT_DEVICE_LABEL, "", "")]
    try:
        import sounddevice as sd

        hostapis = sd.query_hostapis()
        for device in sd.query_devices():
            if int(device.get("max_input_channels", 0)) <= 0:
                continue
            name = str(device.get("name", "")).strip()
            if not name:
                continue
            host_index = device.get("hostapi")
            hostapi = ""
            if isinstance(host_index, int) and 0 <= host_index < len(hostapis):
                hostapi = str(hostapis[host_index].get("name", "")).strip()
            label = f"{name} · {hostapi}" if hostapi else name
            choices.append((label, name, hostapi))
    except Exception:  # noqa: BLE001 — отсутствие аудио не должно ломать окно
        pass
    return choices


def model_info(settings: dict | None = None) -> tuple[str, str]:
    """Имя GigaAM v3 и путь из core.paths.model_dir(); legacy config игнорируется."""
    return MODEL_NAME, str(paths.model_dir())


def _build_support_report(destination: Path, **kwargs: Any) -> Any:
    """Ленивый импорт: отчёт не нужен чистым helper-тестам UI."""
    from core.support_report import build_support_report

    return build_support_report(destination, **kwargs)


def save_support_report(
    destination: Any,
    *,
    build_fn: Callable[..., Any] | None = None,
    version: str = __version__,
    config: Any = None,
    device_lines: Any = None,
    log_tail: Any = "",
) -> str:
    """Записать отчёт локально; ошибка → тип без путей и текста, без исключения."""
    builder = build_fn or _build_support_report
    try:
        builder(
            Path(destination),
            version=version,
            config=config,
            device_lines=device_lines,
            log_tail=log_tail,
        )
    except Exception as exc:  # noqa: BLE001 — в статус только тип ошибки
        return t("status.support_report_failed", error=type(exc).__name__)
    return t("status.support_report_saved")


# ---------------------------------------------------------------------- window


class SettingsWindow:
    """Окно настроек; управляется снаружи через show/hide/close."""

    def __init__(
        self,
        parent: tk.Misc | None = None,
        *,
        settings: dict | None = None,
        mode: str | None = None,
        on_saved: Callable[[SettingsDraft], None] | None = None,
        on_close: Callable[["SettingsWindow"], None] | None = None,
    ) -> None:
        self._owns_root = parent is None
        if parent is None:
            set_dpi_awareness()
            self.window = tk.Tk()
        else:
            self.window = tk.Toplevel(parent)
        self.parent = parent
        self.on_saved = on_saved
        self.on_close = on_close
        self.draft, self.original, self.full_settings = load_draft(settings)
        self._config_hotkey_issues = tuple(config.last_hotkey_issues())
        self.preview_mode = mode if mode in THEME_MODES else None
        self.requested_mode = self.preview_mode or self.draft.theme
        if self.requested_mode not in THEME_MODES:
            self.requested_mode = "system"
        self.current_key = SECTIONS[0].key
        self.dirty = False
        self._saved_once = False
        self._loading = False
        self._status_error = False
        self._hover_prev: tuple[str, bool] | None = None
        self._mic_testing = False
        self._wrap_labels: list[ttk.Label] = []
        self._selects: list[Select] = []
        self._numbers: list[NumberField] = []
        self._fields: list[Field] = []
        self._switches: list[Switch] = []
        self._card_rows: list[tk.Frame] = []
        self._wrap_width = 0
        self._action_variants: dict[tk.Button, str] = {}
        self._scrollbar_visible = False
        self.vars: dict[str, tk.Variable] = {}
        self.widgets: dict[str, tk.Widget] = {}
        self.pages: dict[str, ttk.Frame] = {}
        self.device_by_label: dict[str, tuple[str, str]] = {}
        self._autostart_initial = settings_model.autostart_enabled()
        self._desktop_initial = settings_model.desktop_shortcut_enabled()
        self.theme = apply_theme(self.window, self.requested_mode)

        self._scale = max(1.0, self.window.winfo_fpixels("1i") / 96.0)
        geometry, min_size = scaled_window_geometry(
            self._scale,
            screen_width=self.window.winfo_screenwidth(),
            screen_height=self.window.winfo_screenheight(),
        )
        self._sidebar_width = round(SIDEBAR_WIDTH * self._scale)
        self.window.title(APP_TITLE)
        self.window.geometry(geometry)
        self.window.minsize(*min_size)
        self._build()
        self._populate()
        self._repaint()
        self.show_section(self.current_key)
        if self._config_hotkey_issues:
            roles = ", ".join(sorted({issue.role for issue in self._config_hotkey_issues}))
            self.set_status(t("warning.hotkey.config_reset").format(roles=roles), error=False)
        else:
            warnings = self._binding_warnings()
            if warnings:
                self.set_status(warnings[0][1], error=False)
        self.window.protocol("WM_DELETE_WINDOW", self.request_close)
        self.window.bind("<Escape>", lambda _event: self.request_close())

    # --------------------------------------------------------------- construction

    def _card(
        self, parent: ttk.Frame, title: str, subtitle: str = "", badge: str = ""
    ) -> ttk.Frame:
        border = ttk.Frame(parent, style="LVCardBorder.TFrame")
        border.pack(fill="x", pady=(0, SPACING["xs"]))
        card = ttk.Frame(border, style="LVCard.TFrame", padding=CARD_PADDING)
        card.pack(fill="x", expand=True)
        if badge:
            head = ttk.Frame(card, style="LVCard.TFrame")
            head.pack(fill="x")
            ttk.Label(head, text=title, style="LVCardTitle.TLabel").pack(side="left")
            ttk.Label(head, text=f"  {badge}  ", style="Badge.TLabel").pack(side="right")
        else:
            ttk.Label(card, text=title, style="LVCardTitle.TLabel").pack(anchor="w")
        if subtitle:
            label = ttk.Label(
                card,
                text=subtitle,
                style="LVCardMuted.TLabel",
                justify="left",
                wraplength=wrap_width_for(760),
            )
            label.pack(anchor="w", pady=(SPACING["xs"], SPACING["xs"]))
            self._wrap_labels.append(label)
        return card

    def _action(
        self,
        parent: tk.Widget,
        text: str,
        command: Callable[[], None],
        variant: str = "secondary",
    ) -> tk.Button:
        button = tk.Button(
            parent,
            text=text,
            bd=0,
            relief="flat",
            padx=BUTTON_PADDING[0],
            pady=BUTTON_PADDING[1],
            cursor="hand2",
            font="LV.Body",
            highlightthickness=0,
            command=command,
        )
        self._action_variants[button] = variant
        self._bind_focus(button)
        return button

    def _frame_options(self, button: tk.Button) -> dict[str, Any]:
        """Базовая (не focused) рамка для любой кнопки окна настроек."""
        colors = self.theme.colors
        variants = getattr(self, "_action_variants", {})
        segments = getattr(self, "segment_buttons", {})
        variant = next((item for key, item in variants.items() if key is button), None)
        if variant is not None:
            if str(button.cget("state")) == "disabled":
                return {
                    "highlightthickness": 0,
                    "highlightbackground": colors["card_alt"],
                    "highlightcolor": colors["card_alt"],
                }
            if variant == "secondary":
                return {
                    "highlightthickness": 2,
                    "highlightbackground": colors["control_border"],
                    "highlightcolor": colors["accent"],
                }
            if variant == "ghost":
                return {
                    "highlightthickness": 1,
                    "highlightbackground": colors["control_border"],
                    "highlightcolor": colors["accent"],
                }
            return {
                "highlightthickness": 0,
                "highlightbackground": colors["bg"],
                "highlightcolor": colors["accent"],
            }
        segment_key = next((key for key, item in segments.items() if item is button), None)
        if segment_key is not None:
            if segment_key == self.requested_mode:
                return {
                    "highlightthickness": 1,
                    "highlightbackground": colors["accent"],
                    "highlightcolor": colors["accent"],
                }
            return {
                "highlightthickness": 0,
                "highlightbackground": colors["card"],
                "highlightcolor": colors["accent"],
            }
        return {
            "highlightthickness": 0,
            "highlightbackground": colors["sidebar"],
            "highlightcolor": colors["accent"],
        }

    def _focus_frame(self, button: tk.Button, focused: bool) -> None:
        if focused and str(button.cget("state")) != "disabled":
            accent = self.theme.colors["accent"]
            button.configure(
                highlightthickness=2,
                highlightbackground=accent,
                highlightcolor=accent,
            )
            return
        button.configure(**self._frame_options(button))

    def _bind_focus(self, button: tk.Button) -> None:
        button.bind("<FocusIn>", lambda _event: self._focus_frame(button, True))
        button.bind("<FocusOut>", lambda _event: self._focus_frame(button, False))

    def _watch(self, variable: tk.Variable) -> None:
        variable.trace_add("write", lambda *_args: self._mark_dirty())

    def _build(self) -> None:
        colors = self.theme.colors
        shell = ttk.Frame(self.window, style="TFrame")
        shell.pack(fill="both", expand=True)

        self.sidebar = tk.Frame(shell, bg=colors["sidebar"], width=self._sidebar_width)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)
        self.sidebar_sep = tk.Frame(self.sidebar, bg=colors["border"], width=1)
        self.sidebar_sep.pack(side="right", fill="y")

        self.brand = tk.Frame(self.sidebar, bg=colors["sidebar"], padx=SPACING["lg"], pady=SPACING["lg"])
        self.brand.pack(fill="x")
        self._logo_photo = None
        try:
            logo_path = paths.resource_path("assets/app_icon_64.png")
            target = max(22, round(28 * self._scale))
            with Image.open(logo_path) as source:
                logo_image = source.convert("RGBA").resize(
                    (target, target), Image.Resampling.LANCZOS
                )
            self._logo_photo = ImageTk.PhotoImage(logo_image)
            self.logo = tk.Label(
                self.brand,
                image=self._logo_photo,
                bg=colors["sidebar"],
                bd=0,
                highlightthickness=0,
            )
        except (OSError, ValueError):
            self.logo = tk.Label(
                self.brand, text="\u25cf", bg=colors["sidebar"], fg=colors["accent"]
            )
        self.logo.pack(side="left")
        self.brand_title = tk.Label(
            self.brand, text=" GovoRun", bg=colors["sidebar"], fg=colors["sidebar_text"]
        )
        self.brand_title.pack(side="left")
        self.tagline = tk.Label(
            self.sidebar,
            text=t("app.tagline"),
            bg=colors["sidebar"],
            fg=colors["sidebar_muted"],
            anchor="w",
        )
        self.tagline.pack(fill="x", padx=SPACING["lg"], pady=(0, SPACING["md"]))
        self.brand_sep = tk.Frame(self.sidebar, bg=colors["border"], height=1)
        self.brand_sep.pack(fill="x", padx=SPACING["lg"], pady=(0, SPACING["lg"]))

        self.nav_frame = tk.Frame(self.sidebar, bg=colors["sidebar"], padx=SPACING["md"])
        self.nav_frame.pack(fill="x")
        self.nav_buttons: dict[str, tk.Button] = {}
        self.nav_bars: dict[str, tk.Frame] = {}
        self.nav_items: dict[str, tk.Frame] = {}
        for section in SECTIONS:
            item = tk.Frame(self.nav_frame, bg=colors["sidebar"])
            item.pack(fill="x", pady=(0, SPACING["xs"]))
            bar = tk.Frame(item, bg=colors["sidebar"], width=3)
            bar.pack(side="left", fill="y")
            button = tk.Button(
                item,
                text=section.label,
                bd=0,
                relief="flat",
                padx=NAV_PADDING[0],
                pady=SPACING["xs"],
                anchor="w",
                cursor="hand2",
                font="LV.Body",
                highlightthickness=0,
                command=lambda key=section.key: self.show_section(key),
            )
            button.pack(side="left", fill="x", expand=True)
            button.bind("<Enter>", lambda _event, key=section.key: self._hover_nav(key, True))
            button.bind("<Leave>", lambda _event, key=section.key: self._hover_nav(key, False))
            self._bind_focus(button)
            self.nav_buttons[section.key] = button
            self.nav_bars[section.key] = bar
            self.nav_items[section.key] = item

        self.content = ttk.Frame(shell, style="TFrame", padding=(CONTENT_PADDING, SPACING["lg"]))
        self.content.pack(side="left", fill="both", expand=True)

        header = tk.Frame(self.content, bg=colors["bg"])
        header.pack(fill="x", pady=(0, SPACING["md"]))
        self.header = header
        self.title_var = tk.StringVar(value=SECTIONS[0].label)
        self.header_title = tk.Label(
            header,
            textvariable=self.title_var,
            bg=colors["bg"],
            fg=colors["text"],
            font="LV.Title",
            anchor="w",
        )
        self.header_title.pack(anchor="w")
        self.header_subtitle = tk.Label(
            header,
            text=SECTIONS[0].description,
            bg=colors["bg"],
            fg=colors["status_text"],
            font="LV.Subtitle",
            justify="left",
            anchor="w",
        )
        self.header_subtitle.pack(anchor="w", pady=(SPACING["xs"], 0))
        self._wrap_labels.append(self.header_subtitle)

        # Футер пакется до body: иначе canvas с expand забирает всё место.
        self._build_footer()

        self.body = ttk.Frame(self.content, style="TFrame")
        self.body.pack(side="top", fill="both", expand=True)

        self.canvas = tk.Canvas(self.body, bg=colors["bg"], bd=0, highlightthickness=0)
        self.scrollbar = ttk.Scrollbar(self.body, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.viewport = ttk.Frame(self.canvas, style="TFrame")
        self._viewport_item = self.canvas.create_window((0, 0), window=self.viewport, anchor="nw")
        self.canvas.bind("<Configure>", self._on_canvas_configure)
        self.viewport.bind("<Configure>", self._on_viewport_configure)
        # Один биндинг на окно: события детей всплывают через bindtags, поэтому
        # колесо работает над карточками без Enter/Leave и bind_all.
        self.window.bind("<MouseWheel>", self._on_mousewheel)

        self.stack = ttk.Frame(self.viewport, style="TFrame")
        self.stack.pack(fill="both", expand=True)
        self.stack.grid_rowconfigure(0, weight=1)
        self.stack.grid_columnconfigure(0, weight=1)
        for section in SECTIONS:
            page = ttk.Frame(self.stack, style="TFrame")
            page.grid(row=0, column=0, sticky="nsew")
            page.grid_remove()
            self.pages[section.key] = page

        self._build_general()
        self._build_audio()
        self._build_model()
        self._build_hotkeys()
        self._build_text()
        self._build_injection()
        self._build_history()
        self._build_about()

    # ------------------------------------------------------------- widget helpers

    def _string(self, key: str) -> tk.StringVar:
        variable = tk.StringVar()
        self.vars[key] = variable
        self._watch(variable)
        return variable

    def _boolean(self, key: str) -> tk.BooleanVar:
        variable = tk.BooleanVar()
        self.vars[key] = variable
        self._watch(variable)
        return variable

    def _row(
        self, parent: ttk.Frame, label: str, factory: Callable[[ttk.Frame], tk.Widget]
    ) -> tuple[ttk.Frame, tk.Widget]:
        """Строка «подпись + контрол»; контрол создаётся внутри строки."""
        row = ttk.Frame(parent, style="LVCard.TFrame")
        row.pack(fill="x", pady=6)
        ttk.Label(row, text=label, style="LVCardMuted.TLabel", width=22, anchor="w").pack(side="left")
        widget = factory(row)
        if isinstance(widget, ttk.Spinbox):
            widget.configure(style="Card.TSpinbox")
        elif isinstance(widget, ttk.Entry):
            widget.configure(style="Card.TEntry")
        if isinstance(widget, NumberField):
            # Степпер не растягиваем: рабочая ширина 96–140 px.
            widget.pack(side="left", padx=(SPACING["sm"], 0))
        else:
            widget.pack(side="left", fill="x", expand=True, padx=(SPACING["sm"], 0))
        return row, widget

    def _select(
        self,
        parent: tk.Misc,
        values: Iterable[str],
        variable: tk.StringVar,
        *,
        on_change: Callable[[str], None] | None = None,
        width: int = 36,
        display: Callable[[str], str] | None = None,
    ) -> Select:
        """Select с шрифтом окна; список ведёт _repaint при смене темы."""
        control = Select(
            parent,
            colors=self.theme.colors,
            font=(self.theme.ui_font, 11),
            values=values,
            variable=variable,
            on_change=on_change,
            width=width,
            display=display,
        )
        self._selects.append(control)
        return control

    def _field(
        self, parent: tk.Misc, variable: tk.Variable, *, width: int = 24, state: str = "normal"
    ) -> Field:
        """Field с шрифтом окна; список ведёт _repaint при смене темы."""
        control = Field(
            parent,
            colors=self.theme.colors,
            font=(self.theme.ui_font, 11),
            textvariable=variable,
            width=width,
            state=state,
        )
        self._fields.append(control)
        return control

    def _number(
        self, key: str, minimum: int, maximum: int, step: int = 1
    ) -> Callable[[ttk.Frame], NumberField]:
        variable = self._string(key)

        def factory(parent: ttk.Frame) -> NumberField:
            field = NumberField(
                parent,
                colors=self.theme.colors,
                font=(self.theme.ui_font, 11),
                textvariable=variable,
                minimum=minimum,
                maximum=maximum,
                step=step,
            )
            self.widgets[key] = field
            self._numbers.append(field)
            return field

        return factory

    def _check(self, parent: ttk.Frame, key: str, text: str) -> Switch:
        check = Switch(
            parent,
            colors=self.theme.colors,
            font=(self.theme.ui_font, 11),
            text=text,
            variable=self._boolean(key),
        )
        check.pack(anchor="w", pady=SPACING["xs"])
        self.widgets[key] = check
        self._switches.append(check)
        return check

    def _readonly(self, parent: ttk.Frame, label: str, value: str) -> None:
        row = ttk.Frame(parent, style="LVCard.TFrame")
        row.pack(fill="x", pady=6)
        ttk.Label(row, text=label, style="LVCardMuted.TLabel", width=22, anchor="w").pack(side="left")
        ttk.Label(row, text=value, style="LVCardValue.TLabel", anchor="w").pack(side="left", padx=(SPACING["sm"], 0))

    def _sensitive_text_options(self) -> dict[str, Any]:
        """Поверхность и выделение списка чувствительных приложений."""
        colors = self.theme.colors
        return {
            "bg": colors["card_alt"],
            "fg": colors["text"],
            "insertbackground": colors["text"],
            "relief": "flat",
            "highlightthickness": 1,
            "highlightbackground": colors["control_border"],
            "highlightcolor": colors["accent"],
            "selectbackground": colors["accent"],
            "selectforeground": "#FFFFFF",
            "padx": SPACING["sm"],
            "pady": SPACING["sm"],
            "font": (self.theme.mono_font, 10),
        }

    # ------------------------------------------------------------------- sections

    def _build_general(self) -> None:
        page = self.pages["general"]
        appearance = self._card(page, t("card.appearance"), t("card.appearance.sub"))
        self.vars["theme"] = tk.StringVar()
        self.theme_row = ttk.Frame(appearance, style="LVCard.TFrame")
        self.theme_row.pack(fill="x", pady=(SPACING["sm"], 0), ipadx=3, ipady=3)
        self.theme_control = Segmented(
            self.theme_row,
            colors=self.theme.colors,
            font=(self.theme.ui_font, 11),
            options=THEME_CHOICES,
            variable=self.vars["theme"],
            on_change=lambda value: self.set_theme(value, mark_dirty=True),
            variant="surface",
        )
        self.theme_control.pack(fill="x")
        self.segment_buttons: dict[str, tk.Label] = self.theme_control.buttons

        behavior = self._card(page, t("card.behavior"), t("card.behavior.sub"))
        self._check(behavior, "sounds", t("check.sounds"))
        self._check(behavior, "autostart", t("check.autostart"))
        self._check(behavior, "desktop_shortcut", t("check.desktop_shortcut"))

    def _build_audio(self) -> None:
        page = self.pages["audio"]
        card = self._card(page, t("card.audio.device"), t("card.audio.device.sub"))
        device_variable = self._string("audio_device_label")
        _row, device = self._row(
            card,
            t("label.mic"),
            lambda parent: self._select(parent, (), device_variable),
        )
        self.widgets["audio_device_label"] = device

        level_row = ttk.Frame(card, style="LVCard.TFrame")
        level_row.pack(fill="x", pady=(SPACING["sm"], 0))
        ttk.Label(
            level_row, text=t("label.mic_level"), style="LVCardMuted.TLabel", width=22, anchor="w"
        ).pack(side="left")
        self.mic_level_var = tk.StringVar(value=t("state.mic_unknown"))
        ttk.Label(
            level_row, textvariable=self.mic_level_var, style="LVCardValue.TLabel", anchor="w"
        ).pack(side="left", padx=(SPACING["sm"], 0))
        self.mic_meter = LevelMeter(
            level_row, colors=self.theme.colors, width=180, height=14
        )
        self.mic_meter.pack(side="left", padx=(SPACING["sm"], 0))

        mic_actions = ttk.Frame(card, style="LVCard.TFrame")
        mic_actions.pack(fill="x", pady=(SPACING["xs"], 0))
        self.mic_test_button = self._action(
            mic_actions, t("button.test_mic"), self._test_mic
        )
        self.mic_test_button.pack(side="left")
        hint = ttk.Label(
            mic_actions,
            text=t("hint.mic_test"),
            style="LVCardMuted.TLabel",
            justify="left",
            wraplength=wrap_width_for(700),
        )
        hint.pack(side="left", padx=(SPACING["sm"], 0))
        self._wrap_labels.append(hint)

        options = self._card(page, t("card.audio.checks"), t("card.audio.checks.sub"))
        self._check(options, "prefer_communication_device", t("check.prefer_communication"))
        self._check(options, "detect_muted_mic", t("check.detect_muted"))

    def _build_model(self) -> None:
        page = self.pages["model"]
        info = self._card(page, t("card.model.info"), t("card.model.info.sub"))
        name, model_path = model_info()
        self._readonly(info, t("label.name"), name)

        path_row = ttk.Frame(info, style="LVCard.TFrame")
        path_row.pack(fill="x", pady=6)
        ttk.Label(
            path_row, text=t("label.path"), style="LVCardMuted.TLabel", width=22, anchor="w"
        ).pack(side="left")
        self.model_path_label = ttk.Label(
            path_row, text=shorten_path(model_path), style="LVCardValue.TLabel", anchor="w"
        )
        self.model_path_label.pack(side="left", padx=(SPACING["sm"], 0))
        self.model_path_label.bind("<Enter>", lambda _event: self._hover_status_enter(model_path))
        self.model_path_label.bind("<Leave>", lambda _event: self._hover_status_leave())

        status_row = ttk.Frame(info, style="LVCard.TFrame")
        status_row.pack(fill="x", pady=6)
        ttk.Label(
            status_row, text=t("label.status"), style="LVCardMuted.TLabel", width=22, anchor="w"
        ).pack(side="left")
        self.model_badge_var = tk.StringVar(value=t("state.model_unknown"))
        self.model_badge = tk.Label(
            status_row,
            textvariable=self.model_badge_var,
            font="LV.Small",
            padx=SPACING["sm"],
            pady=2,
            bd=0,
            relief="flat",
        )
        self.model_badge.pack(side="left", padx=(SPACING["sm"], SPACING["sm"]))
        self.model_status_var = tk.StringVar(value=t("state.model_unknown"))
        try:
            path_present = bool(model_path) and model_path != "—" and Path(
                str(model_path)
            ).is_dir()
        except (OSError, TypeError, ValueError):
            path_present = False
        if not path_present:
            self.model_status_var.set(t("model.state.missing"))
        detail = ttk.Label(
            status_row,
            textvariable=self.model_status_var,
            style="LVCardValue.TLabel",
            anchor="w",
            justify="left",
            wraplength=wrap_width_for(430),
        )
        detail.pack(side="left", fill="x", expand=True)
        self._wrap_labels.append(detail)
        self._set_model_badge(
            t("model.state.missing") if not path_present else t("state.model_unknown"),
            "missing" if not path_present else "unknown",
        )

        model_actions = ttk.Frame(info, style="LVCard.TFrame")
        model_actions.pack(fill="x", pady=(SPACING["sm"], 0))
        self.model_download_button = self._action(
            model_actions, t("button.download_model"), self._download_model
        )
        self.model_download_button.pack(side="left")
        self.model_check_button = self._action(
            model_actions, t("button.check_model"), self._check_model
        )
        self.model_check_button.pack(side="left", padx=SPACING["sm"])
        self.model_button = self._action(
            model_actions, t("button.open_model"), self._open_model_folder
        )
        self.model_button.pack(side="left", padx=SPACING["sm"])

        runtime = self._card(page, t("card.model.runtime"), t("card.model.runtime.sub"))
        threads_var = self._string("threads")
        _row, threads = self._row(
            runtime,
            t("label.threads"),
            lambda parent: self._select(
                parent,
                ("auto",) + tuple(str(i) for i in range(1, 9)),
                threads_var,
                width=10,
                display=lambda value: t("threads.auto") if value == "auto" else value,
            ),
        )
        self.widgets["threads"] = threads
        self._model_hint(runtime, t("hint.threads"))
        self._row(
            runtime,
            t("label.chunk"),
            self._number(
                "max_chunk_seconds", settings_model.CHUNK_MIN, settings_model.CHUNK_MAX
            ),
        )
        self._model_hint(runtime, t("hint.chunk"))
        self._row(
            runtime,
            t("label.unload"),
            self._number(
                "unload_after_minutes", settings_model.UNLOAD_MIN, settings_model.UNLOAD_MAX
            ),
        )
        self._model_hint(runtime, t("hint.unload"))

    def _model_hint(self, parent: ttk.Frame, text: str) -> None:
        label = ttk.Label(
            parent,
            text=text,
            style="LVCardMuted.TLabel",
            justify="left",
            wraplength=wrap_width_for(700),
        )
        label.pack(anchor="w", pady=(0, SPACING["xs"]))
        self._wrap_labels.append(label)

    def _set_model_badge(self, text: str, tone: str) -> None:
        self._model_tone = tone
        self.model_badge_var.set(text)
        self._paint_model_badge()

    def _paint_model_badge(self) -> None:
        if not hasattr(self, "model_badge"):
            return
        colors = self.theme.colors
        tone = getattr(self, "_model_tone", "unknown")
        if tone == "ready":
            bg, fg = colors["sidebar_active"], colors["sidebar_active_text"]
        elif tone in {"broken", "missing"}:
            bg, fg = colors["card_alt"], colors["recording"]
        elif tone == "checking":
            bg, fg = colors["card_alt"], colors["status_text"]
        else:
            bg, fg = colors["card_alt"], colors["muted"]
        self.model_badge.configure(bg=bg, fg=fg)

    def _build_hotkeys(self) -> None:
        page = self.pages["hotkeys"]
        self._hotkey_fields = (
            ("push_to_talk", t("hotkey.push_to_talk")),
            ("toggle", t("hotkey.toggle")),
            ("cancel", t("hotkey.cancel")),
            ("copy_last", t("hotkey.copy_last")),
            ("quit", t("hotkey.quit")),
        )
        self.mouse_vars: dict[str, tk.StringVar] = {}
        self.type_vars: dict[str, tk.StringVar] = {}
        self._binding_key_frames: dict[str, tuple[ttk.Frame, Select]] = {}
        self._binding_snapshots: dict[str, str] = {}

        modes = self._card(
            page,
            t("card.hotkeys.modes"),
            t("card.hotkeys.modes.sub"),
        )
        self._hotkey_mode_header(
            modes,
            t("hotkey.push_to_talk"),
            t("hint.hotkey.hold"),
        )
        self._binding_row(modes, "push_to_talk", t("label.hotkey_key"), optional=False)
        self._binding_row(
            modes,
            "push_to_talk_alt",
            t("label.mouse_hold"),
            optional=True,
        )
        ttk.Separator(modes, orient="horizontal", style="Card.TSeparator").pack(
            fill="x", pady=SPACING["md"]
        )
        self._hotkey_mode_header(
            modes,
            t("hotkey.toggle"),
            t("hint.hotkey.toggle"),
        )
        self._binding_row(modes, "toggle", t("label.hotkey_key"), optional=True)
        both_hint = ttk.Label(
            modes,
            text=t("hint.hotkey.both"),
            style="LVCardMuted.TLabel",
            justify="left",
            wraplength=wrap_width_for(700),
        )
        both_hint.pack(anchor="w", pady=(SPACING["sm"], 0))
        self._wrap_labels.append(both_hint)
        safe_hint = ttk.Label(
            modes,
            text=t("hint.hotkey.safe"),
            style="LVCardMuted.TLabel",
            justify="left",
            wraplength=wrap_width_for(700),
        )
        safe_hint.pack(anchor="w", pady=(SPACING["xs"], 0))
        self._wrap_labels.append(safe_hint)

        actions = self._card(
            page,
            t("card.hotkeys.actions"),
            t("card.hotkeys.actions.sub"),
        )
        for key, label in (
            ("cancel", t("hotkey.cancel")),
            ("copy_last", t("hotkey.copy_last")),
            ("quit", t("hotkey.quit")),
        ):
            self._readonly_hotkey_row(actions, key, label)

        advanced = self._card(
            page,
            t("card.hotkeys.advanced"),
            t("card.hotkeys.advanced.sub"),
        )
        self._row(
            advanced,
            t("label.hold"),
            self._number("hold_ms", settings_model.HOLD_MIN, settings_model.HOLD_MAX),
        )
        hold_hint = ttk.Label(
            advanced,
            text=t("hint.hotkey.hold.ms"),
            style="LVCardMuted.TLabel",
            justify="left",
            wraplength=wrap_width_for(700),
        )
        hold_hint.pack(anchor="w", pady=(SPACING["xs"], 0))
        self._wrap_labels.append(hold_hint)
        capture_hint = ttk.Label(
            advanced,
            text=t("hint.hotkey_capturing"),
            style="LVCardMuted.TLabel",
            justify="left",
            wraplength=wrap_width_for(700),
        )
        capture_hint.pack(anchor="w", pady=(SPACING["xs"], 0))
        self._wrap_labels.append(capture_hint)

    def _hotkey_mode_header(self, parent: ttk.Frame, title: str, description: str) -> None:
        ttk.Label(
            parent,
            text=title,
            style="LVCardLabel.TLabel",
            font=(self.theme.ui_font, 11, "bold"),
            anchor="w",
        ).pack(fill="x")
        label = ttk.Label(
            parent,
            text=description,
            style="LVCardMuted.TLabel",
            justify="left",
            anchor="w",
            wraplength=wrap_width_for(700),
        )
        label.pack(fill="x", pady=(2, SPACING["xs"]))
        self._wrap_labels.append(label)

    def _binding_type_display(self, value: str) -> str:
        return {
            "keyboard": t("binding.keyboard"),
            "mouse": t("binding.mouse"),
            "none": t("binding.none"),
        }.get(value, value)

    def _binding_row(
        self,
        parent: ttk.Frame,
        role: str,
        label: str,
        *,
        optional: bool,
    ) -> None:
        row = ttk.Frame(parent, style="LVCard.TFrame")
        row.pack(fill="x", pady=(4, 2))
        ttk.Label(
            row, text=label, style="LVCardMuted.TLabel", width=30, anchor="w"
        ).pack(side="left")
        type_var = tk.StringVar(value="keyboard" if not optional else "none")
        self.type_vars[role] = type_var
        values = ("keyboard", "mouse") + (("none",) if optional else ())
        type_select = self._select(
            row,
            values,
            type_var,
            on_change=lambda value, name=role: self._change_binding_type(name, value),
            width=12,
            display=self._binding_type_display,
        )
        type_select.pack(side="left", padx=(SPACING["sm"], 0))
        self.widgets[f"{role}_type"] = type_select

        key_frame = ttk.Frame(row, style="LVCard.TFrame")
        key_var = self._string(role)
        field = self._field(key_frame, key_var, width=18, state="readonly")
        field.pack(side="left")
        self.widgets[role] = field
        capture = self._action(
            key_frame, t("button.capture"), lambda name=role: self._capture_hotkey(name)
        )
        capture.configure(padx=SPACING["sm"])
        capture.pack(side="left", padx=(SPACING["sm"], 0))
        if optional:
            clear = self._action(
                key_frame,
                t("button.clear_hotkey"),
                lambda name=role: self._clear_hotkey(name),
            )
            clear.configure(padx=SPACING["sm"])
            clear.pack(side="left", padx=(SPACING["xs"], 0))

        mouse_var = tk.StringVar()
        self.mouse_vars[role] = mouse_var
        self._watch(mouse_var)
        mouse = self._select(
            row,
            MOUSE_HOTKEYS,
            mouse_var,
            on_change=lambda value, name=role: self._select_mouse_binding(name, value),
            width=18,
            display=lambda value: MOUSE_LABELS.get(value, value),
        )
        self.widgets[f"{role}_mouse"] = mouse
        self._binding_key_frames[role] = (key_frame, mouse)
        self._binding_snapshots[role] = ""
        self._sync_binding_widgets(role)

    def _readonly_hotkey_row(self, parent: ttk.Frame, key: str, label: str) -> None:
        row = ttk.Frame(parent, style="LVCard.TFrame")
        row.pack(fill="x", pady=(4, 2))
        ttk.Label(
            row, text=label, style="LVCardMuted.TLabel", width=30, anchor="w"
        ).pack(side="left")
        field = self._field(row, self._string(key), width=22, state="readonly")
        field.pack(side="left", padx=(SPACING["sm"], 0))
        self.widgets[key] = field

    def _sync_binding_widgets(self, role: str) -> None:
        controls = self._binding_key_frames.get(role)
        if controls is None:
            return
        key_frame, mouse = controls
        key_frame.pack_forget()
        mouse.pack_forget()
        selected = self.type_vars[role].get()
        if selected == "keyboard":
            key_frame.pack(side="left", fill="x", expand=True, padx=(SPACING["sm"], 0))
        elif selected == "mouse":
            mouse.pack(side="left", fill="x", expand=True, padx=(SPACING["sm"], 0))

    def _change_binding_type(self, role: str, selected: str) -> None:
        if selected == "none" and role not in ("push_to_talk_alt", "toggle"):
            return
        if selected == "keyboard":
            value = self._binding_snapshots.get(role, "")
            if value and hs.parse(value).is_mouse:
                value = ""
            if not value and role == "push_to_talk":
                value = "f9"
            if value:
                self._apply_binding(role, value)
            else:
                self.type_vars[role].set("keyboard")
                self.vars[role].set("")
                self.mouse_vars[role].set("")
                self._binding_snapshots[role] = ""
                self._sync_binding_widgets(role)
                self._mark_dirty()
        elif selected == "mouse":
            current = self._binding_snapshots.get(role, "")
            value = current if current.startswith("mouse_") else MOUSE_HOTKEYS[0]
            self._apply_binding(role, value)
        else:
            self._set_binding_ui(role, "")
            self._mark_dirty()

    def _select_mouse_binding(self, role: str, value: str) -> None:
        self._apply_binding(role, value)

    def _set_binding_ui(self, role: str, value: str | None) -> None:
        canonical_value = "" if value is None else str(value)
        if canonical_value:
            try:
                binding = hs.parse(canonical_value)
                if binding.is_mouse:
                    selected = "mouse"
                    mouse_value = binding.text
                else:
                    selected = "keyboard"
                    mouse_value = ""
            except HotkeyError:
                selected, canonical_value, mouse_value = "none", "", ""
        else:
            selected, mouse_value = ("none" if role in ("push_to_talk_alt", "toggle") else "keyboard"), ""
        self.type_vars[role].set(selected)
        self.vars[role].set(canonical_value)
        self.mouse_vars[role].set(mouse_value)
        self._binding_snapshots[role] = canonical_value
        self._sync_binding_widgets(role)

    def _current_binding(self, role: str) -> str | None:
        raw = str(self.vars.get(role).get()) if role in self.vars else ""
        return raw or None

    def _binding_warnings(self) -> list[tuple[str, str]]:
        result: list[tuple[str, str]] = []
        for role in ("push_to_talk", "push_to_talk_alt", "toggle"):
            value = self._current_binding(role)
            if value is None:
                continue
            for warning in hs.warnings(value):
                result.append((role, warning.message))
        return result

    def _validate_live_binding(self, role: str, value: str) -> tuple[str | None, str | None]:
        normalized, error = hs.validate(role, value)
        if error is not None:
            return None, error
        for other in ("push_to_talk", "push_to_talk_alt", "toggle"):
            if other == role:
                continue
            if hs.conflicts(normalized, self._current_binding(other)):
                label = hs.format_binding(normalized) if normalized else "Эта привязка"
                return (
                    None,
                    f"{label}: уже используется другим режимом записи.",
                )
        return normalized, None

    def _apply_binding(self, role: str, value: str) -> None:
        normalized, error = self._validate_live_binding(role, value)
        if error is not None:
            self._set_binding_ui(role, self._binding_snapshots.get(role, ""))
            self.set_status(error, error=True)
            return
        self._set_binding_ui(role, normalized)
        warnings = hs.warnings(normalized) if normalized else ()
        if warnings:
            self.set_status(warnings[0].message, error=False)
        else:
            self._mark_dirty()

    def _build_filler_table(self, parent: ttk.Frame) -> None:
        """Три режима слова-паразитов: режим / значение / эффект."""
        table = ttk.Frame(parent, style="LVCard.TFrame")
        table.pack(fill="x", pady=(SPACING["sm"], 0))
        table.columnconfigure(0, weight=0, minsize=110)
        table.columnconfigure(1, weight=0, minsize=90)
        table.columnconfigure(2, weight=1)

        ttk.Label(
            table,
            text=t("filler.table.title"),
            style="LVCardLabel.TLabel",
            anchor="w",
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))

        headers = (
            t("filler.table.ui"),
            t("filler.table.value"),
            t("filler.table.effect"),
        )
        for column, text in enumerate(headers):
            ttk.Label(
                table,
                text=text,
                style="LVCardLabel.TLabel",
                anchor="w",
            ).grid(row=1, column=column, sticky="w", padx=(0, 12), pady=(0, 4))

        ttk.Separator(
            table, orient="horizontal", style="Card.TSeparator"
        ).grid(row=2, column=0, columnspan=3, sticky="ew", pady=(0, 4))

        rows = (
            (t("filler.off"), "off", t("filler.off.effect")),
            (t("filler.soft"), "soft", t("filler.soft.effect")),
            (t("filler.aggressive"), "aggressive", t("filler.aggressive.effect")),
        )
        for row, (label, value, effect) in enumerate(rows, start=3):
            ttk.Label(
                table, text=label, style="LVCardLabel.TLabel", anchor="w"
            ).grid(row=row, column=0, sticky="nw", padx=(0, 12), pady=3)
            ttk.Label(
                table, text=value, style="LVCardValue.TLabel", anchor="w"
            ).grid(row=row, column=1, sticky="nw", padx=(0, 12), pady=3)
            ttk.Label(
                table,
                text=effect,
                style="LVCardMuted.TLabel",
                justify="left",
                wraplength=wrap_width_for(430),
                anchor="w",
            ).grid(row=row, column=2, sticky="nw", pady=3)

    def _build_text(self) -> None:
        page = self.pages["text"]
        clean = self._card(page, t("card.text.clean"), t("card.text.clean.sub"))
        filler_var = self._string("clean_fillers")
        _row, filler = self._row(
            clean,
            t("label.filter"),
            lambda parent: self._select(
                parent,
                tuple(label for _value, label in FILLER_CHOICES),
                filler_var,
                width=22,
            ),
        )
        self.widgets["clean_fillers"] = filler
        self._build_filler_table(clean)

        dictionary = self._card(page, t("card.text.dictionary"), t("card.text.dictionary.sub"))
        enabled_var = self._string("dictionary_enabled")
        _row, enabled = self._row(
            dictionary,
            t("label.dictionary_enabled"),
            lambda parent: Segmented(
                parent,
                colors=self.theme.colors,
                font=(self.theme.ui_font, 11),
                options=(
                    ("on", t("dictionary.enabled")),
                    ("off", t("dictionary.disabled")),
                ),
                variable=enabled_var,
                on_change=lambda _value: self._sync_dictionary_state(),
                variant="surface",
            ),
        )
        self.widgets["dictionary_enabled"] = enabled
        enabled_var.trace_add("write", lambda *_args: self._sync_dictionary_state())
        path_var = self._string("dictionary_path")
        _row, path = self._row(
            dictionary,
            t("label.dictionary"),
            lambda parent: self._field(parent, path_var, width=42, state="readonly"),
        )
        self.widgets["dictionary_path"] = path
        path.entry.bind(
            "<Enter>",
            lambda _event: self._hover_status_enter(
                self.vars["dictionary_path"].get() or t("value.not_set")
            ),
        )
        path.entry.bind("<Leave>", lambda _event: self._hover_status_leave())
        actions = ttk.Frame(dictionary, style="LVCard.TFrame")
        actions.pack(fill="x", pady=(SPACING["sm"], 0))
        self.actions = actions
        browse = self._action(actions, t("button.browse"), self._browse_dictionary)
        browse.pack(side="left")
        edit = self._action(actions, t("button.edit_dictionary"), self._edit_dictionary)
        edit.pack(side="left", padx=SPACING["sm"])
        clear = self._action(actions, t("button.clear"), self._clear_dictionary)
        clear.pack(side="left")
        self.dictionary_hint = ttk.Label(
            dictionary,
            text=t("hint.dictionary"),
            style="LVCardMuted.TLabel",
            justify="left",
            wraplength=wrap_width_for(700),
        )
        self.dictionary_hint.pack(anchor="w", pady=(SPACING["sm"], 0))
        self._wrap_labels.append(self.dictionary_hint)

    def _build_injection(self) -> None:
        page = self.pages["injection"]
        card = self._card(page, t("card.injection.profiles"), t("card.injection.profiles.sub"))
        self._check(card, "app_profiles", t("check.app_profiles"))
        profiles_hint = ttk.Label(
            card,
            text=t("hint.app_profiles"),
            style="LVCardMuted.TLabel",
            justify="left",
            wraplength=wrap_width_for(700),
        )
        profiles_hint.pack(anchor="w", pady=(SPACING["xs"], 0))
        self._wrap_labels.append(profiles_hint)

        sensitive = self._card(
            page,
            t("card.injection.sensitive"),
            t("card.injection.sensitive.sub"),
        )
        self.sensitive_text = tk.Text(
            sensitive, height=7, wrap="none", **self._sensitive_text_options()
        )
        self.sensitive_text.configure(state="normal")
        self.sensitive_text.pack(fill="both", expand=True)
        self.sensitive_text.bind("<FocusIn>", self._hide_sensitive_placeholder)
        self.sensitive_text.bind("<FocusOut>", self._restore_sensitive_placeholder)
        self.sensitive_text.bind("<KeyRelease>", lambda _event: self._mark_dirty())

        sensitive_actions = ttk.Frame(sensitive, style="LVCard.TFrame")
        sensitive_actions.pack(fill="x", pady=(SPACING["sm"], 0))
        add_sensitive = self._action(
            sensitive_actions, t("button.add_sensitive"), self._add_sensitive_app
        )
        add_sensitive.pack(side="left")
        remove_sensitive = self._action(
            sensitive_actions, t("button.remove_sensitive"), self._remove_sensitive_app
        )
        remove_sensitive.pack(side="left", padx=SPACING["sm"])
        sensitive_hint = ttk.Label(
            sensitive,
            text=t("hint.sensitive_editable"),
            style="LVCardMuted.TLabel",
            justify="left",
            wraplength=wrap_width_for(700),
        )
        sensitive_hint.pack(anchor="w", pady=(SPACING["xs"], 0))
        self._wrap_labels.append(sensitive_hint)

    def _sensitive_text_content(self) -> str:
        if getattr(self, "_sensitive_placeholder", False):
            return ""
        return self.sensitive_text.get("1.0", "end-1c")

    def _hide_sensitive_placeholder(self, _event: Any = None) -> None:
        if not getattr(self, "_sensitive_placeholder", False):
            return
        self.sensitive_text.delete("1.0", "end")
        self._sensitive_placeholder = False
        self.sensitive_text.configure(fg=self.theme.colors["text"])

    def _restore_sensitive_placeholder(self, _event: Any = None) -> None:
        if self.sensitive_text.get("1.0", "end-1c").strip():
            return
        self._sensitive_placeholder = True
        self.sensitive_text.delete("1.0", "end")
        self.sensitive_text.insert("1.0", t("hint.sensitive_placeholder"))
        self.sensitive_text.configure(fg=self.theme.colors["muted"])

    def _set_sensitive_text(self, text: str) -> None:
        self.sensitive_text.delete("1.0", "end")
        self._sensitive_placeholder = False
        if text:
            self.sensitive_text.insert("1.0", text)
            self.sensitive_text.configure(fg=self.theme.colors["text"])
        else:
            self._restore_sensitive_placeholder()

    def _add_sensitive_app(self) -> None:
        name = simpledialog.askstring(
            t("dialog.add_sensitive"),
            t("dialog.add_sensitive.prompt"),
            parent=self.window,
        )
        if name is None:
            return
        name = name.strip()
        if not name or any(ch in name for ch in "\r\n\t"):
            self.set_status(t("status.sensitive_invalid"), error=True)
            return
        if "." not in name:
            name += ".exe"
        existing = {
            line.strip().casefold()
            for line in self._sensitive_text_content().splitlines()
            if line.strip()
        }
        if name.casefold() in existing:
            self.set_status(t("status.sensitive_duplicate"), error=True)
            return
        self._hide_sensitive_placeholder()
        current = self._sensitive_text_content().rstrip()
        insert = ("\n" if current else "") + name
        self.sensitive_text.insert("end", insert)
        self._mark_dirty()
        self.sensitive_text.see("end")

    def _remove_sensitive_app(self) -> None:
        try:
            start = self.sensitive_text.index("sel.first")
            end = self.sensitive_text.index("sel.last")
        except tk.TclError:
            self.set_status(t("status.sensitive_select"), error=True)
            return
        start = self.sensitive_text.index(f"{start} linestart")
        end = self.sensitive_text.index(f"{end} lineend + 1c")
        self.sensitive_text.delete(start, end)
        self._mark_dirty()

    def _build_history(self) -> None:
        page = self.pages["history"]
        card = self._card(page, t("card.history"), t("card.history.sub"))
        self._check(card, "history_enabled", t("check.history_enabled"))
        _row, max_entries = self._row(
            card,
            t("label.history_max_entries"),
            self._number(
                "history_max_entries",
                settings_model.HISTORY_ENTRIES_MIN,
                settings_model.HISTORY_ENTRIES_MAX,
            ),
        )
        _row, retention_days = self._row(
            card,
            t("label.history_retention_days"),
            self._number(
                "history_retention_days",
                settings_model.HISTORY_RETENTION_MIN,
                settings_model.HISTORY_RETENTION_MAX,
            ),
        )
        actions = ttk.Frame(card, style="LVCard.TFrame")
        actions.pack(fill="x", pady=(SPACING["sm"], 0))
        self.clear_history_button = self._action(
            actions, t("button.clear_history"), self._clear_history
        )
        self.clear_history_button.pack(side="left")
        self.history_number_fields = (max_entries, retention_days)
        self.vars["history_enabled"].trace_add("write", self._on_history_enabled_change)
        self._sync_history_enabled()

    def _sync_history_enabled(self) -> None:
        """Поля ввода активны только при включённой истории; значения не трогаем."""
        state = "normal" if bool(self.vars["history_enabled"].get()) else "disabled"
        for field in self.history_number_fields:
            field.configure_state(state)

    def _on_history_enabled_change(self, *_args: Any) -> None:
        self._sync_history_enabled()
        self._refresh_history_clear()

    def _refresh_history_clear(self) -> None:
        if bool(self.vars["history_enabled"].get()):
            state = clear_history_state(history_count())
        else:
            state = "disabled"
        self.clear_history_button.configure(state=state)
        self._paint_button(self.clear_history_button)

    def _build_about(self) -> None:
        page = self.pages["about"]
        card = self._card(page, t("card.about"), t("card.about.sub"))
        self._readonly(card, t("label.version"), __version__)
        self._readonly(card, t("label.release_date"), __release_date__)
        self._readonly(card, t("label.author"), __author__)
        self._readonly(card, t("label.contact"), __contact__)
        self._readonly(card, t("label.price"), t("value.free"))
        name, _path = model_info()
        self._readonly(card, t("label.model"), name)
        self._readonly(card, t("label.mode"), t("mode.offline"))
        self._readonly(card, t("label.licenses"), t("value.mit"))

        legal = ttk.Frame(card, style="LVCard.TFrame")
        legal.pack(fill="x", pady=(SPACING["sm"], 0))
        self._action(
            legal,
            t("button.open_license"),
            lambda: self._open_legal("LICENSE"),
        ).pack(side="left")
        self._action(
            legal,
            t("button.open_notices"),
            lambda: self._open_legal("THIRD_PARTY_NOTICES.txt"),
        ).pack(side="left", padx=SPACING["sm"])
        self._action(
            legal,
            t("button.open_disclaimer"),
            lambda: self._open_legal("DISCLAIMER.md"),
        ).pack(side="left")
        self._action(
            legal,
            t("button.open_privacy"),
            lambda: self._open_legal("PRIVACY.md"),
        ).pack(side="left", padx=SPACING["sm"])

        actions = ttk.Frame(card, style="LVCard.TFrame")
        actions.pack(fill="x", pady=(SPACING["sm"], 0))
        self.support_report_button = self._action(
            actions, t("button.support_report"), self._save_support_report
        )
        self.support_report_button.pack(side="left")
        support_hint = ttk.Label(
            card,
            text=t("hint.support"),
            style="LVCardMuted.TLabel",
            justify="left",
            wraplength=wrap_width_for(700),
        )
        support_hint.pack(anchor="w", pady=(SPACING["sm"], 0))
        self._wrap_labels.append(support_hint)

    def _open_legal(self, name: str) -> None:
        path = paths.resource_path(name)
        if not path.is_file():
            self.set_status(t("status.legal_open_failed"), error=True)
            return
        try:
            os.startfile(str(path))  # noqa: S606 — Windows, пользовательский вызов
        except OSError:
            self.set_status(t("status.legal_open_failed"), error=True)
            return
        self.set_status(t("status.legal_opened"))

    def _build_footer(self) -> None:
        self.footer = tk.Frame(self.content, bg=self.theme.colors["card_alt"])
        self.footer.pack(fill="x", side="bottom", pady=(SPACING["sm"], 0))
        self.status_dot = tk.Label(
            self.footer,
            text="●",
            bg=self.theme.colors["card_alt"],
            fg=self.theme.colors["accent"],
            font="LV.Body",
        )
        self.status_dot.pack(side="left", padx=(SPACING["md"], 0), pady=SPACING["sm"])
        self.status_var = tk.StringVar(value=STATUS_IDLE)
        self.status_label = ttk.Label(
            self.footer, textvariable=self.status_var, style="Status.TLabel", anchor="w", width=0
        )
        self.status_label.pack(side="left", fill="x", expand=True)
        self.save_button = self._action(self.footer, t("button.save"), self.save, variant="accent")
        self.save_button.pack(side="right", pady=SPACING["xs"])
        self.cancel_button = self._action(self.footer, t("button.cancel"), self.cancel, variant="ghost")
        self.cancel_button.pack(side="right", padx=(0, SPACING["sm"]), pady=SPACING["xs"])
        self.defaults_button = self._action(
            self.footer, t("button.defaults"), self.reset_defaults, variant="ghost"
        )
        self.defaults_button.pack(side="right", padx=(0, SPACING["sm"]), pady=SPACING["xs"])

    # ------------------------------------------------------------------- painting

    def _paint_button(self, button: tk.Button) -> None:
        colors = self.theme.colors
        variant = self._action_variants.get(button, "secondary")
        if str(button.cget("state")) == "disabled":
            options = dict(
                bg=colors["button_disabled"],
                fg=colors["disabled_text"],
                activebackground=colors["button_disabled"],
                activeforeground=colors["disabled_text"],
                disabledforeground=colors["disabled_text"],
                bd=0,
                relief="flat",
            )
        elif variant == "accent":
            options = dict(
                bg=colors["accent"],
                fg="#FFFFFF",
                activebackground=colors["accent_hover"],
                activeforeground="#FFFFFF",
                disabledforeground=colors["disabled_text"],
                bd=0,
                relief="flat",
            )
        elif variant == "ghost":
            options = dict(
                bg=colors["card"],
                fg=colors["sidebar_muted"],
                activebackground=colors["button_hover"],
                activeforeground=colors["text"],
                disabledforeground=colors["disabled_text"],
                bd=0,
                relief="flat",
            )
        else:
            options = dict(
                bg=colors["button_fill"],
                fg=colors["text"],
                activebackground=colors["button_hover"],
                activeforeground=colors["text"],
                disabledforeground=colors["disabled_text"],
                bd=0,
                relief="flat",
            )
        options.update(self._frame_options(button))
        button.configure(**options)
        if button.focus_get() is button and str(button.cget("state")) != "disabled":
            self._focus_frame(button, True)

    def _hover_nav(self, key: str, inside: bool) -> None:
        if key != self.current_key:
            self.nav_buttons[key].configure(
                bg=self.theme.colors["sidebar_hover"] if inside else self.theme.colors["sidebar"]
            )

    def _paint_nav(self) -> None:
        colors = self.theme.colors
        for key, button in self.nav_buttons.items():
            active = key == self.current_key
            self.nav_bars[key].configure(
                bg=colors["sidebar_active_bar"] if active else colors["sidebar"]
            )
            button.configure(
                bg=colors["sidebar_active"] if active else colors["sidebar"],
                fg=colors["sidebar_active_text"] if active else colors["sidebar_muted"],
                activebackground=colors["sidebar_active"] if active else colors["sidebar_hover"],
                activeforeground=colors["sidebar_active_text"] if active else colors["sidebar_text"],
                disabledforeground=colors["sidebar_muted"],
                font="LV.Body",
                bd=0,
                relief="flat",
            )

    def _paint_segments(self) -> None:
        """Обёртка: Segmented сам обновляет цвета и выбранный сегмент."""
        control = getattr(self, "theme_control", None)
        if control is not None:
            control.apply_colors(self.theme.colors)

    def _repaint(self) -> None:
        colors = self.theme.colors
        self.window.configure(bg=colors["bg"])
        self.canvas.configure(bg=colors["bg"])
        for widget in (self.sidebar, self.brand, self.nav_frame):
            widget.configure(bg=colors["sidebar"])
        for widget in self.nav_items.values():
            widget.configure(bg=colors["sidebar"])
        self.sidebar_sep.configure(bg=colors["border"])
        self.brand_sep.configure(bg=colors["border"])
        self.footer.configure(bg=colors["card_alt"])
        self.logo.configure(bg=colors["sidebar"], fg=colors["accent"], font=(self.theme.ui_font, 18, "bold"))
        self.brand_title.configure(bg=colors["sidebar"], fg=colors["sidebar_text"], font="LV.SidebarTitle")
        self.tagline.configure(bg=colors["sidebar"], fg=colors["sidebar_muted"], font="LV.Small")
        self.header_title.configure(bg=colors["bg"], fg=colors["text"], font="LV.Title")
        self.header_subtitle.configure(bg=colors["bg"], fg=colors["status_text"], font="LV.Subtitle")
        self.header.configure(bg=colors["bg"])
        self.status_dot.configure(bg=colors["card_alt"], fg=colors["accent"], font="LV.Body")
        self.sensitive_text.configure(**self._sensitive_text_options())
        if getattr(self, "_sensitive_placeholder", False):
            self.sensitive_text.configure(fg=colors["muted"])
        for button in self._action_variants:
            self._paint_button(button)
        for select in self._selects:
            select.apply_colors(colors)
        for number in self._numbers:
            number.apply_colors(colors)
        for field in self._fields:
            field.apply_colors(colors)
        for switch in self._switches:
            switch.apply_colors(colors)
        self._paint_nav()
        self._paint_segments()
        self.status_label.configure(style="Error.TLabel" if self._status_error else "Status.TLabel")
        self._paint_model_badge()

    # --------------------------------------------------------------------- populate

    def _set_var(self, key: str, value: Any) -> None:
        variable = self.vars.get(key)
        if variable is not None:
            variable.set(value)

    def _populate(self) -> None:
        self._loading = True
        try:
            draft = self.draft
            self._set_var("sounds", draft.sounds)
            self._set_var("autostart", self._autostart_initial)
            self._set_var("desktop_shortcut", self._desktop_initial)
            self._set_var("prefer_communication_device", draft.prefer_communication_device)
            self._set_var("detect_muted_mic", draft.detect_muted_mic)
            self._set_var("app_profiles", draft.app_profiles)
            self._set_var("history_enabled", draft.history_enabled)

            self.device_by_label = {
                label: (name, hostapi) for label, name, hostapi in audio_devices()
            }
            device = self.widgets["audio_device_label"]
            device.set_values(tuple(self.device_by_label))
            wanted = (draft.audio_device or "", draft.audio_device_hostapi or "")
            label = next(
                (text for text, value in self.device_by_label.items() if value == wanted),
                DEFAULT_DEVICE_LABEL,
            )
            self._set_var("audio_device_label", label)

            threads = "auto" if draft.threads == 0 else str(draft.threads)
            self._set_var("threads", threads)
            self._set_var("max_chunk_seconds", str(draft.max_chunk_seconds))
            self._set_var("unload_after_minutes", str(draft.unload_after_minutes))
            self._set_var("history_max_entries", str(draft.history_max_entries))
            self._set_var("history_retention_days", str(draft.history_retention_days))
            self._set_var("hold_ms", str(draft.hold_ms))

            filler_label = next(
                (text for value, text in FILLER_CHOICES if value == draft.clean_fillers),
                FILLER_CHOICES[1][1],
            )
            self._set_var("clean_fillers", filler_label)
            for role in ("push_to_talk", "push_to_talk_alt", "toggle"):
                self._set_binding_ui(role, getattr(draft, role))
            for key in ("cancel", "copy_last", "quit"):
                self._set_var(key, getattr(draft, key))
            self._set_var("dictionary_path", draft.dictionary_path or "")
            self._set_var(
                "dictionary_enabled", "on" if draft.dictionary_enabled else "off"
            )
            self._sync_dictionary_state()

            self._set_sensitive_text(format_sensitive_apps(draft.sensitive_apps))

            if self.theme.mode != resolve_mode(self.requested_mode):
                # Сброс/отмена могут поменять тему; на старте условие ложно.
                self.theme = apply_theme(self.window, self.requested_mode)
                self._repaint()
            self.vars["theme"].set(self.requested_mode)
            self.set_status(STATUS_IDLE, error=False)
            self._sync_history_enabled()
            self._refresh_history_clear()
            self._initial_binding_warnings = self._binding_warnings()
        finally:
            self._loading = False

    def _collect_values(self) -> dict[str, Any]:
        device_label = str(self.vars["audio_device_label"].get())
        name, hostapi = self.device_by_label.get(device_label, ("", ""))
        filler = next(
            (value for value, text in FILLER_CHOICES if text == self.vars["clean_fillers"].get()),
            "soft",
        )
        return {
            "theme": self.vars["theme"].get(),
            "sounds": bool(self.vars["sounds"].get()),
            "audio_device": name or None,
            "audio_device_hostapi": hostapi or None,
            "prefer_communication_device": bool(self.vars["prefer_communication_device"].get()),
            "detect_muted_mic": bool(self.vars["detect_muted_mic"].get()),
            "push_to_talk": self._current_binding("push_to_talk") or "",
            "toggle": self._current_binding("toggle"),
            "cancel": str(self.vars["cancel"].get()).strip(),
            "copy_last": str(self.vars["copy_last"].get()).strip(),
            "quit": str(self.vars["quit"].get()).strip(),
            "hold_ms": parse_int(self.vars["hold_ms"].get(), self.draft.hold_ms),
            "clean_fillers": filler,
            "dictionary_enabled": str(self.vars["dictionary_enabled"].get()) == "on",
            "dictionary_path": str(self.vars["dictionary_path"].get()).strip() or None,
            "push_to_talk_alt": self._current_binding("push_to_talk_alt"),
            "sensitive_apps": parse_sensitive_apps(self._sensitive_text_content()),
            "app_profiles": bool(self.vars["app_profiles"].get()),
            "threads": parse_threads(self.vars["threads"].get(), self.draft.threads),
            "max_chunk_seconds": parse_int(
                self.vars["max_chunk_seconds"].get(), self.draft.max_chunk_seconds
            ),
            "unload_after_minutes": parse_int(
                self.vars["unload_after_minutes"].get(), self.draft.unload_after_minutes
            ),
            "history_enabled": bool(self.vars["history_enabled"].get()),
            "history_max_entries": parse_int(
                self.vars["history_max_entries"].get(), self.draft.history_max_entries
            ),
            "history_retention_days": parse_int(
                self.vars["history_retention_days"].get(), self.draft.history_retention_days
            ),
        }

    def _invalid_numeric_field(self) -> str | None:
        checks = (
            ("hold_ms", t("label.hold"), settings_model.HOLD_MIN, settings_model.HOLD_MAX),
            (
                "max_chunk_seconds",
                t("label.chunk"),
                settings_model.CHUNK_MIN,
                settings_model.CHUNK_MAX,
            ),
            (
                "unload_after_minutes",
                t("label.unload"),
                settings_model.UNLOAD_MIN,
                settings_model.UNLOAD_MAX,
            ),
            (
                "history_max_entries",
                t("label.history_max_entries"),
                settings_model.HISTORY_ENTRIES_MIN,
                settings_model.HISTORY_ENTRIES_MAX,
            ),
            (
                "history_retention_days",
                t("label.history_retention_days"),
                settings_model.HISTORY_RETENTION_MIN,
                settings_model.HISTORY_RETENTION_MAX,
            ),
        )
        for key, label, minimum, maximum in checks:
            try:
                raw = str(self.vars[key].get()).strip()
            except KeyError:
                continue
            if not raw or not raw.isdigit():
                return label
            try:
                value = int(raw)
            except ValueError:
                return label
            if not minimum <= value <= maximum:
                return label
        return None

    # --------------------------------------------------------------------- actions

    def _has_unsaved_changes(self) -> bool:
        """Сравнить текущие контролы с последним сохранённым черновиком."""
        try:
            if bool(self.vars["autostart"].get()) != bool(self._autostart_initial):
                return True
            if bool(self.vars["desktop_shortcut"].get()) != bool(self._desktop_initial):
                return True
            if self._invalid_numeric_field() is not None:
                return True
            candidate = SettingsDraft(**self._collect_values())
            return candidate.is_dirty(self.original)
        except Exception:  # noqa: BLE001 — сомнительный ввод считаем изменением
            return True

    def _mark_dirty(self) -> None:
        if self._loading:
            return
        changed = self._has_unsaved_changes()
        self.dirty = changed
        if not changed:
            if not self._status_error:
                self.set_status(STATUS_IDLE, error=False)
            return
        self.set_status(STATUS_DIRTY, error=False)
        if self._saved_once and hasattr(self, "save_button"):
            self._saved_once = False
            self._set_save_mode(False)

    def _set_save_mode(self, close_mode: bool) -> None:
        """После успешного Save primary-кнопка становится «Закрыть»."""
        if not hasattr(self, "save_button"):
            return
        if close_mode:
            self.save_button.configure(text=t("button.close"), command=self.request_close)
        else:
            self.save_button.configure(text=t("button.save"), command=self.save)

    def _hover_status_enter(self, text: str) -> None:
        if self._hover_prev is None:
            self._hover_prev = (self.status_var.get(), self._status_error)
        self.set_status(text, error=False)

    def _hover_status_leave(self) -> None:
        previous = self._hover_prev
        self._hover_prev = None
        if previous is not None:
            self.set_status(previous[0], error=previous[1])

    def set_status(self, text: str, *, error: bool = False) -> None:
        self.status_var.set(text)
        self._status_error = error
        self.status_label.configure(style="Error.TLabel" if error else "Status.TLabel")

    def set_theme(self, mode: str, *, mark_dirty: bool = True) -> None:
        if mode not in THEME_MODES:
            return
        self.requested_mode = mode
        self.vars["theme"].set(mode)
        self.theme = apply_theme(self.window, mode)
        self._repaint()
        self._update_scrollbar()
        if mark_dirty:
            self._mark_dirty()

    def save(self) -> None:
        invalid_field = self._invalid_numeric_field()
        if invalid_field is not None:
            self.dirty = True
            self._set_save_mode(False)
            self.set_status(
                t("error.not_saved")
                + t("error.invalid_number").format(field=invalid_field),
                error=True,
            )
            return
        warnings = [
            warning
            for warning in self._binding_warnings()
            if warning not in getattr(self, "_initial_binding_warnings", [])
        ]
        if warnings:
            labels = {
                "push_to_talk": t("hotkey.push_to_talk"),
                "push_to_talk_alt": t("hotkey.push_to_talk_alt"),
                "toggle": t("hotkey.toggle"),
            }
            lines = "\n".join(
                f"• {labels.get(role, role)}: {message}"
                for role, message in warnings
            )
            if not messagebox.askyesno(
                t("dialog.hotkey_warnings_title"),
                t("dialog.hotkey_warnings_text").format(warnings=lines),
                parent=self.window,
            ):
                self.set_status(t("status.cancelled"), error=False)
                return
        requested_autostart = bool(self.vars["autostart"].get())
        saved, _message = save_draft(
            self.draft,
            self._collect_values(),
            autostart_requested=requested_autostart,
            autostart_current=self._autostart_initial,
            autostart_apply_fn=settings_model.autostart_apply,
            on_saved=self.on_saved,
            status=lambda text: self.set_status(text, error=text.startswith((t("error.prefix"), t("error.not_saved")))),
            set_error=lambda flag: self.status_label.configure(
                style="Error.TLabel" if flag else "Status.TLabel"
            ),
        )
        if saved is None:
            return
        desktop_failed = False
        requested_desktop = bool(self.vars["desktop_shortcut"].get())
        if requested_desktop != bool(self._desktop_initial):
            if settings_model.desktop_shortcut_apply(requested_desktop):
                self._desktop_initial = requested_desktop
            else:
                desktop_failed = True
        self.original = saved
        self.draft = copy.deepcopy(saved)
        self._initial_binding_warnings = self._binding_warnings()
        try:
            self.full_settings = saved.to_settings(self.full_settings)
        except Exception:  # noqa: BLE001 — отчёт не должен ломать Save
            pass
        autostart_failed = _message == t("status.saved_autostart")
        if autostart_failed or desktop_failed:
            # Фактический автозапуск/ярлык не изменился — оставляем Save активной,
            # чтобы следующий клик повторил попытку.
            self.dirty = True
            self._set_save_mode(False)
            if desktop_failed and not autostart_failed:
                self.set_status(t("status.saved_shortcut"), error=True)
        else:
            self._autostart_initial = requested_autostart
            self.dirty = False
            self._saved_once = True
            self._set_save_mode(True)

    def reset_defaults(self) -> None:
        """Вернуть P0-поля к config.default_config(); запись — только по Save."""
        if not messagebox.askyesno(
            t("dialog.reset_title"),
            t("dialog.reset_text"),
            parent=self.window,
        ):
            return
        self.draft = SettingsDraft.from_settings(config.default_config())
        self.requested_mode = self.draft.theme
        self._saved_once = False
        self._populate()
        self.vars["autostart"].set(False)
        self.dirty = True
        self._set_save_mode(False)
        self.set_status(t("status.defaults"), error=False)

    def cancel(self) -> None:
        self.draft = cancel_draft(self.original)
        self.requested_mode = self.draft.theme
        self._populate()
        self._repaint()
        self.dirty = False
        self._saved_once = False
        self._set_save_mode(False)
        self.set_status(t("status.cancelled"), error=False)

    def _sync_dictionary_state(self) -> None:
        if not hasattr(self, "dictionary_hint"):
            return
        variable = self.vars.get("dictionary_enabled")
        enabled = variable is not None and str(variable.get()) == "on"
        self.dictionary_hint.configure(
            text=t("hint.dictionary") if enabled else t("hint.dictionary_off")
        )

    def _browse_dictionary(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.window,
            title=t("dialog.choose_dictionary"),
            filetypes=((t("filetype.json"), "*.json"), (t("filetype.all"), "*.*")),
        )
        if path:
            self.vars["dictionary_path"].set(path)

    def _clear_dictionary(self) -> None:
        self.vars["dictionary_path"].set("")

    def _edit_dictionary(self) -> None:
        """Открыть текущий словарь в Блокноте; пустой путь → встроенный."""
        raw = str(self.vars["dictionary_path"].get()).strip()
        if not raw:
            raw = "dictionary.default.json"
            self.vars["dictionary_path"].set(raw)
        path = paths.resolve_dictionary_path(raw)
        if path is None or not path.is_file():
            self.set_status(t("status.dictionary_missing"), error=True)
            return
        notepad = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "notepad.exe"
        try:
            subprocess.Popen(  # noqa: S603 — fixed notepad path, no shell
                [str(notepad), str(path)],
                close_fds=True,
            )
        except OSError:
            self.set_status(t("status.dictionary_open_failed"), error=True)
            return
        self.set_status(t("status.dictionary_opened"))

    def _clear_history(self) -> None:
        if not messagebox.askyesno(
            t("dialog.clear_history_title"),
            t("dialog.clear_history_text"),
            parent=self.window,
        ):
            return
        error = clear_history_records()
        self.set_status(history_status_text(error), error=error is not None)
        self._refresh_history_clear()

    def _apply_hotkey(self, field: str, value: str) -> None:
        self._apply_binding(field, value)

    def _clear_hotkey(self, field: str) -> None:
        if field not in ("push_to_talk_alt", "toggle"):
            return
        self._set_binding_ui(field, "")
        self.set_status(STATUS_DIRTY, error=False)

    def _capture_hotkey(self, field: str) -> None:
        colors = self.theme.colors
        dialog = tk.Toplevel(self.window)
        dialog.title(t("dialog.capture_title"))
        dialog.transient(self.window)
        dialog.resizable(False, False)
        dialog.configure(bg=colors["bg"])
        ttk.Label(
            dialog,
            text=t("capture.hint") + "\n" + t("hint.hotkey_capturing"),
            wraplength=440,
            justify="left",
            anchor="w",
        ).pack(fill="x", padx=SPACING["lg"], pady=(SPACING["lg"], SPACING["sm"]))
        hint_var = tk.StringVar(value="")
        ttk.Label(
            dialog,
            textvariable=hint_var,
            wraplength=440,
            justify="left",
            anchor="w",
            style="Status.TLabel",
        ).pack(fill="x", padx=SPACING["lg"], pady=(0, SPACING["lg"]))

        def on_key(event: tk.Event) -> str:
            keysym = str(event.keysym or "")
            if keysym.lower() in {"escape", "esc"}:
                dialog.destroy()
                return "break"
            if keysym.lower() in {
                "control", "control_l", "control_r",
                "alt", "alt_l", "alt_r",
                "shift", "shift_l", "shift_r",
            }:
                return "break"
            candidate = canonical_hotkey(
                event.state, keysym, getattr(event, "keycode", None)
            )
            if candidate is None:
                hint_var.set(
                    t("error.hotkey_unsupported").format(
                        value=_display_capture_key(
                            keysym, getattr(event, "keycode", None)
                        )
                    )
                )
                return "break"
            _accepted, error = self._validate_live_binding(field, candidate)
            if error:
                hint_var.set(error)
                return "break"
            dialog.destroy()
            self._set_binding_ui(field, candidate)
            warnings = hs.warnings(candidate)
            if warnings:
                self.set_status(warnings[0].message, error=False)
            else:
                self._mark_dirty()
            return "break"

        dialog.bind("<KeyPress>", on_key)
        dialog.attributes("-topmost", True)
        dialog.update_idletasks()
        dialog.focus_force()
        try:
            dialog.grab_set()
        except tk.TclError:
            pass

    def _download_model(self) -> None:
        """Диалог явной загрузки; сеть не трогается до нажатия в нём «Скачать»."""
        from ui.model_download_dialog import open_model_download_dialog

        try:
            downloaded = open_model_download_dialog(self.window)
        except Exception as exc:  # noqa: BLE001 — статус, а не исключение в UI
            self.set_status(
                t("status.model_download.failed", error=type(exc).__name__), error=True
            )
            return
        if downloaded:
            self._check_model()

    def _check_model(self) -> None:
        """Проверка в фоне; в Tk результат возвращается только через after."""
        self.model_status_var.set(t("status.model_checking"))
        self._set_model_badge(t("model.state.checking"), "checking")
        self.set_status(t("status.model_checking"), error=False)
        model_path = model_info()[1]
        results: queue.Queue[str] = queue.Queue()

        def worker() -> None:
            try:
                message = run_model_check(model_path, check_fn=model_check_fn, on_done=None)
                results.put(message)
            except Exception:  # noqa: BLE001 — окно могло закрыться во время проверки
                return

        def poll() -> None:
            try:
                message = results.get_nowait()
            except queue.Empty:
                if self.window.winfo_exists():
                    self.window.after(50, poll)
                return
            self.window.after(0, lambda: self._apply_model_result(message))

        threading.Thread(target=worker, daemon=True).start()
        self.window.after(50, poll)

    def _apply_model_result(self, message: str) -> None:
        try:
            if not self.window.winfo_exists():
                return
            badge, tone = model_badge_state(message)
            self.model_status_var.set(message)
            self._set_model_badge(badge, tone)
            self.set_status(message, error=tone == "broken")
        except tk.TclError:
            pass

    def _test_mic(self) -> None:
        """Короткая запись в фоне; в Tk результат приходит только через after."""
        if self._mic_testing:
            return
        self._mic_testing = True
        self.mic_test_button.configure(state="disabled")
        self._paint_button(self.mic_test_button)
        self.mic_level_var.set(t("state.mic_unknown"))
        self.mic_meter.set_dbfs(None)
        self.set_status(t("status.mic_testing"), error=False)

        device_label = str(self.vars["audio_device_label"].get())
        name, hostapi = self.device_by_label.get(device_label, ("", ""))
        results: queue.Queue[MicTestResult] = queue.Queue()

        def worker() -> None:
            results.put(
                run_mic_test(device=name or None, device_hostapi=hostapi or None)
            )

        def poll() -> None:
            try:
                result = results.get_nowait()
            except queue.Empty:
                if self.window.winfo_exists():
                    self.window.after(50, poll)
                return
            try:
                self.window.after(0, lambda: self._apply_mic_result(result))
            except tk.TclError:
                pass

        threading.Thread(target=worker, daemon=True).start()
        self.window.after(50, poll)

    def _apply_mic_result(self, result: MicTestResult) -> None:
        try:
            if not self.window.winfo_exists():
                return
            self.mic_level_var.set(result.message)
            self.mic_meter.set_dbfs(result.peak_dbfs)
            self.set_status(result.message, error=result.error)
        finally:
            self._mic_testing = False
            try:
                if self.window.winfo_exists():
                    self.mic_test_button.configure(state="normal")
                    self._paint_button(self.mic_test_button)
            except tk.TclError:
                pass

    def _save_support_report(self) -> None:
        """Отчёт сохраняется только по явному выбору файла; пути не логируются."""
        filename = filedialog.asksaveasfilename(
            parent=self.window,
            title=t("dialog.support_report_title"),
            defaultextension=".zip",
            filetypes=((t("filetype.zip"), "*.zip"), (t("filetype.all"), "*.*")),
            initialfile=f"govorun-support-{__version__}.zip",
        )
        if not filename:
            self.set_status(t("status.support_report_cancelled"), error=False)
            return
        from core.support_report import log_tail_from_dir

        message = save_support_report(
            filename,
            config=self.full_settings,
            device_lines=[label for label, _name, _hostapi in audio_devices()],
            log_tail=log_tail_from_dir(),
        )
        self.set_status(
            message,
            error=message.startswith(t("status.support_report_failed", error="")),
        )

    def _open_model_folder(self) -> None:
        _name, model_path = model_info()
        if not model_path or model_path == "—":
            self.set_status(t("status.model_path_missing"), error=True)
            return
        folder = Path(model_path)
        if not folder.exists():
            self.set_status(t("status.model_folder_missing").format(path=folder), error=True)
            return
        if not folder.is_dir():
            folder = folder.parent
        try:
            os.startfile(str(folder))  # noqa: S606 — Windows, пользовательский вызов
        except (AttributeError, OSError):
            self.set_status(t("status.model_folder_failed"), error=True)

    # ------------------------------------------------------------------- lifecycle

    def _on_canvas_configure(self, event: tk.Event) -> None:
        self.canvas.itemconfigure(self._viewport_item, width=event.width)
        width = wrap_width_for(event.width)
        if width != self._wrap_width:
            self._wrap_width = width
            for label in self._wrap_labels:
                label.configure(wraplength=width)
        self.status_label.configure(wraplength=max(240, event.width - 240))
        self._update_scrollbar()

    def _on_viewport_configure(self, _event: tk.Event) -> None:
        self._update_scrollbar()

    def _in_scroll_area(self, widget: tk.Misc | None) -> bool:
        """Widget внутри canvas/viewport, но не в сайдбаре/худере."""
        node = widget
        while node is not None:
            if node is self.canvas or node is self.viewport:
                return True
            node = getattr(node, "master", None)
        return False

    def _on_mousewheel(self, event: tk.Event) -> None:
        # Короткая страница не должна реагировать на колесо вообще: иначе
        # скрытый scrollbar всё равно двигает canvas и «уводит» карточки.
        if not self._scrollbar_visible:
            return
        # Synthetic events не всегда несут реальные экранные координаты,
        # поэтому сначала смотрим widget, затем — widget под указателем.
        if not self._in_scroll_area(event.widget):
            try:
                under = self.window.winfo_containing(event.x_root, event.y_root)
            except tk.TclError:
                under = None
            if not self._in_scroll_area(under):
                return
        self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def _update_scrollbar(self) -> None:
        """Показать scrollbar только по высоте ТЕКУЩЕЙ страницы.

        Геометрия скрытых страниц и старый ``bbox("all")`` не должны влиять на
        решение: иначе полоса «залипает» после длинной страницы.
        """
        page = self.pages.get(self.current_key)
        if page is None:
            return
        self.window.update_idletasks()
        page_height = max(1, page.winfo_reqheight())
        canvas_height = max(1, self.canvas.winfo_height())
        canvas_width = max(1, self.canvas.winfo_width())
        self.canvas.configure(scrollregion=(0, 0, canvas_width, page_height))
        needed = page_height > canvas_height + SCROLL_SLACK_PX
        self._scrollbar_visible = needed
        if needed:
            if not self.scrollbar.winfo_ismapped():
                self.scrollbar.pack(side="right", fill="y", before=self.canvas)
        else:
            # Старый yview после длинной страницы не должен оставлять
            # короткую страницу визуально сдвинутой.
            self.canvas.yview_moveto(0)
            if self.scrollbar.winfo_ismapped():
                self.scrollbar.pack_forget()

    def show_section(self, key: str) -> None:
        section = next((item for item in SECTIONS if item.key == key), None)
        if section is None:
            return
        self.current_key = key
        self.title_var.set(section.label)
        self.header_subtitle.configure(text=section.description)
        # Сбросить состояние прошлой страницы до пересчёта геометрии.
        self.scrollbar.pack_forget()
        self._scrollbar_visible = False
        for page_key, page in self.pages.items():
            if page_key == key:
                page.grid()
            else:
                page.grid_remove()
        self.canvas.yview_moveto(0)
        self.window.update_idletasks()
        self._paint_nav()
        self._update_scrollbar()
        try:
            self.window.after_idle(self._update_scrollbar)
        except tk.TclError:
            pass

    @property
    def status(self) -> str:
        return self.status_var.get()

    def show(self) -> None:
        self.window.deiconify()
        self.window.lift()
        try:
            self.window.focus_force()
        except tk.TclError:
            pass

    def hide(self) -> None:
        self.window.withdraw()

    def request_close(self) -> None:
        """Dirty → подтверждение; «Да» закрывает без сохранения."""
        if self.dirty and not messagebox.askyesno(
            t("dialog.unsaved_title"),
            t("dialog.unsaved_text"),
            parent=self.window,
        ):
            return
        if self.on_close is not None:
            self.on_close(self)
        else:
            self.destroy()

    def destroy(self) -> None:
        try:
            if self.window.winfo_exists():
                self.window.destroy()
        except tk.TclError:
            pass


def open_settings(
    parent: tk.Misc | None = None,
    *,
    settings: dict | None = None,
    mode: str | None = None,
    on_saved: Callable[[SettingsDraft], None] | None = None,
    on_close: Callable[[SettingsWindow], None] | None = None,
) -> SettingsWindow:
    """Открыть окно настроек; пробрасывать draft и callback'и без app/tray."""
    window = SettingsWindow(
        parent,
        settings=settings,
        mode=mode,
        on_saved=on_saved,
        on_close=on_close,
    )
    window.show()
    return window
