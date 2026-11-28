"""Отправка клавиш в активное окно: Ctrl+V и Unicode-ввод через `SendInput`.

Ctrl+V остаётся основным путём (буфер обмена, DEC-03). Unicode-ввод —
fallback для окон, где вставка не срабатывает (терминалы, UWP), и режим без
буфера обмена. UIPI не обходим: в elevated-окно события просто не доходят,
поэтому оркестратор блокирует такие окна ДО любой вставки.

Текст не логируется: только длины, режим и типы ошибок. Импорт `keyboard`
ленивый, чтобы `import app` оставался быстрым.
"""
from __future__ import annotations

import ctypes
import logging
import time
from ctypes import wintypes
from typing import Iterable, Optional, Protocol

from core.errors import InjectionError

logger = logging.getLogger(__name__)

PASTE_HOTKEY = "ctrl+v"
# Хорда вставки по умолчанию: профили приложений могут её заменить (T-4.5).
DEFAULT_PASTE_CHORD = ("ctrl", "v")

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

VK_TAB = 0x09
VK_RETURN = 0x0D

# Спецификация T-4.3: батчи по 10–20 символов и 1–2 мс между ними.
UNICODE_BATCH_CHARS = 16
UNICODE_BATCH_DELAY_S = 0.002

# Ошибки `send_paste`, после которых имеет смысл Unicode-ввод: Ctrl+V не
# ушёл в окно (нет модуля keyboard или `keyboard.send` упал).
RECOVERABLE_PASTE_FAILURES = frozenset(
    {"paste_send_failed", "keyboard_import_failed"}
)

UNICODE_USER_MESSAGE = "Не удалось ввести текст в активное окно."


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    """Структура WinAPI `INPUT`: type + union; на x64 — 40 байт."""

    _anonymous_ = ("u",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", _INPUTUNION),
    ]


class SendInputApi(Protocol):
    """Минимум WinAPI для Unicode-ввода; подменяется в тестах."""

    def send(self, inputs: list[INPUT]) -> int:
        ...

    def last_error(self) -> int:
        ...


class WindowsSendInputApi:
    """Реальный `SendInput`; создаётся лениво и только при вводе."""

    def __init__(self) -> None:
        if not hasattr(ctypes, "WinDLL"):
            raise InjectionError(
                detail="unicode_unavailable platform",
                user_message=UNICODE_USER_MESSAGE,
            )
        try:
            self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        except OSError as exc:  # pragma: no cover — user32 есть на Windows
            raise InjectionError(
                detail=f"unicode_unavailable type={type(exc).__name__}",
                user_message=UNICODE_USER_MESSAGE,
            ) from exc
        self._user32.SendInput.argtypes = [
            wintypes.UINT,
            ctypes.POINTER(INPUT),
            ctypes.c_int,
        ]
        self._user32.SendInput.restype = wintypes.UINT

    def send(self, inputs: list[INPUT]) -> int:
        count = len(inputs)
        if count == 0:
            return 0
        events = (INPUT * count)(*inputs)
        return int(self._user32.SendInput(count, events, ctypes.sizeof(INPUT)))

    def last_error(self) -> int:
        return int(ctypes.get_last_error())


_API: Optional[WindowsSendInputApi] = None


def _api() -> WindowsSendInputApi:
    global _API
    if _API is None:
        _API = WindowsSendInputApi()
    return _API


def _keyboard():
    import keyboard

    return keyboard


def _reason(detail: str) -> str:
    """Короткий код из detail: `paste_send_failed type=OSError` → `paste_send_failed`."""
    return (detail or "").strip().split(" ", 1)[0]


def failure_reason(detail: str) -> str:
    """Публичный короткий код ошибки для лога (без текста)."""
    return _reason(detail) or "unknown"


def is_paste_failure(exc: BaseException) -> bool:
    """Классифицировать ошибку как «Ctrl+V не сработал» — повод для Unicode."""
    if not isinstance(exc, InjectionError):
        return False
    return _reason(exc.detail) in RECOVERABLE_PASTE_FAILURES


def _chord_keys(chord: Optional[Iterable[str]]) -> tuple[str, ...]:
    """Привести хорду к последовательности клавиш; пусто/None — default."""
    if not chord:
        return DEFAULT_PASTE_CHORD
    if isinstance(chord, str):
        parts = tuple(part.strip() for part in chord.split("+") if part.strip())
        return parts or DEFAULT_PASTE_CHORD
    keys = tuple(str(part).strip() for part in chord if str(part).strip())
    return keys or DEFAULT_PASTE_CHORD


