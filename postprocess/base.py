"""Контракт постобработки текста GovoRun.

Модуль не зависит от `dictate.py` и не импортирует тяжёлые пакеты: это чистые
функции над строкой. Текст никогда не логируется — только метрики.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

# Профили вывода: документ требует заглавной буквы, терминал/IDE — нет.
PROFILES = ("default", "document", "terminal", "ide")

# Адреса, e-mail, числа и версии в начале строки не капитализируем: иначе
# document испортит URL/почту/версию.
_PROTECTED_START_RE = re.compile(
    r"^(?:https?://|www\.|[\w.+-]+@[\w.-]+\.\w+|\d|v?\d+(?:\.\d+){2,})",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TextContext:
    """Контекст применения текста (пока без UI и определения активного окна)."""

    profile: str = "default"
    app: str | None = None


@runtime_checkable
class PostProcessor(Protocol):
    """Минимальный контракт постпроцессора."""

    def process(self, text: str, ctx: TextContext | None = None) -> str:
        ...


def _capitalize_first_letter(text: str) -> str:
    """Поднять первую букву, не трогая URL/e-mail/числа и остальной текст."""
    index = next((i for i, char in enumerate(text) if not char.isspace()), -1)
    if index < 0:
        return text
    first = text[index]
    if not first.isalpha() or not first.islower():
        return text
    if _PROTECTED_START_RE.match(text[index:]):
        return text
    return text[:index] + first.upper() + text[index + 1:]


def format_for_profile(text: str, profile: str = "default") -> str:
    """Привести текст к профилю вывода.

    * `default` — без изменений (GigaAM уже расставляет регистр и знаки);
    * `document` — заглавная только при пустом/нижнем старте, пунктуация
      GigaAM сохраняется, точка не добавляется;
    * `terminal`/`ide` — без принудительной капитализации и без точки;
    * неизвестный профиль — как `default`.
    """
    if not isinstance(text, str):
        return ""
    if not text:
        return text
    key = str(profile or "default").strip().lower()
    if key == "document":
        return _capitalize_first_letter(text)
    # default/terminal/ide/unknown: не добавляем точку и не капитализируем.
    return text
