"""Личный словарь GovoRun (T-3.3): загрузка JSON/TSV и замена по границам слов.

Внешних зависимостей нет; `dictate.py` не импортируется. Путь к словарю
всегда передаётся в `load_dictionary(path)` — по умолчанию ничего не читается.
Ошибки файла не поднимают исключение: возвращается пустой словарь с полем
`error` и предупреждением в лог.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

logger = logging.getLogger(__name__)

MAX_ENTRIES = 5000


@dataclass(frozen=True)
class Entry:
    """Одна запись: что распозналось → что нужно выдать."""

    source: str
    target: str


class Dictionary(list[Entry]):
    """Список записей со счётчиком пропусков и текстом ошибки загрузки."""

    def __init__(
        self,
        entries: Iterable[Entry] = (),
        *,
        warnings: int = 0,
        error: str | None = None,
    ) -> None:
        super().__init__(entries)
        self.warnings = warnings
        self.error = error


# Дефис и подчёркивание считаем частью слова: «абм-тест» не должен меняться.
# protect: адреса, числа с разделителями и версии — внутри них замен нет.
_PROTECTED_RE = re.compile(
    r"https?://\S+|www\.\S+|\b[\w-]+(?:\.[\w-]+)+(?:[/?#][^\s]*)?"
    r"|\b[\w.+-]+@[\w.-]+\.\w+"
    r"|\b\d+(?:[.,:]\d+)+(?:\.\d+)*\b|\bv?\d+(?:\.\d+){2,}\b",
    re.IGNORECASE,
)


def _clean_pair(source: object, target: object) -> Entry | None:
    """Вернуть запись только для двух непустых строк."""
    if not isinstance(source, str) or not isinstance(target, str):
        return None
    source, target = source.strip(), target.strip()
    if not source or not target:
        return None
    return Entry(source, target)


_FOLD = str.maketrans({"ё": "е", "Ё": "Е"})
_FUZZY_VOWELS = "еэёи"
_AO_VOWELS = "ао"
_DOUBLE_CONSONANTS = "бвгдзклмнпрстфх"


def _normalized(text: str) -> str:
    return text.casefold().translate(_FOLD)


def _key_tokens(text: str) -> list[str]:
    return [part for part in re.split(r"[ \t-]+", _normalized(text)) if part]


def _letter_count(text: str) -> int:
    return sum(1 for char in _normalized(text) if char.isalpha())


def _char_pattern(
    char: str, fuzzy_vowels: bool, fuzzy_ao: bool, fuzzy_double: bool
) -> str:
    if fuzzy_vowels and char in _FUZZY_VOWELS:
        return f"[{_FUZZY_VOWELS}]"
    if char in ("е", "ё"):
        return "[её]"
    if fuzzy_ao and char in _AO_VOWELS:
        return f"[{_AO_VOWELS}]"
    if fuzzy_double and char in _DOUBLE_CONSONANTS:
        return f"{re.escape(char)}{{1,2}}"
    return re.escape(char)


def _key_pattern(source: str) -> str | None:
    """Собрать regex одного ключа с окончаниями и нечёткими гласными."""
    tokens = _key_tokens(source)
    if not tokens:
        return None
    letters = _letter_count(source)
    fuzzy_vowels = letters >= 6
    fuzzy_double = letters >= 7
    fuzzy_ao = letters >= 7
    parts: list[str] = []
    for index, token in enumerate(tokens):
        chars: list[str] = []
        previous: str | None = None
        for char in token:
            if fuzzy_double and char == previous and char in _DOUBLE_CONSONANTS:
                continue
            chars.append(char)
            previous = char
        last = index == len(tokens) - 1
        ending = ""
        if last and chars and chars[-1] == "а":
            chars = chars[:-1]
            ending = "(?:а|е|у|ой|ою)"
        elif last:
            ending = "(?:а|у|е|ом|ем|ой|ою|ю|я)?"
        parts.append(
            "".join(
                _char_pattern(char, fuzzy_vowels, fuzzy_ao, fuzzy_double)
                for char in chars
            )
            + ending
        )
    return r"[ \t-]*".join(parts)


def _skeleton(compact: str) -> str:
    value = re.sub(r"[еэёи]", "e", compact)
    value = re.sub(r"[ао]", "a", value)
    return re.sub(r"(.)\1+", r"\1", value)


def _capitalize_target(matched: str, target: str) -> str:
    if (
        matched[:1].isupper()
        and target
        and target[0].isalpha()
        and target[0].islower()
    ):
        return target[0].upper() + target[1:]
    return target


class CompiledDictionary:
    """Скомпилированный один раз движок замен."""

    def __init__(self, entries: Iterable[Entry] = ()) -> None:
        grouped: dict[str, list[Entry]] = {}
        order: list[str] = []
        self.entries: list[Entry] = []
        for entry in entries:
            if not entry.source or not entry.target:
                continue
            compact = "".join(_key_tokens(entry.source))
            if not compact:
                continue
            self.entries.append(entry)
            if compact not in grouped:
                grouped[compact] = []
                order.append(compact)
            grouped[compact].append(entry)

        duplicates = 0
        skeleton_owners: dict[str, str] = {}
        conflicts = 0
        for compact in order:
            variants = grouped[compact]
            duplicates += max(0, len(variants) - 1)
            skeleton = _skeleton(compact)
            owner = skeleton_owners.get(skeleton)
            if owner is not None and owner != compact:
                conflicts += 1
            skeleton_owners[skeleton] = compact
        if duplicates:
            logger.warning("dictionary_duplicates count=%d", duplicates)
        if conflicts:
            logger.warning("dictionary_conflicts count=%d", conflicts)

        items: list[tuple[str, str]] = []
        for compact in order:
            variants = grouped[compact]
            target = variants[-1].target
            items.extend((entry.source, target) for entry in variants)
        items.sort(
            key=lambda item: (-len(_normalized(item[0])), _normalized(item[0]))
        )

        alternatives: list[str] = []
        self.targets: dict[str, str] = {}
        for index, (source, target) in enumerate(items):
            pattern = _key_pattern(source)
            if pattern is None:
                continue
            group = f"g{index}"
            alternatives.append(
                rf"(?<![\w-])(?P<{group}>{pattern})(?![\w-])"
            )
            self.targets[group] = target
        self.pattern = (
            re.compile("|".join(alternatives), re.IGNORECASE)
            if alternatives
            else None
        )

    def __iter__(self):
        return iter(self.entries)

    def __len__(self) -> int:
        return len(self.entries)

    def apply(self, text: str) -> str:
        if not text or self.pattern is None:
            return text
        protected = [match.span() for match in _PROTECTED_RE.finditer(text)]
        pieces: list[str] = []
        cursor = 0
        for match in self.pattern.finditer(text):
            start, end = match.span()
            if any(start < stop and end > begin for begin, stop in protected):
                continue
            group = match.lastgroup
            if group is None:
                continue
            target = self.targets.get(group)
            if target is None:
                continue
            pieces.append(text[cursor:start])
            pieces.append(_capitalize_target(match.group(), target))
            cursor = end
        pieces.append(text[cursor:])
        return "".join(pieces)


def compile_dictionary(entries: Iterable[Entry] = ()) -> CompiledDictionary:
    return CompiledDictionary(entries)


def _parse_json(text: str, path: Path) -> tuple[list[Entry], int]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in {path}: line {exc.lineno} column {exc.colno}") from exc

    entries: list[Entry] = []
    warnings = 0
    if isinstance(data, dict):
        pairs = data.items()
    elif isinstance(data, list):
        pairs = []
        for item in data:
            if isinstance(item, dict):
                pairs.append((item.get("from"), item.get("to")))
            else:
                warnings += 1
    else:
        raise ValueError(f"unsupported JSON structure in {path}: {type(data).__name__}")

    for source, target in pairs:
        entry = _clean_pair(source, target)
        if entry is None:
            warnings += 1
        else:
            entries.append(entry)
    return entries, warnings


def _parse_tsv(text: str) -> tuple[list[Entry], int]:
    entries: list[Entry] = []
    warnings = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            warnings += 1
            continue
        if stripped.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 2:
            warnings += 1
            continue
        entry = _clean_pair(fields[0], fields[1])
        if entry is None:
            warnings += 1
        else:
            entries.append(entry)
    return entries, warnings


def load_dictionary(path: str | Path | None) -> Dictionary:
    """Прочитать словарь из JSON или TSV; никогда не падает на плохом файле.

    Возвращает `Dictionary` (подкласс `list[Entry]`) с полями `warnings`
    (пропущенные/битые строки) и `error` (текст ошибки файла или `None`).
    """
    if path is None:
        error = "dictionary path is not set"
        logger.warning("dictionary_load_failed error=%s", error)
        return Dictionary(warnings=1, error=error)

    source = Path(path)
    try:
        text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        error = f"cannot read dictionary {source}: {type(exc).__name__}"
        logger.warning("dictionary_load_failed error=%s", error)
        return Dictionary(warnings=1, error=error)

    looks_json = source.suffix.lower() == ".json"
    if source.suffix.lower() not in (".json", ".tsv", ".txt"):
        looks_json = text.lstrip()[:1] in ("{", "[")

    try:
        entries, warnings = _parse_json(text, source) if looks_json else _parse_tsv(text)
    except ValueError as exc:
        error = str(exc)
        logger.warning("dictionary_load_failed error=%s", error)
        return Dictionary(warnings=1, error=error)

    if len(entries) > MAX_ENTRIES:
        warnings += len(entries) - MAX_ENTRIES
        entries = entries[:MAX_ENTRIES]
        logger.warning(
            "dictionary_truncated limit=%d skipped=%d", MAX_ENTRIES, warnings
        )
    if warnings:
        logger.warning("dictionary_skipped_invalid count=%d", warnings)
    logger.info("dictionary_loaded entries=%d warnings=%d path=%s", len(entries), warnings, source)
    result = Dictionary(entries, warnings=warnings)
    try:
        result.matcher = CompiledDictionary(result)
    except Exception as exc:  # noqa: BLE001 — битый словарь не должен ронять приложение
        logger.warning("dictionary_compile_failed error=%s", type(exc).__name__)
    return result


def apply_dictionary(
    text: str, entries: Iterable[Entry] | CompiledDictionary
) -> str:
    """Заменить термины по скомпилированному словарю.

    Для ``CompiledDictionary`` регулярное выражение уже готово; для плоского
    списка оно собирается здесь для обратной совместимости тестов.
    """
    if isinstance(entries, CompiledDictionary):
        matcher = entries
    else:
        cached = getattr(entries, "matcher", None)
        matcher = (
            cached
            if isinstance(cached, CompiledDictionary)
            else CompiledDictionary(entries)
        )
    return matcher.apply(text)
