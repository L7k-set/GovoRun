"""Чистый data/flow слой мастера первого запуска GovoRun.

Модуль не импортирует tkinter, не открывает микрофон, не грузит модель и не
вызывает реальные сетевые/ WinAPI-проверки. Все решения принимаются над уже
полученными результатами; единственный побочный эффект — ``finish()`` пишет
конфиг через ``core.config.save`` (в тестах заменяется на ``save_fn``).
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Callable

from core import config
from ui.settings_model import SettingsDraft, SettingsError
from ui.strings import t
from winplat import hotkey_spec as hs

WIZARD_COMPLETED_PATH = ("ui", "wizard_completed")

MIC_OK = "ok"
MIC_SILENT = "silent"
MIC_ERROR = "error"


@dataclass(frozen=True)
class WizardStep:
    """Один шаг мастера: стабильный key и строка заголовка."""

    key: str
    title_key: str
    required: bool = False


STEPS: tuple[WizardStep, ...] = (
    WizardStep("welcome", "wizard.step.welcome", required=True),
    WizardStep("hotkeys", "wizard.step.hotkeys", required=True),
    WizardStep("microphone", "wizard.step.microphone", required=True),
    WizardStep("clipboard", "wizard.step.clipboard", required=True),
    WizardStep("autostart", "wizard.step.autostart", required=True),
    WizardStep("done", "wizard.step.done", required=True),
)
STEP_BY_KEY = {step.key: step for step in STEPS}


def _enabled(value: Any) -> bool:
    """Мягкое превращение флага в bool: 'enabled'/'true' → True, unknown → False."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "enabled"}
    return bool(value)


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _normalize_hotkey(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    return cleaned or None


def _resolve_step(step: WizardStep | str) -> WizardStep:
    if isinstance(step, WizardStep):
        return step
    try:
        return STEP_BY_KEY[str(step)]
    except KeyError as exc:
        raise KeyError(f"unknown wizard step: {step}") from exc


def _set_path(cfg: dict, path: tuple[str, ...], value: Any) -> None:
    node = cfg
    for key in path[:-1]:
        if not isinstance(node.get(key), dict):
            node[key] = {}
        node = node[key]
    node[path[-1]] = value


def should_show(settings: dict | None) -> bool:
    """Мастер нужен, только если флаг завершения не выставлен."""
    if not isinstance(settings, dict):
        return True
    ui = settings.get("ui")
    if not isinstance(ui, dict):
        return True
    return not _enabled(ui.get("wizard_completed", False))


def hotkey_payload(draft: SettingsDraft) -> dict[str, Any]:
    """Канонический payload для winplat.hotkeys.parse_hotkey_spec."""
    return {
        "push_to_talk": _normalize_hotkey(draft.push_to_talk),
        "push_to_talk_alt": _normalize_hotkey(draft.push_to_talk_alt),
        "toggle": _normalize_hotkey(draft.toggle),
        "cancel": _normalize_hotkey(draft.cancel),
        "copy_last": _normalize_hotkey(draft.copy_last),
        "quit": _normalize_hotkey(draft.quit),
        "push_to_talk_hold_ms": draft.hold_ms,
    }


def hotkey_error(draft: SettingsDraft) -> str | None:
    """Проверить выбор хоткеев через единый модуль привязок."""
    values = {
        "push_to_talk": draft.push_to_talk,
        "push_to_talk_alt": draft.push_to_talk_alt,
        "toggle": draft.toggle,
        "cancel": draft.cancel,
        "copy_last": draft.copy_last,
        "quit": draft.quit,
    }
    for role in hs.ROLES:
        _normalized, error = hs.validate(role, values[role])
        if error is not None:
            return t("wizard.error.hotkey_invalid")
    for first, second in (
        ("push_to_talk", "push_to_talk_alt"),
        ("push_to_talk", "toggle"),
        ("push_to_talk_alt", "toggle"),
    ):
        if hs.conflicts(values[first], values[second]):
            return t("wizard.error.hotkey_conflict").format(
                value=values[second], first=first, second=second
            )
    return None


def model_missing(check_result: Any) -> bool:
    """True, если результат проверки модели отсутствует или не полностью ok."""
    if check_result is None:
        return True
    ok = _field(check_result, "ok", None)
    if ok is not None:
        return not _enabled(ok)
    errors = _field(check_result, "errors", None)
    if errors:
        return True
    files = _field(check_result, "files", None)
    if isinstance(files, (list, tuple)):
        return any(not _enabled(_field(item, "passed", False)) for item in files)
    return True


def mic_status(result: Any) -> str:
    """Свести результат проверки микрофона к ok / silent / error."""
    if result is None:
        return MIC_SILENT
    if _enabled(_field(result, "error", False)):
        return MIC_ERROR

    verdict = _field(result, "verdict", None)
    if verdict is not None:
        text = str(verdict)
        if t("mic.silent") in text or text.lower() in {MIC_SILENT, "silence"}:
            return MIC_SILENT
        return MIC_OK

    message = _field(result, "message", None)
    if message is not None:
        text = str(message)
        if t("status.mic_error").split(":", 1)[0] in text or MIC_ERROR in text.lower():
            return MIC_ERROR
        if t("mic.silent") in text or "−∞" in text:
            return MIC_SILENT
    return MIC_OK


def clipboard_warning(history_enabled: Any = False, cloud_enabled: Any = False) -> bool:
    """Предупреждать, если включена история или облачная синхронизация буфера."""
    if isinstance(history_enabled, dict) and cloud_enabled is False:
        payload = history_enabled
        history_enabled = payload.get("history", payload.get("enabled", False))
        cloud_enabled = payload.get("cloud", payload.get("cloud_upload", False))
    return _enabled(history_enabled) or _enabled(cloud_enabled)


@dataclass
class WizardState:
    """Состояние мастера: индекс, черновик, пройденные шаги и флаги решений."""

    settings: dict[str, Any] = field(default_factory=dict)
    draft: SettingsDraft | None = None
    index: int = 0
    completed_steps: set[str] = field(default_factory=set)
    mic_ok: bool = False
    trial_ready: bool = False
    accepted_terms: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.settings, dict):
            self.settings = {}
        if self.draft is None:
            self.draft = SettingsDraft.from_settings(self.settings)
        self.index = max(0, min(int(self.index), len(STEPS) - 1))

    @property
    def step(self) -> WizardStep:
        return STEPS[self.index]

    @property
    def is_last(self) -> bool:
        return self.index >= len(STEPS) - 1

    def validation_error(self) -> str | None:
        """Ошибка, блокирующая переход с текущего шага.

        Микрофон не блокирует переход: проверка уровня — подсказка, а не
        требование. Продолжить с настройками по умолчанию — выбор пользователя.
        """
        if self.step.key == "hotkeys":
            return hotkey_error(self.draft)
        return None

    def can_next(self) -> bool:
        return not self.is_last and self.validation_error() is None

    def can_finish(self) -> bool:
        """Завершить мастер можно только после явного принятия DISCLAIMER."""
        return self.is_last and self.accepted_terms

    def next(self) -> WizardStep:
        """Перейти вперёд, только если текущий шаг прошёл проверку."""
        if not self.can_next():
            return self.step
        self.mark_completed(self.settings)
        self.index = min(self.index + 1, len(STEPS) - 1)
        return self.step

    def back(self) -> WizardStep:
        """Вернуться на предыдущий шаг; пройденные шаги не сбрасываются."""
        self.index = max(0, self.index - 1)
        return self.step

    def skip_allowed(self, step: WizardStep | str) -> bool:
        return not _resolve_step(step).required

    def skip(self) -> WizardStep:
        """Пропустить необязательный шаг, не помечая его завершённым."""
        if self.is_last or not self.skip_allowed(self.step):
            return self.step
        self.index += 1
        return self.step

    def mark_completed(self, settings: dict) -> dict:
        """Отметить текущий шаг и вернуть копию конфига с применённым P0."""
        base = copy.deepcopy(settings) if isinstance(settings, dict) else {}
        if self.validation_error() is not None:
            return base
        updated = self.draft.to_settings(base)
        self.completed_steps.add(self.step.key)
        self.settings = updated
        return copy.deepcopy(updated)


def finish(
    settings: dict | None,
    draft: SettingsDraft,
    *,
    save_fn: Callable[[dict], None] | None = None,
    terms_accepted: bool = False,
) -> dict:
    """Применить P0, выставить флаг завершения и записать конфиг.

    ``terms_accepted`` обязателен: мастер не должен завершиться без
    явного принятия DISCLAIMER.
    """
    if not terms_accepted:
        raise SettingsError([t("wizard.error.accept_required")])
    base = copy.deepcopy(settings) if isinstance(settings, dict) else config.default_config()
    errors = draft.validate()
    if errors:
        raise SettingsError(errors)
    result = draft.to_settings(base)
    _set_path(result, WIZARD_COMPLETED_PATH, True)
    (save_fn or config.save)(copy.deepcopy(result))
    return copy.deepcopy(result)
