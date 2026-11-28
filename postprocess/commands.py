"""Голосовые команды пунктуации и отмены (T-3.2 / T-3.2b), без зависимостей.

Команды распознаются только по границам слов/фраз и без учёта регистра:
"точка" внутри "точками" или "подзапятая" не срабатывает. «точка зрения»
и похожие устойчивые сочетания остаются нетронутыми. Замена идёт до
фильтра паразитов: текст «ну точка» становится «ну.», а не «ну точка».

Терминальная «отмена»/«отменить» (в конце фразы, после неё допустимы .!?
и пробелы) даёт `cancelled=True`. Команда вырезается из текста:
«отмена» → "", «привет отмена» → "привет" — Controller смотрит только
на флаг. «отмена встречи» и «отменить заказ» не срабатывают.
Текст никуда не логируется.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class CommandResult:
    """Результат применения команд: текст и флаг терминальной отмены."""

    text: str
    cancelled: bool = False


@dataclass(frozen=True)
class _Rule:
    phrase: str
    replacement: str
    kind: str  # punct | newline | dash


# Длинные фразы раньше коротких: «точка с запятой» не должна разбираться
# как «точка» + «запятая».
_ORDERED_RULES = (
    _Rule("с новой строки", "\n", "newline"),
    _Rule("новая строка", "\n", "newline"),
    _Rule("точка с запятой", ";", "punct"),
    _Rule("вопросительный знак", "?", "punct"),
    _Rule("восклицательный знак", "!", "punct"),
    _Rule("двоеточие", ":", "punct"),
    _Rule("запятая", ",", "punct"),
    _Rule("точка", ".", "punct"),
    _Rule("тире", "—", "dash"),
)


def _bounded(phrase: str) -> str:
    body = r"\s+".join(re.escape(word) for word in phrase.split())
    return rf"(?<![\w-]){body}(?![\w-])"


_PATTERN = re.compile(
    "|".join(
        f"(?P<rule{index}>{_bounded(rule.phrase)})"
        for index, rule in enumerate(_ORDERED_RULES)
    ),
    re.IGNORECASE,
)
_RULES = {f"rule{index}": rule for index, rule in enumerate(_ORDERED_RULES)}

_PUNCTUATION = frozenset(".!?,;:")
_NEXT_WORD = re.compile(r"\s*([\w-]+)")

# Отмена — только терминальная команда: после слова допустимы лишь .!? и пробелы.
# Поэтому «отмена встречи» / «отменить заказ» не срабатывают, а «ОТМЕНА!»
# и «отменить   » срабатывают. Границы слова отсекают «отменой», «отменить_».
_CANCEL_PATTERN = re.compile(
    r"(?<![\w-])(?:отмена|отменить)(?![\w-])[ \t]*[.!?]*[ \t]*$",
    re.IGNORECASE,
)

# Устойчивые сочетания, где «точка»/«запятая» — часть смысла, а не команда.
_NOT_A_COMMAND = frozenset(
    {
        "зрения",
        "роста",
        "кипения",
        "опоры",
        "отсчёта",
        "отсчета",
        "притяжения",
        "сборки",
        "продаж",
        "входа",
        "выхода",
        "доступа",
        "контакта",
        "назначения",
        "перед",
        "после",
        "между",
    }
)


def _is_descriptive_follower(text: str, end: int) -> bool:
    """Следующее слово превращает «точку» в термин, а не команду."""
    match = _NEXT_WORD.match(text, end)
    return bool(match and match.group(1).lower() in _NOT_A_COMMAND)


def _has_next_text(next_char: str) -> bool:
    return bool(next_char) and next_char not in _PUNCTUATION and next_char != "\n"


def apply_commands(text: str) -> CommandResult:
    """Заменить голосовые команды, сохранив пробелы вокруг пунктуации.

    Пустой/нестроковый вход возвращает пустой результат. Дубли не создаются:
    «привет. точка» → «привет.», «привет — тире» → «привет —».
    Терминальная отмена вырезается до замен пунктуации: «отмена» → "" и
    «привет отмена» → "привет" с `cancelled=True`; текст не должен вставляться
    и попадать в историю, для Controller важен только флаг.
    """
    if not isinstance(text, str) or not text:
        return CommandResult("")

    cancelled = False
    cancel_match = _CANCEL_PATTERN.search(text)
    if cancel_match is not None:
        cancelled = True
        text = text[: cancel_match.start()].rstrip(" \t")
        if not text:
            return CommandResult("", cancelled=True)

    chunks: list[str] = []
    cursor = 0
    for match in _PATTERN.finditer(text):
        start, end = match.span()
        rule = _RULES[match.lastgroup]
        if rule.replacement in (".", ",") and _is_descriptive_follower(text, end):
            continue

        after = end
        while after < len(text) and text[after] in " \t":
            after += 1
        next_char = text[after] if after < len(text) else ""

        prefix = text[cursor:start].rstrip(" \t")
        previous = prefix[-1] if prefix else ""

        if rule.kind == "newline":
            if previous != "\n" and next_char != "\n":
                chunks.append(prefix)
                chunks.append("\n")
            else:
                chunks.append(prefix)
            cursor = after
            continue

        if rule.kind == "dash":
            if previous == "—":
                chunks.append(prefix)
                if _has_next_text(next_char):
                    chunks.append(" ")
            else:
                chunks.append(prefix + " — ")
            cursor = after
            continue

        # Пунктуация: не дублируем и не оставляем пробел перед знаком.
        if previous == rule.replacement or next_char == rule.replacement:
            chunks.append(prefix)
            if _has_next_text(next_char):
                chunks.append(" ")
        else:
            if previous in _PUNCTUATION:
                prefix = prefix[:-1]
            chunks.append(prefix + rule.replacement)
            if _has_next_text(next_char):
                chunks.append(" ")
        cursor = after

    chunks.append(text[cursor:])
    return CommandResult("".join(chunks), cancelled=cancelled)
