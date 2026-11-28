"""Профили приложений и paste-хорды (T-4.5).

Чистый модуль без WinAPI и без чтения title: профиль определяется только по
basename exe-файла в нижнем регистре. Правила по умолчанию заданы таблицей,
пользовательские переопределения приходят из конфига (`from_config`).

Ошибки конфига не роняют вставку: битые записи пропускаются с warning-счётчиком,
а правила остаются рабочими. Ни title, ни текст, ни значения пользовательских
ключей в логи не пишутся — только имена полей и типы ошибок.
"""
from __future__ import annotations

import logging
import ntpath
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT = "default"
TERMINAL = "terminal"
IDE = "ide"
DOCUMENT = "document"

PROFILES = (DEFAULT, TERMINAL, IDE, DOCUMENT)

# Ключи — basename exe в нижнем регистре; полный путь не важен.
_BUILTIN: dict[str, str] = {
    "windowsterminal.exe": TERMINAL,
    "conhost.exe": TERMINAL,
    "powershell.exe": TERMINAL,
    "pwsh.exe": TERMINAL,
    "cmd.exe": TERMINAL,
    "code.exe": IDE,
    "devenv.exe": IDE,
    "pycharm64.exe": IDE,
    "idea64.exe": IDE,
    "winword.exe": DOCUMENT,
    "excel.exe": DOCUMENT,
    "notepad.exe": DOCUMENT,
}

_BASE_CHORD: dict[str, tuple[str, ...]] = {
    DEFAULT: ("ctrl", "v"),
    DOCUMENT: ("ctrl", "v"),
    IDE: ("ctrl", "v"),
    TERMINAL: ("ctrl", "shift", "v"),
}


def _basename(exe: Any) -> str:
    """Привести exe к нижнерегистровому basename; не читать title."""
    if not isinstance(exe, str) or not exe.strip():
        return ""
    # ntpath кроссплатформен: 'C:\\Tools\\Code.exe' и '/usr/bin/code.exe'.
    return ntpath.basename(exe.strip().replace("/", "\\")).casefold()


def normalize_profile(value: Any) -> str:
    """Привести профиль к одному из известных; неизвестное → default."""
    if not isinstance(value, str):
        return DEFAULT
    key = value.strip().casefold()
    return key if key in PROFILES else DEFAULT


def classify_profile(exe: str, title: str = "") -> str:
    """Классифицировать процесс по basename exe (регистр не важен).

    `title` принят для совместимости вызовов и намеренно не используется:
    заголовок окна может содержать приватный текст и в логи не попадает.
    """
    del title
    return _BUILTIN.get(_basename(exe), DEFAULT)


def _chord(value: Any) -> tuple[str, ...] | None:
    """Разобрать хорду из строки 'ctrl+shift+v' или последовательности."""
    if isinstance(value, str):
        parts = tuple(
            part.strip().casefold() for part in value.split("+") if part.strip()
        )
        return parts or None
    if isinstance(value, Iterable) and not isinstance(value, (str, bytes, Mapping)):
        parts = tuple(
            str(part).strip().casefold() for part in value if str(part).strip()
        )
        return parts or None
    return None


def profile_paste_chord(
    profile: str, overrides: Mapping[str, Any] | None = None
) -> tuple[str, ...]:
    """Хорда вставки для профиля.

    `overrides` — `{profile: chord}`, где chord — последовательность клавиш
    `("ctrl","shift","v")` или строка `"ctrl+shift+v"`. Неизвестный профиль
    и битый override дают штатную хорду `default`.
    """
    key = normalize_profile(profile)
    chord = _BASE_CHORD.get(key, _BASE_CHORD[DEFAULT])
    if not overrides:
        return chord
    try:
        if key in overrides:
            custom = _chord(overrides[key])
            return custom if custom else chord
    except Exception as exc:  # noqa: BLE001 — конфиг мог быть чем угодно
        logger.warning("profile_chord_override_invalid error=%s", type(exc).__name__)
    return chord


@dataclass
class ProfileRules:
    """Готовые правила: флаг включения + переопределения из конфига."""

    enabled: bool = True
    overrides: dict[str, str] = field(default_factory=dict)
    paste_overrides: dict[str, tuple[str, ...]] = field(default_factory=dict)
    chord_overrides: dict[str, tuple[str, ...]] = field(default_factory=dict)
    warnings: int = 0

    @classmethod
    def from_config(cls, settings: Any) -> "ProfileRules":
        """Собрать правила из настроек (то же, что модульный `from_config`)."""
        return from_config(settings)

    def profile_for(self, exe: str, title: str = "") -> str:
        """Профиль для exe с учётом `enabled` и пользовательских override."""
        del title
        if not self.enabled:
            return DEFAULT
        name = _basename(exe)
        if not name:
            return DEFAULT
        if name in self.overrides:
            return self.overrides[name]
        return _BUILTIN.get(name, DEFAULT)

    def paste_chord(self, profile: str, exe: str | None = None) -> tuple[str, ...]:
        """Хорда вставки: сначала override для exe, затем для профиля."""
        key = normalize_profile(profile)
        if exe is not None:
            custom = self.paste_overrides.get(_basename(exe))
            if custom:
                return custom
        return profile_paste_chord(key, self.chord_overrides)


