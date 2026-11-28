"""Единый канонический формат горячих клавиш GovoRun.

Модуль не читает конфиг и не регистрирует хуки. Он только нормализует
привязки, проверяет роли, конфликты, системные запреты и предупреждения.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from core.errors import HotkeyError

MOUSE_KEYS = ("mouse_x1", "mouse_x2", "mouse_middle")
MODIFIER_ORDER = ("ctrl", "alt", "shift")
USER_ROLES = ("push_to_talk", "push_to_talk_alt", "toggle")
SERVICE_ROLES = ("cancel", "copy_last", "quit")
ROLES = USER_ROLES + SERVICE_ROLES
OPTIONAL_ROLES = ("push_to_talk_alt", "toggle")
FUNCTION_KEYS = frozenset(f"f{i}" for i in range(1, 25))
LETTER_KEYS = frozenset("abcdefghijklmnopqrstuvwxyz")
DIGIT_KEYS = frozenset("0123456789")
SPECIAL_KEYS = frozenset(
    {
        "space",
        "enter",
        "tab",
        "backspace",
        "delete",
        "insert",
        "home",
        "end",
        "pageup",
        "pagedown",
        "up",
        "down",
        "left",
        "right",
        "esc",
    }
)
KEY_NAMES = FUNCTION_KEYS | LETTER_KEYS | DIGIT_KEYS | SPECIAL_KEYS
ALIASES = {
    "return": "enter",
    "escape": "esc",
    "spacebar": "space",
    "page up": "pageup",
    "page_up": "pageup",
    "pgup": "pageup",
    "page down": "pagedown",
    "page_down": "pagedown",
    "pgdn": "pagedown",
    "del": "delete",
    "ins": "insert",
    "control": "ctrl",
}
DEFAULTS: dict[str, str | None] = {
    "push_to_talk": "f9",
    "push_to_talk_alt": None,
    "toggle": None,
    "cancel": "esc",
    "copy_last": "ctrl+alt+c",
    "quit": "ctrl+alt+q",
}
SERVICE_EXPECTED = {
    "cancel": "esc",
    "copy_last": "ctrl+alt+c",
    "quit": "ctrl+alt+q",
}
# Комбинации, которые нельзя назначать пользователю: они закрывают вкладку
# или приложение, либо являются стандартными командами редактирования.
HARD_CTRL_KEYS = frozenset({"c", "v", "x", "z", "y", "a", "s", "w", "q"})
HARD_RESERVED = frozenset({"ctrl+alt+c", "ctrl+alt+q"})
FUNCTION_WARNINGS = frozenset({"f1", "f5", "f10", "f11", "f12"})
WARNING_TEXT = "Эта комбинация сработает и в программе, где вы диктуете."


@dataclass(frozen=True)
class Binding:
    """Разобранная каноническая привязка."""

    text: str
    mouse: str | None
    modifiers: frozenset[str]
    key: str | None

    @property
    def is_mouse(self) -> bool:
        return self.mouse is not None

    @property
    def is_function_key(self) -> bool:
        return self.key in FUNCTION_KEYS


@dataclass(frozen=True)
class Warning:
    """Мягкое предупреждение; message одинаковый по требованию UI."""

    code: str
    message: str = WARNING_TEXT


@dataclass(frozen=True)
class ResolutionIssue:
    """Что было исправлено при разрешении конфига."""

    role: str
    reason: str
    old: object
    new: object


@dataclass(frozen=True)
class Resolution:
    """Результат разрешения конфига: только значения в памяти."""

    bindings: dict[str, str | None]
    issues: tuple[ResolutionIssue, ...]
    warnings: tuple[Warning, ...]


def _error(message: str) -> HotkeyError:
    return HotkeyError(detail=message, user_message=message)


def _normal_key(key: str) -> str:
    value = key.strip().casefold()
    value = ALIASES.get(value, value)
    if value not in KEY_NAMES:
        raise _error(f"Неподдерживаемая клавиша: {key}.")
    return value


def _parts(value: Any) -> tuple[list[str], str]:
    if value is None:
        raise _error("Пустая привязка.")
    text = str(value).strip().casefold()
    if not text:
        raise _error("Пустая привязка.")
    if text in MOUSE_KEYS:
        return [], text
    chunks = [part.strip() for part in text.split("+")]
    if not chunks or any(not part for part in chunks):
        raise _error(f"Некорректная комбинация: {value}.")
    key = _normal_key(chunks[-1])
    modifiers = chunks[:-1]
    normalized_mods: list[str] = []
    for modifier in modifiers:
        modifier = ALIASES.get(modifier, modifier)
        if modifier not in MODIFIER_ORDER:
            raise _error(f"Неподдерживаемый модификатор: {modifier}.")
        if modifier in normalized_mods:
            continue
        normalized_mods.append(modifier)
    return normalized_mods, key


def parse(value: Any) -> Binding:
    """Разобрать и канонизировать привязку."""
    modifiers, key_or_mouse = _parts(value)
    if key_or_mouse in MOUSE_KEYS:
        if modifiers:
            raise _error("Кнопка мыши не сочетается с модификаторами.")
        return Binding(key_or_mouse, key_or_mouse, frozenset(), None)
    mods = frozenset(modifiers)
    ordered = [modifier for modifier in MODIFIER_ORDER if modifier in mods]
    text = "+".join([*ordered, key_or_mouse])
    return Binding(text, None, mods, key_or_mouse)


def canonical(value: Any) -> str:
    """Привести привязку к одной строке; ошибка — HotkeyError."""
    return parse(value).text


def _display_key(key: str) -> str:
    if key in FUNCTION_KEYS:
        return key.upper()
    if len(key) == 1 and key.isalnum():
        return key.upper()
    return {
        "space": "Space",
        "enter": "Enter",
        "tab": "Tab",
        "backspace": "Backspace",
        "delete": "Delete",
        "insert": "Insert",
        "home": "Home",
        "end": "End",
        "pageup": "PageUp",
        "pagedown": "PageDown",
        "up": "Up",
        "down": "Down",
        "left": "Left",
        "right": "Right",
        "esc": "Esc",
    }.get(key, key)


def format_binding(value: Any) -> str:
    """Человекочитаемая запись: ctrl+c → Ctrl+C, mouse_x1 → Mouse X1."""
    binding = parse(value)
    if binding.is_mouse:
        return {
            "mouse_x1": "Mouse X1",
            "mouse_x2": "Mouse X2",
            "mouse_middle": "Mouse Middle",
        }.get(binding.mouse or "", binding.mouse or "")
    labels = {
        "ctrl": "Ctrl",
        "alt": "Alt",
        "shift": "Shift",
    }
    parts = [labels[name] for name in MODIFIER_ORDER if name in binding.modifiers]
    if binding.key is not None:
        parts.append(_display_key(binding.key))
    return "+".join(parts)


def is_mouse(value: Any) -> bool:
    return parse(value).is_mouse


def _mod_names(binding: Binding) -> set[str]:
    return set(binding.modifiers)


def is_system_reserved(value: Any) -> bool:
    """Жёсткий системный/редакторский запрет. Невалидная строка — False."""
    try:
        binding = parse(value)
    except HotkeyError:
        return False
    if binding.is_mouse:
        return False
    key = binding.key or ""
    mods = _mod_names(binding)
    if key == "f4" and ("ctrl" in mods or "alt" in mods):
        return True
    if key == "delete" and {"ctrl", "alt"}.issubset(mods):
        return True
    if key == "tab" and "alt" in mods:
        return True
    if key == "space" and "alt" in mods and "ctrl" not in mods:
        return True
    if mods == {"ctrl"} and key in HARD_CTRL_KEYS:
        return True
    return binding.text in HARD_RESERVED


def conflicts(first: str | None, second: str | None) -> bool:
    """Точное совпадение после canonical(); None не конфликтует."""
    if first is None or second is None:
        return False
    return canonical(first) == canonical(second)


def _validate_user(role: str, binding: Binding) -> str | None:
    label = format_binding(binding.text)
    if binding.is_mouse:
        if role not in ("push_to_talk", "push_to_talk_alt", "toggle"):
            return f"{label}: мышь доступна только для записи."
        return None
    key = binding.key or ""
    mods = _mod_names(binding)
    if key == "esc":
        return "Esc зарезервирован для отмены и не назначается."
    if is_system_reserved(binding.text):
        if key in HARD_CTRL_KEYS and mods == {"ctrl"}:
            if key in {"w", "q"}:
                reason = "закрывает вкладку или приложение"
            else:
                reason = "стандартная команда приложений"
            return f"{label}: {reason}. Нажатие получит и программа, где вы диктуете."
        if key == "f4":
            reason = "закрывает окно"
        elif key == "delete":
            reason = "системное сочетание Windows"
        elif key == "tab":
            reason = "переключает окна"
        elif key == "space":
            reason = "открывает системное меню окна"
        elif key in {"c", "q"} and mods == {"ctrl", "alt"}:
            action = "Скопировать последний текст" if key == "c" else "Завершить GovoRun"
            return f"{label}: зарезервировано за действием «{action}»."
        else:
            reason = "зарезервировано системой или GovoRun"
        return f"{label}: {reason}."
    if key not in FUNCTION_KEYS:
        if not ({"ctrl", "alt"} & mods):
            return (
                f"{label}: нужен Ctrl или Alt. "
                "Shift сам по себе не считается модификатором."
            )
    return None


def validate(role: str, value: Any) -> tuple[str | None, str | None]:
    """Проверить привязку для роли.

    Возвращает (canonical, None) либо (None, текст ошибки).
    Пустое значение разрешено только для дополнительного PTT и toggle.
    """
    if role not in ROLES:
        raise ValueError(f"unknown hotkey role: {role}")
    if value is None or (isinstance(value, str) and not value.strip()):
        if role in OPTIONAL_ROLES:
            return None, None
        return None, "Для этой роли комбинация обязательна."
    try:
        binding = parse(value)
    except HotkeyError as exc:
        return None, exc.user_message
    if role in SERVICE_ROLES:
        expected = SERVICE_EXPECTED[role]
        if binding.text != expected:
            return None, f"Служебное действие закреплено за {expected}."
        return expected, None
    error = _validate_user(role, binding)
    if error is not None:
        return None, error
    return binding.text, None


def warnings(value: Any) -> tuple[Warning, ...]:
    """Мягкие предупреждения для уже канонизированной/валидной привязки."""
    try:
        binding = parse(value)
    except HotkeyError:
        return ()
    if binding.is_mouse:
        return (Warning("mouse"),)
    key = binding.key or ""
    mods = _mod_names(binding)
    if key in FUNCTION_KEYS:
        if not mods and key in FUNCTION_WARNINGS:
            return (Warning("function_key"),)
        return ()
    if mods == {"ctrl"} or mods == {"alt"}:
        return (Warning("app_command"),)
    if mods == {"ctrl", "alt"} and (key in LETTER_KEYS or key in DIGIT_KEYS):
        return (Warning("altgr"),)
    if mods == {"ctrl", "shift"} and key in LETTER_KEYS:
        return (Warning("app_shortcut"),)
    return ()


def _default_for(role: str) -> str | None:
    return DEFAULTS[role]


def resolve_config(hotkeys: Mapping[str, Any] | None) -> Resolution:
    """Разрешить конфиг в памяти: значения, исправления и предупреждения.

    Файл не изменяется. Служебные действия фиксированы.
    """
    source = hotkeys if isinstance(hotkeys, Mapping) else {}
    bindings: dict[str, str | None] = {}
    issues: list[ResolutionIssue] = []

    for role in ROLES:
        raw = source.get(role, DEFAULTS[role])
        if role in SERVICE_ROLES:
            expected = SERVICE_EXPECTED[role]
            bindings[role] = expected
            try:
                normalized = canonical(raw) if raw not in (None, "") else None
            except HotkeyError:
                normalized = None
            if normalized != expected:
                issues.append(
                    ResolutionIssue(role, "service_fixed", raw, expected)
                )
            continue

        try:
            normalized, error = validate(role, raw)
        except Exception as exc:  # noqa: BLE001 — конфиг не должен ронять запуск
            normalized, error = None, type(exc).__name__
        if error is not None:
            fallback = _default_for(role)
            bindings[role] = fallback
            issues.append(ResolutionIssue(role, "invalid", raw, fallback))
        else:
            bindings[role] = normalized

    for high, low in (
        ("push_to_talk", "push_to_talk_alt"),
        ("push_to_talk", "toggle"),
        ("push_to_talk_alt", "toggle"),
    ):
        if conflicts(bindings[high], bindings[low]):
            old = bindings[low]
            bindings[low] = None
            issues.append(
                ResolutionIssue(low, "conflict", old, None)
            )

    collected: list[Warning] = []
    seen: set[str] = set()
    for role in USER_ROLES:
        for warning in warnings(bindings[role]):
            if warning.code not in seen:
                seen.add(warning.code)
                collected.append(warning)
    return Resolution(bindings, tuple(issues), tuple(collected))
