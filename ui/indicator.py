"""Небольшой индикатор записи/обработки GovoRun.

Окно живёт в Tk-потоке: `app.py` публикует состояния в `ui_queue`, а
`drain_ui()` вызывает `IndicatorWindow.set_state()` в главном потоке.
Этот модуль не создаёт Tk-root при импорте — чистые helper'ы тестируются
без дисплея. Ни один метод не потокобезопасен: вызывать только из Tk-потока.
"""
from __future__ import annotations

import logging
import sys
from typing import Iterable

from core.state import AppState
from ui.theme import SPACING, Theme, get_theme, resolve_mode

logger = logging.getLogger(__name__)

WINDOW_WIDTH = 176
WINDOW_HEIGHT = 40
WINDOW_MARGIN = SPACING["lg"]  # 16
WINDOW_ALPHA = 0.90
ERROR_VISIBLE_MS = 1200

_RECORDING_STATES = frozenset({"ARMING", "RECORDING"})
_PROCESSING_STATES = frozenset(
    {"PROCESSING", "FINALIZING", "TRANSCRIBING", "INJECTING"}
)
_STATE_TEXT = {
    "IDLE": "",
    "ARMING": "Запись",
    "RECORDING": "Запись",
    "FINALIZING": "Обработка",
    "TRANSCRIBING": "Обработка",
    "INJECTING": "Обработка",
    "PROCESSING": "Обработка",
    "ERROR": "Ошибка",
}


def state_key(state) -> str:
    """Привести AppState/строку к ключу состояния индикатора."""
    if isinstance(state, AppState):
        return state.value.upper()
    return str(state or "").upper()


def indicator_geometry(
    screen_width: int,
    screen_height: int,
    width: int = WINDOW_WIDTH,
    height: int = WINDOW_HEIGHT,
    margin: int = WINDOW_MARGIN,
) -> tuple[int, int, int, int]:
    """Позиция в правом нижнем углу; на крошечном экране — без отрицаний."""
    w = max(1, min(int(width), int(screen_width)))
    h = max(1, min(int(height), int(screen_height)))
    gap = max(0, int(margin))
    x = max(0, int(screen_width) - w - gap)
    y = max(0, int(screen_height) - h - gap)
    return x, y, w, h


def state_text(state) -> str:
    """Короткая подпись; пустая строка означает «скрыть»."""
    return _STATE_TEXT.get(state_key(state), "")


def hide_delay_ms(state) -> int:
    """ERROR показывается коротко и сам скрывается; остальные — до смены состояния."""
    return ERROR_VISIBLE_MS if state_key(state) == "ERROR" else 0