def send_paste(chord: Optional[Iterable[str]] = None) -> None:
    """Отправить хорду вставки в активное окно; ошибка — `InjectionError`.

    `chord` — последовательность клавиш, например `("ctrl", "shift", "v")`;
    по умолчанию `("ctrl", "v")`. Профиль приложения выбирает хорду (T-4.5).
    """
    combo = "+".join(_chord_keys(chord))
    try:
        keyboard = _keyboard()
    except Exception as exc:  # noqa: BLE001
        raise InjectionError(
            detail=f"keyboard_import_failed type={type(exc).__name__}",
            user_message="Не удалось отправить вставку: модуль keyboard недоступен.",
        ) from exc
    try:
        keyboard.send(combo)
    except Exception as exc:  # noqa: BLE001
        raise InjectionError(
            detail=f"paste_send_failed type={type(exc).__name__}",
            user_message="Не удалось отправить вставку в активное окно.",
        ) from exc


def utf16_units(text: str) -> list[int]:
    """UTF-16 code units строки: эмодзи распадаются на surrogate pair."""
    data = text.encode("utf-16-le", "surrogatepass")
    return [data[i] | (data[i + 1] << 8) for i in range(0, len(data), 2)]


def _key_event(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
    event = INPUT()
    event.type = INPUT_KEYBOARD
    event.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
    return event


def _char_events(char: str) -> list[INPUT]:
    """События на один символ: Unicode-пара или VK_RETURN/VK_TAB."""
    if char in ("\r", "\n"):
        return [
            _key_event(VK_RETURN),
            _key_event(VK_RETURN, flags=KEYEVENTF_KEYUP),
        ]
    if char == "\t":
        return [
            _key_event(VK_TAB),
            _key_event(VK_TAB, flags=KEYEVENTF_KEYUP),
        ]
    events: list[INPUT] = []
    for unit in utf16_units(char):
        events.append(_key_event(scan=unit, flags=KEYEVENTF_UNICODE))
        events.append(
            _key_event(scan=unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)
        )
    return events


def _text_groups(text: str) -> list[list[INPUT]]:
    """Сгруппировать события по символам; CRLF — один Enter."""
    groups: list[list[INPUT]] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        index += 1
        if char == "\r" and index < length and text[index] == "\n":
            index += 1
        groups.append(_char_events(char))
    return groups


def _last_error(sender: object) -> int:
    getter = getattr(sender, "last_error", None)
    if not callable(getter):
        return 0
    try:
        return int(getter())
    except Exception:  # noqa: BLE001 — диагностика не должна мешать вставке
        return 0


def send_unicode(
    text: str,
    api: Optional[SendInputApi] = None,
    *,
    batch_chars: int = UNICODE_BATCH_CHARS,
    batch_delay_s: float = UNICODE_BATCH_DELAY_S,
) -> int:
    """Ввести текст через `SendInput` + `KEYEVENTF_UNICODE`; вернуть число событий.

    Без буфера обмена. Один UTF-16 code unit — пара keydown/keyup, поэтому
    surrogate pairs уходят как два корректных code unit. Ошибка — `InjectionError`.
    """
    if not isinstance(text, str) or not text:
        return 0

    sender = api if api is not None else _api()
    groups = _text_groups(text)
    size = max(1, int(batch_chars))
    batches = [groups[i : i + size] for i in range(0, len(groups), size)]
    logger.debug(
        "unicode_send_start chars=%d batches=%d", len(text), len(batches)
    )

    inserted_total = 0
    for position, batch in enumerate(batches):
        events = [event for group in batch for event in group]
        try:
            inserted = int(sender.send(events))
        except InjectionError:
            raise
        except Exception as exc:  # noqa: BLE001 — ctypes может падать как угодно
            raise InjectionError(
                detail=f"unicode_send_error type={type(exc).__name__}",
                user_message=UNICODE_USER_MESSAGE,
            ) from exc
        if inserted != len(events):
            raise InjectionError(
                detail=(
                    f"unicode_send_failed inserted={inserted} "
                    f"expected={len(events)} error={_last_error(sender)}"
                ),
                user_message=UNICODE_USER_MESSAGE,
            )
        inserted_total += inserted
        if batch_delay_s > 0 and position + 1 < len(batches):
            time.sleep(batch_delay_s)

    logger.debug("unicode_send_done chars=%d events=%d", len(text), inserted_total)
    return inserted_total


class KeyboardPaster:
    """Обёртка для внедрения в оркестратор и подмены в тестах."""

    def paste(self, chord: Optional[Iterable[str]] = None) -> None:
        send_paste(chord)


