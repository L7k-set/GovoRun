"""Фильтр слов-паразитов v2 (T-3.1) без внешних зависимостей.

Осторожно: `aggressive` удаляет «короче», «собственно», «в общем», «значит»,
«как бы», «типа», «вот» в любом месте и **может изменить смысл фразы** —
включайте его только явной настройкой. Уровень `soft` (по умолчанию) трогает
только явные затянутые звуки и стартовые «ну»/«ну вот»/«типа»/«как бы»/«вот».

Удаление всегда локально: токен убирается вместе с **не более чем одной**
соседней запятой и прилегающими пробелами. Глобальных замен пунктуации нет,
поэтому `12:30`, `1,5`, `3.14`, `v1.2.3`, URL и e-mail не повреждаются.
Одиночные союзы «а», «и», «но», «же» и «пришёл, а его нет» не трогаются.
"""
from __future__ import annotations

import re

# Порядок важен: более длинные варианты раньше коротких.
STRETCHED = ("э-э+", "эм+", "мм+", "а-а+", "м-м+", "аа+", "э+")
AGGRESSIVE_ONLY = ("короче", "собственно", "в общем", "значит")

LEVELS = ("off", "soft", "aggressive")

_STRETCHED_RE = re.compile("|".join(STRETCHED))

# \w уже включает кириллицу; @ исключён, чтобы не трогать e-mail.
_TOKEN_RE = re.compile(
    r"(?<![\w@])("
    r"ну\s+вот|как\s+бы|в\s+общем|"
    r"э-э+|эм+|мм+|а-а+|м-м+|аа+|э+|"
    r"ну|вот|типа|короче|собственно|значит"
    r")(?![\w@])",
    re.IGNORECASE,
)
# Числа, версии, адреса: совпадения внутри этих фрагментов пропускаются.
_PROTECTED_RE = re.compile(
    r"https?://\S+|www\.\S+|\b[\w-]+(?:\.[\w-]+)+(?:[/?#][^\s]*)?"
    r"|\b[\w.+-]+@[\w.-]+\.\w+"
    r"|\b\d+(?:[.,:]\d+)+(?:\.\d+)*\b|\bv?\d+(?:\.\d+){2,}\b",
    re.IGNORECASE,
)


def _protected_spans(text: str) -> list[tuple[int, int]]:
    return [match.span() for match in _PROTECTED_RE.finditer(text)]


def _sentence_start(text: str, start: int) -> bool:
    """Начало текста/строки или сразу после ., !, ? (пробелы не мешают)."""
    index = start - 1
    while index >= 0 and text[index] in " \t":
        index -= 1
    if index < 0 or text[index] in ".!?\n":
        return True
    # Допуск архитектуры: `^,?\s*ну\b` — запятая в самом начале.
    return text[index] == "," and not text[:index].strip(" \t,")


def _comma_adjacent(text: str, start: int, end: int) -> bool:
    """Соседняя запятая есть; поиск только через пробелы, без перехода строк."""
    right = end
    while right < len(text) and text[right] in " \t":
        right += 1
    if right < len(text) and text[right] == ",":
        return True
    left = start - 1
    while left >= 0 and text[left] in " \t":
        left -= 1
    return left >= 0 and text[left] == ","


def _should_remove(
    token: str, level: str, text: str, start: int, end: int
) -> bool:
    key = " ".join(token.lower().split())
    if _STRETCHED_RE.fullmatch(key):
        return True
    if key == "ну вот":
        return _sentence_start(text, start)
    if key == "ну":
        return _sentence_start(text, start)
    if key in ("как бы", "типа", "вот"):
        if not _comma_adjacent(text, start, end) and key == "вот":
            return False  # «Вот что: важно» — не паразит
        return level == "aggressive" or (
            level == "soft" and _sentence_start(text, start)
        )
    if key in AGGRESSIVE_ONLY:
        return level == "aggressive"
    return False


def _removal_span(text: str, start: int, end: int) -> tuple[int, int]:
    """Токен + не более одной соседней запятой + прилегающие пробелы."""
    right = end
    while right < len(text) and text[right] in " \t":
        right += 1
    if right < len(text) and text[right] == ",":
        after = right + 1
        while after < len(text) and text[after] in " \t":
            after += 1
        return start, after

    left = start - 1
    while left >= 0 and text[left] in " \t":
        left -= 1
    if left >= 0 and text[left] == ",":
        # Запятую слева сохраняем: «и всё, значит так» → «и всё, так».
        # Пробел после запятой (между ней и токеном) убираем, но пробел
        # после токена оставляем — он отделяет следующее слово.
        if left + 1 == start or not text[left + 1:start].strip():
            return left + 1, end
        return start, end

    after = end
    while after < len(text) and text[after] in " \t":
        after += 1
    if after > end:
        return start, after
    before = start
    while before > 0 and text[before - 1] in " \t":
        before -= 1
    return before, end


def _carry_first_case(original: str, result: str) -> str:
    """Если исходник начинался с заглавной, capitalization сохраняем."""
    if not original or not result:
        return result
    old = next((char for char in original if not char.isspace()), "")
    position = next(
        (index for index, char in enumerate(result) if not char.isspace()), -1
    )
    if position < 0 or not old.isupper():
        return result
    char = result[position]
    if not char.islower():
        return result
    return result[:position] + char.upper() + result[position + 1:]


def clean_filler(text: str, level: str = "soft") -> str:
    """Удалить слова-паразиты на уровне `off`, `soft` или `aggressive`.

    `off` возвращает строку как есть. `soft` убирает затянутые звуки и
    стартовые «ну»/«ну вот»/«типа»/«как бы»/«вот». `aggressive` дополнительно
    убирает «короче», «собственно», «в общем», «значит» и те же слова в середине
    фразы; **это может изменить смысл сказанного**.

    Пустой вход возвращается пустым. Регистр первого слова сохраняется: если
    исходник начинался с заглавной, заглавной остаётся и первое слово результата;
    фрагмент со строчной буквы не капитализируется принудительно.
    """
    if level not in LEVELS:
        raise ValueError(f"unknown filler level: {level!r}")
    if level == "off" or not text:
        return text

    protected = _protected_spans(text)
    spans: list[tuple[int, int]] = []
    for match in _TOKEN_RE.finditer(text):
        start, end = match.span()
        if any(start < stop and end > begin for begin, stop in protected):
            continue
        if _should_remove(match.group(1), level, text, start, end):
            spans.append(_removal_span(text, start, end))

    if not spans:
        return text

    # Соседние удаления могут пересекаться (запятая между двумя паразитами).
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    result = text
    for start, end in reversed(merged):
        result = result[:start] + result[end:]
    if merged[0][0] == 0:
        # Удаление началось с первого символа — пробелы после него тоже его.
        result = result.lstrip(" \t")
    return _carry_first_case(text, result)