def _relative_luminance(hex_color: str) -> float:
    """Относительная яркость hex-цвета для выбора контрастного текста."""
    value = str(hex_color or "").lstrip("#")
    if len(value) != 6:
        return 0.0
    try:
        channels = [int(value[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    except ValueError:
        return 0.0

    def linear(channel: float) -> float:
        return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4

    red, green, blue = (linear(channel) for channel in channels)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast_text(background: str, colors: dict[str, str]) -> str:
    """Выбрать более контрастный из двух цветов темы: text или bg."""
    candidates = (colors.get("text", "#172033"), colors.get("bg", "#F5F7FB"))
    bg_luma = _relative_luminance(background)
    return max(
        candidates,
        key=lambda color: (
            max(_relative_luminance(color), bg_luma) + 0.05
        )
        / (min(_relative_luminance(color), bg_luma) + 0.05),
    )


def state_colors(state, colors: dict[str, str]) -> tuple[str, str, str]:
    """Фон, текст и цвет точки состояния.

    Фон — нейтральная поверхность темы, а не заливка на весь экран: индикатор
    остаётся ненавязчивым, состояние читается по цветной точке.
    """
    key = state_key(state)
    if key in _RECORDING_STATES or key == "ERROR":
        dot = colors.get("recording", "#C0392B")
    elif key in _PROCESSING_STATES:
        dot = colors.get("processing", "#D4A017")
    else:
        dot = colors.get("accent", "#2E7D5B")
    surface = colors.get("card_alt", "#F2F4F7")
    text = colors.get("text", "#172033")
    return surface, text, dot


def ui_font_spec(theme: Theme, families: Iterable[str] = ()) -> tuple[str, int, str]:
    """Шрифт индикатора из темы, с безопасным fallback по наборам Tk."""
    available = set(families)
    preferred = (theme.ui_font, "Segoe UI", "TkDefaultFont")
    family = next((name for name in preferred if name in available), "TkDefaultFont")
    if not available:
        family = theme.ui_font
    return family, 10, "normal"


def _disable_activation(hwnd: int) -> None:
    """WS_EX_NOACTIVATE: окно не крадёт фокус у активного приложения."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        gwl_exstyle = -20
        ws_ex_noactivate = 0x08000000
        get_style = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
        set_style = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
        get_style.restype = ctypes.c_ssize_t
        get_style.argtypes = [wintypes.HWND, ctypes.c_int]
        set_style.restype = ctypes.c_ssize_t
        set_style.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        style = get_style(hwnd, gwl_exstyle)
        if style:
            set_style(hwnd, gwl_exstyle, style | ws_ex_noactivate)
    except Exception as exc:  # noqa: BLE001 — декоративное окно без фокуса
        logger.debug("indicator_noactivate_failed error=%s", type(exc).__name__)


class IndicatorWindow:
    """Индикатор в правом нижнем углу; все Tk-вызовы — из потока владельца."""

    def __init__(self, parent) -> None:
        import tkinter as tk

        theme = get_theme(resolve_mode("system"))
        self._tk = tk
        self._theme = theme
        self._colors = theme.colors
        self._font = ui_font_spec(theme, tkfont_families(parent))
        self._state = "IDLE"
        self._hide_job = None
        self.window = tk.Toplevel(parent)
        self.window.title("GovoRun")
        self.window.withdraw()
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        self.window.attributes("-alpha", WINDOW_ALPHA)
        self.window.resizable(False, False)
        self._disable_focus()
        self._reposition()

        bg, fg, dot = state_colors("IDLE", self._colors)
        self.window.configure(bg=bg)
        self._frame = tk.Frame(self.window, bg=bg, width=WINDOW_WIDTH, height=WINDOW_HEIGHT)
        self._frame.pack(fill="both", expand=True)
        self._frame.grid_propagate(False)
        self._dot = tk.Canvas(
            self._frame,
            width=10,
            height=10,
            bg=bg,
            highlightthickness=0,
            bd=0,
        )
        self._dot.grid(row=0, column=0, padx=(12, 8), pady=15)
        self._dot_item = self._dot.create_oval(1, 1, 9, 9, fill=dot, outline=dot)
        self._label = tk.Label(
            self._frame,
            text="",
            bg=bg,
            fg=fg,
            font=self._font,
            anchor="w",
        )
        self._label.grid(row=0, column=1, sticky="w")
        self._frame.columnconfigure(1, weight=1)

    def set_theme(self, mode: str) -> None:
        """Применить сохранённую тему к индикатору (только Tk-поток)."""
        theme = get_theme(resolve_mode(mode))
        self._theme = theme
        self._colors = theme.colors
        self._font = ui_font_spec(theme, tkfont_families(self.window))
        bg, fg, dot = state_colors(self._state, self._colors)
        try:
            self.window.configure(bg=bg)
            self._frame.configure(bg=bg)
            self._dot.configure(bg=bg)
            self._dot.itemconfigure(self._dot_item, fill=dot, outline=dot)
            self._label.configure(bg=bg, fg=fg, font=self._font)
        except Exception as exc:  # noqa: BLE001 — индикатор не роняет приложение
            logger.warning("indicator_theme_failed error=%s", type(exc).__name__)

    def _disable_focus(self) -> None:
        """Tk окна без рамки всё равно могут активироваться — снимаем через WinAPI."""
        try:
            _disable_activation(int(self.window.winfo_id()))
        except Exception as exc:  # noqa: BLE001 — нет HWND (не Windows) — не страшно
            logger.debug("indicator_hwnd_failed error=%s", type(exc).__name__)

    def _reposition(self) -> None:
        """Пересчитать геометрию при каждом показе (мог смениться монитор/DPI)."""
        try:
            x, y, width, height = indicator_geometry(
                self.window.winfo_screenwidth(), self.window.winfo_screenheight()
            )
            self.window.geometry(f"{width}x{height}+{x}+{y}")
        except Exception as exc:  # noqa: BLE001 — root мог умереть
            logger.debug("indicator_geometry_failed error=%s", type(exc).__name__)

    def _cancel_hide(self) -> None:
        if self._hide_job is None:
            return
        try:
            self.window.after_cancel(self._hide_job)
        except Exception as exc:  # noqa: BLE001 — таймер уже сработал
            logger.debug("indicator_after_cancel_failed error=%s", type(exc).__name__)
        self._hide_job = None

    def set_state(self, state) -> None:
        """Показать состояние; IDLE/неизвестное скрывают окно. Только Tk-поток."""
        key = state_key(state)
        self._state = key
        self._cancel_hide()
        text = state_text(key)
        if not text:
            self.hide()
            return
        try:
            if not self.window.winfo_exists():
                return
            self._reposition()
            bg, fg, dot = state_colors(key, self._colors)
            self.window.configure(bg=bg)
            self._frame.configure(bg=bg)
            self._dot.configure(bg=bg)
            self._dot.itemconfigure(self._dot_item, fill=dot, outline=dot)
            self._label.configure(text=text, bg=bg, fg=fg)
            self.window.deiconify()
            self.window.lift()
            self.window.attributes("-topmost", True)
        except Exception as exc:  # noqa: BLE001 — индикатор не роняет приложение
            logger.warning("indicator_set_state_failed error=%s", type(exc).__name__)
            return
        delay = hide_delay_ms(key)
        if delay:
            self._hide_job = self.window.after(delay, self._on_error_timeout)

    def _on_error_timeout(self) -> None:
        self._hide_job = None
        self.hide()

    def hide(self) -> None:
        """Скрыть окно и отменить отложенное скрытие ошибки. Только Tk-поток."""
        self._cancel_hide()
        try:
            if self.window.winfo_exists():
                self.window.withdraw()
        except Exception as exc:  # noqa: BLE001 — окно уже уничтожено
            logger.debug("indicator_hide_failed error=%s", type(exc).__name__)

    def destroy(self) -> None:
        """Уничтожить Toplevel перед root.destroy(); идемпотентно."""
        self._cancel_hide()
        try:
            if self.window.winfo_exists():
                self.window.destroy()
        except Exception as exc:  # noqa: BLE001 — повторный вызов при выходе
            logger.debug("indicator_destroy_failed error=%s", type(exc).__name__)


def tkfont_families(parent) -> tuple[str, ...]:
    """Список шрифтов Tk; без Tk-root вызов не делается (только из __init__)."""
    import tkinter.font as tkfont

    try:
        return tuple(tkfont.families(parent))
    except Exception:  # noqa: BLE001 — шрифты не обязательны для индикатора
        return ()