def _parse_override(exe: Any, rule: Any, rules: ProfileRules) -> None:
    """Разобрать запись profiles.overrides; битые — warning и пропуск."""
    name = _basename(exe)
    if not name:
        rules.warnings += 1
        logger.warning("profile_override_invalid field=exe")
        return

    profile: Any = rule
    chord: tuple[str, ...] | None = None
    if isinstance(rule, Mapping):
        # Совместимость со схемой core.config: {"profile": ..., "paste": ...}.
        profile = rule.get("profile", DEFAULT)
        chord = _chord(rule.get("paste"))
    elif not isinstance(rule, str):
        rules.warnings += 1
        logger.warning("profile_override_invalid field=rule")
        return

    if not isinstance(profile, str) or not profile.strip():
        rules.warnings += 1
        logger.warning("profile_override_invalid field=profile")
        return
    key = profile.strip().casefold()
    if key not in PROFILES:
        rules.warnings += 1
        logger.warning("profile_override_invalid field=profile")
        return

    rules.overrides[name] = key
    if chord:
        rules.paste_overrides[name] = chord


def _parse_chords(value: Any, rules: ProfileRules) -> None:
    """Прочитать переопределения хорд по профилю (profiles.chords/paste)."""
    if not isinstance(value, Mapping):
        rules.warnings += 1
        logger.warning("profile_chords_invalid type=%s", type(value).__name__)
        return
    for profile, chord in value.items():
        key = normalize_profile(profile)
        parsed = _chord(chord)
        if key == DEFAULT and not (isinstance(profile, str) and profile.strip().casefold() == DEFAULT):
            rules.warnings += 1
            logger.warning("profile_chords_invalid field=profile")
            continue
        if not parsed:
            rules.warnings += 1
            logger.warning("profile_chords_invalid field=chord")
            continue
        rules.chord_overrides[key] = parsed


def from_config(settings: Any) -> ProfileRules:
    """Собрать правила из настроек; при любом сбое — рабочие default-ы.

    Читаются `injection.app_profiles`, `profiles.overrides` и опционально
    `profiles.chords`/`profiles.paste`. Отсутствие ключей, чужие типы и битые
    записи не вызывают исключений: профиль становится `default` для такого exe,
    а счётчик `warnings` увеличивается.
    """
    rules = ProfileRules()
    if not isinstance(settings, Mapping):
        if settings is not None:
            rules.warnings += 1
            logger.warning("profile_config_invalid type=%s", type(settings).__name__)
        return rules

    try:
        injection = settings.get("injection")
        if isinstance(injection, Mapping) and "app_profiles" in injection:
            flag = injection.get("app_profiles")
            if isinstance(flag, bool):
                rules.enabled = flag
            else:
                rules.warnings += 1
                logger.warning("profile_flag_invalid type=%s", type(flag).__name__)
        elif injection is not None and not isinstance(injection, Mapping):
            rules.warnings += 1
            logger.warning("profile_config_invalid field=injection")

        profiles = settings.get("profiles")
        if isinstance(profiles, Mapping):
            overrides = profiles.get("overrides")
            if overrides is not None:
                if isinstance(overrides, Mapping):
                    for exe, rule in overrides.items():
                        try:
                            _parse_override(exe, rule, rules)
                        except Exception as exc:  # noqa: BLE001 — битая запись не роняет остальные
                            rules.warnings += 1
                            logger.warning(
                                "profile_override_invalid error=%s", type(exc).__name__
                            )
                else:
                    rules.warnings += 1
                    logger.warning(
                        "profile_overrides_invalid type=%s", type(overrides).__name__
                    )
            for key in ("chords", "paste"):
                if key in profiles:
                    _parse_chords(profiles[key], rules)
        elif profiles is not None:
            rules.warnings += 1
            logger.warning("profile_config_invalid field=profiles")
    except Exception as exc:  # noqa: BLE001 — конфиг редактируемый, падать нельзя
        rules.warnings += 1
        logger.warning("profile_config_read_failed error=%s", type(exc).__name__)
    return rules


def profile_for(exe: str, settings: Any = None, title: str = "") -> str:
    """Удобный вызов: встроенная классификация + override из конфига."""
    if settings is None:
        return classify_profile(exe, title)
    return from_config(settings).profile_for(exe, title)
